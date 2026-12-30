#!/usr/bin/env python3
"""
The fal.ai connector: one queue API, many models -- and the thing that
finally wakes the four dormant platforms.

WHY THIS MODULE EXISTS. shot.PLATFORMS has carried prompt renderers for
`kling`, `ltx`, `wan` and `seedance` since the registry was written, and
providers.py's own docstring said the quiet part out loud: "kling,
seedance, ltx and wan already have prompt-compilation support in
shot.PLATFORMS but no execution adapter". So shootgen could plan a shot
for KLING, shot.py could compile a beautiful Kling-shaped prompt, and
orchestrator.generate_render answered "no adapter wired for KLING" and
parked the run. Four of the eight platforms this project can WRITE for
were platforms it could not RENDER on. fal.ai hosts all four behind one
queue API and one key, so one adapter closes all four gaps at once.

Layers (every video adapter this repo has had shared them):
- generate_video     -- the thin wrapper. Submit, poll the status_url,
                        fetch the response_url, download. Raises on
                        anything, including a missing spend approval.
- generate_image     -- the same walls over fal's FLUX endpoints. See
                        "IMAGES" below for why this exists and why it
                        does not touch the video contract.
- generate_candidates -- the never-raises edge orchestrator.generate_render
                        calls; N attempts, a generations row each,
                        nothing ever auto-kept.
- connector(platform) -- ONE module, MANY models. fal is a single entry in
                        providers.VIDEO_PROVIDERS with a MODELS table;
                        the four platform names are bindings of this
                        module to one model each, not four registry
                        entries pretending to be four vendors.

THE SPEND GATE:
- THE APPROVAL IS THE CLICK (2026-09-09, Mike's call). generate_video
  refuses unless the caller passes approved=True, which the routes a
  person drives do and nothing else does. FAL_SPEND_OK=1 still satisfies
  the gate when no caller says otherwise -- that is what keeps the
  unattended paths (orchestrator, autopilot, the CLI) needing a
  deliberate arming of their own. See spend_approved().
  There is no free app to fall back to here: fal is an API company, so
  the refusal points at the estimate instead of
  at a cheaper door.
- FAL_DAILY_CAP / FAL_GLOBAL_DAILY_CAP through generative.cap_error,
  counted from the generations table so a runaway loop hits a wall the DB
  enforces rather than one this process remembers.
- estimate_cost() prices a plan before anyone approves it, off the dated
  MODELS table below.

THE QUEUE API, verified against fal.ai/docs 2026-09-08:
- Base:   https://queue.fal.run
- Auth:   Authorization: Key $FAL_KEY   (ONE secret)
- Submit: POST https://queue.fal.run/{model_id}, JSON body of
          model-specific args -> {"request_id", "response_url",
          "status_url", "cancel_url", "queue_position"}
- Poll:   GET {status_url} -> status IN_QUEUE | IN_PROGRESS | COMPLETED
- Result: GET {response_url} -- a SEPARATE call: the terminal status
          payload is a receipt, not the output.
- Cancel: PUT {cancel_url}

**THERE IS NO FAILED STATUS**, and that is the fact worth carrying in
your head while reading _submit_and_wait. fal documents exactly three
states and none of them is terminal-failure: a job that fails comes back
COMPLETED with `error` / `error_type` fields in the payload, or the HTTP
call itself errors. So the code cannot wait for a failure string that
never arrives -- it checks for an error payload on every poll AND on the
result, treats an unrecognised status as a reason to keep waiting rather
than as success, and always dies on the deadline. A poller that only
knows how to stop on "FAILED" here is a poller that hangs.

IMAGES. fal also hosts FLUX, and adding it cost nothing structural: the
image path shares the queue, the key, the gates and the redaction, and
touches none of the six names providers.REQUIRED checks. It gets its own
IMAGE_MODELS table, its own per-image price, and logs under the tool name
"fal" (generative.IMAGE_TOOLS) rather than under a video platform, so an
image can never be mistaken for a clip in the scoreboards and the VIDEO
daily cap -- which counts the four platform tool names -- does not move
when someone renders a still.
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from . import cancellation, fal_requests, generative, ledger, render_names, replicate
from . import charge as charging
from .shot import Shot

HOST = os.environ.get("FAL_HOST", "https://queue.fal.run").rstrip("/")

SPEND_ENV = "FAL_SPEND_OK"
# The per-account wall: fal outputs one account may make in a UTC day,
# counted twice over -- clips in one count (generations_today), stills,
# effects, voices and talking photos in another (IMAGE_LOG_TOOL). It was 6
# when every render billed the operator's card directly (2026-09-08); since
# the ledger went live (2026-09-26) a person's own credits are what limit
# their spend, held before every submit, so this is only a runaway guard
# now: a stuck loop or a script on a large balance (Mike, 2026-10-21: 200).
# Six a day had a Studio subscriber stopped after two talking photos or a
# couple of timed scenes. 0 is NOT "off": it refuses everything.
DAILY_CAP = int(os.environ.get("FAL_DAILY_CAP", "200"))
# The installation-wide wall beside the per-account one, defaulting to the
# SAME number so a single-operator database behaves exactly as it did:
# admitting a second account should force a decision about whose card is
# paying.
# 0 = no installation-wide ceiling (2026-09-14, Mike's call): a user who
# brought their own key was still consuming the operator's shared budget and
# could lock everyone else out of money nobody spent. The per-account cap
# (FAL_DAILY_CAP) is the wall that remains. Set FAL_GLOBAL_DAILY_CAP to a
# positive number to put the ceiling back -- see generative.cap_error.
GLOBAL_DAILY_CAP = int(os.environ.get("FAL_GLOBAL_DAILY_CAP", "0"))
POLL_SECONDS = 3
TIMEOUT_SECONDS = int(os.environ.get("FAL_TIMEOUT_S", "900"))

# The three documented states. COMPLETED is terminal; the other two mean
# keep waiting -- and so does anything else, see _submit_and_wait.
STATUS_QUEUED = "IN_QUEUE"
STATUS_RUNNING = "IN_PROGRESS"
STATUS_DONE = "COMPLETED"
PENDING_STATUSES = {STATUS_QUEUED, STATUS_RUNNING}

RENDER_DIR = Path(__file__).resolve().parent.parent / "data" / "renders" / "fal"
RENDERS_ROOT = Path(__file__).resolve().parent.parent / "data" / "renders"


# --------------------------------------------------------------------------
# the model table -- ids and prices, dated, in shot.py's camera-map style
# --------------------------------------------------------------------------
# EVERY id and price below was read off that model's own fal.ai page on
# 2026-09-08. The catalogue moves fast enough that an undated table is a
# guess: fal ships new majors monthly (v2.5-turbo -> v3 -> v3-turbo for
# Kling inside one quarter), renames namespaces (`fal-ai/wan-*` became
# `alibaba/wan-3.0/*`, `bytedance/seedance-2.0/*` is likewise vendor-
# namespaced, NOT `fal-ai/`-prefixed), and reprices. Re-check the `source`
# URL and re-date the entry before trusting one; a stale id is a 404 after
# a queue wait, and a stale price is a spend approval given on a lie.
#
# `prices` is USD per SECOND of output, keyed by resolution, because that
# is how fal bills every video model here -- there is no per-clip sticker
# price to copy. Env override per model: FAL_PRICE_<KEY>, e.g.
# FAL_PRICE_LTX2_3=0.07, applied to every resolution of that model (the
# override exists for a repriced model, not for modelling a rate card).
#
# `params` is a WHITELIST, not documentation: build_body drops anything a
# model does not declare rather than sending a field the endpoint will
# reject after the queue wait. `platform` is the shot.PLATFORMS name this
# entry renders for, which is also the tool a generations row is logged
# under -- so the scoreboard says "kling", the truth about what rendered
# the clip, rather than "fal", the truth about who invoiced it.
def _price_env(key: str, prices: dict[str, float]) -> dict[str, float]:
    """FAL_PRICE_<KEY> overrides every resolution of one model."""
    name = "FAL_PRICE_" + re.sub(r"[^A-Z0-9]", "_", key.upper())
    override = os.environ.get(name)
    if not override:
        return prices
    return {resolution: float(override) for resolution in prices}


# RE-CHECKED 2026-09-26 against each model's API schema page (the `/api`
# tab, not the marketing page), the day fal became the only video renderer
# (docs/tasks/task-fal-only.md). Three things the 2026-09-08 table had
# wrong, every one of which would have failed the FIRST live render after a
# queue wait: LTX-2.3 takes duration as an enum of 6/8/10 (the table said a
# 1-20 span, and the default of 5 was not legal); Wan 3.0's image field is
# `start_image_url`, not `image_url`; and Kling v3 turbo pro's i2v schema
# carries neither `negative_prompt` nor `cfg_scale`, while its durations run
# 3-15 rather than 5-10.
#
# `durations` is always the (min, max) BOUNDS. `duration_values`, when
# present, is the ENUM inside them -- the only lengths the endpoint accepts
# -- and build_body fits a request UP to the nearest one (a 5s window is a
# 6s LTX clip, trimmed in the edit: timeline.fit_seconds' rule).
# `duration_wire` is how the value travels: fal's enums are strings ("6"),
# Veo's carry a unit ("8s"), Wan's field is a plain integer.
# `image_field` is the i2v field name when it is not `image_url`.
# LTX 2.5's own camera setting (both tiers, both doors), read off fal's
# schemas 2026-11-03. The one clip model with a camera field; every other
# move reaches a model as words (src/camera.py).
CAMERA_MOTIONS_LTX25 = ("dolly_in", "dolly_out", "dolly_left", "dolly_right",
                        "jib_up", "jib_down", "static", "focus_shift")


VIDEO_MODELS: dict[str, dict] = {
    # $0.06/s at 1080p makes this the cheapest real clip in the repo, which
    # is why it is DEFAULT_MODEL. NOTE: there is no 720p tier -- 1080p is
    # LTX-2.3's floor -- and no 5s clip: 6s is its shortest, so the cheapest
    # possible render here is 6s x $0.06 = $0.36.
    #
    # THE WEIGHTS ARE OPEN, THE LICENSE IS NOT APACHE-2.0. It is the LTX-2
    # Community License: free commercial use INCLUDING hosting for third
    # parties under $10,000,000 annual revenue across affiliates; a paid
    # agreement above that. A Derivative -- fine-tuned weights AND models
    # trained on LTX Outputs -- must ship under THIS license with its use
    # restrictions passed on. Nothing here constrains billing fal for a
    # render; all of it constrains shipping a LoRA trained on our footage.
    # https://huggingface.co/Lightricks/LTX-2.3/blob/main/LICENSE (2026-09-09)
    # duration is an INTEGER on the wire, whatever the schema page shows:
    # the /api tab renders the enum as "6", and the first live render
    # (2026-09-26, concept #194) sent "6" and came back 422 from the
    # RESULT fetch -- `literal_error ... Input should be 6, 8 or 10`. The
    # submit accepts anything; the validation runs with the job.
    "ltx2.3": {
        "t2v": "fal-ai/ltx-2.3/text-to-video",
        "i2v": "fal-ai/ltx-2.3/image-to-video",
        "params": ("duration", "resolution", "aspect_ratio"),
        "durations": (6, 10),
        "duration_values": (6, 8, 10),
        "duration_wire": "int",
        "resolutions": ("1080p", "1440p", "2160p"),
        "default_resolution": "1080p",
        # fal raised LTX 2.3 from $0.06/0.12/0.24 (re-read 2026-10-27 off
        # the models API: "$0.08 per second for 1080p, $0.16 ... 1440p or
        # $0.32 ... 2160p"); at the old row every clip was held under cost
        "prices": {"1080p": 0.08, "1440p": 0.16, "2160p": 0.32},
        "platform": "ltx",
        "checked": "2026-10-27",
        "source": "https://fal.ai/models/fal-ai/ltx-2.3/image-to-video/api",
    },
    # LTX 2.5 (added 2026-10-08, Mike: "use ltx 2.5 on runway, switch to
    # that" -- the LTX page is the 2.5 page), read off fal's queue OpenAPI
    # schemas and model pages that day. NOTE THE NAMESPACE: `lightricks/`,
    # and the tier is the LAST path segment. Sound is generated with the
    # picture by default (`generate_audio: true`) and is in the rate. Fast:
    # 6-20 s in even steps, 720p $0.09/s, 1080p $0.13, 1440p $0.19, 2160p
    # $0.30. Pro: 6/8/10 s, 720p $0.12/s, 1080p $0.17. Duration is an INT
    # enum on the wire (2.3's lesson). fps and end_image_url exist and are
    # not wired; camera_motion is (2026-11-03, src/camera.py: the Video
    # page's Camera move card), its eight values read off both tiers'
    # schemas that day. 2.3 stays the platform default: at $0.06/s
    # for 1080p it is still the cheapest credible LTX. Both 2.5 tiers default
    # to 720p, the house rule wherever a model offers it.
    "ltx2.5-fast": {
        "t2v": "lightricks/ltx-2.5/text-to-video/fast",
        "i2v": "lightricks/ltx-2.5/image-to-video/fast",
        "params": ("duration", "resolution", "aspect_ratio"),
        "durations": (6, 20),
        "duration_values": (6, 8, 10, 12, 14, 16, 18, 20),
        "duration_wire": "int",
        "resolutions": ("720p", "1080p", "1440p", "2160p"),
        "default_resolution": "720p",
        "prices": {"720p": 0.09, "1080p": 0.13, "1440p": 0.19, "2160p": 0.30},
        "camera_motions": CAMERA_MOTIONS_LTX25,
        "platform": "ltx",
        "checked": "2026-10-08",
        "source": "https://fal.ai/models/lightricks/ltx-2.5/text-to-video/fast",
    },
    "ltx2.5": {
        "t2v": "lightricks/ltx-2.5/text-to-video/pro",
        "i2v": "lightricks/ltx-2.5/image-to-video/pro",
        "params": ("duration", "resolution", "aspect_ratio"),
        "durations": (6, 10),
        "duration_values": (6, 8, 10),
        "duration_wire": "int",
        "resolutions": ("720p", "1080p"),
        "default_resolution": "720p",
        "prices": {"720p": 0.12, "1080p": 0.17},
        "camera_motions": CAMERA_MOTIONS_LTX25,
        "platform": "ltx",
        "checked": "2026-10-08",
        "source": "https://fal.ai/models/lightricks/ltx-2.5/text-to-video/pro",
    },
    # NOTE THE NAMESPACE: `alibaba/`, not `fal-ai/`. The older
    # fal-ai/wan-i2v and fal-ai/wan-pro routes still exist and are a
    # different, older model -- do not "fix" this prefix. The endpoint's own
    # default resolution is 1080p; ours is 720p, the house default.
    "wan3": {
        "t2v": "alibaba/wan-3.0/text-to-video",
        "i2v": "alibaba/wan-3.0/image-to-video",
        "params": ("duration", "resolution", "aspect_ratio"),
        "durations": (2, 10),
        "duration_wire": "int",
        "image_field": "start_image_url",
        "resolutions": ("480p", "720p", "1080p"),
        "default_resolution": "720p",
        "prices": {"480p": 0.05, "720p": 0.10, "1080p": 0.20},
        "platform": "wan",
        "checked": "2026-09-26",
        "source": "https://fal.ai/models/alibaba/wan-3.0/image-to-video/api",
    },
    # Happy Wan and HappyWan Prime (added 2026-12-08, the model watch's
    # 2026-12-07 digest; Mike's go-ahead). Alibaba's namespace again, the
    # tier a path segment (`alibaba/happy-wan/prime/...`). Read that day
    # off both tiers' queue OpenAPI schemas and model-page rate cards (fal's
    # pricing API answers a placeholder $0.025/s for every row): duration an
    # INTEGER 2-45 (capped at 30 here, the longest clip any studio model
    # renders, until a long Happy Wan render has been checked), resolution
    # 480p / 720p / 1080p (fal's default 1080p, ours 720p by the house
    # rule), aspect_ratio 21:9 16:9 4:3 1:1 3:4 9:16 or "adaptive" on both
    # doors, the start frame `start_image_url` (Wan 3.0's name), sound on
    # by default (`audio: true`) and in the rate. Standard bills $0.05 /
    # $0.10 / $0.20 a second -- Wan 3.0's card -- and Prime $0.068 / $0.14 /
    # $0.28. fal's pages carry a 50%-off offer until 2026-12-14 00:00 UTC;
    # the FULL rate is the one priced, so a quote is never under the
    # invoice. fal's descriptions do not say how Prime differs. Not wired:
    # `end_image_url`, and the reference-to-video, edit-video and
    # extend-video endpoints both tiers have.
    "happy-wan": {
        "t2v": "alibaba/happy-wan/text-to-video",
        "i2v": "alibaba/happy-wan/image-to-video",
        "params": ("duration", "resolution", "aspect_ratio"),
        "durations": (2, 30),
        "duration_wire": "int",
        "image_field": "start_image_url",
        "resolutions": ("480p", "720p", "1080p"),
        "default_resolution": "720p",
        "prices": {"480p": 0.05, "720p": 0.10, "1080p": 0.20},
        "platform": "wan",
        "checked": "2026-12-08",
        "source": "https://fal.ai/models/alibaba/happy-wan/image-to-video",
    },
    "happy-wan-prime": {
        "t2v": "alibaba/happy-wan/prime/text-to-video",
        "i2v": "alibaba/happy-wan/prime/image-to-video",
        "params": ("duration", "resolution", "aspect_ratio"),
        "durations": (2, 30),
        "duration_wire": "int",
        "image_field": "start_image_url",
        "resolutions": ("480p", "720p", "1080p"),
        "default_resolution": "720p",
        "prices": {"480p": 0.068, "720p": 0.14, "1080p": 0.28},
        "platform": "wan",
        "checked": "2026-12-08",
        "source": "https://fal.ai/models/alibaba/happy-wan/prime/image-to-video",
    },
    # Kling's current turbo pro. $0.14/s flat -- fal lists no per-
    # resolution rate card and the endpoint takes no resolution field, so
    # the single key is honest rather than three copies of one number.
    "kling3-turbo-pro": {
        "t2v": "fal-ai/kling-video/v3/turbo/pro/text-to-video",
        "i2v": "fal-ai/kling-video/v3/turbo/pro/image-to-video",
        "params": ("duration", "aspect_ratio"),
        "durations": (3, 15),
        "duration_wire": "str",
        "resolutions": ("1080p",),
        "default_resolution": "1080p",
        "prices": {"1080p": 0.14},
        "platform": "kling",
        "checked": "2026-09-26",
        "source": "https://fal.ai/models/fal-ai/kling-video/v3/turbo/pro/image-to-video/api",
    },
    # Seedance 2.0's fast tier: $0.2419/s, capped at 720p. 720p IS the house
    # format's ceiling for a 9:16 social clip, so this is the seedance
    # platform's binding; the standard tier below is the one that goes to
    # 1080p, at more than twice the rate.
    "seedance2-fast": {
        "t2v": "bytedance/seedance-2.0/fast/text-to-video",
        "i2v": "bytedance/seedance-2.0/fast/image-to-video",
        "params": ("duration", "resolution", "aspect_ratio"),
        "durations": (4, 15),
        "duration_wire": "str",
        "resolutions": ("480p", "720p"),
        "default_resolution": "720p",
        # billed by tokens, (w * h * seconds * 24) / 1024 at $0.0112 per
        # 1,000 (2026-10-27): 720p is the card's $0.2419/s, 480p about
        # 10,300 tokens a second, $0.1154 -- it was priced at the 720p rate
        "prices": {"480p": 0.1154, "720p": 0.2419},
        # A SECOND HOST (2026-12-30, as on 2.5): Replicate's
        # bytedance/seedance-2.0-fast is $0.07/s at 480p and $0.15/s at 720p
        # with no video input, against fal's $0.1154 / $0.2419 (38-39% less).
        # Same schema as 2.5 (image, last_frame_image, reference_images up to
        # 9, generate_audio, integer duration up to 15, adaptive aspect), so
        # src/replicate.py translates it unchanged. fal's 2.0 Fast ref2v takes
        # no video, so no camera clip is lost. Read off the model page's
        # billingConfig and input schema that day.
        "hosts": {"replicate": {"model": "bytedance/seedance-2.0-fast",
                                "prices": {"480p": 0.07, "720p": 0.15},
                                "checked": "2026-12-30",
                                "source": "https://replicate.com/bytedance/seedance-2.0-fast"}},
        "platform": "seedance",
        "checked": "2026-10-27",
        "source": "https://fal.ai/models/bytedance/seedance-2.0/fast/image-to-video/api",
    },
    # 720p reads $0.3034/s and 1080p $0.682/s on the text-to-video rate
    # card ("with audio"); the image-to-video page quotes $0.3024/s flat.
    # The higher of the two is the one priced, so a quote is never under
    # the invoice. 1080p is the premium band (providers.BANDS).
    "seedance2": {
        "t2v": "bytedance/seedance-2.0/text-to-video",
        "i2v": "bytedance/seedance-2.0/image-to-video",
        "params": ("duration", "resolution", "aspect_ratio"),
        "durations": (4, 15),
        "duration_wire": "str",
        "resolutions": ("480p", "720p", "1080p"),
        "default_resolution": "720p",
        # 480p by the same token rule at $0.014 per 1,000 (2026-10-27)
        "prices": {"480p": 0.1443, "720p": 0.3034, "1080p": 0.682},
        # A SECOND HOST (2026-12-30, as on 2.5): Replicate's
        # bytedance/seedance-2.0 is $0.08 / $0.18 / $0.45 a second at 480p /
        # 720p / 1080p with no video input, against fal's $0.1443 / $0.3034 /
        # $0.682 (34-45% less). Unlike 2.5, Replicate has 2.0 at 1080p, so
        # every tier moves; a camera reference clip (fal's video field) then
        # has no tier to ride and camera.mode() falls back to a guided move.
        # Read off the model page's billingConfig and input schema that day.
        "hosts": {"replicate": {"model": "bytedance/seedance-2.0",
                                "prices": {"480p": 0.08, "720p": 0.18, "1080p": 0.45},
                                "checked": "2026-12-30",
                                "source": "https://replicate.com/bytedance/seedance-2.0"}},
        "platform": "seedance",
        "checked": "2026-10-27",
        "source": "https://fal.ai/models/bytedance/seedance-2.0/text-to-video",
    },
    # Seedance 2.5 (added 2026-10-06, Mike's call: the Seedance page is the
    # 2.5 page). Read off the model page's rate card and the /api schema
    # that day: 4-30 s a clip as a string enum ("auto" or "4".."30" -- we
    # always send a number), 480p/720p/1080p, audio generated with the
    # picture by default and included in the rate ("720p with audio
    # ~$0.4730 / second"; 480p $0.2205, 1080p $1.164 -- fal's own Aug-13
    # comparison still listed 2.5 as 480p/720p only, the schema and rate
    # card today carry 1080p). No fast tier exists for 2.5. 1080p is the
    # premium band (providers.BAND_BY_FRAME), as on 2.0. image_url is the
    # start frame; `end_image_url` and the reference-to-video endpoint
    # (`image_urls`, up to 30) are not wired.
    "seedance2.5": {
        "t2v": "bytedance/seedance-2.5/text-to-video",
        "i2v": "bytedance/seedance-2.5/image-to-video",
        "params": ("duration", "resolution", "aspect_ratio"),
        "durations": (4, 30),
        "duration_wire": "str",
        "resolutions": ("480p", "720p", "1080p"),
        "default_resolution": "720p",
        "prices": {"480p": 0.2205, "720p": 0.4730, "1080p": 1.164},
        # A SECOND HOST (2026-11-02, src/replicate.py): Replicate resells
        # ByteDance at ByteDance's own rate, half of fal's, with no 1080p.
        # host_for() sends a 480p / 720p render there; price_per_second
        # prices whichever host renders. Read off replicate.com/bytedance/
        # seedance-2.5 (no video input) and its schema that day.
        "hosts": {"replicate": {"model": "bytedance/seedance-2.5",
                                "prices": {"480p": 0.1028, "720p": 0.2312},
                                "checked": "2026-11-02",
                                "source": "https://replicate.com/bytedance/seedance-2.5"}},
        "platform": "seedance",
        "checked": "2026-10-06",
        "source": "https://fal.ai/models/bytedance/seedance-2.5/image-to-video",
    },
    # Veo 3.1 through fal (2026-09-26). It was deliberately absent while
    # src/veo.py owned the platform on the Gemini key -- two adapters, one
    # daily cap, two invoices. veo.py is gone, so fal is the one door to it.
    # $0.40/s at 720p or 1080p WITH audio, which is the endpoint's default
    # (generate_audio: true); $0.20/s without. Audio is what Veo is bought
    # for, so the audio rate is the one priced. Durations are an enum with a
    # unit ("4s"/"6s"/"8s"). 4k ($0.60/s) is left out on purpose.
    "veo3.1": {
        "t2v": "fal-ai/veo3.1",
        "i2v": "fal-ai/veo3.1/image-to-video",
        "params": ("duration", "resolution", "aspect_ratio", "negative_prompt"),
        "durations": (4, 8),
        "duration_values": (4, 6, 8),
        "duration_wire": "seconds",
        "resolutions": ("720p", "1080p"),
        "default_resolution": "720p",
        "prices": {"720p": 0.40, "1080p": 0.40},
        "platform": "veo",
        "checked": "2026-09-26",
        "source": "https://fal.ai/models/fal-ai/veo3.1/image-to-video",
    },
    # Veo 3.1 Fast (added 2026-11-02, Mike: make Veo competitive; the cheap
    # Veo for drafts and first passes). Read that day off both endpoints'
    # queue OpenAPI schemas (fal.ai/api/openapi/queue/openapi.json
    # ?endpoint_id=...): the same inputs as Veo 3.1 -- duration "4s"/"6s"/
    # "8s", resolution 720p / 1080p / 4k, aspect_ratio 16:9 / 9:16 ("auto"
    # on image-to-video), generate_audio on by default, prompt up to 20,000.
    # fal's pricing API and model page: $0.15/s with audio ($0.10 without)
    # at 720p or 1080p; 4k ($0.35/s) is left out, as on Veo 3.1.
    "veo3.1-fast": {
        "t2v": "fal-ai/veo3.1/fast",
        "i2v": "fal-ai/veo3.1/fast/image-to-video",
        "params": ("duration", "resolution", "aspect_ratio", "negative_prompt"),
        "durations": (4, 8),
        "duration_values": (4, 6, 8),
        "duration_wire": "seconds",
        "resolutions": ("720p", "1080p"),
        "default_resolution": "720p",
        "prices": {"720p": 0.15, "1080p": 0.15},
        "platform": "veo",
        "checked": "2026-11-02",
        "source": "https://fal.ai/models/fal-ai/veo3.1/fast/image-to-video",
    },
    # Grok Imagine Video 1.5 and 1.5 Lite (added 2026-10-23, Mike: "grok
    # imagine is available on fal"). xAI's OWN namespace on fal (`xai/`, not
    # a relay), read that day off fal's model listing (api.fal.ai/v1/models
    # ?q=grok) and each endpoint's queue OpenAPI schema
    # (fal.ai/api/openapi/queue/openapi.json?endpoint_id=<id>): duration is
    # an INTEGER 1-15 (no enum), resolution 480p / 720p / 1080p (fal's
    # default 720p, the house default too), aspect_ratio on text-to-video
    # only (16:9 4:3 3:2 1:1 2:3 3:4 9:16), the start frame is `image_url`,
    # sound is generated with the picture. Rates are the model pages' rate
    # cards (fal's pricing API answers a placeholder $0.01/unit): 1.5 is
    # $0.08 / $0.14 / $0.25 a second, Lite $0.02 / $0.03 / $0.14. Image-to-
    # video adds $0.01 per input image: `start_frame_usd` (2026-11-02; it
    # used to be left to MARKUP), priced on the Video page and held with the
    # clip (estimate_cost `start_frame`). `enable_safety_checker` stays
    # at fal's default (on) and is never sent. The reference-to-video
    # endpoints (`reference_image_urls`, 720p max) and the 1.0 edit /
    # extend routes exist and are not wired.
    "grok1.5": {
        "t2v": "xai/grok-imagine-video/v1.5/text-to-video",
        "i2v": "xai/grok-imagine-video/v1.5/image-to-video",
        "params": ("duration", "resolution", "aspect_ratio"),
        "durations": (1, 15),
        "duration_wire": "int",
        "resolutions": ("480p", "720p", "1080p"),
        "default_resolution": "720p",
        "prices": {"480p": 0.08, "720p": 0.14, "1080p": 0.25},
        "start_frame_usd": 0.01,
        "platform": "grok",
        "checked": "2026-10-23",
        "source": "https://fal.ai/models/xai/grok-imagine-video/v1.5/text-to-video",
    },
    "grok1.5-lite": {
        "t2v": "xai/grok-imagine-video/v1.5/lite/text-to-video",
        "i2v": "xai/grok-imagine-video/v1.5/lite/image-to-video",
        "params": ("duration", "resolution", "aspect_ratio"),
        "durations": (1, 15),
        "duration_wire": "int",
        "resolutions": ("480p", "720p", "1080p"),
        "default_resolution": "720p",
        "prices": {"480p": 0.02, "720p": 0.03, "1080p": 0.14},
        "start_frame_usd": 0.01,
        "platform": "grok",
        "checked": "2026-10-23",
        "source": "https://fal.ai/models/xai/grok-imagine-video/v1.5/lite/text-to-video",
    },
    # FLUX 3.1 Video (added 2026-12-15, the model watch's 2026-12-10 digest;
    # Mike's go-ahead). Black Forest Labs' own namespace again, read that day
    # off the queue OpenAPI schemas and model-page rate cards: duration an
    # INTEGER 5-20 (or "auto", never sent), aspect_ratio on text-to-video,
    # `image_url` the start frame, sound made with the picture (no switch)
    # and in the rate. 720p is the native render; 1080p, 1440p and 2160p are
    # that render put through fal's video upscaler. $0.12 / $0.22 / $0.28 /
    # $0.41 a second. fal's pages carry 50% off until 2026-12-23 08:00 UTC,
    # then 25% off until 2027-01-06 08:00 UTC, and its pricing API answers
    # the discounted $0.06; the FULL rate is the one priced, so no quote is
    # under the invoice when the offer ends. NOT wired: reference-to-video
    # (up to 8 references), which bills a HIGHER card ($0.13 / $0.23 / $0.30
    # / $0.44) than REF2V's rows can say, and the Fast tier.
    "flux3.1-video": {
        "t2v": "blackforestlabs/flux-3.1/text-to-video",
        "i2v": "blackforestlabs/flux-3.1/image-to-video",
        "params": ("duration", "resolution", "aspect_ratio"),
        "durations": (5, 20),
        "duration_wire": "int",
        "resolutions": ("720p", "1080p", "1440p", "2160p"),
        "default_resolution": "720p",
        "prices": {"720p": 0.12, "1080p": 0.22, "1440p": 0.28, "2160p": 0.41},
        "platform": "flux",
        "checked": "2026-12-15",
        "source": "https://fal.ai/models/blackforestlabs/flux-3.1/text-to-video",
    },
}

for _key, _spec in VIDEO_MODELS.items():
    _spec["prices"] = _price_env(_key, _spec["prices"])

# --------------------------------------------------------------------------
# SLOT MODELS (2026-10-22, group 6 checkbox 4 of
# docs/tasks/task-overnight-2026-10-22.md; docs/tasks/task-vesper-v2.md).
# A slot is a row with the table's shape plus a flag and a routing rule.
# It joins VIDEO_MODELS only when ALL of these hold: its flag is not
# parked (PHANTRA_KLING_4=0 parks it; unset or 1 is on), both endpoint
# ids are filled in, and a per-second price is published for every
# resolution. Ids or prices of None keep it off the table whatever the
# flag says (`slot_ready`), so a slot can be written ahead of its API.
# Mike's call: never routed through a reseller or a third-party relay --
# the ids below are fal's official endpoints or nothing.
#
# Kling 4.0 FILLED 2026-10-22, the day fal's API opened (fal's own page
# copy still said "coming soon" that morning; the queue schema at
# fal.ai/api/openapi/queue/openapi.json?endpoint_id=<id> answered for
# both ids, and fal's model listing carried the price): duration is an
# INTEGER 3-30, resolution 720p or 1080p (fal's own default is 1080p; the
# studio's is 720p by the house rule, 1080p on the card), aspect_ratio
# 16:9 / 9:16 / 1:1 / 21:9 on text-to-video (image-to-video takes the
# start frame's shape), `multi_prompt` per-shot prompts exist but are not
# sent (the studio's timed shots are its own), stereo sound is the
# model's. $0.157/s at 720p, $0.235/s at 1080p.
# --------------------------------------------------------------------------
SLOT_FLAGS: dict[str, str] = {"kling4": "PHANTRA_KLING_4"}
SLOTS: dict[str, dict] = {
    "kling4": {
        "label": "Kling 4.0",
        "blurb": "Kling's newest: single takes up to 30 seconds, stereo sound, strong on people.",
        "platform": "kling",
        # fal's official endpoint ids (2026-10-22)
        "t2v": "kling/v4/text-to-video",
        "i2v": "kling/v4/image-to-video",
        # the start frame's field (2026-10-27, the queue schema: required
        # `start_image_url`, no `image_url`); every i2v came back 422
        "image_field": "start_image_url",
        "params": ("duration", "resolution", "aspect_ratio"),
        "durations": (3, 30),
        "duration_wire": "int",
        "resolutions": ("720p", "1080p"),
        # the house rule (tests/test_providers.py): a model that offers 720p
        # defaults to it, and 1080p is one pick away on the card
        "default_resolution": "720p",
        # USD per second by resolution, fal's listing 2026-10-22
        "prices": {"720p": 0.157, "1080p": 0.235},
        "available": True,
        "checked": "2026-10-22",
        "source": "https://fal.ai/models/kling/v4/image-to-video/api",
        # the rules the model menu / recommend path apply once it is ready:
        # a single continuous shot of 15-30s, or a scene held to 3+ references
        "routing": {"single_shot_seconds": (15, 30), "reference_heavy": 3},
    },
}
# the keys a slot carries that a VIDEO_MODELS row does not
_SLOT_ONLY = ("label", "blurb", "available", "routing")


def slot_enabled(key: str) -> bool:
    """Whether the slot's flag allows it: on unless PARKED with
    PHANTRA_KLING_4=0 (2026-10-22: the flag flipped from opt-in to opt-out
    the day the API opened). Enabled is not ready: see slot_ready."""
    env = SLOT_FLAGS.get(key)
    return bool(env) and os.environ.get(env, "1").strip() != "0"


def slot_ready(key: str) -> bool:
    """Flag on AND both endpoint ids filled AND a positive price for every
    resolution. Anything less, and the model is offered nowhere."""
    spec = SLOTS.get(key)
    if not spec or not slot_enabled(key):
        return False
    prices = spec.get("prices")
    if not spec.get("t2v") or not spec.get("i2v") or not isinstance(prices, dict):
        return False
    return all(isinstance(prices.get(r), (int, float)) and prices.get(r) > 0
               for r in spec.get("resolutions") or ()) and bool(spec.get("resolutions"))


def ready_slots() -> list[str]:
    return [k for k in SLOTS if slot_ready(k)]


def slot_routing(key: str) -> Optional[dict]:
    """The routing rules of a READY slot, else None."""
    return dict(SLOTS[key]["routing"]) if slot_ready(key) and SLOTS[key].get("routing") else None


def enable_slots() -> list[str]:
    """Put every ready slot on VIDEO_MODELS (as a table row: the slot-only
    keys left off, `available` implied). Returns the keys added. Run at
    import; a test that fills a slot in calls it again, and disable_slots
    after."""
    added = []
    for key, spec in SLOTS.items():
        if slot_ready(key) and key not in VIDEO_MODELS:
            row = {k: v for k, v in spec.items() if k not in _SLOT_ONLY}
            row["prices"] = _price_env(key, dict(row["prices"]))
            VIDEO_MODELS[key] = row
            added.append(key)
    return added


def disable_slots() -> list[str]:
    """Take every slot off VIDEO_MODELS. Returns the keys removed."""
    removed = [k for k in SLOTS if k in VIDEO_MODELS]
    for key in removed:
        del VIDEO_MODELS[key]
    return removed


enable_slots()

MODELS = tuple(VIDEO_MODELS)
DEFAULT_MODEL = os.environ.get("FAL_MODEL", "ltx2.3")
DEFAULT_DURATION = 5
# The platform vertical, shot.HOUSE_ASPECT's shape. Sent only on
# text-to-video: on image-to-video every one of these models takes the
# frame from the source image, and declaring a conflicting ratio beside a
# 9:16 keyframe is a fight the image wins or the request loses.
DEFAULT_ASPECT = "9:16"

# The frames each model takes on TEXT-TO-VIDEO, read 2026-10-22 off fal's
# queue OpenAPI schema for every `t2v` id above (and the Kling 4.0 slot's):
# fal.ai/api/openapi/queue/openapi.json?endpoint_id=<t2v id>. The direct
# Video page (src/direct.py) offers exactly these and refuses anything
# else -- with a start frame the model takes the picture's shape and none
# is sent (build_body). Left out on purpose: Wan's "adaptive" and
# Seedance's "auto", which are not a frame a person picks. LTX and Veo
# take only the two platform shapes; 21:9 is Seedance's and Kling 4.0's.
# tests/test_direct.py fails a VIDEO_MODELS row (or slot) missing here.
T2V_ASPECTS: dict[str, tuple[str, ...]] = {
    "ltx2.3": ("16:9", "9:16"),
    "ltx2.5-fast": ("16:9", "9:16"),
    "ltx2.5": ("16:9", "9:16"),
    "wan3": ("16:9", "9:16", "1:1", "4:3", "3:4"),
    "happy-wan": ("16:9", "9:16", "1:1", "4:3", "3:4", "21:9"),
    "happy-wan-prime": ("16:9", "9:16", "1:1", "4:3", "3:4", "21:9"),
    "kling3-turbo-pro": ("16:9", "9:16", "1:1"),
    "seedance2-fast": ("16:9", "9:16", "1:1", "4:3", "3:4", "21:9"),
    "seedance2": ("16:9", "9:16", "1:1", "4:3", "3:4", "21:9"),
    "seedance2.5": ("16:9", "9:16", "1:1", "4:3", "3:4", "21:9"),
    "veo3.1": ("16:9", "9:16"),
    "veo3.1-fast": ("16:9", "9:16"),
    "grok1.5": ("16:9", "9:16", "1:1", "4:3", "3:4", "3:2", "2:3"),
    "grok1.5-lite": ("16:9", "9:16", "1:1", "4:3", "3:4", "3:2", "2:3"),
    "kling4": ("16:9", "9:16", "1:1", "21:9"),
    "flux3.1-video": ("16:9", "9:16", "1:1", "4:3", "3:4", "21:9"),
}


# THE PROMPT EACH MODEL TAKES (2026-10-25), read off the same queue OpenAPI
# schemas (the `maxLength` on `prompt`, text- and image-to-video alike). A
# prompt past it is REFUSED by the door, never cut. Seedance's schemas set no
# limit; PROMPT_MAX_UNSET guards a paste there (Higgsfield's best clip was
# 6,487 characters -- the old house cap of 4,000 refused it).
PROMPT_MAX: dict[str, int] = {
    "ltx2.3": 5000, "ltx2.5-fast": 5000, "ltx2.5": 5000,
    "wan3": 20000, "kling3-turbo-pro": 3072, "veo3.1": 20000, "veo3.1-fast": 20000,
    "grok1.5": 4096, "grok1.5-lite": 4096, "kling4": 26000,
    "happy-wan": 25000, "happy-wan-prime": 25000,
}
PROMPT_MAX_UNSET = 10000


def prompt_max(model: str) -> int:
    return PROMPT_MAX.get(model, PROMPT_MAX_UNSET)


# REFERENCE-TO-VIDEO (2026-10-25, the render test: Higgsfield's best clip was
# held to three pictures -- a storyboard, the character and the real app
# screens -- and our Video door took one start frame). Read that day off each
# endpoint's queue schema and model page; pictures from the person (audio
# references exist and are not wired). Video references are wired for ONE
# use, 2026-11-03: the camera move's reference clip (src/camera.py) --
# `video_field` / `video_max` read off the 2.5 and 2.0 schemas that day
# (2.5: up to 10 clips of 1.8-30.2 s, 30.2 s in all; 2.0: up to 3, 2-15 s
# in all, 480-720p), named @Video1.. in the prompt. Kling 4.0 takes
# video_urls too, but its page does not say it follows a reference's
# camera, so it lists none. The person names a picture in the
# prompt by its tag (`tag`, numbered from `tag_from`). Every row is the
# model's own per-second price; Grok adds $0.01 a picture and renders 480p or
# 720p only with references. Kling 4.0's row counts only while its slot is
# on VIDEO_MODELS.
REF2V: dict[str, dict] = {
    "seedance2.5": {"endpoint": "bytedance/seedance-2.5/reference-to-video",
                    "field": "image_urls", "max": 30, "tag": "@Image{n}", "tag_from": 1,
                    "video_field": "video_urls", "video_max": 10},
    "seedance2": {"endpoint": "bytedance/seedance-2.0/reference-to-video",
                  "field": "image_urls", "max": 9, "tag": "@Image{n}", "tag_from": 1,
                  "video_field": "video_urls", "video_max": 3},
    "seedance2-fast": {"endpoint": "bytedance/seedance-2.0/fast/reference-to-video",
                       "field": "image_urls", "max": 9, "tag": "@Image{n}", "tag_from": 1},
    "kling4": {"endpoint": "kling/v4/reference-to-video",
               "field": "image_urls", "max": 10, "tag": "@Image{n}", "tag_from": 1},
    "grok1.5": {"endpoint": "xai/grok-imagine-video/v1.5/reference-to-video",
                "field": "reference_image_urls", "max": 7, "tag": "<IMAGE_{n}>", "tag_from": 0,
                "resolutions": ("480p", "720p"), "per_image_usd": 0.01},
    # Wan 3.0 (added 2026-11-02, read off fal's llms.txt for the endpoint
    # that day): up to 10 pictures as `reference_image_urls`, named in the
    # prompt by position ("the subject in Image 1"), billed at the same
    # per-second rate as the image-to-video row ($0.05/$0.10/$0.20). Video
    # and audio references exist on the endpoint and are not wired.
    # https://fal.ai/models/alibaba/wan-3.0/reference-to-video/llms.txt
    "wan3": {"endpoint": "alibaba/wan-3.0/reference-to-video",
             "field": "reference_image_urls", "max": 10, "tag": "Image {n}", "tag_from": 1},
}


def ref_spec(model: str) -> Optional[dict]:
    """The model's reference-to-video row, or None (it takes one start frame)."""
    return REF2V.get(model) if model in VIDEO_MODELS else None


def ref_max(model: str) -> int:
    spec = ref_spec(model)
    return spec["max"] if spec else 0


def ref_tags(model: str, n: int) -> list[str]:
    """What the person writes in the prompt to name each of `n` pictures."""
    spec = ref_spec(model)
    if not spec:
        return []
    return [spec["tag"].format(n=spec["tag_from"] + i) for i in range(n)]


def shot_aspect(shot: dict, model: str) -> str:
    """The frame a scene was written for (`shot["ratio"]`, the composer's
    Frame pick) when `model` draws it on text or references, else the
    platform vertical. Sent only where no start frame goes (build_body)."""
    ratio = (shot or {}).get("ratio")
    return ratio if ratio in t2v_aspects(model) else DEFAULT_ASPECT


def t2v_aspects(model: str) -> tuple[str, ...]:
    """The frames `model` takes on text-to-video; the platform vertical
    alone for a model nobody has read the schema of yet."""
    return T2V_ASPECTS.get(model) or (DEFAULT_ASPECT,)

# The bridge that wakes the dormant four: shot.PLATFORMS name -> the model
# a shot planned for that platform renders on. `connector(name)` binds
# this module to one of these, and orchestrator.generate_render maps the
# uppercase tool names onto those bindings. Keep the choice CHEAPEST-
# CREDIBLE per family: the platform is the creative decision shootgen
# already made, the model within it is ours.
PLATFORM_MODELS: dict[str, str] = {
    "kling": "kling3-turbo-pro",
    "ltx": "ltx2.3",
    "wan": "wan3",
    "seedance": "seedance2-fast",
    # Veo through fal since 2026-09-26: the platform survived veo.py.
    "veo": "veo3.1",
    # Grok Imagine through fal since 2026-10-23: Lite is the family's
    # cheapest-credible, 1.5 is one pick away on the card.
    "grok": "grok1.5-lite",
    # FLUX 3.1 Video through fal since 2026-12-15, the family's one clip model.
    "flux": "flux3.1-video",
}
# What generations_today() counts for the FAL daily cap: every tool name
# this adapter can write. NOT "fal" -- a row is logged under the platform
# that rendered it, so the cap has to sum the platforms rather than read
# one label. The image tool name is deliberately outside this set (see the
# module docstring's IMAGES note).
VIDEO_LOG_TOOLS = tuple(sorted(PLATFORM_MODELS))

# Platforms whose clips go out WITHOUT timeline.MOTION_DIRECTIVE on top
# (2026-10-23, Mike's call after the first Grok renders). The directive is
# the house rule for every other model; a platform joins this set only on
# evidence that its own prompt guidance contradicts it.
DIRECTIVE_OFF_PLATFORMS: frozenset[str] = frozenset({"grok"})

# THE IMAGE MODELS (widened 2026-10-04, Mike's call: "images don't just
# pull from nano banana, they use fal.ai and can choose between different
# image models"). One table, the composer's picker is a PROJECTION of it
# (app/api.py /image-models), the same rule as providers.render_options.
#
# Per entry: `endpoint` draws from text; `edit` (when the model has one)
# takes the composer's references as `image_urls` and is used whenever a
# send carries any -- a model with no `edit` renders text-only and the
# result says the references were not used, which is better than a
# silently dropped can. `size` says how the model wants the frame:
# "wh" = an {width, height} image_size object, "aspect" = an aspect_ratio
# string, "enum" = fal's named sizes. Priced per MEGAPIXEL (FLUX) or per
# image; `image_usd` is the one reader.
#
# PRICES ARE DATED. flux-pro1.1 was read off its /api page on 2026-09-08.
# The four added on 2026-10-04 were first written from memory (fal.ai was
# unreachable from the build session) and VERIFIED the same day against
# each model's fal page as surfaced by web search -- the page text, not
# the live /api schema, so the ids, prices and the `image_urls` field are
# confirmed and the exact input-schema shapes are what the pages describe.
# FLUX.2 Pro was the one correction: it bills $0.03 for the FIRST output
# megapixel and $0.015 for every further megapixel of input AND output, so
# a reference-image edit costs more than a text draw --
# `usd_per_extra_megapixel` carries that, and image_usd counts each
# reference as one megapixel (their real size is not known at pricing
# time; one megapixel is the common case for a bin photo).
IMAGE_MODELS: dict[str, dict] = {
    "flux-pro1.1": {
        "label": "FLUX 1.1 Pro",
        "note": "Sharp, fast, the default. Text-only (no reference input).",
        "endpoint": "fal-ai/flux-pro/v1.1",
        "edit": None,
        # `image_size` as {width, height}: the schema has no width/height
        # fields, and with them every still came back at fal's default
        # landscape_4_3 whatever frame was picked (2026-10-27, read off the
        # queue OpenAPI schema)
        "size": "wh",
        "params": ("image_size", "seed"),
        "usd_per_megapixel": 0.04,
        "checked": "2026-10-27 (queue OpenAPI: image_size, default landscape_4_3)",
        "source": "https://fal.ai/models/fal-ai/flux-pro/v1.1",
    },
    "flux2-pro": {
        "label": "FLUX.2 Pro",
        "note": "FLUX's newest; takes up to 8 reference images.",
        "endpoint": "fal-ai/flux-2-pro",
        "edit": "fal-ai/flux-2-pro/edit",
        "size": "wh",
        "params": ("image_size", "seed"),
        # $0.03 for the first output megapixel, $0.015 per extra megapixel
        # of input and output, rounded up (the page's own example: a
        # 1920x1080 draw is $0.045)
        "usd_per_megapixel": 0.03,
        "usd_per_extra_megapixel": 0.015,
        "checked": "2026-10-04 (fal model page via search)",
        "source": "https://fal.ai/models/fal-ai/flux-2-pro",
    },
    # FLUX 3.1 Image and its Fast tier (added 2026-12-08, the model watch's
    # 2026-12-04 digest; Mike's go-ahead). Black Forest Labs' OWN namespace
    # on fal (`blackforestlabs/`, not fal-ai/), read that day off the four
    # queue OpenAPI schemas and model-page rate cards: `aspect_ratio` as a
    # string (every composer frame is on its list, plus 2:1 7:5 5:7 1:2),
    # `resolution` 1k / 2k / 4k left at fal's default 1k, output already
    # jpeg. Billed per image by resolution only -- 1K $0.03 (Fast $0.015),
    # 2K $0.06 ($0.04), 4K $0.28 ($0.11) -- and references to `/edit-image`
    # (`image_urls`, up to 10) do not change it. `bounding_boxes` (layout
    # control), prompt expansion (off by default) and safety_tolerance are
    # not sent.
    "flux3.1": {
        "label": "FLUX 3.1",
        "note": "Black Forest Labs' newest; detailed, lifelike textures, takes up to 10 references.",
        "endpoint": "blackforestlabs/flux-3.1/text-to-image",
        "edit": "blackforestlabs/flux-3.1/edit-image",
        "size": "aspect",
        "max_references": 10,
        "params": ("aspect_ratio",),
        "usd_per_image": 0.03,
        "checked": "2026-12-08 (fal page + queue OpenAPI: 1K $0.03, 2K $0.06, 4K $0.28; refs free)",
        "source": "https://fal.ai/models/blackforestlabs/flux-3.1/text-to-image",
    },
    "flux3.1-fast": {
        "label": "FLUX 3.1 Fast",
        "note": "FLUX 3.1's quick tier at half the price; up to 10 references.",
        "endpoint": "blackforestlabs/flux-3.1/fast/text-to-image",
        "edit": "blackforestlabs/flux-3.1/fast/edit-image",
        "size": "aspect",
        "max_references": 10,
        "params": ("aspect_ratio",),
        "usd_per_image": 0.015,
        "checked": "2026-12-08 (fal page + queue OpenAPI: 1K $0.015, 2K $0.04, 4K $0.11; refs free)",
        "source": "https://fal.ai/models/blackforestlabs/flux-3.1/fast/text-to-image",
    },
    "nano-banana-pro": {
        # named by the model, never the host (Mike, 2026-11-02); beside the
        # direct Gemini route the picker reads it "Nano Banana Pro · alt"
        # (model_menu.ALT)
        "label": "Nano Banana Pro",
        "note": "Gemini's image model on a second route; strong on references and text.",
        "endpoint": "fal-ai/nano-banana-pro",
        "edit": "fal-ai/nano-banana-pro/edit",
        "size": "aspect",
        # fal's default is png; the studio files every still as a .jpg
        "output_format": "jpeg",
        "min_prompt": 3,
        "params": ("aspect_ratio", "resolution"),
        "usd_per_image": 0.15,
        "checked": "2026-10-04 (fal page via search: 1K/2K $0.15; 4K $0.30, not offered here)",
        "source": "https://fal.ai/models/fal-ai/nano-banana-pro",
    },
    # Nano Banana 3 (added 2026-12-15 beside Pro, the model watch's 2026-12-09
    # digest; Mike's go-ahead). NOTE THE NAMESPACE: `google/`, not fal-ai/.
    # Read that day off the queue OpenAPI schemas and fal's model page:
    # `aspect_ratio` as a string (every composer frame is on its list),
    # `resolution` 1K / 2K / 4K / 8K left at the default 1K. fal bills it BY
    # TOKEN: $35.294 per million image tokens, $8.823 text and thinking,
    # $1.764 input. Google's price page puts a 1K still at 1,120 image
    # tokens, so the picture is $0.0395; the $0.05 held here leaves room for
    # about 1,190 thinking tokens at fal's default `medium` level. That room is an
    # ESTIMATE: check the first real invoices. A reference is priced at
    # 1,120 input tokens, $0.002 (`usd_per_reference`). Up to 14 references
    # (Google's image guide; fal's schema sets no limit). `background`
    # (transparent PNG), web search and the layer / SVG endpoints exist and
    # are not wired.
    "nano-banana-3": {
        "label": "Nano Banana 3",
        "note": "Google's newest image model; precise edits and text, takes up to 14 references.",
        "endpoint": "google/nano-banana-3",
        "edit": "google/nano-banana-3/edit",
        "size": "aspect",
        # fal's default is png; the studio files every still as a .jpg
        "output_format": "jpeg",
        "min_prompt": 3,
        "max_references": 14,
        "params": ("aspect_ratio", "resolution"),
        "usd_per_image": 0.05,
        "usd_per_reference": 0.002,
        "checked": "2026-12-15 (fal page + queue OpenAPI: by token; a 1K still $0.0395 plus thinking)",
        "source": "https://fal.ai/models/google/nano-banana-3",
    },
    # Seedream 4.5 replaced 4.0 on 2026-10-08 (Mike: "upgrade those models
    # in my python with fal"), read off the queue OpenAPI schema that day.
    # Its floor is ~3.7 megapixels (width and height 1920-4096, or a total
    # between 2560x1440 and 4096x4096), so the composer's ~1MP frames go out
    # doubled (`scale`): 2048x2048 square, 1824x2272 at 4:5, all inside the
    # bounds. Flat per image whatever the size, references to the edit
    # endpoint as `image_urls` (up to 10).
    "seedream4.5": {
        "label": "Seedream 4.5",
        "note": "ByteDance; photographic, about 4 megapixels, generates and edits with up to 10 references.",
        "endpoint": "fal-ai/bytedance/seedream/v4.5/text-to-image",
        "edit": "fal-ai/bytedance/seedream/v4.5/edit",
        "size": "wh",
        "scale": 2,
        "max_references": 10,
        "params": ("image_size", "seed"),
        "usd_per_image": 0.04,
        "checked": "2026-10-08 (fal page + queue OpenAPI: $0.04/image; image_size 2560x1440..4096x4096)",
        "source": "https://fal.ai/models/fal-ai/bytedance/seedream/v4.5/text-to-image",
    },
    # Seedream 5.5 (added 2026-12-08 beside 4.5, the model watch's 2026-11-12
    # digest; Mike's go-ahead). NOTE THE NAMESPACE: `bytedance/seedream/
    # v5.5/...`, no fal-ai/ prefix. Read that day off the queue OpenAPI
    # schemas and model-page rate cards: `image_size` {width, height} with
    # a total between 921,600 and 8,294,400 pixels; billed per output by
    # pixel tier -- $0.03 to 2,601,123 px, $0.0525 to 4,624,220, $0.1185 to
    # 8,294,400 -- and the edit adds $0.012 per input image
    # (`usd_per_reference`). Sent doubled (`scale`, 4.5's ~4 megapixels:
    # 2048x2048 square, 3072x1312 at 21:9, every frame inside the $0.0525
    # tier). References to `/edit` as `image_urls`, up to 10. fal's default
    # output is png; the studio files every still as .jpg. `background`
    # (transparent PNG) exists and is not wired.
    "seedream5.5": {
        "label": "Seedream 5.5",
        "note": "ByteDance's newest; photographic, about 4 megapixels, generates and edits with up to 10 references.",
        "endpoint": "bytedance/seedream/v5.5/text-to-image",
        "edit": "bytedance/seedream/v5.5/edit",
        "size": "wh",
        "scale": 2,
        "output_format": "jpeg",
        "max_references": 10,
        "params": ("image_size",),
        "usd_per_image": 0.0525,
        "usd_per_reference": 0.012,
        "checked": "2026-12-08 (fal page + queue OpenAPI: $0.0525 to 4,624,220 px; +$0.012 per input image)",
        "source": "https://fal.ai/models/bytedance/seedream/v5.5/text-to-image",
    },
    "gpt-image-2": {
        "label": "GPT Image 2",
        "note": "OpenAI's image model; strong on text and instructions, takes up to 16 references.",
        # the OPENAI namespace, not fal-ai/ (the Wan / Seedance lesson)
        "endpoint": "openai/gpt-image-2",
        "output_format": "jpeg",       # fal's default is png; filed as .jpg
        "edit": "openai/gpt-image-2/edit",
        # three named sizes, priced each, and the PIXEL BUDGET for the frame
        # actually sent (`named_dims`: the aspect's true shape, 2026-10-24);
        # `quality` is sent explicitly at medium -- fal's default is high,
        # four times the price
        "size": "named",
        "sizes": {"square": "1024x1024", "portrait": "1024x1536", "landscape": "1536x1024"},
        "quality": "medium",
        "max_references": 16,
        "params": ("image_size", "quality"),
        "usd_by_size": {"1024x1024": 0.053, "1024x1536": 0.042, "1536x1024": 0.042},
        "checked": ("2026-10-04 (fal page via search: medium 1024x1024 $0.053, 1024x1536 "
                    "$0.042; 1536x1024 assumed the same as its portrait twin -- re-check)"),
        "source": "https://fal.ai/models/openai/gpt-image-2",
    },
    # GPT Image 2.5 (added 2026-10-08, Mike: "swap out the gpt 2 page with
    # the gpt image 2.5 page"), two variants read off fal's queue OpenAPI
    # schemas and model pages that day: Flare, "OpenAI's default image model
    # ... fast, high-quality generation", and Sunburst, its "precision-
    # focused" sibling "with extra fidelity on intricate detail". Same wire
    # as each other: `image_size` as {width, height}, `quality` low..max
    # (sent at high -- 1024x1024 high is $0.05268 on both; other sizes bill
    # by tokens, so the hold is a rounded-up $0.06), references to `/edit`
    # as `image_urls` up to 16, `background` transparent on request (not
    # wired). xhigh and max exist and are not offered. GPT Image 2 stays as
    # the older sibling.
    "gpt-image-2.5-flare": {
        "label": "GPT Image 2.5 Flare",
        "note": "OpenAI's fast default; text, layouts and edits, up to 16 references.",
        "endpoint": "openai/gpt-image-2.5/flare/text-to-image",
        "output_format": "jpeg",       # fal's default is png; filed as .jpg
        "edit": "openai/gpt-image-2.5/flare/edit",
        "size": "wh",
        "quality": "high",
        "max_references": 16,
        "params": ("image_size", "quality"),
        "usd_per_image": 0.06,
        "checked": "2026-10-08 (fal page + queue OpenAPI: 1024x1024 high $0.05268, token-billed by size)",
        "source": "https://fal.ai/models/openai/gpt-image-2.5/flare/text-to-image",
    },
    "gpt-image-2.5-sunburst": {
        "label": "GPT Image 2.5 Sunburst",
        "note": "OpenAI's precision tier; fine detail and identity kept across edits, up to 16 references.",
        "endpoint": "openai/gpt-image-2.5/sunburst/text-to-image",
        "output_format": "jpeg",       # fal's default is png; filed as .jpg
        "edit": "openai/gpt-image-2.5/sunburst/edit",
        "size": "wh",
        "quality": "high",
        "max_references": 16,
        "params": ("image_size", "quality"),
        "usd_per_image": 0.06,
        "checked": "2026-10-08 (fal page + queue OpenAPI: 1024x1024 high $0.05268, token-billed by size)",
        "source": "https://fal.ai/models/openai/gpt-image-2.5/sunburst/text-to-image",
    },
    # Ideogram 4.5 replaced 3 on 2026-10-08 (same call), read off the queue
    # OpenAPI schema that day: `ideogram/v4.5` (no fal-ai/ prefix), fal's
    # named sizes, `quality` low/medium/high at $0.03/$0.06/$0.22 an image
    # whatever the size -- sent at medium, the old BALANCED price. Prompt
    # expansion (Ideogram's magic prompt) is on by default and left on. Its
    # edit endpoint edits ONE source image (`image_url`, plus up to four
    # `reference_image_urls`), which is not what a composer reference means,
    # so the studio draws on it from text only, as it did on 3.
    "ideogram4.5": {
        "label": "Ideogram 4.5",
        "note": "Graphic, typographic, poster-like. Text-only.",
        "endpoint": "ideogram/v4.5",
        "edit": None,
        # explicit sizes off the schema's list (2026-10-27): its named
        # presets drew 4:5 and 2:3 as 3:4, 5:4 and 3:2 as 4:3. It has no
        # 21:9, so that frame is not offered on it.
        "size": "exact",
        "exact": {"1:1": (1024, 1024), "4:5": (896, 1120), "5:4": (1120, 896),
                  "3:4": (864, 1152), "4:3": (1152, 864), "2:3": (832, 1248),
                  "3:2": (1248, 832), "9:16": (720, 1280), "16:9": (1280, 720)},
        "quality": "medium",
        "params": ("image_size", "quality"),
        "usd_per_image": 0.06,
        "checked": "2026-10-08 (fal page + queue OpenAPI: low $0.03, medium $0.06, high $0.22)",
        "source": "https://fal.ai/models/ideogram/v4.5",
    },
    # Ideogram 4.6 (added 2026-12-08 beside 4.5, the model watch's 2026-11-22
    # digest; Mike's go-ahead), read that day off the queue OpenAPI schema
    # and rate card: `ideogram/v4.6`, explicit sizes at least 256 a side,
    # MULTIPLES OF 32, at most 4096, ratio within 1:6 -- so 4.5's 9:16 row
    # (720x1280) would be refused and is 736x1312 here, and 21:9 is offered
    # (1568x672). `quality` very_low / low / medium / high at $0.008 / $0.03
    # / $0.06 / $0.10 to 2K (4,194,304 px; every frame here is under it),
    # sent at medium as on 4.5. Prompt expansion on by default and left on.
    # Its edit endpoint is the same one-source edit as 4.5's, so the studio
    # draws on it from text only. `background` (transparent) exists and is
    # not wired.
    "ideogram4.6": {
        "label": "Ideogram 4.6",
        "note": "Graphic, typographic, poster-like; Ideogram's newest. Text-only.",
        "endpoint": "ideogram/v4.6",
        "edit": None,
        "size": "exact",
        "exact": {"1:1": (1024, 1024), "4:5": (896, 1120), "5:4": (1120, 896),
                  "3:4": (864, 1152), "4:3": (1152, 864), "2:3": (832, 1248),
                  "3:2": (1248, 832), "9:16": (736, 1312), "16:9": (1312, 736),
                  "21:9": (1568, 672)},
        "quality": "medium",
        "params": ("image_size", "quality"),
        "usd_per_image": 0.06,
        "checked": "2026-12-08 (fal page + queue OpenAPI: very_low $0.008, low $0.03, medium $0.06, high $0.10 to 2K)",
        "source": "https://fal.ai/models/ideogram/v4.6",
    },
}
IMAGE_MODEL_NAMES = tuple(IMAGE_MODELS)
DEFAULT_IMAGE_MODEL = os.environ.get("FAL_IMAGE_MODEL", "flux-pro1.1")
COST_PER_IMAGE_USD = float(
    os.environ.get("FAL_IMAGE_COST_USD",
                   str(IMAGE_MODELS[DEFAULT_IMAGE_MODEL]["usd_per_megapixel"])))
# The composer's aspects as ~1-megapixel frames (multiples of 16, which
# every model here accepts), and fal's named sizes for the one model that
# takes only those. A ratio off this list draws square.
IMAGE_SIZES: dict[str, tuple[int, int]] = {
    "1:1": (1024, 1024), "4:5": (912, 1136), "5:4": (1136, 912),
    "3:4": (880, 1168), "4:3": (1168, 880), "2:3": (832, 1248), "3:2": (1248, 832),
    "9:16": (768, 1360), "16:9": (1360, 768), "21:9": (1536, 656),
}
IMAGE_SIZE_ENUM: dict[str, str] = {
    "1:1": "square_hd", "4:5": "portrait_4_3", "5:4": "landscape_4_3",
    "3:4": "portrait_4_3", "4:3": "landscape_4_3", "2:3": "portrait_4_3",
    "3:2": "landscape_4_3", "9:16": "portrait_16_9", "16:9": "landscape_16_9",
    "21:9": "landscape_16_9",
}
DEFAULT_IMAGE_ASPECT = "1:1"


def image_dims(aspect: Optional[str]) -> tuple[int, int]:
    return IMAGE_SIZES.get(aspect or "", IMAGE_SIZES[DEFAULT_IMAGE_ASPECT])


def image_aspects(model: str) -> tuple[str, ...]:
    """The frames `model` really draws: every composer aspect, except a
    model with a fixed size list (Ideogram), which takes only its own."""
    spec = IMAGE_MODELS.get(model) or {}
    if spec.get("size") == "exact":
        return tuple(a for a in IMAGE_SIZES if a in spec["exact"])
    return tuple(IMAGE_SIZES)


def named_size(spec: dict, aspect: Optional[str]) -> str:
    """A `size: "named"` model's size string for the composer's aspect:
    square, portrait or landscape by the frame's orientation. It is the
    PRICE row and the pixel budget; `named_dims` is what is sent."""
    w, h = image_dims(aspect)
    key = "square" if w == h else "portrait" if h > w else "landscape"
    return spec["sizes"][key]


def named_dims(spec: dict, aspect: Optional[str]) -> tuple[int, int]:
    """The frame a `size: "named"` model is sent: the aspect's TRUE shape at
    no more pixels than its named size (2026-10-24, the render test: "9:16"
    went out as 1024x1536, a 2:3 still, and every clip drawn from it came out
    3:4). fal's GPT Image 2 takes any {width, height} in multiples of 16, so
    the shape is kept and the price row (billed by pixels) still covers it."""
    w, h = image_dims(aspect)
    nw, nh = (int(n) for n in named_size(spec, aspect).split("x"))
    budget = nw * nh
    k = (budget / (w * h)) ** 0.5
    sw, sh = round(w * k / 16) * 16, round(h * k / 16) * 16
    while sw * sh > budget:
        if sw >= sh:
            sw -= 16
        else:
            sh -= 16
    return sw, sh


def image_usd(model: str, aspect: Optional[str] = None, references: int = 0) -> float:
    """One still's provider USD on `model` at `aspect` -- per-image models
    as listed, per-megapixel models at the frame's pixel count rounded UP
    to the next megapixel (fal's own rule). A model with
    `usd_per_extra_megapixel` (FLUX.2 Pro) bills the first output
    megapixel at the base rate and every further megapixel of output AND
    input at the extra rate; each reference the model is handed counts as
    one input megapixel. Unknown model -> ValueError, never a free image."""
    spec = IMAGE_MODELS.get(model)
    if spec is None:
        raise ValueError(f"image model must be one of {IMAGE_MODEL_NAMES}, got {model!r}")
    if "usd_per_image" in spec:
        # `usd_per_reference` (Seedream 5.5's edit, 2026-12-08): an input fee
        # per reference the model is actually handed, capped at its maximum
        per_ref = float(spec.get("usd_per_reference") or 0)
        refs = min(max(0, int(references or 0)), image_max_refs(model)) if per_ref else 0
        return round(float(spec["usd_per_image"]) + per_ref * refs, 4)
    if "usd_by_size" in spec:
        return round(float(spec["usd_by_size"][named_size(spec, aspect)]), 4)
    w, h = image_dims(aspect)
    mp = megapixels(w, h)
    base = float(spec["usd_per_megapixel"])
    extra = spec.get("usd_per_extra_megapixel")
    if extra is None:
        return round(base * mp, 4)
    refs = max(0, int(references or 0)) if spec.get("edit") else 0
    return round(base + float(extra) * (mp - 1 + refs), 4)


def megapixels(width: int, height: int) -> int:
    """fal's billing unit: a megapixel is 1024x1024, and a frame is billed
    at the next whole one UP (a 1024x1024 still is exactly one)."""
    return max(1, -(-(int(width) * int(height)) // (1024 * 1024)))


def image_options() -> list[dict]:
    """The composer's picker, PROJECTED off IMAGE_MODELS: id, label, note,
    whether references reach it, and the USD it costs at 1MP."""
    return [{"id": name, "label": spec["label"], "note": spec["note"],
             "references": bool(spec.get("edit")), "usd": image_usd(name)}
            for name, spec in IMAGE_MODELS.items()]


def image_max_refs(model: str) -> int:
    """How many reference images `model` is actually handed: none without
    an `edit` endpoint, else its own `max_references` (8 when the row
    does not say). The one reading -- image_request trims to it and the
    MCP's generate_image refuses past it (2026-10-08)."""
    spec = IMAGE_MODELS.get(model)
    if spec is None:
        raise ValueError(f"image model must be one of {IMAGE_MODEL_NAMES}, got {model!r}")
    return int(spec.get("max_references", 8)) if spec.get("edit") else 0


def image_request(model: str, prompt: str, *, aspect: Optional[str] = None,
                  reference_urls=None) -> tuple[str, dict, int]:
    """(endpoint, body, references used) for one still. References go to
    the model's `edit` endpoint as `image_urls`; a model without one
    draws from text and the count comes back 0 so the caller can say so."""
    spec = IMAGE_MODELS.get(model)
    if spec is None:
        raise ValueError(f"image model must be one of {IMAGE_MODEL_NAMES}, got {model!r}")
    refs = [u for u in (reference_urls or []) if isinstance(u, str) and u.startswith("http")]
    body: dict = {"prompt": prompt}
    endpoint = spec["endpoint"]
    used = 0
    if refs and spec.get("edit"):
        endpoint = spec["edit"]
        body["image_urls"] = refs[:image_max_refs(model)]
        used = len(body["image_urls"])
    size = spec.get("size", "wh")
    w, h = image_dims(aspect)
    if spec.get("quality"):
        body["quality"] = spec["quality"]
    if spec.get("output_format"):
        body["output_format"] = spec["output_format"]
    if size == "named":
        # fal's image_size takes a named enum or an {width, height} object,
        # never a "WxH" string (a 422 after the hold, 2026-10-15)
        sw, sh = named_dims(spec, aspect)
        body["image_size"] = {"width": sw, "height": sh}
    elif size == "aspect":
        body["aspect_ratio"] = aspect if aspect in IMAGE_SIZES else DEFAULT_IMAGE_ASPECT
    elif size == "enum":
        body["image_size"] = IMAGE_SIZE_ENUM.get(aspect or "", "square_hd")
    elif size == "exact":
        # an aspect off the composer's list draws square, as on every model
        frame = aspect if aspect in IMAGE_SIZES else DEFAULT_IMAGE_ASPECT
        if frame not in spec["exact"]:
            raise ValueError(f"{spec['label']} does not draw {frame} -- one of "
                             f"{', '.join(image_aspects(model))}")
        ew, eh = spec["exact"][frame]
        body["image_size"] = {"width": ew, "height": eh}
    else:
        k = int(spec.get("scale", 1))
        body["image_size"] = {"width": w * k, "height": h * k}
    return endpoint, body, used
# The tool name an image attempt is logged under -- generative.IMAGE_TOOLS,
# beside midjourney and nano, never a video platform.
IMAGE_LOG_TOOL = "fal"


def _video_label(model: str) -> str:
    """A clip model's public name, else its id."""
    try:
        from .direct import video_label
        return video_label(model)
    except Exception:                                   # noqa: BLE001
        return model


def model_spec(model: str) -> dict:
    spec = VIDEO_MODELS.get(model)
    if spec is None:
        raise ValueError(f"model must be one of {MODELS}, got {model!r}")
    return spec


def draft_resolution(model: str) -> Optional[str]:
    """The resolution a DRAFT of this model renders at (2026-10-11,
    src/drafts.py): its cheapest tier, when that is STRICTLY cheaper than
    the tier it renders at by default. None otherwise -- a model whose
    default is already its cheapest (LTX), one flat rate (Kling, Veo), or a
    lower tier at the same price (Seedance 2.0's 480p): a draft that saves
    nothing is not offered. Read off `prices`, so a re-checked table moves
    this with it. An unknown model has no draft.

    Today that is Wan 3.0 and Seedance 2.5, both at 480p; their rate cards
    were read again on 2026-10-11 and match the table ($0.05 / $0.10 /
    $0.20 and $0.2205 / $0.4730 / $1.164 per second at 480p / 720p /
    1080p)."""
    spec = VIDEO_MODELS.get(model)
    if not spec or "resolution" not in (spec.get("params") or ()):
        return None
    prices, tiers = spec["prices"], list(spec["resolutions"])
    cheapest = min(tiers, key=lambda r: (prices[r], tiers.index(r)))
    return cheapest if prices[cheapest] < prices[spec["default_resolution"]] else None


def is_draft(model: str, resolution: Optional[str]) -> bool:
    """Was a clip of `model` at `resolution` a draft?"""
    return bool(resolution) and draft_resolution(model) == resolution


# A DRAFT ON A SIBLING MODEL (2026-11-03, Mike: "go ahead with the next cost
# cut"). A model with one flat rate has no cheaper frame to draft at, so its
# draft is its own family's quick tier: the same inputs, the same lengths and
# frames, read off both rows above. Veo 3.1 is the dearest clip in the table
# ($0.40/s) and the thinnest margin (pricing.MARKUP_BY_MODEL 1.15); Veo 3.1
# Fast is $0.15/s at 1.5x, so a draft costs the person about 40% of a take and
# leaves more on each second. A different model cannot reproduce a take, so
# FINISHING one is a new render on the model it drafts for (src/drafts.py
# `redo_of`), never an upscale. Only pairs that share every legal input go here.
DRAFT_MODELS: dict[str, str] = {"veo3.1": "veo3.1-fast"}


def draft_model(model: str) -> Optional[str]:
    """The quick sibling a draft of `model` renders on, or None."""
    sibling = DRAFT_MODELS.get(model)
    return sibling if sibling in VIDEO_MODELS else None


def finish_model(model: str) -> Optional[str]:
    """The model a clip of `model` is a draft FOR (Veo 3.1 Fast -> Veo 3.1),
    or None when `model` drafts for nothing."""
    return next((full for full, quick in DRAFT_MODELS.items()
                 if quick == model and full in VIDEO_MODELS), None)


def model_for_platform(platform: str) -> str:
    """The fal model a shot planned for `platform` renders on."""
    model = PLATFORM_MODELS.get((platform or "").lower())
    if model is None:
        raise ValueError(
            f"fal renders for {', '.join(sorted(PLATFORM_MODELS))}, not {platform!r}")
    return model


def fit_duration(model: str, duration) -> int:
    """The length this model will actually render for a request of
    `duration` seconds: clamped into its bounds and, for a model that takes
    an enum of lengths, fitted UP to the nearest legal one (the largest when
    nothing is long enough). Up, never down -- a clip longer than the window
    is trimmed in the edit, a shorter one leaves a hole in it. Pure, and the
    one place the rule lives: build_body sends this and estimate_cost prices
    it, so the invoice and the quote are about the same clip."""
    spec = model_spec(model)
    low, high = spec["durations"]
    try:
        seconds = int(duration)
    except (TypeError, ValueError):
        seconds = DEFAULT_DURATION
    seconds = int(min(max(seconds, low), high))
    values = spec.get("duration_values")
    if values:
        seconds = next((v for v in sorted(values) if v >= seconds), max(values))
    return seconds


def _duration_wire(model: str, seconds: int):
    """How the length travels on the wire: fal's duration enums are
    strings ("6"), Veo's carry a unit ("8s"), Wan takes a bare integer."""
    kind = model_spec(model).get("duration_wire", "int")
    if kind == "seconds":
        return f"{seconds}s"
    if kind == "str":
        return str(seconds)
    return int(seconds)


def build_body(prompt: str, *, model: str = DEFAULT_MODEL,
               image_url: Optional[str] = None, duration: int = DEFAULT_DURATION,
               aspect_ratio: str = DEFAULT_ASPECT,
               resolution: Optional[str] = None,
               negative_prompt: str = "",
               reference_urls=None,
               reference_videos=None,
               camera_motion: Optional[str] = None) -> tuple[str, dict]:
    """(model_id, json body) for one render -- pure, so the entire request
    shape is testable without spending a cent.

    duration is FITTED (fit_duration) rather than sent as given: every one
    of these endpoints rejects an out-of-range or off-enum value, and a
    refused request that cost a queue wait teaches nothing. The cut wants
    what it wants; the tool gives the nearest it has, the same contract
    Shot.duration_s has always had.

    The image goes in the model's own field (`image_field`, default
    `image_url` -- Wan 3.0 calls it `start_image_url`).

    aspect_ratio is sent on text-to-video ONLY. Handed a keyframe, all of
    these models derive the frame from the image, and a 16:9 default
    arriving beside a 9:16 still is either ignored (best case) or obeyed
    (a letterboxed clip nobody asked for).

    `reference_videos` (2026-11-03) ride in the REF2V row's `video_field`,
    pictures or not -- the camera move's reference clip. `camera_motion`
    goes only to a model whose row lists it (`camera_motions`, LTX 2.5); a
    value off that list is REFUSED.
    """
    spec = model_spec(model)
    model_id = spec["i2v"] if image_url else spec["t2v"]
    allowed = spec["params"]
    body: dict = {"prompt": prompt}
    refs = list(reference_urls or [])
    videos = list(reference_videos or [])
    if camera_motion is not None and camera_motion not in (spec.get("camera_motions") or ()):
        raise ValueError(f"{model} has no camera setting {camera_motion!r}")
    if videos:
        ref = ref_spec(model)
        if not ref or not ref.get("video_field"):
            raise ValueError(f"{model} takes no video references")
        if image_url:
            raise ValueError("a start frame or references, not both")
        if len(videos) > ref["video_max"]:
            raise ValueError(f"{model} takes up to {ref['video_max']} video references")
        model_id = ref["endpoint"]
        body[ref["video_field"]] = videos
    if refs:
        # REFERENCES, not a start frame (REF2V): the model's own endpoint and
        # field. The frame is still the person's pick -- pictures held for
        # their content do not set it.
        ref = ref_spec(model)
        if ref is None:
            raise ValueError(f"{model} takes one start frame, not references")
        if image_url:
            raise ValueError("a start frame or references, not both")
        if len(refs) > ref["max"]:
            raise ValueError(f"{model} takes up to {ref['max']} references")
        model_id = ref["endpoint"]
        body[ref["field"]] = refs
    if image_url:
        body[spec.get("image_field", "image_url")] = image_url
    if "duration" in allowed:
        body["duration"] = _duration_wire(model, fit_duration(model, duration))
    if "aspect_ratio" in allowed and not image_url:
        body["aspect_ratio"] = aspect_ratio
    if "resolution" in allowed:
        body["resolution"] = resolution or spec["default_resolution"]
    if "negative_prompt" in allowed and negative_prompt:
        body["negative_prompt"] = negative_prompt
    if camera_motion is not None:
        body["camera_motion"] = camera_motion
    return model_id, body


# --------------------------------------------------------------------------
# credentials, gates, cost
# --------------------------------------------------------------------------
# THE OPERATOR'S KEY, AND ONLY IT (2026-09-26, Mike's call:
# docs/tasks/task-fal-only.md). BYOK is gone -- a customer's own key paid
# the provider while the operator paid for their Gemini, Nano, storage and
# compute, and the render took no hold. Every render now goes through fal
# on FAL_KEY and holds credits. `account_id` stays in the signatures
# because every caller passes it; it no longer chooses a credential.
KEY_ENV = ("FAL_KEY", "FAL_API_KEY")
# What every generations row records as `key_source`: the operator's key.
KEY_SOURCE = "env"


def _credential(account_id: Optional[int] = None) -> Optional[str]:
    """FAL_KEY from the environment (FAL_API_KEY accepted as the spelling
    people reach for by habit). Never an account's stored key."""
    return next((os.environ[n] for n in KEY_ENV if os.environ.get(n)), None)


def has_key(account_id: Optional[int] = None) -> bool:
    return _credential(account_id) is not None


def spend_approved(approved: Optional[bool] = None, quote=None) -> bool:
    """Is this ONE call approved to spend?

    THE APPROVAL IS THE CLICK NOW (2026-09-09, Mike's call). It used to
    be FAL_SPEND_OK=1 in the process environment, set per run on the command
    and never in .env -- "an approval that's always on isn't an
    approval". That reasoning was right about what an approval IS and
    wrong about where this one lives: the person approving a render is
    standing at the Queue pressing a priced button, and making them
    restart the server with an environment variable to make that button
    work meant the variable ended up set for the whole session anyway --
    an approval that was always on, arrived at the long way round.

    So the approval became an ARGUMENT. `approved=True` is passed by the
    routes a human drives and by nothing else, which is what the env var
    was really standing in for. The check still lives inside
    generate_video, so no caller can spend around it.

    The environment variable still satisfies the gate when no caller
    says otherwise. That is deliberate and it is what keeps the
    unattended paths exactly as safe as they were: orchestrator.py and
    autopilot.py pass no approval, so a nightly run still needs
    FAL_SPEND_OK=1 set for it on purpose, on top of its own flags. Same for
    the CLI and the ops scripts.
    """
    # `quote` (2026-09-21) is the verified pricing.Quote the route holds,
    # when it holds one. A change of SHAPE, not of location: the check is
    # still here, inside generate_video. A Quote for another renderer is
    # refused whatever else was said -- it is a price for a different
    # render -- and a Quote with no explicit answer IS the answer: a
    # person pressed a priced button and the server verified the price.
    # No Quote (the nightly graph, the CLI) is exactly as before.
    if quote is not None and getattr(quote, "provider", None) != "fal":
        return False
    if approved is not None:
        return bool(approved)
    if quote is not None:
        return True
    return (os.environ.get(SPEND_ENV) or "").strip() == "1"


# A second host is on unless PHANTRA_REPLICATE=0 (2026-11-02). Read where it
# is asked, never at import, so a test can flip it.
REPLICATE_ENV = "PHANTRA_REPLICATE"


def host_for(model: str = DEFAULT_MODEL, resolution: Optional[str] = None) -> str:
    """Which host renders this model at this resolution: "replicate" when the
    row carries a Replicate rate for that tier and the switch is on, else
    "fal". Deterministic and key-free, so the card, the quote, the hold and
    the site's table all price the same host; the render refuses rather than
    fall back if the host's key is missing (generate_video)."""
    spec = VIDEO_MODELS.get(model) or {}
    rep = (spec.get("hosts") or {}).get("replicate")
    if not rep or (os.environ.get(REPLICATE_ENV) or "1").strip() == "0":
        return "fal"
    tier = resolution or spec.get("default_resolution")
    return "replicate" if tier in rep.get("prices", {}) else "fal"


def price_per_second(model: str = DEFAULT_MODEL,
                     resolution: Optional[str] = None) -> float:
    """USD per second of output at this resolution. A model that takes a
    resolution REFUSES one it has no rate for rather than pricing it at the
    default tier: that fallback is exactly how a 1080p Seedance clip
    ($0.682/s) would quote at the 720p rate ($0.3034/s). A model that takes
    no resolution field (Kling) has one rate whatever is asked."""
    spec = model_spec(model)
    prices = spec["prices"]
    tier = resolution or spec["default_resolution"]
    if host_for(model, resolution) == "replicate":
        return spec["hosts"]["replicate"]["prices"][tier]
    if tier in prices:
        return prices[tier]
    if "resolution" not in spec["params"]:
        return prices[spec["default_resolution"]]
    raise ValueError(f"{model} has no {tier!r} rate -- one of {sorted(prices)}")


def estimate_cost(n: int, *, model: str = DEFAULT_MODEL,
                  duration: int = DEFAULT_DURATION,
                  resolution: Optional[str] = None,
                  references: int = 0, start_frame: bool = False) -> float:
    """What n clips will cost, off the dated table above.

    Real per-second pricing, not an estimate scaled off a clip: fal publishes a
    rate card per model, so this is close to an invoice rather than a
    guess -- close, because the duration actually billed is the duration
    the model RETURNS, and a model asked for 5s that hands back 5.2s bills
    the 5.2. Rounded to a hundredth of a cent, not to the cent: fal's
    rates run to four places ($0.3034/s), and a quote is this number times
    MARKUP -- rounding here would under-quote the list rate (10s of 720p
    Seedance is $3.034, not $3.03).
    """
    seconds = fit_duration(model, duration)
    per_image = (ref_spec(model) or {}).get("per_image_usd", 0) if references else 0
    # a start frame billed on its own (Grok's $0.01 an input image)
    start = VIDEO_MODELS.get(model, {}).get("start_frame_usd", 0) if start_frame else 0
    return round(n * (price_per_second(model, resolution) * seconds + per_image * references + start), 4)


def estimate_image_cost(n: int, *, megapixels: float = 1.0) -> float:
    """FLUX bills per megapixel, rounded UP to the next whole one, so a
    1024x1024 still is one megapixel and the default here is the real
    common case rather than a fractional fiction."""
    return round(n * COST_PER_IMAGE_USD * max(1, int(megapixels + 0.9999)), 4)


def _safe_error(e: Exception, account_id: Optional[int] = None) -> str:
    """The key must never reach a page, a log line, or a DB row. Best
    effort on the lookup: redaction runs on the failure path and must
    never be the thing that raises there. (`account_id` is accepted for
    the callers; the key is the operator's since BYOK went, 2026-09-26.)
    """
    text = str(e)
    try:
        secret = _credential(account_id)
    except Exception:
        secret = None
    if secret:
        text = text.replace(secret, "<fal key redacted>")
    return re.sub(r"(Key\s+)[A-Za-z0-9_\-.:]+", r"\1<redacted>", text)


def safe_prompt(prompt: str, db_path=None, account_id: Optional[int] = None) -> str:
    """Asset names swapped for their render aliases (entities.render_aliases).

    The alias is a property of the ASSET, not of the vendor: "Cyclops"
    trips a third-party-content classifier wherever it is sent, and the
    keyframe was carrying the look anyway. Per account: an alias is read
    off the assets of the account whose shot is rendering.
    """
    from .entities import render_aliases
    text = prompt or ""
    for name, alias in render_aliases(db_path, account_id=account_id).items():
        text = re.sub(r"(?<![\w])" + re.escape(name) + r"(?![\w])",
                      alias, text, flags=re.IGNORECASE)
    return text


def generations_today(db_path=None, *, account_id=None, everyone: bool = False,
                      operator_billed_only: bool = False) -> int:
    """This account's fal-rendered generations since UTC midnight -- what
    DAILY_CAP counts against. `everyone=True` gives the installation-wide
    count GLOBAL_DAILY_CAP counts against.

    Summed over VIDEO_LOG_TOOLS rather than read off one label, because a
    row records the PLATFORM that rendered it (kling / ltx / wan /
    seedance) and not the vendor that billed it. A cap that read tool
    "fal" would count zero forever while the money went out the door.
    """
    return sum(
        generative.used_today(tool, db_path, account_id=account_id, everyone=everyone,
                              operator_billed_only=operator_billed_only)
        for tool in VIDEO_LOG_TOOLS
    )


# --------------------------------------------------------------------------
# the wire
# --------------------------------------------------------------------------
# The payload that means "PUT this cancel URL" (2026-10-08). A sentinel
# rather than a new parameter, so every `http` a caller or a test injects
# keeps its one shape -- http(url, payload=None) -- and a fake can tell a
# cancel from a poll by `payload is CANCEL`.
CANCEL = object()


def _request(url: str, payload=None, *,
             account_id: Optional[int] = None) -> dict:
    """One authenticated JSON round-trip. POST when there is a payload,
    PUT with no body for CANCEL, else GET. Injected as `http` by every
    caller in tests, which is why nothing above this line needs a key to
    be exercised."""
    key = _credential(account_id)
    if key is None:
        raise RuntimeError("FAL_KEY not set (create one at fal.ai/dashboard/keys)")
    if payload is CANCEL:
        data, method = b"", "PUT"
    elif payload is not None:
        data, method = json.dumps(payload).encode(), "POST"
    else:
        data, method = None, "GET"
    req = urllib.request.Request(
        url, data=data,
        headers={"Authorization": f"Key {key}",
                 "Content-Type": "application/json",
                 "Accept": "application/json"},
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as response:
            return json.loads(response.read().decode())
    except urllib.error.HTTPError as e:
        # fal's reason lives in the BODY (a 422's `detail` names the field
        # and the legal values). Without it the first live render failed as
        # a bare "HTTP Error 422" on the card and the row, and finding out
        # why took a hand replay on the server. Capped, and the key is
        # redacted by _safe_error on the way to any page or row.
        try:
            detail = e.read().decode(errors="replace")[:600]
        except Exception:
            detail = ""
        raise RuntimeError(
            f"HTTP Error {e.code}: {e.reason}" + (f" -- {detail}" if detail else "")) from e


# fal's video payloads are documented as {"video": {"url": ...}}; image
# payloads as {"images": [{"url": ...}]}. Both are checked before the walk
# below, which exists only so a model with a slightly different output key
# does not cost a paid render.
OUTPUT_KEYS = ("video", "videos", "image", "images", "output", "outputs")


def _first_url(value, skip: set) -> Optional[str]:
    if isinstance(value, str):
        return value if value.startswith(("http://", "https://")) and value not in skip else None
    if isinstance(value, dict):
        for key in ("url", "video_url", "image_url", "signed_url"):
            found = _first_url(value.get(key), skip)
            if found:
                return found
        for nested in value.values():
            found = _first_url(nested, skip)
            if found:
                return found
        return None
    if isinstance(value, list):
        for item in value:
            found = _first_url(item, skip)
            if found:
                return found
    return None


def _output_url(payload: dict, skip: set) -> Optional[str]:
    """The finished asset's URL: documented keys first, then a walk of the
    whole payload. The walk skips the queue's own status/response/cancel
    URLs, which are the http strings every fal payload carries and which
    would otherwise "succeed" by downloading JSON."""
    if isinstance(payload, dict):
        for key in OUTPUT_KEYS:
            if key in payload:
                found = _first_url(payload[key], skip)
                if found:
                    return found
    return _first_url(payload, skip)


def _error_in(payload) -> Optional[str]:
    """fal's failure shape, and the reason this helper is called on BOTH
    the status poll and the result fetch.

    There is no FAILED status (docs, 2026-09-08) -- three states, all of
    them non-failure. A job that dies comes back COMPLETED carrying
    `error` (human readable) and `error_type` (machine readable), so the
    only way to notice is to look for the fields rather than to wait for a
    status that is never sent.
    """
    if not isinstance(payload, dict):
        return None
    error = payload.get("error") or payload.get("detail")
    if not error:
        return None
    kind = payload.get("error_type")
    text = error if isinstance(error, str) else json.dumps(error)
    return f"{kind}: {text}" if kind else text


def _download(url: str, out_path: Path) -> None:
    """fal's output URLs are hosted and expire; download the moment the
    job finishes and the repo keeps the file forever."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(url, timeout=300) as response, open(out_path, "wb") as f:
        while True:
            chunk = response.read(1024 * 256)
            if not chunk:
                break
            f.write(chunk)


# fal's three answers to a cancel (docs, fal.ai/docs/model-apis/model-
# endpoints/queue, read 2026-10-08): 202 CANCELLATION_REQUESTED (a queued job
# is removed and never processed; a running one is sent a signal and "may
# still complete"), 400 ALREADY_COMPLETED, 404 NOT_FOUND.
CANCEL_REQUESTED = "CANCELLATION_REQUESTED"
ALREADY_COMPLETED = "ALREADY_COMPLETED"
CANCEL_NOT_FOUND = "NOT_FOUND"
# what a cancelled job reads as afterwards, when it reads as an HTTP code
# (fal's request errors: client_cancelled is 499) rather than a payload
CANCELLED_CODES = {404, 410, 499}


def _ask_cancel(http, cancel_url: str) -> Optional[str]:
    """PUT the cancel URL; fal's answer, or None when fal gave none (the
    network, a 5xx, a 429) -- in which case nothing is assumed and the
    caller asks again on its next poll."""
    try:
        reply = http(cancel_url, CANCEL)
    except Exception as e:
        code = fal_requests._http_code(e)
        if code == 400:
            return ALREADY_COMPLETED
        if code == 404:
            return CANCEL_NOT_FOUND
        return None
    status = str((reply or {}).get("status") or "").upper() if isinstance(reply, dict) else ""
    return status or CANCEL_REQUESTED          # a 2xx is an accepted cancel


def _cancelled_at_fal(why: str) -> "cancellation.Cancelled":
    return cancellation.Cancelled(
        f"cancelled at fal ({why}) -- nothing was made, so nothing was charged")


def _submit_and_wait(model_id: str, body: dict, *, http=None,
                     timeout_s: Optional[int] = None,
                     account_id: Optional[int] = None,
                     tracker: Optional[fal_requests.Tracker] = None,
                     submit_url: Optional[str] = None) -> tuple[dict, set]:
    """Submit -> poll to COMPLETED -> fetch the result. Returns (result
    payload, queue URLs to skip). Raises on an error payload or the
    deadline.

    Three things here are load-bearing and none of them are obvious:

    1. The result is a SECOND request. fal's terminal status payload is a
       receipt, not the output -- the video lives behind `response_url`.
    2. An UNKNOWN status keeps waiting. fal documents three states, and
       the safe reading of a fourth is "a state we do not understand yet",
       not "done" -- treating it as done would fetch a result that is not
       there and report a missing-URL error for a job that was merely
       still running.
    3. The deadline is checked on every pass, so a job that never leaves
       IN_QUEUE raises instead of holding the night open forever. There is
       no failure status to rescue us here; the clock is the only wall.

    `tracker` (2026-09-26) persists the receipt the moment fal returns it
    and beats while this loop runs, so a worker that dies here -- a deploy
    restarting the API, as on 2026-09-26 -- leaves a job the sweep in
    src/fal_requests.py can reattach to instead of an orphaned hold.

    A CANCEL (2026-10-08, src/cancellation.py) is noticed on each pass and
    sent to fal's cancel URL once fal answers it; fal's answer decides the
    money, never the request alone:

    - CANCELLATION_REQUESTED, and the job then ends with an error payload
      (fal's `client_cancelled`), as a 404/410/499, or with no output ->
      `Cancelled`: the caller releases the hold. fal bills only successful
      outputs, so nothing was made and nothing is owed.
    - CANCELLATION_REQUESTED, and the job COMPLETES with an output anyway
      (fal: a running job "may still complete") -> returned as normal: it
      is settled at the quoted price and filed like any render.
    - ALREADY_COMPLETED -> returned as normal: too late, charged, filed.
    - NOT_FOUND -> `Cancelled`, released: fal has no such job to bill.
    - no answer (the network) -> nothing assumed; asked again next pass.
    """
    # Read the module constant HERE rather than as a default argument: a
    # default binds at import, so TIMEOUT_SECONDS could never be changed
    # afterwards -- not by a test, and not by anything that reloads the
    # env. The deadline is the only wall this function has; it must be the
    # one actually in force.
    timeout_s = TIMEOUT_SECONDS if timeout_s is None else timeout_s
    http = http or (lambda u, p=None: _request(u, p, account_id=account_id))
    # `submit_url` (2026-11-02): a second host's own address, with `http`
    # its transport in fal's shapes (src/replicate.py)
    submitted = http(submit_url or f"{HOST}/{model_id}", body)
    status_url = submitted.get("status_url")
    response_url = submitted.get("response_url")
    if not status_url or not response_url:
        raise RuntimeError(
            f"fal submit returned no status_url/response_url "
            f"(keys: {sorted(submitted)})")
    skip = {status_url, response_url, submitted.get("cancel_url")}
    failed = _error_in(submitted)
    if failed:
        raise RuntimeError(f"fal refused the job at submit: {failed}")
    if tracker is not None:
        tracker.submitted(submitted)     # before the first poll, always

    deadline = time.time() + timeout_s
    cancel_url = submitted.get("cancel_url")
    asked = None            # fal's answer to our cancel, once it gave one
    while True:
        if tracker is not None:
            tracker.beat()
        if asked is None and cancel_url and cancellation.requested():
            asked = _ask_cancel(http, cancel_url)
            if asked == CANCEL_NOT_FOUND:
                raise _cancelled_at_fal("fal no longer has the job")
        try:
            state = http(status_url)
        except Exception as e:
            if asked == CANCEL_REQUESTED and \
                    fal_requests._http_code(e) in CANCELLED_CODES:
                raise _cancelled_at_fal("the job is gone") from e
            raise
        status = str(state.get("status") or "").upper()
        failed = _error_in(state)
        if failed:
            if asked == CANCEL_REQUESTED:
                raise _cancelled_at_fal(failed)
            raise RuntimeError(f"fal job failed: {failed}")
        if status == STATUS_DONE:
            break
        if time.time() > deadline:
            raise RuntimeError(
                f"fal job still {status or 'pending'} after {timeout_s}s "
                f"(fal documents no failure status, so a stuck job can only "
                f"be caught by this deadline)")
        time.sleep(POLL_SECONDS)

    try:
        result = http(response_url)
    except Exception as e:
        if asked == CANCEL_REQUESTED and fal_requests._http_code(e) in CANCELLED_CODES:
            raise _cancelled_at_fal("the job is gone") from e
        raise
    failed = _error_in(result)
    if failed:
        if asked == CANCEL_REQUESTED:
            raise _cancelled_at_fal(failed)
        raise RuntimeError(f"fal job failed: {failed}")
    if asked == CANCEL_REQUESTED and not _output_url(result, skip):
        raise _cancelled_at_fal("it finished with no output")
    return result, skip


def generate_video(prompt: str, out_path, *, model: str = DEFAULT_MODEL,
                   image_url: Optional[str] = None,
                   duration: int = DEFAULT_DURATION,
                   aspect_ratio: str = DEFAULT_ASPECT,
                   resolution: Optional[str] = None,
                   negative_prompt: str = "",
                   http=None, db_path=None,
                   approved: Optional[bool] = None,
                   account_id: Optional[int] = None,
                   charge: Optional[charging.Charge] = None,
                   track: Optional[dict] = None,
                   reference_urls=None,
                   reference_videos=None,
                   camera_motion: Optional[str] = None) -> Path:
    """
    The thin wrapper: submit -> poll -> fetch -> download. Raises on
    anything, including a missing spend approval, which is checked HERE so
    no caller can spend around the gate -- and an empty credit balance,
    held here between the gate and the submit (src/charge.py). `charge`
    is the caller's when it will record the generation; otherwise this
    call holds and settles its own at the estimate.

    `track` is the caller's description of what to do with the clip if
    this worker dies before it can (see `_finish_recovered`); with it, or
    with a hold taken, fal's receipt is persisted after the submit
    (src/fal_requests.py). A caller that passes it resolves the request
    once its own row is written; this call resolves only what it owns.
    """
    if not spend_approved(approved, quote=getattr(charge, "quote", None)):
        raise RuntimeError(
            f"spend not approved: this call was not approved by a person. "
            f"Approve it at the Queue, or set {SPEND_ENV}=1 for an unattended run "
            f"(~${estimate_cost(1, model=model, duration=duration, resolution=resolution)} "
            f"at fal, {model}). There is no free app to fall back to here."
        )
    # No key, no render -- and no hold. Checked BEFORE charge.take(): a
    # render that cannot reach fal must not take credit from anyone, even
    # for the moment a release would take to give it back. The HTTP layer
    # would refuse too, but only after the hold.
    if not has_key(account_id):
        raise RuntimeError("FAL_KEY not set (create one at fal.ai/dashboard/keys)")
    # The host that renders (2026-11-02): priced as that host, so it must be
    # that host. No Replicate token is a refusal BEFORE any hold, never a
    # quiet fall back to fal at twice the cost of the price shown.
    host = host_for(model, resolution)
    if host == "replicate" and not replicate.has_token():
        raise RuntimeError("REPLICATE_API_TOKEN not set: this render is priced on Replicate "
                           "(set PHANTRA_REPLICATE=0 to render and price it on fal)")
    # A video reference (the camera move's clip, 2026-11-03) is fal's field
    # only: Replicate prices Seedance "with no video input" and its input
    # has no twin for it. Refused before any hold, never dropped.
    if host == "replicate" and reference_videos:
        fal_tiers = [r for r in (VIDEO_MODELS.get(model) or {}).get("resolutions") or ()
                     if host_for(model, r) == "fal"]
        raise RuntimeError("a camera reference clip renders on fal only: "
                           + (f"pick {' or '.join(fal_tiers)}, " if fal_tiers else "")
                           + "or set PHANTRA_REPLICATE=0")
    # Name-swap first, THEN build the body: what we check has to be what
    # we send.
    prompt = safe_prompt(prompt, db_path, account_id)
    model_id, body = build_body(prompt, model=model, image_url=image_url,
                                duration=duration, aspect_ratio=aspect_ratio,
                                resolution=resolution,
                                negative_prompt=negative_prompt,
                                reference_urls=reference_urls,
                                reference_videos=reference_videos,
                                camera_motion=camera_motion)
    out_path = Path(out_path)
    submit_url = None
    if host == "replicate":
        rep_model = VIDEO_MODELS[model]["hosts"]["replicate"]["model"]
        submit_url = replicate.submit_url(rep_model)
        model_id = replicate.model_id(rep_model)
        http = http or replicate.queue_http()
    own = charge is None
    if own:
        charge = charging.Charge(
            account_id, provider="fal", ref=out_path.name,
            estimate_usd=estimate_cost(1, model=model, duration=duration,
                                       resolution=resolution,
                                       references=len(reference_urls or [])),
            key_source=KEY_SOURCE,
            dsn=db_path, model=model)
    charge.take()          # InsufficientCredit raises HERE: nothing submitted
    tracker = None
    if track is not None or charge.billed:
        tracker = fal_requests.Tracker(
            account_id=account_id, ref=charge.ref, hold_id=charge.hold_id,
            held=charge.held, model=model, model_id=model_id, out_path=out_path,
            context=track if track is not None else {"kind": "video"},
            dsn=db_path)
    charge.submitted()     # the last line before the provider call
    try:
        result, skip = _submit_and_wait(model_id, body, http=http,
                                        account_id=account_id, tracker=tracker,
                                        submit_url=submit_url)
        url = _output_url(result, skip)
        if not url:
            raise RuntimeError(
                f"fal job completed but no output URL was found in the result "
                f"(keys: {sorted(result) if isinstance(result, dict) else type(result)})")
        if tracker is not None:
            tracker.beat(force=True)     # the download is the long silence
        _download(url, out_path)
        if tracker is not None:
            tracker.beat(force=True)
    except Exception as e:
        charge.release(f"fal: {type(e).__name__}")
        if tracker is not None:
            tracker.resolve(f"failed: {_safe_error(e, account_id)}")
        raise
    if own:
        charge.settle()
        if tracker is not None:
            tracker.resolve("rendered")
    return out_path


def generate_image(prompt: str, out_path, *, model: str = DEFAULT_IMAGE_MODEL,
                   width: int = 1024, height: int = 1024,
                   http=None, db_path=None,
                   approved: Optional[bool] = None,
                   account_id: Optional[int] = None,
                   aspect: Optional[str] = None,
                   reference_urls=None) -> Path:
    """A still on one of IMAGE_MODELS, same queue and same walls. Separate
    from the video path on purpose -- it shares the transport, not the
    contract. `aspect` (2026-10-04) picks the frame off IMAGE_SIZES and
    outranks width/height; `reference_urls` go to the model's edit
    endpoint when it has one (image_request)."""
    spec = IMAGE_MODELS.get(model)
    if spec is None:
        raise ValueError(f"image model must be one of {IMAGE_MODEL_NAMES}, got {model!r}")
    if not spend_approved(approved):
        raise RuntimeError(
            f"spend not approved: this call was not approved by a person. "
            f"Approve it at the Queue, or set {SPEND_ENV}=1 for an unattended run "
            f"(~${image_usd(model, aspect)} at fal, {model})")
    prompt = safe_prompt(prompt, db_path, account_id)
    endpoint, body, _ = image_request(model, prompt, aspect=aspect,
                                      reference_urls=reference_urls)
    if aspect is None and spec.get("size", "wh") == "wh" and width and height:
        k = int(spec.get("scale", 1))
        body["image_size"] = {"width": int(width) * k, "height": int(height) * k}
    result, skip = _submit_and_wait(endpoint, body, http=http,
                                    account_id=account_id)
    url = _output_url(result, skip)
    if not url:
        raise RuntimeError("fal image job completed but carried no image URL")
    out_path = Path(out_path)
    _download(url, out_path)
    return out_path


def _local_render_bytes(value: str):
    """A site-relative /renders/ URL -> that file's bytes, or None.
    Anything escaping data/renders/ is refused."""
    try:
        root = RENDERS_ROOT.resolve()
        target = (root / value[len("/renders/"):]).resolve()
        if root in target.parents and target.is_file():
            return target.read_bytes()
    except OSError:
        return None
    return None


def as_image_url(value, *, resolve_photo=None,
                 account_id: Optional[int] = None) -> Optional[str]:
    """Anything stored as a reference -> a URL fal's servers can actually
    FETCH, or None.

    fal's image-to-video endpoints take an image URL their servers fetch,
    so a local keyframe has to be uploaded somewhere public first. With
    storage configured that happens here; without it the reference is
    DROPPED and the caller records prompt_image=False -- a silently dropped
    anchor while the Queue card claims one is exactly the bug this guards.
    (Lived in src/higgsfield.py until that module's video path was retired
    on 2026-09-26; fal was the other caller, and now the only one.)

    A stored NAME this machine has no file for is sent as the bucket's
    address for `account_id` (2026-10-22, media.bucket_url_for): on Fly
    the element folders are not on disk, so a clip held to an element
    photo used to go without it. A URL a row kept from the `legacy` rung
    is sent where the bucket holds it now; somebody else's URL as given.
    """
    from . import media, storage

    if not value and not isinstance(value, (bytes, bytearray)):
        return None
    if isinstance(value, str):
        value = value.strip()
        if value.startswith(("http://", "https://")):
            # the bucket's address for this account first (a legacy URL is
            # re-pointed), then the clean original behind a free-trial mark
            # (src/watermark.py): a model never sees the mark
            from . import watermark
            return watermark.clean_url(media.bucket_url_for(value, account_id) or value)
        if value.startswith("data:"):
            return None        # not fetchable by a remote server
        data = (_local_render_bytes(value) if value.startswith("/renders/")
                else None)
        if data is None and resolve_photo is not None:
            try:
                target = resolve_photo(value)
            except Exception:
                target = None
            if target is not None:
                try:
                    data = Path(target).read_bytes()
                except OSError:
                    data = None
        if data is None:
            # a render this machine has no file for (Fly) is its bucket
            # copy, which on a free trial is the MARKED one: the clean
            # original goes, as for a URL above
            from . import watermark
            found = media.bucket_url_for(value, account_id)
            return watermark.clean_url(found) if found else None
    elif isinstance(value, (bytes, bytearray)):
        data = bytes(value)
    else:
        return None

    if not data or not storage.configured():
        return None

    import hashlib

    from .gemini_utils import sniff_mime
    mime = sniff_mime(data)
    ext = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}.get(mime, "png")
    key = f"refs/fal/{hashlib.sha256(data).hexdigest()[:16]}.{ext}"
    tmp = RENDER_DIR / "refs" / Path(key).name
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_bytes(data)
    try:
        return storage.upload_file(tmp, key=media.object_key(key, account_id),
                                   content_type=mime)
    except Exception:
        return None            # a reference is an enhancement, never a gate


# --------------------------------------------------------------------------
# the never-raises edges
# --------------------------------------------------------------------------
def _shot_row_for_prompt(prompt: str, db_path, note: str,
                         account_id: Optional[int] = None) -> int:
    """A generations row needs a shot to hang off. The graph's AI shots do
    not have one, so synthesize a minimal Shot -- the row exists to make
    the attempt countable, and its notes say where it came from."""
    kwargs = {"dsn": db_path} if db_path is not None else {}
    generative.ensure(**kwargs)
    shot = Shot(subject=prompt[:100], action="as prompted")
    return generative.add_shot(shot, notes=note, **kwargs, account_id=account_id)


def _cap_refusal(n: int, db_path, account_id):
    return generative.cap_error(
        "fal", n, account_id=account_id,
        per_account=DAILY_CAP, ceiling=GLOBAL_DAILY_CAP,
        dsn=db_path,
        env_prefix="FAL", phrase="generations used",
        used=generations_today(db_path=db_path, account_id=account_id),
        used_everywhere=generations_today(db_path=db_path, everyone=True,
                                             operator_billed_only=True),
    )


def generate_candidates(prompt: str, out_dir, n: int = 3, *,
                        shot_id: Optional[int] = None, db_path=None,
                        model: str = DEFAULT_MODEL, http=None,
                        approved: Optional[bool] = None,
                        account_id: Optional[int] = None, **cfg) -> dict:
    """
    Never raises. The interface orchestrator.generate_render calls --
    identical in signature and result shape for every platform binding,
    which is the whole point: every fal platform comes online through a
    binding of this one function.

    {"ok", "candidates": [{path, generation_id, model}], "shot_id",
    "error"} -- a missing approval, a missing key, a failed job or the
    daily cap is a result the caller can show, not an exception that takes
    the night down. Partial success is success.

    The generations row is logged under the PLATFORM (kling / ltx / wan /
    seedance), not under "fal": the scoreboard question is "which tool
    makes clips worth keeping", and the answer "fal" would collapse four
    genuinely different models into one row while making
    tool_scoreboard's cost_per_keeper an average of things that cost
    $0.30 and $1.51.
    """
    n = int(os.environ.get("FAL_CANDIDATES", n))
    kwargs = {"dsn": db_path} if db_path is not None else {}
    duration = int(cfg.get("duration", DEFAULT_DURATION))

    try:
        if model not in VIDEO_MODELS:
            return {"ok": False, "candidates": [],
                    "error": f"unknown fal model {model!r} (FAL_MODEL); "
                             f"known: {', '.join(MODELS)}"}
        if not has_key(account_id):
            return {"ok": False, "candidates": [],
                    "error": "fal not configured — FAL_KEY is unset"}
        if not spend_approved(approved):
            return {"ok": False, "candidates": [],
                    "error": f"spend not approved: set {SPEND_ENV}=1 to approve "
                             f"~${estimate_cost(n, model=model, duration=duration)} "
                             f"at fal for this run"}

        generative.ensure(**kwargs)
        refusal = _cap_refusal(n, db_path, account_id)
        if refusal:
            return {"ok": False, "candidates": [], "error": refusal}

        if shot_id is None:
            shot_id = _shot_row_for_prompt(
                prompt, db_path, "auto-created by fal.generate_candidates",
                account_id)

        tool = model_spec(model)["platform"]
        out_dir = Path(out_dir)
        candidates, errors = [], []
        for i in range(1, n + 1):
            out_path = out_dir / f"cand{i}.mp4"
            # This layer writes the row, so this layer builds the Charge
            # (src/charge.py). The ref is
            # NOT the file name: cand1.mp4 repeats every run.
            key_source = KEY_SOURCE
            charge = charging.Charge(
                account_id, provider="fal", ref=charging.attempt_ref(out_path),
                estimate_usd=estimate_cost(1, model=model, duration=duration,
                                           resolution=cfg.get("resolution")),
                key_source=key_source, dsn=db_path, model=model)

            base_params = {"provider": "fal", "model": model,
                           "model_id": model_spec(model)["t2v"],
                           "key_source": key_source, **cfg,
                           **fal_requests.ref_params(charge.ref)}
            cost_usd = estimate_cost(1, model=model, duration=duration)
            track = {"kind": "row", "platform": tool, "prompt": prompt,
                     "shot_id": shot_id, "params": base_params,
                     "cost_usd": cost_usd,
                     "note": "auto-created by fal.generate_candidates"}

            def row_params(charge=charge, base_params=base_params):
                return {**base_params, **charge.params()}

            try:
                with generative.failed_attempt_row(
                        charge, tool, prompt,
                        safe_error=lambda e: _safe_error(e, account_id),
                        shot_row=shot_id, params=row_params,
                        dsn=db_path, account_id=account_id):
                    generate_video(prompt, out_path, model=model, http=http,
                                   db_path=db_path, approved=approved,
                                   account_id=account_id, charge=charge,
                                   track=track, **cfg)
            except Exception as e:
                errors.append(f"candidate {i}: {_safe_error(e, account_id)}")
                continue
            generation_id = generative.record_generation(
                shot_id, tool, prompt,
                params=row_params(),
                output_path=str(out_path),
                cost_usd=cost_usd,
                notes=None,
                **kwargs,
                account_id=account_id)
            charge.settle(generation_id=generation_id)
            fal_requests.resolve(charge.ref, "rendered", account_id=account_id,
                                 generation_id=generation_id, dsn=db_path)
            candidates.append({"path": str(out_path),
                               "generation_id": generation_id, "model": model})

        return {"ok": bool(candidates), "candidates": candidates,
                "shot_id": shot_id,
                "error": "; ".join(errors) if errors else None}
    except Exception as e:
        return {"ok": False, "candidates": [], "error": _safe_error(e, account_id)}


def _publish(out_path: Path, content_type: str,
             account_id: Optional[int] = None) -> str:
    """R2 when configured (Instagram needs a public URL), else the app's
    own /renders mount. The key carries the tenant -- see src/media.py."""
    from . import media, storage
    tail = f"renders/fal/{out_path.name}"
    # the free trial's renders go up marked, the original kept clean
    # (src/watermark.py); None means publish exactly as before
    from . import watermark
    marked = watermark.publish_file(out_path, tail, account_id, content_type,
                                    poster=content_type.startswith("video/"))
    if marked is not None:
        return marked
    if storage.configured():
        url = storage.upload_file(
            out_path, key=media.object_key(tail, account_id),
            content_type=content_type)
        if content_type.startswith("video/"):
            media.mirror_poster(out_path, tail, account_id)   # the Assets tile
        return url
    return f"/renders/fal/{out_path.name}"


def generate_for_shot(concept_id: int, shot_n, *, db_path=None,
                      model: str = DEFAULT_MODEL,
                      duration: int = DEFAULT_DURATION,
                      resolution: Optional[str] = None,
                      resolve_photo=None, http=None,
                      approved: Optional[bool] = None,
                      account_id: Optional[int] = None,
                      quote=None,
                      part: Optional[int] = None,
                      one_clip: bool = False,
) -> dict:
    """
    `part` (2026-09-10) renders ONE shot of a timed scene -- its composed
    prompt, anchored on its own still, attached to that part (see
    src/timeline.py). None is the whole scene, exactly as before.

    `one_clip` (2026-10-26) renders a TIMED scene whole: every shot in one
    prompt with its window and a hard cut between them
    (timeline.one_clip_target), and the scene's photos sent as references
    on the model's reference-to-video endpoint (REF2V), each named in the
    prompt by its tag. A model with no such endpoint gets the first shot's
    still (or the scene's) as its start frame, as a whole scene always did.
    The clip attaches to the shot, like any whole-scene render.

    Never raises: {"ok", "media_url", "generation_id", "path", "error"}.
    One render for one concept shot -- the providers.REQUIRED contract the
    Queue's approve dispatches through. Every wall this module already has still applies: the
    spend gate lives inside generate_video so this layer cannot spend
    around it, the cap is checked before any call, and the attempt is a
    generations row either way the pick later goes.

    THE ROW IS LOGGED UNDER THE PLATFORM, never under "fal" -- the tool
    scoreboard asks which model makes keepable clips, and one "fal" row
    would average a $0.30 LTX clip with a $1.51 Seedance one. That is the
    module's standing rule (see VIDEO_LOG_TOOLS); this caller is not an
    exception to it.

    `duration` and `resolution` are the operator's, passed through to
    build_body, which clamps duration into the model's own range. The
    Queue refuses out-of-range values before it gets here
    (providers.check_render_choice) precisely because there is a human
    to refuse TO; the clamp stays for the graph, which has none.
    """
    from . import preprod
    kwargs = {"dsn": db_path} if db_path is not None else {}

    try:
        generative.ensure(**kwargs)
        refusal = _cap_refusal(1, db_path, account_id)
        if refusal:
            return {"ok": False, "error": refusal}

        concept = preprod.get_concept(concept_id, **kwargs, account_id=account_id)
        if concept is None:
            return {"ok": False, "error": f"no concept {concept_id}"}
        shot = next((s for s in concept.get("shots") or []
                     if s.get("n") == shot_n), None)
        if shot is None:
            return {"ok": False, "error": f"concept {concept_id} has no shot {shot_n}"}
        from . import timeline
        ref_urls: list = []
        if one_clip:
            # the photos first, because which of them can be fetched decides
            # which tags the prompt may name
            sent = []
            if ref_spec(model):
                for ref in timeline.one_clip_refs(shot)[:ref_max(model)]:
                    url = as_image_url(ref, account_id=account_id, resolve_photo=resolve_photo)
                    if url:
                        sent.append(ref)
                        ref_urls.append(url)
            target = timeline.one_clip_target(
                shot, dict(zip(sent, ref_tags(model, len(sent)))))
        else:
            target = timeline.render_target(shot, part)
        if target is None:
            return {"ok": False, "error": f"shot {shot_n} has no part {part}"}
        prompt = target["prompt"]
        if not prompt:
            return {"ok": False,
                    "error": f"shot {shot_n} has no AI prompt to render from"}

        # as_image_url: fal fetches an
        # image_url server-side, so a local keyframe with no R2 behind it
        # is dropped and prompt_image records False -- nothing downstream
        # gets to claim an anchor that never left the building. References
        # and a start frame never go together (build_body refuses both).
        image_url = None if ref_urls else as_image_url(
            target["reference_image"], account_id=account_id, resolve_photo=resolve_photo)
        # The prompt as THIS model is asked for it (src/prompts_for.py),
        # decided only once it is known whether a start frame really goes
        # out. Switched off -- the default -- it is the prompt as written
        # and no negative, byte for byte what was always sent.
        from . import prompts_for
        shaped = prompts_for.render(model, target, anchored=bool(image_url))
        prompt = shaped["prompt"]
        # Grok Imagine is sent the prompt as written, without the motion
        # directive (timeline.MOTION_DIRECTIVE): its guidance is one camera
        # move the prompt names and a start frame that holds the subject,
        # and "open already mid-motion, move the camera only with the
        # subject" fought both on the first live renders (2026-10-23,
        # scenes 443/444: a subject faded in, a push-in ignored).
        if model_spec(model)["platform"] in DIRECTIVE_OFF_PLATFORMS:
            prompt = timeline.without_directive(prompt)
        # the project's BRAND KIT, when it picked one (src/brand_kits.py):
        # its look and avoid-list after whatever the model rule made, so no
        # rule can drop them. No kit: the prompt exactly as it was.
        from . import brand_kits
        kit = brand_kits.for_concept(concept_id, db_path, account_id=account_id)
        prompt = brand_kits.dress(prompt, kit)
        # the model's own prompt cap, before the hold (2026-10-27): a one-clip
        # scene carries every shot, and Kling 3 stops at 3,072 characters --
        # fal refused it only after the queue wait, with no reason given
        cap = prompt_max(model)
        if len(prompt) > cap:
            return {"ok": False,
                    "error": (f"the scene's prompt is {len(prompt):,} characters and "
                              f"{_video_label(model)} takes up to {cap:,}: "
                              f"shorten the scene or pick a model that takes longer prompts")}

        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        out_path = RENDER_DIR / (render_names.unguessable(
            f"c{concept_id}-s{shot_n}{f'-p{part}' if part else ''}-{stamp}") + ".mp4")
        key_source = KEY_SOURCE
        charge = charging.Charge(
            account_id, provider="fal", ref=out_path.name,
            estimate_usd=estimate_cost(1, model=model, duration=duration,
                                       resolution=resolution, references=len(ref_urls)),
            key_source=key_source, dsn=db_path, quote=quote, model=model)
        platform = model_spec(model)["platform"]
        base_params = {"provider": "fal", "model": model,
                       "duration": duration,
                       "resolution": resolution or model_spec(model)["default_resolution"],
                       "concept_id": concept_id, "shot_n": shot_n,
                       **({"part": part} if part else {}),
                       **({"one_clip": True} if one_clip else {}),
                       **({"references": len(ref_urls)} if ref_urls else {}),
                       "prompt_image": bool(image_url),
                       "key_source": key_source,
                       # which per-model rule shaped the prompt, when one did:
                       # how its keep rate is read beside "as written"
                       **({"prompt_rule": shaped["rule"]}
                          if shaped["rule"] != prompts_for.UNCHANGED else {}),
                       **brand_kits.provenance(kit),
                       **fal_requests.ref_params(charge.ref)}
        # everything the tail below needs, persisted with fal's receipt so
        # a worker that dies mid-poll can still be finished by the sweep
        track = {"kind": "shot", "concept_id": concept_id, "shot_n": shot_n,
                 "part": part, "model": model, "duration": duration,
                 "resolution": resolution, "prompt": prompt,
                 "references": len(ref_urls),
                 "platform": platform,
                 "params": base_params}

        def row_params():
            return {**base_params, **charge.params()}

        def shot_row():
            return _shot_row_for_prompt(
                prompt, db_path, "auto-created by fal.generate_for_shot", account_id)

        with generative.failed_attempt_row(
                charge, platform, prompt,
                safe_error=lambda e: _safe_error(e, account_id),
                shot_row=shot_row, params=row_params,
                dsn=db_path, account_id=account_id):
            generate_video(prompt, out_path, model=model, image_url=image_url,
                           duration=duration, resolution=resolution,
                           aspect_ratio=shot_aspect(shot, model),
                           negative_prompt=shaped["negative_prompt"],
                           http=http, db_path=db_path, approved=approved,
                           account_id=account_id, charge=charge, track=track,
                           **({"reference_urls": ref_urls} if ref_urls else {}))

        result = _finish_shot(
            track, out_path,
            settle=lambda gid: charge.settle(generation_id=gid),
            extra_params=charge.params(), db_path=db_path, account_id=account_id)
        fal_requests.resolve(charge.ref, "rendered", account_id=account_id,
                             generation_id=result["generation_id"], dsn=db_path)
        return result
    except ledger.InsufficientCredit as e:
        return {"ok": False, "error": charging.refusal(e)}
    except Exception as e:
        return {"ok": False, "error": _safe_error(e, account_id)}


def _finish_shot(track: dict, out_path: Path, *, settle, extra_params: dict,
                 db_path=None, account_id: Optional[int] = None,
                 generation_id: Optional[int] = None) -> dict:
    """The tail of a shot render once the clip is on disk: the generations
    row, the settle, publish, attach to the concept (or to its part), and
    the Assets wall. ONE implementation for the live worker and for the
    sweep that finishes a worker's job after it died (src/fal_requests.py)
    -- two copies of "attach the clip" are two things that drift.

    `generation_id` is given when the row already exists (the worker died
    after writing it); the row is then reused, never duplicated.
    """
    from . import preprod, render_assets, timeline
    kwargs = {"dsn": db_path} if db_path is not None else {}
    concept_id, shot_n, part = track["concept_id"], track["shot_n"], track.get("part")
    prompt, platform, model = track["prompt"], track["platform"], track["model"]
    params = {**track["params"], **extra_params}
    if generation_id is None:
        shot_row_id = _shot_row_for_prompt(
            prompt, db_path, "auto-created by fal.generate_for_shot", account_id)
        generation_id = generative.record_generation(
            shot_row_id, platform, prompt,
            params=params,
            output_path=str(out_path),
            cost_usd=estimate_cost(1, model=model, duration=track["duration"],
                                   resolution=track.get("resolution"),
                                   references=track.get("references") or 0),
            **kwargs,
            account_id=account_id)
    settle(generation_id)

    media_url = _publish(out_path, "video/mp4", account_id)
    if part:
        timeline.attach_part(concept_id, shot_n, part, "media_url", media_url,
                             db_path=db_path, account_id=account_id)
    else:
        preprod.set_shot_media_url(concept_id, shot_n, media_url,
                                   **kwargs, account_id=account_id)
    asset = render_assets.record_best_effort(
        account_id=account_id,
        generation_id=generation_id, tool=platform, model=model,
        media_kind="video", prompt=prompt, media_url=media_url,
        output_path=str(out_path),
        concept_id=concept_id, shot_n=shot_n,
        metadata=params,
        dsn=db_path,
    )
    return {"ok": True, "media_url": media_url,
            "generation_id": generation_id, "path": str(out_path),
            "asset_id": asset["id"], "asset_rag": asset["rag"],
            "error": None}


def _recovered_params(row: dict, track: dict) -> dict:
    """The row params the dead worker would have written: its own, plus
    the ledger ref when it had taken a hold (Charge.params's rule)."""
    extra = ledger.ref_params(row["ref"]) if row.get("hold_id") is not None else {}
    return {**(track.get("params") or {}), **extra}


def _finish_recovered(row: dict, out_path: Path, *, generation_id: Optional[int],
                      dsn=None) -> dict:
    """fal_requests' sweep found a finished job and has the clip on disk:
    do what the worker's caller would have done after generate_video
    returned, per the `track` it persisted."""
    track = json.loads(row.get("context_json") or "{}")
    account_id = row["account_id"]
    kind = track.get("kind")
    extra = ledger.ref_params(row["ref"]) if row.get("hold_id") is not None else {}

    def settle(gid):
        fal_requests._settle(row, gid, dsn)

    if kind == "shot":
        result = _finish_shot(track, out_path, settle=settle, extra_params=extra,
                              db_path=dsn, account_id=account_id,
                              generation_id=generation_id)
        generation_id = result["generation_id"]
    elif kind == "row":
        if generation_id is None:
            kwargs = {"dsn": dsn} if dsn is not None else {}
            shot_id = track.get("shot_id") or _shot_row_for_prompt(
                track["prompt"], dsn, track.get("note") or "auto-created by fal",
                account_id)
            generation_id = generative.record_generation(
                shot_id, track["platform"], track["prompt"],
                params=_recovered_params(row, track),
                output_path=str(out_path), cost_usd=track.get("cost_usd"),
                **kwargs, account_id=account_id)
        settle(generation_id)
    else:
        # a bare generate_video: it wrote no row, so the sweep writes none
        settle(None)
    fal_requests.resolve(row["ref"], "rendered (recovered)", account_id=account_id,
                         generation_id=generation_id, dsn=dsn)
    return {"ref": row["ref"], "outcome": "rendered", "generation_id": generation_id}


def _record_recovered_failure(row: dict, reason: str, *, dsn=None) -> Optional[int]:
    """The failed-attempt row `generative.failed_attempt_row` would have
    written had the worker been alive to see fal say no."""
    track = json.loads(row.get("context_json") or "{}")
    if track.get("kind") not in ("shot", "row"):
        return None
    account_id = row["account_id"]

    def shot_row():
        return track.get("shot_id") or _shot_row_for_prompt(
            track["prompt"], dsn, track.get("note") or "auto-created by fal",
            account_id)

    return generative.record_failure(
        track["platform"], track["prompt"], reason, shot_row=shot_row,
        params=_recovered_params(row, track), dsn=dsn, account_id=account_id)


def generate_from_prompt(prompt: str, *, reference_image=None, db_path=None,
                         model: str = DEFAULT_MODEL, resolve_photo=None,
                         http=None, approved: Optional[bool] = None,
                         account_id: Optional[int] = None,
                         quote=None, duration: Optional[int] = None,
                         resolution: Optional[str] = None,
                         aspect_ratio: Optional[str] = None,
                         source: str = "workflow", bank: bool = False,
                         project_id: Optional[int] = None,
                         references=None,
                         reference_videos=None,
                         camera_motion: Optional[str] = None) -> dict:
    """
    Never raises: {"ok", "media_url", "generation_id", "path", "error"}.
    The free-standing render behind the Director canvas's Generate node.
    `references` (2026-10-25, the Video page) are pictures the model is held
    to on its reference-to-video endpoint (REF2V), each made fetchable like
    a start frame; one that cannot be is dropped and `references` on the
    result says how many went.

    `duration` / `resolution` / `aspect_ratio` (2026-10-07, the MCP's
    generate_video) are the caller's pick, priced and sent as given; None
    keeps what this door always did (DEFAULT_DURATION, the model's default
    resolution, DEFAULT_ASPECT). The caller refuses a value the model does
    not take (providers.check_render_choice) -- build_body only clamps.
    `source` labels the generations row (still "workflow" for the canvas).
    `bank` (the MCP's) files the finished clip on the Assets wall like a
    still or a Queue clip; off, this door never has (the canvas keeps what
    it does), and the result then carries no asset_id. `project_id`
    (2026-10-08) files the clip under a project -- on the row's params and
    so on the Assets wall's metadata -- for a render no scene carries.
    `reference_videos` / `camera_motion` (2026-11-03) are the Video page's
    Camera move (src/camera.py), sent as given (build_body refuses a value
    the model does not take).
    """
    kwargs = {"dsn": db_path} if db_path is not None else {}

    try:
        prompt = (prompt or "").strip()
        if not prompt:
            return {"ok": False, "error": "an empty prompt renders nothing"}

        # a fresh DB has no generations table until something inits it;
        # the cap count must not be the thing that discovers that
        generative.ensure(**kwargs)
        refusal = _cap_refusal(1, db_path, account_id)
        if refusal:
            return {"ok": False, "error": refusal}

        image_url = as_image_url(reference_image, resolve_photo=resolve_photo,
                                 account_id=account_id)
        ref_urls = [u for u in (as_image_url(r, resolve_photo=resolve_photo, account_id=account_id)
                                for r in (references or [])) if u]
        if references and not ref_urls:
            return {"ok": False, "error": "none of the reference pictures could be read"}
        # a start frame the person picked and the model cannot be handed is
        # refused, never quietly rendered as text-to-video (2026-10-27)
        if reference_image and not image_url:
            return {"ok": False, "error": "the start frame could not be read"}
        # filed under a project that picked a brand kit: its look rides along
        from . import brand_kits
        kit = brand_kits.for_project_id(project_id, db_path, account_id=account_id)
        prompt = brand_kits.dress(prompt, kit)

        seconds = duration if duration is not None else DEFAULT_DURATION
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        out_path = RENDER_DIR / (render_names.unguessable(f"wf-{stamp}") + ".mp4")
        key_source = KEY_SOURCE
        usd = estimate_cost(1, model=model, duration=seconds, resolution=resolution,
                            references=len(ref_urls), start_frame=bool(image_url))
        charge = charging.Charge(
            account_id, provider="fal", ref=out_path.name,
            estimate_usd=usd,
            key_source=key_source, source=source, dsn=db_path,
            quote=quote, model=model)
        platform = model_spec(model)["platform"]
        base_params = {"provider": "fal", "model": model,
                       "duration": seconds, "source": source,
                       **({"resolution": resolution} if resolution else {}),
                       **({"project_id": int(project_id)} if project_id else {}),
                       **brand_kits.provenance(kit),
                       "prompt_image": bool(image_url),
                       **({"references": len(ref_urls)} if ref_urls else {}),
                       **({"camera_motion": camera_motion} if camera_motion else {}),
                       **({"reference_videos": len(reference_videos)} if reference_videos else {}),
                       "key_source": key_source,
                       **fal_requests.ref_params(charge.ref)}
        track = {"kind": "row", "platform": platform, "prompt": prompt,
                 "shot_id": None, "params": base_params,
                 "cost_usd": usd,
                 "note": "auto-created by fal.generate_from_prompt"}

        def row_params():
            return {**base_params, **charge.params()}

        def shot_row():
            return _shot_row_for_prompt(
                prompt, db_path, "auto-created by fal.generate_from_prompt", account_id)

        with generative.failed_attempt_row(
                charge, model_spec(model)["platform"], prompt,
                safe_error=lambda e: _safe_error(e, account_id),
                shot_row=shot_row, params=row_params,
                dsn=db_path, account_id=account_id):
            generate_video(prompt, out_path, model=model, image_url=image_url,
                           http=http, db_path=db_path, approved=approved,
                           account_id=account_id, charge=charge, track=track,
                           **({"reference_urls": ref_urls} if ref_urls else {}),
                           **({"reference_videos": list(reference_videos)} if reference_videos else {}),
                           **({"camera_motion": camera_motion} if camera_motion else {}),
                           **({"duration": seconds} if duration is not None else {}),
                           **({"resolution": resolution} if resolution else {}),
                           **({"aspect_ratio": aspect_ratio} if aspect_ratio else {}))

        shot_row_id = shot_row()
        generation_id = generative.record_generation(
            shot_row_id, platform, prompt,
            params=row_params(),
            output_path=str(out_path),
            cost_usd=track["cost_usd"],
            **kwargs,
            account_id=account_id)
        charge.settle(generation_id=generation_id)
        fal_requests.resolve(charge.ref, "rendered", account_id=account_id,
                             generation_id=generation_id, dsn=db_path)
        media_url = _publish(out_path, "video/mp4", account_id)
        extra = {}
        if bank:
            from . import render_assets
            asset = render_assets.record_best_effort(
                account_id=account_id, generation_id=generation_id, tool=platform,
                model=model, media_kind="video", prompt=prompt, media_url=media_url,
                output_path=str(out_path), metadata=row_params(), dsn=db_path)
            extra = {"asset_id": asset.get("id")}
        # how many held pictures went out: one that could not be fetched did
        # not, and the Video page says so
        if references:
            extra["references"] = len(ref_urls)
        return {"ok": True, "media_url": media_url,
                "generation_id": generation_id, "path": str(out_path),
                "error": None, **extra}
    except ledger.InsufficientCredit as e:
        return {"ok": False, "error": charging.refusal(e)}
    except Exception as e:
        return {"ok": False, "error": _safe_error(e, account_id)}


def generate_image_from_prompt(prompt: str, *, db_path=None, http=None,
                               model: str = DEFAULT_IMAGE_MODEL,
                               approved: Optional[bool] = None,
                               account_id: Optional[int] = None,
                               aspect: Optional[str] = None,
                               reference_urls=None,
                               concept_id: Optional[int] = None,
                               source: str = "workflow",
                               bank: bool = True,
                               project_id: Optional[int] = None,
                               quote=None, brand_kit: bool = True,
                               dressed_kit: Optional[dict] = None,
                               provenance: Optional[dict] = None) -> dict:
    """
    Never raises: {"ok", "media_url", "generation_id", "path", "error",
    "references", "asset_id"}.
    `dressed_kit` (2026-10-24) is the kit the CALLER already put into the
    prompt: it is recorded, never added again (the Create still, which
    dresses once in the route). `provenance` rides into the generations row
    and the Library's metadata as given (the provenance rule: no columns).
    A still on one of IMAGE_MODELS -- the composer's alternative to
    nano_banana (2026-10-04), on the same key and the same gates as the
    clips. Logged under IMAGE_LOG_TOOL so it never lands in the video
    scoreboards or moves the video cap.

    CHARGED like a Nano still (nano_banana.generate_from_prompt's shape):
    the hold is taken before the submit at image_usd(model, aspect),
    settled on the generations row, released when no image came back or
    nothing recorded it. Exempt accounts and the unowned pool take no
    hold. `references` on the result says how many of `reference_urls`
    the model was actually handed (0 on a text-only model), so the route
    can tell the person rather than let a dropped reference pass as used.
    `quote` (2026-10-08) is a verified pricing.StudioQuote when the caller
    holds one (the MCP studio surface): the hold is then its credits, the
    number the person said yes to, rather than a re-derivation.
    """
    from . import pricing, render_assets
    kwargs = {"dsn": db_path} if db_path is not None else {}

    try:
        prompt = (prompt or "").strip()
        if not prompt:
            return {"ok": False, "error": "an empty prompt renders nothing"}
        if model not in IMAGE_MODELS:
            return {"ok": False,
                    "error": f"image model must be one of {IMAGE_MODEL_NAMES}, got {model!r}"}

        generative.ensure(**kwargs)
        # Images are counted on their own tool name, so the wall they hit
        # is the image count -- a still must not eat a clip's budget.
        refusal = generative.cap_error(
            IMAGE_LOG_TOOL, 1, account_id=account_id,
            per_account=DAILY_CAP, ceiling=GLOBAL_DAILY_CAP,
            dsn=db_path, env_prefix="FAL", phrase="images generated",
        )
        if refusal:
            return {"ok": False, "error": refusal}

        # a still filed under a project (or a scene) that picked a brand kit:
        # its look in words. Not its reference images -- on these models a
        # picture can move the price past the one the person was shown.
        from . import brand_kits
        # `brand_kit=False` is the composer's kit chip switched off for one still
        kit = dressed_kit
        if kit is None and brand_kit:
            kit = (brand_kits.for_project_id(project_id, db_path, account_id=account_id)
                   or brand_kits.for_concept(concept_id, db_path, account_id=account_id))
            prompt = brand_kits.dress(prompt, kit)

        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        who = f"c{concept_id}-" if concept_id else ""
        out_path = RENDER_DIR / (render_names.unguessable(f"{model}-{who}{stamp}") + ".jpg")
        _, _, used = image_request(model, prompt, aspect=aspect,
                                   reference_urls=reference_urls)
        usd = image_usd(model, aspect, references=used)

        charge = charging.Charge(
            account_id, provider="fal", ref=charging.attempt_ref(out_path),
            estimate_usd=usd, dsn=db_path, quote=quote)
        try:
            charge.take()     # an empty balance refuses HERE: no fal call
        except ledger.InsufficientCredit as e:
            return {"ok": False, "media_url": None, "generation_id": None,
                    "path": None, "error": charging.refusal(e, "this still")}
        try:
            charge.submitted()
            generate_image(prompt, out_path, model=model, http=http,
                           db_path=db_path, approved=approved, account_id=account_id,
                           aspect=aspect, reference_urls=reference_urls)
        except Exception as e:
            charge.release(f"fal image: {type(e).__name__}")
            raise

        params = {"provider": "fal", "model": model, "source": source,
                  "key_source": KEY_SOURCE, "references": used,
                  **({"aspect": aspect} if aspect else {}),
                  **({"concept_id": concept_id} if concept_id else {}),
                  # a still no scene carries, filed under a project (2026-10-08)
                  **({"project_id": int(project_id)} if project_id else {}),
                  **brand_kits.provenance(kit),
                  **(provenance or {}),
                  **charge.params()}
        try:
            shot_row_id = _shot_row_for_prompt(
                prompt, db_path, "auto-created by fal.generate_image_from_prompt",
                account_id)
            generation_id = generative.record_generation(
                shot_row_id, IMAGE_LOG_TOOL, prompt,
                params=params,
                output_path=str(out_path),
                cost_usd=usd,
                **kwargs,
                account_id=account_id)
        except Exception as e:
            charge.release(f"fal image: unrecorded ({type(e).__name__})")
            raise
        charge.settle(generation_id=generation_id)

        media_url = _publish(out_path, "image/jpeg", account_id)
        asset = {"id": None, "rag": None}
        if bank:
            asset = render_assets.record_best_effort(
                account_id=account_id, generation_id=generation_id,
                tool=IMAGE_LOG_TOOL, model=model, media_kind="image",
                prompt=prompt, media_url=media_url, output_path=str(out_path),
                concept_id=concept_id, metadata=params, dsn=db_path)
        return {"ok": True, "media_url": media_url,
                "generation_id": generation_id, "path": str(out_path),
                "references": used, "asset_id": asset["id"],
                "credits": pricing.credits_for(pricing.usd_micros(usd)),
                "error": None}
    except Exception as e:
        return {"ok": False, "error": _safe_error(e, account_id)}


# --------------------------------------------------------------------------
# one module, many platforms
# --------------------------------------------------------------------------
class _PlatformConnector:
    """This module, bound to ONE shot.PLATFORMS name and its model.

    orchestrator.generate_render looks a connector up by uppercase tool
    name and calls generate_candidates(prompt, out_dir, n=, db_path=,
    account_id=) on it. The three existing connectors are modules because
    each is one vendor with one model family; fal is one vendor behind
    FOUR platform names, and four registry entries would have made it look
    like four vendors -- so it stays a single entry in
    providers.VIDEO_PROVIDERS and this is the binding the orchestrator
    holds instead.

    It carries the full REQUIRED shape, not just generate_candidates, so a
    router handed one of these behaves exactly as it does with a module.
    PROVIDER says which entry in VIDEO_PROVIDERS this really is, so
    generate_render's failover can exclude fal itself after a fal failure
    rather than "retrying" on the same vendor that just failed.
    """

    PROVIDER = "fal"

    def __init__(self, platform: str):
        self.platform = platform
        self.model = model_for_platform(platform)

    def __repr__(self) -> str:                      # pragma: no cover - debug aid
        return f"<fal connector {self.platform} -> {self.model}>"

    def generate_video(self, prompt, out_path, **kw):
        kw.setdefault("model", self.model)
        return generate_video(prompt, out_path, **kw)

    def generate_candidates(self, prompt, out_dir, n: int = 3, **kw):
        kw.setdefault("model", self.model)
        return generate_candidates(prompt, out_dir, n, **kw)

    def generate_for_shot(self, concept_id, shot_n, **kw):
        # part of the providers.REQUIRED contract since 2026-09-08, and a
        # binding that did not carry it would be a router's "module"
        # missing the one function the spend gate calls
        kw.setdefault("model", self.model)
        return generate_for_shot(concept_id, shot_n, **kw)

    def estimate_cost(self, n: int, **kw):
        kw.setdefault("model", self.model)
        return estimate_cost(n, **kw)

    def spend_approved(self, approved: Optional[bool] = None):
        return spend_approved(approved)

    def has_key(self, account_id: Optional[int] = None):
        return has_key(account_id)

    def generations_today(self, db_path=None, **kw):
        return generations_today(db_path, **kw)


def connector(platform: str) -> _PlatformConnector:
    """The binding orchestrator.generate_render's connectors dict holds
    for KLING / LTX / WAN / SEEDANCE."""
    return _PlatformConnector(platform)
