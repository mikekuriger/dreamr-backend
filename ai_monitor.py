"""AI model monitoring: call log, failure alerts, retirement watch, page data.

Standalone on purpose: this module never imports `app`, so it can be tested
locally (tests/test_ai_monitor.py, SQLite) and used from moderation.py
without an import cycle. app.py builds one Monitor and registers it with
set_default().

Rule that everything here follows: monitoring must never change the outcome
of the call it watches. Anything that goes wrong while recording, alerting
or emailing is logged and swallowed.

Design: docs/superpowers/specs/2026-12-10-model-monitoring-design.md
"""

import contextlib
import html as _html
import logging
import re
import time
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError

DEPRECATIONS_URL = "https://developers.openai.com/api/docs/deprecations"
MILESTONES = (60, 30, 14, 7, 3, 1)          # days before retirement
FAIL_STREAK = 3                              # failed operations in a row
REMINDER_GAP = timedelta(hours=24)
MAX_EMAILS_PER_PROBLEM = 4                   # 1 on open + 3 reminders
STREAK_WINDOW = timedelta(hours=24)          # failures older than this don't make a streak
CALM_BEFORE_RECOVERY = timedelta(minutes=15) # no failures for this long before "Recovered"
DAILY_CHECK_STALE = timedelta(hours=26)
LOG_RETENTION = timedelta(days=90)
ADMIN_PAGE_HINT = "Details: /admin/models"


# ----------------------------------------------------------------------------
# Pure logic
# ----------------------------------------------------------------------------

def classify_error(exc):
    """(error_type, error_code). error_type is one of:
    model_gone, quota, rate_limit, content_policy, other."""
    code = getattr(exc, "code", None)
    code = code if isinstance(code, str) else None
    names = {c.__name__ for c in type(exc).__mro__}
    if code == "insufficient_quota" or getattr(exc, "type", None) == "insufficient_quota":
        return "quota", code
    if code == "model_not_found" or names & {"NotFoundError", "PermissionDeniedError"}:
        return "model_gone", code
    if code in ("content_policy_violation", "moderation_blocked", "content_filter"):
        return "content_policy", code
    if "RateLimitError" in names:
        return "rate_limit", code
    return "other", code


def due_milestone(days_left, last_sent):
    """The countdown milestone to email now, or None.

    Picks the smallest milestone the model is already inside, and returns it
    only if a smaller-or-equal one has not been sent yet. So a model first
    seen 35 days out gets one catch-up email (the 60 mark), then 30, 14...
    """
    if days_left < 0:
        return None
    inside = [m for m in MILESTONES if days_left <= m]
    if not inside:
        return None
    m = min(inside)
    return m if last_sent is None or m < last_sent else None


class DeprecationsPageError(Exception):
    """The deprecations page did not have the structure we expect."""


def _text(cell_html):
    return _html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", cell_html))).strip()


def _parse_date(s):
    for fmt in ("%b %d, %Y", "%B %d, %Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s.strip(), fmt).date()
        except ValueError:
            pass
    return None


def parse_deprecations(page_html):
    """One dict per model the page lists as being retired:
    {"model", "retires_on" (date|None), "replacement" (str|None), "text"}.

    Only the "Affected model" column counts. A model named in the
    "replacement" column is not being retired and is never returned.
    """
    out = []
    for table in re.findall(r"<table\b.*?</table>", page_html or "", re.S | re.I):
        heads = [_text(h).lower() for h in re.findall(r"<th\b[^>]*>(.*?)</th>", table, re.S | re.I)]
        i_date = next((i for i, h in enumerate(heads) if h.startswith("shutdown date")), None)
        i_model = next((i for i, h in enumerate(heads) if "affected model" in h), None)
        i_repl = next((i for i, h in enumerate(heads) if "replacement" in h), None)
        if i_date is None or i_model is None:
            continue
        for tr in re.findall(r"<tr\b[^>]*>(.*?)</tr>", table, re.S | re.I):
            cells = re.findall(r"<td\b[^>]*>(.*?)</td>", tr, re.S | re.I)
            if len(cells) <= max(i_date, i_model):
                continue
            retires = _parse_date(_text(cells[i_date]))
            repl = _text(cells[i_repl]) if i_repl is not None and len(cells) > i_repl else None
            text = " | ".join(_text(c) for c in cells)
            for code in re.findall(r"<code\b[^>]*>(.*?)</code>", cells[i_model], re.S | re.I):
                model = _text(code)
                if model:
                    out.append({"model": model, "retires_on": retires,
                                "replacement": repl or None, "text": text})
    if not out:
        raise DeprecationsPageError("no retirement rows found on the deprecations page")
    return out


def match_in_use(rows, model_ids, today=None):
    """{model_id: row} for the ids the page lists as being retired.

    The page often lists dated snapshots (gpt-4o-2024-11-20) rather than the
    bare alias the app uses (gpt-4o), so an id also matches <id>-YYYY-MM-DD.
    An exact match on the id wins. Otherwise the alias is assumed to live
    until the next snapshot shutdown: snapshots already shut down before
    `today` are ignored while any later one remains (an old snapshot going
    away does not take the alias with it), and of the rest the earliest
    date wins.
    """
    hits = {}
    for mid in model_ids:
        exact = [r for r in rows if r["model"] == mid]
        pat = re.compile(re.escape(mid) + r"-\d{4}-\d{2}-\d{2}")
        cands = exact or [r for r in rows if pat.fullmatch(r["model"])]
        if not cands:
            continue
        if today is not None and not exact:
            live = [r for r in cands if r["retires_on"] is None or r["retires_on"] >= today]
            if not live:
                # every snapshot is gone: the alias went with the last one
                hits[mid] = max(cands, key=lambda r: r["retires_on"])
                continue
            cands = live
        hits[mid] = min(cands, key=lambda r: (r["retires_on"] is None, r["retires_on"] or date.max))
    return hits


# ----------------------------------------------------------------------------
# Tables (declared on the caller's MetaData so Alembic sees them)
# ----------------------------------------------------------------------------

def define_tables(metadata):
    call_log = sa.Table(
        "ai_call_log", metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("use", sa.String(32), nullable=False),
        sa.Column("model", sa.String(128), nullable=False),
        sa.Column("ok", sa.Boolean, nullable=False),
        sa.Column("latency_ms", sa.Integer, nullable=False),
        sa.Column("attempts", sa.Integer, nullable=False, server_default="1"),
        sa.Column("error_type", sa.String(32), nullable=True),
        sa.Column("error_code", sa.String(64), nullable=True),
        sa.Column("error_message", sa.String(500), nullable=True),
        sa.Index("ix_ai_call_log_model_created", "model", "created_at"),
        sa.Index("ix_ai_call_log_created", "created_at"),
    )
    alert_state = sa.Table(
        "ai_alert_state", metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("key", sa.String(160), nullable=False, index=True),
        # == key while the problem is open, NULL once resolved. UNIQUE, so two
        # workers cannot both open the same problem (NULLs don't collide).
        sa.Column("open_key", sa.String(160), nullable=True, unique=True),
        sa.Column("opened_at", sa.DateTime, nullable=False),
        sa.Column("last_sent_at", sa.DateTime, nullable=False),
        sa.Column("sent_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("resolved_at", sa.DateTime, nullable=True),
        sa.Column("detail", sa.String(500), nullable=True),
    )
    model_watch = sa.Table(
        "ai_model_watch", metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("model_id", sa.String(128), nullable=False, unique=True),
        sa.Column("first_seen_at", sa.DateTime, nullable=False),
        sa.Column("retires_on", sa.Date, nullable=True),
        sa.Column("source", sa.String(16), nullable=False, server_default="listed"),
        sa.Column("notes", sa.String(500), nullable=True),
        sa.Column("acknowledged", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("deprecation_listed", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("last_milestone_sent", sa.Integer, nullable=True),
    )
    return SimpleNamespace(call_log=call_log, alert_state=alert_state, model_watch=model_watch)


# ----------------------------------------------------------------------------
# Monitor
# ----------------------------------------------------------------------------

def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class _Op:
    attempts = 1


class Monitor:
    def __init__(self, get_engine, tables, send_email, now=_utcnow, log=None):
        self.get_engine = get_engine
        self.t = tables
        self.send_email = send_email          # (subject, body) -> None
        self.now = now
        self.log = log or logging.getLogger("dreamr")

    # ---- call tracking ----

    @contextlib.contextmanager
    def track(self, use, model):
        """Wrap one user-level OpenAI operation (retries included).

        Records one row and re-raises whatever the body raised, unchanged.
        Set `op.attempts` on the yielded object if the body retries.
        """
        op = _Op()
        t0 = time.monotonic()
        try:
            yield op
        except Exception as e:
            self._safe_record(use, model, False, t0, op, e)
            raise
        else:
            self._safe_record(use, model, True, t0, op, None)

    def _safe_record(self, use, model, ok, t0, op, exc):
        try:
            self._record(use, model, ok, int((time.monotonic() - t0) * 1000),
                         getattr(op, "attempts", 1) or 1, exc)
        except Exception:
            try:
                self.log.exception("[ai_monitor] failed to record %s call for %s", use, model)
            except Exception:
                pass

    def _record(self, use, model, ok, latency_ms, attempts, exc):
        cl = self.t.call_log
        etype = ecode = emsg = None
        if exc is not None:
            etype, ecode = classify_error(exc)
            emsg = f"{type(exc).__name__}: {exc}"[:500]
        with self.get_engine().begin() as c:
            c.execute(cl.insert().values(
                created_at=self.now(), use=use, model=model, ok=ok,
                latency_ms=latency_ms, attempts=attempts,
                error_type=etype, error_code=(ecode or None) and ecode[:64], error_message=emsg))

        key = f"fail:{model}"
        a = self.t.alert_state
        not_policy = sa.or_(cl.c.error_type.is_(None), cl.c.error_type != "content_policy")
        if ok:
            # Only call it recovered after a calm spell. Without this, a model
            # that flaps (bursts of rate limits between successes) would send
            # a failing/recovered pair of emails on every flap.
            with self.get_engine().connect() as c:
                if c.execute(sa.select(a.c.id).where(a.c.open_key == key)).first() is None:
                    return
                still_failing = c.execute(sa.select(cl.c.id).where(
                    cl.c.model == model, cl.c.ok.is_(False), not_policy,
                    cl.c.created_at > self.now() - CALM_BEFORE_RECOVERY).limit(1)).first()
            if still_failing is None:
                self.resolve_problem(
                    key, f"Recovered: {model} is working again",
                    f"A {use} call to {model} just succeeded and nothing has failed for "
                    f"{int(CALM_BEFORE_RECOVERY.total_seconds() // 60)} minutes.\n\n{ADMIN_PAGE_HINT}")
            return
        if etype == "content_policy":
            return
        if etype in ("model_gone", "quota"):
            trip = True
        else:
            with self.get_engine().connect() as c:
                recent = c.execute(
                    sa.select(cl.c.ok).where(
                        cl.c.model == model, not_policy,
                        cl.c.created_at >= self.now() - STREAK_WINDOW)
                    .order_by(cl.c.created_at.desc(), cl.c.id.desc()).limit(FAIL_STREAK)).scalars().all()
            trip = len(recent) >= FAIL_STREAK and not any(recent)
        if trip:
            why = {"model_gone": "OpenAI says this model does not exist or is not accessible. "
                                 "It may have been retired.",
                   "quota": "OpenAI says the account is out of credit. Check billing: "
                            "https://platform.openai.com/settings/organization/billing/",
                   }.get(etype, f"The last {FAIL_STREAK} {model} operations all failed.")
            self.touch_problem(
                key, f"{model} is failing ({use})",
                f"{why}\n\nUse: {use}\nModel: {model}\nLatest error:\n{emsg}\n\n{ADMIN_PAGE_HINT}")

    # ---- problems (one email on open, capped reminders, one on recovery) ----

    def _email(self, subject, body):
        """True if the mail went out (or was handed off). send_email may
        return False to say it failed; an exception also counts as failed."""
        try:
            return self.send_email(subject, body) is not False
        except Exception:
            self.log.exception("[ai_monitor] failed to send email: %s", subject)
            return False

    def _unsent(self, row_id, sent_count, last_sent_at):
        """A mail failed: put the counters back so the next touch retries."""
        a = self.t.alert_state
        with self.get_engine().begin() as c:
            c.execute(a.update().where(a.c.id == row_id)
                      .values(sent_count=sent_count, last_sent_at=last_sent_at))

    def _try_open(self, key, detail):
        a = self.t.alert_state
        now = self.now()
        try:
            with self.get_engine().begin() as c:
                c.execute(a.insert().values(
                    key=key, open_key=key, opened_at=now, last_sent_at=now,
                    sent_count=1, detail=(detail or "")[:500]))
            return True
        except IntegrityError:
            return False            # another worker opened it first

    def touch_problem(self, key, subject, body):
        """Report that a problem is (still) happening.
        Returns "opened", "reminded" or "quiet"."""
        a = self.t.alert_state
        now = self.now()
        with self.get_engine().connect() as c:
            row = c.execute(sa.select(a).where(a.c.open_key == key)).mappings().first()
        if row is None:
            if not self._try_open(key, subject):
                return "quiet"
            if not self._email(subject, body):
                with self.get_engine().connect() as c:
                    rid = c.execute(sa.select(a.c.id).where(a.c.open_key == key)).scalar()
                if rid is not None:
                    self._unsent(rid, 0, now - REMINDER_GAP)
            return "opened"
        if row["sent_count"] >= MAX_EMAILS_PER_PROBLEM or now - row["last_sent_at"] < REMINDER_GAP:
            return "quiet"
        with self.get_engine().begin() as c:
            won = c.execute(a.update().where(
                a.c.id == row["id"], a.c.sent_count == row["sent_count"], a.c.open_key == key
            ).values(sent_count=row["sent_count"] + 1, last_sent_at=now)).rowcount
        if not won:
            return "quiet"
        n = row["sent_count"]
        if n == 0:          # the opening mail never went out; send that, not a reminder
            sent = self._email(subject, body)
        else:
            last = " This is the last reminder." if n + 1 >= MAX_EMAILS_PER_PROBLEM else ""
            sent = self._email(f"Reminder {n}/{MAX_EMAILS_PER_PROBLEM - 1}: {subject}",
                               f"Still open since {row['opened_at']:%Y-%m-%d %H:%M} UTC.{last}\n\n{body}")
        if not sent:
            self._unsent(row["id"], row["sent_count"], row["last_sent_at"])
        return "reminded"

    def resolve_problem(self, key, subject=None, body=""):
        """Close an open problem. Sends one mail unless subject is None."""
        a = self.t.alert_state
        with self.get_engine().begin() as c:
            n = c.execute(a.update().where(a.c.open_key == key)
                          .values(open_key=None, resolved_at=self.now())).rowcount
        if n and subject:
            self._email(subject, body)
        return bool(n)

    def open_problems(self):
        a = self.t.alert_state
        with self.get_engine().connect() as c:
            return [dict(r) for r in c.execute(
                sa.select(a).where(a.c.open_key.isnot(None)).order_by(a.c.opened_at)).mappings()]

    # Stamps: bookkeeping rows in ai_alert_state that are never "open".
    def _stamp(self, key, detail=""):
        a = self.t.alert_state
        now = self.now()
        vals = dict(last_sent_at=now, resolved_at=now, detail=(detail or "")[:500])
        with self.get_engine().begin() as c:
            if not c.execute(a.update().where(a.c.key == key, a.c.open_key.is_(None)).values(**vals)).rowcount:
                c.execute(a.insert().values(key=key, open_key=None, opened_at=now, sent_count=0, **vals))

    def _get_stamp(self, key):
        a = self.t.alert_state
        with self.get_engine().connect() as c:
            return c.execute(sa.select(a).where(a.c.key == key, a.c.open_key.is_(None))
                             .order_by(a.c.id.desc())).mappings().first()

    # ---- model watch ----

    def _watch_rows(self, model_ids=None):
        w = self.t.model_watch
        q = sa.select(w)
        if model_ids is not None:
            q = q.where(w.c.model_id.in_(list(model_ids)))
        with self.get_engine().connect() as c:
            return {r["model_id"]: dict(r) for r in c.execute(q).mappings()}

    def _upsert_watch(self, model_id, defaults=None, **values):
        w = self.t.model_watch
        with self.get_engine().begin() as c:
            if c.execute(sa.select(w.c.id).where(w.c.model_id == model_id)).first():
                if values:
                    c.execute(w.update().where(w.c.model_id == model_id).values(**values))
            else:
                row = dict(model_id=model_id, first_seen_at=self.now(), source="listed",
                           acknowledged=True, deprecation_listed=False)
                row.update(defaults or {})
                row.update(values)
                c.execute(w.insert().values(**row))

    def set_retirement(self, model_id, retires_on, notes):
        """Admin edit: set or clear a retirement date. Restarts the countdown."""
        notes = (notes or "")[:500] or None
        cur = self._watch_rows([model_id]).get(model_id)
        if cur is not None and cur["retires_on"] == retires_on:
            self._upsert_watch(model_id, notes=notes)      # note only: leave the countdown alone
        else:
            self._upsert_watch(model_id, retires_on=retires_on, notes=notes,
                               source="manual", last_milestone_sent=None)

    def acknowledge_new_models(self):
        w = self.t.model_watch
        with self.get_engine().begin() as c:
            c.execute(w.update().where(w.c.acknowledged.is_(False)).values(acknowledged=True))

    # ---- daily job ----

    def daily_check(self, in_use, list_model_ids, fetch_html, dry_run=False):
        """Run the daily checks. Returns one line per thing done (or, with
        dry_run, per thing that would be done; nothing is written or sent)."""
        out = []
        now = self.now()
        w = self.t.model_watch
        models = list(dict.fromkeys(in_use.values()))
        uses = {}
        for use, m in in_use.items():
            uses.setdefault(m, []).append(use)

        def touch(key, subject, body):
            if dry_run:
                out.append(f"would alert: {subject}")
                return
            r = self.touch_problem(key, subject, f"{body}\n\n{ADMIN_PAGE_HINT}")
            if r != "quiet":
                out.append(f"{r}: {subject}")

        def resolve(key, subject):
            if not dry_run and self.resolve_problem(key, subject, ADMIN_PAGE_HINT):
                out.append(f"resolved: {subject}")

        def email(subject, body):
            """True if state that depends on this mail may be written."""
            if dry_run:
                out.append(f"would email: {subject}")
                return False
            if self._email(subject, f"{body}\n\n{ADMIN_PAGE_HINT}"):
                out.append(f"emailed: {subject}")
                return True
            out.append(f"email FAILED (will retry next run): {subject}")
            return False

        # 0. Close problems about models the app no longer uses. Swapping the
        #    model in config is the normal fix, and nothing else would ever
        #    resolve them.
        for p in self.open_problems():
            kind, _, m = p["key"].partition(":")
            if kind in ("fail", "missing") and m not in models:
                if dry_run:
                    out.append(f"would close: {p['detail'] or p['key']} ({m} is no longer in use)")
                elif self.resolve_problem(p["key"]):
                    out.append(f"closed: {p['detail'] or p['key']} ({m} is no longer in use)")

        # 1. Do the models we use still exist?  2. Anything new?
        try:
            ids = list(list_model_ids())
        except Exception as e:
            ids = None
            touch("models_api_broken", "Could not list OpenAI models",
                  f"The daily model check could not list models:\n{type(e).__name__}: {e}")
        if ids is not None:
            resolve("models_api_broken", "Recovered: OpenAI model list is reachable again")
            idset = set(ids)
            for m in models:
                if m not in idset:
                    touch(f"missing:{m}", f"Model {m} is no longer available from OpenAI",
                          f"{m} (used for: {', '.join(uses[m])}) is not in OpenAI's model list "
                          f"for this account. Calls to it will fail. Pick a replacement and "
                          f"update the config.")
                else:
                    resolve(f"missing:{m}", f"Recovered: model {m} is available again")

            first_run = self._get_stamp("models_seeded") is None
            new = sorted(idset - set(self._watch_rows()))
            if new and not dry_run:
                with self.get_engine().begin() as c:
                    c.execute(w.insert(), [dict(model_id=m[:128], first_seen_at=now, source="listed",
                                                acknowledged=first_run, deprecation_listed=False)
                                           for m in new])
            if first_run:
                out.append(f"first run: recorded {len(new)} existing models, no email")
                if not dry_run:
                    self._stamp("models_seeded")
            elif new:
                email(f"{len(new)} new OpenAI model{'s' if len(new) != 1 else ''} available",
                      "OpenAI has listed models this account has not seen before:\n\n  "
                      + "\n  ".join(new))

        # 3. Is anything we use listed for retirement?
        try:
            hits = match_in_use(parse_deprecations(fetch_html()), models, today=now.date())
        except Exception as e:
            hits = None
            touch("watch_broken", "The model retirement watch is broken",
                  f"Could not read OpenAI's deprecations page, so retirements are NOT being "
                  f"watched until this is fixed.\n{DEPRECATIONS_URL}\n\n{type(e).__name__}: {e}")
        if hits is not None:
            resolve("watch_broken", "Recovered: the model retirement watch is working again")
            watch = self._watch_rows(models)
            for m, row in hits.items():
                cur = watch.get(m) or {"deprecation_listed": False, "retires_on": None, "source": "listed"}
                found = row["retires_on"]
                keep_manual = cur["source"] == "manual" and cur["retires_on"] is not None
                vals, subject = {}, None
                if not cur["deprecation_listed"]:
                    vals["deprecation_listed"] = True
                    when = (cur["retires_on"] if keep_manual else found)
                    subject = (f"{m} is listed for deprecation"
                               + (f" (retires {when})" if when else ""))
                elif found and not keep_manual and found != cur["retires_on"]:
                    subject = f"{m} retirement date changed to {found}"
                if subject and found and not keep_manual and found != cur["retires_on"]:
                    vals.update(retires_on=found, source="detected", last_milestone_sent=None)
                if subject:
                    # state is written only once the mail is out, so a mail
                    # outage means a retry tomorrow, not a lost alert
                    if email(subject,
                          f"OpenAI's deprecations page lists {m} (used for: {', '.join(uses[m])}).\n\n"
                          f"Listed as: {row['model']}\n"
                          f"Shutdown date: {found or 'not parsed, check the page'}\n"
                          f"Recommended replacement: {row['replacement'] or 'none given'}\n\n"
                          f"Row: {row['text']}\n{DEPRECATIONS_URL}"):
                        self._upsert_watch(m, **vals)

        # 4. Countdown to known retirement dates.
        for m, cur in self._watch_rows(models).items():
            if not cur["retires_on"]:
                continue
            days = (cur["retires_on"] - now.date()).days
            ms = due_milestone(days, cur["last_milestone_sent"])
            if ms is None:
                continue
            when = "today" if days == 0 else f"in {days} day{'s' if days != 1 else ''}"
            if email(f"{m} retires {when} ({cur['retires_on']})",
                     f"{m} (used for: {', '.join(uses[m])}) is due to be retired on "
                     f"{cur['retires_on']}. Switch to a replacement before then."
                     + (f"\n\nNotes: {cur['notes']}" if cur.get("notes") else "")):
                self._upsert_watch(m, last_milestone_sent=ms)

        # 5. Reminders for problems still open, even with no traffic.
        if not dry_run:
            for p in self.open_problems():
                r = self.touch_problem(p["key"], p["detail"] or p["key"], ADMIN_PAGE_HINT)
                if r != "quiet":
                    out.append(f"{r}: {p['detail'] or p['key']}")

        # 6. Prune the call log.
        cl = self.t.call_log
        cutoff = now - LOG_RETENTION
        if dry_run:
            with self.get_engine().connect() as c:
                n = c.execute(sa.select(sa.func.count()).select_from(cl)
                              .where(cl.c.created_at < cutoff)).scalar()
            if n:
                out.append(f"would prune {n} call log rows older than 90 days")
            out.append("dry run: nothing was written or sent")
        else:
            with self.get_engine().begin() as c:
                n = c.execute(cl.delete().where(cl.c.created_at < cutoff)).rowcount
            if n:
                out.append(f"pruned {n} call log rows older than 90 days")
            n_open = len(self.open_problems())
            self._stamp("daily_check", "OK" if not n_open else f"{n_open} open problem(s)")
        return out

    # ---- admin page ----

    def page_data(self, in_use):
        now = self.now()
        cl, w = self.t.call_log, self.t.model_watch
        day_ago, month_ago = now - timedelta(hours=24), now - timedelta(days=30)
        first_day = (now - timedelta(days=30)).date()
        with self.get_engine().connect() as c:
            recent = c.execute(
                sa.select(cl.c.created_at, cl.c.use, cl.c.model, cl.c.ok, cl.c.latency_ms,
                          cl.c.error_type, cl.c.error_message)
                .where(cl.c.created_at >= datetime.combine(first_day, datetime.min.time()))
                .order_by(cl.c.id)).mappings().all()
            failures = [dict(r) for r in c.execute(
                sa.select(cl).where(cl.c.ok.is_(False)).order_by(cl.c.id.desc()).limit(50)).mappings()]
            new_models = [dict(r) for r in c.execute(
                sa.select(w).where(w.c.acknowledged.is_(False), w.c.first_seen_at >= month_ago)
                .order_by(w.c.first_seen_at.desc(), w.c.model_id)).mappings()]
        watch = self._watch_rows(set(in_use.values()))

        rows = []
        for use, model in in_use.items():
            mine = [r for r in recent if r["use"] == use and r["model"] == model and r["created_at"] >= day_ago]
            lat = sorted(r["latency_ms"] for r in mine)
            errs = [r["error_message"] for r in mine if not r["ok"]]
            # a rejected prompt is the user's content, not the model's health
            judged = [r for r in mine if r["error_type"] != "content_policy"]
            wr = watch.get(model, {})
            retires = wr.get("retires_on")
            rows.append({
                "use": use, "model": model,
                "retires_on": retires,
                "days_left": (retires - now.date()).days if retires else None,
                "deprecation_listed": bool(wr.get("deprecation_listed")),
                "notes": wr.get("notes") or "",
                "calls_24h": len(mine),
                "success_pct": round(100.0 * sum(1 for r in judged if r["ok"]) / len(judged), 1) if judged else None,
                "p50_ms": lat[len(lat) // 2] if lat else None,
                "last_error": errs[-1] if errs else None,
            })

        days = [first_day + timedelta(days=i) for i in range(31)]
        idx = {d: i for i, d in enumerate(days)}
        series = {use: {"use": use, "calls": [0] * 31, "failures": [0] * 31} for use in in_use}
        for r in recent:
            s, i = series.get(r["use"]), idx.get(r["created_at"].date())
            if s is None or i is None:
                continue
            s["calls"][i] += 1
            if not r["ok"]:
                s["failures"][i] += 1

        stamp = self._get_stamp("daily_check")
        return {
            "rows": rows,
            "chart": {"labels": [d.strftime("%m-%d") for d in days], "series": list(series.values())},
            "new_models": new_models,
            "open_problems": self.open_problems(),
            "failures": failures,
            "last_daily_check": {"at": stamp["last_sent_at"], "detail": stamp["detail"],
                                 "stale": now - stamp["last_sent_at"] > DAILY_CHECK_STALE} if stamp else None,
        }


# ----------------------------------------------------------------------------
# Default instance, so modules that cannot import app (moderation.py) can track
# ----------------------------------------------------------------------------

_default = None


def set_default(monitor):
    global _default
    _default = monitor


@contextlib.contextmanager
def _noop(*_a, **_k):
    yield _Op()


def default_track(use, model):
    """track() on the registered Monitor; does nothing if none is registered."""
    return _default.track(use, model) if _default is not None else _noop()


# ----------------------------------------------------------------------------
# /admin/models page body. Rendered by app.py inside the admin shell with
# page_data(...) plus `msg` and `deprecations_url`. Kept here so
# tests/test_ai_monitor.py can render it without importing app.
# ----------------------------------------------------------------------------

ADMIN_PAGE_TEMPLATE = """
<h2>Models &amp; Health</h2>
<p style="color:#6c757d;font-size:14px">
  {% if last_daily_check %}
    Last daily check: {{ last_daily_check.at.strftime('%Y-%m-%d %H:%M') }} UTC &mdash; {{ last_daily_check.detail or 'OK' }}
    {% if last_daily_check.stale %}<span class="msg error">The daily check has not run for over a day. Check cron and /var/log/dreamr/check_models.log.</span>{% endif %}
  {% else %}
    <span class="msg error">The daily check (scripts/check_models.py) has never run. Retirements and new models are not being watched until it is in cron.</span>
  {% endif %}
  &middot; Times are UTC &middot; <a href="{{ deprecations_url }}" target="_blank" rel="noopener">OpenAI deprecations page</a>
</p>
{% if msg %}<div class="msg">{{ msg }}</div>{% endif %}

<h3>Open problems</h3>
{% if open_problems %}
  <table>
    <tr><th style="width:170px">Since</th><th>Problem</th><th style="width:120px">Alerts sent</th></tr>
    {% for p in open_problems %}
    <tr style="background:#f8d7da">
      <td>{{ p.opened_at.strftime('%Y-%m-%d %H:%M') }}</td>
      <td><b>{{ p.detail or p.key }}</b></td>
      <td>{{ p.sent_count }}</td>
    </tr>
    {% endfor %}
  </table>
{% else %}
  <div class="msg success">None</div>
{% endif %}

<h3>In use</h3>
<table>
  <tr>
    <th style="width:110px">Use</th><th style="width:200px">Model</th><th style="width:330px">Retires</th>
    <th style="width:90px">24h calls</th><th style="width:90px">Success</th><th style="width:90px">Median</th><th>Last error (24h)</th>
  </tr>
  {% for r in rows %}
  <tr>
    <td>{{ r.use }}</td>
    <td><code>{{ r.model }}</code></td>
    <td{% if r.days_left is not none and r.days_left <= 60 %} style="background:#fff3cd"{% endif %}>
      {% if r.retires_on %}
        <b>{{ r.retires_on }}</b>
        {% if r.days_left < 0 %}(retired {{ -r.days_left }} days ago){% elif r.days_left == 0 %}(today){% else %}({{ r.days_left }} days){% endif %}
      {% elif r.deprecation_listed %}
        listed for deprecation, no date
      {% else %}
        <span style="color:#6c757d">not listed</span>
      {% endif %}
      <form class="inline" method="post" action="/admin/models/retirement" style="display:block;margin-top:6px">
        <input type="hidden" name="model_id" value="{{ r.model }}">
        <input type="date" name="retires_on" value="{{ r.retires_on or '' }}" style="padding:4px;font-size:13px">
        <input type="text" name="notes" value="{{ r.notes }}" placeholder="notes" maxlength="500" style="width:120px;padding:4px;font-size:13px;display:inline-block">
        <button type="submit">Save</button>
      </form>
    </td>
    <td>{{ r.calls_24h }}</td>
    <td{% if r.success_pct is not none and r.success_pct < 95 %} style="background:#f8d7da"{% endif %}>
      {% if r.success_pct is none %}&ndash;{% else %}{{ r.success_pct }}%{% endif %}
    </td>
    <td>{% if r.p50_ms is none %}&ndash;{% else %}{{ '%.1f'|format(r.p50_ms / 1000) }}s{% endif %}</td>
    <td class="text-cell" style="max-width:none;font-size:13px">{% if r.last_error %}{{ r.last_error }}{% else %}&ndash;{% endif %}</td>
  </tr>
  {% endfor %}
</table>
<p style="color:#6c757d;font-size:13px">
  Models are set in config.py (CHAT_MODEL, IMAGE_MODEL, ICON_IMAGE_MODEL). A date you save here is kept
  even if OpenAI's page later shows a different one.
</p>

<h3>Calls and failures &mdash; last 30 days</h3>
<div class="section"><canvas id="aiChart" height="70"></canvas></div>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.4/dist/chart.umd.min.js"></script>
<script>
  (function () {
    var chart = {{ chart|tojson }};
    var colors = ['#0a58ca', '#198754', '#6f42c1', '#fd7e14', '#20c997', '#6c757d'];
    var failures = chart.labels.map(function () { return 0; });
    var datasets = chart.series.map(function (s, i) {
      s.failures.forEach(function (n, d) { failures[d] += n; });
      return { label: s.use, data: s.calls, borderColor: colors[i % colors.length],
               backgroundColor: 'transparent', tension: 0.25, pointRadius: 2 };
    });
    datasets.push({ type: 'bar', label: 'failures (all uses)', data: failures,
                    backgroundColor: 'rgba(220,53,69,0.6)', borderColor: '#dc3545' });
    new Chart(document.getElementById('aiChart'), {
      type: 'line',
      data: { labels: chart.labels, datasets: datasets },
      options: { scales: { y: { beginAtZero: true, ticks: { precision: 0 } } } }
    });
  })();
</script>

<h3>New models (last 30 days)</h3>
{% if new_models %}
  <form class="inline" method="post" action="/admin/models/ack-new"><button type="submit">Mark all seen</button></form>
  <table>
    <tr><th>Model</th><th style="width:200px">First seen</th></tr>
    {% for m in new_models %}
    <tr><td><code>{{ m.model_id }}</code></td><td>{{ m.first_seen_at.strftime('%Y-%m-%d') }}</td></tr>
    {% endfor %}
  </table>
{% else %}
  <p style="color:#6c757d">Nothing new.</p>
{% endif %}

<h3>Recent failures (last 50)</h3>
{% if failures %}
  <table>
    <tr><th style="width:150px">Time</th><th style="width:110px">Use</th><th style="width:200px">Model</th>
        <th style="width:130px">Kind</th><th style="width:80px">Attempts</th><th>Error</th></tr>
    {% for f in failures %}
    <tr>
      <td>{{ f.created_at.strftime('%m-%d %H:%M:%S') }}</td><td>{{ f.use }}</td><td><code>{{ f.model }}</code></td>
      <td>{{ f.error_type }}{% if f.error_code %}<br><small>{{ f.error_code }}</small>{% endif %}</td>
      <td>{{ f.attempts }}</td>
      <td class="text-cell" style="max-width:none;font-size:13px">{{ f.error_message }}</td>
    </tr>
    {% endfor %}
  </table>
{% else %}
  <p style="color:#6c757d">No failures recorded.</p>
{% endif %}
"""
