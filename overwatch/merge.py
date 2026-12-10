"""Many radios, one view (#26): the web pods follow every radio pod of a feed
and merge their states into one, which the page renders like any other.

- A device or threat heard by any radio counts once: radios match them by
  the shared daily `token` (watch.token), the strongest signal wins, and
  `heard` says which radios heard it and how loud.
- A kind is above usual if any radio says so against its own learned normal.
- An alert raised by two radios counts once (the same kind, and for Wi-Fi
  the same access point, within ALERT_SECONDS).
- `radios` names every radio: ok, its error, or missing (one that answered
  before and doesn't now).

Tokens stop here: the merged state the browsers get has none. Devices and
access points are numbered by the merge, steady while they're heard.
A feed without a merge (UPnP: one pod) passes through as it is.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from . import panel
from .watch import NEAR

ALERT_SECONDS = 300  # two radios' alerts this close, for the same thing, are one


@dataclass
class _Number:
    n: int
    used: float


class Merger:
    """One feed's merge. Keeps the page's numbers for devices and access points
    (`n`) steady between merges, and forgets one unheard for `forget_seconds`."""

    def __init__(self, forget_seconds: float = 3600):
        self.forget_seconds = forget_seconds
        self._numbers: dict[str, _Number] = {}  # token -> its number on the page
        self._last = 0

    def number(self, token: str, now: float) -> int:
        entry = self._numbers.get(token)
        if entry is None:
            self._last += 1
            entry = self._numbers[token] = _Number(self._last, now)
        entry.used = now
        return entry.n

    def _forget(self, now: float) -> None:
        self._numbers = {t: e for t, e in self._numbers.items() if now - e.used <= self.forget_seconds}

    def merge(self, states: list[dict], missing: Sequence[str] = (), now: float | None = None) -> dict | None:
        """The feed's state from every radio that answers (`states`, errors
        included) and the names of those that don't (`missing`)."""
        now = time.time() if now is None else now
        if not states:
            return None
        kind = (states[0].get("panel") or {}).get("id")
        if kind not in MERGES:
            return states[0]
        merged = MERGES[kind](self, states, now)
        merged["radios"] = radios(states, missing)
        merged["panel"] = PANELS[kind](merged)
        self._forget(now)
        return merged


def name(s: dict) -> str:
    return s.get("radio", "")


def token_of(s: dict, x: dict) -> str:
    """A device's or threat's token; a radio without one (an older image)
    gets its own, so its finds still show, unmatched."""
    return x.get("token") or f"{name(s)}/{x['n']}"


def radios(states: list[dict], missing: Sequence[str]) -> list[dict]:
    out = [{"name": name(s), "state": "error" if s.get("error") else "ok", "text": s.get("error", "")}
           for s in states]
    out += [{"name": name, "state": "missing", "text": "not answering"} for name in missing]
    return sorted(out, key=lambda r: r["name"])


def heard_by(entries: list[tuple[str, dict]]) -> list[dict]:
    return [{"radio": r, "rssi": x.get("rssi")} for r, x in sorted(entries, key=lambda e: -rssi(e[1]))]


def rssi(x: dict) -> int:
    return -999 if x.get("rssi") is None else x["rssi"]


def alerts(states: list[dict], same: Callable[[dict], tuple], merger: Merger, now: float) -> list[dict]:
    """Every radio's alerts, newest last, each once."""
    every = sorted(({**a, "radio": name(s)} for s in states for a in s.get("alerts", [])), key=lambda a: a["at"])
    out: list[dict] = []
    for a in every:
        if not any(same(b) == same(a) and a["at"] - b["at"] < ALERT_SECONDS for b in out):
            out.append(a)
    for a in out:  # copies: the radios' own states are untouched
        token, ap = a.pop("token", None), a.pop("ap", None)
        if token and ap is not None:  # the radio's own AP number, in its words: the merge's instead
            n = merger.number(token, now)
            a["detail"] = re.sub(rf"\bAP {ap}\b", f"AP {n}", a.get("detail", ""))
    return out


def bluetooth(merger: Merger, states: list[dict], now: float) -> dict:
    live = [s for s in states if not s.get("error")]
    kinds: dict[str, dict] = {}
    for s in live:
        for k in s.get("kinds", []):
            into = kinds.setdefault(k["kind"], {key: k[key] for key in ("kind", "label", "confidence", "tracker")}
                                    | {"normal": 0, "above": False, "devices": {}})
            into["normal"] = max(into["normal"], k.get("normal", 0))
            into["above"] = into["above"] or k.get("above", False)
            for d in k.get("devices", []):
                into["devices"].setdefault(token_of(s, d), []).append((name(s), d))
    merged = []
    for _, k in sorted(kinds.items()):
        found = k.pop("devices")
        devices = sorted((device(merger, t, e, now) for t, e in found.items()), key=lambda d: -d["rssi"])
        merged.append(k | {
            "count": len(devices),
            "with_owner": sum(d.get("mode") == NEAR for d in devices),
            "closest": max(d["rssi"] for d in devices),
            "devices": devices,
        })
    return {
        "error": "" if live else states[0].get("error", ""),
        "scanning": any(s.get("scanning") for s in states),
        "learning": min((s.get("learning", 0) for s in live), default=0),
        "kinds": merged,
        "alerts": alerts(states, lambda a: (a["kind"],), merger, now),
    }


def device(merger: Merger, token: str, entries: list[tuple[str, dict]], now: float) -> dict:
    ds = [d for _, d in entries]
    best = max(ds, key=rssi)
    out: dict = {}
    for d in sorted(ds, key=rssi):  # the strongest radio's details last, so they win
        out.update(d)
    out.pop("token", None)
    return out | {
        "n": merger.number(token, now),
        "rssi": best["rssi"],
        "first": min(d["first"] for d in ds),
        "last": max(d["last"] for d in ds),
        "adverts": sum(d["adverts"] for d in ds),
        "rssi_min": min(d["rssi_min"] for d in ds),
        "rssi_max": max(d["rssi_max"] for d in ds),
        "heard": heard_by(entries),
    }


def wifi(merger: Merger, states: list[dict], now: float) -> dict:
    live = [s for s in states if not s.get("error")]
    threats: dict[tuple[str, str], list[tuple[str, dict]]] = {}
    for s in live:
        for t in s.get("threats", []):
            threats.setdefault((t["kind"], token_of(s, t)), []).append((name(s), t))
    merged = []
    for (_, token), entries in threats.items():
        ts = [t for _, t in entries]
        best = max(ts, key=rssi)
        t = {key: v for key, v in best.items() if key != "token"}
        merged.append(t | {
            "n": merger.number(token, now),
            "first": min(x["first"] for x in ts),
            "last": max(x["last"] for x in ts),
            "confidence": "high" if any(x["confidence"] == "high" for x in ts) else best["confidence"],
            "frames": max(x.get("frames", 0) for x in ts),
            "ssids": max(x.get("ssids", 0) for x in ts),
            "networks": max(x.get("networks", 0) for x in ts),
            "broadcast": any(x.get("broadcast") for x in ts),
            "heard": heard_by(entries),
        })
    if live and all("ap_tokens" in s for s in live):
        aps = len({t for s in live for t in s["ap_tokens"]})
    else:
        aps = max((s.get("aps", 0) for s in live), default=0)
    friends: dict[str, dict] = {}
    for s in live:
        for f in s.get("friends", []):
            if f["name"] not in friends or f["last"] > friends[f["name"]]["last"]:
                friends[f["name"]] = f
    first = (live or states)[0]
    return {
        "error": "" if live else first.get("error", ""),
        "scanning": any(s.get("scanning") for s in states),
        "channel": first.get("channel", 0),
        "channels": [{"radio": name(s), "channel": s.get("channel", 0), "band": s.get("band", "")}
                     for s in sorted(live, key=name)],
        "home": first.get("home", []),
        "aps": aps,
        "friends": sorted(friends.values(), key=lambda f: f["name"]),
        "moved": sorted({tuple(m) for s in live for m in s.get("moved", [])}),
        "following": sorted({c for s in live for c in s.get("following", [])}),
        "threats": sorted(merged, key=lambda t: -t["last"]),
        "alerts": alerts(states, lambda a: (a["kind"], a.get("token") or a.get("detail")), merger, now),
    }


MERGES = {"bluetooth": bluetooth, "wifi": wifi}
PANELS = {"bluetooth": panel.bluetooth, "wifi": panel.wifi}
