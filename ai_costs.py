"""AI cost tracking: one row per billed OpenAI call, and the /admin/costs data.

Standalone like ai_monitor.py: this module never imports `app`.

Rule: recording a cost must never change the outcome of the call it records.
Anything that goes wrong here is logged and swallowed.

Rows are kept forever (ai_call_log is pruned after 90 days, this is not).
They hold token counts and ids only, never dream text.
"""

import logging
from datetime import datetime, timedelta, timezone

import requests
import sqlalchemy as sa

# USD per 1M tokens, Standard tier, prompts under 272K.
# developers.openai.com/api/docs/pricing, read 2026-12-19.
# cost_usd is fixed when a row is written, so editing these does not rewrite history.
TEXT_PRICES = {
    #                 input, cached, cache_write, output
    "gpt-6-luna":    (0.10, 0.01, 0.125, 0.50),
    "gpt-6.1-terra": (1.00, 0.05, 1.25, 5.00),
    "gpt-6-sol":     (2.00, 0.20, 2.50, 10.00),
    "gpt-6.1-sol":   (2.00, 0.10, 2.50, 10.00),
    "gpt-6.2-sol":   (2.00, 0.10, 2.50, 10.00),
    "gpt-6-astra":   (10.00, 1.00, 12.50, 50.00),
    "gpt-6.2-astra": (8.00, 0.40, 10.00, 40.00),
    "gpt-6.3-astra": (8.00, 0.40, 10.00, 40.00),
    "gpt-4o":        (2.50, 1.25, 2.50, 10.00),
}
IMAGE_PRICES = {
    #                          text_in, image_in, output
    "gpt-image-2.6-flare":    (5.00, 8.00, 30.00),
    "gpt-image-2.6-sunburst": (5.00, 8.00, 30.00),
}

COSTS_URL = "https://api.openai.com/v1/organization/costs"


def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def define_table(metadata):
    return sa.Table(
        "ai_usage", metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("purpose", sa.String(32), nullable=False),
        sa.Column("model", sa.String(128), nullable=False),
        sa.Column("reasoning_effort", sa.String(16), nullable=True),
        # no foreign keys: the money was spent even if the dream or user is deleted
        sa.Column("user_id", sa.Integer, nullable=True),
        sa.Column("dream_id", sa.Integer, nullable=True),
        sa.Column("input_tokens", sa.Integer, nullable=False, server_default="0"),
        sa.Column("cached_tokens", sa.Integer, nullable=False, server_default="0"),
        sa.Column("cache_write_tokens", sa.Integer, nullable=False, server_default="0"),
        sa.Column("image_input_tokens", sa.Integer, nullable=False, server_default="0"),
        sa.Column("output_tokens", sa.Integer, nullable=False, server_default="0"),
        sa.Column("reasoning_tokens", sa.Integer, nullable=False, server_default="0"),
        sa.Column("cost_usd", sa.Float(53), nullable=True),   # NULL: model not in the price list
        sa.Index("ix_ai_usage_created", "created_at"),
        sa.Index("ix_ai_usage_dream", "dream_id"),
    )


# ----------------------------------------------------------------------------
# Pure logic
# ----------------------------------------------------------------------------

def read_usage(model, response):
    """(token columns, cost_usd or None) from a chat or image response,
    or None if the response carries no usage."""
    usage = getattr(response, "usage", None)
    if usage is None:
        return None
    u = usage if isinstance(usage, dict) else usage.model_dump()
    tok = dict(input_tokens=0, cached_tokens=0, cache_write_tokens=0,
               image_input_tokens=0, output_tokens=0, reasoning_tokens=0)

    if "prompt_tokens" in u:                                   # chat completion
        pd = u.get("prompt_tokens_details") or {}
        cd = u.get("completion_tokens_details") or {}
        tok.update(input_tokens=u.get("prompt_tokens") or 0,   # includes cached and written
                   cached_tokens=pd.get("cached_tokens") or 0,
                   cache_write_tokens=pd.get("cache_write_tokens") or 0,
                   output_tokens=u.get("completion_tokens") or 0,  # includes reasoning
                   reasoning_tokens=cd.get("reasoning_tokens") or 0)
        price = TEXT_PRICES.get(model)
        if not price:
            return tok, None
        inp, cached, write, out = price
        plain = tok["input_tokens"] - tok["cached_tokens"] - tok["cache_write_tokens"]
        cost = (plain * inp + tok["cached_tokens"] * cached
                + tok["cache_write_tokens"] * write + tok["output_tokens"] * out) / 1e6
        return tok, cost

    d = u.get("input_tokens_details") or {}                    # image generation
    tok.update(input_tokens=d.get("text_tokens") or 0,
               image_input_tokens=d.get("image_tokens") or 0,
               output_tokens=u.get("output_tokens") or 0)
    price = IMAGE_PRICES.get(model)
    if not price:
        return tok, None
    text_in, image_in, out = price
    cost = (tok["input_tokens"] * text_in + tok["image_input_tokens"] * image_in
            + tok["output_tokens"] * out) / 1e6
    return tok, cost


def openai_billed(admin_key, start, end, get=requests.get):
    """Total USD OpenAI billed the organization for whole UTC days in [start, end)."""
    params = {"start_time": int(start.replace(tzinfo=timezone.utc).timestamp()),
              "end_time": int(end.replace(tzinfo=timezone.utc).timestamp()),
              "limit": 180}
    total = 0.0
    while True:
        r = get(COSTS_URL, params=params, timeout=10,
                headers={"Authorization": f"Bearer {admin_key}"})
        r.raise_for_status()
        body = r.json()
        for bucket in body.get("data", []):
            for res in bucket.get("results", []):
                total += float((res.get("amount") or {}).get("value") or 0)
        if not body.get("has_more"):
            return total
        params["page"] = body["next_page"]


# ----------------------------------------------------------------------------
# Ledger
# ----------------------------------------------------------------------------

class Ledger:
    def __init__(self, get_engine, table, now=_utcnow, log=None):
        self.get_engine = get_engine
        self.t = table
        self.now = now
        self.log = log or logging.getLogger("dreamr")

    def record(self, purpose, model, response, *, effort=None, user_id=None, dream_id=None):
        """Store the usage of one successful call. Never raises."""
        try:
            got = read_usage(model, response)
            if got is None:
                return
            tok, cost = got
            with self.get_engine().begin() as c:
                c.execute(self.t.insert().values(
                    created_at=self.now(), purpose=purpose, model=model,
                    reasoning_effort=effort or None, user_id=user_id, dream_id=dream_id,
                    cost_usd=cost, **tok))
        except Exception:
            try:
                self.log.exception("[ai_costs] failed to record %s usage for %s", purpose, model)
            except Exception:
                pass

    def page_data(self, days=30, is_pro=None, admin_key=None, get=requests.get):
        t = self.t
        now = self.now()
        today = datetime(now.year, now.month, now.day)
        first = today - timedelta(days=days - 1)
        with self.get_engine().connect() as c:
            rows = c.execute(sa.select(t).where(t.c.created_at >= first)
                             .order_by(t.c.id)).mappings().all()
            started = c.execute(sa.select(sa.func.min(t.c.created_at))).scalar()

        def cost(r):
            return r["cost_usd"] or 0.0

        total = sum(map(cost, rows))
        dreams, users, groups = {}, {}, {}
        labels = [first + timedelta(days=i) for i in range(days)]
        series = {}
        for r in rows:
            series.setdefault(r["purpose"], [0.0] * days)
            i = (r["created_at"] - first).days
            if 0 <= i < days:
                series[r["purpose"]][i] += cost(r)

            g = groups.setdefault((r["purpose"], r["model"], r["reasoning_effort"] or ""),
                                  dict(calls=0, cost=0.0, output=0, reasoning=0))
            g["calls"] += 1
            g["cost"] += cost(r)
            g["output"] += r["output_tokens"]
            g["reasoning"] += r["reasoning_tokens"]

            if r["user_id"] is not None:
                u = users.setdefault(r["user_id"], dict(cost=0.0, dreams=set()))
                u["cost"] += cost(r)
                if r["dream_id"] is not None:
                    u["dreams"].add(r["dream_id"])

            if r["dream_id"] is not None:
                d = dreams.setdefault(r["dream_id"], dict(
                    id=r["dream_id"], user_id=r["user_id"], at=r["created_at"], cost=0.0, steps=[]))
                d["cost"] += cost(r)
                d["steps"].append(dict(purpose=r["purpose"], model=r["model"], cost=r["cost_usd"]))

        top = sorted(users.items(), key=lambda kv: -kv[1]["cost"])[:10]

        # Compare with OpenAI's bill over whole days only, starting the day
        # after logging began so a half-logged first day does not look like a gap.
        bill = None
        if admin_key and started:
            since = max(first, datetime(started.year, started.month, started.day) + timedelta(days=1))
            if since < today:
                logged = sum(cost(r) for r in rows if since <= r["created_at"] < today)
                try:
                    billed = openai_billed(admin_key, since, today, get=get)
                    bill = dict(since=since, billed=billed, logged=logged, gap=billed - logged)
                except Exception as e:
                    # no exception text: it can carry request details
                    self.log.warning("[ai_costs] could not read OpenAI costs: %s", type(e).__name__)
                    bill = dict(error=type(e).__name__)

        return {
            "days": days,
            "started": started,
            "total": total,
            "month_total": self._since(datetime(now.year, now.month, 1)),
            "dream_count": len(dreams),
            "per_dream": sum(d["cost"] for d in dreams.values()) / len(dreams) if dreams else None,
            "user_count": len(users),
            "per_user": sum(u["cost"] for u in users.values()) / len(users) if users else None,
            "unpriced": sorted({r["model"] for r in rows if r["cost_usd"] is None}),
            "bill": bill,
            "chart": {"labels": [d.strftime("%m-%d") for d in labels],
                      "series": [{"label": k, "data": [round(v, 6) for v in s]}
                                 for k, s in sorted(series.items())]},
            "groups": sorted(
                (dict(purpose=k[0], model=k[1], effort=k[2], calls=g["calls"], cost=g["cost"],
                      avg=g["cost"] / g["calls"], output=g["output"] // g["calls"],
                      reasoning=g["reasoning"] // g["calls"])
                 for k, g in groups.items()), key=lambda g: -g["cost"]),
            "top_users": [dict(user_id=uid, cost=u["cost"], dreams=len(u["dreams"]),
                               pro=bool(is_pro(uid)) if is_pro else None) for uid, u in top],
            "recent": sorted(dreams.values(), key=lambda d: d["at"], reverse=True)[:25],
        }

    def _since(self, start):
        with self.get_engine().connect() as c:
            return c.execute(sa.select(sa.func.coalesce(sa.func.sum(self.t.c.cost_usd), 0.0))
                             .where(self.t.c.created_at >= start)).scalar()


# ----------------------------------------------------------------------------
# /admin/costs page body, rendered by app.py inside the admin shell
# ----------------------------------------------------------------------------

ADMIN_PAGE_TEMPLATE = """
<h2>AI Costs</h2>
<p style="color:#6c757d;font-size:14px">
  {% if started %}Logging since {{ started.strftime('%Y-%m-%d') }}. {% else %}Nothing logged yet. {% endif %}
  OpenAI only, estimated from token counts. Days are UTC.
  &middot; Show: {% for n in (7, 30, 90) %}{% if n == days %}<b>{{ n }} days</b>{% else %}<a href="?days={{ n }}">{{ n }} days</a>{% endif %} {% endfor %}
</p>
{% if unpriced %}<div class="msg error">No price for {{ unpriced|join(', ') }}. Those calls count as $0 until added to ai_costs.py.</div>{% endif %}

<div style="display:flex;gap:16px;flex-wrap:wrap">
  <div class="section"><div>This month</div><h2>${{ '%.2f'|format(month_total) }}</h2></div>
  <div class="section"><div>Last {{ days }} days</div><h2>${{ '%.2f'|format(total) }}</h2></div>
  <div class="section"><div>Average per dream ({{ dream_count }})</div><h2>{% if per_dream is none %}&ndash;{% else %}${{ '%.4f'|format(per_dream) }}{% endif %}</h2></div>
  <div class="section"><div>Average per active user ({{ user_count }})</div><h2>{% if per_user is none %}&ndash;{% else %}${{ '%.4f'|format(per_user) }}{% endif %}</h2></div>
  <div class="section"><div>OpenAI bill minus this page</div>
    {% if bill and bill.error is not defined %}
      <h2>${{ '%.2f'|format(bill.gap) }}</h2>
      <small>billed ${{ '%.2f'|format(bill.billed) }}, logged ${{ '%.2f'|format(bill.logged) }}, since {{ bill.since.strftime('%m-%d') }}</small>
    {% elif bill %}
      <h2>&ndash;</h2><small>could not read costs ({{ bill.error }})</small>
    {% else %}
      <h2>&ndash;</h2><small>needs OPENAI_ADMIN_KEY and one full day of data</small>
    {% endif %}
  </div>
</div>

<h3>Daily spend by step (USD)</h3>
<div class="section"><canvas id="costChart" height="70"></canvas></div>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.4/dist/chart.umd.min.js"></script>
<script>
  (function () {
    var chart = {{ chart|tojson }};
    var colors = ['#0a58ca', '#198754', '#6f42c1', '#fd7e14', '#20c997', '#6c757d'];
    chart.series.forEach(function (s, i) { s.backgroundColor = colors[i % colors.length]; });
    new Chart(document.getElementById('costChart'), {
      type: 'bar',
      data: { labels: chart.labels, datasets: chart.series },
      options: { scales: { x: { stacked: true }, y: { stacked: true, beginAtZero: true } } }
    });
  })();
</script>

<h3>By step, model and effort</h3>
<table>
  <tr><th>Step</th><th>Model</th><th>Effort</th><th>Calls</th><th>Total</th><th>Average per call</th><th>Avg output tokens</th><th>Avg reasoning tokens</th></tr>
  {% for g in groups %}
  <tr><td>{{ g.purpose }}</td><td><code>{{ g.model }}</code></td><td>{{ g.effort or '-' }}</td><td>{{ g.calls }}</td>
      <td>${{ '%.4f'|format(g.cost) }}</td><td>${{ '%.5f'|format(g.avg) }}</td><td>{{ g.output }}</td><td>{{ g.reasoning }}</td></tr>
  {% endfor %}
</table>

<h3>Most expensive users</h3>
<table>
  <tr><th>User</th><th>Plan now</th><th>Dreams</th><th>Cost</th></tr>
  {% for u in top_users %}
  <tr><td>{{ u.user_id }}</td><td>{% if u.pro is none %}-{% elif u.pro %}Pro{% else %}Free{% endif %}</td>
      <td>{{ u.dreams }}</td><td>${{ '%.4f'|format(u.cost) }}</td></tr>
  {% endfor %}
</table>

<h3>Recent dreams (last 25)</h3>
<table>
  <tr><th style="width:150px">First call</th><th style="width:90px">Dream</th><th style="width:80px">User</th><th style="width:100px">Cost</th><th>Steps</th></tr>
  {% for d in recent %}
  <tr><td>{{ d.at.strftime('%m-%d %H:%M') }}</td><td>{{ d.id }}</td><td>{{ d.user_id }}</td><td>${{ '%.4f'|format(d.cost) }}</td>
      <td>{% for s in d.steps %}{{ s.purpose }} ({{ s.model }}) {% if s.cost is none %}?{% else %}${{ '%.4f'|format(s.cost) }}{% endif %}{% if not loop.last %} &middot; {% endif %}{% endfor %}</td></tr>
  {% endfor %}
</table>
"""
