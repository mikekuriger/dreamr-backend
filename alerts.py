"""Phone push (Pushover or ntfy) and the deep health check.

Standalone: never imports `app`.

Settings come from the environment, else from /etc/dreamr/alerts.conf
(KEY=VALUE lines, shared by the app and cron):
  PUSHOVER_TOKEN, PUSHOVER_USER   used when both are set
  NTFY_TOPIC    otherwise: secret topic name; with neither, no push
  NTFY_SERVER   default https://ntfy.sh
"""
import logging
import os
import shutil

import requests

CONF_PATH = "/etc/dreamr/alerts.conf"
DISK_LIMIT_PCT = 90
DISK_PATHS = ("/", "/data")
log = logging.getLogger("dreamr")
PUSHOVER_USER=ujiwauph1zskamb9689auts2eto3cy
PUSHOVER_TOKEN=akzoc1aodfgto8u9dzndum2pnaicvb


def setting(name, default=None):
    if os.environ.get(name):
        return os.environ[name]
    try:
        with open(os.environ.get("DREAMR_ALERTS_CONF", CONF_PATH)) as f:
            for line in f:
                key, sep, value = line.strip().partition("=")
                if sep and key == name and value:
                    return value
    except OSError:
        pass
    return default


def push(title, body="", post=requests.post):
    """Send one notification to the phone. True if it was accepted. Never raises."""
    try:
        token, user = setting("PUSHOVER_TOKEN"), setting("PUSHOVER_USER")
        if token and user:
            r = post("https://api.pushover.net/1/messages.json", timeout=10,
                     data={"token": token, "user": user, "title": title,
                           "message": body or title, "priority": 1})
        else:
            topic = setting("NTFY_TOPIC")
            if not topic:
                return False
            server = setting("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
            r = post(f"{server}/{topic}", data=(body or title).encode("utf-8"), timeout=10,
                     headers={"Title": title.encode("ascii", "replace").decode(), "Priority": "high"})
        r.raise_for_status()
        return True
    except Exception as e:
        # the request holds secrets, so log the error type only
        log.warning("[alerts] push failed: %s", type(e).__name__)
        return False


def with_push(send_email, push_fn=push):
    """Wrap a (subject, body) mail sender so each alert also goes to the phone.

    Only the subject is pushed: bodies carry raw error text, which stays off
    third-party services. Returns False only if neither route worked, so the
    monitor retries.
    """
    def send(subject, body):
        pushed = push_fn(f"Dreamr: {subject}", "Details: /admin/models")
        try:
            mailed = send_email(subject, body) is not False
        except Exception:
            log.exception("[alerts] email failed: %s", subject)
            mailed = False
        return pushed or mailed
    return send


def deep_health(ping_db, paths=DISK_PATHS, disk_usage=shutil.disk_usage, limit=DISK_LIMIT_PCT):
    """(body, http_status) for the outside checker. Public, so names and ok/fail only."""
    checks = {}
    try:
        ping_db()
        checks["database"] = "ok"
    except Exception as e:
        log.error("[health] database check failed: %s", e)
        checks["database"] = "fail"
    for path in paths:
        try:
            u = disk_usage(path)
            # same arithmetic as df: reserved blocks are not usable space
            full = 100.0 * u.used / (u.used + u.free) >= limit
            checks[f"disk {path}"] = "fail" if full else "ok"
        except OSError:
            checks[f"disk {path}"] = "fail"
    ok = all(v == "ok" for v in checks.values())
    return {"status": "ok" if ok else "fail", "checks": checks}, 200 if ok else 503
