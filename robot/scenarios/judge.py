"""`python -m robot scenarios judge [DIR]`: the AI server's LLM grades what the robot said in a batch of runs.

The automatic checks (checks.py) see the flow: states, screens, timing, phrases. They cannot tell whether an answer
was right. The judge reads every exchange (what the visitor said or did, and every sentence the robot said until the
visitor's next action), with the catalogue entry of the book on the pad, and asks the LLM for a grade:

    score      1-5: 5 = exactly what a good librarian robot would say, 3 = acceptable with a flaw, 1 = wrong or unhelpful
    relevant   it answers what was asked
    grounded   it states nothing about the book that the catalogue entry does not support
    spoken     it suits being spoken aloud by a robot: short, natural, does not ask the same thing twice
    issue      one short sentence on the worst problem, or ""

It writes judge.jsonl (one grade per exchange) and judge.md (scores per scenario, the worst exchanges first) next to
runs.jsonl. Exchanges where the robot said nothing, or only echoed a mock prompt, are skipped. The judge is
scenarios.judge in config/robot.yaml (the bigger model on the A6000), or the robot's own AI server if that does not
answer; either way treat it as a second opinion that points at transcripts to read, not as ground truth.
"""

from __future__ import annotations

import json
import re
import statistics
import time
from pathlib import Path
from typing import Callable, Optional

JUDGE_SYSTEM = (
    "You review a library help robot called Stuart. Visitors talk to it at a desk; it returns books, explains and "
    "recommends books from the library catalogue, and gives directions. You get one exchange: what the visitor did, the "
    "catalogue entry of the book on the robot's pad (if any), and everything the robot said in reply.\n"
    "How the robot is meant to behave, so do NOT count these as flaws: after answering it offers what it can do next or "
    "asks 'Is there anything else I can help with?'; when a book is placed it names the book and offers choices; it "
    "confirms a return with the storage slot; it says goodbye when the visitor is done. Facts about places (floors, "
    "toilets, the lift, shelves, slots) come from the library's floor plan: treat them as correct. You get the "
    "catalogue entry of every book named in the exchange, not only the one on the pad; a book whose entry you have "
    "may be described from it. The visitor's words come from speech recognition and may be misheard: reading a near "
    "miss the likely way ('guy me' as 'guide me') is right, not a flaw.\n"
    "Real flaws: not answering what was asked; stating facts about the book that the catalogue entry does not contain "
    "(plot details, dates, awards); naming a book that is not in the entry; long rambling replies; asking the visitor "
    "the SAME question twice in one reply (for example two different 'anything else?' questions back to back).\n"
    "Answer with one JSON object and nothing else: "
    '{"score": 1-5 (5 = what a good librarian robot would say, 4 = good with a small flaw, 3 = acceptable but a clear '
    'flaw, 2 = poor, 1 = wrong or made up), "relevant": true/false, "grounded": true/false (false only if it states '
    'something about the book the entry does not support), "spoken": true/false (false if long or it repeats a '
    'question), "issue": "the worst real problem in one short sentence, or empty"}\n'
    "Example: visitor places Dune; robot: 'You have Dune by Frank Herbert. Would you like to return it, hear about it, or "
    'get a recommendation?\' -> {"score": 5, "relevant": true, "grounded": true, "spoken": true, "issue": ""}\n'
    "Example: visitor asks who wrote it; robot: 'Frank Herbert wrote it. Would you like a recommendation? Is there anything "
    'else I can help with?\' -> {"score": 3, "relevant": true, "grounded": true, "spoken": false, "issue": "asks two '
    'follow-up questions in a row"}'
)
VISITOR_ACTIONS = ("say", "tap", "place_book", "engage", "leave", "dropped")
MOCK = "[MOCK]"


def exchanges(run: dict, describe_book: Callable[[str], str], mentioned: Callable[[str], list] = lambda text: []) -> list:
    """[{run_id, scenario, zone, line, visitor, book, others, robot}] for every visitor action the robot answered in
    words. others: the catalogue entries of the other books the visitor or the robot named (mentioned(text) gives
    their ISBNs), so a recommended book's summary or shelf is not taken for something made up."""
    timeline = run["timeline"]
    steps = [e for e in timeline if e["kind"] == "step" and e.get("action") in VISITOR_ACTIONS]
    out, isbn = [], None
    for i, step in enumerate(steps):
        if step.get("isbn"):
            isbn = step["isbn"]
        end = steps[i + 1]["n"] if i + 1 < len(steps) else float("inf")
        said = [e["text"] for e in timeline if e["kind"] == "said" and step["n"] < e["n"] < end]
        if not said or any(t.lstrip().startswith(MOCK) for t in said):
            continue
        visitor, robot = step.get("detail", step.get("action")), " ".join(said)
        others = [describe_book(o) for o in dict.fromkeys(mentioned(f"{visitor} {robot}")) if o != isbn]
        out.append({"run_id": run["run_id"], "scenario": run["scenario"], "zone": run["zone"], "line": step["n"],
                    "visitor": visitor, "book": describe_book(isbn) if isbn else "", "others": others[:4],
                    "robot": robot})
    return out


def prompt_for(ex: dict) -> str:
    book = ex["book"] or "(no book on the pad)"
    others = "".join(f"\n\nCatalogue entry of another book named in this exchange:\n{o}" for o in ex.get("others", []))
    return (f"Visitor: {ex['visitor']}\n\nCatalogue entry of the book on the pad:\n{book}{others}\n\n"
            f"Robot ({ex['zone']} zone of the library): {ex['robot']}\n\nYour JSON verdict:")


def parse_verdict(reply: str) -> Optional[dict]:
    """The JSON object in the model's reply, tolerant of text around it; None if there is no usable score."""
    found = re.search(r"\{.*\}", reply or "", re.S)
    data = None
    if found:
        try:
            data = json.loads(found.group(0))
        except ValueError:
            data = None
    if not isinstance(data, dict):
        score = re.search(r'"?score"?\s*[:=]\s*([1-5])', reply or "")
        if not score:
            return None
        data = {"score": int(score.group(1))}
    try:
        score = int(data.get("score"))
    except (TypeError, ValueError):
        return None
    if not 1 <= score <= 5:
        return None

    def flag(key):
        value = data.get(key)
        return value if isinstance(value, bool) else (str(value).lower() == "true" if value is not None else None)
    return {"score": score, "relevant": flag("relevant"), "grounded": flag("grounded"), "spoken": flag("spoken"),
            "issue": str(data.get("issue") or "")[:200]}


def judge_runs(runs: list, client, describe_book: Callable[[str], str], progress=print,
               mentioned: Callable[[str], list] = lambda text: []) -> list:
    """Grade every exchange of every run with client.chat (services.llm.LLMClient). Returns the grades."""
    from robot.services.llm import LLMError
    grades = []
    todo = [ex for run in runs for ex in exchanges(run, describe_book, mentioned)]
    for i, ex in enumerate(todo, 1):
        started = time.monotonic()
        try:
            reply = client.chat([{"role": "system", "content": JUDGE_SYSTEM}, {"role": "user", "content": prompt_for(ex)}])
            verdict = parse_verdict(reply)
        except LLMError as exc:
            reply, verdict = f"(judge failed: {exc})", None
        grade = {**ex, "verdict": verdict, "raw": (reply or "")[:400], "ms": round((time.monotonic() - started) * 1000)}
        grades.append(grade)
        mark = f"{verdict['score']}/5" if verdict else "unjudged"
        progress(f"  [{i}/{len(todo)}] {ex['run_id']:34} L{ex['line']:03d} {mark}  {ex['visitor'][:50]}")
    return grades


def render(grades: list, directory: Path) -> str:
    judged = [g for g in grades if g["verdict"]]
    lines = [f"# LLM judge: {Path(directory).name}", "",
             f"{len(judged)} of {len(grades)} exchanges judged by the AI server's LLM (a second opinion that points at "
             "transcripts to read, not ground truth).", ""]
    if not judged:
        return "\n".join(lines + ["Nothing could be judged: did the judge LLM answer? See judge.jsonl (raw)."]) + "\n"

    def share(key):
        known = [g["verdict"][key] for g in judged if g["verdict"].get(key) is not None]
        return f"{100 * sum(known) / len(known):.0f}%" if known else "-"
    scores = [g["verdict"]["score"] for g in judged]
    lines += [f"- mean score **{statistics.mean(scores):.2f}** / 5, median {statistics.median(scores):g}",
              f"- relevant {share('relevant')}, grounded {share('grounded')}, fit to be spoken {share('spoken')}", "",
              "## By scenario", "", "| scenario | exchanges | mean score | lowest |", "|---|---|---|---|"]
    by: dict = {}
    for g in judged:
        by.setdefault(g["scenario"], []).append(g["verdict"]["score"])
    for name, values in sorted(by.items(), key=lambda kv: statistics.mean(kv[1])):
        lines.append(f"| {name} | {len(values)} | {statistics.mean(values):.2f} | {min(values)} |")
    lines += ["", "## Lowest-scored exchanges (read these transcripts)", "",
              "| score | run (line) | visitor | robot | issue |", "|---|---|---|---|---|"]
    worst = sorted(judged, key=lambda g: (g["verdict"]["score"], g["run_id"]))[:15]
    for g in worst:
        v = g["verdict"]
        flags = "".join(f" {k}=no" for k in ("relevant", "grounded", "spoken") if v.get(k) is False)
        lines.append(f"| {v['score']}{flags} | [{g['run_id']}](transcripts/{g['run_id']}.md) (L{g['line']:03d}) | "
                     f"{_cell(g['visitor'], 60)} | {_cell(g['robot'], 140)} | {_cell(v['issue'], 100)} |")
    unjudged = len(grades) - len(judged)
    if unjudged:
        lines += ["", f"{unjudged} exchange(s) could not be judged (no usable JSON); their raw replies are in judge.jsonl."]
    return "\n".join(lines) + "\n"


def _cell(text: str, limit: int) -> str:
    text = (text or "").replace("|", "/").replace("\n", " ")
    return text if len(text) <= limit else text[:limit - 1] + "…"


def judge_target(cfg, host: Optional[str] = None, port: Optional[int] = None, progress=print) -> tuple:
    """(host, port) of the judge LLM: host:port if given (it must answer), else scenarios.judge in config/robot.yaml (the
    bigger model on the A6000), else, or if that does not answer, the robot's own AI server."""
    from robot.scenarios import runner
    from tools.server_check import check
    if host is not None:
        port = int(port or cfg.ai_port)
        ok, message = check(host, port)
        if not ok:
            raise RuntimeError(f"The judge LLM at {host}:{port} is not reachable.\n{message}")
        return host, port
    wanted = cfg.scenarios.get("judge") or {}
    if wanted.get("host"):
        target = (str(wanted["host"]), int(wanted.get("port") or cfg.ai_port))
        ok, message = check(*target)
        if ok:
            return target
        progress(f"The judge LLM at {target[0]}:{target[1]} (scenarios.judge) does not answer ({message.splitlines()[0]}); "
                 "the robot's own AI server judges instead, which is a weaker judge.")
    return runner.real_llm_target(cfg)


def judge_directory(directory, cfg, progress=print, host: Optional[str] = None, port: Optional[int] = None) -> Path:
    """Judge a run directory with the judge LLM (judge_target); writes judge.jsonl and judge.md, returns judge.md."""
    from robot.app import build_finder
    from robot.scenarios import runner
    from robot.services.book_llm import record_text
    from robot.services.llm import LLMClient
    directory = Path(directory)
    runs = runner.load_runs(directory)
    host, port = judge_target(cfg, host, port, progress)
    progress(f"Judging {directory} with the LLM at {host}:{port}")
    cfg.robot.setdefault("books", {})["online_fallback"] = False
    finder = build_finder(cfg)
    catalog = finder.catalog

    def describe(isbn: str) -> str:
        book = catalog.lookup(isbn)
        return record_text(book, where=True) if book else f"(ISBN {isbn}: not in the catalogue)"

    def mentioned(text: str) -> list:
        return [b.isbn13 for b in finder.titles_in(text)]
    client = LLMClient(host, port, float(cfg.robot["ai_server"].get("timeout_s", 300)))
    grades = judge_runs(runs, client, describe, progress, mentioned)
    with open(directory / "judge.jsonl", "w", encoding="utf-8") as f:
        for g in grades:
            f.write(json.dumps(g, ensure_ascii=False) + "\n")
    target = directory / "judge.md"
    target.write_text(render(grades, directory).replace("judged by the AI server's LLM", f"judged by the LLM at {host}:{port}", 1),
                      encoding="utf-8")
    return target
