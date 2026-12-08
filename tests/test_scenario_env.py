"""The mock-test environment: the sound map (and the zone following it), the scripted LLM, interrupting steps, the new
expectations, and the LLM judge's parsing. The scenario runner itself is tested in tests/test_scenarios.py."""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from robot.app import build_plan
from robot.config import ROOT, load_config
from robot.core.zones import ZoneResolver
from robot.events import NoiseReading
from robot.scenarios import checks, judge
from robot.scenarios.script_llm import ScriptedLLM, request_kind
from robot.scenarios.spec import ScenarioError, load_all, parse_scenario
from robot.services import book_llm
from robot.services.llm import LLMError
from robot.services.sound_map import SoundMap

DEMO_MAP = ROOT / "scenarios" / "sound" / "demo_floor1.json"
BOOK = SimpleNamespace(title="Dune", author="Frank Herbert", genre="science fiction", subjects=["space"], summary="Sand.")


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def reading(db):
    return NoiseReading(db, db, db, 0.0, "dB", True, False, 0.0)


# ---------------------------------------------------------------------------------------------- the sound map
class SoundMapTest(unittest.TestCase):
    def test_level_is_the_pages_blend_and_unknown_far_away(self):
        m = SoundMap([(0.0, 0.0, 20, 60.0), (1.0, 0.0, 20, 40.0)])
        self.assertAlmostEqual(m.level_at(0.5, 0.0), 50.0, places=1)              # half way: the mean
        self.assertGreater(SoundMap([(0.0, 0.0, 20, 60.0), (2.0, 0.0, 20, 40.0)]).level_at(0.2, 0.0), 58)   # near one: mostly it
        self.assertIsNone(m.level_at(10.0, 10.0))                                 # beyond REACH of every point

    def test_zone_only_where_the_map_is_clear(self):
        m = SoundMap([(0.0, 0.0, 5, 40.0), (5.0, 0.0, 5, 65.0), (10.0, 0.0, 5, 52.0)])
        self.assertEqual(m.zone_at(0, 0, 45, 60), "quiet")
        self.assertEqual(m.zone_at(5, 0, 45, 60), "common")
        self.assertIsNone(m.zone_at(10, 0, 45, 60))                               # in between: the section decides

    def test_load_takes_the_grid_file_and_refuses_an_empty_one(self):
        self.assertIsNotNone(SoundMap.load(DEMO_MAP))
        self.assertIsNone(SoundMap.load(ROOT / "no" / "such.json"))
        self.assertIsNone(SoundMap.from_json({"available": False, "points": [{"x": 0, "y": 0, "v": 40}]}))
        self.assertIsNone(SoundMap.from_json({"points": []}))

    def test_the_demo_map_is_loud_at_the_station_and_quiet_at_the_fiction_shelf(self):
        m = SoundMap.load(DEMO_MAP)
        self.assertEqual(m.zone_at(0.0, 0.0, 45, 60), "common")
        self.assertEqual(m.zone_at(-0.14, 4.46, 45, 60), "quiet")                 # shelf 1-FIC-A


class SoundMapZoneTest(unittest.TestCase):
    def resolver(self, **zones):
        cfg = load_config()
        cfg.zones.update({"zone_from_pose": True, "zone_dwell_s": 0, **zones})
        self.clock = Clock()
        return ZoneResolver(cfg, build_plan(cfg), {}, lambda: False, self.clock, level=1)

    def test_the_sound_map_decides_the_map_zone_where_it_is_clear(self):
        z = self.resolver(sound_map=str(DEMO_MAP))
        z.on_pose(-0.14, 4.46, True)
        self.assertEqual((z.decide().zone, z.decide().source), ("quiet", "map"))
        z.on_pose(0.0, 0.0, True)
        self.assertEqual(z.decide().zone, "common")

    def test_without_a_sound_map_the_sections_decide_as_before(self):
        z = self.resolver(sound_map=None)
        z.on_pose(-0.14, 4.46, True)                                             # the Fiction section: common
        self.assertEqual(z.decide().zone, "common")

    def test_noise_readings_are_forgotten_once_the_base_has_moved_away(self):
        z = self.resolver(sound_map=str(DEMO_MAP))
        z.on_pose(0.0, 0.0, True)
        for _ in range(20):
            self.clock.t += 0.5
            z.on_noise(reading(63))
        self.assertEqual(z.decide().noise_zone, "common")
        z.on_pose(0.0, 1.0, True)                                                # 1 m: still the same place
        self.assertEqual(z.decide().noise_zone, "common")
        z.on_pose(-0.14, 4.46, True)                                             # at the shelf: those readings were the foyer's
        d = z.decide()
        self.assertEqual((d.noise_zone, d.zone), (None, "quiet"))                # the map decides until the shelf is heard
        for _ in range(8):
            self.clock.t += 0.5
            z.on_noise(reading(37))
        self.assertEqual(z.decide().noise_zone, "quiet")

    def test_forget_after_m_zero_keeps_one_median(self):
        cfg = load_config()
        cfg.zones.update({"zone_from_pose": True, "zone_dwell_s": 0})
        cfg.zones.setdefault("noise", {})["forget_after_m"] = 0
        clock = Clock()
        z = ZoneResolver(cfg, build_plan(cfg), {}, lambda: False, clock, level=1)
        z.on_pose(0.0, 0.0, True)
        for _ in range(20):
            clock.t += 0.5
            z.on_noise(reading(63))
        z.on_pose(-0.14, 4.46, True)
        self.assertEqual(z.decide().noise_zone, "common")


class FakeBaseSoundTest(unittest.TestCase):
    def base(self, **kw):
        from tools.fake_base import FakeBase
        self.t = [0.0]
        return FakeBase("t", None, {}, start=(0.0, 0.0, 0.0), clock=lambda: self.t[0], wall=lambda: self.t[0], **kw)

    def test_the_level_is_the_sound_maps_where_the_base_is(self):
        b = self.base(sound_map=SoundMap.load(DEMO_MAP))
        self.assertGreater(b.level_here(), 60)
        b.x, b.y = -0.14, 4.46
        self.assertLess(b.level_here(), 40)

    def test_readings_while_driving_are_robot_noise(self):
        b = self.base()
        b.last_heartbeat = 0.0
        b.send_goal("g1", 3.0, 0.0, 0.0)
        self.t[0] = 0.2
        b.update()
        self.t[0] = 0.6
        self.assertTrue(b.reading()["robot_noise"])
        self.t[0] = 30.0                                                         # long arrived and stood still
        b.last_heartbeat = 30.0
        b.update()
        self.t[0] = 32.0
        self.assertFalse(b.reading()["robot_noise"])


# ---------------------------------------------------------------------------------------------- the scripted LLM
def msgs(prompt, system="sys"):
    return [{"role": "system", "content": system}, {"role": "user", "content": prompt}]


class ScriptedLLMTest(unittest.TestCase):
    def test_it_knows_which_kind_of_request_it_is(self):
        self.assertEqual(request_kind(msgs(book_llm.explain_request(BOOK)))[0], "explain")
        kind, text = request_kind(msgs(book_llm.question_request(BOOK, "who wrote it?")))
        self.assertEqual((kind, text), ("answer", "who wrote it?"))
        cand = SimpleNamespace(book=BOOK, reasons=["space"], because="space")
        self.assertEqual(request_kind(msgs(book_llm.recommend_request(BOOK, [cand])))[0], "recommend")
        self.assertEqual(request_kind(msgs("hello", system="x" + book_llm.CHAT_RULES))[0], "chat")

    def test_rules_by_kind_match_times_and_the_echo_otherwise(self):
        llm = ScriptedLLM([{"for": "answer", "match": "author|wrote", "reply": "{author} wrote {title}.", "times": 1},
                           {"for": "explain", "reply": ["first", "second"]}],
                          names=lambda: {"title": "Dune", "author": "Frank Herbert"}, sleep=lambda s: None)
        self.assertEqual(llm.chat(msgs(book_llm.question_request(BOOK, "who wrote it?"))), "Frank Herbert wrote Dune.")
        self.assertTrue(llm.chat(msgs(book_llm.question_request(BOOK, "who wrote it?"))).startswith("[MOCK]"))  # used up
        self.assertEqual(llm.chat(msgs(book_llm.explain_request(BOOK))), "first")
        self.assertEqual(llm.chat(msgs(book_llm.explain_request(BOOK))), "second")

    def test_failures_raise_like_the_real_client_and_wait_first(self):
        waited = []
        llm = ScriptedLLM([{"for": "explain", "fail": "timeout", "delay_s": 1.5}, {"for": "chat", "fail": "error"},
                           {"for": "answer", "fail": "empty"}], sleep=waited.append)
        with self.assertRaises(LLMError):
            llm.chat(msgs(book_llm.explain_request(BOOK)))
        self.assertEqual(waited, [1.5])
        with self.assertRaises(LLMError):
            llm.chat(msgs("hi", system=book_llm.CHAT_RULES))
        self.assertEqual(llm.chat(msgs(book_llm.question_request(BOOK, "is it long?"))), "")

    def test_the_assistant_falls_back_when_the_script_fails(self):
        assistant = book_llm.BookAssistant(ScriptedLLM([{"fail": "error"}], sleep=lambda s: None))
        self.assertIsNone(asyncio.run(assistant.explain(BOOK)))


# ---------------------------------------------------------------------------------------------- the scenario format
BASE = {"name": "x", "steps": ["engage"]}


class SpecTest(unittest.TestCase):
    def test_every_scenario_in_the_repo_loads(self):
        found = load_all()
        for name in ("full_visit", "llm_down", "llm_flaky", "slow_llm_barge_in", "leaves_while_thinking", "small_talk",
                     "misheard_repair"):
            self.assertIn(name, found)
        self.assertGreaterEqual(len(found), 12)

    def test_llm_rules_interrupt_and_new_expectations_are_checked(self):
        good = parse_scenario({**BASE, "llm": [{"for": "explain", "reply": "x", "delay_s": 1}],
                               "steps": ["engage", {"say": {"text": ["hi"], "interrupt": 0.5}}, {"leave": {"interrupt": 1}},
                                         {"place_book": {"interrupt": 0}}],
                               "expect": [{"zone_path": ["common", "quiet"]}, {"voice_follows_zone": True},
                                          {"llm_used": ["explain"], "with_llm": ["script"]}, {"final_storage": 0},
                                          {"max_sentence_chars": 200}]})
        self.assertEqual(good.llm[0]["for"], "explain")
        for bad in ({"llm": [{"for": "poem", "reply": "x"}]}, {"llm": [{"reply": "x", "fail": "error"}]},
                    {"llm": [{"fail": "slow"}]}, {"steps": [{"say": {"text": ["hi"], "interrupt": -1}}]},
                    {"steps": [{"wait": {"until_state": "IDLE", "timeout": 5, "interrupt": 1}}]},
                    {"expect": [{"zone_path": ["loud"]}]}, {"expect": [{"llm_used": ["sing"]}]},
                    {"expect": [{"final_storage": "none"}]}, {"expect": [{"views": ["face"], "with_llm": ["gpt"]}]},
                    {"setup": {"sound_map": "no/such/map.json"}}):
            with self.subTest(bad=bad), self.assertRaises(ScenarioError):
                parse_scenario({**BASE, **bad})


# ---------------------------------------------------------------------------------------------- the new checks
def run_record(timeline, zone="common", llm="script", storage=0):
    for i, e in enumerate(timeline, 1):
        e.setdefault("n", i)
        e.setdefault("t", float(i))
    return {"zone": zone, "timeline": timeline, "llm": llm, "storage": storage, "tags": []}


class ChecksTest(unittest.TestCase):
    def check(self, item, run):
        return checks.evaluate(item, run)

    def test_zone_path_and_voice_follow_the_zone_in_force(self):
        good = run_record([{"kind": "zone", "zone": "common"}, {"kind": "said", "text": "hi", "spoken": True, "voice": "normal"},
                           {"kind": "zone", "zone": "quiet"}, {"kind": "said", "text": "sh", "spoken": False, "voice": "none"},
                           {"kind": "zone", "zone": "common"}])
        self.assertTrue(self.check({"zone_path": ["common", "quiet", "common"]}, good).passed)
        self.assertTrue(self.check({"voice_follows_zone": True}, good).passed)
        self.assertFalse(self.check({"zone_path": ["quiet", "common", "quiet"]}, good).passed)
        loud = run_record([{"kind": "zone", "zone": "quiet"}, {"kind": "said", "text": "HELLO", "spoken": True, "voice": "normal"}],
                          zone="quiet")
        self.assertFalse(self.check({"voice_follows_zone": True}, loud).passed)

    def test_llm_outcomes_storage_and_sentence_length(self):
        run = run_record([{"kind": "llm", "phase": "used", "method": "explain"},
                          {"kind": "llm", "phase": "fallback", "method": "recommend"},
                          {"kind": "said", "text": "x" * 50, "spoken": True, "voice": "normal"}], storage=1)
        self.assertTrue(self.check({"llm_used": ["explain"]}, run).passed)
        self.assertTrue(self.check({"llm_fallback": ["recommend"]}, run).passed)
        self.assertFalse(self.check({"llm_fallback": ["explain"]}, run).passed)
        self.assertFalse(self.check({"final_storage": 0}, run).passed)
        self.assertTrue(self.check({"max_sentence_chars": 60}, run).passed)
        self.assertFalse(self.check({"max_sentence_chars": 40}, run).passed)

    def test_with_llm_limits_an_expectation_to_some_llm_modes(self):
        self.assertTrue(checks.applies({"views": ["x"], "with_llm": ["script"]}, run_record([], llm="script")))
        self.assertFalse(checks.applies({"views": ["x"], "with_llm": ["script"]}, run_record([], llm="real")))


# ---------------------------------------------------------------------------------------------- the judge
class JudgeTest(unittest.TestCase):
    def test_the_verdict_is_read_from_json_with_text_around_it(self):
        v = judge.parse_verdict('Sure! {"score": 4, "relevant": true, "grounded": "false", "spoken": true, "issue": "x"} done')
        self.assertEqual((v["score"], v["relevant"], v["grounded"], v["issue"]), (4, True, False, "x"))
        self.assertEqual(judge.parse_verdict('"score": 2, relevant...')["score"], 2)
        self.assertIsNone(judge.parse_verdict("no idea"))
        self.assertIsNone(judge.parse_verdict('{"score": 9}'))

    def test_exchanges_pair_each_visitor_action_with_what_the_robot_said(self):
        run = {"run_id": "r", "scenario": "s", "zone": "quiet", "timeline": [
            {"n": 1, "kind": "step", "action": "place_book", "detail": "places Dune", "isbn": "9780441172719"},
            {"n": 2, "kind": "said", "text": "You have Dune."},
            {"n": 3, "kind": "step", "action": "say", "detail": "says: tell me about it"},
            {"n": 4, "kind": "said", "text": "[MOCK] Received: ..."},
            {"n": 5, "kind": "step", "action": "say", "detail": "says: who wrote it?"},
            {"n": 6, "kind": "said", "text": "Frank Herbert."}, {"n": 7, "kind": "said", "text": "Anything else?"}]}
        found = judge.exchanges(run, lambda isbn: f"book {isbn}")
        self.assertEqual([e["line"] for e in found], [1, 5])                     # the mock echo is not judged
        self.assertEqual(found[1]["robot"], "Frank Herbert. Anything else?")
        self.assertEqual(found[1]["book"], "book 9780441172719")

    def test_judging_writes_grades_and_a_report(self):
        class Client:
            def chat(self, messages):
                return '{"score": 3, "relevant": true, "grounded": true, "spoken": false, "issue": "asks twice"}'
        run = {"run_id": "r", "scenario": "s", "zone": "common", "timeline": [
            {"n": 1, "kind": "step", "action": "say", "detail": "says: hi"}, {"n": 2, "kind": "said", "text": "Hello!"}]}
        grades = judge.judge_runs([run], Client(), lambda isbn: "", progress=lambda line: None)
        self.assertEqual(grades[0]["verdict"]["score"], 3)
        text = judge.render(grades, Path(tempfile.gettempdir()))
        self.assertIn("mean score **3.00**", text)
        self.assertIn("asks twice", text)

    def test_the_judge_is_the_configured_bigger_model_and_falls_back_to_the_robots(self):
        from unittest import mock
        cfg = load_config()
        cfg.robot.setdefault("scenarios", {})["judge"] = {"host": "10.9.9.9", "port": 8001}
        robots = (cfg.ai_host, cfg.ai_port)
        with mock.patch("tools.server_check.check", return_value=(True, "ok")):
            self.assertEqual(judge.judge_target(cfg), ("10.9.9.9", 8001))
            self.assertEqual(judge.judge_target(cfg, "1.2.3.4", 99), ("1.2.3.4", 99))
        said = []
        with mock.patch("tools.server_check.check", side_effect=lambda h, p: ((h, p) == robots, "refused")):
            self.assertEqual(judge.judge_target(cfg, progress=said.append), robots)
            self.assertIn("weaker judge", said[0])
            with self.assertRaisesRegex(RuntimeError, "not reachable"):
                judge.judge_target(cfg, "1.2.3.4", 99)


if __name__ == "__main__":
    unittest.main()
