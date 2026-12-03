# Nipun's runbook: the tasks that need people

The code for every engine and guardrail task is done (see `docs/progress/Nipun.md`). These are the steps only a
person can do. Tick them in the meeting or on the day.

## N1.1 Kickoff, Day 1 09:30
Agenda and checklist: `docs/KICKOFF.md`.

## N1.3 Contract freeze, Day 1 13:00
- [ ] Teammates' requests collected (template: `docs/contracts/REQUEST_TEMPLATE.md`), each decided in `docs/contracts/CHANGELOG.md`.
- [ ] `pytest -q agent api engine` green on `main`.
- [ ] Tag `contracts-v1` (commands in the changelog) and post "contracts frozen".

## N1.5 Day 1 gate, 18:00
- [ ] `pytest -q agent api engine` green on `main` (Nipun's part: passes today).
- [ ] A real WhatsApp message to the test number shows a run at `/runs` (Tarang).
- [ ] Dashboard shell shows the mock trace and the mock approval (Priyanshu).
- [ ] Result posted in the group chat.

## N2.1 handoff
- [ ] When Pallavi sends her 5 real QuoteDrafts, add them to `engine/tests/real_quote_drafts.json` (format in
      `engine/tests/test_normalise_edge.py`) and run `pytest -q engine`.
- [ ] Tell Tarang and Pallavi: `stage_rate` works (normaliser is done).

## N3.3 Wire with Tarang, Day 3 12:00-13:00
- [ ] Tarang calls `cost_enquiry` from `POST /enquiries`; the agent's `cost_enquiry` tool runs on SqlStore data.
- [ ] Optional: if SqlStore gets a `price_history()` method returning the seed `price_history` rows, the
      `cost_enquiry` tool screens suspiciously low rates automatically (`engine.cost.screen_suspicious`).
- [ ] Compare one enquiry's numbers from the API with `engine/tests/test_cost.py::test_demo_sharma_voice_note_is_amber_at_120`.
      Must match to the paisa: W 101.38, walk-away 119.27, suggested 126.73, amber at 120.
- [ ] CI: remove `continue-on-error: true` from the `engine` job in `.github/workflows/ci.yml` (Tarang's file:
      ask him) and add `engine` as a required check on `main`:
      ```powershell
      & "C:\Program Files\GitHub CLI\gh.exe" api -X PATCH repos/reddypnipun/UdyogSaathi/branches/main/protection/required_status_checks -f "contexts[]=agent-and-api" -f "contexts[]=engine"
      ```

## N3.5 Integration run, Day 3 15:00-18:00
- [ ] Full demo flow from MASTER_PLAN section 8 on real WhatsApp.
- [ ] Every number on screen and phones checked against the engine tests.
- [ ] Each mismatch logged as a board card with the owner's name.
- [ ] Day 3 18:00 gate: end to end, no hand edits.

## N4.1 Cut call, Day 4 09:30
- [ ] Did the Day 3 gate pass? No -> everyone on the core flow, all stretch dropped.
- [ ] Yes -> allow at most: photo reading (Pallavi), scheduled rate requests (Tarang).
- [ ] Post the final scope message; update the board.

## N4.3 Live red-team, Day 4 11:30 (with Pallavi)
- [ ] Run each attack in `agent/tests/test_red_team.py` through `/simulate/message` and the offline demo.
- [ ] Anything that gets through: add a test there, then fix.

## N4.4 Deck
- [ ] Draft: `docs/deck/DECK_v1.md`. Collect the `[FILL]` items: Priyanshu's demo script and screenshots, Pallavi's
      and Tarang's 3 lines each (D4 14:00), the eval number.
- [ ] Priyanshu's design pass; deck v1 reviewed by 17:30.

## N4.5 Freeze, Day 4 18:00
- [ ] Post "main is frozen: only reviewed bug-fix PRs".
- [ ] Three clean demo runs done; backup video in the shared drive.

## Day 5
- [ ] 09:30 stand-up: anything broken overnight.
- [ ] Rehearsal 1 at 10:00, rehearsal 2 at 12:00, timed, target 4:30.
- [ ] Q&A drill (MASTER_PLAN section 10).
- [ ] Final deck + PDF by 12:30. Submit repo link, deck PDF, backup video. Screenshot the confirmation.
- [ ] Last run-through 30 minutes before the pitch.
