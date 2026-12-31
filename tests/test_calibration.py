"""SYN-12 method checks independent of the original walk-forward registry."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal, localcontext
from fractions import Fraction
from itertools import product

import pytest

from trading.data.synthetic import TICK, generate_session
from trading.simulation import calibration as cal
from trading.simulation.multisession import Plan, _day


def test_exact_tail_against_exhaustive_sequences():
    probability = Fraction(2, 3)
    for k in range(7):
        hits = sum(sum(x != 0 for x in path) >= k for path in product(range(3), repeat=5))
        assert cal._tail(5, k, probability) == Fraction(hits, 3**5)
    level = Fraction(1, 20)
    assert cal._critical(100, level) == 59
    assert cal._tail(100, 59, Fraction(1, 2)) <= level < cal._tail(100, 58, Fraction(1, 2))


def test_registration_change_fails_before_simulation(tmp_path, monkeypatch):
    path = tmp_path / "changed.json"
    path.write_bytes(cal.STUDY.read_bytes().replace(b"2000,", b"1000,"))
    monkeypatch.setattr(cal, "STUDY", path)
    with pytest.raises(ValueError, match="registration"):
        cal.run()


def test_all_price_pairs_and_zero_net():
    table = cal._net_table(range(20, 107), range(20, 108))
    # Each tick contributes 20 paise. All costs lie strictly between 119 and 120 ticks.
    for (a, b), net in table.items():
        assert (net > 0) == (a + b >= 120)
    assert cal._trial(42, 100, range(1), range(1), {(0, 0): Decimal(0)}) == 0


@pytest.mark.parametrize("alpha,beta", [(37, 82), (83, 37)])
def test_break_even_against_actual_paired_replay(tmp_path, alpha, beta):
    data = generate_session()
    start = data.sessions[-1].open_at
    shifts = {"syn:ALPHA": -alpha * TICK, "syn:BETA": beta * TICK}
    candles = []
    for c in data.candles:
        if start + timedelta(minutes=11) <= c.start_at < start + timedelta(minutes=20):
            shift = shifts[c.instrument_id]
            fields = {k: getattr(c, k) + shift for k in ("open", "high", "low", "close")}
            c = c.model_copy(update=fields)
        candles.append(c)
    plan = Plan(commit="e" * 40, sessions=2, seed=data.source.seed, fees="A")
    row = _day(tmp_path / "day", replace(data, candles=tuple(candles)), plan)
    metrics = row["metrics"]
    assert metrics["fills"] == 4 and metrics["episodes"] == 2
    assert metrics["gross"] == 4 * TICK * (alpha + beta)
    assert metrics["net"] == cal._net_table([alpha], [beta])[alpha, beta]


def test_registered_results_and_reproducibility():
    result = cal.run()
    with localcontext() as ctx:
        ctx.prec = 3
        assert cal.run() == result
    assert result["status"] == "CALIBRATED"
    assert result["trading_authorized"] is False and result["selection"] == "NONE"
    expected = {"null": ("1/2", 87, 0.0443130401), "planted": ("1423/2160", 1898, 0.9386094153)}
    assert result["worlds"].keys() == expected.keys()
    seeds = set()
    for name, (probability, count, reference) in expected.items():
        world = result["worlds"][name]
        assert world["daily_win_probability"] == probability
        assert world["exact_rejection_rate"] == reference
        wins = world["wins_by_trial"]
        assert len(wins) == 2000 and all(0 <= v <= 100 for v in wins)
        assert sum(v >= 59 for v in wins) == world["rejections"] == count
        assert world["observed_rate"] == count / 2000
        low, high = world["wilson_95"]
        assert low < count / 2000 < high
        seeds.update(range(world["first_seed"], world["first_seed"] + len(wins)))
    assert len(seeds) == 4000


def test_review_keeps_every_trial(monkeypatch):
    monkeypatch.setattr(cal, "_trial", lambda *args: 100)
    result = cal.run()
    assert result["status"] == "REVIEW"
    for world in result["worlds"].values():
        assert world["wins_by_trial"] == [100] * 2000
        assert not world["within_four_standard_errors"]
