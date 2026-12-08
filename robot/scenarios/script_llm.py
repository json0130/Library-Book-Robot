"""`--llm script`: an LLM that answers what the scenario says it should, so a run can test how the robot handles good
answers, slow ones and failures without a model.

A scenario's `llm:` list holds rules, tried in order against the request (the conversation's last turn, which for
explain/recommend/answer is the catalogue request and for small talk the visitor's words):

    llm:
      - {for: explain, reply: "{title} is a story about ...", delay_s: 0.6}
      - {for: answer, match: "who wrote|author", reply: "{title} was written by {author}.", delay_s: 0.4}
      - {for: recommend, fail: timeout, delay_s: 1.5}          # the server never answers in time
      - {for: chat, match: "weather", fail: error}             # the server is down (LLMError at once)
      - {for: explain, fail: empty}                            # an empty answer
      - {for: recommend, reply: "Try the encyclopedia of cheese.", times: 1}   # off topic: names no candidate
      - {reply: "...", delay_s: 2}                             # every other request

`for` is the kind of request: explain (what a placed book is about), recommend (similar books), answer (a question about
the placed book) or chat (no book on the pad). `match` is a regular expression (case does not matter) on the visitor's
words for answer and chat, and on the whole request for explain and recommend; `reply` a text or a list (one is picked per request, in turn),
`delay_s` real seconds before the answer (the LLM's latency is real time in scenario runs, like the real server's),
`times` how many requests the rule answers before it is skipped, `{title}` / `{author}` the last book placed. A request no
rule matches gets the mock receiver's echo ("[MOCK] Received: ..."), so every scenario also runs with `--llm script`.
"""

from __future__ import annotations

import re
import threading
import time
from typing import Callable, Optional

from robot.services.llm import LLMError

FAILS = ("error", "timeout", "empty")
RULE_KEYS = {"for", "match", "reply", "fail", "delay_s", "times", "note"}
KINDS = ("explain", "recommend", "answer", "chat")
QUESTION = re.compile(r'The visitor said: "(.*)"\n', re.S)


def request_kind(messages: list) -> tuple:
    """(kind, the text `match` is tried on) of a request from services/book_llm.py."""
    prompt = messages[-1]["content"] if messages else ""
    system = messages[0]["content"] if messages and messages[0].get("role") == "system" else ""
    if "Books you may recommend" in prompt:
        return "recommend", prompt
    if "The visitor asked what this book is about" in prompt:
        return "explain", prompt
    asked = QUESTION.search(prompt)
    if asked and prompt.startswith("Catalogue entry:"):
        return "answer", asked.group(1)
    if "No book is on your pad right now" in system:
        return "chat", prompt
    return "other", prompt


def check_rules(rules, where: str, problems: list) -> None:
    """Validation for spec.py: the problems found in a scenario's `llm:` list."""
    if not isinstance(rules, list):
        problems.append(f"{where}: `llm` must be a list of rules")
        return
    for i, rule in enumerate(rules, 1):
        at = f"{where} rule {i}"
        if not isinstance(rule, dict):
            problems.append(f"{at}: a rule is a mapping")
            continue
        if set(rule) - RULE_KEYS:
            problems.append(f"{at}: unknown key(s) {', '.join(sorted(set(rule) - RULE_KEYS))}")
        if ("reply" in rule) == ("fail" in rule):
            problems.append(f"{at}: needs a reply or a fail ({', '.join(FAILS)}), not both")
        if "for" in rule and rule["for"] not in KINDS:
            problems.append(f"{at}: for is one of {', '.join(KINDS)}")
        if "fail" in rule and rule["fail"] not in FAILS:
            problems.append(f"{at}: fail is one of {', '.join(FAILS)}")
        reply = rule.get("reply")
        if reply is not None and not (isinstance(reply, str) or (isinstance(reply, list) and reply and all(isinstance(r, str) for r in reply))):
            problems.append(f"{at}: reply is a text or a list of texts")
        if "match" in rule:
            try:
                re.compile(str(rule["match"]))
            except re.error as exc:
                problems.append(f"{at}: bad regular expression ({exc})")
        for key in ("delay_s", "times"):
            if key in rule and (not isinstance(rule[key], (int, float)) or isinstance(rule[key], bool) or rule[key] < 0):
                problems.append(f"{at}: {key} is a number of at least 0")


class ScriptedLLM:
    """Has chat(messages) -> str like services.llm.LLMClient, raising LLMError the same way."""

    def __init__(self, rules: Optional[list] = None, names: Callable[[], dict] = lambda: {},
                 sleep: Callable[[float], None] = time.sleep):
        self.rules = [dict(r) for r in (rules or [])]
        self.names, self.sleep = names, sleep
        self.used = [0] * len(self.rules)
        self.last_timing: dict = {}
        self.last_rule: Optional[int] = None
        self.lock = threading.Lock()

    def _rule_for(self, kind: str, text: str) -> Optional[int]:
        with self.lock:
            for i, rule in enumerate(self.rules):
                if "times" in rule and self.used[i] >= int(rule["times"]):
                    continue
                if "for" in rule and rule["for"] != kind:
                    continue
                if "match" in rule and not re.search(str(rule["match"]), text, re.I):
                    continue
                self.used[i] += 1
                return i
        return None

    def chat(self, messages: list) -> str:
        started = time.monotonic()
        prompt = messages[-1]["content"] if messages else ""
        kind, text = request_kind(messages)
        index = self._rule_for(kind, text)
        self.last_rule, self.last_kind = index, kind
        if index is None:
            reply = f"[MOCK] Received: {prompt}"
        else:
            rule = self.rules[index]
            if rule.get("delay_s"):
                self.sleep(float(rule["delay_s"]))
            fail = rule.get("fail")
            if fail == "error":
                raise LLMError("the AI server is not reachable (scripted failure)")
            if fail == "timeout":
                raise LLMError("the AI server did not answer in time (scripted timeout)")
            if fail == "empty":
                reply = ""
            else:
                options = rule["reply"] if isinstance(rule["reply"], list) else [rule["reply"]]
                reply = options[(self.used[index] - 1) % len(options)]
                names = {"title": "it", "author": "the author", **(self.names() or {})}
                reply = reply.replace("{title}", str(names["title"])).replace("{author}", str(names["author"]))
        ms = round((time.monotonic() - started) * 1000)
        self.last_timing = {"first_byte_ms": ms, "total_ms": ms, "bytes": len(reply.encode("utf-8")), "rule": index, "kind": kind}
        return reply
