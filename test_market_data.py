"""Pruebas de protocolo y estado; no abren sockets ni consultan MEXC."""

import asyncio
import json
import math
import time
from collections import deque
from datetime import datetime, timezone

import pytest

from comun.base_datos import Database
from servicios.market_data import (
    MarketDataEngine,
    MarketDataError,
    SymbolState,
    _WRAPPER_CLASS,
    build_market_selection_report,
    decode_kline_frame,
    select_liquid_spot_pairs,
)


@pytest.fixture
def database(tmp_path):
    db = Database(tmp_path / "market_test.db")
    db.initialize()
    return db


def _catalog(count=30):
    symbols = []
    tickers = []
    for index in range(count):
        base = f"COIN{index:02d}"
        symbol = f"{base}USDT"
        symbols.append({
            "symbol": symbol,
            "baseAsset": base,
            "quoteAsset": "USDT",
            "status": "ENABLED",
            "isSpotTradingAllowed": True,
            "tradeSideType": "1",
        })
        tickers.append({
            "symbol": symbol,
            "lastPrice": "2",
            "volume": str(2_000_000 + index),
            "quoteVolume": str(2_000_000 + index),
        })
    return {"symbols": symbols}, tickers


def test_selects_top_30_real_catalog_candidates_and_filters_invalid_pairs():
    exchange_info, tickers = _catalog(35)
    exchange_info["symbols"].extend([
        {"symbol": "USDTUSDT", "baseAsset": "USDT", "quoteAsset": "USDT",
         "status": "ENABLED", "isSpotTradingAllowed": True},
        {"symbol": "PAUSEDUSDT", "baseAsset": "PAUSED", "quoteAsset": "USDT",
         "status": "2", "isSpotTradingAllowed": True},
        {"symbol": "DISALLOWEDUSDT", "baseAsset": "DISALLOWED", "quoteAsset": "USDT",
         "status": "ENABLED", "isSpotTradingAllowed": False},
    ])
    tickers.append({"symbol": "USDTUSDT", "lastPrice": "1", "volume": "999999999",
                    "quoteVolume": "999999999"})

    selected = select_liquid_spot_pairs(exchange_info, tickers)

    assert len(selected) == 30
    assert selected[0] == "COIN34USDT"
    assert "USDTUSDT" not in selected
    assert "PAUSEDUSDT" not in selected
    assert "DISALLOWEDUSDT" not in selected


def test_uses_quote_volume_fallback_and_rejects_insufficient_eligible_assets():
    exchange_info, tickers = _catalog(25)
    for ticker in tickers:
        ticker["quoteVolume"] = None
    selected = select_liquid_spot_pairs(exchange_info, tickers)
    assert len(selected) == 25

    with pytest.raises(MarketDataError, match="solo ofreció"):
        select_liquid_spot_pairs(exchange_info, tickers, min_quote_volume=1e20)


def _kline_frame(symbol="BTCUSDT", price="68123.45", send_time=None, window_start=None):
    if send_time is None:
        send_time = int(datetime.now(timezone.utc).timestamp() * 1000)
    if window_start is None:
        window_start = (send_time // 1000 // 60) * 60
    wrapper = _WRAPPER_CLASS()
    wrapper.channel = f"spot@public.kline.v3.api.pb@{symbol}@Min1"
    wrapper.symbol = symbol
    wrapper.sendTime = send_time
    kline = wrapper.publicSpotKline
    kline.interval = "Min1"
    kline.windowStart = window_start
    kline.openingPrice = price
    kline.closingPrice = price
    kline.highestPrice = price
    kline.lowestPrice = price
    kline.volume = "12.5"
    kline.amount = "851543.125"
    kline.windowEnd = window_start + 60
    return wrapper.SerializeToString()


def test_decodes_official_kline_protobuf_wire_fields():
    update = decode_kline_frame(_kline_frame())
    assert update.symbol == "BTCUSDT"
    assert update.interval == "Min1"
    assert update.price == pytest.approx(68123.45)
    assert update.exchange_time_utc.endswith("Z")
    assert update.window_end == update.window_start + 60


def test_rejects_invalid_protobuf_or_nonpositive_price():
    with pytest.raises(MarketDataError):
        decode_kline_frame(b"not protobuf")
    with pytest.raises(MarketDataError):
        decode_kline_frame(_kline_frame(price="nan"))


def test_market_update_persists_latest_price_and_actual_connection_state(database):
    engine = MarketDataEngine(database)
    engine.symbols = ["BTCUSDT"]
    engine.states = {"BTCUSDT": SymbolState("BTCUSDT", status="subscribed")}
    engine._channel_to_symbol = {engine.channel_for("BTCUSDT"): "BTCUSDT"}

    update = asyncio.run(engine.process_frame(_kline_frame()))

    assert update is not None
    state = engine.status_snapshot()["symbols"]["BTCUSDT"]
    assert state["connected"] is True
    assert state["status"] == "connected"
    assert state["updates_per_second"] == 0
    quote = database.get_latest_market_prices(["BTCUSDT"])["BTCUSDT"]
    assert quote["price"] == pytest.approx(68123.45)
    assert quote["source"] == "MEXC_SPOT_WS"
    persisted = database.get_market_statuses()["BTCUSDT"]
    assert persisted["connected"] is True
    assert persisted["last_update_utc"].endswith("Z")


def test_symbol_without_update_is_stale_not_connected_and_does_not_block_others(database):
    engine = MarketDataEngine(database, stale_after_seconds=2)
    engine._socket_connected = True
    engine.states = {
        "BTCUSDT": SymbolState("BTCUSDT", status="connected", connected=True,
                               last_price=1.0, _last_receive_monotonic=10.0),
        "ETHUSDT": SymbolState("ETHUSDT", status="connected", connected=True,
                               last_price=2.0, _last_receive_monotonic=19.5),
    }

    asyncio.run(engine.mark_stale_symbols(now_monotonic=20.0))

    assert engine.states["BTCUSDT"].status == "stale"
    assert engine.states["BTCUSDT"].connected is False
    assert engine.states["ETHUSDT"].status == "connected"
    assert engine.states["ETHUSDT"].connected is True


def test_simulated_system_suspend_invalidates_quotes_and_receive_metrics(database):
    engine = MarketDataEngine(database, suspend_clock_drift_seconds=5)
    engine._socket_connected = True
    state = SymbolState(
        "BTCUSDT", status="connected", connected=True, transport_connected=True,
        data_quality_status="FRESH", last_price=100.0,
        last_update_utc="2026-11-24T10:00:00Z", received_at_utc="2026-11-24T10:00:00Z",
        _last_receive_monotonic=100.0,
    )
    state._update_times.extend([99.0, 100.0])
    state._interval_samples.append(1.0)
    state.update_count_window = 2
    state.updates_per_second = 1.0
    engine.states = {"BTCUSDT": state}
    engine._last_clock_sample = (1_000.0, 100.0)

    async def simulate_wake():
        detected = await engine._check_for_suspend(wall_time=1_360.0, monotonic_time=105.0)
        return detected, engine.status_snapshot()["symbols"]["BTCUSDT"]

    detected, quote_state = asyncio.run(simulate_wake())

    assert detected is True
    assert quote_state["data_quality_status"] == "DISCONNECTED"
    assert quote_state["connected"] is False
    assert quote_state["transport_connected"] is False
    assert quote_state["last_price"] == pytest.approx(100.0)  # se conserva la última cotización histórica
    assert quote_state["last_update_age_seconds"] is None
    assert quote_state["frame_count_window"] == 0
    assert engine.states["BTCUSDT"]._last_receive_monotonic is None
    assert any(row["event_type"] == "system_clock_discontinuity"
               for row in database.list_market_data_events(limit=20))


def test_clock_sampling_does_not_flag_normal_or_small_ntp_adjustments(database):
    engine = MarketDataEngine(database, suspend_clock_drift_seconds=5)
    assert engine._sample_clock_discontinuity(wall_time=100.0, monotonic_time=50.0) is None
    assert engine._sample_clock_discontinuity(wall_time=102.0, monotonic_time=52.0) is None
    assert engine._sample_clock_discontinuity(wall_time=104.0, monotonic_time=54.0) is None


def test_restored_quote_is_not_misreported_as_connected(database):
    database.record_market_update(
        "BTCUSDT", 100, timestamp="2026-11-19T00:00:00Z",
        received_at="2026-11-19T00:00:00Z", details={"updates_per_second": 1.0},
    )
    engine = MarketDataEngine(database)
    engine._install_symbols(["BTCUSDT"])
    state = engine.states["BTCUSDT"]
    assert state.last_price == pytest.approx(100)
    assert state.connected is False
    assert state.status == "disconnected"


def test_universe_excludes_gold_and_leveraged_but_does_not_guess_bulla_classification():
    info, tickers = _catalog(30)
    excluded = [
        ("GOLD(PAXG)USDT", "GOLD(PAXG)"), ("GOLD(XAUT)USDT", "GOLD(XAUT)"),
        ("BTC3LUSDT", "BTC3L"),
    ]
    for symbol, base in excluded + [("BULLAUSDT", "BULLA"), ("TRUMPUSDT", "TRUMP")]:
        info["symbols"].append({"symbol": symbol, "baseAsset": base, "quoteAsset": "USDT",
                                "status": "ENABLED", "isSpotTradingAllowed": True})
        tickers.append({"symbol": symbol, "lastPrice": "1", "volume": "5000000",
                        "quoteVolume": "5000000"})
    selected, decisions = build_market_selection_report(info, tickers)
    by_symbol = {row["symbol"]: row for row in decisions}
    assert all(symbol not in selected for symbol, _ in excluded)
    assert by_symbol["GOLD(PAXG)USDT"]["reason"] == "activo_tokenizado_de_oro"
    assert by_symbol["GOLD(XAUT)USDT"]["reason"] == "activo_tokenizado_de_oro"
    assert by_symbol["BTC3LUSDT"]["reason"] == "token_apalancado_o_direccional"
    # BULLA is treated according to the exchange's spot metadata/liquidity;
    # selection is never forced by its name alone.
    assert by_symbol["BULLAUSDT"]["selected"] is True
    assert by_symbol["TRUMPUSDT"]["selected"] is True


def test_late_and_out_of_order_events_do_not_replace_latest_price(database):
    engine = MarketDataEngine(database, max_event_age_seconds=60)
    engine.symbols = ["BTCUSDT"]
    engine.states = {"BTCUSDT": SymbolState("BTCUSDT", status="subscribed")}
    engine._channel_to_symbol = {engine.channel_for("BTCUSDT"): "BTCUSDT"}
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    assert asyncio.run(engine.process_frame(_kline_frame(send_time=now_ms)))
    assert asyncio.run(engine.process_frame(_kline_frame(price="1", send_time=now_ms - 120_000))) is None
    assert engine.states["BTCUSDT"].data_quality_status == "STALE"
    assert asyncio.run(engine.process_frame(_kline_frame(price="2", send_time=now_ms - 1))) is None
    assert database.get_latest_market_prices(["BTCUSDT"])["BTCUSDT"]["price"] == pytest.approx(68123.45)


def test_exchange_and_receive_timestamps_are_utc_and_coherent(database):
    engine = MarketDataEngine(database)
    engine.symbols = ["BTCUSDT"]
    engine.states = {"BTCUSDT": SymbolState("BTCUSDT", status="subscribed")}
    engine._channel_to_symbol = {engine.channel_for("BTCUSDT"): "BTCUSDT"}
    asyncio.run(engine.process_frame(_kline_frame()))
    state = engine.states["BTCUSDT"]
    exchange_time = datetime.fromisoformat(state.last_update_utc.replace("Z", "+00:00"))
    received_time = datetime.fromisoformat(state.received_at_utc.replace("Z", "+00:00"))
    assert exchange_time.tzinfo == timezone.utc
    assert received_time.tzinfo == timezone.utc
    assert abs(state.event_lag_seconds) < 5
    assert state.event_lag_seconds == pytest.approx((received_time - exchange_time).total_seconds(), abs=1)


def test_insufficient_universe_still_persists_rejection_reasons(database):
    info, tickers = _catalog(3)
    engine = MarketDataEngine(database)
    with pytest.raises(MarketDataError, match="solo ofreció"):
        engine.discover_symbols_from_payloads(info, tickers)
    assert len(database.get_market_selection()) == 3


def test_server_ping_gets_pong_reply(database):
    class Socket:
        sent = []
        async def send(self, payload):
            self.sent.append(json.loads(payload))
    engine = MarketDataEngine(database)
    socket = Socket()
    engine._active_ws = socket
    asyncio.run(engine.process_frame('{"method":"PING"}'))
    assert socket.sent == [{"method": "PONG"}]


def test_interval_metrics_use_bounded_window_and_percentiles(database):
    engine = MarketDataEngine(database)
    engine.symbols = ["BTCUSDT"]
    engine.states = {"BTCUSDT": SymbolState("BTCUSDT", status="subscribed")}
    engine._channel_to_symbol = {engine.channel_for("BTCUSDT"): "BTCUSDT"}
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    for offset in (0, 20, 60, 120):
        assert asyncio.run(engine.process_frame(
            _kline_frame(send_time=now_ms + offset)
        )) is not None
        time.sleep(0.002)
    state = engine.states["BTCUSDT"]
    assert len(state._interval_samples) == 3
    assert state.average_interval_seconds > 0
    assert state.median_interval_seconds > 0
    assert state.p95_interval_seconds >= state.median_interval_seconds
    assert state.p99_interval_seconds >= state.p95_interval_seconds
    assert state.max_interval_seconds >= state.p99_interval_seconds
    state._interval_samples = deque([1.0] * 700, maxlen=600)
    assert len(state._interval_samples) == 600


def test_subscription_ack_positive_and_negative_are_traced(database):
    engine = MarketDataEngine(database)
    engine.symbols = ["BTCUSDT"]
    engine.states = {"BTCUSDT": SymbolState("BTCUSDT")}
    channel = engine.channel_for("BTCUSDT")
    engine._channel_to_symbol = {channel: "BTCUSDT"}
    asyncio.run(engine.process_frame(json.dumps({"id": 17, "code": 0, "msg": channel})))
    state = engine.states["BTCUSDT"]
    assert state.subscription_status == "acknowledged"
    assert state.subscription_ack_id == 17
    assert state.subscription_ack_at_utc.endswith("Z")
    assert database.list_market_data_events(symbol="BTCUSDT")[0]["event_type"] == "subscription_acknowledged"

    asyncio.run(engine.process_frame(json.dumps({"id": 18, "code": 30001,
                                                   "msg": f"subscription failed: {channel}"})))
    assert state.subscription_status == "rejected"
    assert state.data_quality_status == "DISCONNECTED"
    assert database.list_market_data_events(symbol="BTCUSDT")[0]["event_type"] == "subscription_rejected"


def test_quality_classification_distinguishes_fresh_low_stale_and_disconnected(database):
    engine = MarketDataEngine(database, stale_after_seconds=5, adaptive_min_intervals=3)
    engine._socket_connected = True
    engine.states = {"BTCUSDT": SymbolState("BTCUSDT", _last_receive_monotonic=99.0)}
    asyncio.run(engine.mark_stale_symbols(now_monotonic=100.0))
    state = engine.states["BTCUSDT"]
    assert state.data_quality_status == "FRESH"
    assert state.connected is True

    state._interval_samples.extend([10.0, 10.0, 10.0])
    state.p95_interval_seconds = 10.0
    state.market_activity_confirmed = True
    state._last_receive_monotonic = 90.0
    asyncio.run(engine.mark_stale_symbols(now_monotonic=100.0))
    assert state.data_quality_status == "LOW_ACTIVITY"
    assert state.connected is False
    assert state.status == "low_activity"

    state.market_activity_confirmed = False
    state._last_receive_monotonic = 80.0
    asyncio.run(engine.mark_stale_symbols(now_monotonic=100.0))
    assert state.data_quality_status == "STALE"
    assert state.connected is False

    engine._socket_connected = False
    asyncio.run(engine.mark_stale_symbols(now_monotonic=101.0))
    assert state.data_quality_status == "DISCONNECTED"
    assert state.transport_connected is False
    events = database.list_market_data_events(symbol="BTCUSDT", limit=20)
    assert sum(event["event_type"] == "symbol_quality_transition" for event in events) >= 4


def test_ack_and_reconnection_counters_are_in_status_snapshot(database):
    engine = MarketDataEngine(database)
    engine.session_id = "fixture-session"
    engine.connection_count = 2
    engine.reconnect_count = 1
    engine._socket_connected = True
    snapshot = engine.status_snapshot()
    assert snapshot["session_id"] == "fixture-session"
    assert snapshot["connection_count"] == 2
    assert snapshot["reconnect_count"] == 1
    assert snapshot["transport_connected"] is True


def test_sqlite_failure_is_reported_without_stopping_frame_processing(database, monkeypatch):
    engine = MarketDataEngine(database)
    engine.symbols = ["BTCUSDT"]
    engine.states = {"BTCUSDT": SymbolState("BTCUSDT", status="subscribed")}
    engine._channel_to_symbol = {engine.channel_for("BTCUSDT"): "BTCUSDT"}
    def fail(*args, **kwargs):
        raise OSError("disk unavailable")
    monkeypatch.setattr(database, "record_market_update", fail)
    result = asyncio.run(engine.process_frame(_kline_frame()))
    assert result is not None
    assert engine.states["BTCUSDT"].connected is True
    assert "SQLite" in engine.states["BTCUSDT"].persistence_error


def test_subscription_payload_respects_exchange_limit(database):
    engine = MarketDataEngine(database)
    engine.symbols = [f"COIN{i:02d}USDT" for i in range(30)]
    payload = engine.subscription_payload()
    assert len(payload["params"]) == 30


def test_universe_refresh_is_independent_and_does_not_replace_live_symbols_early(database):
    new_info, new_tickers = _catalog(25)
    for index, item in enumerate(new_info["symbols"]):
        item["symbol"] = f"ALT{index:02d}USDT"
        item["baseAsset"] = f"ALT{index:02d}"
    for index, item in enumerate(new_tickers):
        item["symbol"] = f"ALT{index:02d}USDT"

    calls = []

    def rest(url):
        calls.append(url)
        return new_info if "exchangeInfo" in url else new_tickers

    engine = MarketDataEngine(database, rest_json=rest,
                              universe_refresh_interval_seconds=0.001)
    engine._install_symbols([f"COIN{i:02d}USDT" for i in range(25)])

    asyncio.run(engine._refresh_universe_once())

    assert len(calls) == 2  # exchangeInfo + ticker; el WebSocket no realiza estas llamadas
    assert engine.symbols == [f"COIN{i:02d}USDT" for i in range(25)]
    assert set(engine._pending_symbols or []) == {f"ALT{i:02d}USDT" for i in range(25)}
    assert engine._universe_refresh_event.is_set()


def test_selection_reasons_are_persisted(database):
    info, tickers = _catalog(25)
    engine = MarketDataEngine(database)
    engine.discover_symbols_from_payloads(info, tickers)
    rows = database.get_market_selection()
    assert len(rows) == 25
    assert all(row["selected"] for row in rows)
    assert all(row["reason"].startswith("seleccionado_rank_liquidez") for row in rows)


def test_open_position_ethfi_is_prioritized_outside_top_30(database):
    info, tickers = _catalog(35)
    ethfi = {"symbol": "ETHFIUSDT", "baseAsset": "ETHFI", "quoteAsset": "USDT",
             "status": "ENABLED", "isSpotTradingAllowed": True, "tradeSideType": "1"}
    info["symbols"].append(ethfi)
    tickers.append({"symbol": "ETHFIUSDT", "lastPrice": "1.5", "volume": "1",
                    "quoteVolume": "1"})
    database.initialize_account(1_000)
    database.buy("ETHFIUSDT", 1, 1)

    engine = MarketDataEngine(database)
    selected = engine.discover_symbols_from_payloads(info, tickers)

    assert len(selected) == 30
    assert selected[0] == "ETHFIUSDT"
    assert "COIN05USDT" not in selected  # el más débil del top liquidez deja un slot
    assert len(selected) == len(set(selected))
    ethfi_decision = next(row for row in database.get_market_selection()
                          if row["symbol"] == "ETHFIUSDT")
    assert ethfi_decision["selected"] == 1
    assert ethfi_decision["reason"] == "prioridad_posicion_abierta"


def test_all_open_symbols_are_prioritized_once_and_universe_stays_within_30():
    info, tickers = _catalog(35)
    ethfi = {"symbol": "ETHFIUSDT", "baseAsset": "ETHFI", "quoteAsset": "USDT",
             "status": "ENABLED", "isSpotTradingAllowed": True, "tradeSideType": "1"}
    info["symbols"].append(ethfi)
    tickers.append({"symbol": "ETHFIUSDT", "lastPrice": "1.5", "volume": "1",
                    "quoteVolume": "1"})

    selected, decisions = build_market_selection_report(
        info, tickers, priority_symbols=["ETHFIUSDT", "ETHFIUSDT"]
    )

    assert selected.count("ETHFIUSDT") == 1
    assert len(selected) == 30
    assert len(selected) == len(set(selected))
    assert sum(bool(row["selected"]) for row in decisions) == 30


def test_open_positions_over_subscription_limit_are_rejected_explicitly():
    info, tickers = _catalog(35)
    priorities = [f"COIN{i:02d}USDT" for i in range(31)]
    with pytest.raises(MarketDataError, match="31 posiciones abiertas.*máximo de 30"):
        build_market_selection_report(info, tickers, priority_symbols=priorities)


def test_universe_reconnect_subscribes_and_acks_priority_position(database):
    info, tickers = _catalog(35)
    info["symbols"].append({"symbol": "ETHFIUSDT", "baseAsset": "ETHFI",
                            "quoteAsset": "USDT", "status": "ENABLED",
                            "isSpotTradingAllowed": True, "tradeSideType": "1"})
    tickers.append({"symbol": "ETHFIUSDT", "lastPrice": "1.5", "volume": "1",
                    "quoteVolume": "1"})
    database.initialize_account(1_000)
    database.buy("ETHFIUSDT", 1, 1)
    old_info, _ = _catalog(25)
    old_symbols = [row["symbol"] for row in old_info["symbols"]]
    stop_event = asyncio.Event()
    sockets = []

    class FakeSocket:
        def __init__(self, index):
            self.index = index
            self.sent = []
            self.frames = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def send(self, payload):
            message = json.loads(payload)
            self.sent.append(message)
            if self.index == 0 and message.get("method") == "SUBSCRIPTION":
                await engine._refresh_universe_once()
            elif self.index == 1 and message.get("method") == "SUBSCRIPTION":
                self.frames = [json.dumps({
                    "code": 0, "msg": channel, "id": index + 1,
                }) for index, channel in enumerate(message["params"])]

        async def close(self):
            return None

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self.frames:
                frame = self.frames.pop(0)
                if not self.frames:
                    await asyncio.sleep(0)
                    stop_event.set()
                return frame
            if self.index == 0:
                await asyncio.sleep(0.01)
                raise StopAsyncIteration
            await asyncio.sleep(0.01)
            raise StopAsyncIteration

    def rest(url):
        return info if url.endswith("exchangeInfo") else tickers

    def connector(*args, **kwargs):
        socket = FakeSocket(len(sockets))
        sockets.append(socket)
        return socket

    engine = MarketDataEngine(database, rest_json=rest, websocket_connector=connector,
                              heartbeat_interval_seconds=60)
    engine._install_symbols(old_symbols)
    asyncio.run(engine.run_forever(stop_event))

    assert len(sockets) == 2
    second_subscription = sockets[1].sent[0]["params"]
    assert len(second_subscription) == 30
    assert len(second_subscription) == len(set(second_subscription))
    assert engine.reconnect_count == 1
    assert "ETHFIUSDT" in engine.symbols
    assert engine.states["ETHFIUSDT"].subscription_status == "acknowledged"
    events = database.list_market_data_events(symbol="ETHFIUSDT")
    assert any(event["event_type"] == "subscription_acknowledged" for event in events)
    assert any(event["event_type"] == "market_universe_refresh_pending"
               for event in database.list_market_data_events(limit=1_000))


def test_simulated_websocket_disconnect_reconnect_and_controlled_stop(database):
    info, tickers = _catalog(25)
    stop_event = asyncio.Event()
    class FakeSocket:
        def __init__(self, session):
            self.session = session
            self.sent = []
            self.closed = False
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            self.closed = True
        async def send(self, payload):
            self.sent.append(json.loads(payload))
        async def close(self):
            self.closed = True
        def __aiter__(self):
            return self
        async def __anext__(self):
            if self.session == 0:
                self.session = -1
                return _kline_frame(symbol="COIN00USDT")
            if self.session == 1:
                self.session = -1
                return _kline_frame(symbol="COIN00USDT")
            if self.session == -1:
                self.session = -2
                if len(sockets) > 1:
                    stop_event.set()
                await asyncio.sleep(0)
            raise StopAsyncIteration
    sockets = []
    rest_calls = []
    reconciliations = []
    def connector(*args, **kwargs):
        socket = FakeSocket(0 if not sockets else 1)
        sockets.append(socket)
        return socket
    def rest(url):
        rest_calls.append(url)
        return info if url.endswith("exchangeInfo") else tickers
    engine = MarketDataEngine(database, rest_json=rest, websocket_connector=connector,
                              heartbeat_interval_seconds=60)
    engine.set_reconnect_handler(lambda symbols: reconciliations.append(list(symbols)))
    asyncio.run(engine.run_forever(stop_event))
    assert len(sockets) == 2
    assert len(rest_calls) == 2  # el retry reutiliza el último universo REST válido
    assert reconciliations == [engine.symbols]
    assert all(len(json.loads(item)["params"]) == 25 for item in [
        json.dumps(sockets[0].sent[0]), json.dumps(sockets[1].sent[0])
    ])
    assert engine.connection_status == "stopped"
    assert all(not state.connected for state in engine.states.values())
    assert engine.states["COIN00USDT"].status == "stopped"


def test_heartbeat_times_out_without_pong(database):
    class Socket:
        sent = []
        async def send(self, payload):
            self.sent.append(json.loads(payload))
    engine = MarketDataEngine(database, heartbeat_interval_seconds=0.001,
                              heartbeat_timeout_seconds=0.001)
    with pytest.raises(ConnectionError, match="PONG"):
        asyncio.run(engine._heartbeat(Socket()))


def test_minute_kline_is_open_until_a_later_window_arrives(database):
    engine = MarketDataEngine(database, future_clock_skew_seconds=60)
    engine.symbols = ["BTCUSDT"]
    engine.states = {"BTCUSDT": SymbolState("BTCUSDT", status="subscribed")}
    engine._channel_to_symbol = {engine.channel_for("BTCUSDT"): "BTCUSDT"}
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    minute = (now_ms // 60_000) * 60

    asyncio.run(engine.process_frame(_kline_frame(send_time=now_ms, window_start=minute)))
    assert database.get_candles("BTCUSDT", closed_only=True) == []
    assert database.get_open_candles(["BTCUSDT"])["BTCUSDT"]["closed"] == 0

    later_ms = (minute + 60) * 1000 + 1_000
    asyncio.run(engine.process_frame(_kline_frame(price="68130", send_time=later_ms,
                                                  window_start=minute + 60)))
    closed = database.get_candles("BTCUSDT", closed_only=True)
    assert len(closed) == 1
    assert closed[0]["timestamp"].endswith("Z")
    assert closed[0]["close"] == pytest.approx(68123.45)
    assert database.get_open_candles(["BTCUSDT"])["BTCUSDT"]["timestamp"] != closed[0]["timestamp"]


def test_recovered_open_candle_is_closed_when_new_minute_arrives(database):
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    minute = (now_ms // 60_000) * 60
    database.add_candle("BTCUSDT", "Min1", datetime.fromtimestamp(minute - 60, timezone.utc).isoformat(),
                        100, 105, 99, 103, 10, closed=False, source="MEXC_SPOT_WS")
    engine = MarketDataEngine(database)
    engine._install_symbols(["BTCUSDT"])
    assert engine._open_candles["BTCUSDT"]["close"] == pytest.approx(103)
    engine.states["BTCUSDT"].status = "subscribed"
    asyncio.run(engine.process_frame(_kline_frame(send_time=now_ms, window_start=minute)))
    closed = database.get_candles("BTCUSDT", closed_only=True)
    assert len(closed) == 1
    assert closed[0]["close"] == pytest.approx(103)

