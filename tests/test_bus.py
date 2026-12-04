import unittest
from types import SimpleNamespace

from brick_observe import notify

from overwatch import bus
from tests.helpers import get, serve


def state(severity: int, word: str = "HEADS UP", line: str = "1 × META DEVICE away from their owner, usually 0"):
    return {"panel": {"headline": {"severity": severity, "word": word, "line": line}}}


CLEAR = state(0, "ALL CLEAR", "Only the usual devices nearby.")


class Kafka:
    """Takes every event, or none while `down`."""

    def __init__(self):
        self.sent: list[notify.Event] = []
        self.down = False

    def __call__(self, event: notify.Event) -> bool:
        if self.down:
            return False
        self.sent.append(event)
        return True

    def told(self):
        return [(e.state, e.severity, e.kind, e.subject, e.text) for e in self.sent]


class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.kafka = Kafka()
        self.publisher = bus.Publisher(self.kafka)

    def test_a_heads_up_fires_once_and_resolves_on_all_clear(self):
        p = self.publisher
        p.update("scanner", state(2))
        p.update("scanner", state(2))  # unchanged: nothing more
        p.update("scanner", CLEAR)
        p.update("scanner", CLEAR)
        self.assertEqual(
            self.kafka.told(),
            [
                (
                    "firing",
                    "warning",
                    "security.scanner",
                    "overwatch/scanner",
                    "HEADS UP: 1 × META DEVICE away from their owner, usually 0",
                ),
                ("resolved", "warning", "security.scanner", "overwatch/scanner", "ALL CLEAR"),
            ],
        )
        firing, resolved = self.kafka.sent
        self.assertEqual(firing.key, resolved.key)
        self.assertEqual((firing.source, firing.link), ("overwatch", bus.LINK))

    def test_a_new_severity_or_line_is_sent_again(self):
        p = self.publisher
        p.update("wifi", state(2))
        p.update("wifi", state(3, line="Deauth flood (AP 1)"))
        p.update("wifi", state(3, line="Deauth flood (AP 1) · Evil twin (AP 2)"))
        self.assertEqual(
            [(s, sev, text) for s, sev, _, _, text in self.kafka.told()],
            [
                ("firing", "warning", "HEADS UP: 1 × META DEVICE away from their owner, usually 0"),
                ("firing", "critical", "HEADS UP: Deauth flood (AP 1)"),
                ("firing", "critical", "HEADS UP: Deauth flood (AP 1) · Evil twin (AP 2)"),
            ],
        )

    def test_at_start_a_clear_feed_sends_a_resolved_once(self):
        self.publisher.update("upnp", CLEAR)
        self.publisher.update("upnp", CLEAR)
        self.assertEqual([s for s, *_ in self.kafka.told()], ["resolved"])
        self.assertEqual(self.kafka.sent[0].key, "overwatch:security.upnp:overwatch/upnp")

    def test_learning_isnt_a_heads_up(self):
        self.publisher.update("scanner", state(2))
        self.publisher.update("scanner", state(1, "LEARNING", "Learning what's normal here: 9 min left."))
        self.assertEqual([s for s, *_ in self.kafka.told()], ["firing", "resolved"])

    def test_feeds_are_separate(self):
        self.publisher.update("scanner", state(2))
        self.publisher.update("wifi", CLEAR)
        self.publisher.update("scanner", state(2))
        self.assertEqual(
            [(s, subject) for s, _, _, subject, _ in self.kafka.told()],
            [("firing", "overwatch/scanner"), ("resolved", "overwatch/wifi")],
        )

    def test_no_state_or_no_panel_sends_nothing(self):
        self.publisher.update("scanner", None)
        self.publisher.update("scanner", {"kinds": []})
        self.assertEqual(self.kafka.sent, [])

    def test_what_kafka_didnt_take_is_sent_on_the_next_change(self):
        self.kafka.down = True
        self.publisher.update("scanner", state(2))
        self.assertEqual(self.kafka.sent, [])
        self.kafka.down = False
        self.publisher.update("scanner", state(2))
        self.assertEqual([s for s, *_ in self.kafka.told()], ["firing"])
        self.assertEqual(self.publisher.registry.get_sample_value("overwatch_bus_failures_total"), 1)
        self.assertEqual(
            self.publisher.registry.get_sample_value(
                "overwatch_bus_events_total", {"feed": "scanner", "state": "firing"}
            ),
            1,
        )


class KafkaSenderTests(unittest.TestCase):
    def producer(self, left=0, fail=False):
        p = SimpleNamespace(failed=0, sent=[])

        def send(e):
            p.sent.append(e)
            if fail:
                p.failed += 1

        p.send, p.flush = send, lambda: left
        return p

    def test_taken_only_when_delivered(self):
        e = bus.event("scanner", {"severity": 2, "word": "HEADS UP", "line": "x"})
        self.assertTrue(bus.kafka_sender(self.producer())(e))
        self.assertFalse(bus.kafka_sender(self.producer(left=1))(e))
        self.assertFalse(bus.kafka_sender(self.producer(fail=True))(e))


class RelayTests(unittest.TestCase):
    def test_hands_reachable_feeds_to_the_publisher_and_serves_health(self):
        kafka = Kafka()
        publisher = bus.Publisher(kafka)
        relay = bus.BusRelay([("scanner", "http://127.0.0.1:9"), ("wifi", "http://127.0.0.1:9")], publisher)
        scanner, wifi = relay.feeds
        scanner.scanner, wifi.scanner, wifi.error = state(3), state(3), "wifi unreachable"
        relay.publish()
        self.assertEqual([subject for _, _, _, subject, _ in kafka.told()], ["overwatch/scanner"])
        base, stop = serve(bus.make_server(relay, publisher, "127.0.0.1", 0))
        self.addCleanup(stop)
        self.assertEqual(get(base + "/health")[0], 200)
        self.assertEqual(get(base + "/ready")[0], 503)  # no feed heard yet
        status, body = get(base + "/metrics")
        self.assertEqual(status, 200)
        self.assertIn(b'overwatch_bus_events_total{feed="scanner",state="firing"} 1.0', body)


if __name__ == "__main__":
    unittest.main()
