"""Local tests for ai_monitor.py. No app import, no MySQL, no network.

Run from the repo root:  pytest tests/test_ai_monitor.py -q
Needs: pytest sqlalchemy openai httpx (dev-only; not in requirements.txt).
"""
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx
import openai
import pytest
import sqlalchemy as sa

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import ai_monitor  # noqa: E402
from ai_monitor import (  # noqa: E402
    DeprecationsPageError, Monitor, classify_error, define_tables,
    due_milestone, match_in_use, parse_deprecations,
)

FIXTURE = (Path(__file__).parent / "fixtures" / "deprecations.html").read_text()
IN_USE = {"chat": "gpt-4o", "dream_image": "gpt-image-2.6-flare",
          "icon": "gpt-image-2.6-flare", "moderation": "omni-moderation-latest"}
ALL_IDS = ["gpt-4o", "gpt-image-2.6-flare", "omni-moderation-latest"] + [f"m-{i}" for i in range(37)]


def _api_err(cls, status, code=None):
    resp = httpx.Response(status, request=httpx.Request("POST", "https://example.invalid/v1"))
    return cls("boom", response=resp, body={"code": code, "message": "boom"})


class Clock:
    def __init__(self):
        self.t = datetime(2026, 12, 10, 8, 0, 0)

    def __call__(self):
        return self.t

    def add(self, **kw):
        self.t += timedelta(**kw)


class Env:
    def __init__(self):
        self.engine = sa.create_engine("sqlite://")
        md = sa.MetaData()
        self.t = define_tables(md)
        md.create_all(self.engine)
        self.clock = Clock()
        self.sent = []
        self.mon = Monitor(lambda: self.engine, self.t,
                           lambda s, b: self.sent.append((s, b)), now=self.clock)

    def rows(self, table):
        with self.engine.connect() as c:
            return c.execute(sa.select(table)).mappings().all()

    def fail(self, exc=None, model="gpt-4o", use="chat"):
        exc = exc or RuntimeError("down")
        with pytest.raises(type(exc)):
            with self.mon.track(use, model):
                raise exc

    def ok(self, model="gpt-4o", use="chat"):
        with self.mon.track(use, model):
            return "fine"

    def daily(self, ids=None, html=FIXTURE, **kw):
        fetch = html if callable(html) else (lambda: html)
        return self.mon.daily_check(IN_USE, lambda: list(ids or ALL_IDS), fetch, **kw)


@pytest.fixture
def env():
    return Env()


# ---------------- Task 1: pure logic ----------------

def test_due_milestone():
    assert due_milestone(100, None) is None
    assert due_milestone(35, None) == 60
    assert due_milestone(35, 60) is None
    assert due_milestone(30, 60) == 30
    assert due_milestone(0, 3) == 1
    assert due_milestone(-1, None) is None


def test_classify_error():
    assert classify_error(_api_err(openai.RateLimitError, 429, "insufficient_quota"))[0] == "quota"
    assert classify_error(_api_err(openai.RateLimitError, 429, "rate_limit_exceeded"))[0] == "rate_limit"
    assert classify_error(_api_err(openai.NotFoundError, 404, "model_not_found")) == ("model_gone", "model_not_found")
    assert classify_error(_api_err(openai.BadRequestError, 400, "content_policy_violation"))[0] == "content_policy"
    assert classify_error(_api_err(openai.BadRequestError, 400, "moderation_blocked"))[0] == "content_policy"
    assert classify_error(_api_err(openai.BadRequestError, 400, "invalid_value"))[0] == "other"
    assert classify_error(ValueError("x")) == ("other", None)


def test_parse_fixture():
    rows = parse_deprecations(FIXTURE)
    assert len(rows) > 20
    hit = match_in_use(rows, ["gpt-4o", "gpt-image-2.6-flare", "gpt-image-2"], today=date(2026, 12, 10))
    # the page also lists gpt-4o-2024-05-13 as shut down 2026-10-23; that old
    # snapshot must not be taken as the alias's date once it has passed
    assert hit["gpt-4o"]["retires_on"] == date(2027, 1, 14)
    assert match_in_use(rows, ["gpt-4o"], today=date(2026, 9, 1))["gpt-4o"]["retires_on"] == date(2026, 10, 23)
    assert match_in_use(rows, ["gpt-image-1"], today=date(2026, 12, 10))["gpt-image-1"]["retires_on"] == date(2026, 10, 23)
    assert hit["gpt-4o"]["replacement"] and "gpt-6-luna" in hit["gpt-4o"]["replacement"]
    assert "gpt-image-2.6-flare" not in hit          # listed only as a replacement
    assert hit["gpt-image-2"]["retires_on"] == date(2027, 2, 10)


def test_alias_does_not_match_sibling_family():
    rows = [{"model": "gpt-4o-mini-2024-07-18", "retires_on": date(2027, 1, 14), "replacement": None, "text": ""}]
    assert match_in_use(rows, ["gpt-4o"]) == {}
    assert "gpt-4o-mini" in match_in_use(rows, ["gpt-4o-mini"])


def test_parse_garbage_raises():
    with pytest.raises(DeprecationsPageError):
        parse_deprecations("<html><body>Just a moment...</body></html>")
    with pytest.raises(DeprecationsPageError):
        parse_deprecations("")


# ---------------- Task 2: tracking and problems ----------------

def test_success_records_row(env):
    assert env.ok() == "fine"
    (r,) = env.rows(env.t.call_log)
    assert r["ok"] is True and r["attempts"] == 1 and r["latency_ms"] >= 0
    assert r["use"] == "chat" and r["model"] == "gpt-4o"
    assert env.sent == []


def test_exception_reraised_and_recorded(env):
    boom = RuntimeError("down")
    with pytest.raises(RuntimeError) as ei:
        with env.mon.track("chat", "gpt-4o"):
            raise boom
    assert ei.value is boom
    (r,) = env.rows(env.t.call_log)
    assert r["ok"] is False and r["error_type"] == "other" and "down" in r["error_message"]


def test_three_failures_open_one_problem(env):
    env.fail(); env.fail()
    assert env.sent == []
    env.fail()
    assert len(env.sent) == 1 and "gpt-4o" in env.sent[0][0]
    env.fail()
    assert len(env.sent) == 1


def test_failures_on_other_model_do_not_count(env):
    env.fail(model="a"); env.fail(model="b"); env.fail(model="a")
    assert env.sent == []


def test_model_gone_alerts_first_time(env):
    env.fail(_api_err(openai.NotFoundError, 404, "model_not_found"))
    assert len(env.sent) == 1


def test_quota_alerts_first_time(env):
    env.fail(_api_err(openai.RateLimitError, 429, "insufficient_quota"))
    assert len(env.sent) == 1


def test_content_policy_never_alerts(env):
    policy = lambda: _api_err(openai.BadRequestError, 400, "content_policy_violation")
    for _ in range(5):
        env.fail(policy())
    assert env.sent == []
    # ...and policy rows neither count toward nor break a real streak
    env.fail(); env.fail(); env.fail(policy()); env.fail()
    assert len(env.sent) == 1


def test_reminders_capped(env):
    for _ in range(3):
        env.fail()
    for _ in range(6):
        env.clock.add(hours=24)
        env.fail()
        env.fail()          # same day: no second email
    assert len(env.sent) == 4      # 1 opened + 3 reminders


def test_no_reminder_before_24h(env):
    for _ in range(3):
        env.fail()
    env.clock.add(hours=23)
    env.fail()
    assert len(env.sent) == 1


def test_recovery_then_new_problem(env):
    for _ in range(3):
        env.fail()
    env.ok()
    assert len(env.sent) == 1          # too soon after a failure to call it recovered
    env.clock.add(minutes=16)
    env.ok()
    assert len(env.sent) == 2 and "ecovered" in env.sent[1][0]
    env.ok()
    assert len(env.sent) == 2
    for _ in range(3):
        env.fail()
    assert len(env.sent) == 3
    assert env.mon.open_problems()[0]["key"] == "fail:gpt-4o"


def test_duplicate_open_is_quiet(env):
    assert env.mon._try_open("k", "s") is True
    assert env.mon._try_open("k", "s") is False      # unique open_key: the race loser
    assert env.mon.touch_problem("k", "s", "b") == "quiet"
    assert env.sent == []


def test_db_down_does_not_break_call():
    def no_engine():
        raise RuntimeError("db down")
    mon = Monitor(no_engine, define_tables(sa.MetaData()), lambda s, b: None)
    with mon.track("chat", "gpt-4o"):
        value = 42
    assert value == 42
    with pytest.raises(KeyError):
        with mon.track("chat", "gpt-4o"):
            raise KeyError("orig")


def test_mail_down_is_swallowed(env):
    def bad_mail(s, b):
        raise OSError("smtp down")
    env.mon.send_email = bad_mail
    for _ in range(3):
        env.fail()
    assert env.ok() == "fine"
    assert len(env.rows(env.t.call_log)) == 4


def test_attempts_recorded(env):
    with env.mon.track("chat", "gpt-4o") as op:
        op.attempts = 3
    assert env.rows(env.t.call_log)[0]["attempts"] == 3


def test_long_error_message_truncated(env):
    env.fail(RuntimeError("x" * 5000))
    assert len(env.rows(env.t.call_log)[0]["error_message"]) <= 500


def test_default_track_noop_and_registered(env):
    ai_monitor.set_default(None)
    with ai_monitor.default_track("moderation", "m"):
        pass
    assert env.rows(env.t.call_log) == []
    ai_monitor.set_default(env.mon)
    try:
        with ai_monitor.default_track("moderation", "m"):
            pass
        assert len(env.rows(env.t.call_log)) == 1
    finally:
        ai_monitor.set_default(None)


# ---------------- Task 3: daily checks ----------------

def _no_deprecations_html():
    return ("<table><thead><tr><th>Shutdown date</th><th>Affected model</th>"
            "<th>Recommended replacement</th></tr></thead><tbody><tr><td>Jan 1, 2030</td>"
            "<td><code>zzz-old</code></td><td><code>gpt-4o</code></td></tr></tbody></table>")


def test_first_run_seeds_silently(env):
    env.daily(html=_no_deprecations_html())
    assert env.sent == []
    assert len(env.rows(env.t.model_watch)) == len(ALL_IDS)


def test_new_model_digest(env):
    env.daily(html=_no_deprecations_html())
    env.clock.add(days=1)
    env.daily(ids=ALL_IDS + ["gpt-9-nova", "gpt-image-3"], html=_no_deprecations_html())
    assert len(env.sent) == 1
    assert "gpt-9-nova" in env.sent[0][1] and "gpt-image-3" in env.sent[0][1]
    env.clock.add(days=1)
    env.daily(ids=ALL_IDS + ["gpt-9-nova", "gpt-image-3"], html=_no_deprecations_html())
    assert len(env.sent) == 1


def test_missing_model_opens_and_recovers(env):
    env.daily(html=_no_deprecations_html())
    gone = [i for i in ALL_IDS if i != "gpt-image-2.6-flare"]
    env.clock.add(days=1)
    env.daily(ids=gone, html=_no_deprecations_html())
    assert len(env.sent) == 1 and "gpt-image-2.6-flare" in env.sent[0][0]
    assert env.mon.open_problems()[0]["key"] == "missing:gpt-image-2.6-flare"
    env.clock.add(days=1)
    env.daily(html=_no_deprecations_html())
    assert len(env.sent) == 2 and env.mon.open_problems() == []


def test_models_api_failure_is_a_problem_not_a_crash(env):
    def boom():
        raise RuntimeError("api down")
    env.mon.daily_check(IN_USE, boom, _no_deprecations_html)
    assert [p["key"] for p in env.mon.open_problems()] == ["models_api_broken"]


def test_deprecation_match_emails_once(env):
    env.clock.t = datetime(2026, 11, 1, 8, 0)      # > 60 days out: no countdown noise
    env.daily()
    listed = [s for s, _ in env.sent if "deprecat" in s.lower()]
    assert len(listed) == 1 and "gpt-4o" in listed[0]
    w = {r["model_id"]: r for r in env.rows(env.t.model_watch)}
    assert w["gpt-4o"]["retires_on"] == date(2027, 1, 14) and w["gpt-4o"]["deprecation_listed"]
    assert not w["gpt-image-2.6-flare"]["deprecation_listed"]
    n = len(env.sent)
    env.clock.add(days=1)
    env.daily()
    assert len(env.sent) == n


def test_manual_date_not_overwritten(env):
    env.clock.t = datetime(2026, 9, 1, 8, 0)
    env.mon.set_retirement("gpt-4o", date(2027, 3, 1), "my note")
    env.daily()
    w = {r["model_id"]: r for r in env.rows(env.t.model_watch)}
    assert w["gpt-4o"]["retires_on"] == date(2027, 3, 1) and w["gpt-4o"]["source"] == "manual"
    assert w["gpt-4o"]["deprecation_listed"]


def test_bad_page_opens_watch_broken(env):
    env.daily(html="<html>Just a moment...</html>")
    assert [p["key"] for p in env.mon.open_problems()] == ["watch_broken"]
    assert len(env.sent) == 1

    def boom():
        raise OSError("timeout")
    env2 = Env()
    env2.daily(html=boom)
    assert [p["key"] for p in env2.mon.open_problems()] == ["watch_broken"]
    env2.clock.add(days=1)
    env2.daily(html=_no_deprecations_html())
    assert env2.mon.open_problems() == []


def test_countdown_catch_up_then_quiet(env):
    env.mon.set_retirement("gpt-4o", date(2027, 1, 14), "")     # 35 days after 2026-12-10
    env.daily(html=_no_deprecations_html())
    cd = [s for s, _ in env.sent if "retires in" in s]
    assert len(cd) == 1 and "35 days" in cd[0]
    env.clock.add(days=1)
    env.daily(html=_no_deprecations_html())
    assert len([s for s, _ in env.sent if "retires in" in s]) == 1
    env.clock.add(days=4)                                       # 30 days left
    env.daily(html=_no_deprecations_html())
    assert len([s for s, _ in env.sent if "retires in" in s]) == 2


def test_countdown_ignores_models_not_in_use(env):
    env.mon.set_retirement("m-1", date(2026, 12, 20), "")
    env.daily(html=_no_deprecations_html())
    assert env.sent == []


def test_daily_sends_reminders_without_traffic(env):
    for _ in range(3):
        env.fail(model="gpt-image-2.6-flare", use="dream_image")
    env.clock.add(hours=25)
    env.daily(html=_no_deprecations_html())
    assert len(env.sent) == 2


def test_prune_90_days(env):
    env.ok()
    env.clock.add(days=91)
    env.ok()
    env.daily(html=_no_deprecations_html())
    assert len(env.rows(env.t.call_log)) == 1


def test_dry_run_writes_nothing(env):
    env.ok()
    env.clock.add(days=91)
    lines = env.daily(dry_run=True)
    assert lines and env.sent == []
    assert env.rows(env.t.model_watch) == [] and env.rows(env.t.alert_state) == []
    assert len(env.rows(env.t.call_log)) == 1


# ---------------- Task 5: page data ----------------

def test_page_data_empty_db(env):
    d = env.mon.page_data(IN_USE)
    assert [r["use"] for r in d["rows"]] == list(IN_USE)
    assert all(r["calls_24h"] == 0 and r["success_pct"] is None and r["p50_ms"] is None for r in d["rows"])
    assert len(d["chart"]["labels"]) == 31
    assert d["new_models"] == [] and d["open_problems"] == [] and d["failures"] == []
    assert d["last_daily_check"] is None


def test_page_data_counts(env):
    env.ok()                       # 25h old by the time we look
    env.clock.add(hours=25)
    env.ok(); env.ok(); env.ok(); env.fail()
    d = env.mon.page_data(IN_USE)
    chat = d["rows"][0]
    assert chat["calls_24h"] == 4 and chat["success_pct"] == 75.0
    assert chat["p50_ms"] is not None and "down" in chat["last_error"]
    assert len(d["failures"]) == 1
    series = {s["use"]: s for s in d["chart"]["series"]}
    assert sum(series["chat"]["calls"]) == 5 and sum(series["chat"]["failures"]) == 1


def test_page_data_retirement_and_daily_stamp(env):
    env.mon.set_retirement("gpt-4o", date(2027, 1, 14), "switch to luna")
    env.daily(html=_no_deprecations_html())
    d = env.mon.page_data(IN_USE)
    chat = d["rows"][0]
    assert chat["retires_on"] == date(2027, 1, 14) and chat["days_left"] == 35
    assert chat["notes"] == "switch to luna"
    assert d["last_daily_check"]["at"] == env.clock.t


def test_set_retirement_marks_manual_and_clears(env):
    env.mon.set_retirement("gpt-4o", date(2027, 1, 14), "n")
    (r,) = env.rows(env.t.model_watch)
    assert r["source"] == "manual" and r["retires_on"] == date(2027, 1, 14)
    env.mon.set_retirement("gpt-4o", None, "")
    assert env.rows(env.t.model_watch)[0]["retires_on"] is None


def test_acknowledge_hides_new_models(env):
    env.daily(html=_no_deprecations_html())
    env.clock.add(days=1)
    env.daily(ids=ALL_IDS + ["gpt-9-nova"], html=_no_deprecations_html())
    assert [m["model_id"] for m in env.mon.page_data(IN_USE)["new_models"]] == ["gpt-9-nova"]
    env.mon.acknowledge_new_models()
    assert env.mon.page_data(IN_USE)["new_models"] == []


# ---------------- Fixes from the final review ----------------

def test_flapping_does_not_spam(env):
    for _ in range(3):
        env.fail()
    for _ in range(10):                 # success/failure bursts, seconds apart
        env.ok(); env.fail(); env.fail(); env.fail()
        env.clock.add(seconds=30)
    assert len(env.sent) == 1           # still the one "opened" mail
    env.clock.add(minutes=16)           # calm: no failure for 15 minutes
    env.ok()
    assert len(env.sent) == 2 and "ecovered" in env.sent[1][0]


def test_old_failures_do_not_make_a_streak(env):
    env.fail(model="gpt-image-2.6-flare", use="icon")
    env.clock.add(days=10)
    env.fail(model="gpt-image-2.6-flare", use="icon")
    env.clock.add(days=10)
    env.fail(model="gpt-image-2.6-flare", use="icon")
    assert env.sent == []


def test_problem_for_model_no_longer_in_use_is_closed(env):
    for _ in range(3):
        env.fail(model="gpt-image-1.5", use="dream_image")
    env.mon.touch_problem("missing:gpt-image-1.5", "Model gpt-image-1.5 is no longer available", "b")
    assert len(env.mon.open_problems()) == 2 and len(env.sent) == 2
    env.clock.add(hours=25)
    lines = env.daily(html=_no_deprecations_html())      # IN_USE no longer has gpt-image-1.5
    assert env.mon.open_problems() == []
    assert len(env.sent) == 2                             # no reminder, no "recovered"
    assert any("no longer in use" in l for l in lines)


def test_seeded_date_follows_the_page(env):
    env.mon._upsert_watch("gpt-4o", retires_on=date(2027, 6, 1), source="seed")
    env.clock.t = datetime(2026, 11, 1, 8, 0)
    env.daily()
    w = {r["model_id"]: r for r in env.rows(env.t.model_watch)}
    assert w["gpt-4o"]["retires_on"] == date(2027, 1, 14) and w["gpt-4o"]["source"] == "detected"
    # page later moves the date: stored and emailed
    n = len(env.sent)
    env.clock.add(days=1)
    env.daily(html=FIXTURE.replace("Jan 14, 2027", "Mar 3, 2027"))
    w = {r["model_id"]: r for r in env.rows(env.t.model_watch)}
    assert w["gpt-4o"]["retires_on"] == date(2027, 3, 3)
    assert len(env.sent) == n + 1 and "changed" in env.sent[-1][0]


def test_alias_uses_latest_date_when_every_snapshot_has_passed():
    rows = parse_deprecations(FIXTURE)
    assert match_in_use(rows, ["gpt-4o"], today=date(2027, 2, 1))["gpt-4o"]["retires_on"] == date(2027, 1, 14)


def test_daily_mail_failure_retries_next_day(env):
    env.clock.t = datetime(2026, 12, 10, 8, 0)
    env.mon.send_email = lambda s, b: False               # mail server down
    env.daily()
    w = {r["model_id"]: r for r in env.rows(env.t.model_watch)}
    assert not w["gpt-4o"]["deprecation_listed"] and w["gpt-4o"]["last_milestone_sent"] is None
    env.mon.send_email = lambda s, b: env.sent.append((s, b))
    env.clock.add(days=1)
    env.daily()
    subjects = [s for s, _ in env.sent]
    assert any("listed for deprecation" in s for s in subjects)
    assert any("retires in 34 days" in s for s in subjects)


def test_problem_mail_failure_retries_on_next_touch(env):
    env.mon.send_email = lambda s, b: False
    assert env.mon.touch_problem("k", "subject", "b") == "opened"
    env.mon.send_email = lambda s, b: env.sent.append((s, b))
    env.mon.touch_problem("k", "subject", "b")
    assert [s for s, _ in env.sent] == ["subject"]


def test_saving_a_note_does_not_restart_countdown(env):
    env.clock.t = datetime(2026, 11, 1, 8, 0)
    env.daily()                                           # detects 2027-01-14
    env.clock.t = datetime(2026, 12, 10, 8, 0)
    env.daily()                                           # sends the 60-day catch-up
    n = len(env.sent)
    env.mon.set_retirement("gpt-4o", date(2027, 1, 14), "moving to luna")
    w = {r["model_id"]: r for r in env.rows(env.t.model_watch)}
    assert w["gpt-4o"]["source"] == "detected" and w["gpt-4o"]["last_milestone_sent"] == 60
    assert w["gpt-4o"]["notes"] == "moving to luna"
    env.clock.add(days=1)
    env.daily()
    assert len(env.sent) == n


def test_content_policy_not_counted_in_success_rate(env):
    env.ok()
    env.fail(_api_err(openai.BadRequestError, 400, "content_policy_violation"))
    assert env.mon.page_data(IN_USE)["rows"][0]["success_pct"] == 100.0


def test_stale_daily_check_flagged(env):
    env.daily(html=_no_deprecations_html())
    assert env.mon.page_data(IN_USE)["last_daily_check"]["stale"] is False
    env.clock.add(hours=27)
    assert env.mon.page_data(IN_USE)["last_daily_check"]["stale"] is True


def _render(env):
    import jinja2
    tpl = jinja2.Environment(autoescape=True).from_string(ai_monitor.ADMIN_PAGE_TEMPLATE)
    return tpl.render(deprecations_url=ai_monitor.DEPRECATIONS_URL, msg=None,
                      **env.mon.page_data(IN_USE))


def test_template_renders_empty(env):
    html = _render(env)
    assert "has never run" in html and "gpt-image-2.6-flare" in html and "Nothing new." in html


def test_template_renders_full_and_escapes(env):
    env.mon.set_retirement("gpt-4o", date(2027, 1, 14), "switch <soon>")
    env.daily(html=_no_deprecations_html())
    env.clock.add(days=1)
    env.daily(ids=ALL_IDS + ["gpt-9-nova"], html=_no_deprecations_html())
    env.ok()
    for _ in range(3):
        env.fail(RuntimeError("<script>alert(1)</script>"))
    html = _render(env)
    assert "2027-01-14" in html and "(34 days)" in html
    assert "gpt-9-nova" in html and "gpt-4o is failing" in html
    assert "<script>alert(1)</script>" not in html and "&lt;script&gt;" in html
    assert "switch &lt;soon&gt;" in html and "25.0%" in html
