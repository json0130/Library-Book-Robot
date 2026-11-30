---
description: Inventory the Jetson Orin Nano and the robot code, then report which modules and methods can run the engagement check (gaze + distance + non-verbal reaction) before the robot greets
argument-hint: "[--bench]"
allowed-tools: Read, Grep, Glob, Write, Bash(bash .claude/scripts/jetson_inventory.sh:*), Bash(git log:*), Bash(git status:*), Bash(ls:*)
---

# Engagement check: feasibility recon

## Goal

Today the library robot says hello as soon as `people.py` has confirmed a face (two samples in a row) and the zone style is proactive. We want it to check first whether the person is willing to engage, using **only the webcam**, and greet only if they are.

Starting point chosen by the user (do not propose a novel method):

1. **Distance**, including approach speed and stopping (face-box size as a distance proxy).
2. **Gaze**, meaning whether the person is facing the robot (head yaw and pitch), including short glances at it.
3. **Non-verbal gesture**, such as a wave, a nod, or turning the torso toward the robot. Treat this as optional extra evidence, not a requirement.
4. **Reaction**: the robot gives a silent cue first (look at the person, a light pulse), and we watch whether the person responds (looks back, slows, stops, keeps approaching).

Background from the literature, so you do not need to search: distance and stopping carry most of the signal; facing the robot adds some; face emotion adds little; a graded response (react once the person stops or slows) beat a fixed greeting distance in the field study that tested it; published thresholds (assess zone about 3 m, about 1.5 m "walked up", probe on at 0.85 and off at 0.75, response window 3 to 4 s) are starting values only, not validated for this camera.

This command is **recon only**. Do not implement anything. A separate implementation command comes next and will build on the report you write.

## Rules

- Read-only, except for writing the one report file `docs/engagement-feasibility.md`.
- Do not run `pip`, `apt`, `sudo`, downloads, or anything that uses the network. If something is missing, record it as "missing" and say what would be needed.
- Do not save, display or describe camera frames. The inventory script's `--bench` option reads frames in memory and discards them.
- Do not guess. Hardware and software facts must come from the machine snapshot below. Code facts must come from files you read, cited as `path:line`. Anything you could not check is "unknown", with the reason.
- If the snapshot says `IS_JETSON=no`, the hardware numbers describe the wrong machine. Say so at the top of the report, mark every hardware-dependent verdict "unverified", and tell the user to run this command again on the Orin Nano.

## Machine snapshot (already run for you)

!`bash .claude/scripts/jetson_inventory.sh $ARGUMENTS`

If the section above is empty or shows an error, run `bash .claude/scripts/jetson_inventory.sh $ARGUMENTS` yourself and use its output.

## Step 1: Read the code before judging it

Read these, and note what each one does today (with `path:line`). Skip a file that does not exist and say so.

- `robot/perception/people.py`: sampling interval, how faces become confirmed people, what is published.
- `robot/perception/identity.py`: person ids and their stability.
- `robot/services/vision.py`: exactly what `detect()` returns (boxes only? confidence? landmarks?), how long a call takes if the code says.
- `robot/drivers/camera.py`: resolution, frame rate, background thread.
- `robot/core/dialogue.py`: the greeting path (`_may_greet`, the `ContextChanged` handler, the `idle` and `invited` states).
- `robot/core/style.py` and `config/styles.yaml`: where `proactive` is decided per zone.
- `robot/events.py`, `robot/bus.py`, `robot/app.py`: how a new perception output would be published and wired in.
- `robot/actuation/neck.py`, `robot/actuation/lights.py`, `robot/actuation/face.py` (or the nearest equivalent): what a silent cue can use today (gaze targets, light, face expression).
- `config/robot.yaml`: perception thresholds and camera settings.
- `tests/test_dialogue.py`: the existing greeting tests that must keep passing.
- `tools/camera_test.py`, `tools/get_face_models.py`, and the `models/` folder: what models are already present.

## Step 2: Candidate matrix

For each of the four signals, list the realistic methods this device and repo could run. Start from these candidates, and add others the snapshot suggests:

- **Distance:** face-box height or width as a proxy (needs a calibration at known distances); body-box height from a pose model; the existing `PersonTracker` ids for per-person tracking over time.
- **Gaze / frontality:** head yaw and pitch from the 5 landmarks of OpenCV's `FaceDetectorYN` (YuNet) plus a simple geometric estimate or `solvePnP`; MediaPipe Face Mesh with iris; a small head-pose network; the detector's own frontal confidence as a weak fallback.
- **Non-verbal gesture:** pose keypoints (YOLO-pose family, MediaPipe Pose or Hands, MoveNet) for a raised hand or a torso turned toward the robot; nod or shake from head pitch and yaw oscillation; plain motion energy near the face as a cheap wave detector.
- **Reaction to a silent cue:** not a model; it is a rule over the other signals inside a response window. Check that the actuation code can produce the cue and that sampling is fast enough (aim for about 10 Hz).

For every method give: what it needs (packages, model files, hardware backend), whether it is **ready now**, **needs install**, **needs model download**, or **not feasible**, the evidence from the snapshot or code, its expected cost on this device if you can tell from the evidence (otherwise "unmeasured"), the main risk, and effort (S, M, L). Prefer methods that need nothing new. Flag the cheapest path that covers distance, gaze and reaction, and say separately whether gesture is worth adding.

## Step 3: Where it would plug in

Using only what you read, describe the smallest change that gates the greeting on willingness: where a new perception module would sit, what event it would publish, what in `dialogue.py` would change, what config it would add, what the session log should record, and which existing tests it could break. Point out any mismatch between the current design and the need (for example sampling too slow, no landmarks from the server, the greeting decided on arrival rather than on an event).

## Step 4: Write the report and summarise

Write `docs/engagement-feasibility.md` with these sections, no longer than about 150 lines:

1. **Machine** (model, memory, JetPack and CUDA/TensorRT, power mode, load and temperature, camera, what is running). Quote the numbers from the snapshot. If something needs sudo or was not available, say "unknown".
2. **What the code does today** (short, with `path:line`).
3. **Candidate matrix** (a table).
4. **Recommended v1** (which methods, in what order, and why this order; thresholds as starting values only).
5. **Integration plan** (files to create or change, event and config names).
6. **Gaps and risks** (missing packages or models, speed, camera placement unknown, privacy).
7. **Questions the machine cannot answer** (camera mounting height, tilt, field of view, intended standing distance, whether quiet zones stay fully silent).

Then reply in the chat in at most 12 lines: the top recommendation, the blockers, anything unverified, and the single command to run next (the implementation command, which does not exist yet; say what inputs it will want from the report).
