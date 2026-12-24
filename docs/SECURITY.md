# VISION Security Model

## Default Safety Posture

- `ultron_enabled = False` by default — Mode 2 will not initialize or execute until the user explicitly confirms enabling restricted mode.
- `manual_hardware_verified = False` — physical hardware safety checks remain pending and cannot be auto-promoted by automated tests.
- AirControl (`core/gesture_controller.py`) is frozen, disabled by default, and unimported by `core/ultron/`.

## Credential Isolation & Storage

- **Windows DPAPI encryption:** `memory/config_manager.py` protects API keys under user-scope DPAPI and fails closed on encryption failure (no plaintext fallback).
  - *Threat-model note:* User-scope DPAPI protects at rest against other Windows accounts and casual file copying; it does not defend against malware running under the same Windows user session.
- **Mode separation:** `gemini_api_key` (JARVIS) and `ultron_gemini_api_key` (ULTRON) are stored and resolved independently.
  - Default `ultron_fallback_policy`: `allow_jarvis_key=False`, `allow_live_tail=False`, `allowed_providers=[]`.
  - A separate **Google Cloud project** is required for independent quota isolation (two keys in one project share project quota).
- **Git exclusion:** `config/api_keys.json`, `.env`, OAuth tokens, TLS certs, WhatsApp sessions, and `memory/*.db` are ignored via `.gitignore`.

## Secret Redaction

`core/ultron/safety.py:redact()` scrubs:
- API keys (`AIza...`, `sk-...`, `rk-...`, `nvapi-...`, `ghp_...`, `AKIA...`, etc.)
- Bearer tokens, JWTs, PEM blocks, labeled secrets (`password=...`, `api_key=...`)
- OTP / verification / MFA codes
- Luhn-validated payment card numbers
- Exact values of secret-looking environment variables

All screen, OCR, and browser context is redacted and wrapped in `<<<UNTRUSTED source=...>>>` markers before being sent to any planner model.

## Protected & Password Fields

- OS-flagged protected fields (`el.protected=True`) are masked as `[PROTECTED]` in planner prompts and unconditionally blocked for typing/reading.
- HTML `input[type=password]` and sensitive `autocomplete` values (`current-password`, `new-password`, `one-time-code`, `cc-number`, `cc-csc`, `cc-exp`) are masked and refused in both `core/ultron/browser_adapter.py` and `actions/browser_control.py`.

## Confirmation & Consent (`core/confirm.py`)

- `standard` tier: destructive/outbound/risky actions park in a FIFO confirmation queue (never dropped).
- `firm` tier: requires **explicit HUD button click** (`source="ui"`). Voice confirmation is rejected.
- **Target binding:** SHA-256 `target_hash` + `revalidate` callback verify foreground window / URL / SPA element fingerprint before executing post-approval.

## Cross-Verb Non-Bypass & Prompt Injection

- Blocked targets persist in `ExecutionEngine._blocked_keys` across normalized verb-independent identities (`eid`, `tgt`, `pos`, `bsel`, `btgt`) so switching `click` ↔ `point` ↔ `type` ↔ `browser_click` cannot bypass a block.
- Untrusted text can only raise risk classification, never lower it.

## Emergency Stop

- Unified `StopController` with ref-counted watcher (`acquire_watcher()` / `release_watcher()`).
- Converges HUD `STOP`, deterministic voice/text stop (`_maybe_voice_stop`), double-`Esc`, `Ctrl+Alt+G`, mouse takeover, redirect, and shutdown.
- Cancelled tasks cannot later report `STATUS_SUCCESS`.

## Auditing (`core/ultron/audit.py`)

- Redacted SQLite WAL audit log (`max_rows=5,000` retention).
- Logs action verb, safety level, confirmation tier/outcome, target summary, final outcome, and latency.
- *Testing note:* Unit tests that touch `core.confirm` directly must redirect to a temporary `AuditLog` to avoid writing synthetic `confirm:*` rows to production `memory/ultron_audit.db`.
