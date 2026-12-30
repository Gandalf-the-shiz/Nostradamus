import numpy as np
import pandas as pd
import pytest

from lab_darwin_models import Genome, Panel, simulate
from lab_replay import folds


@pytest.mark.parametrize("test_sessions, expected", [(2, [4, 5, 7]), (3, [4, 5, 6])])
def test_darwin_scores_last_session_when_it_is_in_a_test_fold(test_sessions, expected):
    opens = pd.DataFrame({"SPY": np.full(8, 100.0)}, index=pd.bdate_range("2025-01-02", periods=8))
    closes = opens + 1
    panel = Panel(opens, closes, opens, np.zeros(opens.shape), np.zeros(opens.shape))
    cfg = {"train_sessions": 2, "purge_sessions": 1, "test_sessions": test_sessions, "embargo_sessions": 1,
           "commission_bps": 0, "slippage_bps": 0}

    book = simulate(panel, Genome("spy_daily"), cfg)

    assert list(book.index) == list(opens.index[expected])
    assert book["return"].tolist() == pytest.approx([0.01] * len(expected))
    assert all(test.stop < len(opens) for _, test in folds(len(opens), 2, test_sessions, 1, 1))
