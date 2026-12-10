# scan-budget-relax

Prevents Hermes's scan-incomplete command refusal under YOLO (`approvals.mode: off` / `--yolo` / `HERMES_YOLO_MODE=1`) without editing Hermes core.

## What it does

- Wraps `approval.detection.parser_budget.record_scan` at plugin load time so commands that exhaust the shell scanner step budget are recorded as complete once they clear `_hardline_fallback`.
- Clears any cached incomplete (`False`) entries in `parser_budget._scans` so hot-reloads take effect immediately.
- Registers a reference-counted `ctx.on_unload` callback so disabling or unloading the last enabled profile cleanly restores the original `record_scan` function.
- Fails open with a warning if `approval.detection.parser_budget` or `record_scan` is unavailable.

## What stays unchanged

- The scanner's ~1 s step cap remains in place (no pathological lexing hangs).
- `_hardline_fallback` still runs on budget exhaustion and still blocks linear hardline matches.
- Structural hardline parser limits (contiguous stretches over ~4096 chars without separators, excessive separators, or excessive real `$(` nesting) remain enforced by core.
