# Model monitoring: admin page and email alerts

Date: 2026-12-10. Status: awaiting approval.

## Why

On 2026-12-01 OpenAI retired `gpt-image-1.5`. Dream images stopped generating and the owner found out late. The existing daily check (`scripts/check_openai_health.py`) only pings the chat model, so it saw nothing. The owner wants to hear about a retirement before it happens, hear about a breakage within minutes when it does happen, learn when new models appear, and have one page that shows how the AI side of the app is doing.

## Goals

1. Email the admins ahead of a retirement of any model the app uses.
2. Email the admins quickly when calls to a model start failing in production.
3. Email the admins when OpenAI lists a new model.
4. One admin page, "Models & Health", showing every model in use, its retirement date, its recent success rate and latency, and newly seen models.
5. Every model name the app uses is declared in one place.

## Non-goals

- Grafana, Prometheus or any new service.
- Automatic switching to a fallback model.
- General app metrics (requests, signups, revenue). The existing `/admin/` dashboard keeps those.
- Monitoring the one-off scripts in `scripts/` (icon generation, image samples).

## Anti-goals

- Alert noise. One problem produces one email, not one per failed request or one per day forever.
- Monitoring that can break the thing it watches. A failure while recording a stat must never fail the user's request.
- A paid image generation on a timer. Checks must cost nothing or near nothing.

## Constraints

- Single-file Flask monolith (`app.py`), MySQL/MariaDB, Alembic migrations, no test suite. Admin pages are inline templates rendered through the existing admin shell and guarded by `admin_required`.
- Admin email goes through Flask-Mail to `_get_admin_emails()`.
- Scheduled jobs are cron scripts in `scripts/` that import `app`.
- gunicorn runs 4 worker processes, so in-memory counters are per-worker. Shared state lives in the database.
- OpenAI's API lists models (id, creation date) but, as far as we know, exposes no retirement dates. The builder should confirm this against current docs; if a retirement field exists, use it and drop the page-watching in part 4.
- `requirements.txt` pins stay as they are. No new dependencies are needed (`requests` is already used).

## Approaches considered

- **Admin page plus email alerts (chosen).** Reuses the admin login, Chart.js, mail and cron pattern already in the app. Alerts arrive without anyone opening a page. Chosen by the owner.
- **Grafana.** Better graphs and built-in alerting, but a second service to host, secure and keep running for a one-person app, and the model-watching logic would still have to be written in the backend.
- **Extend the daily health script only.** Cheapest, but gives no history, no page, and a day's delay on breakages.

## Design

### 1. Model registry

A single dict near the top of `app.py` names each use and its model:

| Use | Model today | Config key |
|---|---|---|
| chat (also insights, image-prompt writing) | `gpt-4o` | `CHAT_MODEL` (exists) |
| dream image | `gpt-image-2.6-flare` | `IMAGE_MODEL` (new) |
| interpreter icon | `gpt-image-2.6-flare` | `ICON_IMAGE_MODEL` (new) |
| moderation | `omni-moderation-latest` | none, listed for monitoring only |

"Model today" is the code default. The registry is read at run time, so the page and the alerts follow whatever `config.py` or the environment sets on the server; the local `config.py` already sets `CHAT_MODEL` to a `gpt-6` model.

The two image call sites read from the registry instead of string literals. New keys follow the existing pattern: `config.py` value, overridable by `DREAMR_*` env var, with today's value as the default.

### 2. Call log

New table `ai_call_log`: id, created_at, use (chat / dream_image / icon / moderation), model, ok (bool), latency_ms, attempts, error_type, error_code, error_message (truncated to 500 chars). Index on (model, created_at).

A small wrapper records one row per operation (see part 3) at the chat, image and moderation call sites. It times the call, writes the row, and re-raises the original exception unchanged. The write uses its own short-lived session or connection so it cannot disturb the request's transaction, and any error while writing is logged and swallowed.

The daily job deletes rows older than 90 days.

### 3. Failure alerts (minutes)

**What one row is (author's call).** One row per user-level operation, not per API attempt. Where `call_openai_with_retry` (`app.py:2735`) retries, the wrapper sits outside the retry loop and the row records the final outcome, total latency and an `attempts` count. This keeps chat and image thresholds comparable and stops one user's brief blip from tripping an alert.

**What counts as a failure (author's call).** Everything except a content-policy rejection of a prompt, which is logged with ok=false and error_type `content_policy` and ignored for alerting. Rate limits count: a sustained rate limit breaks the app just as a retirement does.

**When to alert.** After recording a failed operation, the wrapper checks the log: if the last 3 operations for that model all failed, open a problem and email the admins. Two kinds of error open a problem on the first occurrence: the model does not exist or is not accessible, and exhausted credit (`insufficient_quota`).

**Repeats (author's call).** Alerts are per problem, not per time window. Table `ai_alert_state`: key (for example `fail:gpt-4o`, `missing:gpt-4o`, `watch_broken`), opened_at, last_sent_at, sent_count, resolved_at. Opening a problem sends one email. While it stays open, one reminder every 24 hours, at most 3, then silence; the admin page keeps showing it as open. The next successful operation for that model resolves the problem and sends one "recovered" email, and a later failure opens a fresh one. State is in the database so it holds across the 4 workers; opening must be safe against two workers racing (unique key on open problems, or equivalent).

The email is sent after the user's response path has its error, and a failure to send is logged and swallowed.

### 4. Daily job

New script `scripts/check_models.py`, run from cron daily after the existing health check. It does not replace `check_openai_health.py`, which keeps covering billing.

- **Existence check.** For each registry model, call `models.retrieve`. A missing model opens a `missing:<model>` problem under the repeat rules in part 3. This is free.
- **Retirement watch.** New table `ai_model_watch`: model id, first_seen_at, retires_on (nullable date), source (manual / detected), notes, acknowledged (bool). "In use" is computed from the registry at run time, not stored. The job fetches OpenAI's deprecations page (`https://developers.openai.com/api/docs/deprecations`, fetchable with plain `requests` as of 2026-12-10). A plain text search is wrong on this page, for two reasons found during review: `gpt-image-2.6-flare` already appears there as the recommended replacement for retired models, and `gpt-4o`'s retirement is listed under its dated snapshots (`gpt-4o-2024-08-06`, `gpt-4o-2024-11-20`), not the bare id. So the job must match only where a model is listed as the affected model, never as a replacement, and must treat an in-use id as matching its dated snapshots (`<id>-YYYY-MM-DD`). Found during the build: the page also lists `gpt-4o-2024-05-13` as shut down on 2026-10-23, yet the bare `gpt-4o` alias still works. So an exact match on the id wins; otherwise snapshots that have already shut down are ignored while a later one remains, and of the rest the earliest date is used. A new match emails the admins with the row's text and a link and stores the retirement date if it parses; the admin can always set or correct `retires_on` on the page. If the fetch fails or the page no longer has the expected structure, open a `watch_broken` problem under the repeat rules rather than staying silent.
- **Countdown.** For each in-use model with a `retires_on`, email at 60, 30, 14, 7, 3 and 1 days before. Each milestone is sent once (record the last milestone sent on the row). If the first run finds a model already inside a milestone, send that one catch-up email. `gpt-4o` is seeded with 2027-01-14 (source: the comment at `app.py:84`) whether or not it is in use; it only produces countdown emails while it is in use.
- **New models.** Diff `models.list` against the table. Newly seen ids are stored and emailed as one digest. The first run seeds the table silently.

### 5. Admin page `/admin/models`

Linked from the admin nav as "Models". What it shows:

```
Models & Health                                   last daily check: 07:05 today, OK

IN USE
Use           Model                  Retires      24h calls  Success  p50     Last error
chat          gpt-4o                 2027-01-14   412        99.8%    2.1s    -
                                     (35 days)
dream image   gpt-image-2.6-flare    not listed   57         100%     18.4s   -
icon          gpt-image-2.6-flare    not listed   0          -        -       -
moderation    omni-moderation-latest not listed   469        100%     0.3s    -

[chart: calls and failures per day, last 30 days, one line per use]

NEW MODELS (last 30 days)                         [mark all seen]
gpt-image-2.6-sunburst    first seen 2026-11-18

OPEN PROBLEMS
(none)

RECENT FAILURES (last 50)
time   use   model   error
```

Retirement dates within 60 days are highlighted. Each in-use row has an edit control for `retires_on` and notes. Charts use the Chart.js already loaded by the dashboard.

## Left to the builder

- Exact wrapper shape (context manager or function) and where it sits.
- How to tell a model-gone error from other errors in the OpenAI SDK's exceptions.
- The parsing details for the deprecations page, within the matching rules in part 4.
- Migration naming, following `migrations/versions/`.
- Email wording.
- Cron time, and a `.help` note beside the script, following the existing ones.

## Verification

No test suite exists. The builder verifies by: running the migration locally or on the server, running `scripts/check_models.py --dry-run` (prints what it would email), forcing a failure with a bogus `DREAMR_IMAGE_MODEL` in a non-production run to see the alert path, and loading `/admin/models`.

## Rollout

Edit locally, deploy the usual way, run `flask db upgrade`, add the cron line. The owner deploys; nothing here is pushed or committed without being asked.
