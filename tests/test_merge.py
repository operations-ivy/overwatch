"""Every radio at once (#26): the shared token, the merge, the band plan and
the web pods following every pod of a feed."""

from __future__ import annotations

import itertools
import json
import threading
import time
import unittest

from overwatch import merge, radios, web
from overwatch.hub import Hub
from overwatch.scanner import make_server as scanner_server
from overwatch.scanner import state
from overwatch.watch import Watch, token
from overwatch.wifi import ALL_CHANNELS, CHANNELS_5, CHANNELS_24, WifiWatch, band_plan, schedule, share_once
from tests.helpers import serve

SALT = b"the radios' salt"
TAG, OTHER = "F0:12:34:56:78:9A", "F0:12:34:56:78:9B"


def radio(name: str, salt: bytes | None = SALT, **kw) -> Watch:
    w = Watch(learn_seconds=0, started=0, shared_salt=salt, radio=name, **kw)
    w.scanning = True
    return w


class TokenTests(unittest.TestCase):
    def test_the_same_on_every_radio_today_and_another_tomorrow(self):
        self.assertEqual(token(SALT, TAG, 100), token(SALT, TAG, 200))
        self.assertNotEqual(token(SALT, TAG, 100), token(SALT, TAG, 100 + 86400))
        self.assertNotEqual(token(SALT, TAG, 100), token(b"another", TAG, 100))

    def test_radios_sharing_the_salt_agree_and_neither_shows_the_address_or_its_key(self):
        a, b = radio("a"), radio("b")
        a.advert(TAG, "tile", -50, now=10)
        b.advert(TAG, "tile", -70, now=10)
        da, db = a.get(now=11)["kinds"][0]["devices"][0], b.get(now=11)["kinds"][0]["devices"][0]
        self.assertEqual(da["token"], db["token"])
        st = json.dumps(a.get(now=11))
        self.assertNotIn(TAG, st)
        self.assertNotIn(a._key(TAG), st)

    def test_without_the_salt_each_radio_draws_its_own(self):
        a, b = radio("a", salt=None), radio("b", salt=None)
        self.assertNotEqual(a.shared_salt, b.shared_salt)


def bt_states(*watches: Watch, now: float = 11) -> list[dict]:
    for w in watches:
        w.tick(now=now)
    return [state_at(w, now) for w in watches]


def state_at(w: Watch, now: float) -> dict:
    st = {"scanning": w.scanning, **w.get(now=now)}
    st["panel"] = w.panel(st)
    return st


class BluetoothMergeTests(unittest.TestCase):
    def test_one_radio_is_itself_without_tokens(self):
        a = radio("bricktop")
        a.advert(TAG, "tile", -50, now=10)
        st = merge.Merger().merge(bt_states(a), now=11)
        kind = st["kinds"][0]
        self.assertEqual((kind["count"], kind["closest"]), (1, -50))
        self.assertNotIn("token", json.dumps(st))
        self.assertEqual(st["radios"], [{"name": "bricktop", "state": "ok", "text": ""}])
        self.assertEqual(st["panel"]["status"], {"state": "ok", "text": "scanning"})

    def test_a_device_both_hear_counts_once_and_the_loudest_wins(self):
        a, b = radio("bricktop"), radio("brick666")
        a.advert(TAG, "tile", -70, now=10)
        b.advert(TAG, "tile", -45, now=10)
        b.advert(OTHER, "tile", -80, now=10)  # only brick666 hears this one
        st = merge.Merger().merge(bt_states(a, b), now=11)
        kind = st["kinds"][0]
        self.assertEqual((kind["count"], kind["closest"]), (2, -45))
        loud = kind["devices"][0]
        self.assertEqual((loud["rssi"], loud["adverts"]), (-45, 2))
        self.assertEqual(loud["heard"], [{"radio": "brick666", "rssi": -45}, {"radio": "bricktop", "rssi": -70}])
        card = st["panel"]["rows"][0]["details"][0]
        self.assertIn(["heard by", "brick666 -45 dBm · bricktop -70 dBm"], card["fields"])
        self.assertIn("radios: brick666, bricktop", st["panel"]["meta"])

    def test_numbers_stay_put_between_merges(self):
        a = radio("bricktop")
        m = merge.Merger()
        a.advert(TAG, "tile", -50, now=10)
        first = m.merge(bt_states(a), now=11)["kinds"][0]["devices"][0]["n"]
        a.advert(OTHER, "tile", -40, now=12)
        devices = m.merge(bt_states(a, now=13), now=13)["kinds"][0]["devices"]
        self.assertEqual({d["rssi"]: d["n"] for d in devices}, {-50: first, -40: first + 1})

    def test_above_usual_on_any_radio_is_above_usual(self):
        a, b = radio("bricktop"), radio("brick666")
        b.normal["tile"] = 5  # brick666 learned a busier room: one there is usual
        a.advert(TAG, "tile", -50, now=10)
        b.advert(OTHER, "tile", -60, now=10)
        st = merge.Merger().merge(bt_states(a, b), now=11)
        self.assertTrue(st["kinds"][0]["above"])
        self.assertEqual(st["kinds"][0]["normal"], 5)
        self.assertEqual(st["panel"]["headline"]["word"], "HEADS UP")

    def test_a_missing_radio_is_named_and_the_other_carries_on(self):
        a = radio("bricktop")
        a.normal["tile"] = 1
        a.advert(TAG, "tile", -50, now=10)
        st = merge.Merger().merge(bt_states(a), missing=["brick666"], now=11)
        self.assertEqual(st["kinds"][0]["count"], 1)
        self.assertEqual(st["panel"]["status"], {"state": "degraded", "text": "scanning · brick666 down"})
        self.assertIn("brick666's radio is missing", st["panel"]["headline"]["line"])

    def test_a_failing_radio_is_named_and_all_failing_is_an_error(self):
        a, b = radio("bricktop"), radio("brick666")
        b.error, b.scanning = "no Bluetooth", False
        st = merge.Merger().merge(bt_states(a, b), now=11)
        self.assertEqual(st["panel"]["status"]["state"], "degraded")
        self.assertIn("brick666's radio is failing: no Bluetooth", st["panel"]["headline"]["line"])
        a.error, a.scanning = "no Bluetooth", False
        st = merge.Merger().merge(bt_states(a, b), now=11)
        self.assertEqual((st["error"], st["panel"]["status"]["state"]), ("no Bluetooth", "error"))

    def test_an_alert_both_raise_counts_once(self):
        states = [{"radio": r, "alerts": [{"kind": "tile", "at": at}], "panel": {"id": "bluetooth"}}
                  for r, at in (("bricktop", 100), ("brick666", 160))]
        st = merge.Merger().merge(states, now=200)
        self.assertEqual([(a["kind"], a["radio"]) for a in st["alerts"]], [("tile", "bricktop")])
        states[1]["alerts"][0]["at"] = 100 + merge.ALERT_SECONDS
        self.assertEqual(len(merge.Merger().merge(states, now=500)["alerts"]), 2)

    def test_a_feed_without_a_merge_passes_through(self):
        upnp = {"mappings": [], "panel": {"id": "upnp"}}
        self.assertIs(merge.Merger().merge([upnp]), upnp)
        self.assertIsNone(merge.Merger().merge([]))


def wifi_state(name: str, channel: int, band: str, threats=(), aps=(), alerts=()) -> dict:
    return {"radio": name, "error": "", "scanning": True, "channel": channel, "band": band, "home": ["home"],
            "aps": len(aps), "ap_tokens": list(aps), "friends": [], "moved": [], "following": [],
            "threats": list(threats), "alerts": list(alerts), "panel": {"id": "wifi"}}


def threat(n: int, tok: str, rssi: int, confidence: str = "medium", **kw) -> dict:
    return {"kind": "twin", "label": "Evil twin", "confidence": confidence, "n": n, "first": 10, "last": 20,
            "target": "home", "reason": "an AP posing as Castle", "rssi": rssi, "channel": 6, "frames": 0,
            "broadcast": False, "ssids": 0, "networks": 0, "token": tok, **kw}


class WifiMergeTests(unittest.TestCase):
    def test_a_threat_both_hear_counts_once_with_the_highest_confidence(self):
        a = wifi_state("brick666", 6, "2.4 GHz", [threat(3, "t1", -60, "high")], aps=["t1", "x"])
        b = wifi_state("bricktop", 149, "5 GHz", [threat(1, "t1", -40)], aps=["t1", "y"])
        st = merge.Merger().merge([a, b], now=30)
        (t,) = st["threats"]
        self.assertEqual((t["rssi"], t["confidence"], t["n"]), (-40, "high", 1))
        self.assertNotIn("token", t)
        self.assertEqual(st["aps"], 3)
        p = st["panel"]
        self.assertEqual(p["status"], {"state": "ok", "text": "brick666 ch 6 · bricktop ch 149"})
        self.assertIn("brick666 2.4 GHz · bricktop 5 GHz", p["meta"])
        self.assertIn(" · heard by bricktop -40 dBm · brick666 -60 dBm", p["rows"][0]["sub"])

    def test_an_alert_both_raise_counts_once_and_takes_the_merged_number(self):
        alert = {"kind": "twin", "at": 10, "detail": "an AP posing as Castle · AP 7", "token": "t1", "ap": 7}
        a = wifi_state("brick666", 6, "2.4 GHz", alerts=[alert])
        b = wifi_state("bricktop", 149, "5 GHz", alerts=[{**alert, "at": 12, "ap": 2,
                                                         "detail": "an AP posing as Castle · AP 2"}])
        m = merge.Merger()
        m.number("t0", 0)
        (got,) = m.merge([a, b], now=20)["alerts"]
        self.assertEqual(got["detail"], "an AP posing as Castle · AP 2")  # t1 is the merge's second AP
        self.assertNotIn("token", got)

    def test_renumbering_an_alert_leaves_other_numbers_alone(self):
        alert = {"kind": "twin", "at": 10, "detail": "after AP 70 · AP 7", "token": "t1", "ap": 7}
        (got,) = merge.Merger().merge([wifi_state("bricktop", 6, "", alerts=[alert])], now=20)["alerts"]
        self.assertEqual(got["detail"], "after AP 70 · AP 1")


class BandPlanTests(unittest.TestCase):
    def test_alone_the_whole_band(self):
        self.assertEqual(band_plan(["bricktop"], "bricktop"), ALL_CHANNELS)
        self.assertEqual(band_plan(["brick666"], "bricktop"), ALL_CHANNELS)  # not capturing itself
        self.assertEqual(band_plan([], "bricktop"), ALL_CHANNELS)

    def test_two_take_a_band_each_by_name(self):
        self.assertEqual(band_plan(["bricktop", "brick666"], "brick666"), CHANNELS_24)
        self.assertEqual(band_plan(["bricktop", "brick666"], "bricktop"), CHANNELS_5)

    def test_more_split_their_band(self):
        names = ["a", "b", "c"]
        self.assertEqual(band_plan(names, "a"), CHANNELS_24[0::2])
        self.assertEqual(band_plan(names, "c"), CHANNELS_24[1::2])
        self.assertEqual(band_plan(names, "b"), CHANNELS_5)

    def test_each_radio_keeps_the_house_channels_on_its_band(self):
        hops = list(itertools.islice(schedule([6, 149], share=lambda: CHANNELS_5), 200))
        self.assertIn(149, {c for c, _ in hops})
        self.assertTrue({c for c, _ in hops} <= set(CHANNELS_5))
        self.assertEqual({c for c, _ in hops}, set(CHANNELS_5))

    def test_a_peer_gone_gives_back_the_whole_band(self):
        w = WifiWatch(radio="bricktop")
        w.scanning = True
        share_once(w, ["brick666", "bricktop"])
        self.assertEqual((w.share, w.sharing), (CHANNELS_5, ["brick666", "bricktop"]))
        self.assertEqual(w.get()["band"], "5 GHz")
        share_once(w, ["bricktop"])  # brick666 stopped answering
        self.assertEqual((w.share, w.get()["band"]), (ALL_CHANNELS, "2.4 and 5 GHz"))


class AddressTests(unittest.TestCase):
    def test_at_swaps_the_host_and_keeps_the_port(self):
        self.assertEqual(radios.at("http://overwatch-wifi-radios:8791", "10.0.0.5"), "http://10.0.0.5:8791")
        self.assertEqual(radios.at("http://svc/", "fd00::1"), "http://[fd00::1]/")

    def test_addresses(self):
        self.assertEqual(radios.addresses("http://127.0.0.1:8080"), {"127.0.0.1"})
        self.assertIsNone(radios.addresses("http://no-such-host.invalid"))


class PoolTests(unittest.TestCase):
    """A web pod following two real scanner servers, one per address, as a
    headless Service names two radio pods."""

    def setUp(self):
        self.watches, self.hubs, port = [], [], 0
        for address, name in (("127.0.0.1", "bricktop"), ("127.0.0.2", "brick666")):
            w, h = radio(name), Hub()
            server = scanner_server(w, h, address, port, heartbeat=0.2)
            port = server.server_address[1]
            _, stop = serve(server)
            self.addCleanup(stop)
            self.watches.append(w)
            self.hubs.append(h)
        self.found = {"127.0.0.1", "127.0.0.2"}
        self.hub = Hub()
        self.relay = web.Relay([("scanner", f"http://radios:{port}")], self.hub, timeout=1, retry=0.05,
                               refresh=0.05, resolve=lambda url: set(self.found))
        threading.Thread(target=self.relay.run, daemon=True).start()

    def latest(self, check, timeout=3):
        feed: dict = {}
        deadline = time.time() + timeout
        while time.time() < deadline:
            feed = json.loads(self.hub.latest() or b"{}").get("feeds", [{}])[0]
            if feed.get("state") and check(feed):
                return feed
            time.sleep(0.01)
        self.fail(f"never: {feed}")

    def publish(self):
        for w, h in zip(self.watches, self.hubs):
            h.publish(state(w))

    def test_both_radios_merge_and_one_gone_is_missing(self):
        now = time.time()
        self.watches[0].advert(TAG, "tile", -70, now=now)
        self.watches[1].advert(TAG, "tile", -45, now=now)
        self.publish()
        feed = self.latest(lambda f: len(f["state"]["radios"]) == 2 and f["state"]["kinds"])
        self.assertEqual(feed["state"]["kinds"][0]["count"], 1)
        self.assertEqual([h["radio"] for h in feed["state"]["kinds"][0]["devices"][0]["heard"]],
                         ["brick666", "bricktop"])
        self.found = {"127.0.0.1"}  # brick666's pod is gone from the Service
        feed = self.latest(lambda f: any(r["state"] == "missing" for r in f["state"]["radios"]))
        self.assertEqual(feed["state"]["radios"][0], {"name": "brick666", "state": "missing", "text": "not answering"})
        self.assertEqual(feed["state"]["panel"]["status"]["state"], "degraded")
        self.assertTrue(self.relay.ready)
