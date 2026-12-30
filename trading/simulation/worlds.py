"""SYN-2 paired synthetic controls for measuring the effect of transaction costs."""

from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from random import Random

from trading.data.synthetic import TICK
from trading.domain import SessionKind

from .accounting import exact
from .events import canonical
from .multisession import Plan, _arguments, _execute, _new_root, _prefixes

# ALPHA is short and BETA long. Common moves cancel at equal filled quantities.
WORLDS = (("W0", 0), ("W1", 80), ("W2", 20))
MINUTE = timedelta(minutes=1)
NOISE_BPS = 12


def _calendar(previous, session):
    """Declare skipped weekend dates so the scanner can resolve the prior session."""
    day = previous.trade_date + timedelta(days=1)
    while day < session.trade_date:
        if day.weekday() < 5:
            raise ValueError("Missing synthetic weekday")
        yield session.model_copy(
            update=dict(
                session_id=f"closed-{day}",
                trade_date=day,
                kind=SessionKind.NON_TRADING,
                open_at=None,
                close_at=None,
                segments=(),
            )
        )
        day += timedelta(days=1)
    yield session


@exact
def _instrument(rows, session, common, edge, noise):
    first = rows[0]
    alpha = first.instrument_id == "syn:ALPHA"
    jump = TICK * (common + (-edge if alpha else edge))
    delta = noise * (
        (
            sum(c.volume for c in rows if c.start_at != session.open_at + 22 * MINUTE) * NOISE_BPS
            + 5000
        )
        // 10000
    )
    generated = []
    for c in rows:
        minute = (c.start_at - session.open_at) // MINUTE
        if 11 <= minute < 20:
            c = c.model_copy(
                update={k: getattr(c, k) + jump for k in ("open", "high", "low", "close")}
            )
        elif minute == 21:
            c = c.model_copy(update={"high": c.open + 10})
        elif minute == 22:
            c = c.model_copy(update=dict(high=c.open, low=c.open, volume=0))
        elif minute == 8:
            c = c.model_copy(update={"volume": c.volume + delta})
        generated.append(c)
    # Emit a separate after-close observation. Never publish it to the regular feed.
    tail = dict(
        instrument=first.instrument_id,
        start=session.close_at,
        price=generated[-1].close,
        volume=first.volume,
    )
    return generated, dict(volume_delta=delta, after_close=tail)


def _build(plan, world, edge):
    rng = Random(plan.seed)
    days = []
    inputs = []
    for template in _prefixes(plan, shocks=False):
        session = template.sessions[-1]
        if not inputs:
            warmup = template.sessions[0]
            data = replace(
                template,
                sessions=(warmup,),
                candles=tuple(
                    c for c in template.candles if c.context.session_id == warmup.session_id
                ),
            )
        common = rng.choice((-3, -2, -1, 1, 2, 3))
        updated = []
        stresses = []
        for instrument in template.instruments:
            rows = [
                c
                for c in template.candles
                if c.context.session_id == session.session_id
                and c.instrument_id == instrument.instrument_id
            ]
            candles, stress = _instrument(rows, session, common, edge, rng.choice((-1, 1)))
            updated.extend(candles)
            stresses.append(stress)
        data = replace(
            data,
            sessions=(*data.sessions, *_calendar(data.sessions[-1], session)),
            candles=(*data.candles, *updated),
        )
        inputs.append(data)
        days.append(
            dict(
                day=session.trade_date.isoformat(),
                common_ticks=common,
                stresses=stresses,
                candles_sha256=sha256(
                    canonical([c.model_dump(mode="json") for c in updated])
                ).hexdigest(),
            )
        )
    # Bind the warm-up and calendar as well as each day's regular candles.
    references = [
        data.source,
        *data.sessions,
        *data.instruments,
        *data.eligibility,
        *[c for c in data.candles if c.context.session_id == warmup.session_id],
    ]
    manifest = dict(
        references_sha256=sha256(
            canonical([r.model_dump(mode="json") for r in references])
        ).hexdigest(),
        recipe="syn-2-v1",
        mode=plan.mode,
        world=world,
        base=plan.model_dump(mode="json"),
        edge_ticks=edge,
        tick=TICK,
        gap_minutes=[11, 19],
        upper_band_minute=21,
        zero_volume_minute=22,
        noise_minute=8,
        noise_bps=NOISE_BPS,
        after_close_excluded=True,
        days=days,
    )
    return canonical(manifest), inputs


def _check(world, summary):
    for day in summary["sessions"]:
        m = day["metrics"]
        gross, net = m["gross"], m["net"]
        if (
            m["episodes"] != 2
            or m["fills"] != 4
            or m["fees"] <= 0
            or gross != {"W0": 0, "W1": 32, "W2": 8}[world]
            or (net <= 0 if world == "W1" else net >= 0)
        ):
            raise ValueError(f"Unexpected control result for {world} on {day['day']}")


def run(root: Path, plan: Plan):
    plan = Plan.model_validate(plan)
    _new_root(root)
    prepared = {}
    for world, edge in WORLDS:
        raw, inputs = _build(plan, world, edge)
        (root / f"{world}.json").write_bytes(raw)
        prepared[world] = (sha256(raw).hexdigest(), inputs)
    results = {}
    for world, (digest, inputs) in prepared.items():
        summary = _execute(root / world, plan, inputs, world_digest=digest)
        _check(world, summary)
        results[world] = dict(
            world_sha256=digest,
            totals=summary["totals"],
            summary_sha256=sha256(canonical(summary)).hexdigest(),
        )
    for world, (digest, _) in prepared.items():
        if sha256((root / f"{world}.json").read_bytes()).hexdigest() != digest:
            raise ValueError("World definition changed during replay")
    result = dict(mode=plan.mode, controls="PASS", sessions_per_world=plan.sessions, worlds=results)
    pending = root / "controls.tmp"
    pending.write_bytes(canonical(result))
    pending.replace(root / "controls.json")
    return result


if __name__ == "__main__":
    print(canonical(run(*_arguments(__doc__))).decode(), end="")
