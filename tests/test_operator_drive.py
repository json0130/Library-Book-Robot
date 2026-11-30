"""The operator's `drive <x> <y> [yaw]` and `stop`: what is sent to the base, and every reason it is refused."""

import asyncio
import logging
import math
import unittest

from robot.operator import Operator
from tests.test_returning_link import link_app, navigate


def operator(app, said):
    return Operator(app, said.append)


def run(coro):
    return asyncio.run(coro)


class DriveTest(unittest.TestCase):
    def setUp(self):
        self.app, self.link = link_app()
        self.link.pose = {"x": 1.0, "y": 1.0, "yaw": 0.5, "localised": True}
        self.said = []
        self.op = operator(self.app, self.said)

    def tearDown(self):
        logging.disable(logging.NOTSET)

    def test_a_point_is_sent_facing_the_way_it_travels(self):
        self.assertTrue(run(self.op.run("drive", "3.0 1.0")))
        goal = self.link.goals[-1]
        self.assertEqual(goal[1:3], (3.0, 1.0))
        self.assertAlmostEqual(goal[3], 0.0)
        self.assertTrue(run(self.op.run("drive", "1.0 3.0")))
        self.assertAlmostEqual(self.link.goals[-1][3], math.pi / 2)

    def test_an_explicit_yaw_wins_and_commas_are_fine(self):
        self.assertTrue(run(self.op.run("drive", "2.5, 1.5, -1.2")))
        self.assertEqual(self.link.goals[-1][1:], (2.5, 1.5, -1.2))

    def test_a_target_on_the_spot_keeps_the_heading(self):
        self.assertTrue(run(self.op.run("drive", "1.01 1.0")))
        self.assertAlmostEqual(self.link.goals[-1][3], 0.5)

    def test_bad_arguments_send_nothing(self):
        for arg in ("", "1", "a b", "1 2 3 4", "nan 1", "inf 1"):
            self.assertFalse(run(self.op.run("drive", arg)), arg)
        self.assertEqual(self.link.goals, [])
        self.assertIn("usage: drive", self.said[-1])

    def test_not_while_the_dialogue_is_on_a_trip(self):
        navigate(self.app)
        before = len(self.link.goals)
        self.assertFalse(run(self.op.run("drive", "2 2")))
        self.assertEqual(len(self.link.goals), before)
        self.assertIn("trip of its own", self.said[-1])

    def test_not_when_the_link_is_down_or_the_base_is_lost(self):
        self.link.up = False
        self.assertFalse(run(self.op.run("drive", "2 2")))
        self.assertIn("not reachable", self.said[-1])
        self.link.up, self.link.localised, self.link.is_localised = True, False, False
        self.assertFalse(run(self.op.run("drive", "2 2")))
        self.assertEqual(self.link.goals, [])

    def test_a_point_of_the_bases_map_outside_the_floor_plan_is_sent(self):
        self.app.actuators.nav.plan = type("P", (), {"station": None, "floor": lambda self, level: type("F", (), {"width": 12, "height": 8, "level": 1})()})()
        self.app.actuators.nav.floor = 1
        self.link.pose = {"x": -0.3, "y": 1.0, "yaw": 0.5, "localised": True}
        self.assertTrue(run(self.op.run("drive", "-0.90 0.94")), self.said)
        self.assertEqual(self.link.goals[-1][1:3], (-0.9, 0.94))

    def test_not_a_point_far_outside(self):
        self.assertFalse(run(self.op.run("drive", "5000 5000")))
        self.assertIn("not sent", self.said[-1])
        self.assertEqual(self.link.goals, [])

    def test_can_be_switched_off(self):
        self.app.cfg.robot.setdefault("turtlebot", {})["operator_drive"] = False
        self.assertFalse(run(self.op.run("drive", "2 2")))
        self.assertIn("switched off", self.said[-1])
        self.assertEqual(self.link.goals, [])
        self.assertTrue(run(self.op.run("stop")), "stop is always allowed")

    def test_stop_cancels_the_goal_and_works_with_no_goal(self):
        run(self.op.run("drive", "2 2"))
        self.assertTrue(run(self.op.run("stop")))
        self.assertTrue(self.link.cancelled)
        self.assertTrue(run(self.op.run("stop")))

    def test_the_page_is_told_what_happened(self):
        run(self.op.run("drive", "1"))
        first = self.app.state_info()["operator_note"]
        run(self.op.run("stop"))
        second = self.app.state_info()["operator_note"]
        self.assertGreater(second["id"], first["id"])
        self.assertIn("stop", second["text"])


class NoBaseTest(unittest.TestCase):
    def test_without_a_base_drive_and_stop_say_so(self):
        from robot.app import build_app, fake_drivers
        from robot.actuation.face import FaceDisplay
        from robot.config import load_config
        logging.disable(logging.INFO)
        try:
            app = build_app(load_config(), fake_drivers(), face=FaceDisplay(enabled=False), log_sessions=False, persist_storage=False)
            said = []
            op = operator(app, said)
            self.assertFalse(run(op.run("drive", "1 1")))
            self.assertFalse(run(op.run("stop")))
            self.assertIn("no base", said[0])
        finally:
            logging.disable(logging.NOTSET)


if __name__ == "__main__":
    unittest.main()


class LocaliseTest(unittest.TestCase):
    """The operator page's Localise button (`localise [station]`), end to end: the real link over HTTP to the fake base."""

    def setUp(self):
        from robot.app import build_app, fake_drivers
        from robot.config import load_config
        from robot.actuation.face import FaceDisplay
        from robot.sim.base import start_fake_base
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.cfg = load_config()
        self.cfg.robot.setdefault("books", {})["online_fallback"] = False
        self.fake = start_fake_base(self.cfg, unlocalised_for=3600)       # not localised until asked
        self.addCleanup(self.fake.stop)
        self.app = build_app(self.cfg, fake_drivers(), face=FaceDisplay(enabled=False), log_sessions=False,
                             persist_storage=False, link=self.fake.make_link(self.cfg))
        self.said = []
        self.op = operator(self.app, self.said)

    def press(self, arg=""):
        async def go():
            return await self.op.run("localise", arg)
        return run(go())

    def test_not_localised_it_asks_the_base_and_reports_where_the_robot_is(self):
        self.assertTrue(self.press())
        self.assertIn("checked where it is", " ".join(self.said))
        self.assertIn("localised: the robot is at (", self.said[-1])
        self.assertTrue(self.fake.model.localised)
        self.assertTrue(self.press())                                     # already localised: only says so
        self.assertIn("localised: the robot is at (", self.said[-1])
        self.assertEqual([h for _, h in self.fake.model.history if h.startswith("localise")], ["localise"])

    def test_at_the_station_puts_the_robot_back_on_the_station(self):
        self.fake.model.x, self.fake.model.y = 3.0, 3.0
        self.assertTrue(self.press("station"))
        self.assertEqual((self.fake.model.x, self.fake.model.y, self.fake.model.yaw), self.fake.model.station)
        self.assertIn("starts again at the station", " ".join(self.said))

    def test_a_base_that_does_not_answer_says_what_to_check(self):
        self.fake.stop()
        self.assertFalse(self.press())
        self.assertIn("does not answer", self.said[-1])
        self.assertIn("run_robot_link.sh", self.said[-1])

    def test_an_older_dell_without_the_request_is_told_to_update(self):
        from robot.drivers.turtlebot_link import ApiError

        def old_dell(at_station=False):
            raise ApiError(404, "not_found")
        self.app.link.localise = old_dell
        self.assertFalse(self.press())
        self.assertIn("git pull", self.said[-1])

    def test_no_base_at_all(self):
        self.app.link = None
        self.assertFalse(self.press())
        self.assertIn("there is no base", self.said[-1])
