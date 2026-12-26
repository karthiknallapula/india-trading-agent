import json
import socket
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal

import pytest

from trading.data.pilot import Window, assess
from trading.data.synthetic import generate_synthetic
from trading.data.upstox_mock import HistoricalMinute, MockClient, MockError, MockFeed, Reply
from trading.data.upstox_pilot import Minute, ReadBudget, Socket, Subscriptions, reconcile

DATA = generate_synthetic()
C = DATA.candles[0]
KEY = "syn:ALPHA"
DAY = date(2026, 1, 5)
ROOT = "https://api.upstox.com"
URI = ROOT + "/v3/historical-candle/intraday/NSE_EQ%7CSYN_ALPHA/minutes/1"
HIST = ROOT + "/v3/historical-candle/NSE_EQ%7CSYN_ALPHA/minutes/1/2026-01-05/2026-01-05"
QUOTE = ROOT + "/v2/market-quote/quotes?instrument_key=NSE_EQ%7CSYN_ALPHA"
GRANT = (
    "wss://feed.invalid/market-data-feeder/v3/upstox-developer-api/feeds"
    "?requestId=fixture-1&code=fixture-2"
)
PLAN = Subscriptions(sockets=(Socket(full=(KEY,)),))
ROW = ["2026-01-05T09:15:00+05:30", 100, 100.2, 100, 100.15, 859, 0]


def body(data):
    return json.dumps({"status": "success", "data": data}).encode()


OK = Reply(URI, 200, body({"candles": [ROW]}), C.available_at)


def client(*replies):
    return MockClient(replies, budget=ReadBudget())


def test_mock_through_reconciliation_and_pilot(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected network access")

    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setenv("UPSTOX_ACCESS_TOKEN", "never-read")
    (proof,) = client(OK).intraday(KEY, 0)
    assert proof.close == Decimal("100.15")
    update = Minute(
        instrument_id=KEY,
        interval="I1",
        ts=str(int(C.start_at.timestamp()) * 1000),
        vol=str(C.volume),
        open=C.open,
        high=C.high,
        low=C.low,
        close=C.close,
        received_at=C.end_at,
    )
    observed = reconcile(
        update,
        proof,
        context=C.context,
        provenance=C.provenance,
        available_at=C.available_at,
        uncertainty_ms=0,
    )
    w = Window(
        source=DATA.source,
        session=DATA.sessions[0],
        instrument=DATA.instruments[0],
        start=C.start_at,
        end=C.end_at,
        as_of=C.available_at,
        observations=(observed,),
    )
    assert assess(w).candles == (C,)


def test_history_separate_and_sorted():
    later = ["2026-01-05T09:16:00+05:30", *ROW[1:]]
    reply = replace(
        OK,
        expected_url=HIST,
        body=body({"candles": [later, ROW]}),
        received_at=C.available_at + timedelta(days=2),
    )
    a, b = client(reply).history(KEY, DAY, DAY, 0)
    assert isinstance(a, HistoricalMinute) and a.start == C.start_at < b.start
    assert a.retrieved_at == reply.received_at and a.volume == 859


@pytest.mark.parametrize(
    "first,last",
    [
        (DAY, DAY - timedelta(days=1)),
        (DAY, DAY + timedelta(days=28)),
        (date(2021, 1, 1), date(2021, 1, 1)),
        ("2026-01-05", DAY),
    ],
)
def test_bad_ranges(first, last):
    with pytest.raises(MockError, match="DATE_RANGE"):
        client().history(KEY, first, last, 0)


def test_wrong_history_date_rejected():
    row = ["2026-01-04T09:15:00+05:30", *ROW[1:]]
    with pytest.raises(MockError, match="INVALID_RESPONSE"):
        client(replace(OK, expected_url=HIST, body=body({"candles": [row]}))).history(
            KEY, DAY, DAY, 0
        )


@pytest.mark.parametrize(
    "key",
    [
        "NSE_EQ|INE000000000",
        "syn:X?",
        "syn:X/../orders",
        "syn:A%2FB",
        "syn:A,B",
        "syn:A\n",
        "syn:A&key=B",
        "syn:",
        "https://example.org",
        "BSE_EQ|SYN_A",
        None,
    ],
)
def test_no_raw_keys_or_urls(key):
    with pytest.raises(MockError, match="KEY"):
        client().intraday(key, 0)


@pytest.mark.parametrize(
    "url",
    [
        URI.replace("https:", "http:"),
        URI.replace(".com", ".com.invalid"),
        ROOT + "/v2/portfolio/short-term-positions",
        ROOT + "/v2/order/place",
        ROOT + "/v2/user/get-funds-and-margin",
        URI + "?token=sensitive",
    ],
)
def test_cannot_dispatch_other_destinations(url):
    with pytest.raises(MockError, match="UNEXPECTED_REQUEST"):
        client(replace(OK, expected_url=url)).intraday(KEY, 0)


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308, 400, 404])
def test_never_follows_redirect_or_echoes_body(status):
    reply = replace(OK, status=status, body=b"sensitive")
    api = client(reply, OK)
    with pytest.raises(MockError, match="HTTP_REJECTED") as exc:
        api.intraday(KEY, 0)
    assert "sensitive" not in repr(reply) + str(exc.value)
    assert api.intraday(KEY, 1)


@pytest.mark.parametrize("status", [401, 403, 429])
def test_stop_entire_script(status):
    api = client(replace(OK, status=status), OK)
    with pytest.raises(MockError, match="SESSION_STOPPED"):
        api.intraday(KEY, 0)
    api.restart(1)
    with pytest.raises(MockError, match="CLOSED"):
        api.intraday(KEY, 1800001)


@pytest.mark.parametrize("status,elapsed", [(503, 10), (200, 5001)])
def test_retry_delay_and_quota(status, elapsed):
    budget = ReadBudget()
    api = MockClient((replace(OK, status=status, elapsed_ms=elapsed), OK), budget=budget)
    with pytest.raises(MockError, match="TRANSIENT"):
        api.intraday(KEY, 0)
    with pytest.raises(MockError, match="DEFER"):
        api.intraday(KEY, elapsed + 999)
    assert api.intraday(KEY, elapsed + 1000)
    for i in range(498):
        assert budget.reserve("GET", "full_quote", 1, 7000 + i * 100)
    assert not budget.reserve("GET", "full_quote", 1, 58000)


def test_budget_defer_preserves_reply_and_restart_quarantine():
    b = ReadBudget()
    api = MockClient((OK,), budget=b)
    for _ in range(50):
        assert b.reserve("GET", "minute_history", 1, 0)
    with pytest.raises(MockError, match="DEFER"):
        api.intraday(KEY, 999)
    api.restart(1000)
    with pytest.raises(MockError, match="DEFER"):
        api.intraday(KEY, 1800999)
    assert api.intraday(KEY, 1801000)


@pytest.mark.parametrize(
    "change",
    [
        {"body": b'{"status":"success","status":"error"}'},
        {"body": b'{"data":NaN}'},
        {"body": b'{"data":"sensitive"'},
        {"body": b"\xff"},
        {"body": b" " * 2000001},
        {"content_type": "text/html"},
        {"received_at": C.start_at},
        {"received_at": C.available_at.replace(tzinfo=None)},
        {"received_at": C.available_at + timedelta(days=1)},
    ],
    ids=["duplicates", "nan", "broken", "encoding", "oversize", "mime", "open", "naive", "stale"],
)
def test_invalid_envelopes(change):
    with pytest.raises(MockError, match="INVALID_RESPONSE") as exc:
        client(replace(OK, **change)).intraday(KEY, 0)
    assert exc.value.__context__ is None


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [ROW, ROW],
        [ROW[:-1]],
        [[*ROW[:-1], 1]],
        [[*ROW[:5], 0, 0]],
        [[*ROW[:5], True, 0]],
        [[*ROW[:5], "859", 0]],
        [[ROW[0][:19], *ROW[1:]]],
        [[ROW[0], 99, 100, 101, 100, 2, 0]],
        [[ROW[0], "100", *ROW[2:]]],
    ],
)
def test_reject_batch(rows):
    with pytest.raises(MockError):
        client(replace(OK, body=body({"candles": rows}))).intraday(KEY, 0)


def test_quote_order_and_exact_coverage():
    a = {"instrument_token": "NSE_EQ|SYN_ALPHA", "last_price": 100.15}
    b = {"instrument_token": "NSE_EQ|SYN_BETA", "last_price": 99}
    uri = QUOTE + ",NSE_EQ%7CSYN_BETA"

    def read(rows):
        return client(replace(OK, expected_url=uri, body=body(rows))).quotes((KEY, "syn:BETA"), 0)

    assert read({"beta": b, "alpha": a}) == (
        (KEY, Decimal("100.15"), C.available_at),
        ("syn:BETA", Decimal(99), C.available_at),
    )
    for rows in ({"a": a}, {"a": a, "b": a}, {"a": a, "b": b, "c": a}):
        with pytest.raises(MockError):
            read(rows)
    for batch in [(), (KEY, KEY), (KEY,) * 501]:
        with pytest.raises(MockError):
            client().quotes(batch, 0)


def test_feed_uses_code_once_and_validates_plan():
    feed = MockFeed()
    assert feed.accept(GRANT, PLAN) == PLAN
    with pytest.raises(MockError, match="SPENT"):
        feed.accept(GRANT.replace("fixture-1", "fixture-3"), PLAN)
    with pytest.raises(ValueError):
        MockFeed().accept(GRANT, PLAN.model_copy(update={"sockets": PLAN.sockets * 3}))


@pytest.mark.parametrize(
    "uri",
    [
        GRANT.replace("wss:", "ws:"),
        GRANT.replace("feed.", "user@feed."),
        GRANT.replace("invalid", "invalid.example"),
        GRANT + "&code=sensitive",
        GRANT + "#x",
        GRANT + "\n",
    ],
)
def test_reject_signed_destinations(uri):
    with pytest.raises(MockError, match="DESTINATION") as exc:
        MockFeed().accept(uri, PLAN)
    assert uri not in str(exc.value)


def test_restart_cannot_backdate_quarantine():
    api = client(OK, OK)
    assert api.intraday(KEY, 2_000_000)
    with pytest.raises(MockError, match="INVALID_CLOCK"):
        api.restart(0)
    api.restart(2_000_001)
    with pytest.raises(MockError, match="DEFER"):
        api.intraday(KEY, 3_800_000)
    assert api.intraday(KEY, 3_800_001)


def test_fresh_mock_client_obeys_shared_budget(tmp_path):
    path = tmp_path / "mock.sqlite"
    first = ReadBudget(state_path=path)
    for _ in range(50):
        assert first.reserve("GET", "full_quote", 1, 0)
    api = MockClient((OK,), budget=ReadBudget(state_path=path))
    with pytest.raises(MockError, match="DEFER"):
        api.intraday(KEY, 999)
    assert api.intraday(KEY, 1000)
