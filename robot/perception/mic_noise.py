"""The room's noise from the robot's own microphone (the one USB mic on the Jetson), for the zone and the sound map.

The TurtleBot has no microphone, so the Jetson's mic does both jobs: speech-to-text when the visitor presses Talk, and the
noise level in between. PipeWire lets two programs record one microphone at the same time, so the meter records all the time
(its own `parecord`) and the listener opens its own recording when it needs one. Nothing is switched; the meter only decides
which readings describe the room:

    a reading       every `chunk_s` (0.5 s): the loudest 50 ms piece of it (`level_mode: peak`, as the Dell's noise_logger did
                    when the calibration was made), in dBFS, plus `offset_db` = dB (the calibration, see below)
    robot_noise     the reading is the robot's own, not the room's, when during it or in the `grace_s` after:
                      speaking    Stuart's voice is playing (actuation/voice.py on_speaking): the speaker is next to the mic
                      listening   the listener is recording (the Talk button): a visitor talking TO the robot is not the room
                      moving      the base moved or turned (PoseUpdated from the link) or has a goal it is driving to
                    Such readings still go to the bus marked robot_noise (core/zones.py ignores them) but are not logged.
    the log         every room reading taken while the base is localised and its pose is fresh is appended to `log`
                    (run_data/noise_log_jetson.csv), in the Dell logger's CSV format, so tools/noise_map.py reads it as it is.
    the sound map   SoundMapUpdater rebuilds data/noise/noise_grid.json from `map_logs` (the 2026-11-18 survey and this log)
                    every `map_every_s` while new rows come in; the operator page picks the file up within 5 s.

Calibration: the same microphone was calibrated on the Dell against a phone sound meter (2026-11-18, ~/noise_calibration.json there):
dB = dBFS + 97.24, with the mic's capture gain at 100 % (PipeWire 0.00 dB). The offset only holds at that gain: `expected_gain_db` is
checked at start and a different gain is reported (it does not stop the meter).
"""

from __future__ import annotations

import array
import asyncio
import csv
import json
import logging
import math
import os
import re
import shutil
import subprocess
import threading
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, List, Optional

from robot.config import ROOT
from robot.events import NoiseReading, PoseUpdated

log = logging.getLogger("robot.mic_noise")

RATE = 16000
FRAME_S = 0.05                       # peak mode: the loudest 50 ms piece of each reading
LOG_COLUMNS = ["time_s", "x_m", "y_m", "noise_dB", "left_dB", "right_dB", "balance_dB", "sound_dB", "left_sound_dB", "right_sound_dB"]
MOVED_M = 0.02                       # a pose this far from the last one means the base is moving...
TURNED_RAD = 0.03                    # ...or turning


def dbfs(pcm: bytes) -> float:
    """Level of 16-bit little-endian mono PCM in dB below full scale (0 = the loudest possible, -96 = silence)."""
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) - len(pcm) % 2])
    if not samples:
        return -96.0
    rms = math.sqrt(sum(s * s for s in samples) / len(samples))
    return 20 * math.log10(rms / 32768.0) if rms > 0 else -96.0


def chunk_level(frames: Iterable[bytes], mode: str = "peak") -> float:
    """One reading from its 50 ms frames: the loudest frame (peak: a clap is not averaged away) or the whole (average)."""
    frames = list(frames)
    if mode == "average":
        return dbfs(b"".join(frames))
    return max(dbfs(f) for f in frames) if frames else -96.0


@dataclass
class MicCalibration:
    offset_db: Optional[float]                       # dB = dBFS + offset_db; None = not calibrated (readings stay dBFS)
    source: str = ""

    @property
    def calibrated(self) -> bool:
        return self.offset_db is not None

    def to_db(self, level_dbfs: float) -> Optional[float]:
        return None if self.offset_db is None else round(level_dbfs + self.offset_db, 1)

    @classmethod
    def from_settings(cls, mic: dict, root: Path) -> "MicCalibration":
        """`calibration_file` (calibrate_noise.py's JSON: `offset_db`, or the Dell's `left_offset_db`) wins over `offset_db`."""
        path = mic.get("calibration_file")
        if path:
            p = Path(path) if Path(path).is_absolute() else root / path
            if p.exists():
                data = json.loads(p.read_text(encoding="utf-8"))
                key = "offset_db" if "offset_db" in data else f"{mic.get('calibration_mic', 'left')}_offset_db"
                value = data.get(key)
                if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value) or abs(value) > 150:
                    raise ValueError(f"{p}: {key} must be a number of dB, not {value!r}")
                return cls(float(value), f"{p.name} ({key})")
        value = mic.get("offset_db")
        if value is None:
            return cls(None, "none")
        return cls(float(value), "noise.mic.offset_db in config/zones.yaml")


class Activity:
    """Is the robot making noise (or being talked to)? Thread-safe: the voice calls from its playback thread.
    A reading covers the `chunk_s` before it arrives, so activity at any time in the last chunk_s + grace_s marks it."""

    def __init__(self, chunk_s: float = 0.5, grace_s: float = 0.5, clock: Callable[[], float] = time.monotonic):
        self.chunk_s, self.grace_s, self.clock = chunk_s, grace_s, clock
        self._lock = threading.Lock()
        self._on: dict = {}                          # kind -> True while it lasts
        self._last: dict = {}                        # kind -> when it was last seen going on or off

    def set(self, kind: str, on: bool) -> None:
        now = self.clock()
        with self._lock:
            if on or self._on.get(kind):
                self._last[kind] = now
            self._on[kind] = bool(on)

    def pulse(self, kind: str) -> None:
        """Something that happened just now (the base moved): busy for the next chunk_s + grace_s."""
        with self._lock:
            self._last[kind] = self.clock()

    def busy(self) -> List[str]:
        """What makes the reading arriving now the robot's own ([] = it is the room)."""
        now = self.clock()
        window = self.chunk_s + self.grace_s
        with self._lock:
            return sorted(k for k in set(self._on) | set(self._last)
                          if self._on.get(k) or now - self._last.get(k, -1e9) <= window)


class NoiseLog:
    """Rows in the Dell noise_logger's CSV format (one microphone: left = right = overall, balance 0), appended, never
    overwritten (the Dell's log was lost at every restart). time_s is the Unix time."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.rows = 0

    def write(self, t: float, x: float, y: float, level_dbfs: float, level_db: Optional[float]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        new = not self.path.exists() or self.path.stat().st_size == 0
        f_dbfs = f"{level_dbfs:.1f}"
        f_db = "" if level_db is None else f"{level_db:.1f}"
        with open(self.path, "a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if new:
                w.writerow(LOG_COLUMNS)
            w.writerow([f"{t:.2f}", f"{x:.3f}", f"{y:.3f}", f_dbfs, f_dbfs, f_dbfs, "0.0", f_db, f_db, f_db])
        self.rows += 1


def source_gain_db(mic_name: Optional[str]) -> Optional[float]:
    """The PipeWire/PulseAudio volume of the microphone in dB (its hardware gain on this USB mic), or None if unknown."""
    try:
        from robot.drivers.audio import find_device
        device = find_device("sources", mic_name) if mic_name else "@DEFAULT_SOURCE@"
        out = subprocess.run(["pactl", "get-source-volume", device], capture_output=True, text=True, timeout=5).stdout
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    m = re.search(r"(-?\d+(?:\.\d+)?) dB", out)
    return float(m.group(1)) if m else None


class MicNoiseMeter:
    """Reads the microphone in a thread, decides on the event loop: a NoiseReading (source "mic") on the bus every chunk_s,
    and the room's readings logged with the base's position."""

    def __init__(self, bus, audio, settings: dict, calibration: MicCalibration, log_path: Optional[Path],
                 nav_active: Callable[[], bool] = lambda: False, clock: Callable[[], float] = time.monotonic,
                 wall: Callable[[], float] = time.time):
        self.bus, self.audio, self.settings, self.calibration = bus, audio, dict(settings), calibration
        self.chunk_s = float(self.settings.get("chunk_s", 0.5))
        self.mode = str(self.settings.get("level_mode", "peak"))
        self.pose_max_age_s = float(self.settings.get("pose_max_age_s", 6.0))
        self.activity = Activity(self.chunk_s, float(self.settings.get("grace_s", 0.5)), clock)
        self.noise_log = NoiseLog(log_path) if log_path else None
        self.nav_active, self.clock, self.wall = nav_active, clock, wall
        self.pose: Optional[tuple] = None            # (x, y, yaw, localised, when it came)
        self.last: Optional[dict] = None             # the last reading, for the operator page
        self.counts = {"room": 0, "robot_noise": 0, "logged": 0, "no_pose": 0}
        self.gain_db: Optional[float] = None
        self.gain_warning: Optional[str] = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        bus.subscribe(PoseUpdated, self._on_pose)

    # ---- inputs from the rest of the robot ----
    def set_speaking(self, speaking: bool) -> None:
        self.activity.set("speaking", speaking)

    def mic_status(self, kind: str) -> None:
        """The listener's status (listening, hearing, transcribing, idle): recording means the visitor is talking to us."""
        self.activity.set("listening", kind in ("listening", "hearing"))

    def _on_pose(self, event: PoseUpdated) -> None:
        now = self.clock()
        last = self.pose
        if last is not None:
            turned = abs(math.atan2(math.sin(event.yaw - last[2]), math.cos(event.yaw - last[2])))
            if math.hypot(event.x - last[0], event.y - last[1]) >= MOVED_M or turned >= TURNED_RAD:
                self.activity.pulse("moving")
        self.pose = (event.x, event.y, event.yaw, bool(event.localised), now)

    # ---- the readings ----
    def check_gain(self, mic_name: Optional[str]) -> Optional[str]:
        """Compare the mic's gain with the one the calibration was made at; a warning text, or None."""
        expected = self.settings.get("expected_gain_db")
        self.gain_db = source_gain_db(mic_name)
        if expected is None or not self.calibration.calibrated:
            return None
        if self.gain_db is None:
            self.gain_warning = "could not read the microphone's gain (pactl): the dB are right only at the calibration's gain"
        elif abs(self.gain_db - float(expected)) > 0.5:
            self.gain_warning = (f"the microphone's gain is {self.gain_db:g} dB, the calibration was made at {float(expected):g} dB: "
                                 f"the levels are about {self.gain_db - float(expected):+.1f} dB off. Set it back with "
                                 f"`pactl set-source-volume <mic> {float(expected):g}dB`")
        return self.gain_warning

    def on_level(self, level_dbfs: float) -> None:
        """A reading of the room (or not). Runs on the event loop."""
        busy = self.activity.busy()
        if self.nav_active():
            busy = sorted(set(busy) | {"moving"})
        level_db = self.calibration.to_db(level_dbfs)
        t = self.wall()
        robot_noise = bool(busy)
        self.last = {"overall": level_db if level_db is not None else round(level_dbfs, 1), "dbfs": round(level_dbfs, 1),
                     "unit": "dB" if level_db is not None else "dBFS", "calibrated": level_db is not None,
                     "robot_noise": robot_noise, "busy": busy, "t": round(t, 3), "source": "Jetson microphone"}
        self.counts["robot_noise" if robot_noise else "room"] += 1
        if self.bus is not None and self._loop is not None:
            self._loop.create_task(self.bus.publish(NoiseReading(
                self.last["overall"], self.last["overall"], None, None, self.last["unit"], self.last["calibrated"],
                robot_noise, t, source="mic")))
        if robot_noise or self.noise_log is None:
            return
        pose = self.pose
        if pose is None or not pose[3] or self.clock() - pose[4] > self.pose_max_age_s:
            self.counts["no_pose"] += 1                  # not localised, or the link stopped sending poses: no position to log
            return
        self.noise_log.write(t, pose[0], pose[1], level_dbfs, level_db)
        self.counts["logged"] += 1

    def info(self) -> dict:
        """For the operator page's Noise line (same keys as the base's noise block) and the state."""
        body = dict(self.last or {"overall": None, "unit": "dB" if self.calibration.calibrated else "dBFS",
                                  "calibrated": self.calibration.calibrated, "robot_noise": False, "source": "Jetson microphone"})
        body.update(counts=dict(self.counts), log=str(self.noise_log.path) if self.noise_log else None,
                    calibration=self.calibration.source, gain_db=self.gain_db, gain_warning=self.gain_warning)
        return body

    # ---- the microphone thread ----
    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self._thread = threading.Thread(target=self._run, name="mic-noise", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        per = max(1, round(self.chunk_s / FRAME_S))
        while not self._stop.is_set():
            frames: List[bytes] = []
            try:
                with closing(self.audio.stream(chunk_s=FRAME_S)) as stream:
                    for frame in stream:
                        if self._stop.is_set():
                            return
                        frames.append(frame)
                        if len(frames) >= per:
                            level = chunk_level(frames, self.mode)
                            frames = []
                            self._loop.call_soon_threadsafe(self.on_level, level)
            except (OSError, ValueError, RuntimeError) as exc:
                log.warning("[noise] the microphone stopped (%s)", exc)
            if not self._stop.wait(5.0):                 # parecord ended (mic unplugged?): try again
                log.warning("[noise] no audio from the microphone: trying again")


class SoundMapUpdater:
    """Rebuilds the sound map (data/noise/noise_grid.json) from the noise logs while new rows come in, the same way
    `tools/noise_map.py` does by hand. The grid that was there first is kept once as noise_grid.before_mic.json."""

    def __init__(self, meter: MicNoiseMeter, settings: dict, root: Path, out: Path):
        self.meter, self.root, self.out = meter, Path(root), Path(out)
        self.every_s = float(settings.get("map_every_s", 60))
        self.cell = float(settings.get("map_cell_m", 0.5))
        self.min_n = int(settings.get("map_min_n", 3))
        self.floor = settings.get("map_floor_db")
        self.logs = list(settings.get("map_logs") or [])
        self.built_at_rows = 0
        self.last: Optional[dict] = None

    def _sources(self) -> List[dict]:
        out = []
        for entry in self.logs:
            entry = {"path": entry} if isinstance(entry, str) else dict(entry)
            p = Path(entry["path"])
            entry["path"] = p if p.is_absolute() else self.root / p
            out.append(entry)
        return out

    def build(self) -> Optional[dict]:
        """Read every log that exists, write the grid. Returns the grid, or None if there is nothing to map yet."""
        from tools import noise_map
        rows: list = []
        calibrated, used = True, []
        for src in self._sources():
            if not src["path"].exists():
                continue
            odom = src.get("odom_to_map")
            r, cal, _ = noise_map.read_rows([src["path"]], "left", tuple(odom) if odom else None, src.get("until_s"))
            if r:
                rows += r
                calibrated = calibrated and cal
                used.append(src["path"].name)
        if not rows:
            return None
        grid = noise_map.build(rows, calibrated, self.cell, self.min_n, None if self.floor is None else float(self.floor))
        grid.update(mic="left", source=used, updated_by="robot (robot/perception/mic_noise.py)")
        self.out.parent.mkdir(parents=True, exist_ok=True)
        backup = self.out.with_name(self.out.stem + ".before_mic.json")
        if self.out.exists() and not backup.exists():
            shutil.copy2(self.out, backup)
        tmp = self.out.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(grid, indent=1), encoding="utf-8")
        os.replace(tmp, self.out)                        # the page never reads half a file
        self.last = {"made": grid["made"], "readings": grid["readings"], "cells": len(grid["cells"]), "sources": used}
        return grid

    async def run(self) -> None:
        while True:
            await asyncio.sleep(self.every_s)
            log_ = self.meter.noise_log
            if log_ is None or log_.rows == self.built_at_rows:
                continue                                  # nothing new: the map stands
            self.built_at_rows = log_.rows
            try:
                grid = await asyncio.to_thread(self.build)
            except (OSError, ValueError) as exc:
                log.warning("[noise] could not update the sound map: %s", exc)
                continue
            if grid is not None:
                log.info("[noise] sound map updated: %d readings, %d squares", grid["readings"], len(grid["cells"]))


def start_mic_noise(app, audio, loop: asyncio.AbstractEventLoop, say: Callable[[str], None] = print, real_base: bool = True):
    """With config/zones.yaml `noise.source: mic`: start the meter on `audio` (drivers.audio.Audio) and the sound-map updater.
    Returns (meter, updater task), or (None, None) when the noise is not measured here. The voice and the listener tell the
    meter when the robot speaks or is being spoken to (App.mic_status forwards the listener's status).
    real_base: False with the fake base or none: the noise still decides the zone, but nothing is logged and the sound map is
    left alone (a pretend position would put the room's noise at made-up places)."""
    cfg = app.cfg
    noise = cfg.noise
    if noise.get("source") != "mic" or not noise.get("enabled", True):
        return None, None
    if audio is None or not hasattr(audio, "stream"):
        say("  noise: config says the Jetson's microphone measures it, but there is no microphone here (start with the speaker on)")
        return None, None
    mic = dict(noise.get("mic") or {})
    try:
        calibration = MicCalibration.from_settings(mic, ROOT)
    except (OSError, ValueError) as exc:
        say(f"  noise: the calibration cannot be read ({exc}): levels stay uncalibrated dBFS")
        calibration = MicCalibration(None, "unreadable")
    link = app.link

    def nav_active() -> bool:
        return link is not None and (link.info().get("nav") or {}).get("status") == "active"

    log_path = cfg.path(mic["log"]) if mic.get("log") and real_base else None
    meter = MicNoiseMeter(app.bus, audio, mic, calibration, log_path, nav_active=nav_active)
    told = app.actuators.voice.on_speaking            # the base still hears about the speaking (its own logger, if any)

    def speaking(on: bool) -> None:
        meter.set_speaking(on)
        if told is not None:
            told(on)

    app.actuators.voice.on_speaking = speaking
    app.mic_noise = meter
    warning = meter.check_gain(cfg.robot.get("devices", {}).get("mic"))
    meter.start(loop)
    unit = f"dB (calibration: {calibration.source})" if calibration.calibrated else "dBFS, NOT calibrated"
    where = (f"room readings with a position go to {log_path}" if log_path else
             "not logged and the sound map is left as it is (no real base)" if not real_base else "not logged (no noise.mic.log)")
    say(f"  noise: measured by the Jetson's microphone between conversations, {unit}; {where}")
    if warning:
        say(f"  noise: WARNING: {warning}")
    task = None
    if not mic.get("update_map", True):
        say("  noise: the sound map is NOT updated from the microphone (noise.mic.update_map: false)")
    elif log_path is not None and mic.get("map_logs"):
        out = ROOT / "data" / "noise" / "noise_grid.json"
        updater = SoundMapUpdater(meter, mic, ROOT, out)
        task = loop.create_task(updater.run())
        say(f"  noise: the sound map ({out.relative_to(ROOT)}) is rebuilt every {updater.every_s:g} s while new readings come in")
    return meter, task


def main(argv=None) -> int:
    """`python -m robot.perception.mic_noise [--seconds 10]`: print the room's level from the Jetson's microphone, to hold
    next to a phone sound meter (the two should agree within a few dB at the calibration's gain). Nothing is logged."""
    import argparse
    import statistics
    from robot.config import load_config
    from robot.drivers.audio import Audio
    from robot.bus import Bus
    ap = argparse.ArgumentParser(description=main.__doc__)
    ap.add_argument("--seconds", type=float, default=10.0)
    args = ap.parse_args(argv)
    cfg = load_config()
    mic = dict(cfg.noise.get("mic") or {})
    name = cfg.robot.get("devices", {}).get("mic")
    calibration = MicCalibration.from_settings(mic, ROOT)
    bus, got = Bus(), []
    bus.subscribe(NoiseReading, lambda r: (got.append(r.overall), print(f"  {r.overall:6.1f} {r.unit}", flush=True)))
    meter = MicNoiseMeter(bus, Audio(mic=name), mic, calibration, None)
    print(f"microphone {name or 'default'}, calibration: {calibration.source}, gain {source_gain_db(name)} dB")
    if meter.check_gain(name):
        print(f"WARNING: {meter.gain_warning}")

    async def go():
        meter.start(asyncio.get_running_loop())
        await asyncio.sleep(args.seconds)
        meter.stop()
    asyncio.run(go())
    if got:
        print(f"median {statistics.median(got):.1f}, min {min(got):.1f}, max {max(got):.1f} ({len(got)} readings, loudest 50 ms of each half second)")
    return 0 if got else 1


if __name__ == "__main__":
    raise SystemExit(main())
