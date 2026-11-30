# State machine

The robot's behaviour is a hierarchical, table-driven state machine: `robot/core/fsm.py` is the generic machine
(nesting, history, guards, timers, entry and exit actions, `force()`), and `robot/core/dialogue.py` is the table on top
of it. **This file is generated from that table** (`python -m robot states --write`), and a test fails if it is out of
date, so what you read here is what the robot does.

How to read it:

- The active state is always a leaf; its path is written `ENGAGED.OFFER`.
- An event is tried in the active state first and then in each enclosing state; the first transition whose guard is
  true wins. A transition with no target is *internal*: its action runs and the state does not change.
- `Choice` is a screen button (or the visitor saying a choice in words), `Utterance` is anything else they say.
  Every event carries a source: `sensor`, `operator` (terminal or `/operator` page), `screen` (a touch button) or
  `timeout`; each transition is logged with it, the zone and the time.
- Timers are config values (`timeouts`, `returning`, `storage` in `config/robot.yaml`). Every waiting state has a
  timeout and a `PersonLeft` way out, and both end in `FAREWELL` (silent in a quiet zone: eyes and light only).
- The zone (quiet or common) and the fixed baseline mode are style settings, not states: the same state behaves
  differently through `config/styles.yaml`.

## Diagram

```mermaid
stateDiagram-v2
    [*] --> IDLE
state ENGAGED {
    [*] --> GREET
    GREET --> OFFER: greeted
    SCAN --> STORE: BookIdentified [intent_return] / on_identified
    SCAN --> ANSWER: BookIdentified [intent_ask] / on_identified
    SCAN --> RECOMMEND: BookIdentified [intent_recommend] / on_identified
    SCAN --> OFFER: BookIdentified / on_identified
    SCAN --> AWAIT_BOOK: ScanFailed [first_failure] / on_scan_failed
    SCAN --> OFFER: ScanFailed / on_scan_failed
    STORE --> ANYTHING_ELSE: stored
    STORE --> ANYTHING_ELSE: full
    STORE --> ANYTHING_ELSE: rejected
    ANSWER --> ANYTHING_ELSE: answered
    ANSWER --> ANSWER: Utterance / question_from_text
    RECOMMEND --> ANYTHING_ELSE: recommended
    FAREWELL --> GREET: PersonEngaged / begin_session
    FAREWELL --> GREET: Utterance / begin_session_from_text
}
state PATROL {
    [*] --> PATROL_DRIVE
    PATROL_DRIVE --> PATROL_PAUSE: arrived [arrival_current] / patrol_arrived
    PATROL_DRIVE --> PATROL_PAUSE: nav_failed [patrol_can_go_on] / skip_patrol_stop
    PATROL_PAUSE --> PATROL_DRIVE: dwelt
}
state RETURNING {
    [*] --> PLAN
    PLAN --> NAVIGATING: planned [has_stops]
    PLAN --> HOMING: planned
    NAVIGATING --> AT_SHELF: arrived [arrival_current]
    NAVIGATING --> NAVIGATING: nav_failed [more_stops] / skip_shelf
    NAVIGATING --> HOMING: nav_failed / skip_shelf
    NAVIGATING --> ANNOUNCE: PersonNearbyBusy
    NAVIGATING --> PLAN: replan
    AT_SHELF --> NAVIGATING: unloaded [more_stops] / finish_unload
    AT_SHELF --> HOMING: unloaded / finish_unload
    AT_SHELF --> ANNOUNCE: PersonNearbyBusy
    HOMING --> PLAN: replan
}
IDLE --> PATROL: patrol [patrol_ready] / start_patrol
    IDLE --> GREET: PersonEngaged / begin_session
    IDLE --> SCAN: BookPlaced / begin_session_with_book
    IDLE --> GREET: Utterance / begin_session_from_text
    FAREWELL --> RETURNING: timeout [resume_paused] / resume_returning (history)
    FAREWELL --> RETURNING: timeout [auto_return] / start_returning
    FAREWELL --> IDLE: timeout
    PATROL --> GREET: PersonEngaged / pause_patrol
    PATROL --> SCAN: BookPlaced / pause_patrol_for_book
    PATROL --> GREET: Utterance / pause_patrol_for_text
    PATROL --> IDLE: patrol_blocked / leave_patrol
    PATROL --> IDLE: patrol_off / leave_patrol
    PATROL_DRIVE --> IDLE: nav_failed / give_up_patrol
    RETURNING --> GREET: PersonEngaged / pause_returning
    RETURNING --> SCAN: BookPlaced / pause_returning_for_book
    ANNOUNCE --> RETURNING: announced (previous)
    HOMING --> IDLE: home [arrival_current] / finish_returning
    HOMING --> IDLE: nav_failed / abandon_returning
    note right of ENGAGED
        in any ENGAGED state:
        PersonLeft -> FAREWELL
        timeout -> FAREWELL
        BookPlaced -> SCAN
        Choice if return_with_book -> STORE
        Choice if choice_return -> AWAIT_BOOK
        Choice if ask_ready -> ANSWER
        Choice if choice_ask -> AWAIT_BOOK
        Choice if recommend_ready -> RECOMMEND
        Choice if choice_recommend -> AWAIT_BOOK
        Choice if choice_done -> FAREWELL
        Choice if choice_more -> OFFER
        Choice if choice_another -> AWAIT_BOOK
        Utterance if has_book -> ANSWER
    end note
```

## States

| state | inside | waits | timers (config key) | what it does |
|---|---|---|---|---|
| IDLE |  |  | `patrol.idle_wait_s` → patrol | waiting; nobody is engaging |
| ENGAGED |  |  |  | a visitor is here (composite, starts in GREET) |
| GREET | ENGAGED |  |  | hello, once per person |
| OFFER | ENGAGED | yes | `timeouts.offer_s` | return a book, ask about a book, or get a recommendation |
| AWAIT_BOOK | ENGAGED | yes | `timeouts.await_book_s` | the choice needs a book: ask for one |
| SCAN | ENGAGED | yes | `timeouts.scan_s` | the BookReader is reading the book |
| STORE | ENGAGED | yes | `timeouts.store_s`, `storage.sim_drop_s` → BookDropped | slot, ring, light, pad pulse; wait for BookDropped |
| ANSWER | ENGAGED | yes | `timeouts.answer_s` | explain, where, guide, free questions |
| RECOMMEND | ENGAGED |  |  | from the book graph |
| ANYTHING_ELSE | ENGAGED | yes | `timeouts.anything_else_s` | more help or done |
| FAREWELL | ENGAGED |  | `timeouts.farewell_s`, plus `returning.auto_start_delay_s` when books are waiting | goodbye, then IDLE or RETURNING |
| PATROL |  |  |  | going round the route while nobody is engaging (composite, starts in PATROL_DRIVE) |
| PATROL_DRIVE | PATROL |  | `returning.sim_drive_s` → arrived, `returning.drive_timeout_s` → nav_failed | driving to the next stop (a timer in the simulator, NavArrived from the base) |
| PATROL_PAUSE | PATROL |  | `patrol.dwell_s` → dwelt | standing at the stop |
| RETURNING |  |  |  | putting the stored books back (composite, starts in PLAN) |
| PLAN | RETURNING |  |  | group the stored books by shelf |
| NAVIGATING | RETURNING |  | `returning.sim_drive_s` → arrived, `returning.drive_timeout_s` → nav_failed | driving to the next shelf (a timer in the simulator, NavArrived from the base) |
| AT_SHELF | RETURNING |  | `returning.sim_unload_s` → unloaded | unloading (simulated) |
| ANNOUNCE | RETURNING |  | `returning.announce_s` → announced | excuse me: signal without starting a conversation |
| HOMING | RETURNING |  | `returning.sim_drive_s` → home, `returning.drive_timeout_s` → nav_failed | driving home (a timer in the simulator, NavArrived from the base) |

## Transitions

| in | event | guard | goes to | action | note |
|---|---|---|---|---|---|
| IDLE | PersonEngaged |  | GREET | begin_session |  |
| IDLE | BookPlaced |  | SCAN | begin_session_with_book |  |
| IDLE | Utterance |  | GREET | begin_session_from_text | speech means a person is here |
| IDLE | patrol | patrol_ready | PATROL | start_patrol | started, nobody here |
| IDLE | patrol | patrol_wanted | (stays) | patrol_later | the base cannot drive yet: try again later |
| ENGAGED | PersonLeft | recently_active | (stays) | doubt_left | the camera lost them but they just spoke or tapped: wait for leave_grace_s of quiet |
| ENGAGED | PersonLeft |  | FAREWELL |  |  |
| ENGAGED | timeout | person_present | (stays) | keep_waiting | still there, just quiet: wait again, no goodbye |
| ENGAGED | timeout |  | FAREWELL |  |  |
| ENGAGED | BookPlaced |  | SCAN | book_placed |  |
| ENGAGED | Choice | return_with_book | STORE | choose |  |
| ENGAGED | Choice | choice_return | AWAIT_BOOK | choose |  |
| ENGAGED | Choice | ask_ready | ANSWER | choose |  |
| ENGAGED | Choice | choice_ask | AWAIT_BOOK | choose |  |
| ENGAGED | Choice | recommend_ready | RECOMMEND | choose |  |
| ENGAGED | Choice | choice_recommend | AWAIT_BOOK | choose |  |
| ENGAGED | Choice | choice_done | FAREWELL | choose |  |
| ENGAGED | Choice | choice_more | OFFER | choose |  |
| ENGAGED | Choice | choice_another | AWAIT_BOOK | another_book |  |
| ENGAGED | Choice | choice_guide | (stays) | guide_now |  |
| ENGAGED | Utterance | has_book | ANSWER | question_from_text |  |
| ENGAGED | Utterance |  | (stays) | chat |  |
| GREET | greeted |  | OFFER |  |  |
| OFFER | Utterance | book_statement | (stays) | repeat_offer | not a question |
| GREET | Choice |  | (stays) |  |  |
| GREET | Utterance |  | (stays) |  |  |
| AWAIT_BOOK | Utterance |  | (stays) | chat |  |
| SCAN | BookIdentified | intent_return | STORE | on_identified |  |
| SCAN | BookIdentified | intent_ask | ANSWER | on_identified |  |
| SCAN | BookIdentified | intent_recommend | RECOMMEND | on_identified |  |
| SCAN | BookIdentified |  | OFFER | on_identified |  |
| SCAN | ScanFailed | first_failure | AWAIT_BOOK | on_scan_failed |  |
| SCAN | ScanFailed |  | OFFER | on_scan_failed |  |
| SCAN | BookPlaced |  | (stays) |  |  |
| SCAN | Choice |  | (stays) |  |  |
| SCAN | Utterance |  | (stays) | say_busy |  |
| STORE | BookDropped |  | (stays) | commit_store | the book is stored |
| STORE | stored |  | ANYTHING_ELSE |  | after BookDropped |
| STORE | full |  | ANYTHING_ELSE |  |  |
| STORE | rejected |  | ANYTHING_ELSE |  |  |
| STORE | BookPlaced |  | (stays) |  |  |
| STORE | Choice |  | (stays) |  |  |
| STORE | Utterance |  | (stays) | say_busy |  |
| ANSWER | answered |  | ANYTHING_ELSE |  |  |
| ANSWER | Utterance |  | ANSWER | question_from_text |  |
| RECOMMEND | recommended |  | ANYTHING_ELSE |  |  |
| RECOMMEND | Choice |  | (stays) |  |  |
| RECOMMEND | Utterance |  | (stays) |  |  |
| FAREWELL | PersonEngaged |  | GREET | begin_session |  |
| FAREWELL | Utterance |  | GREET | begin_session_from_text |  |
| FAREWELL | PersonLeft |  | (stays) |  |  |
| FAREWELL | Choice |  | (stays) |  |  |
| FAREWELL | timeout | resume_paused | RETURNING (history) | resume_returning | after the delay |
| FAREWELL | timeout | auto_return | RETURNING | start_returning | after the delay |
| FAREWELL | timeout |  | IDLE |  |  |
| PATROL | PersonEngaged |  | GREET | pause_patrol |  |
| PATROL | BookPlaced |  | SCAN | pause_patrol_for_book |  |
| PATROL | Utterance |  | GREET | pause_patrol_for_text |  |
| PATROL | patrol_blocked |  | IDLE | leave_patrol | the base cannot drive: wait in IDLE |
| PATROL | patrol_off |  | IDLE | leave_patrol |  |
| PATROL_DRIVE | arrived | arrival_current | PATROL_PAUSE | patrol_arrived |  |
| PATROL_DRIVE | nav_failed | can_retry | (stays) | retry_goal | a failed drive is tried once more |
| PATROL_DRIVE | nav_failed | patrol_can_go_on | PATROL_PAUSE | skip_patrol_stop | then that stop is skipped |
| PATROL_DRIVE | nav_failed |  | IDLE | give_up_patrol | patrol.max_failures in a row: stop patrolling |
| PATROL_PAUSE | dwelt |  | PATROL_DRIVE |  |  |
| RETURNING | PersonEngaged |  | GREET | pause_returning |  |
| RETURNING | BookPlaced |  | SCAN | pause_returning_for_book |  |
| PLAN | planned | has_stops | NAVIGATING |  |  |
| PLAN | planned |  | HOMING |  |  |
| NAVIGATING | arrived | arrival_current | AT_SHELF |  |  |
| NAVIGATING | nav_failed | can_retry | (stays) | retry_goal | a failed drive is tried once more |
| NAVIGATING | nav_failed | more_stops | NAVIGATING | skip_shelf | then the shelf is skipped (its books stay in storage) |
| NAVIGATING | nav_failed |  | HOMING | skip_shelf |  |
| NAVIGATING | PersonNearbyBusy |  | ANNOUNCE |  |  |
| NAVIGATING | replan |  | PLAN |  |  |
| AT_SHELF | unloaded | more_stops | NAVIGATING | finish_unload |  |
| AT_SHELF | unloaded |  | HOMING | finish_unload |  |
| AT_SHELF | PersonNearbyBusy |  | ANNOUNCE |  |  |
| ANNOUNCE | announced |  | RETURNING (previous) |  |  |
| HOMING | home | arrival_current | IDLE | finish_returning |  |
| HOMING | nav_failed | can_retry | (stays) | retry_goal |  |
| HOMING | nav_failed |  | IDLE | abandon_returning | could not get home: stay where it is |
| HOMING | replan |  | PLAN |  |  |
