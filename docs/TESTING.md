# Testing & Verification Guide

## Verification Categories

VISION strictly separates evidence classes:
1. **Automated unit tests** — isolated modules with mocked OS/LLM calls.
2. **Local integration tests** — real local TCP HTTP SSE server (`127.0.0.1:0`), real disposable HTTP fixture, real offscreen PyQt6 `MainWindow`.
3. **Offline benchmark** — `benchmarks/vision_eval.py` (0 paid cloud calls, independent oracles).
4. **Live external provider tests** — require user-supplied API keys; blocked when credentials are absent.
5. **Physical hardware validation** — requires real desktop/keyboard/mouse testing (`manual_hardware_verified` remains `False` until completed by the user).

## Guardrails

- Always use `py -3.13` (Python 3.13).
- Tests mutating config must use `memory.config_manager.use_temp_config(tmp_path / "api_keys.json")`.
- Tests exercising `core.ultron.audit` or `core.confirm` must redirect to a temporary `AuditLog` to avoid writing synthetic test records to production `memory/ultron_audit.db`.
- After editing `gui/window.py` or `ui.py`, run headless Qt verification with `QT_QPA_PLATFORM=offscreen`.

## Test Commands

```powershell
# Core ULTRON + Goal Completion + Browser Adapter + Phase 2-6C (128 tests)
py -3.13 -m unittest tests.test_goal_completion_and_browser_adapter tests.test_credential_isolation_and_budget tests.test_ultron_dsl tests.test_ultron_loop tests.test_ultron_safety tests.test_ultron_stop tests.test_ultron_verify tests.test_ultron_fastpath tests.test_ultron_router tests.test_ultron_audit tests.test_ultron_perception tests.test_ultron_vision_fallback tests.test_ultron_confirm_browser tests.test_phase2_foundation tests.test_phase6b_remediation tests.test_phase6c_integration

# Provider catalog & UI panel (100 tests)
py -3.13 -m providers._tests

# Security regression suite (52 tests)
py -3.13 -m unittest tests.test_security

# Offline benchmark (14 scenarios × 3 modes)
py -3.13 benchmarks/vision_eval.py
```

Note: `tests.test_ultron_confirm_browser` and `tests.test_phase6b_remediation` exercise `core.confirm`, which currently writes to the global `AuditLog` singleton unless redirected by a wrapper harness. Running via a temp-audit wrapper keeps production `memory/ultron_audit.db` untouched.
