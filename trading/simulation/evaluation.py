"""SYN-4. Read-only evaluation of the completed SYN-3 synthetic controls."""

import json
from decimal import ROUND_HALF_UP, Context, Decimal, localcontext
from hashlib import sha256
from itertools import product
from pathlib import Path

from .events import canonical
from .walkforward import EXPORTS, PIN, STUDY, _registration, _verify_input

# Anchor the original completion receipt independently of the mutable local registry.
COMPLETE = "6c70af504df618d54a2fdbc265a1ca9e8d2e0ff4981d52f5b69e81c68b47fbf6"
PHASES = ("development", "validation", "holdout")
CONTROLS = ("W0", "W1", "W2")
ZERO = Decimal(0)


def _checked(path, digest):
    if any(p.is_symlink() or p.is_junction() for p in (path, *path.parents)):
        raise ValueError("Redirected evidence")
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != digest:
        raise ValueError("Evidence digest mismatch")
    return raw


def _evidence(repo):
    root = repo / "runs" / "syn3" / PIN
    registration = _registration(_checked(repo / STUDY, PIN))
    final = json.loads(_checked(root / "03-complete.json", COMPLETE))
    opened = json.loads(_checked(root / "02-opened.json", final["previous"]))
    ready = json.loads(_checked(root / "01-validated.json", opened["previous"]))
    frozen = json.loads(_checked(root / "00-frozen.json", ready["previous"]))
    if (
        opened["registration_sha256"] != PIN
        or frozen["registration_sha256"] != PIN
        or opened["commit"] != frozen["commit"]
        or frozen["mode"] != "SYNTHETIC_ONLY"
    ):
        raise ValueError("Study mismatch")
    stages = []
    for name, receipt in (("initial", ready), ("holdout", final)):
        results = json.loads(_checked(root / name / "results.json", receipt["results"]))
        folds = [f for f in frozen["folds"] if (f["phase"] == "holdout") == (name == "holdout")]
        if set(results) != set(CONTROLS):
            raise ValueError("Incomplete study")
        stages.append((root / name, folds, results))
    return registration, frozen["commit"], stages


def _days(world, study, stages):
    days = []
    for folder, folds, results in stages:
        record = results[world]
        base = folder / world
        _checked(base / "world.json", record["world_sha256"])
        for fold, row in zip(folds, record["sessions"], strict=True):
            if (
                any(row[k] != fold[k] for k in ("phase", "day", "experiment"))
                or set(row["sha256"]) != EXPORTS
            ):
                raise ValueError("Unexpected fold")
            _verify_input(base / row["day"], study["seed"], row.get("manifest"))
            for name, digest in row["sha256"].items():
                raw = _checked(base / row["day"] / name, digest)
                if name == "report.json":
                    report = json.loads(raw)
                elif name == "spec.json" and raw != canonical(fold["spec"]):
                    raise ValueError("Run specification changed")
            m = row["metrics"]
            gross, fees, fixed, net = (Decimal(m[k]) for k in ("gross", "fees", "fixed", "net"))
            episodes = report["episodes"]
            if (
                report["result"] != "COMPLETE"
                or report["open"]
                or report["fee_status"] != "FINAL"
                or report["run_id"] != row["run_id"]
                or report["manifest"] != row["manifest"]
                or Decimal(report["balance"]["cash"]) != Decimal(row["closing"])
                or len(episodes) != m["episodes"]
                or any(e["closed"] != 1 for e in episodes)
                or sum(Decimal(e["gross_realized"]) for e in episodes) != gross
                or Decimal(report["balance"]["fees"]) != fees
                or Decimal(report["balance"]["fixed"]) != fixed
                or gross - fees - fixed != net
                or Decimal(row["closing"]) - Decimal(row["opening"]) != net
            ):
                raise ValueError("Unreconciled day")
            days.append(
                dict(
                    day=row["day"],
                    phase=row["phase"],
                    run_id=row["run_id"],
                    experiment=row["experiment"],
                    trades=len(episodes),
                    gross=gross,
                    fees=fees,
                    fixed=fixed,
                    net=net,
                )
            )
    if [(d["phase"], d["day"]) for d in days] != [(p, d) for p in PHASES for d in study[p]]:
        raise ValueError("Split mismatch")
    return days


def _mean(value, count):
    if not count:
        return None
    return (value / count).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)


def _bootstrap(days):
    """Enumerate n**n ordered resamples, drawing a whole trading day at a time."""
    n = len(days)
    if n < 2:
        return dict(status="INSUFFICIENT_DAYS", resamples=0)
    if n > 5:
        raise ValueError("Exact enumeration limited to this five-day study")
    trades = []
    sessions = []
    for sample in product(days, repeat=n):
        net = sum(d["net"] for d in sample)
        sessions.append(_mean(net, n))
        trades.append(
            _mean(net + sum(d["fixed"] for d in sample), sum(d["trades"] for d in sample))
        )

    def interval(values):
        if None in values:
            return dict(status="UNDEFINED_ZERO_TRADES")
        values.sort()
        # Inverse empirical CDF at 2.5% and 97.5%, with no interpolation.
        low = values[(len(values) - 1) // 40]
        high = values[(39 * len(values) - 1) // 40]
        return dict(low=low, high=high, status="DEGENERATE" if low == high else "DESCRIPTIVE")

    return dict(
        status="DESCRIPTIVE_ONLY",
        resamples=n**n,
        net_per_session=interval(sessions),
        variable_net_per_trade=interval(trades),
    )


def _statistics(days):
    if not days:
        raise ValueError("Empty phase")
    gross, fees, fixed, net, trades = (
        sum(d[k] for d in days) for k in ("gross", "fees", "fixed", "net", "trades")
    )
    values = [d["net"] for d in days]
    return dict(
        sessions=len(days),
        closed_trades=trades,
        gross=gross,
        variable_fees=fees,
        fixed_costs=fixed,
        total_costs=fees + fixed,
        net=net,
        variable_net_per_trade=_mean(gross - fees, trades),
        net_per_session=_mean(net, len(days)),
        best_day=max(values),
        worst_day=min(values),
        positive_days=sum(v > 0 for v in values),
        negative_days=sum(v < 0 for v in values),
        flat_days=values.count(0),
        bootstrap_95=_bootstrap(days),
    )


def bonferroni(p_values):
    """Keep all preregistered controls in the denominator, including failed trials."""
    if set(p_values) != set(CONTROLS):
        raise ValueError("Incomplete trial family")
    adjusted = {}
    for key, p in p_values.items():
        if p is None:
            adjusted[key] = None
        elif not isinstance(p, Decimal) or not p.is_finite() or not ZERO <= p <= 1:
            raise ValueError("Invalid probability")
        else:
            adjusted[key] = min(Decimal(1), len(CONTROLS) * p)
    return adjusted


def evaluate(repo):
    with localcontext(Context(prec=80)):
        trials = {w: dict(status="BLOCKED") for w in CONTROLS}
        result = dict(
            mode="SYNTHETIC_ONLY",
            recipe="syn-4-v1",
            registration_sha256=PIN,
            completion_sha256=COMPLETE,
            status="BLOCKED",
            trading_authorized=False,
            selection="NONE",
            trial_log=trials,
            multiple_testing=dict(
                method="BONFERRONI",
                family_size=len(trials),
                status="NOT_APPLIED_NO_REGISTERED_TEST",
                adjusted=bonferroni(dict.fromkeys(trials)),
            ),
        )
        try:
            study, commit, stages = _evidence(repo)
        except (OSError, ValueError):
            result["reason"] = "STUDY_EVIDENCE_INVALID"
            return result
        result["source_commit"] = commit
        reports = {}
        for world in CONTROLS:
            try:
                days = _days(world, study, stages)
            except (OSError, ValueError):
                trials[world] = dict(status="FAILED", reason="CONTROL_EVIDENCE_INVALID")
                continue
            matched = all(
                d["gross"] == study["daily_gross"][world]
                and d["net"] * study["daily_net_sign"][world] > 0
                for d in days
            )
            trials[world] = dict(
                status="VERIFIED" if matched else "FAILED",
                outcome="EXPECTED" if matched else "CONTROL_MISMATCH",
                world_sha256=[r[world]["world_sha256"] for _, _, r in stages],
                run_ids=[d["run_id"] for d in days],
            )
            if not matched:
                continue
            reports[world] = dict(
                days=days,
                phases={
                    phase: _statistics([d for d in days if d["phase"] == phase]) for phase in PHASES
                },
                all_days_descriptive=_statistics(days),
            )
        if len(reports) == len(trials):
            result.update(status="DESCRIPTIVE_ONLY", worlds=reports)
        return result


def main():
    result = evaluate(Path(__file__).resolve().parents[2])
    print(canonical(result).decode(), end="")
    return 0 if result["status"] == "DESCRIPTIVE_ONLY" else 2


if __name__ == "__main__":
    raise SystemExit(main())
