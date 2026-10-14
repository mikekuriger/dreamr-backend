#!/opt/dreamr-venv/bin/python

"""Daily health check: confirms the OpenAI API is actually reachable and
billable, and emails the admin(s) if not.

This exists because of a real incident: OpenAI auto-reload silently got
turned off, the account's prepaid credit balance ran to zero, and every
dream-image generation started failing with a generic 502 in the app —
nobody noticed until a user complained. This script makes a tiny real
API call (NOT client.models.list(), which is metadata-only and can
succeed even at zero balance) so it actually exercises the same
billing/quota path production traffic does, and alerts before users do.

Run via cron, e.g.:
  # Daily at 07:00 — check OpenAI API health, email admins on failure
  0 7 * * *  /home/mk7193/dreamr/scripts/check_openai_health.py >> /var/log/dreamr/openai_health.log 2>&1
"""

import os
import sys
from pathlib import Path

# Make the script work regardless of CWD.
SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(REPO_ROOT))

import logging
from datetime import datetime, timezone

from flask_mail import Message
from openai import OpenAI

from app import app, mail, _get_admin_emails, chat_model_kwargs

LOG = logging.getLogger("check_openai_health")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


def send_alert(body: str) -> None:
    with app.app_context():
        admins = _get_admin_emails()
        if not admins:
            LOG.error("No ADMIN_EMAILS configured — cannot send alert. Body was:\n%s", body)
            return
        msg = Message(
            subject="[Dreamr] OpenAI API health check FAILED",
            recipients=list(admins),
            body=body,
        )
        mail.send(msg)
    LOG.info("Alert email sent to %s", admins)


def main() -> int:
    client = OpenAI()
    try:
        # Same model/effort the app uses, so this catches a bad CHAT_MODEL too.
        client.chat.completions.create(
            **chat_model_kwargs(),
            messages=[{"role": "user", "content": "ping"}],
            max_completion_tokens=16,
        )
        LOG.info("OpenAI API check OK.")
        return 0
    except Exception as e:
        LOG.error("OpenAI API check FAILED: %s", e)
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        try:
            send_alert(
                f"The daily OpenAI API health check failed at {now}.\n\n"
                f"Error:\n{e}\n\n"
                "This is the same kind of failure that breaks dream-image "
                "generation for users (e.g. auto-reload off / credit balance "
                "exhausted, invalid/rotated key, or an OpenAI-side outage). "
                "Check https://platform.openai.com/settings/organization/billing/"
            )
        except Exception:
            LOG.exception("Also failed to send the alert email.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
