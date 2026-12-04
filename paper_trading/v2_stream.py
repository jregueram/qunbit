"""Public best-bid/offer stream. Four latest quotes are kept in a bounded cache."""

import json
import threading
import time
from collections import deque
from datetime import datetime

from paper_trading.v2_market import PAIRS, Book, D, PublicBooks, stamp

WS_SOURCE = "Kraken · WebSocket v2 · mejor oferta y demanda en CHF"
PUBLIC_SOURCES = (WS_SOURCE, PublicBooks.source + " · REST", PublicBooks.source)


class StreamingBooks(PublicBooks):
    def __init__(self):
        self.source = PublicBooks.source + " · REST"
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread = None
        self.changed = threading.Event()
        self._quotes = {}
        self._connected = False
        self._last_frame = None
        self._last_event = None
        self._events = 0
        self._error = None

    def begin(self):
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="qunbit-public-ws", daemon=True
        )
        self._thread.start()

    def close(self):
        self._stop.set()
        if self._thread:
            self._thread.join()

    def _run(self):
        try:
            from websockets.sync.client import connect
        except ImportError:
            with self._lock:
                self._error = "WebSocket no instalado; REST público"
            return
        delay = 1
        syms = [a + "/CHF" for a in PAIRS]
        while not self._stop.is_set():
            try:
                with connect(
                    "wss://ws.kraken.com/v2",
                    open_timeout=4,
                    close_timeout=1,
                    max_size=200_000,
                    max_queue=32,
                    ping_interval=15,
                    ping_timeout=5,
                ) as conn:
                    conn.send(
                        json.dumps(
                            {
                                "method": "subscribe",
                                "params": {
                                    "channel": "ticker",
                                    "symbol": syms,
                                    "event_trigger": "bbo",
                                    "snapshot": True,
                                },
                            }
                        )
                    )
                    with self._lock:
                        self._connected = True
                        self._error = None
                        self._last_frame = time.time()
                    while not self._stop.is_set():
                        try:
                            frame = conn.recv(timeout=1)
                        except TimeoutError:
                            with self._lock:
                                lag = time.time() - self._last_frame
                            if lag > 5:
                                raise TimeoutError("Flujo sin datos ni heartbeat")
                            continue
                        message = json.loads(frame, parse_float=D)
                        if message.get("success") is False:
                            raise ValueError("Suscripción rechazada")
                        self._on_frame(message, time.time())
                        delay = 1
            except Exception as exc:  # noqa: BLE001 - reconnect on socket, framing or validation failure
                with self._lock:
                    self._error = type(exc).__name__
            finally:
                with self._lock:
                    self._connected = False
                    self._quotes.clear()
            if self._stop.wait(delay):
                break
            delay = min(30, delay * 2)

    def _on_frame(self, message, received_at):
        with self._lock:
            self._last_frame = received_at
            if message.get("channel") != "ticker":
                return
            for event in message["data"]:
                pair = event["symbol"].split("/")
                if len(pair) != 2 or pair[0] not in PAIRS or pair[1] != "CHF":
                    continue
                asset = pair[0]
                t = datetime.fromisoformat(event["timestamp"])
                if t.utcoffset() is None:
                    raise ValueError("Evento sin huso horario")
                ts = t.timestamp()
                recent = self._quotes.setdefault(asset, deque(maxlen=128))
                if recent and ts < recent[-1].bid_at:
                    continue
                if ts > received_at + 1:
                    raise ValueError("Evento posterior al reloj local")
                recent.append(
                    Book(
                        D(str(event["bid"])),
                        D(str(event["ask"])),
                        D(str(event["bid_qty"])),
                        D(str(event["ask_qty"])),
                        ts,
                        ts,
                        received_at,
                    )
                )
                self._last_event = (
                    ts if self._last_event is None else max(ts, self._last_event)
                )
                self._events += 1
                self.changed.set()

    def latest(self):
        now = time.time()
        with self._lock:
            if (
                self._connected
                and self._last_frame
                and 0 <= now - self._last_frame <= 5
                and self._quotes.keys() == PAIRS.keys()
            ):
                usable = {
                    a: next((b for b in reversed(queue) if b.current(now)), None)
                    for a, queue in self._quotes.items()
                }
                if all(usable.values()):
                    self.source = WS_SOURCE
                    return usable
        return None

    def snapshot(self):
        books = self.latest()
        if books:
            return books
        self.source = PublicBooks.source + " · REST"
        return super().snapshot()

    def health(self):
        with self._lock:
            return {
                "websocket_connected": self._connected,
                "events_received": self._events,
                "last_frame_at": stamp(self._last_frame) if self._last_frame else None,
                "last_event_at": stamp(self._last_event) if self._last_event else None,
                "websocket_error": self._error,
            }
