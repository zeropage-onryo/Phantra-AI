"""
Outage mail (src/outage_alerts.py). The two outages it was written after are
the first two tests: each left rows the day it began, and nobody was told.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src import accounts, db, generative, outage_alerts, owner_mail, publish_worker, spend

NOW = datetime(2026, 11, 15, 16, 0, tzinfo=timezone.utc)
SEEDANCE = ('failed: HTTP Error 403: Forbidden -- {"type":"https://x/error-1010/",'
            '"title":"Error 1010: Access denied","status":403,"ray_id":"a5af3c736ca0f289"}')
FILTERED = ('failed: HTTP Error 422: Unprocessable Entity -- {"detail":[{"msg":"flagged by a '
            'content checker.","type":"content_policy_violation","input":"SECRET PROMPT"}]}')


@pytest.fixture
def env(pg, monkeypatch):
    accounts.init(pg)
    generative.init(pg)
    spend.init(pg)
    monkeypatch.setenv("RESEND_API_KEY", "k")
    monkeypatch.setenv("PHANTRA_OWNER_EMAIL", "owner@example.com")
    monkeypatch.delenv("PHANTRA_OUTAGE_ALERTS", raising=False)
    mails = []
    monkeypatch.setattr(owner_mail, "send", lambda s, t, **k: mails.append((s, t)) or True)
    with db.connect(pg) as conn:
        conn.execute("INSERT INTO accounts (id, created_at, slug, display_name, plan) "
                     "VALUES (34, 'x', 'c', 'C', 'starter')")
    return pg, mails


def render(dsn, notes, at=NOW, tool="seedance"):
    shot = generative.add_shot(generative.Shot(subject="a shot", action="moves"), dsn=dsn, account_id=34)
    gid = generative.record_generation(shot, tool, "SECRET PROMPT", notes=notes,
                                       dsn=dsn, account_id=34)
    with db.connect(dsn) as conn:
        conn.execute("UPDATE generations SET created_at = %s WHERE id = %s", (at.isoformat(), gid))


def call(dsn, ok, at=NOW, stage="creative_guide"):
    rid = spend.record_call(stage=stage, model_asked="gemini-3-flash-preview", ok=ok,
                            account_id=34, dsn=dsn)
    with db.connect(dsn) as conn:
        conn.execute("UPDATE llm_calls SET created_at = %s WHERE id = %s", (at.isoformat(), rid))


def test_one_failed_render_is_mailed_and_says_a_paying_customer_hit_it(env):
    dsn, mails = env
    render(dsn, SEEDANCE)
    assert outage_alerts.check(dsn, now=NOW) == 1
    subject, text = mails[0]
    assert "seedance" in subject and "paying customer" in subject
    assert "Error 1010: Access denied" in text and "#34" in text


def test_vesper_failing_with_no_success_since_is_mailed(env):
    dsn, mails = env
    call(dsn, True)
    call(dsn, False)
    assert outage_alerts.check(dsn, now=NOW) == 0      # one stumble
    call(dsn, False)
    assert outage_alerts.check(dsn, now=NOW) == 1
    assert "Vesper" in mails[0][0]


def test_a_success_since_ends_it(env):
    dsn, mails = env
    for ok in (False, False, True):
        call(dsn, ok)
    assert outage_alerts.check(dsn, now=NOW) == 0 and not mails


def test_a_content_filter_is_not_an_outage(env):
    dsn, mails = env
    render(dsn, FILTERED, tool="wan")
    assert outage_alerts.check(dsn, now=NOW) == 0 and not mails


def test_the_prompt_never_reaches_the_mail(env):
    dsn, mails = env
    render(dsn, 'failed: HTTP Error 500: Oops -- {"input":"SECRET PROMPT","msg":"internal"}')
    outage_alerts.check(dsn, now=NOW)
    assert "SECRET" not in "".join(mails[0]) and "internal" in mails[0][1]


def test_one_mail_a_day_and_only_if_it_failed_again(env):
    dsn, mails = env
    render(dsn, SEEDANCE)
    outage_alerts.check(dsn, now=NOW)
    render(dsn, SEEDANCE.replace("a5af3c736ca0f289", "b6"), at=NOW + timedelta(hours=1))
    assert outage_alerts.check(dsn, now=NOW + timedelta(hours=1)) == 0
    later = NOW + timedelta(hours=24, minutes=30)
    assert outage_alerts.check(dsn, now=later) == 1     # the second one, still in the window
    assert outage_alerts.check(dsn, now=later + timedelta(days=2)) == 0
    assert len(mails) == 2


def test_a_mail_that_did_not_go_out_is_tried_again(env, monkeypatch):
    dsn, mails = env
    render(dsn, SEEDANCE)
    good = owner_mail.send
    monkeypatch.setattr(owner_mail, "send", lambda *a, **k: False)
    assert outage_alerts.check(dsn, now=NOW) == 0
    monkeypatch.setattr(owner_mail, "send", good)
    assert outage_alerts.check(dsn, now=NOW) == 1


@pytest.mark.parametrize("name,value", [("PHANTRA_OUTAGE_ALERTS", "0"), ("RESEND_API_KEY", "")])
def test_off_means_off(env, monkeypatch, name, value):
    dsn, mails = env
    render(dsn, SEEDANCE)
    monkeypatch.setenv(name, value)
    assert outage_alerts.check(dsn, now=NOW) == 0 and not mails


def test_the_worker_survives_a_broken_check(monkeypatch):
    seen = []

    def boom(dsn):
        seen.append(1)
        raise RuntimeError("no")

    def nap(_):
        raise KeyboardInterrupt
    monkeypatch.setattr(publish_worker, "tick", lambda *a, **k: {"claimed": 0, "polled": 0, "stuck": 0})
    monkeypatch.setattr(outage_alerts, "check", boom)
    monkeypatch.setattr(publish_worker.time, "sleep", nap)
    with pytest.raises(KeyboardInterrupt):
        publish_worker.run(1, dsn="x")
    assert seen == [1]
