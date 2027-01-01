"""Synthetic volume retransmission at the queued entry authorization boundary."""

import json
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from trading.data.storage import FrozenFeed, publish_dataset

from .journal import decode
from .replay import Session, paired
from .stores import stamp
from .volume_recovery import MINUTE, fixture
from .volume_scan import OTHER, SCREEN, TARGET, counter_dataset

US = timedelta(microseconds=1)


def scenario(root, commit, offset_us, *, conflict=True):
    sessions, readings, _ = fixture()
    start = sessions[-1].open_at
    # A three-minute baseline needs the fourth bar. The paired clock adds 2s + 1s.
    decision = start + 4 * MINUTE + timedelta(seconds=2)
    due = decision + timedelta(seconds=1)
    if offset_us is not None:
        original = next(
            r for r in readings if r.instrument_id == TARGET and r.boundary == start + 2 * MINUTE
        )
        readings.append(
            original.model_copy(
                update=dict(received=due + offset_us * US, shares=original.shares + int(conflict))
            )
        )
    feed = FrozenFeed(publish_dataset(root / "data", counter_dataset(readings)))
    base = paired(feed, commit)
    screen = base.run.screen.model_copy(
        update=dict(version="m2523-v1", specs=base.run.screen.specs + SCREEN.specs)
    )
    spec = replace(base, run=base.run.model_copy(update={"screen": screen}))
    return feed, spec, decision, due


def run_case(root, commit, offset_us, *, conflict=True, restart=False):
    feed, spec, decision, due = scenario(root, commit, offset_us, conflict=conflict)
    path = root / "run"
    if restart:
        with closing(Session(path, feed, spec)) as first:
            first.play(until=decision)
    with closing(Session(path, feed, spec, resume=restart)) as session:
        if not restart:
            session.play(until=decision)
        db = session.j.db
        queued = db.execute("SELECT due,body FROM activations").fetchall()
        signals = {json.loads(body)["candidate"]["instrument_id"] for _, body in queued}
        if signals != {TARGET, OTHER} or db.execute("SELECT 1 FROM outbox").fetchone():
            raise ValueError("Expected only unsent candidates")
        if len(queued) != 2 or any(t != stamp(due) for t, _ in queued):
            raise ValueError("Expected two queued entries at the same activation tick")
        session.play(until=due)
        if db.execute("SELECT 1 FROM activations").fetchone():
            raise ValueError("Unconsumed activation")
        verdicts = {}
        decisions = {}
        for p, v in db.execute("SELECT proposal,verdict FROM decisions"):
            proposal, verdict = json.loads(p), json.loads(v)
            key = proposal["instrument_id"]
            if key in verdicts or verdict["proposal_id"] != proposal["proposal_id"]:
                raise ValueError("Ambiguous authorization")
            if verdict["allowed"] != (verdict["reason"] == "AUTHORIZED") or (
                not verdict["allowed"] and (verdict["quantity"] or Decimal(verdict["reserve"]))
            ):
                raise ValueError("Inconsistent risk verdict")
            decisions[key] = proposal["decision_key"]
            verdicts[key] = verdict["reason"]
        entries = sorted(o.instrument_id for _, o in session.j.orders(purpose="ENTRY"))
        blocked = conflict and offset_us is not None and offset_us <= 0
        expected = {OTHER: "AUTHORIZED", TARGET: "ENTRY_BLOCKED" if blocked else "AUTHORIZED"}
        if verdicts != expected or entries != sorted(
            k for k, v in expected.items() if v == "AUTHORIZED"
        ):
            raise ValueError("Unexpected activation outcome")
        report = session.play()
        filled = {}
        for row in db.execute("SELECT * FROM outbox"):
            order = decode(row)
            if order.purpose == "ENTRY":
                if order.instrument_id in filled:
                    raise ValueError("Repeated entry")
                filled[order.instrument_id] = row["filled"]
        if (
            report["result"] != "COMPLETE"
            or report["open"]
            or report["fee_status"] != "FINAL"
            or sorted(filled) != entries
            or not all(filled.values())
        ):
            raise ValueError("Unexpected settlement")
        return dict(
            offset_us=offset_us,
            conflict=conflict and offset_us is not None,
            verdicts=verdicts,
            entries=entries,
            filled_shares=filled,
            decisions=decisions,
            trades=report["trades"],
            flat=not report["open"],
            result=report["result"],
        )


def rehearse(root, commit):
    cases = {}
    for name, offset in (
        ("control", None),
        ("duplicate", 0),
        ("before", -1),
        ("exact", 0),
        ("after", 1),
    ):
        cases[name] = run_case(root / name, commit, offset, conflict=name != "duplicate")
    if any(case["decisions"] != cases["control"]["decisions"] for case in cases.values()):
        raise ValueError("Future retransmission affected original decisions")
    return dict(synthetic_only=True, source_commit=commit, cases=cases)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("commit")
    with TemporaryDirectory() as folder:
        print(
            json.dumps(rehearse(Path(folder), parser.parse_args().commit), sort_keys=True, indent=2)
        )
