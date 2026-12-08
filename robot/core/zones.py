"""Which zone (quiet or common) the robot is in, when it can drive and listen: the pose, the noise, and who is talking to it.

Precedence, from the first that applies:

    1. frozen      while a visitor is being helped (the dialogue is in ENGAGED) the zone does not change, so the style of a
                   conversation never flips half-way through it. What it was just before the visit is kept.
    2. noise       the live microphone (perception/noise.py): a room that has been loud for a while is common, one that has
                   been quiet for a while is quiet, whatever the map says (with hysteresis; no answer until there is enough data).
                   Only with `noise.decides_zone: true` (the default); with false the live level is shown but the map decides.
                   The readings belong to the place they were heard: once the base is `noise.forget_after_m` (1.5 m) from it
                   they are forgotten, and the map decides until the new place has enough readings of its own.
    3. map         `zone_from_pose: true` and the base localised: with `sound_map:` set, the sound map's level where the base
                   is (services/sound_map.py, the same blend the operator page draws) when it is clearly quiet (at or below
                   noise.quiet_below_db) or common (at or above noise.common_above_db); otherwise the zone of the floor-plan
                   section the base is in (the section's own `zone:` in data/floorplan.yaml, else the zone of its shelves in
                   shelves.csv); outside every section the `default_zone` of config/zones.yaml. Otherwise the zone that was typed or set by the operator
                   (the sim's `quiet alone`, the operator page's Quiet / Common buttons), which is also what the robot starts with.

So moving from the quiet reading room to the common foyer switches the style while the robot is IDLE or RETURNING; a noisy
quiet-section is treated as common; and nothing changes while it talks to someone. Frozen and noise are both lifted the
moment the visit ends (the next refresh), so the robot follows the room again.

This module is used only when the robot has a link to the base (`navigation.backend: turtlebot`); the simulator keeps its
typed zone and the older instantaneous override (`noise <dB>`), exactly as before.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, replace
from typing import Callable, Optional

from robot.perception.noise import NoiseFilter


@dataclass(frozen=True)
class ZoneDecision:
    zone: str
    source: str                          # frozen | noise | map
    map_zone: str
    noise_zone: Optional[str] = None
    noise_db: Optional[float] = None
    area: str = ""                       # the section the base is in, when the zone comes from the pose
    frozen: bool = False


def section_zones(graph) -> dict:
    """{section name (lower case): the zone most of its shelves have}, from shelves.csv."""
    votes: dict = {}
    for shelf in getattr(graph, "shelves", {}).values():
        if shelf.section and shelf.zone:
            counts = votes.setdefault(shelf.section.lower(), {})
            counts[shelf.zone] = counts.get(shelf.zone, 0) + 1
    return {name: max(counts, key=lambda z: (counts[z], z == "quiet")) for name, counts in votes.items()}


class ZoneResolver:
    def __init__(self, cfg, plan=None, sections: Optional[dict] = None, is_frozen: Callable[[], bool] = lambda: False,
                 clock: Callable[[], float] = time.monotonic, level: Optional[int] = None):
        zones = cfg.zones or {}
        self.default = zones.get("default_zone", "common")
        self.zone_from_pose = bool(zones.get("zone_from_pose", False))
        self.dwell_s = float(zones.get("zone_dwell_s", 3.0))
        self.noise = NoiseFilter(cfg.noise, clock)
        self.noise_decides = bool(cfg.noise.get("decides_zone", True))
        noise = zones.get("noise") or {}
        self.map_quiet_db = float(noise.get("quiet_below_db", 45.0))
        self.map_common_db = float(noise.get("common_above_db", 60.0))
        self.sound_map_path = cfg.path(zones["sound_map"]) if zones.get("sound_map") else None
        self.sound_map = None
        self._sound_map_mtime: Optional[float] = None
        self.forget_after_m = float(cfg.noise.get("forget_after_m", 1.5) or 0)   # 0 = never: one median for wherever it drives
        self._heard_at: Optional[tuple] = None       # where the readings in the noise window were heard
        self.plan, self.sections, self.is_frozen, self.clock = plan, dict(sections or {}), is_frozen, clock
        self.level = level
        self.typed = self.default                    # the zone typed, set by the operator, or the starting one
        self.pose: Optional[tuple] = None            # (x, y, localised)
        self._map: Optional[tuple] = None            # (zone, area) in force from the pose
        self._candidate: Optional[tuple] = None      # (zone, area, since) waiting out zone_dwell_s
        self._held: Optional[ZoneDecision] = None    # the last decision made while not frozen

    # ---- inputs ----
    def set_typed(self, zone: str) -> None:
        self.typed = zone

    def on_pose(self, x: float, y: float, localised: bool) -> None:
        self.pose = (x, y, bool(localised))
        if self._heard_at is not None and self.forget_after_m > 0 \
                and math.hypot(x - self._heard_at[0], y - self._heard_at[1]) > self.forget_after_m:
            self.noise.forget()                      # the base has left the place those readings describe
            self._heard_at = None

    def on_noise(self, reading) -> bool:
        counted = self.noise.add(reading)
        if counted and self._heard_at is None and self.pose is not None:
            self._heard_at = (self.pose[0], self.pose[1])
        return counted

    # ---- looking the position up ----
    def _level(self) -> Optional[int]:
        if self.level is not None:
            return self.level
        if self.plan is not None and self.plan.station is not None:
            return self.plan.station.level
        return next(iter(self.plan.floors), None) if self.plan is not None and self.plan.floors else None

    def _sound_map(self):
        """The sound map, read again whenever its file changes (tools/demo_sound_map.py, tools/noise_map.py)."""
        if self.sound_map_path is None:
            return None
        try:
            mtime = self.sound_map_path.stat().st_mtime
        except OSError:
            self.sound_map, self._sound_map_mtime = None, None
            return None
        if mtime != self._sound_map_mtime:
            from robot.services.sound_map import SoundMap
            self.sound_map, self._sound_map_mtime = SoundMap.load(self.sound_map_path), mtime
        return self.sound_map

    def sound_level_at(self, x: float, y: float) -> Optional[float]:
        sound = self._sound_map()
        return sound.level_at(x, y) if sound is not None else None

    def zone_at(self, x: float, y: float) -> tuple:
        """(zone, section name) at a point of the base's floor: the sound map's where it is clear, else the section's zone,
        else the default zone."""
        floor = self.plan.floor(self._level()) if self.plan is not None and self._level() is not None else None
        sound = self._sound_map()
        heard = sound.zone_at(x, y, self.map_quiet_db, self.map_common_db) if sound is not None else None
        if heard is not None:
            inside = next((s.name for s in (floor.sections if floor is not None else ()) if s.contains(x, y)), "")
            return heard, inside or "sound map"
        if floor is not None:
            for section in floor.sections:
                if section.contains(x, y):
                    zone = getattr(section, "zone", None) or self.sections.get(section.name.lower())
                    return (zone or self.default), section.name
        return self.default, ""

    def _from_pose(self) -> Optional[tuple]:
        """(zone, area) from the pose once it has stayed in a new zone for zone_dwell_s; None when the pose cannot be used."""
        if not self.zone_from_pose or self.pose is None or not self.pose[2]:
            return None
        zone, area = self.zone_at(self.pose[0], self.pose[1])
        now = self.clock()
        if self._map is None:
            self._map, self._candidate = (zone, area), None
        elif zone != self._map[0]:
            if self._candidate is None or self._candidate[0] != zone:
                self._candidate = (zone, area, now)
            if now - self._candidate[2] >= self.dwell_s:
                self._map, self._candidate = (zone, area), None
        else:
            self._map, self._candidate = (zone, area), None      # same zone: only the area name moves
        return self._map

    # ---- the answer ----
    def decide(self) -> ZoneDecision:
        if self.is_frozen() and self._held is not None:
            return replace(self._held, source="frozen", frozen=True)
        pose_zone = self._from_pose()
        map_zone, area = pose_zone if pose_zone else (self.typed, "")
        noise_zone = self.noise.zone
        zone, source = (noise_zone, "noise") if noise_zone and self.noise_decides else (map_zone, "map")
        decision = ZoneDecision(zone, source, map_zone, noise_zone, self.noise.median, area)
        if not self.is_frozen():
            self._held = decision
        return decision

    def info(self) -> dict:
        d = self.decide()
        return {"zone": d.zone, "source": d.source, "map_zone": d.map_zone, "area": d.area, "noise_zone": d.noise_zone,
                "from_pose": self.zone_from_pose, "noise": self.noise.info(), "noise_decides": self.noise_decides,
                "sound_map": str(self.sound_map_path) if self.sound_map_path else None,
                "sound_db": self.sound_level_at(*self.pose[:2]) if self.pose else None}
