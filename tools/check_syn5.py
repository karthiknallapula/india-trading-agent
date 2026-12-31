"""Repeat a fresh SYN-5 cost stress rehearsal without using any registered inputs."""

import argparse
import json
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory

from trading.simulation.accounting import exact
from trading.simulation.events import Posting, canonical, parse_line
from trading.simulation.multisession import Plan, fee_sensitivity
from trading.simulation.worlds import run


@exact
def check(commit):
    plan = Plan(commit=commit, sessions=2, seed=32791, fees="B")
    factors = ["0", "1", "1.5", "2"]
    with TemporaryDirectory() as tmp:
        first = Path(tmp) / "first"
        again = Path(tmp) / "again"
        controls = run(first, plan)
        if controls != run(again, plan):
            raise ValueError("Different control results")
        results = {}
        count = 0
        for world, record in controls["worlds"].items():
            totals = {factor: D(0) for factor in factors}
            summary = json.loads((first / world / "summary.json").read_bytes())
            if len(summary["sessions"]) != plan.sessions:
                raise ValueError("Incomplete stress rehearsal")
            for session in summary["sessions"]:
                day = first / world / session["day"]
                path = day / "economic.jsonl"
                for name in (
                    "economic.jsonl",
                    "recovery.jsonl",
                    "spec.json",
                    "report.json",
                    "bars.json",
                ):
                    if (day / name).read_bytes() != (again / world / day.name / name).read_bytes():
                        raise ValueError("Different daily exports")
                    count += 1
                posts = [
                    parse_line(line).payload for line in path.read_bytes().splitlines(keepends=True)
                ]
                posts = [p for p in posts if isinstance(p, Posting)]
                raw = sum(
                    v for p in posts for label, v in p.costs if label not in ("FIXED", "ROUNDING")
                )
                gross = sum(p.realized for p in posts)
                fixed = sum((v for p in posts for k, v in p.costs if k == "FIXED"), D(0))
                for factor in factors:
                    totals[factor] += fee_sensitivity(gross, raw, fixed, D(factor))[1]
            if totals["1"] != record["totals"]["net"]:
                raise ValueError("Baseline net mismatch")
            if not totals["0"] > totals["1"] > totals["1.5"] > totals["2"]:
                raise ValueError("Unexpected fee sensitivity")
            results[world] = totals
        return dict(
            mode=plan.mode,
            commit=plan.commit,
            seed=plan.seed,
            fees=plan.fees,
            sessions_per_world=plan.sessions,
            identical_daily_exports=count,
            net_by_variable_fee_multiplier=results,
            controls=controls,
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--commit", required=True)
    print(canonical(check(parser.parse_args().commit)).decode(), end="")
