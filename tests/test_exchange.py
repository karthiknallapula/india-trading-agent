"""Independent deterministic venue fixtures. No broker connectivity."""

import json
import sqlite3
from contextlib import closing
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest

from trading.data.synthetic import generate_synthetic
from trading.domain.market import QualityFlag
from trading.simulation.clock import Clock
from trading.simulation.demo import ENTRY, EXPERIMENT, SIGNAL, T, at, cancel, entry
from trading.simulation.exchange import Replay
from trading.simulation.matching import Band, Market, quote, short_stress
from trading.simulation.run import client_ref, entry_id, h, order_id

A = "syn:ALPHA"
US = timedelta(microseconds=1)
DATA = generate_synthetic(extended=True)
SESSION = DATA.sessions[1]
BASE = next(
    c for c in DATA.candles if c.context.session_id == SESSION.session_id and c.instrument_id == A
)
B = Band(
    instrument=A,
    session=SESSION.session_id,
    source="synthetic",
    revision=1,
    published=SESSION.open_at,
    effective=SESSION.open_at,
    until=SESSION.close_at,
    previous="100",
    lower="90",
    upper="110",
    tick="0.05",
    lot=1,
    trading=True,
    buy_locked=False,
    sell_locked=False,
)


def market(**opts):
    return Market(
        **(
            dict(session=SESSION, bands=(B,), participation=D("0.5"), entry_ttl_us=3600_000_000)
            | opts
        )
    )


def replay(path, m=None, create=True):
    return closing(Replay(path, EXPERIMENT, h("test"), Clock(), T, m or market(), create=create))


def bar(s, ohlc=("100", "101", "99", "100"), vol=20, **opts):
    a, b, c, d = map(D, ohlc)
    return BASE.model_copy(
        update=dict(
            start_at=at(s),
            end_at=at(s + 60),
            context=BASE.context.model_copy(update={"recorded_at": at(6000)}),
            available_at=at(s + 62),
            revision=0,
            is_complete=True,
            quality_flags=(),
            open=a,
            high=b,
            low=c,
            close=d,
            volume=vol,
        )
        | opts
    )


def send(j, n=10, signal=SIGNAL, short=False):
    i = entry_id(EXPERIMENT, signal)
    updates = dict(quantity=n, intent_id=i, client_ref=client_ref(i))
    if short:
        updates.update(side="SELL", child_trigger=D("101.05"), child_limit=D("101.15"))
    o = entry(j).model_copy(update=updates)
    assert j.admit(o, signal)
    j.dispatch(i)
    return i


def step(j, c, delay=0):
    j.advance(c.end_at + 2_000_000 * US)
    return j.settle(A, c.start_at, [c], delay_us=delay)


def children(j):
    return [r[0] for r in j.db.execute("SELECT intent FROM children ORDER BY rowid")]


@pytest.mark.parametrize(
    "line", (Path(__file__).parent / "golden/matching.jsonl").read_text().splitlines()
)
def test_quotes(line):
    v = json.loads(line)
    price, clamp = quote(v["side"], D(v["limit"]), bar(60, v["ohlc"]), B, v["offset"])
    assert price == (D(v["price"]) if v["price"] else None)
    assert clamp == (v["offset"] == 1)


@pytest.mark.parametrize(
    "updates,reason",
    [
        ({"volume": 0}, "ZERO_VOLUME"),
        ({"volume": -1}, "INVALID_CANDLE"),
        ({"volume": 2**64}, "INVALID_CANDLE"),
        ({"available_at": None}, "INVALID_CANDLE"),
        ({"end_at": at(180)}, "INVALID_CANDLE"),
        ({"high": D("99")}, "INVALID_CANDLE"),
        ({"close": D("NaN")}, "INVALID_CANDLE"),
        ({"available_at": at(119)}, "INVALID_CANDLE"),
        ({"is_complete": False}, "INCOMPLETE"),
        ({"quality_flags": (QualityFlag.SUSPECT,)}, "SUSPECT"),
        ({"low": D("94")}, "INVALID_PRICE"),
        ({"low": D("99.01")}, "INVALID_PRICE"),
    ],
)
def test_revision_selection(tmp_path, updates, reason):
    m = market(bands=(B.model_copy(update={"lower": D(95), "upper": D(105)}),))
    with replay(tmp_path, m) as j:
        send(j)
        j.advance(at(122))
        rows = [
            bar(60),
            bar(60, revision=1).model_copy(update=updates),
            bar(60, revision=2, available_at=at(122) + US),
        ]
        assert j.settle(A, at(60), rows) == (reason, 0)
        assert j.venue.db.execute("SELECT revision FROM evaluations").fetchone()[0] == 1
        with pytest.raises(sqlite3.IntegrityError):
            j.settle(A, at(60), [bar(60)])
        assert j.position(A) == 0


def test_unknown_and_broken_band(tmp_path):
    new = B.model_copy(update={"effective": at(90), "upper": D(109)})
    m = market(bands=(B, new))
    assert m.band(A, at(60), at(122), at(120)) is None
    assert m.band(A, at(120), at(182), at(180)) == new
    with replay(tmp_path, m) as j:
        send(j)
        assert step(j, bar(60)) == ("UNRESOLVED_BAND", 0)
        assert j.row(ENTRY)["reserved"] == 10
        j.advance(at(123))
        j.reconcile()
        assert j.row(ENTRY)["reserved"] == 0
        assert j.row(ENTRY)["status"] == "CANCELLED"


def test_band_conflict():
    conflict = B.model_copy(update={"source": "other", "upper": D(109), "published": at(122)})
    m = market(bands=(B, conflict))
    assert m.band(A, T, T) == B
    assert m.band(A, at(60), at(122)) is None
    with pytest.raises(ValueError):
        market(bands=(B.model_copy(update={"tick": D(0)}),))


@pytest.mark.parametrize("early,expected", [(0, 4), (1, 0)])
def test_cancel_boundary(tmp_path, early, expected):
    with replay(tmp_path) as j:
        send(j)
        j.advance(at(119) - early * US)
        j.venue.cancel(cancel(j), j.now)
        assert step(j, bar(60, vol=8), 60_000_000) == ("VALID", expected)
        assert j.position(A) == 0
        j.reconcile()
        assert j.position(A) == expected
        assert j.row(ENTRY)["reserved"] == 0
        j.advance(at(182))
        j.deliver()
        assert j.position(A) == expected


def test_priority_and_shared_lot_budget(tmp_path):
    with replay(tmp_path, market(bands=(B.model_copy(update={"lot": 2}),))) as j:
        a = send(j, 4)
        b = send(j, 4, h("other"), True)
        assert step(j, bar(60, vol=15)) == ("VALID", 6)
        first, second = sorted((a, b), key=order_id)
        assert (j.row(first)["filled"], j.row(second)["filled"]) == (4, 2)
        assert j.venue.db.execute("SELECT used FROM slots").fetchone()[0] == 6
        assert step(j, bar(120)) == ("VALID", 2)


@pytest.mark.parametrize("short", [False, True])
def test_stop_lock_and_restart(tmp_path, short):
    locked = B.model_copy(
        update={
            "sell_locked": not short,
            "buy_locked": short,
            "effective": at(180),
            "until": at(240),
        }
    )
    m = market(bands=(B, locked))
    with replay(tmp_path, m) as j:
        send(j, 4, short=short)
        step(j, bar(60))
        child = children(j)[0]
        j.dispatch(child)
        assert step(j, bar(180, ("100", "102", "98", "100")), 1_000_000) == ("VALID", 0)
        assert j.position(A) == (-4 if short else 4)
        assert not j.db.execute("SELECT * FROM observed WHERE kind='TRIGGER'").fetchall()
        j.advance(at(243))
    with replay(tmp_path, m, False) as j:
        assert j.db.execute("SELECT * FROM observed WHERE kind='TRIGGER'").fetchone()
        assert step(j, bar(240)) == ("VALID", 4)
        assert j.position(A) == 0
        assert len(children(j)) == 1
        j.reconcile()
        assert j.row(child)["status"] == "FILLED"


def test_protection_before_entry(tmp_path):
    with replay(tmp_path) as j:
        send(j, 4)
        step(j, bar(60))
        child = children(j)[0]
        j.dispatch(child)
        other = send(j, 4, h("second"))
        step(j, bar(180, ("100", "101", "98", "100"), vol=2))
        assert step(j, bar(240, vol=6)) == ("VALID", 3)
        assert j.row(other)["filled"] == 1
        assert j.row(child)["filled"] == 3


@pytest.mark.parametrize("race", [False, True])
def test_rms(tmp_path, race):
    with replay(tmp_path) as j:
        send(j, 6)
        step(j, bar(60, vol=8))
        step(j, bar(120, vol=4))
        first, last = children(j)
        j.dispatch(first)
        j.dispatch(last)
        j.advance(at(184))
        j.intervene(A, D(99), survivor=last if race else None)
        assert j.position(A) == 0
        assert j.row(first)["reserved"] == 0
        step(j, bar(240, ("100", "101", "98", "100")))
        step(j, bar(300))
        assert j.position(A) == (-2 if race else 0)
        assert bool(j.db.execute("SELECT 1 FROM blocks WHERE code='SIGN_FLIP'").fetchone()) == race
        lines = list(j.stores.lines())
    with replay(tmp_path, create=False) as j:
        assert j.position(A) == (-2 if race else 0)
        assert lines == list(j.stores.lines())


def test_rms_waits_for_eligible_fill(tmp_path):
    with replay(tmp_path) as j:
        send(j, 6)
        j.advance(at(120))
        j.intervene(A, D("99"))
        assert j.venue.db.execute("SELECT cursor FROM interventions").fetchone()[0] is None
        step(j, bar(60, vol=8), 30_000_000)
        j.reconcile()
        assert j.position(A) == 0
        assert j.venue.db.execute("SELECT quantity FROM interventions").fetchone()[0] == -4


def test_stress():
    assert short_stress(2, D(200), D(110), D(108), D("0.10")) == D("37.60")
    assert short_stress(2, D(200), None, D(108), D("0.10")) is None


def test_expiry_and_first_bound(tmp_path):
    with replay(tmp_path, market(entry_ttl_us=118_000_000, first_starts=((ENTRY, at(120)),))) as j:
        send(j)
        assert step(j, bar(60)) == ("VALID", 0)
        j.reconcile()
        assert j.row(ENTRY)["status"] == "CANCELLED"


def test_missing_and_ordering(tmp_path):
    with replay(tmp_path) as j:
        send(j)
        j.advance(at(122))
        assert j.settle(A, at(60), []) == ("MISSING", 0)
        with pytest.raises(ValueError):
            j.advance(at(242))


def test_restart_on_cancel_cutoff(tmp_path):
    with replay(tmp_path) as j:
        send(j)
        j.advance(at(119))
        j.venue.cancel(cancel(j), j.now)
        j.advance(at(122))
    with replay(tmp_path, create=False) as j:
        assert j.row(ENTRY)["reserved"] == 10
        assert j.settle(A, at(60), [bar(60, vol=8)]) == ("VALID", 4)
        j.reconcile()
        assert j.row(ENTRY)["reserved"] == 0
        assert j.position(A) == 4


def test_unknown_band_preserves_child(tmp_path):
    m = market(
        bands=(B.model_copy(update={"until": at(180)}), B.model_copy(update={"effective": at(240)}))
    )
    with replay(tmp_path, m) as j:
        send(j, 4)
        step(j, bar(60))
        child = children(j)[0]
        j.dispatch(child)
        assert step(j, bar(180, ("100", "101", "98", "100"))) == ("UNRESOLVED_BAND", 0)
        assert j.row(child)["reserved"] == 4
        assert step(j, bar(240)) == ("VALID", 0)
        kinds = {r[0] for r in j.db.execute("SELECT kind FROM observed")}
        assert "QUALIFIED_UNRESOLVED_BAND" in kinds and "UNKNOWN_BAND" not in kinds


def test_break_and_residual(tmp_path):
    with replay(tmp_path) as j:
        send(j, 4)
        step(j, bar(60))
        child = children(j)[0]
        j.advance(at(2222))
        with pytest.raises(ValueError):
            send(j, 2, h("break"))
        j.dispatch(child)
        assert j.venue.db.execute(
            "SELECT next_bar FROM active WHERE intent=?", (child,)
        ).fetchone()[0] == at(3000).isoformat(timespec="microseconds")
        i = h("exit")
        reduction = entry(j).model_copy(
            update=dict(
                intent_id=i,
                client_ref=client_ref(i),
                purpose="REDUCE",
                side="SELL",
                quantity=4,
                child_trigger=None,
                child_limit=None,
            )
        )
        with pytest.raises(ValueError):
            j.reduce(reduction)
        c = h("cancel-stop")
        j.venue.cancel(
            cancel(j).model_copy(
                update=dict(intent_id=c, client_ref=client_ref(c), target_intent=child)
            ),
            j.now,
        )
        j.advance(at(2223))
        j.reconcile()
        j.reduce(reduction)
        j.dispatch(i)
        assert step(j, bar(3000)) == ("VALID", 4)
        assert j.position(A) == 0


def test_verified_intervention_during_band_outage(tmp_path):
    m = market(bands=(B.model_copy(update={"until": at(180)}),))
    with replay(tmp_path, m) as j:
        send(j, 4)
        step(j, bar(60))
        j.dispatch(children(j)[0])
        step(j, bar(180))
        with pytest.raises(ValueError):
            j.intervene(A, D(99))
        j.intervene(A, D(99), verification=B.model_copy(update={"source": "independent"}))
        assert j.position(A) == 0
        assert j.row(children(j)[0])["reserved"] == 0


def test_recovery_between_settlement_and_engine_receipt(tmp_path):
    for name in ("clean", "crash"):
        root = tmp_path / name
        with replay(root) as j:
            send(j, 4)
            j.advance(at(122))
            j.venue.settle(j.epoch, j.now, A, at(60), [bar(60)])
            if name == "clean":
                j.deliver()
                j.reconcile()
                expected = list(j.stores.lines())
    with replay(tmp_path / "crash", create=False) as j:
        j.deliver()
        assert expected == list(j.stores.lines())
        assert j.position(A) == 4


def test_delayed_fill_with_unknown_band(tmp_path):
    m = market(bands=(B.model_copy(update={"until": at(120)}),))
    with replay(tmp_path, m) as j:
        send(j)
        step(j, bar(60, vol=8), 60_000_000)
        assert j.position(A) == 0
        assert step(j, bar(120)) == ("UNRESOLVED_BAND", 0)
        assert j.position(A) == 4


def test_final_bar_expiry_and_no_touch(tmp_path):
    with replay(tmp_path) as j:
        send(j, 4)
        step(j, bar(60))
        child = children(j)[0]
        j.advance(at(5219))
        j.dispatch(child)
        assert step(j, bar(5220, ("99", "99", "98", "99"))) == ("VALID", 0)
        assert j.row(child)["reserved"] == 4
        j.reconcile()
        assert j.row(child)["status"] == "EXPIRED"
        assert j.position(A) == 4


def test_no_fill_at_band_touch(tmp_path):
    with replay(tmp_path) as j:
        o = entry(j).model_copy(
            update=dict(
                side="SELL", limit=D("109.90"), child_trigger=D("109.95"), child_limit=D(110)
            )
        )
        j.admit(o, SIGNAL)
        j.dispatch(ENTRY)
        assert step(j, bar(60, ("109.90",) * 4)) == ("VALID", 0)
        assert j.position(A) == 0


def test_invalid_revision_visibility_and_recovery():
    m = market()
    bad = bar(60, vol=-1, revision=1, available_at=at(122) + US)
    fixed = bar(60, revision=2, available_at=at(123))
    for rows in ([bar(60), bad, fixed], [fixed, bad, bar(60)]):
        assert m.evidence(A, at(60), at(122), rows)[2:] == ("VALID", 10)
        assert m.evidence(A, at(60), at(122) + US, rows)[2:] == ("INVALID_CANDLE", 0)
        assert m.evidence(A, at(60), at(123), rows)[2:] == ("VALID", 10)


def test_invalid_minute_preserves_stop_and_does_not_trigger(tmp_path):
    with replay(tmp_path) as j:
        send(j, 4)
        step(j, bar(60))
        child = children(j)[0]
        j.dispatch(child)
        bad = bar(180, ("100", "99", "98", "100"))
        assert step(j, bad) == ("INVALID_CANDLE", 0)
        assert j.row(child)["reserved"] == 4
        assert step(j, bar(240)) == ("VALID", 0)
        assert step(j, bar(300, ("100", "101", "98", "100"))) == ("VALID", 0)
        assert step(j, bar(360)) == ("VALID", 4)
        assert j.position(A) == 0


@pytest.mark.parametrize("revision", [None, -1, True, 2**63])
def test_unorderable_revision_cannot_authorize_fallback(revision):
    rows = [bar(60), bar(60, revision=revision)]
    _, rejected, quality, budget = market().evidence(A, at(60), at(122), rows)
    assert (rejected.revision, quality, budget) == (None, "INVALID_CANDLE", 0)


def test_invalid_candle_does_not_hide_unknown_band():
    m = market(bands=())
    assert m.evidence(A, at(60), at(122), [bar(60, vol=-1)])[2:] == ("UNRESOLVED_BAND", 0)


@pytest.mark.parametrize(
    "quality", ["SUSPECT", "INCOMPLETE", "CONFLICT", "INVALID_PRICE", "INVALID_CANDLE", "HALTED"]
)
def test_stop_evaluation_qualifies_only_uncertain_minutes(tmp_path, quality):
    m = market()
    if quality == "HALTED":
        m = market(bands=(B, B.model_copy(update={"effective": at(180), "trading": False})))
    with replay(tmp_path, m) as j:
        send(j, 2)
        step(j, bar(60))
        j.dispatch(children(j)[0])
        rows = {
            "SUSPECT": [bar(180, quality_flags=(QualityFlag.SUSPECT,))],
            "INCOMPLETE": [bar(180, is_complete=False)],
            "CONFLICT": [bar(180), bar(180, vol=7)],
            "INVALID_PRICE": [bar(180, low=D("99.01"))],
            "INVALID_CANDLE": [bar(180, vol=-1)],
            "HALTED": [bar(180)],
        }[quality]
        j.advance(at(242))
        assert j.settle(A, at(180), rows) == (quality, 0)
        kinds = {r[0] for r in j.db.execute("SELECT kind FROM observed")}
        assert ("QUALIFIED_EXIT_DATA" in kinds) == (quality != "HALTED")
        assert j.position(A) == 2
