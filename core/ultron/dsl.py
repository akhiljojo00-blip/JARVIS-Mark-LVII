"""
core/ultron/dsl.py — Minimal typed command DSL and streaming response parser.

Separates executable single-line commands from conversational prose while
streaming model tokens. Incomplete lines are buffered until newline/EOF,
malformed or unsupported lines are rejected safely, and leaked internal tool
markup (<tool_call>, <function_calls>, etc.) mutes the remainder of a reply.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterator, Optional
from urllib.parse import urlparse

# Allowed executable verbs. Keep minimal and explicit.
ALLOWED_VERBS = frozenset({
    "open", "click", "point", "type", "press", "scroll", "wait", "say", "done",
    "browser_click", "browser_fill", "browser_read",
})

# Strict caps to prevent runaway arguments.
MAX_LINE_CHARS = 4096
MAX_TEXT_CHARS = 1500
MAX_WAIT_MS = 3000
MAX_SCROLL_AMOUNT = 20

# Safe key tokens (matches core.screenact vocabulary + common aliases).
_ALLOWED_KEY_TOKEN = re.compile(
    r"^(?:[a-z0-9]|f(?:[1-9]|1[0-2])|ctrl|control|ctl|shift|alt|option|opt|"
    r"cmd|command|meta|win|winleft|windows|super|enter|return|esc|escape|tab|"
    r"space|spacebar|backspace|bksp|delete|del|insert|ins|home|end|pageup|pgup|"
    r"pagedown|pgdn|up|down|left|right|arrowup|arrowdown|arrowleft|arrowright|"
    r"capslock|printscreen|playpause|nexttrack|prevtrack|volumemute|volumeup|"
    r"volumedown|stop)$",
    re.I,
)

# Leaked XML/tool-call markup from models that ignore plain-text instructions.
_LEAK_RE = re.compile(
    r"<\s*(?:[\w-]+:)?(?:function_calls\s*>|invoke\s+name\s*=|parameter\s+name\s*=|"
    r"tool_(?:use|call|code)\b)",
    re.I,
)

# Shell metacharacters forbidden in `open` targets.
_SHELL_META_RE = re.compile(r"[;&|`$><\r\n]")

# Recognizes a line starting with a known verb followed by whitespace or EOL.
_CMD_RE = re.compile(
    r"^(?P<verb>open|click|point|type|press|scroll|wait|say|done|browser_click|browser_fill|browser_read)(?:\s+(?P<rest>.*)|\s*)$",
    re.I | re.S,
)

# Detects a `type` command whose opening quote has not yet closed on this line.
_OPEN_TYPE_RE = re.compile(
    r'^\s*type(?:\s+#\d+)?\s+"(?:[^"\\]|\\.)*$',
    re.I | re.S,
)

# Extracts a single double-quoted argument supporting \" and \\ escapes.
_QUOTED_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')
_ID_RE = re.compile(r"(?:^|\s)#(\d+)\b")
_NEAR_RE = re.compile(r'\bnear\s+"((?:[^"\\]|\\.)*)"', re.I)
_SCROLL_DIR_RE = re.compile(r"\b(up|down|left|right)\b", re.I)
_INT_RE = re.compile(r"\b(\d+)\b")
_SAFE_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")


@dataclass(frozen=True)
class Command:
    """A validated, typed executable instruction parsed from one DSL line."""
    verb: str
    args: dict[str, Any] = field(default_factory=dict)
    raw: str = ""


@dataclass(frozen=True)
class StreamEvent:
    """One item yielded by StreamSplitter."""
    kind: str       # "command" | "prose" | "rejected"
    value: Any      # Command for "command", str for "prose"/"rejected"


def _unescape(text: str) -> str:
    """Unescape \\n, \\t, \\\", and \\\\ inside quoted DSL strings."""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            nxt = text[i + 1]
            if nxt == "n":
                out.append("\n")
            elif nxt == "t":
                out.append("\t")
            elif nxt == '"':
                out.append('"')
            elif nxt == "\\":
                out.append("\\")
            else:
                out.append(ch + nxt)
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _is_safe_open_target(target: str) -> bool:
    """Validate an `open` target (app name or http/https URL)."""
    t = target.strip()
    if not t or len(t) > 300:
        return False
    if _SHELL_META_RE.search(t):
        return False
    # Reject explicit non-http/https URI schemes (file://, ms-msdt:, javascript:, etc.)
    if _SAFE_SCHEME_RE.match(t):
        try:
            parsed = urlparse(t)
            return parsed.scheme.lower() in ("http", "https") and bool(parsed.netloc)
        except Exception:
            return False
    low = t.lower()
    for bad_prefix in ("file:", "javascript:", "data:", "vbscript:", "ms-msdt:", "shell:", "cmd:", "powershell:"):
        if low.startswith(bad_prefix):
            return False
    return True


def _validate_keys(raw_keys: str) -> Optional[str]:
    """Validate a key or chord string like 'ctrl+t' or 'enter'."""
    cleaned = raw_keys.strip().strip('"').lower().replace(" ", "")
    if not cleaned:
        return None
    parts = [p for p in cleaned.split("+") if p]
    if not parts or len(parts) > 4:
        return None
    if not all(_ALLOWED_KEY_TOKEN.match(p) for p in parts):
        return None
    return "+".join(parts)


def _looks_like_command_attempt(line: str) -> bool:
    """True when a line starts with a command verb or markdown-fenced command."""
    s = line.strip()
    if s.startswith("`") and s.endswith("`") and len(s) >= 2:
        s = s.strip("`").strip()
    # Strict syntax requirement so prose like "open the door, I said" or
    # "type of file" is NOT mistaken for a command.
    m = _CMD_RE.match(s)
    if not m:
        return False
    verb = m.group("verb").lower()
    rest = (m.group("rest") or "").strip()
    if verb in ("open", "point", "say", "done", "browser_click"):
        return rest.startswith('"')
    if verb == "browser_fill":
        return rest.startswith('"')
    if verb == "browser_read":
        return not rest
    if verb == "click":
        return rest.startswith('"') or rest.startswith("#")
    if verb == "type":
        return rest.startswith('"') or bool(re.match(r'^#\d+\s+"', rest))
    if verb == "press":
        return bool(rest) and _validate_keys(rest) is not None
    if verb == "scroll":
        return bool(re.fullmatch(r"(?:up|down|left|right)(?:\s+\d+)?", rest, re.I))
    if verb == "wait":
        return bool(re.fullmatch(r"\d+(?:\s*ms)?", rest, re.I))
    return False


def parse_line(line: str) -> Optional[Command]:
    """Parse one complete DSL line into a validated Command, or None if rejected.

    Ordinary conversational prose (even if it starts with words like 'open',
    'click', or 'say') returns None unless it strictly follows DSL syntax.
    """
    if not isinstance(line, str):
        return None
    raw = line.strip()
    if not raw or len(raw) > MAX_LINE_CHARS:
        return None
    if _LEAK_RE.search(raw):
        return None
    # Strip optional single-line backtick wrapping.
    if raw.startswith("`") and raw.endswith("`") and len(raw) >= 2:
        raw = raw[1:-1].strip()
    if not _looks_like_command_attempt(raw):
        return None

    m = _CMD_RE.match(raw)
    if not m:
        return None
    verb = m.group("verb").lower()
    rest = (m.group("rest") or "").strip()

    if verb == "open":
        q = _QUOTED_RE.match(rest)
        if not q or rest[q.end():].strip():
            return None
        target = _unescape(q.group(1)).strip()
        if not _is_safe_open_target(target):
            return None
        return Command(verb="open", args={"target": target}, raw=raw)

    if verb == "click":
        eid: Optional[int] = None
        name = ""
        cursor = rest
        id_m = re.match(r"^#(\d+)(?:\s+|$)", cursor)
        if id_m:
            eid = int(id_m.group(1))
            cursor = cursor[id_m.end():].strip()
        if cursor.startswith('"'):
            q = _QUOTED_RE.match(cursor)
            if not q:
                return None
            name = _unescape(q.group(1)).strip()
            # Drop optional trailing role hint like "Clear (Button)".
            name = re.sub(r"\s*\([A-Za-z ]+\)$", "", name).strip()
            cursor = cursor[q.end():].strip()
        near = ""
        near_m = _NEAR_RE.search(cursor)
        if near_m:
            near = _unescape(near_m.group(1)).strip()
            cursor = (cursor[:near_m.start()] + " " + cursor[near_m.end():]).strip()
        if eid is None and not name:
            return None
        tokens = set(cursor.lower().split()) if cursor else set()
        if not tokens.issubset({"double", "right"}):
            return None
        args: dict[str, Any] = {}
        if eid is not None:
            args["id"] = eid
        if name:
            args["name"] = name
        if near:
            args["near"] = near
        if "double" in tokens:
            args["double"] = True
        if "right" in tokens:
            args["right"] = True
        return Command(verb="click", args=args, raw=raw)

    if verb == "point":
        q = _QUOTED_RE.match(rest)
        if not q:
            return None
        target = _unescape(q.group(1)).strip()
        if not target or len(target) > 200:
            return None
        tail = rest[q.end():].strip().lower().split()
        if not set(tail).issubset({"double", "right"}):
            return None
        args = {"target": target}
        if "double" in tail:
            args["double"] = True
        if "right" in tail:
            args["right"] = True
        return Command(verb="point", args=args, raw=raw)

    if verb == "type":
        eid = None
        cursor = rest
        id_m = re.match(r"^#(\d+)\s+", cursor)
        if id_m:
            eid = int(id_m.group(1))
            cursor = cursor[id_m.end():]
        q = _QUOTED_RE.match(cursor)
        if not q:
            return None
        text = _unescape(q.group(1))
        if not text or len(text) > MAX_TEXT_CHARS:
            return None
        tail = cursor[q.end():].strip().lower().split()
        if not set(tail).issubset({"clear", "submit"}):
            return None
        args = {"text": text}
        if eid is not None:
            args["id"] = eid
        if "clear" in tail:
            args["clear"] = True
        if "submit" in tail:
            args["submit"] = True
        return Command(verb="type", args=args, raw=raw)

    if verb == "press":
        keys = _validate_keys(rest)
        if not keys:
            return None
        return Command(verb="press", args={"keys": keys}, raw=raw)

    if verb == "scroll":
        dir_m = _SCROLL_DIR_RE.match(rest)
        if not dir_m:
            return None
        direction = dir_m.group(1).lower()
        tail = rest[dir_m.end():].strip()
        amount = 3
        if tail:
            if not re.fullmatch(r"\d+", tail):
                return None
            amount = max(1, min(MAX_SCROLL_AMOUNT, int(tail)))
        return Command(verb="scroll", args={"direction": direction, "amount": amount}, raw=raw)

    if verb == "wait":
        num_m = _INT_RE.match(rest)
        if not num_m:
            return None
        ms = max(1, min(MAX_WAIT_MS, int(num_m.group(1))))
        return Command(verb="wait", args={"ms": ms}, raw=raw)

    if verb in ("say", "done"):
        q = _QUOTED_RE.match(rest)
        if not q or rest[q.end():].strip():
            return None
        text = _unescape(q.group(1)).strip()
        if not text or len(text) > 500:
            return None
        key = "text" if verb == "say" else "summary"
        return Command(verb=verb, args={key: text}, raw=raw)

    if verb == "browser_click":
        q = _QUOTED_RE.match(rest)
        if not q or rest[q.end():].strip():
            return None
        target = _unescape(q.group(1)).strip()
        if not target or len(target) > 300:
            return None
        is_sel = target.startswith(("#", ".", "[")) or ("=" in target and "[" in target)
        args = {"selector": target} if is_sel else {"text": target}
        return Command(verb="browser_click", args=args, raw=raw)

    if verb == "browser_fill":
        q1 = _QUOTED_RE.match(rest)
        if not q1:
            return None
        target = _unescape(q1.group(1)).strip()
        cursor = rest[q1.end():].strip()
        q2 = _QUOTED_RE.match(cursor)
        if not q2:
            return None
        text = _unescape(q2.group(1))
        if not target or len(target) > 300 or not text or len(text) > MAX_TEXT_CHARS:
            return None
        tail = cursor[q2.end():].strip().lower().split()
        if not set(tail).issubset({"clear"}):
            return None
        is_sel = target.startswith(("#", ".", "[")) or ("=" in target and "[" in target)
        args = {"text": text}
        if is_sel:
            args["selector"] = target
        else:
            args["description"] = target
        if "clear" in tail:
            args["clear"] = True
        return Command(verb="browser_fill", args=args, raw=raw)

    if verb == "browser_read":
        if rest:
            return None
        return Command(verb="browser_read", args={}, raw=raw)

    return None


class StreamSplitter:
    """Incrementally split streamed model text into Commands and prose lines.

    Guarantees:
      - Incomplete lines are NEVER yielded until a newline or finish().
      - Multiline quoted `type "..."` commands stay buffered until the closing
        quote arrives. An unclosed quote at EOF is rejected, never typed.
      - Any leaked tool-call markup (<tool_call>, <function_calls>, etc.) mutes
        the remainder of the stream.
    """

    def __init__(self) -> None:
        self._buf = ""
        self._held = ""
        self._muted = False
        self._finished = False

    @property
    def muted(self) -> bool:
        return self._muted

    def feed(self, chunk: str) -> list[StreamEvent]:
        if self._finished or self._muted or not chunk:
            return []
        self._buf += chunk
        # Guard against unbounded buffering on degenerate streams.
        if len(self._buf) + len(self._held) > MAX_LINE_CHARS * 4:
            self._muted = True
            self._buf = ""
            self._held = ""
            return [StreamEvent("rejected", "stream line buffer overflow")]

        events: list[StreamEvent] = []
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            candidate = self._held + line
            if _LEAK_RE.search(candidate):
                self._muted = True
                self._buf = ""
                self._held = ""
                events.append(StreamEvent("rejected", "tool markup leak muted"))
                return events
            if _OPEN_TYPE_RE.match(candidate):
                self._held = candidate + "\n"
                continue
            self._held = ""
            ev = self._classify(candidate)
            if ev is not None:
                events.append(ev)
        return events

    def finish(self) -> list[StreamEvent]:
        if self._finished:
            return []
        self._finished = True
        if self._muted:
            self._buf = ""
            self._held = ""
            return []
        tail = self._held + self._buf
        self._held = ""
        self._buf = ""
        if not tail.strip():
            return []
        if _LEAK_RE.search(tail):
            self._muted = True
            return [StreamEvent("rejected", "tool markup leak muted")]
        if _OPEN_TYPE_RE.match(tail):
            # Unclosed multiline type quote — NEVER execute!
            return [StreamEvent("rejected", "unclosed multiline type command")]
        ev = self._classify(tail)
        return [ev] if ev is not None else []

    @staticmethod
    def _classify(line: str) -> Optional[StreamEvent]:
        stripped = line.strip()
        if not stripped:
            return None
        # Drop pure markdown code fences silently.
        if stripped.startswith("```"):
            return None
        cmd = parse_line(stripped)
        if cmd is not None:
            return StreamEvent("command", cmd)
        # Flag near-miss malformed commands instead of forwarding as prose.
        if re.match(r"^(?:open|click|point|type|press|scroll|wait|browser_click|browser_fill)\s+(?:#\d+|\"|[a-z]+\+)", stripped, re.I):
            return StreamEvent("rejected", stripped[:120])
        if re.match(r"^browser_read\s+\S+", stripped, re.I):
            return StreamEvent("rejected", stripped[:120])
        return StreamEvent("prose", stripped)


def iter_stream(chunks: Iterator[str]) -> Iterator[StreamEvent]:
    """Convenience generator wrapping StreamSplitter over any string iterator."""
    splitter = StreamSplitter()
    for chunk in chunks:
        yield from splitter.feed(chunk)
    yield from splitter.finish()
