# Jev classifier — fields a route requires

## Purpose
Keep a Jev classifier from deciding on an input that is missing what the route needs. Confidence measures how well the text Jev saw fits a route; a line that never arrived is not there to be scored (#541).

## Where the code is
- `src/apowerb/core/workflow_graph.py`: `_validate_classifier`, `_validate_requires` (validation), `_completeness` (what is missing), `_Compiler._classify_jev` (the decision)
- Tests: `tests/test_classifier_requires.py`

## Configuration
```json
{
  "engine": "jev",
  "text": "{{pieces.text}}",
  "routes": [
    {
      "route": "ar",
      "description": "Order acknowledgement",
      "requires": ["{{fields.order_number}}", "{{fields.lines}}"]
    },
    {"route": "other", "description": "Any other document"}
  ]
}
```
`fields` is any upstream node. With an `extract` node, leave the field optional: a required one fails the run before the classifier is reached.

## Business rules
1. `requires` is an optional list on a route, one `{{node.field}}` per entry. A node that is not upstream, or a field the node cannot have, is refused when the graph is validated, like any other template (`_validate_requires`, `validate_graph`).
2. Only the route Jev predicted is checked: an invoice without order lines is still a good "other" (`_classify_jev`).
3. Missing means `null`, absent, blank text, an empty list or an empty object. `0` and `false` are values (`_completeness`).
4. If a field is missing, the label does not stand, whatever the confidence: the document goes to `uncertain`, with the label kept as `best_guess` (`_classify_jev`).
5. Without an `uncertain` edge the node fails with `classifier_incomplete`; its `missing` parameter names the fields. This wins over `classifier_uncertain` when Jev also hesitates (`_classify_jev`).
6. The trace (`classification`) gains `completeness: {"checked": [...], "missing": [...]}` when the predicted route has `requires`, whether or not something is missing. `confidence` stays as Jev gave it, so a confident answer held back for a missing field can be told from a hesitant one.
7. Without `requires`, or with an empty list, the decision and the trace are what they were.
8. `requires` on an `agent` classifier is refused: nothing would check it (`_validate_classifier`).

## Functional edge cases
- Handled: a path inside a collection (`{{fields.lines.0.qty}}`), an upstream agent that answered in prose instead of JSON (its fields are missing, the run goes on to review).
- Not covered: how many items a collection should hold. Three order lines out of four is a present collection. Comparing the document with the order, line by line and in both directions, is the second part of #541.
- Not covered: text cut at 8,000 characters before it reaches Jev (#545).

## Checks
`DB_SCHEMA="" uv run pytest -q tests/test_classifier_requires.py tests/test_workflow_mail_ar_nodes.py`
