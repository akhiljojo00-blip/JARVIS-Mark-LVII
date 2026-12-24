# VISION — Final Known Limitations

1. **Physical hardware validation pending (`manual_hardware_verified = False`):**
   Complete the 11-step manual runbook (`PHASE6C_MANUAL_VALIDATION_CHECKLIST.md`) covering physical double-`Esc`, `Ctrl+Alt+G`, mouse takeover, live voice `"stop"`, live `[FIRM]` HUD button click & voice rejection, live Playwright password/redirect/SPA swap checks, UAC boundary, and clean shutdown.
2. **External cloud provider credentials:**
   Only `gemini_api_key` is currently configured on disk. `ultron_gemini_api_key` (recommended separate GCP project) and optional keys for `xAI`, `OpenRouter`, `NVIDIA NIM`, and `Hugging Face` are unset — live testing against those endpoints is **BLOCKED BY MISSING CREDENTIALS**.
3. **Live external SSE cancellation:**
   Verified on real local `127.0.0.1:0` TCP HTTP SSE (`3.698 ms` cleanup at `79a77bd` / `3.137 ms` latest re-run), not yet verified against external cloud TLS/CDN endpoints.
4. **Legacy action wrapping:**
   `actions/browser_control.py` and `actions/computer_control.py` integrate full `safety` + `confirm` + `audit` + `stop`. Older standalone helpers (`open_app.py`, `desktop.py`, `computer_settings.py`, `file_controller.py`) retain targeted safety/confirm/trash guards (`file_controller.py` disables permanent delete) without unified `audit` / `input_arbitrator` wrapping on every helper.
5. **Snapshot-based perception:**
   VISION uses event/snapshot-based UIA + Windows OCR + Set-of-Marks with speculative `kick()`, not continuous DXGI live desktop video streaming.
6. **No interactive user-coaching overlay:**
   Set-of-Marks annotations are internal for model fallback clicking, not projected as a transparent always-on-top Nūs-style guide overlay for the user.
7. **Local offline speech stack unconfigured:**
   Voice uses Gemini Live by default; local Whisper/Piper are optional and not preinstalled.
8. **AirControl frozen:**
   Optional experimental hand-gesture control (`core/gesture_controller.py`) remains frozen and disabled by default.
9. **Supply-chain advisory scan:**
   Automated PyPI advisory collection (`uv` / authenticated `gh`) was not run; `requirements.txt` contains unpinned/range dependencies.
10. **Non-commercial license:**
    Upstream Mark LVII carries **CC BY-NC 4.0**. VISION does not have unrestricted commercial-use rights.
11. **Hardware constraints:**
    Intel i5-13420H / 16 GB RAM / RTX 2050 (4 GB VRAM) cannot practically host concurrent local VLM + planning models alongside desktop/OCR workloads.
