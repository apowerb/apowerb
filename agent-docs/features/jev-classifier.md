# Jev classifier node — feature page

## Purpose
A workflow node (`type: classifier`, `engine: jev`) that sends one input to one of its routes with a calibrated probability, and sends it to a human (the `uncertain` route) when Jev is not sure enough.

## Where the code is
- `src/apowerb/core/workflow_graph.py`: `_validate_classifier`, `_check_min_confidence`, `_route_thresholds` (validation and thresholds), `_Compiler._classify_jev` (the decision at run time), `_declared_routes` (adds `uncertain`)
- Service: `workflow_runtime._jev_classify` → `tools_store/portfolio/jev.tool_jev_classify` (one item)
- Reference graph: `tests/fixtures/workflow_mail_ar/graph.json`
- Tests: `tests/test_workflow_mail_ar_nodes.py` (node), `tests/test_workflow_mail_ar_services.py` (service), `tests/test_workflow_mail_ar_e2e.py` (the fixture graph, end to end on Postgres)

## Configuration
```json
{
  "engine": "jev",
  "text": "{{mail.subject}} {{pieces.text}}",
  "min_confidence": 0.7,
  "routes": [
    {"route": "ar", "description": "Order acknowledgement", "min_confidence": 0.9},
    {"route": "autre", "description": "Any other document"}
  ]
}
```

## Business rules
1. Every route has a non-empty `description`: Jev classifies from the descriptions, not from the route names (`_validate_classifier`).
2. `uncertain` is reserved: no declared route may use the name, and it is always an available edge (`_validate_classifier`, `_declared_routes`).
3. The node's `min_confidence` is a number in ]0, 1], default 0.7. A route may carry its own `min_confidence`, with the same bounds; an explicit `null` is refused, like on the node (`_check_min_confidence`).
4. A decision has one predicted route, so it is checked against that route's threshold, or the node's when the route has none (`_route_thresholds`, `_classify_jev`). A confident answer below its route's threshold goes to `uncertain`, its label kept as `best_guess`.
5. Jev is asked with the lowest threshold in play (node and routes), so a route looser than the node can still be decided. The graph, not the tool, has the last word (`_classify_jev`).
6. Without an `uncertain` edge, an uncertain decision fails the node with `classifier_uncertain`; it is never routed on the guess (`_classify_jev`).
7. The trace (`classification` on `node_complete` / `node_error`) holds `label`, `confidence`, `uncertain`, `best_guess` when uncertain, `min_confidence` (the threshold that was applied) and `usage`. The node's output is its input, unchanged.
8. A graph whose routes carry no `min_confidence` behaves exactly as before: Jev receives the node's threshold, and every route is checked against it.

## Functional edge cases
- Handled: a route stricter than the node, a route looser than the node, a route with no threshold next to one with a threshold, an empty input (`classifier_empty_input`, Jev not called), an answer outside the routes (`classifier_no_route`).
- Open: alerting on a route's uncertain share drifting from its own baseline (#546, second part). The per-decision data it needs (`best_guess`, `min_confidence`, `uncertain`) is in the trace; nothing aggregates it yet.
- Open: an input clipped at 8,000 characters by `jev._items_from` is classified without a flag (#541, #545).

## Checks
`DB_SCHEMA="" uv run pytest -q tests/test_workflow_mail_ar_nodes.py tests/test_workflow_mail_ar_services.py tests/test_workflow_mail_ar_e2e.py tests/test_jev_tools.py`
