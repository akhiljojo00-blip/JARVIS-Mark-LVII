"""
core/confirm.py — a confirmation the model cannot forge.

Phase 6B hardening (F6A-10):
  - Serialized FIFO confirmation queue (_queue) so concurrent confirm.request()
    calls from browser_control, computer_control, computer_settings, or
    ExecutionEngine NEVER silently overwrite or lose each other.
  - Each pending confirmation carries a unique request_id bound to its action
    and target_hash.
  - Voice approval is refused for tier='firm', open room_mic=True, or stale
    heard_at < p.at.
  - Only strict boolean `accepted is True` approves.
  - Revalidate callback runs immediately before executing p.run().

Zero Qt imports. Zero AirControl imports.
"""

from __future__ import annotations

import collections
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable, Deque, Optional

TIMEOUT_SECONDS = 90.0

TIER_STANDARD = "standard"
TIER_FIRM = "firm"
_VALID_TIERS = (TIER_STANDARD, TIER_FIRM)


@dataclass
class _Pending:
    key:          str
    title:        str
    detail:       str
    run:          Callable[[], str]
    at:           float
    tier:         str = TIER_STANDARD
    target_hash:  str = ""
    revalidate:   Optional[Callable[[], bool]] = None
    on_decision:  Optional[Callable[[str], None]] = None
    request_id:   str = field(default_factory=lambda: uuid.uuid4().hex[:12])


_pending: Optional[_Pending] = None
_queue: Deque[_Pending] = collections.deque()
_lock = threading.Lock()

# Set once at startup by main.py. Signature: (title, detail) -> None for show,
# and () -> None for hide. Both are marshalled onto the Qt thread by the UI.
_show_cb: Optional[Callable[[str, str], None]] = None
_hide_cb: Optional[Callable[[], None]] = None
_log_cb:  Optional[Callable[[str], None]] = None


def bind(show, hide, log=None) -> None:
    """Wire this module to the HUD. Called once from main.py at startup."""
    global _show_cb, _hide_cb, _log_cb
    _show_cb, _hide_cb, _log_cb = show, hide, log


def _log(msg: str) -> None:
    if _log_cb:
        try:
            _log_cb(msg)
        except Exception:
            pass


def _audit_decision(p: _Pending, outcome: str, error: str = "") -> None:
    try:
        from core.ultron import audit
        audit.get_audit_log().record(
            action_type=f"confirm:{p.key}",
            mode="confirm",
            origin="core.confirm",
            safety_level=p.tier,
            confirm_tier=p.tier,
            confirm_outcome=outcome,
            target_summary=p.title,
            args={"target_hash": p.target_hash, "request_id": p.request_id} if p.target_hash else {"request_id": p.request_id},
            outcome=outcome,
            error=error,
        )
    except Exception:
        pass


def _notify_decision(p: _Pending, outcome: str) -> None:
    if p.on_decision is not None:
        try:
            p.on_decision(outcome)
        except Exception:
            pass
    _audit_decision(p, outcome)


def _format_display(p: _Pending) -> tuple[str, str]:
    display_title = f"[FIRM] {p.title}" if (p.tier == TIER_FIRM and not p.title.startswith("[FIRM]")) else p.title
    display_detail = p.detail
    if p.tier == TIER_FIRM:
        display_detail = f"{p.detail}\n(High-impact action — press CONFIRM on screen to approve.)"
    return display_title, display_detail


def _promote_next_locked() -> Optional[_Pending]:
    """Promote the next non-expired queued item into _pending (caller holds _lock)."""
    global _pending
    expired: list[_Pending] = []
    now = time.monotonic()
    nxt: Optional[_Pending] = None
    while _queue:
        cand = _queue.popleft()
        if now - cand.at > TIMEOUT_SECONDS:
            expired.append(cand)
            continue
        cand.at = now  # Timeout starts when the user can actually see the banner.
        nxt = cand
        break
    _pending = nxt
    for item in expired:
        _notify_decision(item, "expired")
    return nxt


def _show_pending(p: _Pending) -> bool:
    if _show_cb is None:
        return False
    display_title, display_detail = _format_display(p)
    try:
        _show_cb(display_title, display_detail)
        return True
    except Exception as e:
        _log(f"ERR: Could not show confirmation — {e}")
        return False


def request(
    key: str,
    title: str,
    detail: str,
    run: Callable[[], str],
    *,
    tier: str = TIER_STANDARD,
    target_hash: str = "",
    revalidate: Optional[Callable[[], bool]] = None,
    on_decision: Optional[Callable[[str], None]] = None,
) -> str:
    """Park a gated action behind the serialized on-screen confirmation queue."""
    global _pending

    norm_tier = str(tier or TIER_STANDARD).strip().lower()
    if norm_tier not in _VALID_TIERS:
        norm_tier = TIER_FIRM  # Fail closed to the stricter tier on unknown value.

    if _show_cb is None:
        return (f"I cannot confirm '{title}' right now because the interface is "
                f"not available, so I have not done it.")

    item = _Pending(
        key=key,
        title=title,
        detail=detail,
        run=run,
        at=time.monotonic(),
        tier=norm_tier,
        target_hash=str(target_hash or ""),
        revalidate=revalidate,
        on_decision=on_decision,
    )

    queued = False
    with _lock:
        if _pending is not None and (time.monotonic() - _pending.at) <= TIMEOUT_SECONDS:
            _queue.append(item)
            queued = True
            qpos = len(_queue)
        else:
            if _pending is not None:
                stale_old = _pending
                _pending = None
                _notify_decision(stale_old, "expired")
            _pending = item
            qpos = 0

    if queued:
        _log(f"SYS: Queued {norm_tier} confirmation (#{qpos}) — {title}")
        _audit_decision(item, "queued")
        return (
            f"[CONFIRMATION_PENDING] Another confirmation is already on screen, so I queued "
            f"{norm_tier} confirmation for: {title} (position #{qpos}). Do not claim it is done."
        )

    if not _show_pending(item):
        with _lock:
            if _pending is item:
                nxt = _promote_next_locked()
            else:
                nxt = None
        if nxt is not None:
            _show_pending(nxt)
        return f"Could not ask for confirmation for '{title}'. Nothing was done."

    _log(f"SYS: Awaiting {norm_tier} confirmation — {title}")
    if norm_tier == TIER_FIRM:
        return (
            f"[CONFIRMATION_PENDING] I have put a FIRM confirmation on screen for: {title}. "
            f"Say ONE short sentence in the user's own language telling them they must press "
            f"CONFIRM on the HUD (voice cannot approve this high-impact action). Do not claim it is done."
        )
    return (
        f"[CONFIRMATION_PENDING] I have put a confirmation on screen for: {title}. "
        f"Say ONE short sentence in the user's own language telling them you need "
        f"them to confirm it on the HUD before you do it. Do not claim it is done."
    )


def resolve(
    accepted: bool,
    *,
    source: str = "ui",
    room_mic: bool = False,
    heard_at: Optional[float] = None,
    expected_hash: Optional[str] = None,
    request_id: Optional[str] = None,
) -> bool:
    """Resolve the active confirmation. Returns True only if execution was started."""
    global _pending

    is_yes = accepted is True
    src = str(source or "ui").strip().lower()
    next_item: Optional[_Pending] = None

    with _lock:
        p = _pending
        if p is None:
            return False
        if request_id is not None and p.request_id != request_id:
            return False

        if time.monotonic() - p.at > TIMEOUT_SECONDS:
            expired = True
            stale_hash = False
            next_item = _promote_next_locked()
        elif is_yes and src == "voice":
            if p.tier == TIER_FIRM:
                _log(f"SYS: Voice approval rejected (firm tier requires HUD click) — {p.title}")
                _audit_decision(p, "voice_rejected_firm")
                return False
            if room_mic:
                _log(f"SYS: Voice approval rejected (open room mic) — {p.title}")
                _audit_decision(p, "voice_rejected_room_mic")
                return False
            if heard_at is None or float(heard_at) < p.at:
                _log(f"SYS: Voice approval rejected (stale or untimed utterance) — {p.title}")
                _audit_decision(p, "voice_rejected_stale")
                return False
            expired = False
            if expected_hash is not None and p.target_hash and expected_hash != p.target_hash:
                stale_hash = True
            else:
                stale_hash = False
            next_item = _promote_next_locked()
        elif is_yes:
            expired = False
            if expected_hash is not None and p.target_hash and expected_hash != p.target_hash:
                stale_hash = True
            else:
                stale_hash = False
            next_item = _promote_next_locked()
        else:
            expired = False
            stale_hash = False
            next_item = _promote_next_locked()

    # Show next queued item immediately if present, otherwise hide the banner.
    if next_item is not None:
        _show_pending(next_item)
    elif _hide_cb:
        try:
            _hide_cb()
        except Exception:
            pass

    if expired:
        _log(f"SYS: Confirmation expired — {p.title}")
        _notify_decision(p, "expired")
        return False

    if stale_hash:
        _log(f"SYS: Approval rejected (target changed) — {p.title}")
        _notify_decision(p, "stale_rejected")
        return False

    if not is_yes:
        _log(f"SYS: Cancelled — {p.title}")
        _notify_decision(p, "cancelled")
        return False

    if p.revalidate is not None:
        try:
            still_valid = bool(p.revalidate())
        except Exception as e:
            _log(f"SYS: Approval revalidation error — {p.title}: {e}")
            _notify_decision(p, "stale_rejected")
            return False
        if not still_valid:
            _log(f"SYS: Approval rejected (target no longer matches) — {p.title}")
            _notify_decision(p, "stale_rejected")
            return False

    _notify_decision(p, f"approved_{src}")

    def _worker():
        try:
            result = p.run() or "Done."
            _log(f"SYS: Confirmed — {p.title}. {result}")
        except Exception as e:
            _log(f"ERR: {p.title} failed — {e}")

    threading.Thread(target=_worker, daemon=True,
                     name=f"confirm-{p.key}").start()
    return True


def cancel_request(request_id: str) -> bool:
    """Cancel a specific pending or queued confirmation by request_id."""
    global _pending
    target: Optional[_Pending] = None
    next_item: Optional[_Pending] = None
    with _lock:
        if _pending is not None and _pending.request_id == request_id:
            target = _pending
            next_item = _promote_next_locked()
        else:
            for idx, item in enumerate(_queue):
                if item.request_id == request_id:
                    target = item
                    del _queue[idx]
                    break
    if target is None:
        return False
    if next_item is not None:
        _show_pending(next_item)
    elif _pending is None and _hide_cb:
        try:
            _hide_cb()
        except Exception:
            pass
    _notify_decision(target, "cancelled")
    return True


def clear_all() -> int:
    """Cancel the active confirmation and every queued confirmation (for tests/shutdown)."""
    global _pending
    removed: list[_Pending] = []
    with _lock:
        if _pending is not None:
            removed.append(_pending)
            _pending = None
        while _queue:
            removed.append(_queue.popleft())
    if _hide_cb:
        try:
            _hide_cb()
        except Exception:
            pass
    for item in removed:
        _notify_decision(item, "cancelled")
    return len(removed)


def queued_count() -> int:
    with _lock:
        return len(_queue)


def resolve_voice(
    accepted: bool,
    *,
    room_mic: bool = False,
    heard_at: Optional[float] = None,
) -> bool:
    """Convenience wrapper for voice-originated confirmation decisions."""
    return resolve(accepted, source="voice", room_mic=room_mic, heard_at=heard_at)


def pending_info() -> Optional[dict]:
    """Read-only metadata about the active pending confirmation, or None."""
    with _lock:
        if _pending is None or time.monotonic() - _pending.at > TIMEOUT_SECONDS:
            return None
        return {
            "request_id": _pending.request_id,
            "key": _pending.key,
            "title": _pending.title,
            "tier": _pending.tier,
            "target_hash": _pending.target_hash,
            "at": _pending.at,
            "queued": len(_queue),
        }


def pending_title() -> str:
    """'' when nothing is waiting. Lets an action avoid stacking two banners."""
    with _lock:
        if _pending is None:
            return ""
        if time.monotonic() - _pending.at > TIMEOUT_SECONDS:
            return ""
        return _pending.title
