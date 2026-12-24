"""
core/ultron/perception.py — Fast, coordinated screen perception & resident Windows OCR.

Combines three Phase 3 primitives while reusing core.screenview:
  1. TimedUiaWorker   Single daemon thread owning COM init so synchronous
                      BuildUpdatedCache calls can NEVER block callers past timeout_s.
  2. WinOcrWorker     Persistent Windows PowerShell 5.1 sidecar running
                      Windows.Media.Ocr (zero extra Python deps, amortized startup,
                      graceful fallback when unavailable).
  3. Snapshotter      Speculative kick() + parallel UIA + direct RGB capture +
                      64x40 grayscale thumbnail + single-use freshness/hwnd checks.

Zero Qt imports. Safe to call from any worker thread.
"""
from __future__ import annotations

import atexit
import json
import os
import platform
import queue
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

import numpy as np

from core import screenview
from core.ultron import verify

_IS_WINDOWS = platform.system() == "Windows"
_OCR_SCRIPT = Path(__file__).with_name("_win_ocr_worker.ps1")

DEFAULT_UIA_TIMEOUT_S = 1.5
DEFAULT_OCR_TIMEOUT_S = 8.0
FRESH_MS = 1500
MAX_AGE_MS = 4000
REKICK_MS = 2000
DEDUP_MS = 200


@dataclass(frozen=True)
class OcrWord:
    text: str
    left: int
    top: int
    width: int
    height: int

    @property
    def center(self) -> tuple[int, int]:
        return self.left + self.width // 2, self.top + self.height // 2


@dataclass(frozen=True)
class OcrResult:
    available: bool
    ok: bool
    lines: list[list[OcrWord]] = field(default_factory=list)
    latency_ms: float = 0.0
    error: str = ""

    @property
    def text(self) -> str:
        return "\n".join(" ".join(w.text for w in ln) for ln in self.lines)


@dataclass
class Snapshot:
    at_ms: float
    hwnd: int
    pid: int
    app: str
    title: str
    view: Optional[screenview.View]
    image: Any                       # PIL Image (RGB) or None
    monitor: dict[str, int]
    px_per_unit: float               # image pixels per logical mouse unit
    thumb: Optional[np.ndarray]      # 64x40 uint8 grayscale thumbnail
    uia_ms: float = 0.0
    cap_ms: float = 0.0
    total_ms: float = 0.0
    uia_timed_out: bool = False
    reused_frame: bool = False


def _now_ms() -> float:
    return time.monotonic() * 1000.0


def _fg_info() -> tuple[int, int, str, str]:
    """(hwnd, pid, app, title) via core.screenview._foreground()."""
    app, title, pid, handle = screenview._foreground()
    hwnd = int(handle) if isinstance(handle, int) else 0
    return hwnd, int(pid or 0), str(app or ""), str(title or "")


# ---------------------------------------------------------------------------
# 1. Timed COM UIA Worker (addresses Phase 2B deferred F-04 timeout isolation)
# ---------------------------------------------------------------------------
class TimedUiaWorker:
    """Runs screenview.look() on one dedicated COM-initialized daemon thread.

    If a synchronous BuildUpdatedCache hangs inside a frozen target app,
    look_timed() returns (None, True, elapsed_ms) promptly when timeout_s elapses
    and refuses piling up new jobs until the stalled call unwinds.
    """

    def __init__(self, look_fn: Optional[Callable[..., screenview.View]] = None) -> None:
        self._look_fn = look_fn or screenview.look
        self._jobs: "queue.Queue[Optional[tuple[int, float, queue.Queue]]]" = queue.Queue()
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._busy = False
        self._seq = 0
        self._closed = False
        self.timeouts = 0
        self.calls = 0

    def _ensure_started(self) -> None:
        with self._lock:
            if self._closed:
                return
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._run, name="ultron-uia-worker", daemon=True
                )
                self._thread.start()

    def _run(self) -> None:
        coinit_done = False
        if _IS_WINDOWS:
            try:
                import comtypes
                comtypes.CoInitialize()
                coinit_done = True
            except Exception:
                pass
        try:
            while True:
                item = self._jobs.get()
                if item is None:
                    break
                _req_id, budget_s, reply_q = item
                try:
                    view = self._look_fn(budget_s=budget_s, allow_ocr=False)
                    reply_q.put(("ok", view))
                except Exception as exc:
                    reply_q.put(("err", exc))
                finally:
                    with self._lock:
                        self._busy = False
        finally:
            if coinit_done:
                try:
                    import comtypes
                    comtypes.CoUninitialize()
                except Exception:
                    pass

    def look_timed(
        self,
        *,
        timeout_s: float = DEFAULT_UIA_TIMEOUT_S,
        budget_s: float = screenview.SCAN_BUDGET_S,
    ) -> tuple[Optional[screenview.View], bool, float]:
        """Return (view_or_None, timed_out, elapsed_ms). Never raises."""
        t0 = time.perf_counter()
        self._ensure_started()
        with self._lock:
            if self._closed:
                return None, False, 0.0
            if self._busy:
                self.timeouts += 1
                return None, True, round((time.perf_counter() - t0) * 1000.0, 2)
            self._busy = True
            self._seq += 1
            req_id = self._seq
            self.calls += 1

        reply_q: "queue.Queue[tuple[str, Any]]" = queue.Queue(maxsize=1)
        self._jobs.put((req_id, budget_s, reply_q))
        try:
            status, payload = reply_q.get(timeout=max(0.05, timeout_s))
            elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
            if status == "ok":
                return payload, False, elapsed
            return None, False, elapsed
        except queue.Empty:
            with self._lock:
                self.timeouts += 1
            return None, True, round((time.perf_counter() - t0) * 1000.0, 2)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            th = self._thread
        self._jobs.put(None)
        if th is not None and th.is_alive():
            th.join(timeout=0.5)


# ---------------------------------------------------------------------------
# 2. Resident Windows.Media.Ocr Sidecar Worker
# ---------------------------------------------------------------------------
class WinOcrWorker:
    """Persistent Windows PowerShell 5.1 sidecar running Windows.Media.Ocr."""

    def __init__(self, script_path: Path = _OCR_SCRIPT) -> None:
        self._script = Path(script_path)
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen[str]] = None
        self._ready = False
        self._unavailable_reason = ""
        self._lang = ""
        self._seq = 0
        self._tmp_dir: Optional[tempfile.TemporaryDirectory[str]] = None
        atexit.register(self.close)

    @property
    def available(self) -> bool:
        if not _IS_WINDOWS:
            return False
        if not self._script.is_file():
            return False
        return bool(shutil.which("powershell.exe") or shutil.which("powershell"))

    def start(self, timeout_s: float = 10.0) -> tuple[bool, str]:
        """Start resident worker once. Idempotent; never raises."""
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return self._ready, ("" if self._ready else self._unavailable_reason)
            if not self.available:
                self._ready = False
                self._unavailable_reason = "Windows PowerShell 5.1 OCR worker unavailable"
                return False, self._unavailable_reason

            ps_exe = shutil.which("powershell.exe") or shutil.which("powershell")
            assert ps_exe is not None
            kwargs: dict[str, Any] = {
                "stdin": subprocess.PIPE,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "bufsize": 1,
            }
            if _IS_WINDOWS:
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            try:
                proc = subprocess.Popen(
                    [ps_exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                     "-File", str(self._script)],
                    **kwargs,
                )
            except Exception as exc:
                self._unavailable_reason = f"failed to launch OCR worker: {exc}"
                return False, self._unavailable_reason

            self._proc = proc
            ready_line = self._readline_timed(proc, timeout_s)
            if not ready_line:
                self._terminate_locked()
                self._unavailable_reason = "OCR worker did not emit ready banner"
                return False, self._unavailable_reason
            try:
                msg = json.loads(ready_line)
            except Exception as exc:
                self._terminate_locked()
                self._unavailable_reason = f"invalid OCR ready payload: {exc}"
                return False, self._unavailable_reason
            self._ready = bool(msg.get("ok"))
            self._lang = str(msg.get("lang") or "")
            if not self._ready:
                self._unavailable_reason = "no Windows OCR language pack installed"
            return self._ready, self._unavailable_reason

    @staticmethod
    def _readline_timed(proc: subprocess.Popen[str], timeout_s: float) -> str:
        box: "queue.Queue[str]" = queue.Queue(maxsize=1)

        def _reader() -> None:
            try:
                line = proc.stdout.readline() if proc.stdout else ""
                box.put(line)
            except Exception:
                box.put("")

        th = threading.Thread(target=_reader, daemon=True)
        th.start()
        try:
            return box.get(timeout=max(0.2, timeout_s))
        except queue.Empty:
            return ""

    def ocr_image(
        self,
        image: Any,
        *,
        origin: tuple[int, int] = (0, 0),
        px_per_unit: float = 1.0,
        scale: int = 2,
        timeout_s: float = DEFAULT_OCR_TIMEOUT_S,
    ) -> OcrResult:
        """Run OCR on a PIL Image and map word boxes back into logical coords."""
        t0 = time.perf_counter()

        def _ms() -> float:
            return round((time.perf_counter() - t0) * 1000.0, 2)

        if not self.available:
            return OcrResult(False, False, latency_ms=_ms(), error="ocr_unavailable")

        ok, why = self.start()
        if not ok:
            return OcrResult(False, False, latency_ms=_ms(), error=why or "ocr_not_ready")

        if self._tmp_dir is None:
            self._tmp_dir = tempfile.TemporaryDirectory(prefix="vision_ocr_")
        scale = max(1, min(int(scale or 1), 3))
        if max(image.width, image.height) * scale > 4000:
            scale = 1

        tmp_path = Path(self._tmp_dir.name) / f"frame_{os.getpid()}_{threading.get_ident()}.png"
        try:
            to_save = image.resize((image.width * scale, image.height * scale)) if scale > 1 else image
            to_save.save(str(tmp_path), format="PNG")
            resp = self._send({"op": "ocr", "path": str(tmp_path)}, timeout_s=timeout_s)
        except Exception as exc:
            return OcrResult(True, False, latency_ms=_ms(), error=f"ocr_error: {exc}")
        finally:
            try:
                tmp_path.unlink(missing_ok=True)
            except Exception:
                pass

        if not resp or not resp.get("ok"):
            return OcrResult(
                True, False, latency_ms=_ms(),
                error=str((resp or {}).get("error") or "ocr_failed"),
            )

        inv_scale = 1.0 / (scale * (px_per_unit if px_per_unit > 0 else 1.0))
        ox, oy = origin
        lines: list[list[OcrWord]] = []
        for raw_line in resp.get("lines") or []:
            words: list[OcrWord] = []
            for entry in raw_line or []:
                if not isinstance(entry, list) or len(entry) < 5:
                    continue
                txt, x, y, w, h = entry[0], entry[1], entry[2], entry[3], entry[4]
                words.append(OcrWord(
                    text=str(txt),
                    left=int(round(ox + float(x) * inv_scale)),
                    top=int(round(oy + float(y) * inv_scale)),
                    width=max(1, int(round(float(w) * inv_scale))),
                    height=max(1, int(round(float(h) * inv_scale))),
                ))
            if words:
                lines.append(words)
        return OcrResult(True, True, lines=lines, latency_ms=_ms())

    def _send(self, payload: dict[str, Any], *, timeout_s: float) -> Optional[dict[str, Any]]:
        with self._lock:
            proc = self._proc
            if proc is None or proc.poll() is not None or not proc.stdin:
                return None
            self._seq += 1
            req_id = self._seq
            msg = dict(payload, id=req_id)
            try:
                proc.stdin.write(json.dumps(msg, separators=(",", ":")) + "\n")
                proc.stdin.flush()
            except Exception:
                self._terminate_locked()
                return None
            raw = self._readline_timed(proc, timeout_s)
            if not raw:
                self._terminate_locked()
                return None
            try:
                return json.loads(raw)
            except Exception:
                return None

    def _terminate_locked(self) -> None:
        proc, self._proc = self._proc, None
        self._ready = False
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=1.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def close(self) -> None:
        with self._lock:
            proc = self._proc
            if proc is not None and proc.poll() is None and proc.stdin:
                try:
                    proc.stdin.write('{"id":0,"op":"quit"}\n')
                    proc.stdin.flush()
                    proc.wait(timeout=0.5)
                except Exception:
                    pass
            self._terminate_locked()
            if self._tmp_dir is not None:
                try:
                    self._tmp_dir.cleanup()
                except Exception:
                    pass
                self._tmp_dir = None


# ---------------------------------------------------------------------------
# 3. Speculative Parallel Snapshotter
# ---------------------------------------------------------------------------
class Snapshotter:
    """Overlaps UIA read and direct RGB screen capture with speculative kick()."""

    def __init__(
        self,
        *,
        uia_worker: Optional[TimedUiaWorker] = None,
        ocr_worker: Optional[WinOcrWorker] = None,
        capture_fn: Optional[Callable[[], tuple[Any, dict[str, int], float]]] = None,
        fg_fn: Callable[[], tuple[int, int, str, str]] = _fg_info,
        clock_ms: Callable[[], float] = _now_ms,
    ) -> None:
        self._uia = uia_worker or TimedUiaWorker()
        self._ocr = ocr_worker or WinOcrWorker()
        self._capture_fn = capture_fn or screenview.capture
        self._fg_fn = fg_fn
        self._clock_ms = clock_ms
        self._lock = threading.Lock()
        self._snap: Optional[Snapshot] = None
        self._last_frame: Optional[Snapshot] = None
        self._inflight: Optional[threading.Thread] = None

    def kick(self, reason: str = "") -> bool:
        """Start a speculative parallel UIA + capture read if none is fresh/running."""
        with self._lock:
            if self._inflight is not None and self._inflight.is_alive():
                return False
            if self._snap is not None and (self._clock_ms() - self._snap.at_ms) < REKICK_MS:
                return False

            def _job() -> None:
                snap = self.read_now()
                with self._lock:
                    self._snap = snap

            th = threading.Thread(target=_job, name=f"ultron-snap-{reason[:12]}", daemon=True)
            self._inflight = th
            th.start()
            return True

    def take(self, *, max_age_ms: int = MAX_AGE_MS, fresh_ms: int = FRESH_MS) -> Optional[Snapshot]:
        """Consume a speculative snapshot if fresh and matching the foreground window."""
        with self._lock:
            th = self._inflight
        if th is not None and th.is_alive():
            th.join(timeout=max_age_ms / 1000.0)
        with self._lock:
            snap, self._snap = self._snap, None
        if snap is None:
            return None
        age = self._clock_ms() - snap.at_ms
        if age > max_age_ms:
            return None
        if age > fresh_ms:
            hwnd, _pid, _app, title = self._fg_fn()
            if hwnd != snap.hwnd or title != snap.title:
                return None
        return snap

    def read_now(
        self,
        *,
        uia_timeout_s: float = DEFAULT_UIA_TIMEOUT_S,
        force_capture: bool = False,
    ) -> Snapshot:
        """Run timed UIA scan and direct screen capture in parallel."""
        t0 = time.perf_counter()
        hwnd, pid, app, title = self._fg_fn()

        uia_box: dict[str, Any] = {"view": None, "timed_out": False, "ms": 0.0}

        def _do_uia() -> None:
            v, timed_out, ms = self._uia.look_timed(timeout_s=uia_timeout_s)
            uia_box.update(view=v, timed_out=timed_out, ms=ms)

        uia_th = threading.Thread(target=_do_uia, daemon=True)
        uia_th.start()

        # Skip redundant screenshot capture when called within DEDUP_MS on same window.
        now_ms = self._clock_ms()
        last = self._last_frame
        reuse = (
            not force_capture
            and last is not None
            and last.hwnd == hwnd
            and last.title == title
            and last.image is not None
            and (now_ms - last.at_ms) < DEDUP_MS
        )

        image, monitor, px, thumb, cap_ms = None, {"left": 0, "top": 0, "width": 0, "height": 0}, 1.0, None, 0.0
        if reuse and last is not None:
            image, monitor, px, thumb = last.image, last.monitor, last.px_per_unit, last.thumb
        else:
            tc = time.perf_counter()
            try:
                image, monitor, px = self._capture_fn()
                thumb = verify.gray_thumb(image) if image is not None else None
            except Exception:
                image, thumb = None, None
            cap_ms = round((time.perf_counter() - tc) * 1000.0, 2)

        uia_th.join(timeout=uia_timeout_s + 0.1)
        total_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        snap = Snapshot(
            at_ms=self._clock_ms(),
            hwnd=hwnd,
            pid=pid,
            app=app,
            title=title,
            view=uia_box["view"],
            image=image,
            monitor=monitor,
            px_per_unit=px,
            thumb=thumb,
            uia_ms=uia_box["ms"],
            cap_ms=cap_ms,
            total_ms=total_ms,
            uia_timed_out=uia_box["timed_out"],
            reused_frame=reuse,
        )
        if image is not None:
            self._last_frame = snap
        return snap

    def ocr(self, snap: Optional[Snapshot] = None) -> OcrResult:
        """Run resident Windows OCR on `snap` (or capture a fresh frame)."""
        if snap is None or snap.image is None:
            snap = self.read_now(force_capture=True)
        if snap.image is None:
            return OcrResult(self._ocr.available, False, error="no_image")
        return self._ocr.ocr_image(
            snap.image,
            origin=(int(snap.monitor.get("left", 0)), int(snap.monitor.get("top", 0))),
            px_per_unit=snap.px_per_unit,
        )

    def close(self) -> None:
        self._uia.close()
        self._ocr.close()
