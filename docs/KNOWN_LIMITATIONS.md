# Known Limitations

1. **Physical hardware validation pending (`manual_hardware_verified = False`):**
   Real physical double-`Esc`, `Ctrl+Alt+G`, mouse takeover (>40 px), live voice `"stop"`, live `[FIRM]` banner interaction, live Playwright browser account checks, and UAC boundary checks have not yet been executed by the user on physical hardware.
2. **External non-Gemini providers unverified live:**
   `xAI`, `OpenRouter`, `NVIDIA NIM`, and `Hugging Face` adapters are implemented and unit-tested, but live external API calls remain blocked by missing credentials in the default environment.
3. **Separate ULTRON Gemini key not yet provisioned:**
   `ultron_gemini_api_key` is optional and unset by default; live ULTRON cloud calls remain blocked until configured (recommended: separate Google Cloud project).
4. **Live external SSE cancellation unverified:**
   Real socket/task cancellation is verified against a local `127.0.0.1:0` TCP HTTP SSE server (`3.698 ms` cleanup at `79a77bd` / `3.815 ms` latest re-run), not yet against live external cloud provider TLS/CDN endpoints.
5. **Snapshot-based perception (not continuous live video):**
   VISION uses snapshot + speculative `kick()` perception (UIA + Windows OCR + Set-of-Marks), not continuous DXGI live video streaming.
6. **No interactive user-coaching overlay:**
   Set-of-Marks boxes are computed internally for model fallback clicking, not projected as a transparent always-on-top Nūs-style guide overlay for the human user.
7. **Local offline speech stack unconfigured:**
   Voice relies on Gemini Live by default; local Whisper/Piper backends are optional and not preinstalled.
8. **AirControl frozen:**
   Optional experimental hand-gesture control (`core/gesture_controller.py`) remains disabled by default and excluded from mandatory release gates.
9. **Commercial-use restriction:**
   Upstream Mark LVII carries **CC BY-NC 4.0**. VISION does not grant unrestricted commercial-use rights.
10. **Hardware constraints (4 GB VRAM / 16 GB RAM):**
    Concurrent local VLM + planning models are impractical on the reference laptop.
