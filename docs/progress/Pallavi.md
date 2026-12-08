# Pallavi: progress

Plan: `docs/plan/Pallavi.md`. Last updated: Day 1 (skeleton committed).

## Done
- Skeleton for my area exists (see plan section 1).

## In progress
- 

## Blocked (needs a person, data or an account)
- 

## Next step (for me or my Claude)
- 

## How to check it works
- `pytest -q agent api engine`

## Changed by Nipun's Claude (2026-12-08, branch `nipun/finish-blocked-dec8`, please review)
- `scripts/offline_demo.py`: sets `UNIT_NAME` to the demo unit's name when it is not set (the script does not load
  `.env`), because `draft_quote` failed with "UNIT_NAME is not configured". Test: `agent/tests/test_offline_demo.py`.
- Still open on your side: `pallavi/P4-tarang-fixes` (G14) is not merged.
