"""The sound map as numbers: how loud the library usually is at a point of the floor.

data/noise/noise_grid.json (written by tools/noise_map.py from the base's noise log, docs/sound_map.md) has listening
`points` [{x, y, n, v}]: where the base stood, how many readings, and their level in dB (or dBFS when not calibrated).
`level_at(x, y)` blends them exactly as the operator page's Sound map panel draws them (display/ui/operator.html
soundAt): a Gaussian of SIGMA metres around each point, weighted by sqrt(readings), nothing beyond REACH metres. So the
robot and the picture agree about where it is quiet.

Two users:
    core/zones.py      `zones.sound_map` in config/zones.yaml: the zone where the base is, from the map (quiet at or below
                       noise.quiet_below_db, common at or above noise.common_above_db, otherwise the section's zone)
    tools/fake_base.py the fake base's microphones report the map's level where it is (scenario runs, `--sound-map`)
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

SIGMA, REACH = 0.7, 2.1           # metres, as on the operator page
MAX_WEIGHT_READINGS = 25          # a point with more readings than this is not trusted more


@dataclass
class SoundMap:
    points: list = field(default_factory=list)       # [(x, y, n, level)]
    unit: str = "dB"
    calibrated: bool = True
    source: str = ""

    @classmethod
    def from_json(cls, data: dict, source: str = "") -> Optional["SoundMap"]:
        """None when the file says it has no map yet (`available: false`) or has no usable points."""
        if not isinstance(data, dict) or data.get("available") is False:
            return None
        points = []
        for p in data.get("points") or data.get("cells") or []:
            try:
                level = p["v"] if "v" in p else p["median"]
                points.append((float(p["x"]), float(p["y"]), max(1, int(p.get("n", 1))), float(level)))
            except (KeyError, TypeError, ValueError):
                continue
        if not points:
            return None
        return cls(points, str(data.get("unit") or "dB"), bool(data.get("calibrated", True)), source)

    @classmethod
    def load(cls, path) -> Optional["SoundMap"]:
        """The map in a noise_grid.json file; None if the file is missing, unreadable or empty."""
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return cls.from_json(data, str(path))

    def level_at(self, x: float, y: float) -> Optional[float]:
        """The blended level at (x, y), or None farther than REACH from every listening point."""
        weight = total = 0.0
        for px, py, n, level in self.points:
            d2 = (px - x) ** 2 + (py - y) ** 2
            if d2 > REACH * REACH:
                continue
            w = math.exp(-d2 / (2 * SIGMA * SIGMA)) * math.sqrt(min(n, MAX_WEIGHT_READINGS))
            weight += w
            total += w * level
        return round(total / weight, 2) if weight > 0 else None

    def zone_at(self, x: float, y: float, quiet_below_db: float, common_above_db: float) -> Optional[str]:
        """quiet / common where the map is clearly one or the other, None in between or where the map knows nothing."""
        level = self.level_at(x, y)
        if level is None:
            return None
        if level <= quiet_below_db:
            return "quiet"
        if level >= common_above_db:
            return "common"
        return None
