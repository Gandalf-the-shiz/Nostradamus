from datetime import date

import numpy as np
import pandas as pd
import pytest

from lab_replay import deflated_sharpe, folds, history, replay, run, variant_id


def test_fold_purge_embargo_and_no_lookahead():
    windows = folds(26, train=7, test=4, purge=1, embargo=2)
    train, test = windows[0]
    assert train.stop < test.start
    assert windows[1][1].start - test.stop == 2
    dates = pd.bdate_range("2022-01-01", periods=26)
    closes = pd.DataFrame({"A": 100 + np.arange(26), "B": 100 - np.arange(26)}, index=dates)
    opens = closes.copy()
    variant = {"strategy": "momentum", "lookback": 2, "top": 1}
    old = replay(opens, closes, variant, windows[:1], 6)
    closes.iloc[test.start:, 1] *= 10
    revised = replay(opens, closes, variant, windows[:1], 6)
    assert revised.iloc[0]["return"] == old.iloc[0]["return"]
    assert revised.iloc[1]["return"] != old.iloc[1]["return"]
    assert old.iloc[0]["return"] < opens.A.pct_change().iloc[test.start + 1]


def test_walkforward_does_not_train_on_first_test_open(monkeypatch):
    train, test = folds(34, train=20, test=4, purge=1, embargo=1)[0]
    assert train.stop == test.start - 1
    dates = pd.bdate_range("2022-01-01", periods=34)
    closes = pd.DataFrame({"A": 100 + np.arange(34) + 4 * np.sin(np.arange(34))}, index=dates)
    opens = closes.copy()
    fitted = []

    class Model:
        def fit(self, x, y):
            fitted.append((x.copy(), y.copy()))

        def predict_proba(self, x):
            return np.tile([0.2, 0.8], (len(x), 1))

    monkeypatch.setattr("lab_replay.make_pipeline", lambda *args: Model())
    variant = {"strategy": "direction", "lookback": 6, "top": 1}
    replay(opens, closes, variant, [(train, test)], 6)
    opens.iloc[test.start:, 0] *= 2
    replay(opens, closes, variant, [(train, test)], 6)
    assert len(fitted) == 2
    np.testing.assert_array_equal(fitted[0][0], fitted[1][0])
    np.testing.assert_array_equal(fitted[0][1], fitted[1][1])


def test_vault_is_excluded_from_research_and_attempt_precedes_read(tmp_path, monkeypatch):
    import lab_replay

    journal = tmp_path / "journal"
    end = pd.Timestamp.now(tz="UTC").normalize().tz_localize(None)
    dates = pd.bdate_range(end - pd.DateOffset(years=3), end)
    cutoff = (end - pd.DateOffset(years=2)).date().isoformat()
    reads = []
    variant = {"strategy": "buy_hold", "symbol": "SPY"}
    ident = variant_id(variant)
    config = {"symbols": ["SPY"], "variants": [variant], "train_sessions": 10, "test_sessions": 10,
              "purge_sessions": 1, "embargo_sessions": 1, "commission_bps": 1, "slippage_bps": 5,
              "min_net_sharpe": 0, "min_dsr": 0.95}

    def load(path, symbols, date_limit):
        reads.append(date_limit)
        if date_limit != cutoff:
            assert history(journal / "vault-attempts.jsonl")[0]["id"] == ident
        data = pd.DataFrame({"SPY": 100 + np.arange(len(dates))}, index=dates)
        data = data[data.index < pd.Timestamp(date_limit)]
        return data, data

    monkeypatch.setattr(lab_replay, "load_panels", load)
    research, = run(tmp_path, journal, config)
    assert date.fromisoformat(research["last"]) < date.fromisoformat(cutoff)
    out, = run(tmp_path, journal, config, ident)
    assert out["mode"] == "vault" and out["first"] >= cutoff
    with pytest.raises(ValueError, match="already used"):
        run(tmp_path, journal, config, ident)
    assert len(reads) == 2


def test_dsr_accounts_for_multiple_trials_and_handles_cash():
    returns = np.random.default_rng(8).normal(0.001, 0.02, 500)
    a, b, c = (deflated_sharpe(returns, trials) for trials in (1, 10, 100))
    assert 0 < c < b < a < 1
    assert deflated_sharpe(np.zeros(500), 10) is None
