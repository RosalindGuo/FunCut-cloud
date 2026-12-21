"""Boundaries from the final 2026-12-02 plan; no provider calls."""
import json
import math
import re

import pytest

from app import credits, main


@pytest.mark.parametrize("mode,input_seconds,target,asr,expected", [
    ("plot", 600, 60, False, 10),
    ("plot", 600, 60.001, False, 10),
    ("plot", 600, 120, False, 10),
    ("plot", 600, 120.001, False, 15),
    ("plot", 600.001, 60, True, 15),
    ("plot", 1200, 60, True, 15),
    ("plot", 1200.001, 120.001, True, 25),
    ("narration", 600, 60, True, 10),
    ("narration", 600, 60.001, True, 10),
    ("narration", 600.001, 120, False, 15),
    ("narration", 1200.001, 120.001, True, 25),
    ("narration", 600, 180, False, 15),
    ("narration", 600, 180.001, False, 20),
    ("beat", 300, 60, False, 3),
    ("beat", 300.001, 60, False, 3),
    ("beat", 600, 60, False, 3),
    ("beat", 600.001, 60, False, 5),
    ("beat", 1200.001, 60, False, 10),
    ("beat", 300, 60.001, False, 8),
    ("beat", 600, 120, False, 8),
    ("beat", 300, 60, True, 8),
    ("beat", 600, 60, True, 8),
    ("beat", 600.001, 60, True, 15),
    ("beat", 1200, 120, True, 20),
    ("beat", 1200.001, 120.001, True, 35),
    ("concat", 300, 600, False, 3),
    ("concat", 300.001, 600, False, 3),
    ("concat", 600, 600, True, 3),
    ("concat", 600.001, 600, True, 5),
    ("concat", 1200, 600, False, 5),
    ("concat", 1200.001, 600, False, 10),
])
def test_final_plan_boundaries(mode, input_seconds, target, asr, expected):
    preview = credits.pricing_preview({"mode": mode, "input_duration_seconds": input_seconds,
        "target_duration": target, "enable_asr": asr})
    assert preview["amount"] == expected
    assert sum(row["amount"] for row in preview["breakdown"]) == expected
    assert all(isinstance(row["amount"], int) and row["amount"] > 0 and row["detail"] for row in preview["breakdown"])
    assert preview["pricing_version"] == "2026-12-02"


@pytest.mark.parametrize("mode", ["plot", "narration", "beat", "concat"])
def test_vocals_have_no_unconfirmed_surcharge(mode):
    base = {"mode": mode, "target_duration": 60, "input_duration_seconds": 600}
    original = credits.pricing_preview(base)
    enhanced = credits.pricing_preview({**base, "source_audio": "vocals", "keep_vocals": True})
    assert enhanced["amount"] == original["amount"]
    assert enhanced["breakdown"] == original["breakdown"]
    assert "待确认" in enhanced["notes"][0]


@pytest.mark.parametrize("mode", ["plot", "narration", "beat", "concat"])
def test_safety_is_opt_in_fixed_per_job_and_itemized(mode):
    options = {"mode": mode, "target_duration": 180, "input_duration_seconds": 1201, "enable_asr": True}
    original = dict(options)
    omitted = credits.pricing_preview(options)
    disabled = credits.pricing_preview({**options, "enable_safety_audit": False})
    enabled = credits.pricing_preview({**options, "enable_safety_audit": True})
    assert options == original
    assert disabled == omitted
    assert enabled["amount"] == omitted["amount"] + 3
    assert [row for row in enabled["breakdown"] if row["label"] == "内容安全审核"] == [
        {"label": "内容安全审核", "amount": 3, "detail": "本次任务开启内容安全审核，加3积分"}]
    assert enabled["breakdown"][:-1] == omitted["breakdown"]


@pytest.mark.parametrize("field", ["target_duration", "input_duration_seconds"])
@pytest.mark.parametrize("value", [-1, math.nan, math.inf])
def test_invalid_duration_cannot_generate_a_quote(field, value):
    with pytest.raises(ValueError):
        credits.pricing_preview({field: value})


def test_frontend_receives_exact_server_rules():
    response = main.index()
    markup = response.body.decode()
    match = re.search(r'<script type="application/json" id="pricing-config">(.*?)</script>', markup)
    assert match
    rules = json.loads(match.group(1))
    assert rules == credits.pricing_rules_payload()
    assert rules == {
        "version": "2026-12-02", "short_input_seconds": 600, "included_input_seconds": 600,
        "input_extra_block_seconds": 600, "input_extra_credits": 5, "included_output_seconds": 60,
        "output_extra_block_seconds": 60, "output_extra_credits": 5, "plot_base_credits": 10,
        "plot_included_output_seconds": 120, "narration_base_credits": 10,
        "narration_included_output_seconds": 120, "narration_minute_credits": 5,
        "light_base_credits": 3, "light_short_input_seconds": 600, "light_included_input_seconds": 1200,
        "light_short_credits": 3, "light_standard_credits": 5,
        "beat_asr_block_seconds": 600, "beat_asr_credits": 5, "safety_audit_credits": 3,
        "vocals_pricing_enabled": False,
    }
    assert markup.index('id="pricing-config"') < markup.index("</head>")


def test_workspace_badge_matches_environment(monkeypatch):
    monkeypatch.setattr(main.settings, "port", 8001)
    monkeypatch.setenv("FUNCUT_LOCAL_PHONE_TEST", "1")
    monkeypatch.setattr(main.app.state, "local_phone_test", False, raising=False)
    assert '<span class="version-pill">Beta</span>' in main.index().body.decode()
    monkeypatch.setattr(main.app.state, "local_phone_test", True)
    assert '<span class="version-pill">本地测试环境</span>' in main.index().body.decode()


def test_plans_stay_unchanged():
    plans = credits.plans_payload()
    assert [(p["price_yuan"], p["credits"]) for p in plans["memberships"]] == [(9.9, 150), (29.9, 360), (69.9, 880)]
    assert [(p["price_yuan"], p["credits"]) for p in plans["topups"]] == [(5.9, 59), (29.9, 299), (59.9, 599), (99.9, 999)]
