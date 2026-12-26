"""Rule search: frozen registry, no look-ahead, profit arithmetic, correction for luck."""
import sys
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("pandas")
pytest.importorskip("scipy")
pytest.importorskip("numba")
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "optional-skills/finance/call-scorer/scripts"))
from callscorer import rules as R  # noqa: E402


def fake(days=260, seed=0):
    rng = np.random.default_rng(seed)
    n = days * 288
    t = np.datetime64("2021-01-01", "ms").astype(np.int64) + np.arange(n) * R.M5
    c = 30000 * np.cumprod(1 + rng.normal(0, .002, n))
    o = np.append(30000, c[:-1])
    w = np.abs(rng.normal(0, .001, (2, n)))
    ft = t[::96] + 4
    return dict(t=t, o=o, c=c, h=np.maximum(o, c) * (1 + w[0]), l=np.minimum(o, c) * (1 - w[1]),
                v=rng.lognormal(3, 1, n), px=o, ft=ft, fr=rng.normal(1e-4, 2e-4, len(ft)), charge=True)


def one_per_signal():
    seen = {}
    for i, r in enumerate(R.registry()):
        if r[0] in ("1h", "1d"):
            seen.setdefault((r[0], r[2], R.FILTERS[i % 4]), (*r[:4], "both" if r[1] != "time" else r[4], R.FILTERS[i % 4]))
    return list(seen.values())


def test_registry_is_frozen_and_unique():
    reg = R.registry()
    assert R.registry_sha(reg) == R.REGISTRY_SHA256
    assert len({R.rid(r) for r in reg}) == len(reg) >= 10_000


def test_positions_do_not_change_when_the_future_is_removed():
    base = fake()
    full = R.Panel(base)
    part = R.Panel(R.cut(base, int(base["t"][0]) + 230 * R.DAY + 7 * R.M5))
    traded = 0
    for r in one_per_signal():
        a, b = full.positions(r), part.positions(r)
        assert len(b) < len(a)
        assert np.array_equal(a[:len(b)], b), r
        traded += b.any()
    assert traded > 20
    # The check has teeth: a rule that peeks one bar ahead is caught.
    peek = lambda p: np.sign(np.append(np.diff(p.tf("1h").c), 0)).astype(np.int8)
    r = ("1h", "x", "peek", (), "both", "none")
    a, b = full.positions(r, peek(full)), part.positions(r, peek(part))
    assert not np.array_equal(a[:len(b)], b)


def test_profit_turnover_and_funding_match_a_slow_loop():
    base = fake(40)
    p = R.Panel(base)
    r = ("4h", "trend", "sma_cross", (5, 20), "both", "none")
    P, U, E = p.evaluate([r])
    b = p.tf("4h")
    m = [np.nan if i < 19 else 0 for i in range(len(b.c))]
    for i in range(19, len(b.c)):
        m[i] = np.sign(np.log(b.c[i - 4:i + 1]).mean() - np.log(b.c[i - 19:i + 1]).mean())
    pnl = turn = prev = 0
    for i in range(1, len(b.c)):
        pos = 0 if np.isnan(m[i - 1]) else m[i - 1]
        turn += abs(pos - prev)
        prev = pos
        leave = base["px"][48 * (i + 1)] if i + 1 < len(b.c) else base["c"][-1]
        fund = base["fr"][(base["ft"] >= b.t[i]) & (base["ft"] < b.t[i] + 4 * 3_600_000)].sum()
        pnl += pos * (leave / base["px"][48 * i] - 1 - fund)
    assert P.sum() == pytest.approx(pnl)
    assert U.sum() == turn > 0


def test_romano_wolf_controls_luck_and_finds_an_edge():
    T, K, hits = 400, 60, 0
    for s in range(60):
        rng = np.random.default_rng(s)
        X = rng.standard_normal((T, K)) + rng.standard_normal((T, 1))  # rules move together
        W = R.stationary_weights(T, 300, 5, rng)
        hits += R.romano_wolf(X, W)[1].min() <= .05
    assert hits <= 9  # 5% nominal; 10 or more has probability below 0.1%
    X[:, 7] += .5
    adj = R.romano_wolf(X, W)[1]
    assert adj[7] <= .05 and (np.delete(adj, 7) <= .05).sum() <= 2


def test_noise_prices_have_no_edge_and_planted_ones_do():
    base = fake(700)
    r = R.PLANTS["hour"]
    m = lambda size: R.Panel(R.noise_base(base, np.random.default_rng(1), "hour", size)).evaluate([r])[0][0]
    assert abs(R.tstat(m(0)[:, None])[0]) < 4
    assert m(.01).mean() - m(0).mean() == pytest.approx(.01, rel=.05)
    b = R.noise_base(base, np.random.default_rng(1))
    assert (b["h"] >= np.maximum(b["o"], b["c"]) - 1e-6).all() and (b["l"] <= np.minimum(b["o"], b["c"]) + 1e-6).all()


def test_random_entries_keep_the_trades_and_benchmark_a_perfect_timer():
    ret = np.random.default_rng(0).normal(0, .01, 5000)
    pos = np.zeros(5000, np.int8)
    pos[1000:1010], pos[3000:3005] = 1, -1
    own, draws = R.random_entries(pos, np.full(5000, .01))
    assert own == pytest.approx(.05) and np.allclose(draws, .05)
    own, draws = R.random_entries(np.sign(ret).astype(np.int8), ret)
    assert own > draws.max()


def test_sealed_prices_are_refused():
    from callscorer import prices
    with pytest.raises(prices.SealedError):
        prices.fetch_klines("BTCUSDT", "2026-12")
