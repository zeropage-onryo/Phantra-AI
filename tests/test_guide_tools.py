"""The Guide's tools (src/guide_tools.py).

Read tools run inside a turn; write tools come back as a proposal and
run only on the click; no URL gets through.

Until 2026-10-11 this file was "the board behind the Guide": the module
bridged to the repo's MCP server and published its board tools (`board`,
`sparks`, `stats`, `tonight`, `add_spark`, `reference`). The board is gone
(docs/tasks/task-higgsfield-shape.md, step 3), so the first tests here say
what is NOT offered any more, and the generic turn tests use the tools
that are left as their stand-ins.
"""
import json
import types as pytypes

import pytest
from fastapi.testclient import TestClient

from app import api, auth
from app.main import app
from src import creative_guide, entities, gemini_utils, guide_tools, preprod

BOARD_TOOLS = ("board", "sparks", "stats", "tonight", "add_spark", "reference",
               "images_for", "pick", "archive", "capture", "research", "generate")


@pytest.fixture
def tmp_db(pg, monkeypatch):
    preprod.init(pg)
    entities.init(pg)
    monkeypatch.setenv("DATABASE_URL", pg)
    return pg


# ---------- no board ----------

def test_the_guide_is_offered_no_board_tool():
    """Nothing bridged from the MCP server, on any kind of turn: the
    plain one, the pill's, the composer's."""
    assert guide_tools.TOOLS == () == guide_tools.READ_TOOLS + guide_tools.WRITE_TOOLS
    assert guide_tools.session()[0] == []                           # no tools at all
    for kwargs in ({"local": True}, {"local": True, "maker": True},
                   {"local": True, "maker": True, "makes": ("make_image",)}):
        names = {s["name"] for s in guide_tools.session(**kwargs)[0]}
        assert names.isdisjoint(BOARD_TOOLS), names & set(BOARD_TOOLS)
        assert {"find_references", "keep_references", "search_footage"} <= names


def test_the_guide_needs_no_mcp_package(monkeypatch):
    """It opened an in-process MCP server for the board's tools; with none
    left to fetch, the module does not import `mcp` at all."""
    import builtins
    real = builtins.__import__

    def no_mcp(name, *a, **k):
        if name == "mcp" or name.startswith("mcp."):
            raise ImportError("no mcp here")
        return real(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", no_mcp)
    assert guide_tools.available() is True
    specs, run_tool = guide_tools.session(local=True, maker=True)
    assert "make_video" in {s["name"] for s in specs}
    assert not hasattr(guide_tools, "build")


def test_the_guide_prompts_offer_no_board_tool():
    """The instructions a turn is handed name only tools it can be handed."""
    text = creative_guide.instructions(with_tools=True, maker=True,
                                       with_plan=True)
    for gone in ("add_spark", "banked sparks", "pipeline stats", "the board of concepts",
                 "approving in the Queue", "the Queue is where"):
        assert gone not in text, gone
    assert "find_references" in text and "Render button" in text


# ---------- reads run, writes wait ----------

def test_a_write_tool_is_refused_from_the_model_and_a_stranger_tool_from_anyone(tmp_db):
    _, run_tool = guide_tools.session(dsn=tmp_db, local=True)
    with pytest.raises(guide_tools.Refused, match="needs a click"):
        run_tool("keep_references", {"candidate_ids": ["c-1"]})
    for gone in ("stats", "add_spark", "board"):
        with pytest.raises(guide_tools.Refused, match="not reachable"):
            run_tool(gone, {})
    # a turn that was not handed the assistant's own tools cannot run them
    _, bare = guide_tools.session(dsn=tmp_db)
    with pytest.raises(guide_tools.Refused, match="not reachable"):
        bare("find_references", {"scene": "a wet seat"})


# ---------- no URL, no stranger ----------

@pytest.mark.parametrize("name,args", [
    ("keep_references", {"candidate_ids": ["https://cdn.example/photo.jpg"]}),
    ("find_references", {"scene": "see www.example.com/moodboard"}),
    ("search_footage", {"query": "shot.png"}),
    ("keep_references", {}),                                # no candidate at all
    ("reference", {"finding_id": 1, "candidate_id": "c_9f"}),   # the board's, gone
    ("add_spark", {"spark": "a wet seat"}),
    ("board", {}),
    ("pick", {"idea_id": 1}),
    ("research", {}),
])
def test_check_args_refuses(name, args):
    with pytest.raises(guide_tools.Refused):
        guide_tools.check_args(name, args)


def test_check_args_passes_candidate_ids():
    assert guide_tools.check_args("keep_references", {"candidate_ids": [" c_9f ", "c_a1"]}) == {
        "candidate_ids": ["c_9f", "c_a1"]}


# ---------- the turn ----------

class _Resp:
    """The shape of a google-genai response this code reads: `.text`,
    `.function_calls`, `.candidates[0].content`."""
    def __init__(self, text=None, calls=()):
        self.text = text
        self.function_calls = [pytypes.SimpleNamespace(name=n, args=a) for n, a in calls]
        content = pytypes.SimpleNamespace(role="model", parts=[])
        self.candidates = [pytypes.SimpleNamespace(content=content)]


def _turn(monkeypatch, responses, run_tool):
    calls = []

    def generate(client, model, contents, **kwargs):
        calls.append(kwargs)
        r = responses.pop(0)
        return r if kwargs.get("raw") else r.text

    monkeypatch.setattr(gemini_utils, "generate_with_retry", generate)
    obj = lambda **props: {"type": "object", "properties": props}          # noqa: E731
    # a read and a write the Guide still has, as the turn's stand-ins
    specs = [{"name": "search_footage", "description": "search the clips", "write": False,
              "input_schema": obj(query={"type": "string"})},
             {"name": "keep_references", "description": "keep", "write": True,
              "input_schema": obj(candidate_ids={"type": "array"})}]
    reply = creative_guide.respond(
        creative_guide.Conversation(messages=[{"role": "user", "content": "is there a shot of the can?"}]),
        client=object(), grounding={}, tools=specs, run_tool=run_tool)
    return reply, calls


def test_a_read_call_runs_and_the_answer_names_it(monkeypatch):
    ran = []

    def run_tool(name, args):
        ran.append((name, args))
        return json.dumps({"moments": [{"handle": "gen:7", "at": 2.0, "text": "the can"}]})

    answer = json.dumps({"message": "One moment: the can, in gen:7.", "choices": [], "brief": ""})
    reply, calls = _turn(monkeypatch, [_Resp(calls=[("search_footage", {"query": "the can"})]),
                                       _Resp(text=answer)], run_tool)
    assert ran == [("search_footage", {"query": "the can"})]
    assert reply["message"].startswith("One moment")
    assert reply["tool_runs"] == [{"tool": "search_footage", "args": {"query": "the can"}, "ok": True}]
    assert reply["proposal"] is None
    assert calls[0]["raw"] is True and calls[0]["config"].tools   # declarations were sent


def test_a_write_call_becomes_a_proposal_and_does_not_run(monkeypatch):
    def run_tool(name, args):
        pytest.fail(f"{name} ran from the model's say-so")

    proposal = _Resp(calls=[("keep_references", {"candidate_ids": ["c-1", "c-2"]})])
    reply, calls = _turn(monkeypatch, [proposal], run_tool)
    assert reply["proposal"] == {"tool": "keep_references", "args": {"candidate_ids": ["c-1", "c-2"]},
                                 "label": guide_tools.WRITE_LABELS["keep_references"]}
    assert "Confirm" in reply["message"]
    assert len(calls) == 1


def test_a_proposal_with_a_url_is_refused_not_carried(monkeypatch):
    with pytest.raises(guide_tools.Refused):
        _turn(monkeypatch, [_Resp(calls=[("keep_references", {"candidate_ids": ["https://x.y/z.jpg"]})])],
              lambda n, a: "")


def test_unparseable_answer_gets_one_schema_call(monkeypatch):
    answer = json.dumps({"message": "Nothing open.", "choices": [], "brief": ""})
    reply, calls = _turn(monkeypatch, [_Resp(text="Sure! Nothing is open right now."), _Resp(text=answer)],
                         lambda n, a: "{}")
    assert reply["message"] == "Nothing open."
    assert len(calls) == 2 and calls[1]["config"].tools is None
    assert calls[1]["config"].response_json_schema


def test_tool_budget_ends_the_loop(monkeypatch):
    n = creative_guide.MAX_TOOL_CALLS
    responses = [_Resp(calls=[("search_footage", {"query": "x"})]) for _ in range(n + 1)]
    responses.append(_Resp(text=json.dumps({"message": "done", "choices": [], "brief": ""})))
    reply, calls = _turn(monkeypatch, responses, lambda name, args: "{}")
    assert reply["message"] == "done"
    assert sum(1 for r in reply["tool_runs"] if r["ok"]) == n


def test_without_tools_the_turn_is_unchanged(monkeypatch):
    seen = {}

    def generate(client, model, contents, **kwargs):
        seen.update(kwargs)
        return json.dumps({"message": "Who is waiting?", "choices": [], "brief": ""})

    monkeypatch.setattr(gemini_utils, "generate_with_retry", generate)
    reply = creative_guide.respond(creative_guide.Conversation(messages=[{"role": "user", "content": "x"}]),
                                   client=object(), grounding={})
    assert reply["proposal"] is None and reply["tool_runs"] == []
    assert "raw" not in seen and seen["config"].tools is None
    assert "keep_references" not in seen["config"].system_instruction


# ---------- the click ----------

@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(auth, "current_user", lambda request: {"id": "guide-user"})
    monkeypatch.setattr(auth, "current_account", lambda request: {"slug": "phantra"})
    app.dependency_overrides[auth.current_account_id] = lambda: 42
    yield TestClient(app, headers={"X-Phantra-Model-Connection": "1"})
    app.dependency_overrides.pop(auth.current_account_id, None)


def test_act_needs_the_header(monkeypatch):
    monkeypatch.setattr(auth, "current_user", lambda request: {"id": "u"})
    app.dependency_overrides[auth.current_account_id] = lambda: 42
    try:
        r = TestClient(app).post("/api/creative-guide/act", json={"tool": "keep_references", "args": {}})
        assert r.status_code == 403
    finally:
        app.dependency_overrides.pop(auth.current_account_id, None)


@pytest.mark.parametrize("body", [
    {"tool": "pick", "args": {"idea_id": 1}},
    {"tool": "board", "args": {}},
    {"tool": "research", "args": {}},
    # the board's two writes, which this route ran until 2026-10-11
    {"tool": "add_spark", "args": {"spark": "a wet seat"}},
    {"tool": "reference", "args": {"finding_id": 1, "candidate_id": "c_9f"}},
    {"tool": "search_footage", "args": {"query": "x"}},      # a read is not an action
    {"tool": "", "args": {}},
])
def test_act_refuses_anything_but_a_write_tool(client, monkeypatch, body):
    monkeypatch.setattr(guide_tools, "run", lambda *a, **k: pytest.fail("ran"))
    assert client.post("/api/creative-guide/act", json=body).status_code == 400


def test_act_refuses_a_url_before_running(client, monkeypatch):
    monkeypatch.setattr(guide_tools, "run", guide_tools.run)   # the real one, up to check_args
    r = client.post("/api/creative-guide/act",
                    json={"tool": "keep_references", "args": {"candidate_ids": ["https://a/b.jpg"]}})
    assert r.status_code == 400 and r.json()["error"]["code"] == "refused"


def test_act_runs_the_write_as_the_signed_in_account(client, monkeypatch):
    seen = {}

    def run(tool, args, *, dsn=None, account_id=None):
        seen.update(tool=tool, args=args, account_id=account_id)
        return json.dumps({"kept": [{"id": "c-1", "url": "/refs/abc.jpg"}], "refused": []})

    monkeypatch.setattr(guide_tools, "run", run)
    r = client.post("/api/creative-guide/act",
                    json={"tool": "keep_references", "args": {"candidate_ids": ["c-1"]}})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "tool": "keep_references",
                        "result": {"kept": [{"id": "c-1", "url": "/refs/abc.jpg"}], "refused": []}}
    assert seen == {"tool": "keep_references", "args": {"candidate_ids": ["c-1"]},
                    "account_id": 42}


def test_turn_degrades_without_tools(monkeypatch):
    monkeypatch.setattr(guide_tools, "session", lambda **k: (_ for _ in ()).throw(RuntimeError("no db")))
    assert api._guide_tools(42) == (None, None)


# --- the brain makes (2026-10-04) --------------------------------------------
# The composer has no Guide toggle: every send is a Guide turn, and the
# model decides between talking and making through make_image /
# make_video. Those are proposals the STUDIO runs; this module never does.

def test_make_tools_are_published_only_to_a_maker_turn(monkeypatch):
    specs, _ = guide_tools.session(local=True)
    assert {s["name"] for s in specs}.isdisjoint(guide_tools.MAKE_TOOLS)
    specs, run_tool = guide_tools.session(local=True, maker=True)
    names = {s["name"] for s in specs}
    assert set(guide_tools.MAKE_TOOLS) <= names
    assert all(s["write"] for s in specs if s["name"] in guide_tools.MAKE_TOOLS)
    # a make is a write: the model's own call is refused mid-turn like any write
    with pytest.raises(guide_tools.Refused):
        run_tool("make_image", {"prompt": "a can"})


def test_the_pill_is_handed_the_still_and_never_the_scene(monkeypatch):
    """The assistant pill (2026-10-08) draws a still behind the same Approve
    card the composer shows; a scene stays the composer's."""
    specs, _ = guide_tools.session(local=True, maker=True, makes=("make_image",))
    names = {s["name"] for s in specs}
    assert "make_image" in names and "make_video" not in names
    assert guide_tools.SHEET_TOOL not in names      # the element sheet is the composer's
    from src import creative_guide
    assert creative_guide.MAKES_FOR["still"] == ("make_image",)
    assert creative_guide.MAKES_FOR["image"] is None and creative_guide.MAKES_FOR["video"] is None
    assert "make_image" in creative_guide.OUTPUT_NOTES["still"]


def test_a_make_call_ends_the_turn_as_a_proposal_with_a_clean_prompt(monkeypatch):
    calls = []
    proposal = _Resp(calls=[("make_image", {"prompt": "  a wet   steel counter ", "aspect": "4:5",
                                             "seconds": 9})])
    reply, _ = _turn(monkeypatch, [proposal], lambda n, a: calls.append(n))
    assert calls == []
    assert reply["proposal"] == {"tool": "make_image", "args": {"prompt": "a wet steel counter",
                                                               "aspect": "4:5"},
                                 "label": guide_tools.WRITE_LABELS["make_image"]}
    # the line above the composer's Approve is what will be drawn, never the
    # stock "I can ...: {json}. Confirm on the card" a board write carries
    assert reply["message"] == "a wet steel counter"


# THE PHOTO CHECK (2026-10-16): a Video turn with nothing to hold a scene to
# is told, before make_video, that the scene would be an unrenderable draft.

def test_photo_note_only_for_a_video_turn_with_nothing_to_hold_it(monkeypatch):
    from src import creative_guide, preprod
    note = creative_guide.photo_note
    monkeypatch.setattr(preprod, "refs_required", lambda: True)
    assert note("video", (), {"references": "", "cast": "", "locations": []}) == creative_guide.NO_PHOTO_NOTE
    assert note("video", (), {}) == creative_guide.NO_PHOTO_NOTE
    assert note("video", [(b"x", "image/jpeg", "Can")], {}) == ""          # a photo attached
    assert note("video", (), {"cast": "MAYA: ..."}) == ""                    # an element named
    assert note("video", (), {"locations": [{"name": "Diner"}]}) == ""       # a place named
    assert note("image", (), {}) == "" and note(None, (), {}) == ""         # not a scene
    # a kit product named in the words, or a numbered result pointed at, holds it too
    from src import brand_kits
    monkeypatch.setattr(brand_kits, "named",
                        lambda kit, text, dsn=None: [{"name": "Gygler"}] if "gygler" in text.lower() else [])
    kit = {"id": 1, "spec": {}}
    assert note("video", (), {}, kit=kit, text="an ad for the Gygler app") == ""
    assert note("video", (), {}, kit=kit, text="an ad") == creative_guide.NO_PHOTO_NOTE
    assert note("video", (), {}, results=[{"n": 3}], text="animate #3") == ""
    assert note("video", (), {}, results=None, text="animate #3") == creative_guide.NO_PHOTO_NOTE
    monkeypatch.setattr(preprod, "refs_required", lambda: False)
    # the rule is off (the default): told to write it, never to ask first
    assert note("video", (), {}) == creative_guide.TEXT_ONLY_NOTE
    assert note("video", [(b"x", "image/jpeg", "Can")], {}) == ""


@pytest.mark.parametrize("image_refs, explore, told", [
    ((), False, True),
    ([(b"photo", "image/jpeg", "Can")], False, False),
    ((), True, False),
])
def test_a_video_turn_is_told_about_the_photo_before_it_writes(monkeypatch, image_refs, explore, told):
    from src import creative_guide, preprod
    monkeypatch.setattr(preprod, "refs_required", lambda: True)
    seen = []

    def generate(client, model, contents, **kwargs):
        seen.append(contents)
        r = _Resp(text=json.dumps({"message": "Got a photo of it?", "choices": [], "brief": ""}))
        return r if kwargs.get("raw") else r.text

    monkeypatch.setattr(gemini_utils, "generate_with_retry", generate)
    specs, run_tool = guide_tools.session(local=True, maker=not explore, explore=explore)
    creative_guide.respond(
        creative_guide.Conversation(messages=[{"role": "user", "content": "a rooftop chase"}]),
        client=object(), grounding={"references": "", "cast": "", "locations": []},
        image_refs=image_refs, tools=specs, run_tool=run_tool, output="video", explore=explore)
    last = " ".join(p.text or "" for p in seen[0][-1].parts)
    assert (creative_guide.NO_PHOTO_NOTE in last) is told


# FREE EDITS (2026-10-19): reformat and trim_clip, proposed by the brain and
# run at once by the studio through /api/quick-edit -- never by this module.

RESULTS = [{"n": 1, "kind": "still", "label": "a can"},
           {"n": 2, "kind": "clip", "label": "the pour"},
           {"n": 3, "kind": "scene", "label": "the diner"}]


def test_the_free_edits_are_published_to_the_composer_only():
    names = lambda **k: {s["name"] for s in guide_tools.session(local=True, **k)[0]}   # noqa: E731
    assert set(guide_tools.QUICK_TOOLS) <= names(maker=True)
    assert not set(guide_tools.QUICK_TOOLS) & names(maker=True, makes=("make_image",))  # the pill
    assert not set(guide_tools.QUICK_TOOLS) & names(maker=True, explore=True)
    assert not set(guide_tools.QUICK_TOOLS) & names()
    assert all(guide_tools.is_write(t) and guide_tools.is_quick(t) for t in guide_tools.QUICK_TOOLS)


@pytest.mark.parametrize("name, args, clean", [
    ("reformat", {"aspect": "9:16"}, {"aspect": "9:16", "fit": "pad"}),
    ("reformat", {"aspect": "1:1", "fit": "CROP", "on": 1}, {"aspect": "1:1", "fit": "crop", "on": 1}),
    ("reformat", {"aspect": "4:5", "on": "#2"}, {"aspect": "4:5", "fit": "pad", "on": 2}),
    ("trim_clip", {"start": 0, "end": 5}, {"start": 0.0, "end": 5.0}),
    ("trim_clip", {"start": 1.5, "end": 4, "on": 2}, {"start": 1.5, "end": 4.0, "on": 2}),
])
def test_a_free_edit_is_held_to_what_it_makes(name, args, clean):
    assert guide_tools.check_args(name, args, RESULTS) == clean


@pytest.mark.parametrize("name, args", [
    ("reformat", {"aspect": "3:2"}),                       # not a shape it makes
    ("reformat", {"aspect": "9:16", "fit": "stretch"}),
    ("reformat", {"aspect": "9:16", "on": 3}),             # a scene is not a picture
    ("reformat", {"aspect": "9:16", "on": 9}),             # no such result
    ("trim_clip", {"start": 5, "end": 2}),
    ("trim_clip", {"start": -1, "end": 2}),
    ("trim_clip", {"start": "a", "end": 2}),
    ("trim_clip", {"start": 0, "end": 2, "on": 1}),        # a still has no range
    ("reformat", {"aspect": "9:16", "fit": "https://x.example/a.jpg"}),
])
def test_a_free_edit_off_its_table_is_refused(name, args):
    with pytest.raises(guide_tools.Refused):
        guide_tools.check_args(name, args, RESULTS)


def test_a_free_edit_ends_the_turn_and_says_it_is_free(monkeypatch):
    calls = []
    reply, _ = _turn(monkeypatch, [_Resp(calls=[("reformat", {"aspect": "9:16", "fit": "crop"})])],
                     lambda n, a: calls.append(n))
    assert calls == []
    assert reply["proposal"]["tool"] == "reformat"
    assert reply["proposal"]["args"] == {"aspect": "9:16", "fit": "crop"}
    assert "9:16" in reply["message"] and "no credits" in reply["message"]


def test_act_refuses_a_free_edit(client, monkeypatch):
    res = client.post("/api/creative-guide/act", json={"tool": "reformat", "args": {"aspect": "9:16"}})
    assert res.status_code == 400


def test_quick_edit_checks_first_then_runs_as_a_job(client, monkeypatch):
    import time

    from src import mcp_server
    seen = []

    def run_reformat(ref, aspect, fit="pad", title="", project_id=None, *, account_id=None,
                     dry_run=False, dsn=None):
        seen.append((ref, aspect, fit, account_id, dry_run))
        if aspect not in ("9:16",):
            raise ValueError("aspect is one of 9:16, 16:9, 1:1, 4:5")
        if dry_run:
            return {"ok": True, "dry_run": True, "plan": {}}
        return {"ok": True, "media_url": "/renders/cut/x.mp4", "media_kind": "video",
                "ref": "gen:77", "credits": 0}

    monkeypatch.setattr(mcp_server, "run_reformat", run_reformat)
    bad = client.post("/api/quick-edit", json={"tool": "reformat", "source": "gen:5", "aspect": "3:2"})
    assert bad.status_code == 400
    assert client.post("/api/quick-edit", json={"tool": "nope", "source": "gen:5"}).status_code == 400
    res = client.post("/api/quick-edit", json={"tool": "reformat", "source": "gen:5", "aspect": "9:16"})
    assert res.status_code == 200 and res.json()["credits"] == 0
    job_id = res.json()["job_id"]
    for _ in range(200):
        job = client.get(f"/api/jobs/{job_id}").json()
        if job["status"] in ("done", "failed"):
            break
        time.sleep(.01)
    assert job["status"] == "done", job
    assert (job["output"], job["media"], job["asset"]) == ("/renders/cut/x.mp4", "video", "gen:77")
    assert ("gen:5", "9:16", "pad", 42, False) in seen      # run under the caller's account


# THE ELEMENT SHEET (2026-10-09): "make an element sheet of me" with photos
# attached is make_element_sheet, never make_image -- the studio saves the
# person as a character and the Elements route draws the five-panel sheet.

def test_the_element_sheet_is_a_composer_make_tool(monkeypatch):
    specs, run_tool = guide_tools.session(local=True, maker=True)
    sheet = next(s for s in specs if s["name"] == guide_tools.SHEET_TOOL)
    assert sheet["write"] and sheet["input_schema"]["required"] == ["name"]
    assert guide_tools.is_make(guide_tools.SHEET_TOOL)
    with pytest.raises(guide_tools.Refused):
        run_tool(guide_tools.SHEET_TOOL, {"name": "Michael"})


def test_element_sheet_args_are_a_name_and_optional_notes():
    clean = guide_tools.check_args(guide_tools.SHEET_TOOL,
                                   {"name": "  Michael  ", "notes": " a black   leather jacket ",
                                    "prompt": "ignored"})
    assert clean == {"name": "Michael", "notes": "a black leather jacket"}
    assert guide_tools.check_args(guide_tools.SHEET_TOOL, {"name": "M" * 300})["name"] == "M" * 80
    for bad in ({}, {"name": "   "}, {"name": "see https://x.y/me.jpg"}):
        with pytest.raises(guide_tools.Refused):
            guide_tools.check_args(guide_tools.SHEET_TOOL, bad)


def test_an_element_sheet_call_ends_the_turn_saying_what_is_saved_and_drawn(monkeypatch):
    proposal = _Resp(calls=[(guide_tools.SHEET_TOOL, {"name": "Michael"})])
    reply, _ = _turn(monkeypatch, [proposal], lambda n, a: None)
    assert reply["proposal"]["tool"] == guide_tools.SHEET_TOOL
    assert reply["proposal"]["args"] == {"name": "Michael", "notes": ""}
    assert reply["message"].startswith("Save Michael as a character from the photos you attached")
    assert "three-quarter" in reply["message"] and "clothes from the photos" in reply["message"]
    assert "Confirm" not in reply["message"] and "{" not in reply["message"]
    worn = _Resp(calls=[(guide_tools.SHEET_TOOL, {"name": "Michael", "notes": "white leathers"})])
    reply, _ = _turn(monkeypatch, [worn], lambda n, a: None)
    assert reply["message"].endswith("wearing white leathers.")


def test_act_refuses_the_element_sheet(client):
    res = client.post("/api/creative-guide/act",
                      json={"tool": guide_tools.SHEET_TOOL, "args": {"name": "Michael"}})
    assert res.status_code == 400 and "studio" in res.text


def test_a_confirm_card_write_keeps_its_confirm_line(monkeypatch):
    proposal = _Resp(calls=[("keep_references", {"candidate_ids": ["c-1"]})])
    reply, _ = _turn(monkeypatch, [proposal], lambda n, a: None)
    assert reply["message"].startswith("I can keep these references") and "Confirm" in reply["message"]


@pytest.mark.parametrize("args, clean", [
    # a 30 s single take is exactly what the live Kling 4.0 slot's routing rule
    # is for (2026-10-22), so the clean args carry its proposal too
    ({"prompt": "a scene", "seconds": 90, "shots": 0},
     {"prompt": "a scene", "seconds": 30, "shots": 1,
      "model": "kling4", "model_why": "Kling 4.0: a single continuous take of 30s"}),
    ({"prompt": "a scene", "seconds": "9", "shots": True}, {"prompt": "a scene"}),
])
def test_make_video_args_are_clamped_to_the_scenes_own_bounds(args, clean):
    assert guide_tools.check_args("make_video", args) == clean


@pytest.mark.parametrize("name, args", [
    ("make_image", {}),
    ("make_video", {"prompt": "   "}),
    ("make_image", {"prompt": "draw https://x.y/z.jpg"}),
])
def test_a_make_without_a_prompt_or_with_a_url_is_refused(name, args):
    with pytest.raises(guide_tools.Refused):
        guide_tools.check_args(name, args)


def test_run_never_makes(tmp_db):
    with pytest.raises(guide_tools.Refused, match="studio"):
        guide_tools.run("make_image", {"prompt": "a can"}, dsn=tmp_db)


def test_act_refuses_a_make_tool(client, monkeypatch):
    from src import assistant_brain
    monkeypatch.setattr(assistant_brain, "run_local", lambda *a, **k: pytest.fail("ran"))
    res = client.post("/api/creative-guide/act", json={"tool": "make_video", "args": {"prompt": "x"}})
    assert res.status_code == 400
    assert "send" in res.json()["error"]["message"]


def test_a_deferred_make_keeps_its_locked_line_short_and_says_it_first():
    """The Vesper audit: "you decide" got another question. Now the make
    carries the one line saying what was decided, and the message opens on
    it above the prompt."""
    from src import creative_guide
    args = guide_tools.check_args("make_video", {
        "prompt": "a lantern on a foggy pier", "locked": "  Locking it myself:\n 10 seconds  "})
    assert args["locked"] == "Locking it myself: 10 seconds"
    long = guide_tools.check_args("make_image", {"prompt": "x", "locked": "word " * 80})
    assert len(long["locked"]) <= guide_tools.MAX_LOCKED + 1 and long["locked"].endswith("…")
    assert "locked" not in guide_tools.check_args("make_image", {"prompt": "x", "locked": "  "})
    for spec in guide_tools.MAKE_SPECS[:2]:
        assert "locked" in spec["input_schema"]["properties"]
    assert "Locking it myself" in creative_guide.instructions(maker=True)
