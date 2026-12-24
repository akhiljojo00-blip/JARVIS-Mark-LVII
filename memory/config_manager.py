import functools
import json
import os
import platform
import sys
import threading
import time
from pathlib import Path

def get_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent

BASE_DIR    = get_base_dir()
CONFIG_DIR  = BASE_DIR / "config"
CONFIG_FILE = CONFIG_DIR / "api_keys.json"
BACKUP_FILE = CONFIG_DIR / "api_keys.json.bak"

_IS_WINDOWS = platform.system() == "Windows"
_DPAPI_ENTROPY = b"JARVIS_DPAPI_CREDENTIALS_V1"

if _IS_WINDOWS:
    import ctypes
    import ctypes.wintypes

    class _DATA_BLOB(ctypes.Structure):
        _fields_ = [
            ("cbData", ctypes.wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_char)),
        ]


def _dpapi_protect(secret: str) -> str:
    """Encrypt a secret string with Windows DPAPI (user scope). Never logs secret.

    LIMITATION NOTE:
    DPAPI user-scope encryption (CryptProtectData without CRYPTPROTECT_LOCAL_MACHINE)
    protects credentials at rest against offline disk access, physical theft, and
    unauthorized users on the same machine. However, DPAPI DOES NOT protect against
    malware or unprivileged processes executing under the SAME Windows user account,
    as any process running under this account can invoke CryptUnprotectData.
    """
    if not _IS_WINDOWS or not secret or not isinstance(secret, str):
        return secret
    if secret.startswith("DPAPI:"):
        return secret
    try:
        import base64
        data_bytes = secret.encode("utf-8")
        p_data = ctypes.create_string_buffer(data_bytes)
        blob_in = _DATA_BLOB(len(data_bytes), ctypes.cast(p_data, ctypes.POINTER(ctypes.c_char)))
        p_ent = ctypes.create_string_buffer(_DPAPI_ENTROPY)
        blob_ent = _DATA_BLOB(len(_DPAPI_ENTROPY), ctypes.cast(p_ent, ctypes.POINTER(ctypes.c_char)))
        blob_out = _DATA_BLOB()

        # CRYPTPROTECT_UI_FORBIDDEN = 0x01 (silent user-only encryption)
        ret = ctypes.windll.crypt32.CryptProtectData(
            ctypes.byref(blob_in),
            "JARVIS_CREDENTIAL",
            ctypes.byref(blob_ent),
            None,
            None,
            0x01,
            ctypes.byref(blob_out),
        )
        if not ret:
            # SECURITY REQUIREMENT: Never silently downgrade to plaintext storage after DPAPI failure.
            raise RuntimeError("CryptProtectData failed to encrypt credential with DPAPI.")
        try:
            raw = ctypes.string_at(blob_out.pbData, blob_out.cbData)
            return "DPAPI:" + base64.b64encode(raw).decode("ascii")
        finally:
            ctypes.windll.kernel32.LocalFree(blob_out.pbData)
    except Exception as e:
        # Never log or expose secret content. Refuse to silently write plaintext credentials.
        print(f"[Config] Warning: DPAPI encryption error ({type(e).__name__}) — refusing plaintext fallback")
        raise RuntimeError(f"DPAPI protection failed: {type(e).__name__}") from e


def _dpapi_unprotect(val: str, preserve_on_failure: bool = False) -> str:
    """Decrypt a DPAPI-protected string. If plaintext, returns as-is. Never logs secret.
    If preserve_on_failure is True and decryption fails, retains original DPAPI ciphertext
    to prevent setting updates from overwriting/destroying un-decryptable credentials.
    """
    if not isinstance(val, str) or not val.startswith("DPAPI:"):
        return val
    if not _IS_WINDOWS:
        return val
    try:
        import base64
        enc_b64 = val[6:]
        encrypted_bytes = base64.b64decode(enc_b64)
        p_data = ctypes.create_string_buffer(encrypted_bytes)
        blob_in = _DATA_BLOB(len(encrypted_bytes), ctypes.cast(p_data, ctypes.POINTER(ctypes.c_char)))
        p_ent = ctypes.create_string_buffer(_DPAPI_ENTROPY)
        blob_ent = _DATA_BLOB(len(_DPAPI_ENTROPY), ctypes.cast(p_ent, ctypes.POINTER(ctypes.c_char)))
        blob_out = _DATA_BLOB()

        ret = ctypes.windll.crypt32.CryptUnprotectData(
            ctypes.byref(blob_in),
            None,
            ctypes.byref(blob_ent),
            None,
            None,
            0x01,
            ctypes.byref(blob_out),
        )
        if not ret:
            print("[Config] Warning: DPAPI decryption refused (user/machine mismatch).")
            return val if preserve_on_failure else ""
        try:
            raw = ctypes.string_at(blob_out.pbData, blob_out.cbData)
            return raw.decode("utf-8")
        finally:
            ctypes.windll.kernel32.LocalFree(blob_out.pbData)
    except Exception as e:
        print(f"[Config] Warning: Failed to decrypt DPAPI credential ({type(e).__name__}).")
        return val if preserve_on_failure else ""


def _is_credential_key(key: str) -> bool:
    low = str(key).lower().replace("-", "_")
    # Never treat hotkeys or button bindings as secret credentials
    if low == "hotkey" or low.endswith("_hotkey"):
        return False
    return (
        low == "gemini_api_key"
        or low.endswith("_api_key")
        or low.endswith("_key")
        or low.endswith("_token")
        or low.endswith("_secret")
        or low.endswith("_password")
        or low in ("api_key", "apikey", "password", "token", "secret", "auth_token")
    )


def _encrypt_item(val):
    if isinstance(val, dict):
        return _encrypt_credentials_in_dict(val)
    elif isinstance(val, list):
        return [_encrypt_item(x) for x in val]
    return val


def _encrypt_credentials_in_dict(data: dict) -> dict:
    """Recursively protect credential fields using DPAPI."""
    result = {}
    for k, v in data.items():
        if isinstance(v, dict):
            result[k] = _encrypt_credentials_in_dict(v)
        elif isinstance(v, list):
            result[k] = [_encrypt_item(x) for x in v]
        elif isinstance(v, str) and _is_credential_key(k) and v:
            result[k] = _dpapi_protect(v)
        else:
            result[k] = v
    return result


def _decrypt_item(val, preserve_on_failure: bool = False):
    if isinstance(val, dict):
        return _decrypt_credentials_in_dict(val, preserve_on_failure=preserve_on_failure)
    elif isinstance(val, list):
        return [_decrypt_item(x, preserve_on_failure=preserve_on_failure) for x in val]
    return val


def _decrypt_credentials_in_dict(data: dict, preserve_on_failure: bool = False) -> dict:
    """Recursively unprotect DPAPI-encrypted credential fields."""
    result = {}
    for k, v in data.items():
        if isinstance(v, dict):
            result[k] = _decrypt_credentials_in_dict(v, preserve_on_failure=preserve_on_failure)
        elif isinstance(v, list):
            result[k] = [_decrypt_item(x, preserve_on_failure=preserve_on_failure) for x in v]
        elif isinstance(v, str) and v.startswith("DPAPI:"):
            result[k] = _dpapi_unprotect(v, preserve_on_failure=preserve_on_failure)
        else:
            result[k] = v
    return result


def _has_plaintext_credentials(data) -> bool:
    """Check if any credential in nested dicts/lists is unencrypted."""
    if isinstance(data, dict):
        for k, v in data.items():
            if _is_credential_key(k) and isinstance(v, str) and v and not v.startswith("DPAPI:"):
                return True
            if _has_plaintext_credentials(v):
                return True
    elif isinstance(data, list):
        for item in data:
            if _has_plaintext_credentials(item):
                return True
    return False


def _sanitize_backup_credentials() -> None:
    """Ensure BACKUP_FILE has no plaintext credentials, encrypting them in place if found."""
    if not BACKUP_FILE.exists() or not _IS_WINDOWS:
        return
    try:
        raw_text = BACKUP_FILE.read_text(encoding="utf-8")
        data = json.loads(raw_text)
        if not isinstance(data, dict):
            return
        if _has_plaintext_credentials(data):
            enc_data = _encrypt_credentials_in_dict(data)
            unique_suffix = f"{os.getpid()}_{threading.get_ident()}_{time.perf_counter_ns()}"
            tmp_bak = BACKUP_FILE.with_name(f"{BACKUP_FILE.name}.{unique_suffix}.tmp")
            tmp_bak.write_text(json.dumps(enc_data, indent=4), encoding="utf-8")
            os.replace(tmp_bak, BACKUP_FILE)
            print("[Config] Secured existing backup file: all credentials encrypted with DPAPI.")
    except Exception as e:
        print(f"[Config] Warning: Could not sanitize backup credentials: {type(e).__name__}")


def _ensure_backup_exists() -> None:
    """Preserve existing configuration as backup before any change, ensuring secrets are ALWAYS encrypted."""
    try:
        if CONFIG_FILE.exists():
            if not BACKUP_FILE.exists():
                raw_text = CONFIG_FILE.read_text(encoding="utf-8")
                raw_data = json.loads(raw_text)
                if isinstance(raw_data, dict):
                    enc_data = _encrypt_credentials_in_dict(raw_data)
                    unique_suffix = f"{os.getpid()}_{threading.get_ident()}_{time.perf_counter_ns()}"
                    tmp_bak = BACKUP_FILE.with_name(f"{BACKUP_FILE.name}.{unique_suffix}.tmp")
                    tmp_bak.write_text(json.dumps(enc_data, indent=4), encoding="utf-8")
                    os.replace(tmp_bak, BACKUP_FILE)
                    print("[Config] Preserved encrypted configuration backup at config/api_keys.json.bak")
            else:
                _sanitize_backup_credentials()
    except Exception as e:
        print(f"[Config] Warning: Could not create config backup: {type(e).__name__}")


def ensure_config_dir() -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)

def config_exists() -> bool:
    return CONFIG_FILE.exists()


# ── Reading and writing the file ─────────────────────────────────────────────
# Many threads use this file at once: the interface, the conversation loop,
# plugins polling a server, background tasks. Every setter read the file,
# changed one key and rewrote it IN PLACE, which failed two ways:
#
#   * a reader that arrived mid-write saw half a file, parsed nothing, and
#     treated every setting as unset — wake word off, no key, Gemini mode;
#   * a SETTER that arrived mid-write did the same, then wrote its one key into
#     an otherwise empty dict — erasing every other setting for good.
#
# Writes now go to a temporary file that replaces the real one in a single step,
# so a reader sees the old file or the new one and never half of either, and
# setters in this process take turns.
_lock = threading.RLock()


def _locked(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _lock:
            return fn(*args, **kwargs)
    return wrapper


def _write_config(data: dict) -> None:
    with _lock:
        ensure_config_dir()
        _ensure_backup_exists()
        disk_data = _encrypt_credentials_in_dict(data)
        tmp = CONFIG_FILE.with_name(CONFIG_FILE.name + ".tmp")
        tmp.write_text(json.dumps(disk_data, indent=4), encoding="utf-8")
        try:
            for attempt in range(20):
                try:
                    os.replace(tmp, CONFIG_FILE)
                    # Once new config is successfully written, refresh BACKUP_FILE with encrypted disk_data
                    try:
                        tmp_bak = BACKUP_FILE.with_name(BACKUP_FILE.name + ".tmp")
                        tmp_bak.write_text(json.dumps(disk_data, indent=4), encoding="utf-8")
                        os.replace(tmp_bak, BACKUP_FILE)
                    except Exception:
                        pass
                    return
                except PermissionError:
                    # Windows: an antivirus scan or a reader can hold the file for a
                    # moment. Worth a short wait, never a lost setting.
                    if attempt == 19:
                        raise
                    time.sleep(0.05)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except Exception:
                    pass
                pass


def _read_for_write() -> dict:
    """The current settings, for a setter to change one of them.

    A file that exists but cannot be parsed as JSON is set aside as
    api_keys.json.broken-<time> rather than silently replaced, and attempts
    recovery from BACKUP_FILE first to preserve user credentials."""
    if not CONFIG_FILE.exists():
        return {}
    last_err = None
    # 20 attempts for transient file lock / sharing violation on Windows
    for _ in range(20):
        try:
            raw_text = CONFIG_FILE.read_text(encoding="utf-8")
            data = json.loads(raw_text)
            if isinstance(data, dict):
                # Preserving ciphertext on decryption failure ensures setting changes
                # never overwrite un-decryptable keys with empty strings.
                return _decrypt_credentials_in_dict(data, preserve_on_failure=True)
            return {}
        except ValueError as e:
            # Corrupted JSON inside file
            last_err = e
            break
        except OSError as e:
            # Transient OS lock or permission error — retry
            last_err = e
            time.sleep(0.05)

    if isinstance(last_err, ValueError):
        # Corrupted JSON: Attempt recovery from BACKUP_FILE first
        if BACKUP_FILE.exists():
            try:
                bak_text = BACKUP_FILE.read_text(encoding="utf-8")
                bak_data = json.loads(bak_text)
                if isinstance(bak_data, dict):
                    print(f"[Config] Corrupted config recovered from encrypted {BACKUP_FILE.name}")
                    return _decrypt_credentials_in_dict(bak_data, preserve_on_failure=True)
            except Exception:
                pass
        backup = CONFIG_FILE.with_name(f"{CONFIG_FILE.name}.broken-{int(time.time())}")
        try:
            os.replace(CONFIG_FILE, backup)
            print(f"[Config] api_keys.json could not be read ({type(last_err).__name__}) - kept as {backup.name}")
        except Exception:
            pass
    elif isinstance(last_err, OSError):
        # Transient lock failure — NEVER replace with .broken or wipe out settings
        print(f"[Config] Warning: transient file lock on api_keys.json ({type(last_err).__name__}); attempting recovery from backup")
        if BACKUP_FILE.exists():
            try:
                bak_text = BACKUP_FILE.read_text(encoding="utf-8")
                bak_data = json.loads(bak_text)
                if isinstance(bak_data, dict):
                    return _decrypt_credentials_in_dict(bak_data, preserve_on_failure=True)
            except Exception:
                pass

    return {}

@_locked
def save_api_keys(gemini_api_key: str) -> None:
    ensure_config_dir()

    data = _read_for_write()

    data["gemini_api_key"] = gemini_api_key.strip()
    if data["gemini_api_key"]:
        data.pop("local_only", None)     # a key given is a choice to use Gemini again
    _write_config(data)

def load_api_keys() -> dict:
    if not CONFIG_FILE.exists():
        if BACKUP_FILE.exists():
            try:
                bak_text = BACKUP_FILE.read_text(encoding="utf-8")
                bak_data = json.loads(bak_text)
                if isinstance(bak_data, dict):
                    return _decrypt_credentials_in_dict(bak_data, preserve_on_failure=False)
            except Exception:
                pass
        return {}
    for attempt in range(20):
        try:
            raw_text = CONFIG_FILE.read_text(encoding="utf-8")
            data = json.loads(raw_text)
            if isinstance(data, dict):
                return _decrypt_credentials_in_dict(data, preserve_on_failure=False)
            return {}
        except ValueError as e:
            # Corrupted JSON: attempt recovery from encrypted BACKUP_FILE
            print(f"[Config] Warning: Corrupted api_keys.json detected ({type(e).__name__}); recovering from backup")
            if BACKUP_FILE.exists():
                try:
                    bak_text = BACKUP_FILE.read_text(encoding="utf-8")
                    bak_data = json.loads(bak_text)
                    if isinstance(bak_data, dict):
                        # Repair CONFIG_FILE atomically from valid encrypted BACKUP_FILE
                        try:
                            tmp = CONFIG_FILE.with_name(CONFIG_FILE.name + ".tmp")
                            tmp.write_text(bak_text, encoding="utf-8")
                            os.replace(tmp, CONFIG_FILE)
                            print("[Config] Repaired api_keys.json from encrypted backup.")
                        except Exception:
                            pass
                        return _decrypt_credentials_in_dict(bak_data, preserve_on_failure=False)
                except Exception:
                    pass
            break
        except OSError as e:
            # Transient OS lock or permission error
            if attempt == 19:
                print(f"[Config] Failed to load api_keys.json due to file lock: {type(e).__name__}")
                if BACKUP_FILE.exists():
                    try:
                        bak_text = BACKUP_FILE.read_text(encoding="utf-8")
                        bak_data = json.loads(bak_text)
                        if isinstance(bak_data, dict):
                            return _decrypt_credentials_in_dict(bak_data, preserve_on_failure=False)
                    except Exception:
                        pass
                return {}
            time.sleep(0.05)
    return {}

def is_credential_encrypted(key_name: str = "gemini_api_key", config_path: Path | None = None) -> bool:
    """Check if a specific credential is encrypted on disk via DPAPI."""
    target = config_path or CONFIG_FILE
    if not target.exists():
        return False
    try:
        raw_text = target.read_text(encoding="utf-8")
        data = json.loads(raw_text)
        val = data.get(key_name)
        return isinstance(val, str) and val.startswith("DPAPI:")
    except Exception:
        return False

@_locked
def migrate_credentials_to_dpapi() -> bool:
    """Safely migrate any plaintext credentials on disk to DPAPI. Backs up and sanitizes first."""
    if not _IS_WINDOWS or not CONFIG_FILE.exists():
        return False
    try:
        _ensure_backup_exists()
        _sanitize_backup_credentials()
        raw_text = CONFIG_FILE.read_text(encoding="utf-8")
        raw_data = json.loads(raw_text)
        if not isinstance(raw_data, dict):
            return False
        # Check if already fully encrypted
        if not _has_plaintext_credentials(raw_data):
            return True  # already migrated
        # Decrypt first (in case some were already encrypted and some plaintext)
        decrypted_data = _decrypt_credentials_in_dict(raw_data, preserve_on_failure=True)
        _write_config(decrypted_data)
        print("[Config] Successfully migrated credentials to DPAPI user-scoped encryption.")
        return True
    except Exception as e:
        print(f"[Config] Warning: Migration to DPAPI encountered error: {type(e).__name__}")
        return False

def get_gemini_key() -> str | None:
    return load_api_keys().get("gemini_api_key")

def is_configured() -> bool:
    key = get_gemini_key()
    return bool(key and len(key) > 15)


def get_assistant_name() -> str:
    """Return the configured assistant name, or 'JARVIS' if not set."""
    return load_api_keys().get("assistant_name", "JARVIS") or "JARVIS"


def get_user_name() -> str:
    """Return the configured user name for addressing."""
    return load_api_keys().get("user_name", "")


@_locked
def save_assistant_config(assistant_name: str, user_name: str) -> None:
    """Persist assistant name and user name to config."""
    ensure_config_dir()
    data = _read_for_write()
    data["assistant_name"] = assistant_name.strip() or "JARVIS"
    data["user_name"] = user_name.strip()
    _write_config(data)


# ── Assistant voice ──────────────────────────────────────────────────────────
# Gemini Live prebuilt voices. Names are proper nouns — identical in every
# language, so this list is safe to show verbatim in any locale.
AVAILABLE_VOICES = ["Charon", "Puck", "Kore", "Fenrir", "Aoede"]
DEFAULT_VOICE    = "Charon"


def get_voice() -> str:
    """Return the configured Live voice, falling back to the default if unset
    or if the stored value is not a voice we recognise."""
    v = load_api_keys().get("voice_name", DEFAULT_VOICE) or DEFAULT_VOICE
    return v if v in AVAILABLE_VOICES else DEFAULT_VOICE


@_locked
def save_voice(voice_name: str) -> None:
    """Persist the chosen Live voice. Unknown names collapse to the default so a
    bad value can never reach the API and break the session."""
    ensure_config_dir()
    data = _read_for_write()
    v = (voice_name or "").strip()
    data["voice_name"] = v if v in AVAILABLE_VOICES else DEFAULT_VOICE
    _write_config(data)


def get_wake_word_enabled() -> bool:
    """Whether local wake-word gating is on (assistant sleeps until 'Hey Jarvis')."""
    return load_api_keys().get("wake_word_enabled", False)


@_locked
def save_wake_word_enabled(enabled: bool) -> None:
    ensure_config_dir()
    data = _read_for_write()
    data["wake_word_enabled"] = bool(enabled)
    _write_config(data)


def get_push_to_talk_enabled() -> bool:
    """Hold-a-key-to-speak. When on, the mic is closed unless the chord is held."""
    return load_api_keys().get("push_to_talk_enabled", False)


def save_push_to_talk_enabled(enabled: bool) -> None:
    _save_flag("push_to_talk_enabled", enabled)


HUD_STYLES = ("face", "core")


def get_hud_style() -> str:
    """Which centrepiece the HUD draws: the animated head, or the reactor core.

    Taste, not capability — both render in the same software painter and cost
    about the same. Defaults to the head because that is what MARK LIV shipped
    with; anyone who preferred the older look can switch back in ⚙ and the
    choice survives a restart.
    """
    v = str(load_api_keys().get("hud_style", "face")).strip().lower()
    return v if v in HUD_STYLES else "face"


def save_hud_style(style: str) -> None:
    s = str(style or "").strip().lower()
    _save_flag("hud_style", s if s in HUD_STYLES else "face")


def get_ui_scale() -> float:
    """How much larger than designed the whole interface is drawn, or 0 for
    'work it out from the screen'.

    Read once, before the window exists — Qt only takes a scale factor at
    start-up, so a change here applies on the next launch."""
    try:
        v = float(load_api_keys().get("ui_scale", 0) or 0)
    except (TypeError, ValueError):
        return 0.0
    return min(v, 3.0) if v >= 0.5 else 0.0


def save_ui_scale(scale: float) -> None:
    _save_flag("ui_scale", float(scale or 0))


# ── Live-session tuning ──────────────────────────────────────────────────────
# Everything here is optional and has a working default, so an untouched
# config behaves exactly like a configured one. Each value is also a way out:
# if a future model dislikes one of these, set it back and nothing else changes.

def get_thinking_enabled() -> bool:
    """Whether the Live model may spend tokens thinking before it answers.

    Off by default. A voice assistant is judged on how fast it starts talking,
    and the reasoning that actually needs deliberation in this app is delegated
    to the planning tools, which run on a separate non-Live model.
    """
    return bool(load_api_keys().get("thinking_enabled", False))


def save_thinking_enabled(enabled: bool) -> None:
    _save_flag("thinking_enabled", enabled)


def get_turn_tuning() -> dict:
    """How eagerly the server decides you have stopped speaking.

    OFF by default, and that default was earned. Cutting turns shorter looks
    like a free speed win and is not: proactive audio has to judge whether an
    utterance was even addressed to the assistant, and a turn clipped early
    gives it less to judge, so it stays quiet — and the reply to your first
    sentence only arrives once your second one has given it enough context.
    That reads as the assistant being a turn behind, which is far worse than
    the fraction of a second the tuning saves.

    Turn it on with "turn_tuning": {"enabled": true} if your own microphone and
    speaking pace suit it. `silence_ms` is the one that is felt: the pause the
    server sits through before accepting your turn is over.
    """
    cfg = load_api_keys().get("turn_tuning")
    cfg = cfg if isinstance(cfg, dict) else {}

    def _int(key, default, lo, hi):
        try:
            return max(lo, min(hi, int(cfg.get(key, default))))
        except (TypeError, ValueError):
            return default

    return {
        "enabled":    bool(cfg.get("enabled", False)),
        "silence_ms": _int("silence_ms", 550, 200, 3000),
        "prefix_ms":  _int("prefix_ms", 150, 0, 1000),
        # "high" = quicker to decide speech has ended.
        "end_sensitivity":   str(cfg.get("end_sensitivity", "high")).lower(),
        "start_sensitivity": str(cfg.get("start_sensitivity", "default")).lower(),
    }


@_locked
def save_turn_tuning(values: dict) -> None:
    ensure_config_dir()
    data = _read_for_write()
    cur = data.get("turn_tuning")
    cur = dict(cur) if isinstance(cur, dict) else {}
    cur.update(values or {})
    data["turn_tuning"] = cur
    _write_config(data)


def get_proactive_audio_enabled() -> bool:
    """Whether the model gets to decide an utterance was not aimed at it and
    stay quiet.

    On by default — it is what stops the assistant answering the room. But it
    is also the first thing to switch off if replies ever seem to arrive a turn
    late: what looks like lag is usually the model having judged your previous
    sentence as not addressed to it, and only changing its mind once the next
    one arrives.
    """
    return bool(load_api_keys().get("proactive_audio", True))


def save_proactive_audio_enabled(enabled: bool) -> None:
    _save_flag("proactive_audio", enabled)


MEDIA_RESOLUTIONS = ("default", "low", "medium", "high")


def get_media_resolution() -> str:
    """How finely the model tokenises the screenshots and camera frames it is
    sent. 'medium' keeps on-screen text readable at a fraction of the tokens a
    full-resolution frame costs; 'low' is cheaper still but starts losing small
    text, which is most of what screen captures are for."""
    v = str(load_api_keys().get("media_resolution", "medium")).strip().lower()
    return v if v in MEDIA_RESOLUTIONS else "medium"


def save_media_resolution(value: str) -> None:
    v = str(value or "").strip().lower()
    _save_flag("media_resolution", v if v in MEDIA_RESOLUTIONS else "medium")


@_locked
def _save_flag(key: str, value) -> None:
    """Read-modify-write one key without disturbing the rest of the config."""
    ensure_config_dir()
    data = _read_for_write()
    data[key] = bool(value) if isinstance(value, bool) else value
    _write_config(data)


def get_brief_enabled() -> bool:
    return load_api_keys().get("morning_brief_enabled", True)


@_locked
def save_brief_enabled(enabled: bool) -> None:
    ensure_config_dir()
    data = _read_for_write()
    data["morning_brief_enabled"] = enabled
    _write_config(data)


# ── Audio devices ────────────────────────────────────────────────────────────
# Stored as device NAMES, not sounddevice indices. Indices shift every time a
# USB device is plugged in or removed, so a saved index silently starts pointing
# at a different microphone. The empty string means "system default", which is
# both the factory setting and what an unresolvable saved device falls back to —
# so unplugging a headset degrades to the built-in speakers instead of crashing.

@_locked
def _patch_config(**fields) -> None:
    """Read-modify-write one or more keys in api_keys.json.

    Every setter in this file open-coded this. Collapsing it here means a new
    setting is one line, and there is one place where a corrupt config file is
    handled instead of nine."""
    ensure_config_dir()
    data = _read_for_write()
    data.update(fields)
    _write_config(data)


def update_config(**fields) -> None:
    """Set one or more top-level settings, leaving every other one as it is.
    For code outside this file that used to rewrite api_keys.json itself."""
    _patch_config(**fields)


def get_input_device() -> str:
    """Microphone device name, or '' for the system default."""
    return (load_api_keys().get("input_device", "") or "").strip()


def save_input_device(name: str) -> None:
    _patch_config(input_device=(name or "").strip())


def get_output_device() -> str:
    """Speaker device name, or '' for the system default."""
    return (load_api_keys().get("output_device", "") or "").strip()


def save_output_device(name: str) -> None:
    _patch_config(output_device=(name or "").strip())


def get_plugin_enabled(plugin_name: str) -> bool:
    """Plugins are enabled by default the moment they're discovered (opt-out model)."""
    return load_api_keys().get("plugins_enabled", {}).get(plugin_name, True)


# ── Per-plugin settings ("tokens" / connection details) ───────────────────────
# Generic store so a plugin can declare its own config fields (PLUGIN_SETTINGS)
# and the settings UI renders + persists them WITHOUT any core edit — keeping the
# drop-in model intact. Values live under plugin_config[<namespace>][<key>].
# A namespace defaults to the plugin name, but a suite of plugins (e.g. the
# several printer plugins) can share ONE namespace.
def get_plugin_config(namespace: str) -> dict:
    """All stored values for a namespace (empty dict if none set yet)."""
    cfg = load_api_keys().get("plugin_config")
    val = cfg.get(namespace) if isinstance(cfg, dict) else None
    return dict(val) if isinstance(val, dict) else {}


def get_plugin_setting(namespace: str, key: str, default=None):
    """A single value from a namespace, or `default` if unset."""
    return get_plugin_config(namespace).get(key, default)


@_locked
def save_plugin_config(namespace: str, values: dict) -> None:
    """Merge `values` into a namespace's stored config (read-modify-write, like
    every other helper here). Only the provided keys are touched."""
    ensure_config_dir()
    data = _read_for_write()
    pc = data.get("plugin_config")
    if not isinstance(pc, dict):
        pc = {}
    cur = pc.get(namespace)
    if not isinstance(cur, dict):
        cur = {}
    cur.update(values)
    pc[namespace] = cur
    data["plugin_config"] = pc
    _write_config(data)


@_locked
def save_plugin_enabled(plugin_name: str, enabled: bool) -> None:
    ensure_config_dir()
    data = _read_for_write()
    plugins_cfg = data.get("plugins_enabled")
    if not isinstance(plugins_cfg, dict):
        plugins_cfg = {}
    plugins_cfg[plugin_name] = enabled
    data["plugins_enabled"] = plugins_cfg
    _write_config(data)

# ── Providers: local STT/LLM/TTS and non-Gemini APIs ─────────────────────────
# Stored here rather than in a file of their own, for the same reason plugin
# settings are: one config to back up, one already in .gitignore, one place a
# user knows to look.
#
# The important property is what happens when nobody has configured anything.
# `get_provider_mode()` returns "gemini" on a config that has never heard of
# providers, and every caller checks that BEFORE importing the providers
# package — so an ordinary install never executes a line of it. This is the
# whole basis of the claim that the folder costs nothing when unused.
PROVIDER_MODE_GEMINI = "gemini"      # the conversation runs on the Live API
PROVIDER_MODE_PIPELINE = "pipeline"  # STT -> LLM -> TTS, assembled from providers


def _upgrade_ids(block: dict) -> dict:
    """Give every catalog service its own id and its own stored settings.

    One provider serves Ollama, OpenAI, MiniMax and a dozen more, and they used
    to share ONE block of settings under "openai_compat" — so the fallback and
    ② THINKING could not be two different services, picking one overwrote the
    other's address, and an API key typed for MiniMax was sent to OpenAI after
    a switch. Each service is now "<provider>@<entry>", e.g.
    "openai_compat@minimax", with settings of its own.

    An older config is converted as it is read, not by a migration step: the
    shared block moves to the service its "catalog" key names (its key belonged
    to that service and nothing else), and every reference to it follows.
    Writing the providers block back persists it; until then nothing on disk
    changes."""
    creds = block.get("creds")
    if not isinstance(creds, dict):
        return block
    creds = dict(creds)
    moved: dict = {}
    for pid, cfg in list(creds.items()):
        if "@" in pid or not isinstance(cfg, dict):
            continue
        eid = str(cfg.get("catalog") or "").strip()
        if not eid:
            continue
        new = f"{pid}@{eid}"
        creds.setdefault(new, dict(cfg))
        del creds[pid]
        moved[pid] = new
    if not moved:
        return block
    block = dict(block)
    block["creds"] = creds
    pipe = block.get("pipeline")
    if isinstance(pipe, dict):
        block["pipeline"] = {k: moved.get(v, v) for k, v in pipe.items()}
    for key in ("sidecar", "coding"):
        if block.get(key) in moved:
            block[key] = moved[block[key]]
    return block


def get_providers() -> dict:
    """The whole providers block, or an empty dict."""
    val = load_api_keys().get("providers")
    return _upgrade_ids(dict(val)) if isinstance(val, dict) else {}


def get_provider_mode() -> str:
    """Which engine holds the conversation. Defaults to Gemini Live."""
    mode = str(get_providers().get("mode", "") or "").strip().lower()
    return mode if mode in (PROVIDER_MODE_GEMINI, PROVIDER_MODE_PIPELINE) \
        else PROVIDER_MODE_GEMINI


def get_provider_config(provider_id: str) -> dict:
    """Stored settings for one provider — address, model, key, limits."""
    creds = get_providers().get("creds")
    val = creds.get(provider_id) if isinstance(creds, dict) else None
    return dict(val) if isinstance(val, dict) else {}


def get_pipeline() -> dict:
    """Which provider fills each slot of the pipeline engine."""
    val = get_providers().get("pipeline")
    return dict(val) if isinstance(val, dict) else {}


def get_sidecar_provider() -> str:
    """The provider id used for one-shot calls when Gemini cannot answer them,
    or '' for none.

    Separate from the conversation on purpose: these are different jobs with
    different failure modes. Gemini's Live quota and its text quota are separate
    pools, and on the free tier it is the text pool that runs out first — which
    kills document reading, screen reasoning and code generation while the
    conversation carries on. Being able to point only those at another model,
    without changing the voice at all, is the cheapest useful thing this whole
    folder does.
    """
    return str(get_providers().get("sidecar", "") or "").strip()


@_locked
def _patch_providers(**fields) -> None:
    p = get_providers()
    p.update(fields)
    _patch_config(providers=p)


def save_provider_mode(mode: str) -> None:
    mode = (mode or "").strip().lower()
    _patch_providers(mode=mode if mode in (PROVIDER_MODE_GEMINI,
                                           PROVIDER_MODE_PIPELINE)
                     else PROVIDER_MODE_GEMINI)


@_locked
def save_provider_config(provider_id: str, values: dict) -> None:
    """Merge settings for one provider. Only the given keys are touched, so the
    panel can save one field without reading and rewriting the rest."""
    p = get_providers()
    creds = p.get("creds")
    if not isinstance(creds, dict):
        creds = {}
    cur = creds.get(provider_id)
    cur = dict(cur) if isinstance(cur, dict) else {}
    cur.update(values or {})
    creds[provider_id] = cur
    p["creds"] = creds
    _patch_config(providers=p)


@_locked
def save_pipeline(stt: str = None, llm: str = None, tts: str = None) -> None:
    """Set one or more pipeline slots. `None` leaves a slot alone; '' clears it."""
    p = get_providers()
    pipe = p.get("pipeline")
    pipe = dict(pipe) if isinstance(pipe, dict) else {}
    for slot, value in (("stt", stt), ("llm", llm), ("tts", tts)):
        if value is not None:
            pipe[slot] = str(value).strip()
    p["pipeline"] = pipe
    _patch_config(providers=p)


def save_sidecar_provider(provider_id: str) -> None:
    _patch_providers(sidecar=(provider_id or "").strip())


def get_coding_provider() -> str:
    """The service dev_agent writes code with, or '' to use whatever answers
    background requests.

    Its own setting because coding is the one background job where the model
    matters most and the request is longest — somebody may well want a strong
    coding model there and something cheap and fast for reading the screen."""
    return str(get_providers().get("coding", "") or "").strip()


def save_coding_provider(provider_id: str) -> None:
    _patch_providers(coding=(provider_id or "").strip())


def get_sidecar_first() -> bool:
    """Whether the side-call provider is tried BEFORE Gemini rather than after.

    Off by default: measured in core/gemini.py, the Gemini rungs answer a short
    request in well under a second, and a local model on ordinary hardware does
    not. On means something specific — 'I would rather this stayed on my
    machine, and I accept it being slower' — so it is a choice someone makes,
    never a default they inherit.
    """
    return bool(get_providers().get("sidecar_first", False))


def save_sidecar_first(enabled: bool) -> None:
    _patch_providers(sidecar_first=bool(enabled))


@_locked
def save_providers(mode: str = None, pipeline: dict = None, creds: dict = None,
                   sidecar: str = None, sidecar_first: bool = None,
                   coding: str = None) -> None:
    """Write the whole providers block in ONE file write.

    The settings panel used to call five setters in a row — one per provider's
    credentials, then the mode, then the pipeline, then the two side-call
    keys — and every one of them was a separate read-modify-write of
    api_keys.json. Five reads and five writes of the same file, in sequence,
    while the panel's own APPLY was already triggering a reconnect that makes
    main.py write to it too. Any interleaving loses whichever key was written
    first, and the one people noticed was the mode: set MY OWN SETUP, save,
    reopen, and it says Gemini again.

    `None` leaves a section alone; `creds` is merged per provider so a panel
    that only edited one does not have to send the others.
    """
    ensure_config_dir()
    data = _read_for_write()

    block = data.get("providers")
    block = _upgrade_ids(dict(block)) if isinstance(block, dict) else {}

    if mode is not None:
        m = str(mode).strip().lower()
        block["mode"] = m if m in (PROVIDER_MODE_GEMINI,
                                   PROVIDER_MODE_PIPELINE) else PROVIDER_MODE_GEMINI
    if pipeline is not None:
        current = block.get("pipeline")
        current = dict(current) if isinstance(current, dict) else {}
        current.update({k: str(v or "").strip() for k, v in pipeline.items()})
        block["pipeline"] = current
    if creds is not None:
        store = block.get("creds")
        store = dict(store) if isinstance(store, dict) else {}
        for pid, values in (creds or {}).items():
            one = store.get(pid)
            one = dict(one) if isinstance(one, dict) else {}
            one.update(values or {})
            store[pid] = one
        block["creds"] = store
    if sidecar is not None:
        block["sidecar"] = str(sidecar or "").strip()
    if sidecar_first is not None:
        block["sidecar_first"] = bool(sidecar_first)
    if coding is not None:
        block["coding"] = str(coding or "").strip()

    data["providers"] = block
    _write_config(data)


# ─────────────────────────────────────────────────────────────────────────────
#  VISION / ULTRON Mode Flag (default False — restricted even when True)
# ─────────────────────────────────────────────────────────────────────────────
def get_ultron_enabled() -> bool:
    """True only when user explicitly enabled Mode 2 (ULTRON RESTRICTED)."""
    try:
        return bool(load_api_keys().get("ultron_enabled", False))
    except Exception:
        return False


def set_ultron_enabled(enabled: bool) -> None:
    """Persist ultron_enabled without touching credentials or other keys."""
    _patch_config(ultron_enabled=bool(enabled))


# ─────────────────────────────────────────────────────────────────────────────
#  Independent ULTRON Gemini Credential & Fallback Policy (no silent sharing!)
# ─────────────────────────────────────────────────────────────────────────────
# IMPORTANT GOOGLE QUOTA NOTE:
#   A second API key created in the SAME Google Cloud project shares the same
#   RPM/TPM/RPD project quota pool. For genuinely independent quota, create
#   ultron_gemini_api_key inside a SEPARATE Google Cloud project.
DEFAULT_ULTRON_FALLBACK_POLICY: dict = {
    "allow_jarvis_key": False,     # Never silently share JARVIS's Gemini key.
    "allow_live_tail": False,      # Never silently drain JARVIS's Live pool.
    "allowed_providers": [],       # Explicit opt-in provider IDs for ULTRON.
}

DEFAULT_USAGE_BUDGETS: dict = {
    "jarvis": {
        "enabled": True,
        "max_requests_per_min": 60,
        "max_requests_per_day": 1000,
        "max_tokens_per_day": 0,                 # 0 = report-only (no forced cutoff)
        "max_estimated_cost_usd_per_day": 0.0,   # 0 = report-only
    },
    "ultron": {
        "enabled": True,
        "max_requests_per_min": 20,
        "max_requests_per_day": 200,
        "max_tokens_per_day": 500_000,
        "max_estimated_cost_usd_per_day": 1.0,   # estimated USD ceiling when known
    },
}


def get_ultron_gemini_key() -> str | None:
    """Return ULTRON's dedicated DPAPI-protected Gemini key, or None if unset.

    NEVER falls back to `gemini_api_key` (JARVIS's credential).
    """
    val = load_api_keys().get("ultron_gemini_api_key")
    return str(val).strip() if val else None


@_locked
def set_ultron_gemini_key(api_key: str) -> None:
    """Store ULTRON's independent Gemini key encrypted with DPAPI."""
    # `_is_credential_key("ultron_gemini_api_key")` is True -> DPAPI encrypted.
    _patch_config(ultron_gemini_api_key=str(api_key or "").strip())


def get_ultron_fallback_policy() -> dict:
    """Return ULTRON's explicit fallback policy (default deny silent sharing)."""
    raw = load_api_keys().get("ultron_fallback_policy")
    raw = raw if isinstance(raw, dict) else {}
    provs = raw.get("allowed_providers")
    if isinstance(provs, list):
        clean_provs = [str(p).strip() for p in provs if str(p).strip()]
    else:
        clean_provs = []
    return {
        "allow_jarvis_key": bool(raw.get("allow_jarvis_key", False)),
        "allow_live_tail": bool(raw.get("allow_live_tail", False)),
        "allowed_providers": clean_provs,
    }


@_locked
def save_ultron_fallback_policy(policy: dict) -> None:
    """Persist ULTRON's explicit fallback policy without touching credentials."""
    cur = get_ultron_fallback_policy()
    if "allow_jarvis_key" in (policy or {}):
        cur["allow_jarvis_key"] = bool(policy["allow_jarvis_key"])
    if "allow_live_tail" in (policy or {}):
        cur["allow_live_tail"] = bool(policy["allow_live_tail"])
    if "allowed_providers" in (policy or {}):
        provs = policy["allowed_providers"]
        cur["allowed_providers"] = (
            [str(p).strip() for p in provs if str(p).strip()]
            if isinstance(provs, (list, tuple, set)) else []
        )
    _patch_config(ultron_fallback_policy=cur)


def _clean_budget(raw: dict | None, default: dict) -> dict:
    src = raw if isinstance(raw, dict) else {}
    def _int(k: str) -> int:
        try:
            return max(0, int(src.get(k, default[k])))
        except (TypeError, ValueError):
            return int(default[k])
    def _flt(k: str) -> float:
        try:
            return max(0.0, float(src.get(k, default[k])))
        except (TypeError, ValueError):
            return float(default[k])
    return {
        "enabled": bool(src.get("enabled", default["enabled"])),
        "max_requests_per_min": _int("max_requests_per_min"),
        "max_requests_per_day": _int("max_requests_per_day"),
        "max_tokens_per_day": _int("max_tokens_per_day"),
        "max_estimated_cost_usd_per_day": _flt("max_estimated_cost_usd_per_day"),
    }


def get_usage_budgets() -> dict:
    """Return independent per-mode usage budgets for `jarvis` and `ultron`."""
    raw = load_api_keys().get("usage_budgets")
    raw = raw if isinstance(raw, dict) else {}
    return {
        "jarvis": _clean_budget(raw.get("jarvis"), DEFAULT_USAGE_BUDGETS["jarvis"]),
        "ultron": _clean_budget(raw.get("ultron"), DEFAULT_USAGE_BUDGETS["ultron"]),
    }


def get_mode_budget(mode: str) -> dict:
    m = str(mode or "jarvis").strip().lower()
    if m not in ("jarvis", "ultron"):
        m = "jarvis"
    return get_usage_budgets()[m]


@_locked
def save_mode_budget(mode: str, values: dict) -> None:
    m = str(mode or "").strip().lower()
    if m not in ("jarvis", "ultron"):
        raise ValueError(f"unsupported budget mode: {mode!r}")
    budgets = get_usage_budgets()
    merged = dict(budgets[m])
    merged.update(values or {})
    budgets[m] = _clean_budget(merged, DEFAULT_USAGE_BUDGETS[m])
    _patch_config(usage_budgets=budgets)


from contextlib import contextmanager as _cm


@_cm
def use_temp_config(config_path: Path, backup_path: Path | None = None):
    """Redirect CONFIG_FILE and BACKUP_FILE to isolated test paths safely.

    Does NOT alter DPAPI encryption or introduce plaintext fallbacks — tests
    exercise the exact production encryption path against a throwaway file.
    """
    global CONFIG_FILE, BACKUP_FILE
    old_cfg, old_bak = CONFIG_FILE, BACKUP_FILE
    target_cfg = Path(config_path)
    target_bak = Path(backup_path) if backup_path is not None else target_cfg.with_suffix(".json.bak")
    with _lock:
        CONFIG_FILE = target_cfg
        BACKUP_FILE = target_bak
    try:
        yield target_cfg
    finally:
        with _lock:
            CONFIG_FILE = old_cfg
            BACKUP_FILE = old_bak
