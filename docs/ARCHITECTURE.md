# VISION Architecture

## Overview

VISION is a **single unified Windows desktop application** combining two operating modes over shared safety, execution, perception, routing, cancellation, and audit infrastructure:

1. **JARVIS Mode (Mode 1):** Everyday voice/text assistant, Gemini Live session, deterministic desktop actions, overlays, memory, and fast interruption.
2. **ULTRON Mode (Mode 2 — Restricted):** Multi-step computer-use task loop with goal decomposition, outcome verification, streaming typed DSL, Windows UI Automation, Windows OCR, Set-of-Marks fallback, and Playwright DOM integration.

## Threading Model

| Thread | Responsibility | Allowed APIs |
|---|---|---|
| Qt main thread (`ui.py`, `gui/`) | Window rendering, `NavRail`, `UltronWorkspace`, `VisionConsoleOverlay`, floating active-task pill, confirmation banners | PyQt6 widgets; receives background updates strictly via `pyqtSignal` |
| Gemini Live asyncio thread (`main.py`) | Real-time voice session, input transcription, deterministic `_maybe_voice_stop()` interception | `asyncio`, `core.gemini`, tool dispatch |
| Tool / ULTRON worker threads (`actions/`, `core/ultron/`) | Single-flight `ultron-task-<id>` execution, perception, streaming DSL, verification | Zero Qt imports (`PyQt6` forbidden), zero AirControl imports |

## Lifecycle Pipeline

```text
IDLE -> OBSERVE -> UNDERSTAND -> PLAN -> STREAM -> EXECUTE -> VERIFY -> CONTINUE / RECOVER -> COMPLETE
```

### Goal & Required Outcome Tracking (`core/ultron/goal.py`)

Every task runs under a `GoalTracker`:
- Multi-clause goals are decomposed into explicit `RequiredOutcome` records (`open_app`, `open_url`, `type_text`, `browser_fill`, `browser_click`, `browser_read`, `click`, `press`, `scroll`, `wait`, `informational`, `generic`).
- Each executed step is associated only with compatible outcomes (e.g., an `open` step cannot satisfy a `type` clause).
- Model-generated `done` commands never bypass outcome evaluation.
- Optional `final_verifier` callbacks allow authoritative state verification.
- Final statuses distinguish:
  - `success` — all required outcomes verified (or pure informational query with zero actionable clauses).
  - `partial_success` — some outcomes verified, others skipped, unverified, or failed.
  - `changed_unverified` — visual/state change occurred without verified goal completion.
  - `unverifiable` — environment cannot verify the required outcome.
  - `failed` — required outcome failed or actionable clause was skipped.
  - `blocked` — blocked by safety policy or waiting on confirmation.
  - `cancelled` — cancelled by stop controller / user interruption (can never convert to `success`).
  - `timeout` — action budget, duration, or max planning rounds exceeded.

## Execution & DSL (`core/ultron/dsl.py`, `core/ultron/loop.py`)

Allowed verbs (12 total):
- Desktop & flow: `open`, `click`, `point`, `type`, `press`, `scroll`, `wait`, `say`, `done`
- Browser DOM: `browser_click`, `browser_fill`, `browser_read`

`StreamSplitter` dispatches complete commands incrementally as tokens arrive, holds multiline quoted `type` commands until closing quote, rejects malformed lines, and mutes the stream remainder upon any leaked `<tool_call>` / `<function_calls>` markup.

## Browser DOM Adapter (`core/ultron/browser_adapter.py`)

All browser verbs (`open "https://..."`, `browser_click`, `browser_fill`, `browser_read`) delegate through `actions/browser_control.py`, sharing:
- `core/ultron/safety.py` risk classification
- `core/confirm.py` confirmation gating
- `core/screenact.is_halted()` stop check
- `core/ultron/audit.py` redacted logging
- URL scheme allowlist (`http`, `https` only)
- Password/OTP refusal and DOM element sanitization
- SPA same-URL `_element_fingerprint()` revalidation after confirmation

## Perception (`core/ultron/perception.py`, `core/ultron/vision_fallback.py`)

Snapshot-based with speculative `kick()` and 200 ms frame deduplication:
1. Windows UI Automation (`TimedUiaWorker`)
2. Resident PowerShell `Windows.Media.Ocr` sidecar
3. On-demand Set-of-Marks (`MarkMap`) for visual `point` fallback with hwnd/title/thumbnail freshness validation

*Note:* VISION uses snapshot-based perception, not continuous live desktop video streaming.

## Routing, Credentials & Budgets (`core/ultron/router.py`, `core/ultron/usage.py`)

- **Local fastpath (`core/ultron/fastpath.py`):** 19 anchored zero-LLM deterministic patterns.
- **ModelRouter:** Tiered `FAST` / `SMART` routing over configured Gemini and OpenAI-compatible providers with stream cancellation (`asyncio.Task.cancel()` + socket close).
- **Isolation:** `ultron_gemini_api_key` is independent from JARVIS `gemini_api_key`. Default `ultron_fallback_policy` denies silent fallback to JARVIS's key or Live pool.
- **Actual route telemetry:** `actions/vision_task.py:last_route_info()` distinguishes preview estimates (`routing_preview()`) from actual executed routes (including local fastpath vs cloud router, provider/model, latency, token counts, estimated cost, and fallback flag).

## Input Arbitration (`core/input_arbitrator.py`)

Single desktop input lease (`idle` / `aircontrol` / `ultron`). Emergency stop broadcasts to all registered listeners regardless of owner. AirControl remains frozen and disabled by default.
