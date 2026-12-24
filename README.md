# VISION — Unified AI Desktop Assistant (JARVIS Mark LVII)

**VISION** is a unified Windows desktop AI assistant that brings **JARVIS** (natural voice/text conversation and fast deterministic commands) and **ULTRON** (bounded, safety-gated, multi-step desktop & browser computer use) together inside a single native PyQt6 application.

> **Safety default:** ULTRON restricted mode ships **disabled by default** (`ultron_enabled = False`) and physical hardware safety validation remains pending (`manual_hardware_verified = False`). Unrestricted autonomy is not enabled.

---

## Screenshots

Real rendered captures from the native PyQt6 application (isolated temporary config/audit/usage databases; zero personal credentials):

| JARVIS Mode (Default HUD) | ULTRON Mode (Executing) |
|---|---|
| ![JARVIS Mode](VISION_UI_FINAL_SCREENSHOTS/01_jarvis_mode.png) | ![ULTRON Executing](VISION_UI_FINAL_SCREENSHOTS/04_ultron_mode_executing.png) |

| Active Task Pill in JARVIS Mode (1160×720) | Active Task Pill in JARVIS Mode (1440×900) |
|---|---|
| ![JARVIS Active Pill 1160](VISION_UI_FINAL_SCREENSHOTS/05_jarvis_mode_with_active_pill.png) | ![JARVIS Active Pill 1440](VISION_UI_FINAL_SCREENSHOTS/06_jarvis_active_pill_1440x900.png) |

---

## Architecture Overview

VISION is **one unified application** with two operating modes sharing one safety, confirmation, cancellation, perception, routing, and audit foundation:

```text
+-----------------------------------------------------------------------+
|                       Native PyQt6 Window (ui.py)                     |
|   Top SystemPulseBar  |  NavRail (JARVIS / ULTRON)  |  Mode Chip      |
|   JARVIS HUD & Voice  |  ULTRON Workspace & Stepper |  Active STOP    |
+-----------------------------------------------------------------------+
                                   |
          +------------------------+------------------------+
          |                                                 |
   +--------------+                                 +---------------+
   |  JARVIS Mode |                                 |  ULTRON Mode  |
   |  Gemini Live |                                 | ExecutionEng. |
   |  Text / HUD  |                                 | GoalTracker   |
   |  20+ Actions |                                 | DSL Streaming |
   +--------------+                                 +---------------+
          |                                                 |
          +------------------------+------------------------+
                                   |
        +------------------------------------------------------+
        |           Shared Infrastructure & Safety Layer         |
        |  ModelRouter & Usage Budgets  |  DPAPI Config Mgr    |
        |  Fastpath (0 LLM)             |  StopController      |
        |  Perception (UIA + Win OCR)   |  core.confirm (FIFO) |
        |  BrowserAdapter (Playwright)  |  Safety Classifier   |
        |  Input Arbitrator             |  Redacted AuditLog   |
        +------------------------------------------------------+
```

- **JARVIS Mode:** Everyday voice & text assistant powered by Gemini Live (or configured provider pipeline), fast deterministic desktop actions, contextual screen understanding, conversation memory, and instant voice/text interruption.
- **ULTRON Mode (Restricted):** Multi-step computer-use mode featuring:
  - Explicit multi-clause goal decomposition & required-outcome tracking (`core/ultron/goal.py`) — never promotes incomplete tasks to `success` on a single-step pixel change or premature model `done`.
  - Streaming typed DSL (`core/ultron/dsl.py`) including desktop verbs (`open`, `click`, `point`, `type`, `press`, `scroll`, `wait`, `say`, `done`) and safe browser DOM verbs (`browser_click`, `browser_fill`, `browser_read`).
  - Snapshot-based perception (`core/ultron/perception.py`) using Windows UI Automation, resident `Windows.Media.Ocr`, and validated Set-of-Marks visual fallback (`core/ultron/vision_fallback.py`).
  - Unified safe browser DOM adapter (`core/ultron/browser_adapter.py`) delegating through `actions/browser_control.py` with password/OTP refusal, URL scheme validation, and SPA element-fingerprint revalidation.
  - Real streaming cancellation verified against a local TCP HTTP SSE server (`127.0.0.1:0`).
  - Strict per-mode credential isolation (`ultron_gemini_api_key`) and independent per-mode usage budgets (`core/ultron/usage.py`).

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for full details.

---

## System Requirements

- **OS:** Windows 11 (Windows UI Automation, DPAPI secret storage, and `Windows.Media.Ocr` target Windows).
- **Python:** Python `3.13` (`py -3.13`).
- **Tested reference hardware:** Intel Core i5-13420H, 16 GB RAM, NVIDIA RTX 2050 (4 GB VRAM).
  - Designed realistically for 4 GB VRAM laptops: cloud `FAST` / `SMART` routing is preferred; concurrent heavy local VLMs are not loaded by default.
- **Optional:** Playwright + Chromium (for DOM browser automation), Ollama (for optional local text models).

---

## Quick Start

```powershell
# 1. Clone the repository
git clone https://github.com/akhiljojo00-blip/JARVIS-Mark-LVII.git
cd JARVIS-Mark-LVII

# 2. Install dependencies with Python 3.13
py -3.13 -m pip install -r requirements.txt

# 3. Launch VISION
py -3.13 main.py
```

On first launch, VISION opens its setup screen where you enter your API key (stored encrypted with Windows DPAPI in `config/api_keys.json`, which is git-ignored). See [docs/INSTALLATION.md](docs/INSTALLATION.md) and [docs/PROVIDER_CONFIGURATION.md](docs/PROVIDER_CONFIGURATION.md).

### Enabling ULTRON Restricted Mode

ULTRON starts disabled (`ultron_enabled = False`). To enable restricted mode:
1. Click the **`JARVIS`** mode chip in the top header (or open the **ULTRON** tab in the left rail).
2. Click **Enable restricted mode**, read the physical validation notice, and click **Confirm enable**.
3. To disable immediately at any time, click **Disable ULTRON** or press **STOP**.

### Emergency Stop Controls

- **HUD:** Click the red **`STOP`** button (visible in ULTRON mode and on the floating active-task pill in JARVIS mode).
- **Voice / Text:** Say or type `"stop"`, `"stop now"`, `"halt"`, `"cancel task"`, `"emergency stop"`, `"vision stop"`, or `"ultron stop"` while a task is active.
- **Global shortcuts (code implemented; physical validation pending):** Double-`Esc`, `Ctrl+Alt+G`, or mouse takeover (>40 px).

---

## Supported Providers

| Provider | Adapter | Notes |
|---|---|---|
| Google Gemini | Native Live + REST + OpenAI-compat | Primary JARVIS voice & optional separate `ultron_gemini_api_key` |
| xAI | `providers/llm_openai.py` | Adapter implemented; requires user API key |
| OpenRouter | `providers/llm_openai.py` | Adapter implemented; requires user API key |
| NVIDIA NIM | `providers/llm_openai.py` | Adapter implemented; requires user API key |
| Hugging Face | `providers/llm_openai.py` | Adapter implemented; requires user API key |
| Ollama (local) | `providers/llm_openai.py` | Optional local OpenAI-compat endpoint |

See [docs/PROVIDER_CONFIGURATION.md](docs/PROVIDER_CONFIGURATION.md) for credential isolation and per-mode budget controls.

---

## Safety & Security Highlights

- **ULTRON disabled by default** (`ultron_enabled = False`, `manual_hardware_verified = False`).
- **Strict credential isolation:** ULTRON does not silently fall back to the JARVIS Gemini key or Live quota pool unless the user explicitly enables it.
- **DPAPI-protected secrets:** Fails closed on encryption errors (refuses plaintext fallback).
- **Protected-field refusal:** OS-flagged protected fields, HTML `input[type=password]`, OTPs, and sensitive labels are masked from prompts and blocked from typing/reading.
- **Firm confirmation:** Sensitive/destructive/outbound actions require explicit HUD button confirmation (voice approval rejected for `firm` tier).
- **Prompt-injection isolation:** Screen, OCR, and browser text are redacted and wrapped inside `<<<UNTRUSTED ...>>>` markers.
- **Redacted SQLite WAL audit log:** Records actions, risk levels, outcomes, and latencies with secret scrubbing (`memory/ultron_audit.db`, git-ignored).
- **AirControl frozen:** Optional experimental hand-gesture module (`core/gesture_controller.py`) remains disabled by default and excluded from mandatory release paths.

See [docs/SECURITY.md](docs/SECURITY.md).

---

## Testing

```powershell
# Core isolated regression suite (133 tests including goal completion, browser adapter,
# credential isolation, Phase 2-6C, and real local TCP SSE cancellation)
py -3.13 -m unittest tests.test_goal_completion_and_browser_adapter tests.test_credential_isolation_and_budget tests.test_ultron_dsl tests.test_ultron_loop tests.test_ultron_safety tests.test_ultron_stop tests.test_ultron_verify tests.test_ultron_fastpath tests.test_ultron_router tests.test_ultron_audit tests.test_ultron_perception tests.test_ultron_vision_fallback tests.test_ultron_confirm_browser tests.test_phase2_foundation tests.test_phase6b_remediation tests.test_phase6c_integration

# Provider catalog & UI panel tests (100 tests)
py -3.13 -m providers._tests

# Application security tests (52 tests)
py -3.13 -m unittest tests.test_security

# Offline benchmark harness (zero paid cloud calls)
py -3.13 benchmarks/vision_eval.py
```

See [docs/TESTING.md](docs/TESTING.md) for isolation rules and the distinction between automated, local integration, live-provider, and physical-hardware verification.

---

## Current Limitations

- **Physical hardware STOP validation pending** (`manual_hardware_verified = False`).
- **Live external non-Gemini providers** (xAI, OpenRouter, NVIDIA NIM, Hugging Face) are implemented and unit-tested, but live cloud testing requires user-supplied credentials.
- **Snapshot-based perception**, not continuous DXGI live video streaming.
- **Set-of-Marks** boxes are generated internally for model fallback clicking; no Nūs-style interactive transparent user-coaching overlay is implemented.
- **AirControl** remains frozen and disabled by default.

See [docs/KNOWN_LIMITATIONS.md](docs/KNOWN_LIMITATIONS.md).

---

## Documentation Index

- [Architecture](docs/ARCHITECTURE.md)
- [Security](docs/SECURITY.md)
- [Installation](docs/INSTALLATION.md)
- [Provider Configuration](docs/PROVIDER_CONFIGURATION.md)
- [Testing](docs/TESTING.md)
- [Known Limitations](docs/KNOWN_LIMITATIONS.md)
- [Changelog](CHANGELOG.md)

---

## License & Attribution

VISION is a clean-room architectural adaptation inspired by:

- **Mark LVII** ([FatihMakes/Mark-LVII](https://github.com/FatihMakes/Mark-LVII)) — **CC BY-NC 4.0** (non-commercial license preserved in [LICENSE](LICENSE)).
- **OpenUltron** ([codeWithNitish01/OpenUltron](https://github.com/codeWithNitish01/OpenUltron)) — **Apache License 2.0** (clean-room inspiration for fastpaths, typed streaming DSL, routing, and dual-mode UI patterns; no source code copied).
- **Nūs Companion** ([potlakai/nus-companion](https://github.com/potlakai/nus-companion)) — **Apache License 2.0** (clean-room inspiration for snapshot/OCR coordination, consent gating, and protected-field refusal).
- **Skydive** ([OpenAI](https://openai.com/index/meet-skydive/)) — conceptual inspiration for streaming dispatch and interruption (not continuous live video parity).

**Commercial-use notice:** Because VISION derives from Mark LVII under **CC BY-NC 4.0**, **VISION does NOT carry unrestricted commercial-use rights**.
