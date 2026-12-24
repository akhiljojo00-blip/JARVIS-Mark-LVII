# Provider Configuration & Credential Isolation

## Supported Providers

VISION supports a hybrid local/cloud catalog through `core/gemini.py` and `providers/llm_openai.py`:

- **Google Gemini** — native Gemini Live (JARVIS voice) + streaming REST + optional OpenAI-compat endpoint.
- **xAI** — OpenAI-compatible adapter (`openai_compat@xai`).
- **OpenRouter** — OpenAI-compatible adapter (`openai_compat@openrouter`).
- **NVIDIA NIM** — OpenAI-compatible adapter (`openai_compat@nvidia`).
- **Hugging Face** — OpenAI-compatible adapter (`openai_compat@huggingface`).
- **Ollama (local)** — optional local OpenAI-compatible server for small text models.

> **Hardware guidance (4 GB VRAM / 16 GB RAM):** Concurrent multimodal vision + planning local models will thrash CPU/RAM. Prefer cloud `FAST` / `SMART` routing; keep local Ollama limited to single small text models (1.5B–3B quantized) if used.

## Mode-Specific Credential Isolation

- **JARVIS key:** `gemini_api_key` (DPAPI-encrypted in `config/api_keys.json`).
- **ULTRON key:** `ultron_gemini_api_key` (DPAPI-encrypted, independent).
- **Default fallback policy (`ultron_fallback_policy`):**
  - `allow_jarvis_key: false`
  - `allow_live_tail: false`
  - `allowed_providers: []`
- **Google Cloud quota note:** Two API keys created in the **same** Google Cloud project share that project's quota. For true quota separation, generate `ultron_gemini_api_key` in a **separate Google Cloud project**.

## Independent Per-Mode Budgets (`core/ultron/usage.py`)

Configured under `usage_budgets` in `config/api_keys.json`:
- Tracks request count, reported token counts (never fabricated when endpoints omit usage), and estimated cost per mode (`jarvis` vs `ultron`).
- Enforces `max_requests_per_day`, `max_tokens_per_day`, and `max_estimated_cost_usd_per_day` independently for each mode.

## Never Commit Secrets

Never add `config/api_keys.json`, `.env`, OAuth token JSONs, or personal databases to Git. All are excluded via `.gitignore`.
