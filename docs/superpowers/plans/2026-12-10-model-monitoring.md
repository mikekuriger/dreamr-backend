# Model Monitoring Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Log every OpenAI operation, email the admins about failures, retirements and new models, and show it all on `/admin/models`.

**Architecture:** `app.py` cannot be imported off the server (it opens a log file under `/home/mk7193` at import), so all logic lives in a new standalone module `ai_monitor.py` that takes its database engine, mail function and clock as arguments. That makes it testable locally against in-memory SQLite. `app.py`, `moderation.py` and a cron script only wire it up.

**Tech Stack:** Python 3.11, Flask, SQLAlchemy Core (inside `ai_monitor.py`), Alembic, Flask-Mail, Chart.js 4 (already loaded by the dashboard), pytest for local tests (dev-only, not added to `requirements.txt`).

**Spec:** `docs/superpowers/specs/2026-12-10-model-monitoring-design.md`

## Global Constraints

- No new entries in `requirements.txt`; pins stay as they are.
- A failure inside monitoring (database, mail, parsing) must never fail or change the user's request. The original exception is always re-raised unchanged.
- One row per user-level operation, not per API attempt.
- Content-policy rejections are logged but never count toward alerts.
- Alerts are per problem: 1 email on open, at most 3 reminders at least 24 hours apart, 1 "recovered" email.
- Countdown milestones are exactly 60, 30, 14, 7, 3, 1 days. Call log retention is 90 days.
- No paid image generation on a timer.
- Never print or log values from `config.py`.
- Do not commit or deploy; the owner does both.

## Review Focus

1. Database unreachable while recording a call: the user's request still succeeds or fails exactly as it would have. (Task 2 test)
2. Two workers hit the same failure at once: one "opened" email, not two. (Task 2 test)
3. The deprecations page changes shape or returns an error page: a `watch_broken` problem opens; the job does not crash and does not go silent. (Task 3 test)
4. First run of the daily job against a full model list: table is seeded, no "new models" email. (Task 3 test)
5. Mail server down: the job and the request path carry on; the failure is logged. (Task 2 test)

---

## File map

| File | Responsibility |
|---|---|
| `ai_monitor.py` (new) | Tables, error classification, call tracking, problem state, daily checks, page data. No import of `app`. |
| `tests/test_ai_monitor.py` (new) | Local tests with SQLite and fakes. |
| `tests/fixtures/deprecations.html` (new) | Saved copy of OpenAI's deprecations page. |
| `migrations/versions/<rev>_add_ai_monitoring_tables.py` (new) | Three tables. |
| `app.py` | Registry, wiring, call-site wrapping, `/admin/models`. |
| `moderation.py` | `MODEL` constant, wrap the one call. |
| `scripts/check_models.py`, `scripts/check_models.help` (new) | Daily cron entry point. |

---

### Task 1: Pure logic in `ai_monitor.py`

**Files:** Create `ai_monitor.py`, `tests/test_ai_monitor.py`, `tests/fixtures/deprecations.html`.

**Produces:**
- `classify_error(exc: BaseException) -> tuple[str, str | None]` returning `(error_type, error_code)`. `error_type` is one of `model_gone`, `quota`, `rate_limit`, `content_policy`, `other`. Rules, first match wins: code `insufficient_quota` → `quota`; code `model_not_found`, or `openai.NotFoundError`, or `openai.PermissionDeniedError` → `model_gone`; code `content_policy_violation` or `moderation_blocked` → `content_policy`; `openai.RateLimitError` → `rate_limit`; else `other`. `error_code` is `getattr(exc, "code", None)`.
- `MILESTONES = (60, 30, 14, 7, 3, 1)` and `due_milestone(days_left: int, last_sent: int | None) -> int | None`: the smallest milestone `m` with `days_left <= m`, returned only if `last_sent is None or m < last_sent`; `None` when `days_left < 0` or `days_left > 60`.
- `class DeprecationsPageError(Exception)`.
- `parse_deprecations(html: str) -> list[dict]`, each `{"model": str, "retires_on": date | None, "replacement": str | None, "text": str}`, one per model listed as being retired. Raises `DeprecationsPageError` when no such rows are found.
- `match_in_use(rows: list[dict], model_ids: list[str]) -> dict[str, dict]`: an id matches a row whose model equals it or equals `<id>-YYYY-MM-DD`. With several matches keep the earliest `retires_on`. A model that appears only as a replacement never matches.

- [ ] **Step 1:** Save the page for the fixture: `curl -sL -A "model-watch/1.0" https://developers.openai.com/api/docs/deprecations -o tests/fixtures/deprecations.html`. Read it and note how affected model, shutdown date and replacement are laid out.
- [ ] **Step 2:** Write failing tests:

```python
def test_due_milestone():
    assert due_milestone(100, None) is None
    assert due_milestone(35, None) == 60      # catch-up
    assert due_milestone(35, 60) is None
    assert due_milestone(30, 60) == 30
    assert due_milestone(0, 3) == 1
    assert due_milestone(-1, None) is None

def test_classify_error():
    # build openai errors with httpx.Response stubs; also a plain Exception
    assert classify_error(quota_err)[0] == "quota"          # 429 + code insufficient_quota
    assert classify_error(rate_err)[0] == "rate_limit"
    assert classify_error(notfound_err)[0] == "model_gone"
    assert classify_error(policy_err)[0] == "content_policy"
    assert classify_error(ValueError("x")) == ("other", None)

def test_parse_fixture():
    rows = parse_deprecations(FIXTURE)
    hit = match_in_use(rows, ["gpt-4o", "gpt-image-2.6-flare"])
    assert hit["gpt-4o"]["retires_on"] == date(2027, 1, 14)
    assert "gpt-image-2.6-flare" not in hit   # listed only as a replacement

def test_parse_garbage_raises():
    with pytest.raises(DeprecationsPageError):
        parse_deprecations("<html><body>Just a moment...</body></html>")
```

If the fixture does not list `gpt-4o` on 2027-01-14, use the date it does show and tell the owner.

- [ ] **Step 3:** Run `pytest tests/test_ai_monitor.py -v`; expect import failure.
- [ ] **Step 4:** Implement. Parse with the standard library (`html.parser` or regex over table rows); no new dependency.
- [ ] **Step 5:** Run the tests; expect all to pass.

### Task 2: Tables, call tracking and problem state

**Files:** Modify `ai_monitor.py`, `tests/test_ai_monitor.py`.

**Produces:**
- `define_tables(metadata) -> SimpleNamespace(call_log, alert_state, model_watch)`:
  - `ai_call_log`: `id`, `created_at`, `use` String(32), `model` String(128), `ok` Boolean, `latency_ms` Integer, `attempts` Integer, `error_type` String(32), `error_code` String(64), `error_message` String(500). Index `(model, created_at)`.
  - `ai_alert_state`: `id`, `key` String(160), `open_key` String(160) nullable **unique** (equals `key` while open, NULL once resolved; this is the race guard), `opened_at`, `last_sent_at`, `sent_count` Integer, `resolved_at` nullable, `detail` String(500).
  - `ai_model_watch`: `id`, `model_id` String(128) unique, `first_seen_at`, `retires_on` Date nullable, `source` String(16) (`manual` / `detected` / `seed`), `notes` String(500), `acknowledged` Boolean, `deprecation_listed` Boolean, `last_milestone_sent` Integer nullable.
- `class Monitor(get_engine: Callable[[], Engine], tables, send_email: Callable[[str, str], None], now: Callable[[], datetime] = datetime.utcnow, log=logging.getLogger("dreamr"))`.
- `Monitor.track(use: str, model: str)`: context manager yielding an object with a settable `attempts` (default 1). On exit records one row and re-raises. Everything it does besides the wrapped call is inside `try/except Exception` that logs and swallows.
- `Monitor.touch_problem(key: str, subject: str, body: str) -> str`: returns `"opened"`, `"reminded"` or `"quiet"`. Opening is an INSERT with `open_key=key`; an `IntegrityError` means another worker opened it, return `"quiet"`. A reminder goes out when the problem is open, `sent_count < 4` and `last_sent_at` is at least 24 hours old.
- `Monitor.resolve_problem(key: str, subject: str, body: str) -> bool`: sets `resolved_at`, clears `open_key`, sends one email; `False` when nothing was open.
- `Monitor.open_problems() -> list[dict]`.
- Failure rule inside `track`: skip `content_policy`. For `model_gone` or `quota`, touch `fail:<model>` at once. Otherwise touch it when the last 3 rows for that model, ignoring `content_policy` rows, are all failures. On success, resolve `fail:<model>` if open.
- Emails are sent through `send_email` inside `try/except` (log and swallow).

- [ ] **Step 1:** Write failing tests with `create_engine("sqlite://")`, a list-appending fake `send_email` and a settable fake clock:

```python
def test_success_records_row():            # ok=True, attempts=1, latency_ms >= 0
def test_exception_reraised_and_recorded():# same exception object propagates; row ok=False
def test_three_failures_open_one_problem():# 2 failures -> 0 emails; 3rd -> 1; 4th -> still 1
def test_model_gone_alerts_first_time():
def test_quota_alerts_first_time():
def test_content_policy_never_alerts():    # 5 in a row -> 0 emails; and they don't break a streak count
def test_reminders_capped():               # advance 24h x5 with failures -> 1 open + 3 reminders = 4 emails
def test_recovery_then_new_problem():      # success -> "recovered" email; 3 more failures -> new "opened"
def test_duplicate_open_is_quiet():        # pre-insert open row, touch_problem returns "quiet", 0 emails
def test_db_down_does_not_break_call():    # get_engine raises; wrapped call's return value and exceptions unchanged
def test_mail_down_is_swallowed():         # send_email raises; no exception escapes track()
def test_attempts_recorded():              # t.attempts = 3 -> row.attempts == 3
```

- [ ] **Step 2:** Run; expect failures.
- [ ] **Step 3:** Implement with SQLAlchemy Core on short `engine.begin()` blocks, never the caller's session.
- [ ] **Step 4:** Run; expect all to pass.

### Task 3: Daily checks

**Files:** Modify `ai_monitor.py`, `tests/test_ai_monitor.py`. Create `scripts/check_models.py`, `scripts/check_models.help`.

**Produces:**
- `DEPRECATIONS_URL = "https://developers.openai.com/api/docs/deprecations"`.
- `Monitor.daily_check(in_use: dict[str, str], list_model_ids: Callable[[], list[str]], fetch_html: Callable[[], str], dry_run: bool = False) -> list[str]` returning one line per action taken. In order:
  1. **Existence.** For each distinct in-use model not in `list_model_ids()`: touch `missing:<model>`. Present again: resolve it. (Uses the list rather than one `retrieve` per model; same cost, one call.)
  2. **New models.** Ids not in `ai_model_watch` are inserted. If the table was empty beforehand, send nothing; otherwise one digest email listing them.
  3. **Retirement watch.** `match_in_use(parse_deprecations(fetch_html()), models)`. A newly matched model gets `deprecation_listed=True`, `retires_on` if parsed and not already set manually, and one email with the row text and `DEPRECATIONS_URL`. Any exception from fetch or parse touches `watch_broken`; success resolves it.
  4. **Countdown.** For each in-use model with `retires_on`: `m = due_milestone(days_left, last_milestone_sent)`; if set, email and store `m`.
  5. **Reminders.** For each open problem, `touch_problem` again so reminders go out even with no traffic.
  6. **Prune** `ai_call_log` rows older than 90 days.
  With `dry_run=True` nothing is written or sent; the lines say what would happen.
- `Monitor.seed_watch(model_id, retires_on, source="seed")`: insert if absent.
- `scripts/check_models.py`: same header and path setup as `scripts/check_openai_health.py`; imports `app`, `ai_monitor_instance`, `ai_models_in_use` from `app`; `--dry-run` flag; fetches the page with `requests.get(DEPRECATIONS_URL, timeout=20, headers={"User-Agent": "model-watch/1.0"})`; prints the returned lines; exit code 0.
- `scripts/check_models.help`: the cron line `10 7 * * *  /home/mk7193/dreamr/scripts/check_models.py >> /var/log/dreamr/check_models.log 2>&1` and the `--dry-run` usage.

- [ ] **Step 1:** Write failing tests:

```python
def test_first_run_seeds_silently():        # 40 ids, empty table -> 0 emails, 40 rows
def test_new_model_digest():                # second run with 2 extra ids -> 1 email naming both
def test_missing_model_opens_and_recovers():
def test_deprecation_match_emails_once():   # run twice with fixture -> 1 email; retires_on stored
def test_manual_date_not_overwritten():
def test_bad_page_opens_watch_broken():     # fetch_html returns garbage, and separately raises
def test_countdown_catch_up_then_quiet():   # 35 days out: day 1 -> one email (60); day 2 -> none; at 30 -> one
def test_prune_90_days():
def test_dry_run_writes_nothing():          # row counts and emails unchanged
```

- [ ] **Step 2:** Run; expect failures. **Step 3:** Implement. **Step 4:** Run; expect all to pass.
- [ ] **Step 5:** `python -m py_compile scripts/check_models.py`.

### Task 4: Wire into the app

**Files:** Modify `app.py`, `moderation.py`. Create the migration.

**Produces (in `app.py`):** `IMAGE_MODEL`, `ICON_IMAGE_MODEL`, `ai_models_in_use() -> dict[str, str]`, `ai_monitor_instance`.

- [ ] **Step 1:** `moderation.py`: add `MODEL = "omni-moderation-latest"` and use it in the call at line ~109. Wrap that call in `ai_monitor.default_track("moderation", MODEL)`, where `ai_monitor.default_track` is a module-level function that uses the Monitor registered with `ai_monitor.set_default(monitor)` and is a no-op context manager when none is registered. Add both to `ai_monitor.py` with a test for the no-op case. This avoids `moderation.py` importing `app`.
- [ ] **Step 2:** `app.py`, after `CHAT_REASONING_EFFORT` (line ~100): `IMAGE_MODEL = app.config.get("IMAGE_MODEL") or "gpt-image-2.6-flare"`, `ICON_IMAGE_MODEL = app.config.get("ICON_IMAGE_MODEL") or "gpt-image-2.6-flare"`, and `ai_models_in_use()` returning keys `chat`, `dream_image`, `icon`, `moderation`.
- [ ] **Step 3:** After `mail = Mail(app)` (line ~117): `ai_tables = ai_monitor.define_tables(db.metadata)`; a `_send_admin_email(subject, body)` that prefixes the subject with `[Dreamr] `, sends via Flask-Mail to `_get_admin_emails()` inside `app.app_context()`, on a daemon thread; `ai_monitor_instance = ai_monitor.Monitor(lambda: db.engine, ai_tables, _send_admin_email)` with `get_engine` entering an app context when none is active; `ai_monitor.set_default(ai_monitor_instance)`.
- [ ] **Step 4:** Wrap the call sites with `ai_monitor_instance.track(...)`:
  - `call_openai_with_retry` (line ~2735): one `track("chat", CHAT_MODEL)` around the whole loop; set `t.attempts = attempt + 1` each iteration.
  - `convert_dream_to_image_prompt` (line ~2777) and the insights call (line ~6447): `track("chat", CHAT_MODEL)`.
  - Dream image (line ~3797): `track("dream_image", IMAGE_MODEL)`, `model=IMAGE_MODEL`, and the log line names `IMAGE_MODEL`.
  - Icon (line ~4622): `track("icon", ICON_IMAGE_MODEL)`, `model=ICON_IMAGE_MODEL`.
  Re-grep for `chat.completions.create`, `images.generate` and `images.edit` to confirm none is missed.
- [ ] **Step 5:** Migration: hand-write `migrations/versions/<12 hex>_add_ai_monitoring_tables.py` creating the three tables exactly as `define_tables` declares them, with a `downgrade` that drops them. `down_revision` is the current head: the one revision id that no other file names in its `down_revision`. The upgrade also inserts the seed row `gpt-4o`, `retires_on=2027-01-14`, `source="seed"`.
- [ ] **Step 6:** `python -m py_compile app.py moderation.py ai_monitor.py migrations/versions/<file>.py`; run the full pytest file again.

### Task 5: Admin page

**Files:** Modify `ai_monitor.py`, `tests/test_ai_monitor.py`, `app.py`.

**Produces:**
- `Monitor.page_data(in_use: dict[str, str]) -> dict` with keys: `rows` (per use: `use`, `model`, `retires_on`, `days_left`, `deprecation_listed`, `notes`, `calls_24h`, `success_pct` or `None`, `p50_ms` or `None`, `last_error`), `chart` (`labels` of 31 `MM-DD` strings, `series` per use with `calls` and `failures` lists, zero-filled), `new_models` (unacknowledged, first seen in the last 30 days, excluding the silent first-run seed), `open_problems`, `failures` (last 50), `last_daily_check` (stored as a row in `ai_alert_state` with key `daily_check`, `resolved_at` set, updated by `daily_check`).
- `Monitor.set_retirement(model_id, retires_on: date | None, notes: str)` (sets `source="manual"`) and `Monitor.acknowledge_new_models()`.
- Routes, all `@admin_required`, rendered with `_render_admin`: `GET /admin/models`; `POST /admin/models/<path:model_id>/retirement`; `POST /admin/models/ack-new`. Both POSTs redirect to `/admin/models`. Follow whatever CSRF handling the existing admin POST forms use.
- A "Models" link in `ADMIN_SHELL` nav after "Insights".

- [ ] **Step 1:** Failing tests: `test_page_data_empty_db` (every in-use model has a row with `calls_24h == 0` and `success_pct is None`; chart has 31 labels), `test_page_data_counts` (3 ok + 1 failed in 24h → 75.0; a 25-hour-old row excluded), `test_set_retirement_marks_manual`, `test_acknowledge_hides_new_models`.
- [ ] **Step 2:** Run; expect failures. **Step 3:** Implement. Compute p50 in Python from the 24-hour latencies (works on SQLite and MySQL alike). **Step 4:** Run; expect all to pass.
- [ ] **Step 5:** Add the routes and template. Layout follows the sketch in the spec: status line, IN USE table with an inline date and notes form per row, 30-day chart, NEW MODELS, OPEN PROBLEMS, RECENT FAILURES. Highlight `days_left <= 60`.
- [ ] **Step 6:** `python -m py_compile app.py`. Render the template body locally with `jinja2` against `page_data` from a SQLite-backed Monitor to catch template errors.

## Server steps (owner)

1. Deploy, then `flask db upgrade`.
2. `scripts/check_models.py --dry-run`, then once for real (first run seeds the model list silently).
3. Add the cron line from `scripts/check_models.help`.
4. Load `/admin/models`.
