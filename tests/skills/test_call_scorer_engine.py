"""Replay rules and verdict statistics of the call-scorer skill. No network, made-up prices."""
import sys
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
pd = pytest.importorskip("pandas")
pytest.importorskip("scipy")
sys.path.insert(0, str(Path(__file__).parents[2] / "optional-skills/finance/call-scorer/scripts"))
from callscorer import prices, stats  # noqa: E402
from callscorer.engine import Call, Costs, Market, MIN, replay  # noqa: E402

FREE = Costs(fee=0, slippage=0, delay_s=0, funding=False)


def market(rows, funding=None):
    d = pd.DataFrame(rows, columns=["open", "high", "low", "close"], dtype=float)
    d.index = np.arange(len(d)) * MIN
    f = None if funding is None else pd.DataFrame(funding, columns=["t", "rate"])
    return Market(d, f)


def flat(n, p=100.0):
    return [[p, p, p, p] for _ in range(n)]


def call(**k):
    return Call(**{"id": "a", "source": "s", "posted_at": 0, "side": 1, "max_hold_min": 5, "entry_valid_min": 5, **k})


def test_stop_wins_when_both_levels_fall_in_one_minute():
    r = replay(call(stop=95, targets=[105]), market([[100, 110, 90, 100]] + flat(9)), FREE)
    assert r["exits"][0][2] == "stop" and r["net"] == pytest.approx(-0.05)


def test_entry_waits_for_the_delay():
    m = market([[100, 100, 100, 100], [110, 110, 110, 110]] + flat(9, 110))
    assert replay(call(), m, Costs(fee=0, slippage=0, delay_s=30, funding=False))["entry_price"] == 110


def test_limit_needs_a_trade_through_it():
    touch = [[100, 100, 100, 100], [100, 100, 99, 100]] + flat(12)
    assert not replay(call(entry=99), market(touch), FREE)["ok"]
    touch[1][2] = 98.9
    assert replay(call(entry=99), market(touch), FREE)["entry_price"] == 99


def test_breakout_entry_waits_for_the_level_and_pays_slippage():
    m = market(flat(2) + [[100, 103, 100, 103]] + flat(12, 103))
    r = replay(call(entry=102, entry_type="stop"), m, Costs(fee=0, slippage=0.001, delay_s=0, funding=False))
    assert r["entry_ms"] == 2 * MIN and r["entry_price"] == pytest.approx(102 * 1.001)


def test_jumped_stop_fills_at_the_open():
    r = replay(call(stop=95), market(flat(1) + flat(9, 80)), FREE)
    assert r["net"] == pytest.approx(-0.20)


def test_call_that_does_not_fit_before_the_data_ends_is_not_scored_even_if_it_closed_early():
    r = replay(call(targets=[105], max_hold_min=20), market([[100, 110, 100, 105]] + flat(9)), FREE)
    assert not r["ok"]


def test_long_pays_and_short_receives_positive_funding():
    m = market(flat(20), [(3 * MIN, 0.001)])
    c = Costs(fee=0, slippage=0, delay_s=0, funding=True)
    assert replay(call(), m, c)["net"] == pytest.approx(-0.001)
    assert replay(call(side=-1), m, c)["net"] == pytest.approx(0.001)


@pytest.mark.parametrize("bad", [dict(max_hold_min=0), dict(side=0), dict(entry_type="x"), dict(targets=[float("nan")])])
def test_nonsense_is_refused(bad):
    with pytest.raises(ValueError):
        replay(call(**bad), market(flat(20)), FREE)


def test_missing_funding_is_an_error_not_zero():
    with pytest.raises(ValueError):
        replay(call(), market(flat(20)), Costs())


def test_sealed_months_cannot_be_fetched(monkeypatch):
    monkeypatch.setattr(prices, "_fetch", lambda k: pytest.fail("network used"))
    for m in ("2026-12", "2027-01"):
        with pytest.raises(prices.SealedError):
            prices.fetch_klines("BTCUSDT", m)


def test_no_verdict_from_a_few_overlapping_trades():
    day = 86_400_000
    x = np.r_[np.full(40, 0.01), np.full(40, 0.012)]
    _, lo, _, blocks = stats.block_interval(x, np.arange(80) * day // 4, 3 * day)
    assert blocks < stats.MIN_BLOCKS and np.isnan(lo)


def test_worthless_overlapping_trades_are_rarely_called_good():
    rng, good, runs = np.random.default_rng(1), 0, 60
    for _ in range(runs):
        p = 100 * np.exp(np.cumsum(rng.normal(0, 0.002, 120 * 24)))  # hourly, 120 days
        t = np.arange(0, len(p) - 73, 6)
        side = np.repeat(rng.choice([-1, 1], len(t) // 20 + 1), 20)[:len(t)]
        _, lo, _, _ = stats.block_interval(side * (p[t + 72] / p[t] - 1), t * 3_600_000, 72 * 3_600_000)
        good += lo > 0
    assert good / runs <= 0.08


def test_holding_is_compared_on_the_same_capital():
    rows = [dict(entry_ms=i * MIN, exit_ms=(i + 9) * MIN) for i in range(30)]
    assert stats.most_open(rows) == 10


def test_no_verdict_when_nearly_all_calls_came_in_one_burst():
    day = 86_400_000
    t = np.r_[np.full(80, 0), np.arange(1, 21)] * day
    x = np.random.default_rng(0).normal(-0.01, 0.01, 100)
    assert np.isnan(stats.block_interval(x, t, day // 24)[1])


def test_no_verdict_when_every_call_ended_the_same():
    assert np.isnan(stats.block_interval(np.full(40, -0.006), np.arange(40) * 86_400_000, 3_600_000)[1])


def test_a_hole_in_the_funding_data_is_an_error():
    m = market(flat(60 * 24), [(0, 0.0001), (16 * 60 * MIN, 0.0001)])
    with pytest.raises(ValueError):
        replay(call(), m, Costs())


def test_open_already_past_the_stop_is_too_late_even_if_slippage_hides_it():
    r = replay(call(stop=100.01), market(flat(20)), Costs(fee=0, slippage=0.001, delay_s=0, funding=False))
    assert not r["ok"]
