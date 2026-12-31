"""SYN-12. Offline calibration on independent fictional fixed-fill days."""

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
from math import comb, sqrt
from pathlib import Path
from random import Random

from trading.data.synthetic import TICK

from .accounting import Schedule, exact
from .multisession import fee_sensitivity

REGISTRATION = "123501a34044187f843cb9723274baae2598bbe8"
PIN = "67f0e0477bdf46b43c059bd250226a44437e91b03067d1e805df1cbad6441174"
STUDY = Path(__file__).resolve().parents[2] / "studies/syn12.json"


def _tail(n, wins, probability):
    """Exact P(X >= wins), with one common integer denominator."""
    a, b = probability.numerator, probability.denominator
    return Fraction(sum(comb(n, i) * a**i * (b - a) ** (n - i) for i in range(wins, n + 1)), b**n)


def _critical(n, level):
    null = Fraction(1, 2)
    return next(k for k in range(n + 2) if _tail(n, k, null) <= level)


def _wilson(count, total):
    z = 1.959963984540054
    p = count / total
    center = p + z**2 / (2 * total)
    radius = z * sqrt((p * (1 - p) + z**2 / (4 * total)) / total)
    scale = 1 + z**2 / total
    return [round((center - radius) / scale, 8), round((center + radius) / scale, 8)]


@exact
def _net_table(alpha, beta):
    """Price all possible exits once. Each day starts from the same four orders."""
    schedule = Schedule(
        start=date(2026, 1, 6),
        end=date(2026, 1, 7),
        known=datetime(2026, 1, 6, tzinfo=UTC),
        scenario="A",
    )
    entry = schedule.cost("SELL", Decimal(400)) + schedule.cost("BUY", Decimal(600))
    cover = {a: schedule.cost("BUY", 4 * (100 - TICK * a)) for a in alpha}
    sell = {b: schedule.cost("SELL", 4 * (150 + TICK * b)) for b in beta}
    return {
        (a, b): fee_sensitivity(
            4 * TICK * (a + b), entry + cover[a] + sell[b], Decimal(0), Decimal(1)
        )[1]
        for a in alpha
        for b in beta
    }


def _trial(seed, days, alpha, beta, table):
    rng = Random(seed)
    return sum(
        table[rng.randint(alpha.start, alpha.stop - 1), rng.randint(beta.start, beta.stop - 1)] > 0
        for _ in range(days)
    )


def _world(study, world, critical):
    shift = world["shift_ticks"]
    alpha, beta = (
        range(low + shift, high + shift + 1)
        for low, high in (study["alpha_ticks"], study["beta_ticks"])
    )
    table = _net_table(alpha, beta)
    probability = Fraction(sum(net > 0 for net in table.values()), len(table))
    n = study["days_per_trial"]
    trials = study["trials_per_world"]
    reference = _tail(n, critical, probability)
    wins = [_trial(world["first_seed"] + i, n, alpha, beta, table) for i in range(trials)]
    rejected = sum(w >= critical for w in wins)
    rate = Fraction(rejected, trials)
    variance = reference * (1 - reference) / trials
    return (
        dict(
            first_seed=world["first_seed"],
            daily_win_probability=str(probability),
            exact_rejection_rate=round(float(reference), 10),
            rejections=rejected,
            observed_rate=float(rate),
            wilson_95=_wilson(rejected, trials),
            within_four_standard_errors=(rate - reference) ** 2 <= 16 * variance,
            wins_by_trial=wins,
        ),
        probability,
        reference,
    )


def run():
    raw = STUDY.read_bytes()
    if sha256(raw).hexdigest() != PIN:
        raise ValueError("Changed SYN-12 registration")
    study = json.loads(raw)
    level = Fraction(study["test_level"])
    critical = _critical(study["days_per_trial"], level)
    results = {}
    checks = {}
    for world in study["worlds"]:
        name = world["name"]
        result, probability, reference = _world(study, world, critical)
        results[name] = result
        checks[name] = result["within_four_standard_errors"] and (
            probability == Fraction(1, 2) and reference <= level
            if name == "null"
            else reference >= Fraction(4, 5)
        )
    return dict(
        study=study["study"],
        registration_commit=REGISTRATION,
        registration_sha256=PIN,
        mode=study["mode"],
        trading_authorized=False,
        selection="NONE",
        days_per_trial=study["days_per_trial"],
        trials_per_world=study["trials_per_world"],
        critical_wins=critical,
        status="CALIBRATED" if all(checks.values()) else "REVIEW",
        worlds=results,
    )


def main():
    result = run()
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    return 0 if result["status"] == "CALIBRATED" else 1


if __name__ == "__main__":
    raise SystemExit(main())
