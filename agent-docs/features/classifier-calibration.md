# Jev classifier — per-route calibration report

## Purpose
Tell a workflow owner, for each Jev classifier node and route, how often a
decision in a given confidence bucket is right, so that `min_confidence` is
set from evidence rather than guessed (#547).

## Where the code is
- `src/apowerb/core/classifier_calibration.py` — buckets, reviewer link, report.
- `src/apowerb/core/workflow_graph.py` — `_classify_jev` records the decision;
  `_replay` re-emits it on resume; `_pause` / failure snapshot and
  `RESUME_KEYS` carry `classifications`.
- Tests: `tests/test_classifier_calibration.py`.

## Business rules
1. Every Jev decision is in the run trace as `classification`
   (`label`, `confidence`, `uncertain`, `best_guess`, `route`) — `_classify_jev`.
2. A decision survives a human decision: the paused snapshot keeps it under
   `classifications`, and the replayed node re-emits it on `node_complete` —
   `_replay`. Without this, the stored trace of a resumed run (which replaces
   the paused one) held the human answer but not the decision it corrects.
3. The ground truth is the `choice` of an `approval` node wired directly on the
   classifier's `uncertain` route, and only when every choice of that approval
   is a route of the classifier — `review_nodes`. A choice such as "ignore"
   says nothing about the right route, so such an approval is no reference.
4. The route a decision is judged on is `label` when confident, `best_guess`
   when uncertain — `calls_from_events`.
5. Buckets are `<0.5`, then tenths from 0.5 (left-closed, the last one
   includes 1.0); a missing, non-numeric, boolean, NaN or out-of-range
   confidence goes to `unknown` — `confidence_bucket`.
6. The report keeps counts only (node, route, bucket, decisions, uncertain,
   reviewed, agreed), never an input: it can outlive the 30-day trace purge
   (`RUN_TRACE_RETENTION_DAYS`) — `calibration_report`.

## States and transitions
None of its own. It reads the trace of a finished or resumed run.

## Functional edge cases
- Snapshots paused before this change have no `classifications`: the run
  resumes as before, the replayed node simply carries no decision.
- A confident decision has no reference answer: `accuracy` is `None` for its
  bucket until an audit sample (#548) sends some of them to review.
- A classifier inside a `loop`/`try` body cannot reach an `approval` (refused
  as `approval_nested`), so its decisions are counted but never reviewed.
- Open (to be decided by a maintainer):
  - where the aggregate is stored and exposed (a table updated when a run
    settles, and a read endpoint per workflow), since traces are purged;
  - supplier and document layout next to each uncertain call, asked for in
    #547, need a field the workflow provides; not done here.

## Checks
`DB_SCHEMA="" uv run pytest -q tests/test_classifier_calibration.py`

Also run `python3 scripts/harness.py` and the non-integration suite in both
`DB_SCHEMA=""` and `DB_SCHEMA=public`.
