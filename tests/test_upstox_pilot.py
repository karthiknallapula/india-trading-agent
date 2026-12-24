from datetime import timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

from trading.data.pilot import MINUTE, Window, assess
from trading.data.synthetic import generate_synthetic
from trading.data.upstox_pilot import (
    Confirmation,
    Minute,
    ReadBudget,
    Socket,
    Subscriptions,
    reconcile,
)

DATA = generate_synthetic()
C = DATA.candles[0]
PRICES = {k: getattr(C, k) for k in ("open", "high", "low", "close")}
UPDATE = Minute(
    instrument_id=C.instrument_id,
    interval="I1",
    ts=str(int(C.start_at.timestamp()) * 1000),
    vol=str(C.volume),
    received_at=C.end_at - timedelta(seconds=1),
    **PRICES,
)
PROOF = Confirmation(
    instrument_id=C.instrument_id,
    start=C.start_at,
    received_at=C.available_at,
    volume=C.volume,
    **PRICES,
)


def confirm(update=UPDATE, proof=PROOF, revision=0):
    return reconcile(
        update,
        proof,
        context=C.context.model_copy(
            update={"trace_id": f"pilot:{revision}", "recorded_at": proof.received_at}
        ),
        provenance=C.provenance,
        available_at=proof.received_at,
        uncertainty_ms=0,
        revision=revision,
    )


def check(*rows):
    return assess(
        Window(
            source=DATA.source,
            instrument=DATA.instruments[0],
            session=DATA.sessions[0],
            start=C.start_at,
            end=C.end_at,
            as_of=C.end_at + MINUTE,
            observations=rows,
        )
    )


def test_only_reconciled_closed_minute_reaches_pilot():
    with pytest.raises(ValueError):
        check(UPDATE)
    row = confirm()
    assert check(row).candles == (row.candle,)
    assert row.candle.volume == C.volume
    assert row.candle.available_at == PROOF.received_at
    assert row.candle.start_at == C.start_at
    assert not row.candle.visible_as_of(C.end_at)
    assert row.candle.visible_as_of(PROOF.received_at)


@pytest.mark.parametrize(
    "bad",
    [
        {"ts": UPDATE.ts[:-3]},
        {"ts": str(int(UPDATE.ts) + 1)},
        {"ts": int(UPDATE.ts)},
        {"interval": "1d"},
        {"vol": C.volume},
        {"vol": "001"},
        {"vol": "-2"},
        {"vol": "0"},
        {"vol": "1.0"},
        {"vol": "1e3"},
        {"vol": "９"},
        {"vol": None},
        {"vol": " 10"},
        {"high": 100.2},
        {"low": "101"},
        {"open": "NaN"},
        {"instrument_id": "NSE_EQ|X"},
        {"received_at": C.start_at - timedelta(seconds=1)},
        {"received_at": C.start_at.replace(tzinfo=None)},
    ],
)
def test_malformed_stream(bad):
    with pytest.raises(ValueError):
        confirm(UPDATE.model_copy(update=bad))


@pytest.mark.parametrize(
    "bad",
    [
        {"volume": C.volume + 1},
        {"volume": True},
        {"close": C.low},
        {"start": C.end_at},
        {"instrument_id": "syn:BETA"},
        {"received_at": C.end_at - timedelta(milliseconds=1)},
        {"start": C.start_at.replace(tzinfo=None)},
    ],
)
def test_confirmation_disagreement(bad):
    with pytest.raises(ValueError):
        confirm(proof=PROOF.model_copy(update=bad))


def test_old_confirmation_after_new_update():
    with pytest.raises(ValueError):
        confirm(UPDATE.model_copy(update={"received_at": C.end_at + MINUTE}))


def test_revisions_and_stale_correction():
    changed = UPDATE.model_copy(update={"vol": "100"})

    def correction(seconds):
        proof = PROOF.model_copy(
            update={"volume": 100, "received_at": C.end_at + timedelta(seconds=seconds)}
        )
        return confirm(changed, proof, 1)

    assert check(correction(5), confirm()).candles[0].volume == 100
    stale = check(confirm(), correction(6))
    assert stale.late == (C.start_at,) and not stale.candles
    with pytest.raises(ValueError):
        check(correction(5))


@pytest.mark.parametrize(
    "op",
    [
        "account",
        "orders",
        "place_order",
        "funds",
        "positions",
        "portfolio",
        "holdings",
        "payment",
        "full_quote/../orders",
        "full_quote?op=orders",
        "https://example.org",
        "minute_history ",
        "",
        "feed_authorize",
    ],
)
def test_deny_unlisted_operations(op):
    with pytest.raises(ValueError):
        ReadBudget().reserve("GET", op, 1, 0)


@pytest.mark.parametrize("method", ["POST", "DELETE", "PUT", "PATCH", "get", "GET "])
def test_deny_other_methods(method):
    with pytest.raises(ValueError):
        ReadBudget().reserve(method, "full_quote", 1, 0)


@pytest.mark.parametrize(
    "op,n",
    [
        ("full_quote", 501),
        ("full_quote", 0),
        ("minute_history", 2),
        ("minute_intraday", 2),
        ("full_quote", True),
    ],
)
def test_batch_size(op, n):
    with pytest.raises(ValueError):
        ReadBudget().reserve("GET", op, n, 0)


def test_all_rolling_limits_share_retries():
    b = ReadBudget()
    for minute in range(4):
        for second in range(10):
            t = minute * 60000 + second * 1000
            assert all(b.reserve("GET", "full_quote", 500, t) for _ in range(49))
            assert b.reserve("GET", "minute_history", 1, t)
            assert not b.reserve("GET", "minute_intraday", 1, t + 999)
        assert not b.reserve("GET", "minute_history", 1, minute * 60000 + 59999)
    assert not b.reserve("GET", "minute_history", 1, 1799999)
    assert b.reserve("GET", "minute_intraday", 1, 1800000)
    with pytest.raises(ValueError):
        b.reserve("GET", "full_quote", 1, 0)


@given(st.lists(st.integers(0, 1500), min_size=55, max_size=125))
def test_irregular_traffic_against_log(times):
    budget = ReadBudget()
    log = []
    for t in sorted(times):
        ok = sum(t - x < 1000 for x in log) < 50
        assert budget.reserve("GET", "full_quote", 1, t) == ok
        if ok:
            log.append(t)


def keys(n, prefix):
    return tuple(f"syn:{prefix}{i}" for i in range(n))


@pytest.mark.parametrize("ltpc,full", [(5000, 0), (0, 2000), (2000, 1500)])
def test_exact_user_limits(ltpc, full):
    Subscriptions(sockets=(Socket(ltpc=keys(ltpc, "L")), Socket(full=keys(full, "F"))))


@pytest.mark.parametrize("ltpc,full", [(5001, 0), (0, 2001), (2001, 1), (1, 1501)])
def test_limit_across_sockets(ltpc, full):
    with pytest.raises(ValueError):
        Subscriptions(sockets=(Socket(ltpc=keys(ltpc, "L")), Socket(full=keys(full, "F"))))


def test_overlapping_modes_and_extra_sockets():
    a = Socket(full=("syn:A",))
    b = Socket(ltpc=("syn:A",))
    for sockets in [
        (a, b),
        (a, a),
        (a, Socket(), Socket()),
        (Socket(full=("BSE",)),),
        (Socket(full=keys(1001, "A")), Socket(full=keys(1000, "B"))),
    ]:
        with pytest.raises(ValueError):
            Subscriptions(sockets=sockets)
    with pytest.raises(ValueError):
        Socket(full_d30=("syn:A",))
