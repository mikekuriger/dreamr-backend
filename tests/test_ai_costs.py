"""Local tests for ai_costs.py. No app import, no MySQL, no network.

Run from the repo root:  pytest tests/test_ai_costs.py -q
"""
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import jinja2
import pytest
import sqlalchemy as sa

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import ai_costs  # noqa: E402


def chat(prompt=1000, completion=500, cached=0, written=0, reasoning=0):
    return SimpleNamespace(usage={
        "prompt_tokens": prompt, "completion_tokens": completion,
        "prompt_tokens_details": {"cached_tokens": cached, "cache_write_tokens": written},
        "completion_tokens_details": {"reasoning_tokens": reasoning}})


def image(text=300, output=1449):
    return SimpleNamespace(usage={
        "input_tokens": text, "output_tokens": output,
        "input_tokens_details": {"text_tokens": text, "image_tokens": 0}})


class Env:
    def __init__(self):
        self.engine = sa.create_engine("sqlite://")
        md = sa.MetaData()
        self.t = ai_costs.define_table(md)
        md.create_all(self.engine)
        self.t_now = datetime(2026, 12, 20, 12, 0)
        self.ledger = ai_costs.Ledger(lambda: self.engine, self.t, now=lambda: self.t_now)


@pytest.fixture
def env():
    return Env()


def test_chat_cost_prices_each_token_kind_once():
    tok, cost = ai_costs.read_usage("gpt-6.2-sol", chat(1000, 500, cached=200, written=100, reasoning=50))
    assert cost == pytest.approx((700 * 2 + 200 * 0.10 + 100 * 2.5 + 500 * 10) / 1e6)
    assert tok["reasoning_tokens"] == 50


def test_image_cost():
    _, cost = ai_costs.read_usage("gpt-image-2.6-flare", image())
    assert cost == pytest.approx((300 * 5 + 1449 * 30) / 1e6)


def test_unknown_model_is_stored_without_a_price(env):
    env.ledger.record("interpretation", "gpt-99", chat())
    data = env.ledger.page_data()
    assert data["unpriced"] == ["gpt-99"] and data["total"] == 0


def test_record_never_raises():
    def broken():
        raise RuntimeError("db down")
    md = sa.MetaData()
    ledger = ai_costs.Ledger(broken, ai_costs.define_table(md))
    ledger.record("image", "gpt-image-2.6-flare", image())
    ledger.record("image", "gpt-image-2.6-flare", object())   # no usage at all


def test_page_groups_by_dream_and_renders(env):
    env.ledger.record("interpretation", "gpt-6-luna", chat(), effort="none", user_id=7, dream_id=1)
    env.ledger.record("image", "gpt-image-2.6-flare", image(), user_id=7, dream_id=1)
    env.ledger.record("insights", "gpt-6-luna", chat(), user_id=8)
    data = env.ledger.page_data(is_pro=lambda uid: uid == 7)
    assert data["dream_count"] == 1 and data["user_count"] == 2
    assert data["per_dream"] == pytest.approx(data["recent"][0]["cost"])
    assert data["top_users"][0] == dict(user_id=7, cost=data["per_dream"], dreams=1, pro=True)
    assert data["month_total"] == pytest.approx(data["total"])
    tpl = jinja2.Environment(autoescape=True).from_string(ai_costs.ADMIN_PAGE_TEMPLATE)
    assert "gpt-image-2.6-flare" in tpl.render(**data)


def test_empty_page_renders(env):
    tpl = jinja2.Environment(autoescape=True).from_string(ai_costs.ADMIN_PAGE_TEMPLATE)
    assert "Nothing logged yet" in tpl.render(**env.ledger.page_data())


def test_bill_compares_whole_days_and_follows_pages(env):
    env.ledger.record("image", "gpt-image-2.6-flare", image())   # first day, half logged
    env.t_now += timedelta(days=1)
    env.ledger.record("image", "gpt-image-2.6-flare", image())
    env.t_now += timedelta(days=1)
    pages = [{"data": [{"results": [{"amount": {"value": "0.10"}}]}], "has_more": True, "next_page": "p2"},
             {"data": [{"results": [{"amount": {"value": 0.05}}]}], "has_more": False}]
    calls = []

    def get(url, params, headers, timeout):
        calls.append(dict(params))
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: pages[len(calls) - 1])

    bill = env.ledger.page_data(admin_key="k", get=get)["bill"]
    assert bill["since"] == datetime(2026, 12, 21)
    assert bill["billed"] == pytest.approx(0.15)
    assert bill["logged"] == pytest.approx((300 * 5 + 1449 * 30) / 1e6)
    assert calls[1]["page"] == "p2"
