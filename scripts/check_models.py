#!/opt/dreamr-venv/bin/python

"""Daily model check: retirements, missing models, new models.

This exists because of a real incident: OpenAI retired gpt-image-1.5 on
2026-12-01 and dream images silently stopped generating. The companion
script check_openai_health.py only pings the chat model (it is about
billing), so it saw nothing.

Each run:
  1. confirms every model the app uses is still in OpenAI's model list
  2. records newly listed models and emails a digest of them
  3. reads OpenAI's deprecations page for the models the app uses
  4. emails a countdown at 60/30/14/7/3/1 days before a known retirement
  5. sends reminders for problems that are still open
  6. prunes the AI call log to 90 days

Everything it finds also shows on /admin/models. All logic is in
ai_monitor.py (tested by tests/test_ai_monitor.py); this is only the
entry point. It makes no paid API calls.

Run via cron, e.g.:
  # Daily at 07:10 — model retirement / new model check
  10 7 * * *  /home/mk7193/dreamr/scripts/check_models.py >> /var/log/dreamr/check_models.log 2>&1

  scripts/check_models.py --dry-run     # print what it would do; write and send nothing
"""

import argparse
import sys
from pathlib import Path

# Make the script work regardless of CWD.
SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(REPO_ROOT))

import logging

import requests
from openai import OpenAI

import ai_monitor
import alerts
from app import app, ai_monitor_instance, ai_models_in_use, send_admin_alert_now

LOG = logging.getLogger("check_models")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


def list_model_ids():
    return [m.id for m in OpenAI().models.list()]


def fetch_deprecations():
    resp = requests.get(ai_monitor.DEPRECATIONS_URL, timeout=20,
                        headers={"User-Agent": "model-watch/1.0"})
    resp.raise_for_status()
    return resp.text


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dry-run", action="store_true",
                    help="Print what would be done; write nothing and send nothing.")
    args = ap.parse_args()

    # The app sends alerts from a daemon thread, which would be killed when
    # this script exits. Send synchronously here.
    ai_monitor_instance.send_email = alerts.with_push(send_admin_alert_now)

    with app.app_context():
        in_use = ai_models_in_use()
        LOG.info("Models in use: %s", in_use)
        lines = ai_monitor_instance.daily_check(
            in_use, list_model_ids, fetch_deprecations, dry_run=args.dry_run)
    for line in lines:
        LOG.info(line)
    LOG.info("Model check finished (%d action%s).", len(lines), "" if len(lines) == 1 else "s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
