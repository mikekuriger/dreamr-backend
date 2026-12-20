# Dreamr backend status

## 2026-12-19: AI costs, monitoring and alerts

### AI cost tracking
- Every billed OpenAI call is logged to the `ai_usage` table (`ai_costs.py`, migration `c1f4a7d2e9b3`). See `/admin/costs`.
- Figures are estimates from token counts, starting 2026-12-19. Prices are listed in `ai_costs.py`.
- Sample scripts and interpreter icon scripts in `scripts/` are not logged.
- The OpenAI bill comparison needs `OPENAI_ADMIN_KEY` (not set up).

### Model comparison (`scripts/model_bench/`)
- Three fictional dreams across models and reasoning efforts. Run `bench.py --run --images`; the report is `results/report.html` (git-ignored).
- Cost per interpretation: Luna $0.0003-0.0007, Terra $0.003-0.006, Sol $0.007-0.015, Astra $0.06-0.09.
- One `medium` image (current setting) is about $0.045, so images are most of the cost of a dream. `low` is $0.026, `high` $0.054.
- Kept Luna at effort `none`. Possible later: Sol `medium` as a premium option, `low` image quality (compare more images first).

### Monitoring and alerts
| What | How |
|---|---|
| Server, nginx or app down, database unreachable, disk 90% full | UptimeRobot on `/api/health/deep` |
| Models failing on real requests, retirement notices | `ai_monitor` (`/admin/models`), email and Pushover |
| OpenAI unreachable or out of credit | `scripts/check_openai_health.py`, hourly |
| Cron job failing or not running | Healthchecks.io via `scripts/cronjob.sh` |
| App crash | systemd `Restart=on-failure` |

Cron jobs reporting to Healthchecks.io: `openai`, `models`, `insights`, `subscriptions`, `google`, `apple`, `trial_credits`, `weekly_credits`.

### Server configuration (not in git)
- `/etc/dreamr/alerts.conf`: Pushover keys and ping URLs (`root:mk7193`, 640). Keys never go in code.
- `/etc/dreamr/dreamr.env`: environment for the app service.
- `/etc/crontab`: most jobs and their environment. Cron does not read `~/.bash_profile`. The subscription expiry job is in the `mk7193` crontab.
- `/etc/msmtprc`: system mail. `msmtp` replaced `esmtp`; errors are in `journalctl -t msmtp`.
- `/etc/systemd/system/dreamr.service.d/restart.conf`: restart on failure.

### Open items
- **Apple reconcile verifies nothing at present:** it cannot check StoreKit 2 receipts (needs the App Store Server API), and the other subscription returned status 21002. The job still shows green.
- Check Healthchecks.io after the first real runs, especially `google` (first cron run since its settings were fixed) and `insights` and `models` (only manual pings so far).
- Root disk was 83% full; the alert fires at 90%.
- Commit `40c4fd1` contains old Pushover keys in history. The API token was replaced.
