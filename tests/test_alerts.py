"""Local tests for alerts.py. No app import, no network."""
import sys
from collections import namedtuple
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import alerts  # noqa: E402

Usage = namedtuple("Usage", "total used free")


@pytest.fixture
def conf(tmp_path, monkeypatch):
    f = tmp_path / "alerts.conf"
    monkeypatch.delenv("NTFY_TOPIC", raising=False)
    monkeypatch.delenv("NTFY_SERVER", raising=False)
    monkeypatch.delenv("PUSHOVER_TOKEN", raising=False)
    monkeypatch.delenv("PUSHOVER_USER", raising=False)
    monkeypatch.setenv("DREAMR_ALERTS_CONF", str(f))
    return f


def test_no_topic_sends_nothing(conf):
    assert alerts.push("x", post=lambda *a, **k: pytest.fail("sent")) is False


def test_push_uses_the_topic_from_the_file(conf):
    conf.write_text("# comment\nNTFY_TOPIC=abc123\n")
    seen = {}

    def post(url, **kw):
        seen.update(url=url, **kw)
        return SimpleNamespace(raise_for_status=lambda: None)

    assert alerts.push("Model down — chat", "body", post=post) is True
    assert seen["url"] == "https://ntfy.sh/abc123"
    assert seen["headers"]["Title"] == "Model down ? chat"


def test_pushover_wins_when_both_keys_are_set(conf):
    conf.write_text("NTFY_TOPIC=abc123\nPUSHOVER_TOKEN=tok\nPUSHOVER_USER=usr\n")
    seen = {}

    def post(url, **kw):
        seen.update(url=url, **kw)
        return SimpleNamespace(raise_for_status=lambda: None)

    assert alerts.push("t", "b", post=post) is True
    assert seen["url"] == "https://api.pushover.net/1/messages.json"
    assert seen["data"] == {"token": "tok", "user": "usr", "title": "t", "message": "b", "priority": 1}


def test_push_never_raises(conf):
    conf.write_text("NTFY_TOPIC=abc123\n")

    def post(*a, **k):
        raise ConnectionError("no network")

    assert alerts.push("x", post=post) is False


def test_with_push_succeeds_if_either_route_works():
    def broken(subject, body):
        raise RuntimeError("smtp down")
    pushed = []
    send = alerts.with_push(broken, push_fn=lambda t, b: pushed.append((t, b)) or True)
    assert send("s", "secret error text") is True
    assert pushed == [("Dreamr: s", "Details: /admin/models")]
    assert alerts.with_push(broken, push_fn=lambda t, b: False)("s", "b") is False
    assert alerts.with_push(lambda s, b: None, push_fn=lambda t, b: False)("s", "b") is True


def test_health_ok_and_failures():
    half = lambda p: Usage(100, 50, 50)
    assert alerts.deep_health(lambda: None, disk_usage=half)[1] == 200

    def no_db():
        raise RuntimeError("gone")

    body, status = alerts.deep_health(no_db, disk_usage=half)
    assert status == 503 and body["checks"]["database"] == "fail"
    # 90 used of 100 usable, with 20 reserved: df calls that 90%, not 75%
    body, status = alerts.deep_health(lambda: None, paths=("/",), disk_usage=lambda p: Usage(120, 90, 10))
    assert status == 503 and body["checks"]["disk /"] == "fail"
