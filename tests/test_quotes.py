"""Signed quotes: the thing that renders is provably the thing that was
priced (src/pricing.py sign/verify, step 4 of
docs/tasks/task-pricing-and-quotes.md).

Same standard as tests/test_pricing.py: the line each test guards is
named, and it was seen to fail with that line reverted.
"""
import time

import pytest

from src import pricing

SECRET = "dGVzdC1zZWNyZXQtdGhpcnR5LXR3by1ieXRlcy1sb25nLW9r"


@pytest.fixture
def signing(monkeypatch):
    monkeypatch.setenv(pricing.SIGNING_ENV, SECRET)
    monkeypatch.setenv("FAL_KEY", "OPERATOR-FAL")


def scene(prompt="A man laces his boots in a cold garage.", refs=("/refs/a.jpg",)):
    return {"n": 1, "tool": "LTX", "prompt": prompt, "refs": list(refs)}


def a_quote(shot=None, account_id=1, part=None):
    return pricing.quote(account_id=account_id, shot=shot or scene(), shot_id=361, part=part,
                         provider="fal", model="ltx2.3", seconds=6)


def test_round_trip(signing):
    q = a_quote()
    token = pricing.sign(q)
    assert token.startswith("phq.") and token.count(".") == 2 and "=" not in token
    assert pricing.verify(token, account_id=1, shot=scene(), shot_id=361) == q


def test_a_quote_signs_the_same_bytes_every_time(signing):
    q = a_quote()
    assert pricing.sign(q, now=1_789_675_340) == pricing.sign(q, now=1_789_675_340)


# guards: hmac.compare_digest in verify (and the prefix / shape checks)
def test_one_flipped_byte_in_any_part_is_bad_signature(signing):
    token = pricing.sign(a_quote())
    head, body, mac = token.split(".")

    def flip(text):
        # the FIRST character, never the last: the last base64 character of
        # a 32-byte mac carries two unused bits, so A -> B there can decode
        # to the same bytes and the token (correctly) still verifies -- the
        # test then failed or passed by what second it was minted in
        ch = "B" if text[0] != "B" else "C"
        return ch + text[1:]

    for broken in (f"{flip(head)}.{body}.{mac}", f"{head}.{flip(body)}.{mac}",
                   f"{head}.{body}.{flip(mac)}", "zpf_notaquote", "", token + ".x"):
        with pytest.raises(pricing.QuoteRefused) as refused:
            pricing.verify(broken, account_id=1, shot=scene(), shot_id=361)
        assert refused.value.reason == "bad_signature", broken


# guards: the `exp < moment` check -- and that it is checked AFTER the
# signature, so an expired token is `expired`, not `bad_signature`
def test_an_old_quote_is_expired_not_invalid(signing):
    token = pricing.sign(a_quote(), now=int(time.time()) - pricing.QUOTE_TTL - 5)
    with pytest.raises(pricing.QuoteRefused) as refused:
        pricing.verify(token, account_id=1, shot=scene(), shot_id=361)
    assert refused.value.reason == "expired"
    assert "hour" in str(refused.value)
    # one second inside the window still verifies
    fresh = pricing.sign(a_quote(), now=int(time.time()) - pricing.QUOTE_TTL + 1)
    assert pricing.verify(fresh, account_id=1, shot=scene(), shot_id=361)


# guards: the chash comparison. THE HEADLINE: edit the prompt after
# quoting and the old price stops working. Passes with the hash removed
# from the body only if nothing compares it -- which is the bug.
def test_editing_the_prompt_after_signing_is_stale_content(signing):
    shot = scene()
    token = pricing.sign(a_quote(shot))
    shot["prompt"] += " He looks up."
    with pytest.raises(pricing.QuoteRefused) as refused:
        pricing.verify(token, account_id=1, shot=shot, shot_id=361)
    assert refused.value.reason == "stale_content"
    # so does changing what grounds it
    shot = scene()
    token = pricing.sign(a_quote(shot))
    shot["refs"].append("/refs/b.jpg")
    with pytest.raises(pricing.QuoteRefused) as refused:
        pricing.verify(token, account_id=1, shot=shot, shot_id=361)
    assert refused.value.reason == "stale_content"


# guards: the acct comparison
def test_another_accounts_quote_is_wrong_account(signing):
    token = pricing.sign(a_quote(account_id=1))
    with pytest.raises(pricing.QuoteRefused) as refused:
        pricing.verify(token, account_id=2, shot=scene(), shot_id=361)
    assert refused.value.reason == "wrong_account"


# guards: the shot / part comparison
def test_a_quote_for_another_render_is_wrong_render(signing):
    token = pricing.sign(a_quote())
    with pytest.raises(pricing.QuoteRefused) as refused:
        pricing.verify(token, account_id=1, shot=scene(), shot_id=362)
    assert refused.value.reason == "wrong_render"
    with pytest.raises(pricing.QuoteRefused) as refused:
        pricing.verify(token, account_id=1, shot=scene(), shot_id=361, part=2)
    assert refused.value.reason == "wrong_render"


# guards: the SUPPORTED_PRICING_VERSIONS membership check
def test_a_retired_pricing_version_is_retired_pricing(signing, monkeypatch):
    token = pricing.sign(a_quote())
    monkeypatch.setattr(pricing, "SUPPORTED_PRICING_VERSIONS", ("2099-01-01-video-v9",))
    with pytest.raises(pricing.QuoteRefused) as refused:
        pricing.verify(token, account_id=1, shot=scene(), shot_id=361)
    assert refused.value.reason == "retired_pricing"


# guards: the v3 bump (2026-09-26, fal-only pricing). A token minted under
# the Runway-era v2 is a price for a renderer or a band that no longer
# exists; it must refuse as retired, never verify.
def test_a_v2_token_refuses_as_retired_pricing(signing, monkeypatch):
    # v4 since 2026-10-27 (a markup per video model): v3 is retired too;
    # v5 since 2026-11-02 (two markups): v4 is retired too
    # v6 the same day (Seedance 2.5 on Replicate): v5 is retired too
    # v7 (2026-12-30, Seedance 2.0 and 2.0 Fast on Replicate): v6 is retired too
    assert pricing.PRICING_VERSION == "2026-12-30-fal-v7"
    assert "2026-11-02-fal-v6" not in pricing.SUPPORTED_PRICING_VERSIONS
    assert "2026-10-27-fal-v4" not in pricing.SUPPORTED_PRICING_VERSIONS
    assert "2026-11-02-fal-v5" not in pricing.SUPPORTED_PRICING_VERSIONS
    assert "2026-09-18-video-v2" not in pricing.SUPPORTED_PRICING_VERSIONS
    assert "2026-09-26-fal-v3" not in pricing.SUPPORTED_PRICING_VERSIONS
    monkeypatch.setattr(pricing, "PRICING_VERSION", "2026-09-18-video-v2")
    old = pricing.sign(a_quote())
    monkeypatch.undo()
    monkeypatch.setenv(pricing.SIGNING_ENV, SECRET)
    monkeypatch.setenv("FAL_KEY", "OPERATOR-FAL")
    with pytest.raises(pricing.QuoteRefused) as refused:
        pricing.verify(old, account_id=1, shot=scene(), shot_id=361)
    assert refused.value.reason == "retired_pricing"


# guards: _secret() raising rather than defaulting
def test_no_secret_means_no_signing_and_no_default(monkeypatch):
    monkeypatch.delenv(pricing.SIGNING_ENV, raising=False)
    monkeypatch.setenv("FAL_KEY", "OPERATOR-FAL")
    assert pricing.configured() is False
    with pytest.raises(pricing.SigningUnconfigured) as unset:
        pricing.sign(a_quote())
    assert pricing.SIGNING_COMMAND in str(unset.value)
    with pytest.raises(pricing.SigningUnconfigured):
        pricing.verify("phq.x.y", account_id=1, shot=scene(), shot_id=361)
    # the price still shows; no token rides with it
    shown = pricing.display(account_id=1, shot=scene(), shot_id=361, provider="fal",
                            model="ltx2.3", seconds=6)
    assert shown["signed"] is False and shown["renders"][0]["token"] is None


def test_the_suite_does_not_inherit_a_real_secret():
    """tests/conftest.py POSTURE_ENV: a secret present on one machine and
    absent in CI is the failure class that has bitten twice."""
    assert pricing.configured() is False


def test_the_secret_is_its_own_not_the_sessions(signing, monkeypatch):
    monkeypatch.setenv("SESSION_SECRET", "something-else")
    token = pricing.sign(a_quote())
    monkeypatch.setenv("SESSION_SECRET", "rotated")
    assert pricing.verify(token, account_id=1, shot=scene(), shot_id=361)
    monkeypatch.setenv(pricing.SIGNING_ENV, SECRET + "x")
    with pytest.raises(pricing.QuoteRefused) as refused:
        pricing.verify(token, account_id=1, shot=scene(), shot_id=361)
    assert refused.value.reason == "bad_signature"


def test_display_signs_one_token_per_shot(signing, shot_by_shot):
    prompt = "BEATS (0-7s) he laces both boots. (7-10s) the visor drops."
    shot = scene(prompt)
    shown = pricing.display(account_id=1, shot=shot, shot_id=361, provider="fal",
                            model="ltx2.3")
    assert shown["signed"] is True
    tokens = [r["token"] for r in shown["renders"]]
    assert len(tokens) == 2 and len(set(tokens)) == 2
    for r in shown["renders"]:
        q = pricing.verify(r["token"], account_id=1, shot=shot, shot_id=361, part=r["part"])
        assert (q.part, q.seconds, q.credits) == (r["part"], r["seconds"], r["credits"])
    # every render is billable since BYOK went, so every display signs
    assert pricing.display(account_id=None, shot=shot, shot_id=361, provider="fal",
                           model="ltx2.3")["signed"] is True


# ---------- the keyframes' token (2026-10-11) ---------------------------------
# A scene's stills, approved from a chat: until then the connector's
# `approve` drew them on the scene id alone. The token binds the account,
# the scene as it stands, WHICH stills and what they cost.

KF = {"shots": [1, 2, 3], "stills": 3, "model": "gemini-2.5-flash-image", "credits": 30}


def a_strip(shot=None, account_id=1, part=None, now=None, **changed):
    return pricing.keyframes_quote(account_id=account_id, shot=shot or scene(),
                                   shot_id=361, part=part, now=now, **{**KF, **changed})


def read_strip(token, shot=None, account_id=1, shot_id=361, part=None, now=None, **live):
    return pricing.verify_keyframes(token, account_id=account_id, shot=shot or scene(),
                                    shot_id=shot_id, part=part, now=now, **{**KF, **live})


def test_a_keyframe_quote_round_trips(signing):
    q = a_strip()
    token = pricing.sign_keyframes(q)
    assert token.startswith("phq.") and token.count(".") == 2
    assert read_strip(token) == q
    assert (q.shots, q.stills, q.credits) == ((1, 2, 3), 3, 30)
    # one shot's still is its own quote
    one = pricing.sign_keyframes(a_strip(part=2, shots=[2], stills=1, credits=10))
    assert read_strip(one, part=2, shots=[2], stills=1, credits=10).part == 2


def test_two_keyframe_quotes_for_the_same_strip_are_two_tokens(signing):
    """The nonce: without it the same yes is one token however often it is
    asked for, and nothing could tell a second approve from the first."""
    assert a_strip().token_id != a_strip().token_id
    assert pricing.sign_keyframes(a_strip()) != pricing.sign_keyframes(a_strip())


# guards: verify_keyframes' order -- each refusal named, and the signature first
def test_a_keyframe_quote_refuses_in_the_shot_tokens_order(signing, monkeypatch):
    now = 1_789_675_340
    token = pricing.sign_keyframes(a_strip(now=now))

    def why(**kw):
        with pytest.raises(pricing.QuoteRefused) as refused:
            read_strip(kw.pop("token", token), now=kw.pop("now", now), **kw)
        return refused.value.reason

    head, body, mac = token.split(".")
    assert why(token=f"{head}.{'B' if body[0] != 'B' else 'C'}{body[1:]}.{mac}") \
        == "bad_signature"
    assert why(now=now + pricing.QUOTE_TTL + 1) == "expired"
    assert why(account_id=2) == "wrong_account"
    assert why(shot_id=362) == "wrong_render"          # another scene
    assert why(part=2) == "wrong_render"               # one shot of this one
    # the scene was edited, or its references changed
    assert why(shot=scene("A man laces his boots in a WARM garage.")) == "stale_content"
    assert why(shot=scene(refs=("/refs/b.jpg",))) == "stale_content"
    # a still was drawn since, or the price or the model moved
    assert why(shots=[2, 3], stills=2, credits=20) == "stale_content"
    assert why(credits=99) == "stale_content"
    assert why(model="gemini-3-pro-image") == "stale_content"
    monkeypatch.setattr(pricing, "SUPPORTED_PRICING_VERSIONS", ("some-later-version",))
    assert why() == "retired_pricing"


# guards: the "k" marker -- three kinds of token on one secret, none of
# them good for another's spend
def test_the_three_kinds_of_token_do_not_stand_in_for_each_other(signing):
    strip = pricing.sign_keyframes(a_strip())
    clip = pricing.sign(a_quote())
    still = pricing.sign_studio(pricing.studio_quote(
        account_id=1, tool="generate_image", provider="fal", args={"prompt": "x"}, usd=0.04))
    for foreign in (clip, still):
        with pytest.raises(pricing.QuoteRefused) as refused:
            read_strip(foreign)
        assert refused.value.reason == "wrong_render"
    with pytest.raises(pricing.QuoteRefused) as refused:
        pricing.verify(strip, account_id=1, shot=scene(), shot_id=361)
    assert refused.value.reason == "wrong_render"
    with pytest.raises(pricing.QuoteRefused) as refused:
        pricing.verify_studio(strip, account_id=1, tool="generate_image", args={"prompt": "x"})
    assert refused.value.reason == "wrong_render"


# guards: read_keyframes stops short of the scene -- what lets a caller
# answer "already used" for a strip that is halfway drawn
def test_reading_a_keyframe_quote_does_not_ask_whether_the_scene_moved(signing):
    token = pricing.sign_keyframes(a_strip())
    q = pricing.read_keyframes(token, account_id=1, shot_id=361)
    assert q.token_id and q.stills == 3
    with pytest.raises(pricing.QuoteRefused) as refused:
        pricing.check_keyframes(q, shot=scene(), shots=[3], stills=1,
                                model=KF["model"], credits=10)
    assert refused.value.reason == "stale_content"


def test_no_secret_means_no_keyframe_token_either(monkeypatch):
    monkeypatch.delenv(pricing.SIGNING_ENV, raising=False)
    with pytest.raises(pricing.SigningUnconfigured):
        pricing.sign_keyframes(a_strip())
    with pytest.raises(pricing.SigningUnconfigured):
        read_strip("phq.x.y")
