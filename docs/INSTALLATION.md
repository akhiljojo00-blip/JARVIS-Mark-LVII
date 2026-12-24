# Installation Guide

## Prerequisites

- **Windows 11** (64-bit)
- **Python 3.13** installed and available via `py -3.13`
- Microphone and speakers (for JARVIS voice mode)
- Internet access for cloud providers (or local Ollama for optional local text models)

## Setup Steps

```powershell
# Clone repository
git clone https://github.com/akhiljojo00-blip/JARVIS-Mark-LVII.git
cd JARVIS-Mark-LVII

# Verify Python 3.13
py -3.13 --version

# Install dependencies
py -3.13 -m pip install -r requirements.txt
```

### Optional Browser Automation (Playwright)

```powershell
py -3.13 -m pip install playwright
py -3.13 -m playwright install chromium
```

### Launch

```powershell
py -3.13 main.py
```

On first run, VISION displays the setup screen to configure your Gemini API key and operating system. Settings are saved to `config/api_keys.json` (DPAPI-encrypted on Windows, git-ignored).

## Troubleshooting

- **Wrong Python version:** Always use `py -3.13`, not bare `python` if multiple Python versions are installed.
- **ULTRON disabled error:** By design, `ultron_enabled` defaults to `False`. Enable restricted mode from the header chip or **ULTRON** workspace.
- **PyNVML deprecation warning:** `pynvml` emits a harmless `FutureWarning` suggesting `nvidia-ml-py`. GPU telemetry falls back gracefully to `N/A` if unavailable.
- **Missing API key:** Enter a key in the **Models** panel (`ProvidersOverlay`). Check [PROVIDER_CONFIGURATION.md](PROVIDER_CONFIGURATION.md).
