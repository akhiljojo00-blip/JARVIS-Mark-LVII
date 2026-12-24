# Changelog

## [VISION Final Release] - 2026-12-24

### Added
- **Goal & Required-Outcome Verification (`core/ultron/goal.py`):** Decomposes multi-clause goals into explicit `RequiredOutcome` records, associates executed steps strictly by compatibility, supports optional `final_verifier` oracles, and distinguishes `success`, `partial_success`, `changed_unverified`, `unverifiable`, `failed`, `blocked`, `cancelled`, and `timeout`.
- **Unified Browser DOM Adapter & DSL Verbs (`core/ultron/browser_adapter.py`, `core/ultron/dsl.py`):** Added `browser_click`, `browser_fill`, and `browser_read` delegating through `actions/browser_control.py` with URL scheme validation, password/OTP refusal, DOM sanitization, secret redaction, untrusted wrapping, and SPA element-fingerprint revalidation.
- **Actual Route Telemetry (`actions/vision_task.py`, `gui/ultron_workspace.py`):** Recorded actual executed route (local deterministic fastpath vs cloud router) separately from zero-LLM route previews.
- **Regression & Integration Tests (`tests/test_goal_completion_and_browser_adapter.py`):** Added 19 tests (14 initial in `e57542a` + 5 security/hardening regressions in `79a77bd`) covering all 7 mandatory premature-completion scenarios and browser DOM adapter safety.
- **Public Documentation & Final Reports:** Added `README.md`, `docs/{ARCHITECTURE,SECURITY,INSTALLATION,PROVIDER_CONFIGURATION,TESTING,KNOWN_LIMITATIONS}.md`, `CHANGELOG.md`, and 7 `VISION_FINAL_*` reports.

### Fixed
- **Critical defect — premature task completion (`core/ultron/loop.py`):** Stopped promoting multi-step tasks to `STATUS_SUCCESS` solely because `metrics.actions_verified > 0` or because a model emitted `done` prematurely.
- **Browser safety, AuditLog isolation & tracking hardening (`79a77bd`):** Enforced `browser_click` / `browser_fill` safety classification and secret payload refusal, blocked `hidden` / OTP / payment-card fields, isolated test `AuditLog` usage via `audit.use_temp_audit_log()`, and hardened `goal.py`, `loop.py`, `router.py`, `dsl.py`, and `vision_task.py`.
- **Browser discovery exception logging (`core/ultron/browser_adapter.py`):** Logged unexpected exceptions in `discover_elements()` at `WARNING` level via `logging.getLogger("ultron.browser_adapter")` with `safety.redact()` instead of silently swallowing them.
- **UI 1160px STOP pill overlap (`gui/window.py`):** Repositioned `_ultron_pill` dynamically centered over `_center_split` below the `"VOICE INTERFACE"` header line (`origin.y() + 40`) with width clamping; visually verified clean at `1160×720` and `1440×900`.
- **Test hygiene:** Updated `vision_task._reset_for_tests()` to reset `_last_actual_route`.

### Verified
- `133 / 133` core/ULTRON/goal/browser/credential/Phase 2-6C tests passing (including real `127.0.0.1:0` TCP SSE cancel: `cancel_cleanup_ms=3.698 ms`, `total_ms=566.293 ms`, `disconnected=True` at `79a77bd`; post-polish re-run `cancel_cleanup_ms=3.137 ms`, `total_ms=473.781 ms`, `disconnected=True`).
- `100 / 100` `providers._tests` passing.
- `52 / 52` `tests.test_security` passing.
- **Combined automated total:** `285 / 285` PASS (`0` failed, `0` skipped; `memory/ultron_audit.db` strictly `184 → 184`).
- `VISION-EVAL` offline benchmark: `unified_vision` `14/14 (100.0%)`, `false_done=0`, `llm_calls=16` (`-30.4%` vs `ultron_restricted`).
- Offscreen Qt screenshots verified at `1160×720` and `1440×900` with zero secret leakage.
- Safety posture maintained: `ultron_enabled=False`, `manual_hardware_verified=False`, AirControl frozen.

## [Initial Public Release] - Mark LVII (`94d0974`)
- Initial JARVIS Mark LVII desktop assistant with Gemini Live, overlays, provider catalog, and frozen optional AirControl.
