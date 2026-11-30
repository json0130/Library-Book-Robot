"""The Jetson's microphone as the noise meter (robot/perception/mic_noise.py): levels, calibration, the robot's own noise,
the log with positions and the sound map rebuilt from it."""

import array
import asyncio
import csv
import json
import math
import tempfile
import unittest
from pathlib import Path

from robot.bus import Bus
from robot.events import NoiseReading, PoseUpdated
from robot.perception import mic_noise as mn
from tests.test_noise_zone import run, zone_app
from tools import noise_map

FRAME = int(mn.RATE * mn.FRAME_S)


def tone(amplitude: int, n: int = FRAME) -> bytes:
    """n samples of a square wave of this amplitude: its RMS is the amplitude."""
    return array.array("h", [amplitude if i % 2 else -amplitude for i in range(n)]).tobytes()


class Clock:
    def __init__(self, t=100.0):
        self.t = t

    def __call__(self):
        return self.t


class LevelTest(unittest.TestCase):
    def test_silence_full_scale_and_a_tenth(self):
        self.assertEqual(mn.dbfs(tone(0)), -96.0)
        self.assertAlmostEqual(mn.dbfs(tone(32767)), 0.0, places=2)
        self.assertAlmostEqual(mn.dbfs(tone(3277)), -20.0, places=1)

    def test_peak_is_the_loudest_frame_and_average_the_whole(self):
        frames = [tone(100)] * 9 + [tone(10000)]
        self.assertAlmostEqual(mn.chunk_level(frames, "peak"), 20 * math.log10(10000 / 32768), places=1)
        self.assertLess(mn.chunk_level(frames, "average"), mn.chunk_level(frames, "peak") - 5)


class CalibrationTest(unittest.TestCase):
    def test_the_offset_from_the_config(self):
        cal = mn.MicCalibration.from_settings({"offset_db": 97.25}, Path("/nonexistent"))
        self.assertTrue(cal.calibrated)
        self.assertEqual(cal.to_db(-48.5), 48.8)

    def test_no_offset_means_dbfs(self):
        cal = mn.MicCalibration.from_settings({}, Path("/nonexistent"))
        self.assertFalse(cal.calibrated)
        self.assertIsNone(cal.to_db(-48.5))

    def test_a_calibration_file_wins_and_the_dells_format_is_read(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "cal.json").write_text(json.dumps({"left_offset_db": 95.0, "right_offset_db": 99.0}))
            cal = mn.MicCalibration.from_settings({"offset_db": 97.25, "calibration_file": "cal.json"}, root)
            self.assertEqual(cal.offset_db, 95.0)
            cal = mn.MicCalibration.from_settings({"offset_db": 97.25, "calibration_file": "cal.json", "calibration_mic": "right"}, root)
            self.assertEqual(cal.offset_db, 99.0)
            (root / "cal.json").write_text(json.dumps({"offset_db": 90.5}))
            self.assertEqual(mn.MicCalibration.from_settings({"calibration_file": "cal.json"}, root).offset_db, 90.5)
            (root / "cal.json").write_text(json.dumps({"offset_db": "loud"}))
            with self.assertRaises(ValueError):
                mn.MicCalibration.from_settings({"calibration_file": "cal.json"}, root)

    def test_a_missing_file_falls_back_to_the_offset(self):
        cal = mn.MicCalibration.from_settings({"offset_db": 97.25, "calibration_file": "nope.json"}, Path("/nonexistent"))
        self.assertEqual(cal.offset_db, 97.25)

    def test_the_shipped_config_is_calibrated_at_the_logs_offset(self):
        from robot.config import load_config
        mic = load_config().noise["mic"]
        self.assertEqual(load_config().noise["source"], "mic")
        self.assertEqual(mic["offset_db"], 97.24)          # the Dell's ~/noise_calibration.json of 2026-11-18
        self.assertEqual(mic["expected_gain_db"], 0.0)     # made at 100 % capture gain


class ActivityTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.a = mn.Activity(0.5, 0.5, self.clock)

    def test_speaking_counts_while_on_and_for_a_second_after(self):
        self.assertEqual(self.a.busy(), [])
        self.a.set("speaking", True)
        self.clock.t += 30
        self.assertEqual(self.a.busy(), ["speaking"])
        self.a.set("speaking", False)
        self.clock.t += 0.9
        self.assertEqual(self.a.busy(), ["speaking"])
        self.clock.t += 0.2
        self.assertEqual(self.a.busy(), [])

    def test_off_without_on_is_nothing(self):
        self.a.set("listening", False)
        self.assertEqual(self.a.busy(), [])

    def test_a_pulse_lasts_one_reading_and_the_grace(self):
        self.a.pulse("moving")
        self.clock.t += 1.0
        self.assertEqual(self.a.busy(), ["moving"])
        self.clock.t += 0.1
        self.assertEqual(self.a.busy(), [])


class MeterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log = Path(self.tmp.name) / "noise_log_jetson.csv"
        self.clock = Clock()
        self.bus = Bus()
        self.got = []
        self.bus.subscribe(NoiseReading, self.got.append)
        self.nav = [False]
        self.meter = mn.MicNoiseMeter(self.bus, None, {}, mn.MicCalibration(97.25), self.log,
                                      nav_active=lambda: self.nav[0], clock=self.clock, wall=lambda: 1795700000.0)

    def levels(self, *values, step=0.5):
        async def go():
            self.meter._loop = asyncio.get_running_loop()
            for v in values:
                self.clock.t += step
                self.meter.on_level(v)
                await asyncio.sleep(0)
            await asyncio.sleep(0)
        asyncio.run(go())

    def pose(self, x, y, yaw=0.0, localised=True):
        async def go():
            await self.bus.publish(PoseUpdated(x, y, yaw, localised))
        asyncio.run(go())

    def rows(self):
        with open(self.log, newline="") as f:
            return list(csv.DictReader(f))

    def test_a_reading_goes_to_the_bus_from_the_mic_in_calibrated_db(self):
        self.levels(-48.5)
        self.assertEqual(len(self.got), 1)
        r = self.got[0]
        self.assertEqual((r.overall, r.unit, r.calibrated, r.robot_noise, r.source), (48.8, "dB", True, False, "mic"))

    def test_room_readings_with_a_localised_pose_are_logged_in_the_dells_format(self):
        self.pose(1.0, 2.0)
        self.levels(-48.5, -40.0)
        rows = self.rows()
        self.assertEqual(list(rows[0]), mn.LOG_COLUMNS)
        self.assertEqual([(r["x_m"], r["y_m"], r["left_dB"], r["left_sound_dB"]) for r in rows],
                         [("1.000", "2.000", "-48.5", "48.8"), ("1.000", "2.000", "-40.0", "57.2")])
        read, calibrated, skipped = noise_map.read_rows([self.log], "left")
        self.assertEqual((read, calibrated, skipped), ([(1.0, 2.0, 48.8), (1.0, 2.0, 57.2)], True, 0))

    def test_while_the_robot_speaks_the_reading_is_its_own_and_not_logged(self):
        self.pose(1.0, 2.0)
        self.meter.set_speaking(True)
        self.levels(-20.0)
        self.meter.set_speaking(False)
        self.levels(-20.0, step=0.4)                      # still within the second after
        self.levels(-48.5, step=1.0)
        self.assertEqual([r.robot_noise for r in self.got], [True, True, False])
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.meter.counts["robot_noise"], 2)

    def test_while_the_visitor_talks_to_the_robot_nothing_is_logged(self):
        self.pose(1.0, 2.0)
        self.meter.mic_status("listening")
        self.levels(-30.0)
        self.meter.mic_status("hearing")
        self.levels(-30.0)
        self.meter.mic_status("transcribing")
        self.levels(-48.5, step=1.1)
        self.assertEqual([r.robot_noise for r in self.got], [True, True, False])
        self.assertEqual(self.got[0].source, "mic")
        self.assertEqual(len(self.rows()), 1)

    def test_a_moving_base_or_a_goal_being_driven_is_the_robots_noise(self):
        self.pose(1.0, 2.0)
        self.pose(1.1, 2.0)                               # moved 10 cm
        self.levels(-40.0)
        self.levels(-48.5, step=1.1)
        self.pose(1.1, 2.0, yaw=0.2)                      # turned on the spot
        self.levels(-40.0)
        self.nav[0] = True                                # a goal: driving although the last pose did not move yet
        self.levels(-40.0, step=2.0)
        self.assertEqual([r.robot_noise for r in self.got], [True, False, True, True])
        self.assertEqual(self.meter.last["busy"], ["moving"])
        self.assertEqual(len(self.rows()), 1)

    def test_no_row_without_a_localised_fresh_pose(self):
        self.levels(-48.5)                                # no pose yet
        self.pose(1.0, 2.0, localised=False)
        self.levels(-48.5)
        self.pose(1.0, 2.0)
        self.clock.t += 7                                 # the link stopped sending poses
        self.levels(-48.5)
        self.assertFalse(self.log.exists())
        self.assertEqual(self.meter.counts["no_pose"], 3)
        self.assertEqual(len(self.got), 3)                # the zone still hears the room

    def test_the_log_is_appended_never_overwritten(self):
        self.pose(1.0, 2.0)
        self.levels(-48.5)
        again = mn.MicNoiseMeter(Bus(), None, {}, mn.MicCalibration(97.25), self.log, clock=self.clock)
        again.pose = (3.0, 4.0, 0.0, True, self.clock.t)
        again._loop = None
        again.on_level(-45.0)
        self.assertEqual([r["x_m"] for r in self.rows()], ["1.000", "3.000"])

    def test_uncalibrated_readings_stay_dbfs(self):
        meter = mn.MicNoiseMeter(self.bus, None, {}, mn.MicCalibration(None), None, clock=self.clock)
        meter.on_level(-48.5)
        self.assertEqual((meter.last["overall"], meter.last["unit"], meter.last["calibrated"]), (-48.5, "dBFS", False))

    def test_a_different_gain_is_reported(self):
        meter = mn.MicNoiseMeter(self.bus, None, {"expected_gain_db": -7.8}, mn.MicCalibration(97.25), None)
        original = mn.source_gain_db
        try:
            mn.source_gain_db = lambda name: -7.8
            self.assertIsNone(meter.check_gain("MV_USB_MIC"))
            mn.source_gain_db = lambda name: 0.0
            self.assertIn("+7.8 dB off", meter.check_gain("MV_USB_MIC"))
            mn.source_gain_db = lambda name: None
            self.assertIn("could not read", meter.check_gain("MV_USB_MIC"))
        finally:
            mn.source_gain_db = original


class FakeAudio:
    """A microphone that gives `n` frames of one level, then ends."""

    def __init__(self, amplitude: int, n: int):
        self.amplitude, self.n = amplitude, n

    def stream(self, chunk_s=0.1, skip_s=0.4):
        for _ in range(self.n):
            yield tone(self.amplitude, int(mn.RATE * chunk_s))


class ThreadTest(unittest.TestCase):
    def test_the_microphone_thread_makes_one_reading_per_half_second_of_audio(self):
        bus, got = Bus(), []
        bus.subscribe(NoiseReading, got.append)
        meter = mn.MicNoiseMeter(bus, FakeAudio(3277, 20), {}, mn.MicCalibration(97.25), None)

        async def go():
            meter.start(asyncio.get_running_loop())
            for _ in range(100):
                await asyncio.sleep(0.01)
                if len(got) >= 2:
                    break
            meter.stop()
        asyncio.run(go())
        self.assertEqual(len(got), 2)                     # 20 frames of 50 ms = two readings
        self.assertEqual(got[0].overall, round(mn.dbfs(tone(3277)) + 97.25, 1))


class SoundMapTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.out = self.root / "data" / "noise" / "noise_grid.json"

    def write_log(self, name, rows):
        log = mn.NoiseLog(self.root / name)
        for x, y, v in rows:
            log.write(0.0, x, y, v - 97.25, v)
        return log

    def updater(self, logs, **kw):
        meter = mn.MicNoiseMeter(Bus(), None, {}, mn.MicCalibration(97.25), None)
        return mn.SoundMapUpdater(meter, {"map_logs": logs, "map_min_n": 1, **kw}, self.root, self.out)

    def test_nothing_to_map_writes_nothing(self):
        self.assertIsNone(self.updater(["missing.csv"]).build())
        self.assertFalse(self.out.exists())

    def test_the_logs_are_put_together_and_the_first_grid_is_kept(self):
        self.out.parent.mkdir(parents=True)
        self.out.write_text('{"old": true}')
        self.write_log("survey.csv", [(0.1, 0.1, 50.0)] * 3)
        self.write_log("jetson.csv", [(2.1, 0.1, 60.0)] * 3)
        grid = self.updater(["survey.csv", "jetson.csv"], map_floor_db=49.3).build()
        self.assertEqual(json.loads(self.out.read_text()), grid)
        self.assertEqual(json.loads((self.out.parent / "noise_grid.before_mic.json").read_text()), {"old": True})
        self.assertEqual((grid["readings"], grid["calibrated"], grid["unit"], grid["mic"], grid["source"]),
                         (6, True, "dB", "left", ["survey.csv", "jetson.csv"]))
        self.assertEqual([(c["x"], c["median"]) for c in grid["cells"]], [(0.25, 50.0), (2.25, 60.0)])
        self.write_log("jetson.csv", [(2.1, 0.1, 70.0)] * 6)
        self.updater(["survey.csv", "jetson.csv"]).build()
        self.assertEqual(json.loads((self.out.parent / "noise_grid.before_mic.json").read_text()), {"old": True})   # kept once

    def test_an_odometry_frame_log_is_turned_onto_the_map(self):
        self.write_log("survey.csv", [(1.0, 0.0, 50.0)])
        grid = self.updater([{"path": "survey.csv", "odom_to_map": [90, 0, 0]}]).build()
        self.assertEqual([(c["x"], c["y"]) for c in grid["cells"]], [(0.25, 1.25)])

    def test_the_shipped_config_reproduces_the_map_of_2026_11_18(self):
        """The survey log turned with the config's correction gives the same squares as the map made that day (if both are here:
        data/noise and run_data are not in git)."""
        from robot.config import ROOT, load_config
        made, survey = ROOT / "data" / "noise" / "noise_grid.json", ROOT / "run_data" / "noise_log.csv"
        if not made.exists() or not survey.exists():
            self.skipTest("the 2026-11-18 survey log and map are not on this computer")
        old = json.loads(made.read_text())
        if old.get("updated_by"):
            before = made.with_name("noise_grid.before_mic.json")
            if not before.exists():
                self.skipTest("the map has been rebuilt and the first one was not kept")
            old = json.loads(before.read_text())
        mic = dict(load_config().noise["mic"], map_floor_db=49.3, map_min_n=3)       # that day's settings
        mic["map_logs"] = [{"path": "run_data/noise_log.csv", "odom_to_map": [19.1, -0.09, -0.09], "until_s": 450}]
        meter = mn.MicNoiseMeter(Bus(), None, {}, mn.MicCalibration(97.25), None)
        grid = mn.SoundMapUpdater(meter, mic, ROOT, self.out).build()
        self.assertEqual((grid["cells"], grid["points"], grid["readings"]), (old["cells"], old["points"], old["readings"]))

    def test_the_updater_rebuilds_only_when_new_rows_came_in(self):
        self.write_log("jetson.csv", [(0.1, 0.1, 50.0)])
        meter = mn.MicNoiseMeter(Bus(), None, {}, mn.MicCalibration(97.25), self.root / "jetson.csv")
        up = mn.SoundMapUpdater(meter, {"map_logs": ["jetson.csv"], "map_min_n": 1, "map_every_s": 0.01}, self.root, self.out)
        builds = []
        up.build = lambda: builds.append(1) or {"readings": 1, "cells": []}

        async def go():
            task = asyncio.create_task(up.run())
            await asyncio.sleep(0.05)
            meter.noise_log.rows += 1
            await asyncio.sleep(0.05)
            task.cancel()
        asyncio.run(go())
        self.assertEqual(len(builds), 1)


class AppTest(unittest.TestCase):
    def test_with_the_mic_as_source_the_bases_readings_are_ignored_and_the_mics_count(self):
        app = zone_app(source="mic", zone_from_pose=True, zone_dwell_s=0)
        run(app, PoseUpdated(4.0, 1.5, 0.0, True))
        for _ in range(10):
            app.now[0] += 0.5
            run(app, NoiseReading(70, 70, None, None, "dB", True, False, 0.0, source="base"))
        self.assertNotEqual(app.zone_source, "noise")
        for _ in range(10):
            app.now[0] += 0.5
            run(app, NoiseReading(70, 70, None, None, "dB", True, False, 0.0, source="mic"))
        self.assertEqual((app.context.zone, app.zone_source), ("common", "noise"))

    def test_the_operator_page_shows_the_mics_reading_and_the_listener_is_forwarded(self):
        app = zone_app(source="mic")
        meter = mn.MicNoiseMeter(app.bus, None, {}, mn.MicCalibration(97.25), None)
        app.mic_noise = meter
        meter.on_level(-48.5)
        noise = app.link_info()["noise"]
        self.assertEqual((noise["overall"], noise["unit"], noise["source"]), (48.8, "dB", "Jetson microphone"))
        app.mic_status("listening")
        self.assertEqual(meter.activity.busy(), ["listening"])

    def test_without_a_real_base_nothing_is_logged_and_the_map_is_left_alone(self):
        app = zone_app(source="mic")
        app.cfg.zones["noise"]["mic"] = {"offset_db": 97.25, "log": "run_data/x.csv", "map_logs": ["run_data/x.csv"]}
        original, said = mn.source_gain_db, []
        mn.source_gain_db = lambda name: None

        async def go():
            meter, task = mn.start_mic_noise(app, FakeAudio(0, 1), asyncio.get_running_loop(), say=said.append, real_base=False)
            meter.stop()
            return meter, task
        try:
            meter, task = asyncio.run(go())
        finally:
            mn.source_gain_db = original
        self.assertIsNone(meter.noise_log)
        self.assertIsNone(task)
        self.assertTrue(any("sound map is left as it is" in s for s in said))

    def test_start_mic_noise_is_off_with_the_base_as_source(self):
        app = zone_app(source="base")
        self.assertEqual(mn.start_mic_noise(app, FakeAudio(0, 1), None, say=lambda t: None), (None, None))
        self.assertIsNone(app.mic_noise)

    def test_start_mic_noise_tells_both_the_meter_and_the_base_about_speaking(self):
        app = zone_app(source="mic")
        told, said = [], []
        app.actuators.voice.on_speaking = told.append
        app.cfg.zones["noise"]["mic"] = {"offset_db": 97.25, "log": None}
        original = mn.source_gain_db
        mn.source_gain_db = lambda name: None

        async def go():
            meter, task = mn.start_mic_noise(app, FakeAudio(0, 1), asyncio.get_running_loop(), say=said.append)
            app.actuators.voice.on_speaking(True)
            meter.stop()
            return meter, task
        try:
            meter, task = asyncio.run(go())
        finally:
            mn.source_gain_db = original
        self.assertIs(app.mic_noise, meter)
        self.assertIsNone(task)                           # no log: no sound map to rebuild
        self.assertEqual(told, [True])
        self.assertEqual(meter.activity.busy(), ["speaking"])
        self.assertTrue(any("Jetson's microphone" in s for s in said))


if __name__ == "__main__":
    unittest.main()


class DemoSoundMapTest(unittest.TestCase):
    """tools/demo_sound_map.py: the staged levels of config/sound_demo.yaml."""

    def test_the_areas_get_their_levels_and_later_areas_win(self):
        from tools import demo_sound_map as demo
        cfg = {"levels": {"loud": 65, "quiet": 42}, "spacing_m": 0.5,
               "areas": [{"name": "room", "level": "quiet", "rect": [0, 0, 2, 2]},
                         {"name": "spot", "level": "loud", "circle": [1.25, 1.25, 0.3]}]}
        pts = demo.staged_points(cfg, demo.FreeFloor(Path("/nonexistent.yaml")))
        by = {(x, y): (db, name) for x, y, db, name in pts}
        self.assertEqual(by[(0.25, 0.25)], (42.0, "room"))
        self.assertEqual(by[(1.25, 1.25)], (65.0, "spot"))
        self.assertEqual(len(pts), 16)

    def test_the_staged_log_reads_as_a_calibrated_noise_log(self):
        from tools import demo_sound_map as demo
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "demo.csv"
            self.assertEqual(demo.write_log([(1.0, 2.0, 65.0, "x")], 5, log), 5)
            rows, calibrated, skipped = noise_map.read_rows([log], "left")
        self.assertTrue(calibrated)
        self.assertEqual(sorted(v for _, _, v in rows), [64.0, 64.5, 65.0, 65.5, 66.0])

    def test_the_shipped_demo_map_is_smooth_and_each_area_reads_as_asked(self):
        """2026-11-30: Fiction and the station loud, the way between them medium, Section 1 quiet, changing gradually."""
        from robot.config import ROOT
        from tools import demo_sound_map as demo
        import yaml
        cfg = yaml.safe_load((ROOT / "config" / "sound_demo.yaml").read_text())
        pts = demo.staged_points(cfg, demo.FreeFloor(Path("/nonexistent.yaml")))
        def core(name):
            area = next(a for a in cfg["areas"] if a["name"] == name)
            return [v for x, y, v, _ in pts if demo.distance_to(area, x, y) == 0]
        self.assertGreaterEqual(min(core("station")) + 0.5, 60)          # loud: the robot's common_above_db is 60
        self.assertGreaterEqual(min(core("Fiction")) + 0.5, 60)
        self.assertTrue(all(45 < v < 60 for v in core("between station and Fiction")))
        self.assertLessEqual(max(core("Section 1")), 45)                 # quiet: quiet_below_db is 45
        by = {(x, y): v for x, y, v, _ in pts}
        steps = [abs(v - by[(round(x + 0.25, 3), y)]) for (x, y), v in by.items() if (round(x + 0.25, 3), y) in by]
        self.assertLessEqual(max(steps), 3.5)                            # no jump of more than 3.5 dB per 25 cm (the steepest:
        #   between Section 1 and Fiction, 23 dB apart over 3 m)
