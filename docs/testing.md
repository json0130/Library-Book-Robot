# Scenario tests

A harness that plays scripted visitor scenarios against the real robot core many times, records how the robot reacts,
checks the results automatically and writes a report you can review by hand. It only **observes** the robot (the
recorder subscribes to the event bus and wraps the actuators); it never changes how the robot behaves.

```
scenarios/*.yaml ──> runner (fake drivers + the real core, a scaled clock) ──> data/eval_runs/<timestamp>/
                       pretend visitor: engage, say, place_book, tap...         runs.jsonl   every run, in full
                       recorder: states, speech, screens, commands, LLM          transcripts/<run id>.md
                       checks: generic + the scenario's expectations             summary.md, review.csv
```

## Commands

```bash
python -m robot scenarios list
python -m robot scenarios run --scenario all --runs 10 --zones quiet,common --llm mock --seed 1 --speed 10
python -m robot scenarios report data/eval_runs/<timestamp>          # (run already does this) summary.md + review.csv
python -m robot scenarios replay return_book-quiet-003               # the same seed and choices again
python -m robot scenarios compare data/eval_runs/A data/eval_runs/B  # did a fix help?
python -m robot scenarios live --scenario return_book --zone quiet   # a human tester on the real robot
python -m robot scenarios run --variants scenarios/heldout_alex.yaml --llm real   # held-out phrasings (below)
python -m robot scenarios run --scenario returning_interrupted --runs 4 --llm mock --base fake   # through the real link code
python -m robot scenarios run --scenario all --runs 2 --llm script                 # the scenarios' own LLM replies and failures
python -m robot scenarios run --scenario full_visit --runs 1 --llm script          # the whole demo, the zone following a sound map
python -m robot scenarios run --scenario all --runs 2 --llm real --judge           # the AI server's LLM, then it grades the replies
python -m robot scenarios judge [data/eval_runs/<timestamp>] [--judge-host H]      # grade a batch afterwards (judge.md)
```

The three steps of a mock test of the whole system: **1.** `--llm script` (no model: each scenario says what the LLM answers,
how slowly, or how it fails) to check the flow, the fallbacks and the interruptions; **2.** `--scenario full_visit` (one visit
end to end: questions, a return, directions, and the trip to the shelf through the sound map); **3.** `--llm real --judge` (the
AI server's model answers, and is graded afterwards).

- `--base fake` starts `tools/fake_base.py` (the stand-in for the Dell on the TurtleBot, [robot_link.md](robot_link.md)) in the
  process and has the robot drive through the real link client, so the returning scenarios exercise the goals, the
  cancel and resend when a person engages, and NavArrived instead of the drive timer. The fake drives as much faster as
  `--speed`. The default, `--base sim`, is the timer-driven drive; a run's record and `meta.json` say which was used. The base's
  microphones and the pose-based zone are switched off in these runs, so the scenario's zone stays the run's zone.
  The link itself is tested by `tests/test_turtlebot_link.py`, `tests/test_returning_link.py`, `tests/test_noise_zone.py` and
  `tests/test_robot_link_contract.py` (which can also be pointed at the real Dell: `--target URL`, `--drive`).

- `--runs N` is per scenario, split evenly over the zones (10 runs = 5 quiet + 5 common).
- `--llm script` answers each LLM request from the scenario's `llm:` list (`robot/scenarios/script_llm.py`): a reply, a delay
  (real seconds, like the server's), or a failure (`error`: server down, `timeout`, `empty`), chosen by the kind of request
  (`for: explain | recommend | answer | chat`) and a pattern on the visitor's words; anything not listed gets the mock echo.
  So a scenario can test what the robot does when the LLM is down, slow, empty or off topic, the same way every run.
- `--llm mock` uses the repo's mock receiver (`python -m vendor.ai_server.llm receive --mock`, started on a free local
  port): it only echoes the prompt, so it tests the flow, the screens and the fallbacks, not the wording. `--llm real`
  uses the AI server in `config/robot.yaml` and stops with a clear message if `python -m robot check` would fail.
- `--speed 10` runs the robot's own timers (the auto-return delay, simulated driving, the goodbye, timeouts) ten times
  faster through an injectable clock (`robot/scenarios/clock.py`). The LLM and the network keep their real latency, which
  is what the latency checks measure. Waits in a scenario are in robot-seconds.
- `--seed N` is the base seed. Every run gets its own seed (derived, recorded in `runs.jsonl` and at the top of its
  transcript). Everything random (which paraphrase, which book, typos, branches) comes from it, so
  `replay RUN_ID` repeats the same visitor exactly (with a real LLM the replies can still differ). `--typos P` sets the
  chance of typing mistakes per `say` (default 0.05, `scenarios.typo_probability` in `config/robot.yaml`); `--speech P`
  the chance of speech-recognition style changes (default 0.3, `scenarios.speech_probability`): a homophone ("wear is
  the science section"), a lost short word, two words run together ("sci" "fi" to "scifi"), a filler ("um", "uh"). The
  list is `config/speech_errors.yaml`; edit it to add the mistakes your recogniser really makes. Both are chosen from the
  run's seed, and the transcript says which variation a `say` got.
- The runs use the robot settings in `scenarios.robot_overrides` (auto-return on, timeouts on), because `config/robot.yaml`
  has them off for manual tests.

## Writing a scenario

One YAML file in `scenarios/`:

```yaml
name: return_book                  # lower-case letters, digits, underscores
description: What it covers.
zones: [quiet, common]             # default both
setup: {stored: 2}                 # optional: books already in the storage ring
steps:
  - engage                         # engage | busy | leave | dropped | start_returning
  - one_of:                        # one branch per run, chosen by the seed; the name becomes a tag
      - name: say_first
        steps:
          - say: ["I'd like to return a book", "can I return a book?"]   # paraphrases: one is picked
          - place_book: random     # random (from the catalogue) | unknown (an ISBN not in it) | a 13-digit ISBN
      - name: place_first
        steps: [{place_book: random}, {say: ["return it"]}]
  - maybe: {name: odd_case, p: 0.2, steps: [{say: ["hello again"]}]}     # sometimes
  - say:
      text: ["who wrote it?", "who is the author of {title}?"]           # {title}, {author}: the last book placed
      answerable: true             # the catalogue can answer: "Sorry, I can't answer" fails the run
  - say: {text: ["how many pages does it have?"], unanswerable: true}    # it must not make something up
  - tap: "Show me the way"         # a button label (or part of one) on the screen now; {tap: {item: random}} picks a book in a list
  - wait: 2                        # robot-seconds; {wait: {until_state: IDLE, timeout: 60}} (a timeout = a stuck state)
expect:                            # a list; each item has one kind, plus optional when / unless (tags) and zones
  - {state_path: [ENGAGED.SCAN, ENGAGED.STORE, ENGAGED.FAREWELL]}         # an ordered subsequence of the states entered
  - {views: [book_card, directions]}                                       # views that must have been shown
  - {forbid_phrases: ["guide you"]}                                        # nothing the robot said may contain these
  - {require_phrases_any: ["slot"]}
  - {events: [NavigationRequested]}                                        # events that must / must not (no_events) be published
  - {view_field: {view: book_card, field: badge, matches: slot}, unless: unknown_book}
  - {chime: true, zones: [common]}                                         # a chime in the common zone, none in the quiet zone
  - {resume_same_shelf: true}                                              # an interrupted trip resumes at the same shelf
  - {silent_farewell: true, zones: [quiet]}                                # FAREWELL: eyes and light only
  - {book_list_valid: true}                                                # recommended titles exist in the catalogue, one reason each
```

More keys (scenarios/llm_flaky.yaml, slow_llm_barge_in.yaml and full_visit.yaml use them):

```yaml
setup: {sound_map: scenarios/sound/demo_floor1.json}   # the run uses the fake base; its microphones hear this map where it is,
                                                       # and the robot's zone follows the map and the noise (zones.sound_map)
llm:                                                   # --llm script only
  - {for: explain, reply: "It is about ...", delay_s: 0.6}
  - {for: answer, match: "who wrote", reply: "{author} wrote it."}
  - {for: recommend, fail: timeout, delay_s: 1.5}      # error | timeout | empty; `times: 1` answers only once
steps:
  - say: {text: ["actually, just return it"], interrupt: 0.5}   # 0.5 robot-s after the previous step, while the robot is busy
  - leave: {interrupt: 1}                                      # (engage, busy, leave, dropped, place_book and say take it)
expect:
  - {zone_path: [common, quiet, common]}               # the zones in force, in order
  - {voice_follows_zone: true}                         # no normal voice while quiet, no whisper while common
  - {llm_used: [explain]}                              # the LLM's reply was spoken (llm_fallback: replaced by the catalogue's)
  - {final_storage: 0}                                 # books left in the storage ring at the end
  - {max_sentence_chars: 220}
  - {forbid_phrases: ["told in letters"], with_llm: [script]}   # only in these LLM modes (script | mock | real)
```

The pretend visitor's actions are published like a sensor's, in their own task, so `interrupt` really lands while the robot
is still thinking or talking; without it a step waits for the robot to finish, as before.

Tags: a `one_of` branch or `maybe` adds its name; `place_book: unknown` adds `unknown_book`. `when: tag` / `unless: tag`
make an expectation apply only to some runs. A wrong file is reported with the file and the step
(`python -m robot scenarios list` loads them all).

## What is checked

Generic (every run): no exceptions or ERROR logs; no stuck state (every `wait until_state` resolved, the run ended in
IDLE); in the quiet zone no chime and no normal-voice speech before the visitor spoke; the screen updates before or at
the first spoken sentence of each reaction; **first feedback** (a screen update or the thinking indication) within
500 ms and the **first content sentence** within 1 s for a deterministic or catalogue answer, 6 s for one that waited for
the LLM (`scenarios.latency`: `first_feedback_ms`, `first_sentence_ms`, `first_sentence_llm_ms`; real time; the spoken
"Let me check." filler is feedback, not the first content sentence); no "Sorry, I can't answer" for `answerable` questions; an honest
"I don't know" for `unanswerable` ones; every `tap` found its button. Then the scenario's own `expect:` items. Each
result has a name, pass or fail and a reason pointing at the transcript line (`L042`).

## Held-out evaluation

The scenarios' paraphrases were written while the intent router was being tuned, so a batch with them says how well the
router fits those sentences, not how well it understands people. For the second question, ask people who have not seen the
router to write how they would say each thing, and run those:

1. Copy `scenarios/heldout_template.yaml` (every list is empty) and give it to the writers. Under each step number they
   write phrasings in their own words; the comment says only what the visitor wants, never the scenarios' wording. A
   step is a `say` step of the scenario, counted in the order written in `scenarios/<name>.yaml` (branches included);
   `{title}` and `{author}` work as in the scenarios.
2. `python -m robot scenarios run --variants scenarios/heldout_alex.yaml --llm real --runs 10`. Each `say` picks one of
   the file's phrasings (by the seed, with the usual typos and speech changes; `--typos 0 --speech 0` for the phrasings as
   written). Everything else, including the checks, is the scenario's own. Only scenarios that are filled in are run; a
   scenario with some steps filled in and others empty is refused, so a batch never mixes tuned and held-out wording.
3. `summary.md` of such a batch starts with **HELD-OUT batch** and names the file (a tuned batch says "Tuned batch"),
   `runs.jsonl` records `heldout` on every run, `meta.json` has it too, and `compare` warns when it is given one of each.
   `replay RUN_ID` of a held-out run needs the same `--variants FILE`.

Do not tune the router on a held-out file: once its sentences are fitted it measures nothing. Read the failures, then
collect a fresh file. (`heldout*.yaml` files in `scenarios/` are not loaded as scenarios.)

## What the harness found, and what was done about it

(The `ask_about_book` scenario says "guide me" aloud since the "Guide me" button went; typos such as "guy me" and "er tqke me
thre" used to fall through to the LLM, so the robot now matches a short reply to its own question more loosely, see
[architecture.md](architecture.md#understanding-and-feedback).)

The first batches (`mock-batch`, `real-batch`) found: questions asked in other words fell through to the LLM or to a
"Sorry"; the same question was re-asked again and again; a slow LLM call left the screen and face unchanged; some replies
were spoken before the screen changed; timeouts ran while the robot spoke or waited for the LLM. Each is now handled in
the robot, not in the harness: an intent router with fuzzy matching in front of the LLM (`robot/core/intents.py`), a
repair step after two misses in a row, thinking feedback, screen-before-speech everywhere, and timeouts that wait while
the robot speaks or thinks. See [architecture.md](architecture.md#understanding-and-feedback).

## The scenarios (12)

| scenario | what it tests |
|---|---|
| ask_about_book, find_section, recommend, return_book, returning_interrupted | the core flows (see each file) |
| full_visit | scenario 1, the whole demo: explain (LLM), who wrote it, return, toilets, goodbye; then the trip to shelf 1-FIC-A through the sound map (zone common > quiet > common) and home |
| llm_down | every LLM request fails: the catalogue answers, no error reaches the visitor |
| llm_flaky | an empty explanation, a timed-out answer and a recommendation of a book that does not exist |
| slow_llm_barge_in | the visitor changes their mind while the LLM is still thinking |
| leaves_while_thinking | the visitor walks away while the LLM is still thinking |
| small_talk | chat with no book, one LLM failure in it |
| misheard_repair | two garbled utterances in a row: the repair, then a tap |

## Sound map runs

`setup: {sound_map: FILE}` (a `data/noise/noise_grid.json`-format file; `scenarios/sound/demo_floor1.json` is an invented one with a
loud foyer at the station and quiet Fiction stacks around shelf 1-FIC-A) runs that scenario on the fake base with the zone logic
on: the base's microphones report the map's level where it is (`tools/fake_base.py --sound-map`), the robot decides its zone
from the pose (`zones.sound_map`: the map where it is clearly quiet or loud, else the section) and the noise, all on the
scenario clock, and the link polls as many times per robot-second as the real one. The transcript shows `ZONE now QUIET
(from map)` lines.

## Findings of 2026-11-23 (12 scenarios, quiet and common)

- **Fixed: the zone did not follow the sound map on a trip.** The noise median (45 s) still held the foyer's readings at the
  shelf, so the room's noise outvoted the map and the zone stayed common. The readings belong to a place now: they are
  forgotten once the base is `noise.forget_after_m` (1.5 m) away, and the map decides until the new place has its own
  (core/zones.py). Also: the fake base flags readings as robot noise while it drives, as the real one does.
- **Fixed: an event that arrived while the robot waited for the LLM waited too.** The state machine queued it until the
  answer was spoken: a visitor who said "never mind, just return it" waited ~4 s and heard the stale explanation first
  (slow_llm_barge_in, first feedback 3950 ms against 500), and one who walked away was read the whole answer. Now
  (core/dialogue.py `moved_on` / `from_llm`) a tap, an understood request, a new question, a new book on the pad or a
  certain leave stops the wait at once: the late answer, the catalogue fallback and anything else that action would say
  are dropped (the transcript shows `reply DROPPED, the visitor moved on`), and the new event is handled next (~40 ms).
  "ok" or "hmm" while it thinks is not moving on. A camera "they left" right after they spoke may be someone looking
  down at the pad, so then the answer goes on the screen and is not said until they are seen again or speak. The request
  itself is not stopped: the server finishes it and its answer is thrown away (the local server answers the next
  question after it).
- **Fixed (local Qwen3-1.7B): made-up facts.** "The Great Gatsby has 246 pages" (ask_about_book,
  `honest_about_unknowns`), and in small talk "Yes, it's raining outside". The answers are now grounded in the catalogue
  (RAG, docs/grounding.md): the model gets the full entry and the entries the question points at, and every answer is
  checked for numbers and books it was not given before it is spoken (`reply REJECTED, not in the catalogue` in the
  transcript). The robot answers the weather and the news itself.
- **Fixed (judge): two questions in a row.** An LLM answer's own closing "Would you like ...?" is cut
  (`book_llm.drop_offer`); the robot asks what next itself.
- **Fixed (judge): "tell me a joke"** was routed as "tell me about <book>" ("Which book?"); it is small talk now.
- **Fixed (judge prompt):** the judge only had the pad book's catalogue entry, so a summary of a tapped recommendation
  looked made up to it. It now gets the entry (with the shelf) of every book named in the exchange.
- Results. Before these fixes, `--llm script` passed 20/24 runs and `--llm real` 20/24. After the waiting fix,
  `--llm script` passed 24/24 and `--llm real` 23/24 (the page count again, "218 pages"), with an A6000 judge mean of
  4.48/5 (data/eval_runs/20261123-195723). After the grounding fixes, `--llm script` passes 24/24 and `--llm real`
  24/24 (data/eval_runs/20261124-114017, its two page-count runs rechecked after the honesty check learnt "the catalogue
  doesn't record page counts"). The judge mean is 4.76/5: grounded 92% > 94%, fit to be spoken 94% > 99%.
- **Still open (judge):** the small model's wording. It calls I Robot "a novel" where the entry says linked stories,
  says it "is suitable for beginners" (not in the entry), answers "tell me a joke" with "What kind of joke?" and
  "how are you today?" with a question back. None of these is a number or a book, so the grounding check cannot see them.

## The LLM judge

`--judge` (or `scenarios judge DIR`) sends every exchange (the visitor's action, the catalogue entry of the book on the pad,
everything the robot said until the next action) to a judge LLM with a rubric, and writes `judge.jsonl` and `judge.md`:
the mean score, relevant / grounded / fit-to-be-spoken shares, scores per scenario and the 15 worst exchanges with links to
their transcripts. The judge is `scenarios.judge` in config/robot.yaml: the bigger model on the A6000 (a6000-lambda-vector,
100.110.91.42; on 2026-11-23 it answered on port 8001, not 7898). If it does not answer, the robot's own AI server judges and
the command says so; that model is small (Qwen3-1.7B locally) and uneven: it missed the made-up page count that
`honest_about_unknowns` caught, and sometimes names the wrong flaw. `--judge-host H --judge-port P` picks another one for
a run. Either way the judge points at transcripts to read; it is not ground truth.

## What a run records

`runs.jsonl` has one JSON record per run: scenario, run id, seed, zone, the paraphrases and choices, tags, a timeline
(every user step with its time, every state transition with event and source, every sentence with its voice, every
ScreenUpdate with its view and key fields, light, chime and ESP32 commands, NavigationRequested, LLM requests and
replies and whether each reply was used or discarded for the catalogue fallback, warnings and errors), the checks and the
final state. `transcripts/<run id>.md` is the same, readable, with the checks table first.

Times in a transcript are robot-seconds. With `--speed 10` the robot's clock runs ten times faster than the wall clock, so
a real LLM call of 4 s shows as 40 s of robot time, and the robot's own timers (a 30 s answer timeout) can fire during a
slow call. That is a property of the scaled clock, not a robot bug; the latency checks use real milliseconds.

## Reviewing

1. Open `summary.md`: pass rate per scenario and zone, the failing checks with counts and links to example transcripts,
   median and 90th-percentile latency, the LLM fallback rate and the distinct replies to the same input (variety, odd wording).
2. Open the linked transcripts. Fill in `review.csv` (one row per run: `rating_1_to_5`, `notes`) for the ones you read.
3. After a fix, run the same batch again (same `--seed`) and `compare` the two directories: pass rate, latency and
   fallback changes, and which checks now pass or fail.

## Guided live mode

`scenarios live --scenario NAME --zone quiet|common` runs the real robot (camera, face detection, display, speaker) and
guides a human tester through the scenario: each step is a card in the terminal and on the `/operator` page ("Place the
book 'Dune' on the pad", "Ask the robot: ..."). Only the tester presses `next` and `abort` (type them, or use the
buttons on the page). What the tester does arrives as the usual events and is recorded and checked like a scripted run.
No audio is recorded unless `--record-audio` is given (a short clip per spoken step, for team testing only; tell the
tester). `--no-camera` is a dry run with the fake camera.
