"""The notification bus (overwatch#33, brick-k8s-config#46): every feed's
heads-up as events on Kafka's `notifications` topic, for every subscriber
(brick9000's board, brick1982's panel, whatever comes next).

One pod follows every feed, as the web pods do, and turns each feed's panel
headline (panel.py) into events: severity 2 (heads up) fires at warning, 3 (a
threat or a fault) at critical, and back under 2 it's resolved. Kind
`security.<feed>`, subject `overwatch/<feed>`, source `overwatch`, so a
firing and its resolve share one key. While firing, a new severity or line
sends the event again. At start, a feed that isn't heads up sends a resolved:
a resolve missed while this pod was away doesn't stay firing on the board.
A feed that's unreachable sends nothing: whether it's clear isn't known.

An event Kafka doesn't take is sent again on the feed's next change (the
feeds change every few seconds). Kafka through the cluster's plain listener
(KAFKA_BOOTSTRAP), as the Alertmanager bridge does.

    GET /health   the process is up
    GET /ready    has heard from the first feed
    GET /metrics  overwatch_bus_events_total{feed,state}, overwatch_bus_failures_total
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import brick_observe
from brick_observe import notify
from prometheus_client import CollectorRegistry, Counter

from . import metrics
from .hub import Hub
from .web import Relay

log = brick_observe.get_logger(__name__)

FIRING_AT = 2  # panel.py's severities: 2 heads up (unusual), 3 heads up (a threat or a fault)
SEVERITY = {2: "warning", 3: "critical"}
LINK = "https://overwatch.brick.nozdormu.cloud"
UNTOLD = object()  # a feed the bus has heard nothing about since the start


def event(feed: str, headline: dict, link: str = LINK) -> notify.Event:
    """A feed's heads-up headline as a firing event."""
    word, line = headline.get("word", "HEADS UP"), headline.get("line", "")
    return notify.Event(
        source="overwatch",
        kind=f"security.{feed}",
        severity=SEVERITY[min(headline["severity"], 3)],
        subject=f"overwatch/{feed}",
        text=f"{word}: {line}" if line else word,
        link=link,
    )


class Publisher:
    """What each feed last told the bus, and the sending. `send` takes an
    event and returns whether Kafka took it."""

    def __init__(
        self, send: Callable[[notify.Event], bool], link: str = LINK, registry: CollectorRegistry | None = None
    ):
        self.send, self.link = send, link
        self._told: dict[str, notify.Event | None] = {}  # feed: its firing event, or None once resolved
        self._lock = threading.Lock()  # each feed's thread calls update()
        registry = registry or CollectorRegistry()
        self.events = Counter(
            "overwatch_bus_events", "Events Kafka took, by feed and state", ["feed", "state"], registry=registry
        )
        self.failures = Counter(
            "overwatch_bus_failures", "Events Kafka didn't take (sent again on the next change)", registry=registry
        )
        self.registry = registry

    def update(self, feed: str, state: dict | None) -> None:
        """A feed's latest state (None: unreachable, so nothing is known)."""
        headline = ((state or {}).get("panel") or {}).get("headline")
        if headline is None:
            return
        with self._lock:
            told = self._told.get(feed, UNTOLD)
            if headline.get("severity", 0) >= FIRING_AT:
                firing = event(feed, headline, self.link)
                if not isinstance(told, notify.Event) or (told.severity, told.text) != (firing.severity, firing.text):
                    self._tell(feed, firing, firing)
            elif told is not None:  # firing, or untold: a resolve missed while away
                gone = told if isinstance(told, notify.Event) else event(feed, {"severity": FIRING_AT}, self.link)
                self._tell(feed, gone.resolved(headline.get("word") or "ALL CLEAR"), None)

    def _tell(self, feed: str, sent: notify.Event, remember: notify.Event | None) -> None:
        if self.send(sent):
            self._told[feed] = remember
            self.events.labels(feed=feed, state=sent.state).inc()
            log.info("bus event", feed=feed, state=sent.state, severity=sent.severity, text=sent.text)
        else:
            self.failures.inc()


def kafka_sender(producer: notify.Producer) -> Callable[[notify.Event], bool]:
    """Send one event and wait for Kafka to take it."""

    def send(e: notify.Event) -> bool:
        failed = producer.failed
        producer.send(e)
        return producer.flush() == 0 and producer.failed == failed

    return send


def make_server(relay: Relay, publisher: Publisher, host: str, port: int) -> ThreadingHTTPServer:
    class Handler(brick_observe.httpserver.Observed, BaseHTTPRequestHandler):
        metrics_registry = publisher.registry

        def do_GET(self):
            if self.path == "/health":
                self._send(200, b"ok\n")
            elif self.path == "/ready":
                self._send(*((200, b"ready\n") if relay.ready else (503, b"no feed data yet\n")))
            elif self.path == "/metrics":
                self._send(200, metrics.render(publisher.registry), metrics.CONTENT_TYPE_LATEST)
            else:
                self._send(404, b"not found\n")

        def _send(self, code: int, body: bytes, ctype: str = "text/plain; charset=utf-8"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return ThreadingHTTPServer((host, port), Handler)


class BusRelay(Relay):
    """The web pods' relay, each change handed to the publisher, feed by feed."""

    def __init__(self, feeds: list[tuple[str, str]], publisher: Publisher, **kw):
        self.publisher = publisher
        super().__init__(feeds, Hub(), **kw)

    def publish(self) -> None:
        for f in self.feeds or ():
            if not f.error:
                self.publisher.update(f.name, f.scanner)


def main(host: str, port: int, feeds: list[tuple[str, str]], bootstrap: str, link: str = LINK) -> None:
    producer = notify.Producer(notify.kafka_config(bootstrap), timeout=5.0)
    publisher = Publisher(kafka_sender(producer), link)
    relay = BusRelay(feeds, publisher)
    threading.Thread(target=relay.run, daemon=True).start()
    log.info("bus listening", host=host, port=port, feeds=[f.name for f in relay.feeds], bootstrap=bootstrap)
    make_server(relay, publisher, host, port).serve_forever()
