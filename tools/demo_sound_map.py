"""A STAGED sound map for demos: the levels config/sound_demo.yaml gives each area, as if they had been measured.

    python tools/demo_sound_map.py              # writes data/noise/noise_demo.csv and rebuilds data/noise/noise_grid.json
    python tools/demo_sound_map.py --check      # only says what it would write
    python tools/demo_sound_map.py --remove     # deletes noise_demo.csv and rebuilds the map from the real logs alone

noise_demo.csv is in the noise log's format (robot/perception/mic_noise.py LOG_COLUMNS), so the robot's sound-map rebuild
(config/zones.yaml noise.mic.map_logs, every 60 s while the Jetson's microphone logs) reads it with the real logs: real readings
blend into the staged ones square by square. The map it writes says `staged: true`. The grid that was there first is kept
once as data/noise/noise_grid.before_demo.json.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import shutil
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from robot.perception.mic_noise import LOG_COLUMNS  # noqa: E402

CONFIG = ROOT / "config" / "sound_demo.yaml"
OUT_LOG = ROOT / "data" / "noise" / "noise_demo.csv"
OFFSET_DB = 97.24                    # the microphone's calibration (dB = dBFS + this), only for the dBFS columns
JITTER_DB = (-1.0, -0.5, 0.0, 0.5, 1.0)   # the staged readings of a point spread a little, like real ones


def inside(area: dict, x: float, y: float) -> bool:
    if "rect" in area:
        x1, y1, x2, y2 = area["rect"]
        return min(x1, x2) <= x <= max(x1, x2) and min(y1, y2) <= y <= max(y1, y2)
    cx, cy, r = area["circle"]
    return math.hypot(x - cx, y - cy) <= r


def bounds(area: dict) -> tuple:
    if "rect" in area:
        x1, y1, x2, y2 = area["rect"]
        return min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)
    cx, cy, r = area["circle"]
    return cx - r, cy - r, cx + r, cy + r


class FreeFloor:
    """Open floor on the LiDAR map (map_saver .yaml + .pgm), or everything if there is no map here."""

    def __init__(self, map_yaml: Path):
        self.grid = None
        if not map_yaml.exists():
            return
        from PIL import Image
        meta = yaml.safe_load(map_yaml.read_text())
        img = Image.open(map_yaml.parent / meta["image"]).convert("L")
        self.res, (self.ox, self.oy) = float(meta["resolution"]), meta["origin"][:2]
        self.w, self.h = img.size
        self.grid = img.load()
        self.free_above = int((1 - float(meta.get("free_thresh", 0.196))) * 255)

    def free(self, x: float, y: float) -> bool:
        if self.grid is None:
            return True
        i, j = int((x - self.ox) / self.res), int(self.h - 1 - (y - self.oy) / self.res)
        if not (0 <= i < self.w and 0 <= j < self.h):
            return False
        return self.grid[i, j] >= self.free_above


def distance_to(area: dict, x: float, y: float) -> float:
    """Metres from (x, y) to the area (0 inside it)."""
    if "rect" in area:
        x1, y1, x2, y2 = area["rect"]
        return math.hypot(max(min(x1, x2) - x, 0.0, x - max(x1, x2)), max(min(y1, y2) - y, 0.0, y - max(y1, y2)))
    cx, cy, r = area["circle"]
    return max(0.0, math.hypot(x - cx, y - cy) - r)


def level_of(area: dict, levels: dict) -> float:
    return float(levels[area["level"]]) if isinstance(area["level"], str) else float(area["level"])


def smooth_points(cfg: dict, floor: FreeFloor) -> list:
    """[(x, y, dB, nearest area)] over the whole `fill` rectangle: a weighted blend of the areas' levels and the background."""
    levels, step, fill = cfg["levels"], float(cfg.get("spacing_m", 0.25)), cfg["fill"]
    sigma = float(fill.get("sigma_m", 1.0))
    bg = cfg.get("background") or {}
    bg_level, bg_weight = float(bg.get("level", 50.0)), float(bg.get("weight", 0.0))
    x1, y1, x2, y2 = fill["rect"]
    out = []
    for i in range(int(math.floor(min(x1, x2) / step)), int(math.ceil(max(x1, x2) / step))):
        for j in range(int(math.floor(min(y1, y2) / step)), int(math.ceil(max(y1, y2) / step))):
            x, y = round((i + 0.5) * step, 3), round((j + 0.5) * step, 3)
            if not floor.free(x, y):
                continue
            total, weight, nearest = bg_level * bg_weight, bg_weight, (float("inf"), "background")
            for area in cfg["areas"]:
                d = distance_to(area, x, y)
                w = float(area.get("weight", 1.0)) * math.exp(-d * d / (2 * sigma * sigma))
                total += w * level_of(area, levels)
                weight += w
                nearest = min(nearest, (d, area["name"]))
            out.append((x, y, round(total / weight, 1) if weight else bg_level, nearest[1]))
    return out


def staged_points(cfg: dict, floor: FreeFloor) -> list:
    """[(x, y, dB, area name)]: with `fill`, the whole room blended smoothly (smooth_points); without it, one point per
    spacing inside each area at exactly its level (where areas overlap, the later one wins)."""
    if cfg.get("fill"):
        return smooth_points(cfg, floor)
    levels, step = cfg["levels"], float(cfg.get("spacing_m", 0.25))
    points: dict = {}
    for area in cfg["areas"]:
        db = float(levels[area["level"]]) if isinstance(area["level"], str) else float(area["level"])
        x0, y0, x1, y1 = bounds(area)
        for i in range(int(math.floor(x0 / step)), int(math.ceil(x1 / step)) + 1):
            for j in range(int(math.floor(y0 / step)), int(math.ceil(y1 / step)) + 1):
                x, y = round((i + 0.5) * step, 3), round((j + 0.5) * step, 3)
                if inside(area, x, y) and floor.free(x, y):
                    points[(i, j)] = (x, y, db, area["name"])
    return list(points.values())


def write_log(points: list, per_point: int, path: Path) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = 0
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(LOG_COLUMNS)
        for x, y, db, _ in points:
            for k in range(per_point):
                level = db + JITTER_DB[k % len(JITTER_DB)]
                dbfs = level - OFFSET_DB
                w.writerow([f"{rows * 0.5:.2f}", f"{x:.3f}", f"{y:.3f}", f"{dbfs:.1f}", f"{dbfs:.1f}", f"{dbfs:.1f}", "0.0",
                            f"{level:.1f}", f"{level:.1f}", f"{level:.1f}"])
                rows += 1
    return rows


def rebuild(staged: bool) -> dict:
    """The robot's own rebuild (robot/perception/mic_noise.py SoundMapUpdater) over config/zones.yaml noise.mic.map_logs."""
    from robot.bus import Bus
    from robot.config import load_config
    from robot.perception.mic_noise import MicCalibration, MicNoiseMeter, SoundMapUpdater
    mic = dict(load_config().noise.get("mic") or {})
    out = ROOT / "data" / "noise" / "noise_grid.json"
    backup = out.with_name("noise_grid.before_demo.json")
    if staged and out.exists() and not backup.exists():
        shutil.copy2(out, backup)
    meter = MicNoiseMeter(Bus(), None, {}, MicCalibration(None), None)
    grid = SoundMapUpdater(meter, mic, ROOT, out).build()
    if grid is None:
        raise SystemExit("no noise log to make a map from (config/zones.yaml noise.mic.map_logs)")
    if staged:
        grid["staged"] = True
        grid["note"] = "STAGED demo levels from config/sound_demo.yaml (tools/demo_sound_map.py), blended with real readings"
        out.write_text(json.dumps(grid, indent=1), encoding="utf-8")
    return grid


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=str(CONFIG))
    ap.add_argument("--map", default=str(ROOT / "turtlebot" / "maps" / "lidar_map.yaml"), help="the LiDAR map (open floor only)")
    ap.add_argument("--check", action="store_true", help="only say what would be written")
    ap.add_argument("--remove", action="store_true", help="delete the staged log and rebuild the map from the real logs")
    args = ap.parse_args(argv)
    if args.remove:
        OUT_LOG.unlink(missing_ok=True)
        grid = rebuild(staged=False)
        print(f"removed {OUT_LOG.relative_to(ROOT)}; the sound map is the real logs again: {grid['readings']} readings, {grid['source']}")
        return 0
    cfg = yaml.safe_load(Path(args.config).read_text(encoding="utf-8"))
    floor = FreeFloor(Path(args.map))
    points = staged_points(cfg, floor)
    per_point = int(cfg.get("readings_per_point", 20))
    for area in cfg["areas"]:
        mine = [p[2] for p in points if p[3] == area["name"]]
        inside_ = [p[2] for p in points if distance_to(area, p[0], p[1]) == 0]
        print(f"  {area['name']}: {area['level']} ({level_of(area, cfg['levels']):g} dB): inside {min(inside_, default=0):g}-{max(inside_, default=0):g} dB,"
              f" {len(mine)} points nearest to it")
    if floor.grid is None:
        print(f"  (no LiDAR map at {args.map}: points everywhere in the areas, not only on open floor)")
    if args.check:
        return 0
    rows = write_log(points, per_point, OUT_LOG)
    grid = rebuild(staged=True)
    print(f"wrote {OUT_LOG.relative_to(ROOT)} ({rows} staged readings) and data/noise/noise_grid.json "
          f"({grid['readings']} readings in all, from {', '.join(grid['source'])}); the operator page shows it within 5 s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
