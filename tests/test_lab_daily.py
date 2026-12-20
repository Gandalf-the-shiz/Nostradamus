import exchange_calendars as xcals
import numpy as np
import pandas as pd
import pytest

import generate_live_predictions as v3
from intelligence.research_reasoner import call_llm
from lab_daily import latest_completed_session, run, settle
from npu_llm import _gemini_complete


def test_v3_inference_keeps_latest_unlabeled_session():
    i = np.arange(100)
    price = 100 + i / 10 + 3 * np.sin(i / 4)
    rows = pd.DataFrame({"date": pd.bdate_range("2024-01-01", periods=len(i)), "open": price - 0.1,
                         "high": price + 1, "low": price - 1, "close": price, "volume": 100000 + i * 100})
    make_features = v3._load_tpv3().build_features_for_ticker
    candles = rows.to_dict("records")
    labeled = make_features("A", "Other", candles)
    inference = make_features("A", "Other", candles, inference=True)
    assert labeled.date.iloc[-1] == rows.date.iloc[-2]
    assert inference.date.iloc[-1] == rows.date.iloc[-1]
    assert "y_ret" not in inference


def test_settle_requires_the_exact_next_exchange_session_and_pays_two_fees():
    calendar = xcals.get_calendar("XNYS")
    assert latest_completed_session(calendar, pd.Timestamp("2024-11-29T16:00Z")) == "2024-11-27"
    assert latest_completed_session(calendar, pd.Timestamp("2024-11-29T18:01Z")) == "2024-11-29"
    signal = {"session": "2024-11-27", "cost_bps": 6, "picks": {"agent": ["SPY"], "cash": []}}
    later = pd.DataFrame([{"symbol": "SPY", "date": "2024-12-02", "open": 1, "close": 1000}])
    with pytest.raises(ValueError, match="Missing exact next-session"):
        settle(signal, later, calendar, {})
    rows = pd.concat([later, pd.DataFrame([{"symbol": "SPY", "date": "2024-11-29", "open": 100, "close": 101}])])
    book = settle(signal, rows, calendar, {})
    assert book["execution_session"] == "2024-11-29"
    assert book["agents"]["agent"]["equity"] == pytest.approx(20 * 1.01 * 0.9994 ** 2)
    assert book["agents"]["cash"]["equity"] == 20


def test_daily_refuses_signal_after_next_session_open(tmp_path):
    with pytest.raises(ValueError, match="publish a late signal"):
        run(tmp_path, tmp_path / "ledger", {}, pd.Timestamp("2024-12-02T15:00Z"))
    assert not (tmp_path / "ledger").exists()


def test_hosted_llm_never_reads_keys_without_opt_in(monkeypatch):
    monkeypatch.delenv("TD_ENABLE_HOSTED_LLM", raising=False)
    monkeypatch.setenv("RESEARCH_LLM_ENABLED", "1")
    monkeypatch.setattr("npu_llm._google_api_key", lambda: pytest.fail("read credential"))
    monkeypatch.setattr("intelligence.research_reasoner._load_env", lambda: pytest.fail("read credentials"))
    assert _gemini_complete("test", {}, [], 10) is None
    assert call_llm({}) == (None, "disabled")
