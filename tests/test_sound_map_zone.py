"""The zone from the sound map (config/zones.yaml sound_map, robot/services/sound_map.py), with the live microphone only shown
(noise.decides_zone: false): the demo set-up, where Fiction and the station are loud and Section 1 is quiet."""

import json
import os
import tempfile
import unittest
from pathlib import Path

from robot.app import build_plan
from robot.config import load_config
from robot.core.zones import ZoneResolver
from robot.events import NoiseReading
from robot.services.sound_map import SoundMap

ROOT = Path(__file__).resolve().parent.parent


def reading(db):
    return NoiseReading(db, db, db, 0.0, "dB", True, False, 0.0)


def grid(points):
    return {"available": True, "unit": "dB", "calibrated": True, "points": [{"x": x, "y": y, "n": n, "v": v} for x, y, n, v in points]}


class SoundMapTest(unittest.TestCase):
    def test_the_level_is_a_blend_of_the_nearby_points(self):
        m = SoundMap([(0.0, 0.0, 20, 60.0), (1.0, 0.0, 20, 40.0)])
        self.assertAlmostEqual(m.level_at(0.5, 0.0), 50.0, places=1)
        self.assertGreater(SoundMap([(0.0, 0.0, 20, 60.0), (2.0, 0.0, 20, 40.0)]).level_at(0.2, 0.0), 58)
        self.assertIsNone(m.level_at(10.0, 10.0))                                 # far from every point: the map knows nothing

    def test_only_clearly_quiet_or_loud_places_get_a_zone(self):
        m = SoundMap([(0.0, 0.0, 5, 40.0), (5.0, 0.0, 5, 65.0), (10.0, 0.0, 5, 52.0)])
        self.assertEqual(m.zone_at(0, 0, 45, 60), "quiet")
        self.assertEqual(m.zone_at(5, 0, 45, 60), "common")
        self.assertIsNone(m.zone_at(10, 0, 45, 60))                               # in between: the section decides

    def test_a_missing_or_empty_map_is_none(self):
        self.assertIsNone(SoundMap.load(ROOT / "no" / "such.json"))
        self.assertIsNone(SoundMap.from_json({"available": False, "points": [{"x": 0, "y": 0, "v": 40}]}))
        self.assertIsNone(SoundMap.from_json({"points": []}))


class SoundMapZoneTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "noise_grid.json"
        # loud around the station (0, 0), quiet around (-4, 4), in between at (-2, 2)
        self.path.write_text(json.dumps(grid([(x * 0.5, y * 0.5, 5, 70.0) for x in range(-2, 3) for y in range(-2, 3)]
                                             + [(-4 + x * 0.5, 4 + y * 0.5, 5, 40.0) for x in range(-2, 3) for y in range(-2, 3)]
                                             + [(-2.0, 2.0, 5, 52.0)])))
        self.cfg = load_config()
        self.cfg.zones.update(zone_from_pose=True, zone_dwell_s=0, sound_map=str(self.path), default_zone="common")
        self.cfg.zones.setdefault("noise", {})["decides_zone"] = False
        self.z = ZoneResolver(self.cfg, build_plan(self.cfg), {}, lambda: False, lambda: 0.0, level=99)

    def tearDown(self):
        self.tmp.cleanup()

    def test_the_zone_follows_the_map_where_the_base_is(self):
        self.z.on_pose(0.0, 0.0, True)
        self.assertEqual((self.z.decide().zone, self.z.decide().source), ("common", "map"))
        self.z.on_pose(-4.0, 4.0, True)
        self.assertEqual(self.z.decide().zone, "quiet")
        self.z.on_pose(-2.0, 2.0, True)                                           # in between: the default zone
        self.assertEqual(self.z.decide().zone, "common")

    def test_a_quiet_room_does_not_overrule_the_map_when_the_noise_does_not_decide(self):
        self.z.on_pose(0.0, 0.0, True)                                            # loud on the map...
        for _ in range(10):
            self.z.on_noise(reading(40))                                          # ...but quiet today
        d = self.z.decide()
        self.assertEqual((d.zone, d.source, d.noise_zone), ("common", "map", "quiet"))   # the live level is still shown

    def test_with_decides_zone_the_live_noise_wins_as_before(self):
        self.cfg.zones["noise"]["decides_zone"] = True
        z = ZoneResolver(self.cfg, build_plan(self.cfg), {}, lambda: False, lambda: 0.0, level=99)
        z.on_pose(0.0, 0.0, True)
        for _ in range(10):
            z.on_noise(reading(40))
        self.assertEqual((z.decide().zone, z.decide().source), ("quiet", "noise"))

    def test_a_new_map_file_is_read_again(self):
        self.z.on_pose(0.0, 0.0, True)
        self.assertEqual(self.z.decide().zone, "common")
        self.path.write_text(json.dumps(grid([(x * 0.5, y * 0.5, 5, 40.0) for x in range(-2, 3) for y in range(-2, 3)])))
        os.utime(self.path, (1, 1))                                               # a different mtime, however fast the test
        self.assertEqual(self.z.zone_at(0.0, 0.0)[0], "quiet")


class DemoConfigTest(unittest.TestCase):
    """The lab's demo set-up (config/zones.yaml + the staged data/noise/noise_grid.json from tools/demo_sound_map.py)."""

    def test_the_noise_follows_the_map_and_the_mic_does_not_redraw_it(self):
        cfg = load_config()
        self.assertTrue(cfg.zones.get("zone_from_pose"))
        self.assertEqual(cfg.zones.get("sound_map"), "data/noise/noise_grid.json")
        self.assertFalse(cfg.noise["decides_zone"])
        self.assertFalse(cfg.noise["mic"]["update_map"])

    @unittest.skipUnless((ROOT / "data" / "noise" / "noise_grid.json").exists(), "no sound map here")
    def test_the_patrol_stops_get_the_staged_zones(self):
        cfg = load_config()
        z = ZoneResolver(cfg, build_plan(cfg), {}, lambda: False, lambda: 0.0)
        if not json.loads((ROOT / "data" / "noise" / "noise_grid.json").read_text()).get("staged"):
            self.skipTest("the sound map here is not the staged demo one")
        self.assertEqual(z.zone_at(0.0, 0.0)[0], "common")                       # the station: loud
        self.assertEqual(z.zone_at(-0.14, 4.46)[0], "common")                    # Fiction (1-FIC-A): loud
        self.assertEqual(z.zone_at(-0.34, 4.16)[0], "common")                    # where the visitor stopped it on 1 Dec
        self.assertEqual(z.zone_at(-4.20, 4.40)[0], "quiet")                     # Section 1 (1-S1-A): quiet


if __name__ == "__main__":
    unittest.main()
