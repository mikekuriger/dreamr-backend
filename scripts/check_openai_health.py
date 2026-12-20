#!/opt/dreamr-venv/bin/python

"""Hourly health check: confirms the OpenAI API is actually reachable and
billable, and alerts the admin(s) if not.

This exists because of a real incident: OpenAI auto-reload silently got
turned off, the account's prepaid credit balance ran to zero, and every
dream-image generation started failing with a generic 502 in the app —
nobody noticed until a user complained. This script makes a tiny real
API call (NOT client.models.list(), which is metadata-only and can
succeed even at zero balance) so it actually exercises the same
billing/quota path production traffic does, and alerts before users do.

Alerts go through ai_monitor, so an outage sends one alert when it starts,
a reminder a day (three at most) and one when it recovers.

Exit status: 0 if the check ran and OpenAI answered, 1 otherwise.

Run via cron, e.g.:
  17 * * * *  mk7193  /home/mk7193/dreamr/scripts/cronjob.sh openai /home/mk7193/dreamr/scripts/check_openai_health.py
"""

import sys
from pathlib import Path

# Make the script work regardless of CWD.
SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(REPO_ROOT))

import logging
from datetime import datetime, timezone

from openai import OpenAI

import alerts
from app import app, ai_monitor_instance, chat_model_kwargs, send_admin_alert_now

LOG = logging.getLogger("check_openai_health")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

PROBLEM = "openai_health"
FAILED = "OpenAI API health check FAILED"


def main() -> int:
    # the app mails from a daemon thread, which would die with this script
    ai_monitor_instance.send_email = alerts.with_push(send_admin_alert_now)
    error = None
    try:
        # Same model/effort the app uses, so this catches a bad CHAT_MODEL too.
        OpenAI(timeout=60).chat.completions.create(
            **chat_model_kwargs(),
            messages=[{"role": "user", "content": "ping"}],
            max_completion_tokens=16,
        )
        LOG.info("OpenAI API check OK.")
    except Exception as e:
        error = e
        LOG.error("OpenAI API check FAILED: %s", e)

    try:
        with app.app_context():
            if error is None:
                ai_monitor_instance.resolve_problem(PROBLEM, "Recovered: OpenAI API check is passing again")
            else:
                now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
                ai_monitor_instance.touch_problem(
                    PROBLEM, FAILED,
                    f"The OpenAI API health check failed at {now}.\n\nError:\n{error}\n\n"
                    "This is the same kind of failure that breaks dream-image generation for "
                    "users (auto-reload off or no credit, invalid or rotated key, or an "
                    "OpenAI outage). Check "
                    "https://platform.openai.com/settings/organization/billing/")
    except Exception:
        # The alert state lives in the database; if that is down, say so directly.
        LOG.exception("Could not record the check result.")
        if error is not None:
            alerts.push(f"Dreamr: {FAILED}", "The database is unreachable too.")
        return 1
    return 0 if error is None else 1


if __name__ == "__main__":
    raise SystemExit(main())
