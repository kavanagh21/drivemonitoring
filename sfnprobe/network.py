"""Network definitions: which transmitters to expect and where they are.

A definition is optional. The analysis reports every TII code it finds whether
or not it is listed. The definition adds names, lets weak listed transmitters
be found at lower signal levels, and holds what the offset solver needs.

File format (JSON):

    {
      "name": "Example mux",
      "channel": "12B",
      "transmitters": [
        {"name": "Site A", "comb": 1, "pattern": 11,
         "lat": 52.48, "lon": -1.89, "height_m": 45, "offset_us": 0.0}
      ]
    }

Only name, comb and pattern are required for a transmitter. `frequency_hz`
may be given in place of `channel`.

comb is the TII sub identifier (0 to 23) and pattern the main identifier
(0 to 69), as in the [tii] section of an ODR-DabMod configuration. The keys
`sub_id` and `main_id` are accepted in their place.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field

from . import dab


def _channels() -> dict[str, int]:
    """Band III block centre frequencies in Hz."""
    table = {}
    khz = 174_928
    for number in range(5, 13):
        for i, letter in enumerate("ABCD"):
            table[f"{number}{letter}"] = (khz + 1712 * i) * 1000
        khz += 7000 + (8 if number % 2 == 1 else -8)
    for letter, f in zip("ABCDEF", (230_784, 232_496, 234_208, 235_776, 237_488, 239_200)):
        table[f"13{letter}"] = f * 1000
    return table


CHANNELS = _channels()


@dataclass
class Site:
    name: str
    comb: int
    pattern: int
    lat: float | None = None
    lon: float | None = None
    height_m: float | None = None
    offset_us: float = 0.0


@dataclass
class Network:
    name: str = "unnamed"
    channel: str | None = None
    frequency_hz: int | None = None
    transmitters: list[Site] = field(default_factory=list)

    @property
    def frequency(self) -> int | None:
        if self.frequency_hz:
            return int(self.frequency_hz)
        return CHANNELS.get(self.channel.upper()) if self.channel else None

    @property
    def codes(self) -> list[tuple[int, int]]:
        return [(s.comb, s.pattern) for s in self.transmitters]

    def label(self, comb: int, pattern: int) -> str | None:
        for s in self.transmitters:
            if (s.comb, s.pattern) == (comb, pattern):
                return s.name
        return None

    def problems(self) -> list[str]:
        """Reasons this definition cannot be used; empty when it is fine."""
        out = []
        if self.channel and self.channel.upper() not in CHANNELS and not self.frequency_hz:
            out.append(f"unknown channel {self.channel!r}")
        combs = {}
        for s in self.transmitters:
            if not 0 <= s.comb < dab.N_COMBS:
                out.append(f"{s.name}: comb {s.comb} is outside 0 to 23")
            if not 0 <= s.pattern < len(dab.TII_PATTERNS):
                out.append(f"{s.name}: pattern {s.pattern} is outside 0 to 69")
            if s.comb in combs:
                out.append(f"{s.name} and {combs[s.comb]} share comb {s.comb}; "
                           "transmitters on one comb cannot be separated")
            combs[s.comb] = s.name
            if (s.lat is None) != (s.lon is None):
                out.append(f"{s.name}: give both latitude and longitude, or neither")
        return out

    def warnings(self) -> list[str]:
        out = []
        for s in self.transmitters:
            if 0 <= s.pattern < len(dab.TII_PATTERNS) and \
                    dab.tii_ambiguity(s.pattern) < dab.NFFT / 48:
                out.append(f"{s.name}: pattern {s.pattern} halves the delay ambiguity to 10.4 us")
            if s.lat is None:
                out.append(f"{s.name}: no position, so it cannot be used by the offset solver")
        return out

    def to_dict(self) -> dict:
        return asdict(self)

    def save(self, path: str) -> None:
        with open(path, "w") as f:
            json.dump(self.to_dict(), f, indent=2)


def from_dict(d: dict) -> Network:
    sites = []
    for t in d.get("transmitters", []):
        t = dict(t)
        # the same two numbers under their other names
        if "sub_id" in t:
            t["comb"] = t.pop("sub_id")
        if "main_id" in t:
            t["pattern"] = t.pop("main_id")
        sites.append(Site(**t))
    return Network(name=d.get("name", "unnamed"), channel=d.get("channel"),
                   frequency_hz=d.get("frequency_hz"), transmitters=sites)


def load(path: str) -> Network:
    with open(path) as f:
        return from_dict(json.load(f))
