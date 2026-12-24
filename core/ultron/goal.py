"""
core/ultron/goal.py — Goal decomposition, required-outcome tracking, and honest completion.

Closes the premature-completion defect where a multi-step task could be marked
STATUS_SUCCESS solely because metrics.actions_verified > 0 (e.g., step 1 changed
pixels before step 2 executed, or a model emitted `done` prematurely).

Design:
  - Decomposes multi-clause natural-language goals into explicit RequiredOutcome items.
  - Associates executed DSL steps with the outcomes they intend to satisfy.
  - Tracks each outcome independently (never lets one action satisfy an unrelated clause).
  - Supports an optional caller-supplied final_verifier oracle for authoritative checks.
  - Distinguishes: success, partial_success, changed_unverified, failed, cancelled, unverifiable.
  - Zero Qt imports. Zero network calls. Zero AirControl imports.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

# Outcome states (per required outcome).
OUTCOME_PENDING = "pending"
OUTCOME_IN_PROGRESS = "in_progress"
OUTCOME_VERIFIED = "verified"
OUTCOME_CHANGED_UNVERIFIED = "changed_unverified"
OUTCOME_FAILED = "failed"
OUTCOME_SKIPPED = "skipped"
OUTCOME_CANCELLED = "cancelled"
OUTCOME_UNVERIFIABLE = "unverifiable"

# Final task statuses (matches core.ultron.loop canonical names).
TASK_SUCCESS = "success"
TASK_PARTIAL_SUCCESS = "partial_success"
TASK_CHANGED_UNVERIFIED = "changed_unverified"
TASK_FAILED = "failed"
TASK_CANCELLED = "cancelled"
TASK_UNVERIFIABLE = "unverifiable"

_URL_RE = re.compile(r"https?://\S+", re.I)
_QUOTED_RE = re.compile(r'"([^"]*)"|\'([^\']*)\'')
_STOP_WORDS = frozenset({
    "the", "a", "an", "to", "in", "into", "on", "at", "for", "of", "with",
    "me", "my", "please", "wait", "and", "then", "it", "this", "that", "now",
    "can", "you", "just", "quickly", "app", "application", "page", "site",
    "window", "button", "field", "box", "browser",
})

# Phrase idioms that must NOT be split on " and ".
_UNSPLITTABLE_AND_RE = re.compile(
    r"\b(?:save and exit|save and close|copy and paste|find and replace|"
    r"drag and drop|cut and paste|search and replace|up and down|left and right|"
    r"back and forth|username and password|email and password|name and email|"
    r"yes and no|pros and cons|compare .+ and .+|difference between .+ and .+)\b",
    re.I,
)

# Clauses that represent executable actions rather than pure conversation/QA.
_OPEN_RE = re.compile(r"^(?:open|launch|start|run|go to|navigate to|visit|browse to)\s+(.+)$", re.I)
_TYPE_RE = re.compile(r"^(?:type|write|enter|input|insert|paste)\s+(.+)$", re.I)
_FILL_RE = re.compile(r"^(?:fill|populate|set)\s+(.+)$", re.I)
_CLICK_RE = re.compile(r"^(?:click|press|tap|hit|select|choose|toggle|enable|disable|submit|send|save)\s+(.+)$", re.I)
_SCROLL_RE = re.compile(r"^scroll\s+(up|down|left|right)?\s*(.*)$", re.I)
_READ_RE = re.compile(r"^(?:read|extract|get|copy|capture|check)\s+(?:the\s+)?(?:page|text|url|title|heading|result|value|content).*$", re.I)
_WAIT_RE = re.compile(r"^wait\s+(\d+|.+)$", re.I)
_SWITCH_RE = re.compile(r"^(?:switch to|focus|activate)\s+(.+)$", re.I)
_CLOSE_RE = re.compile(r"^(?:close|quit|exit)\s+(.+)$", re.I)

_TRAILING_FILLER_RE = re.compile(r"\s+(?:for me|please|and wait|then wait|please wait|now)$", re.I)


@dataclass
class RequiredOutcome:
    """One explicit outcome required for a task goal to be complete."""
    outcome_id: str
    description: str
    kind: str = "generic"          # open_app|open_url|type_text|browser_fill|browser_click|browser_read|click|press|scroll|wait|informational|generic
    expected_target: str = ""
    expected_text: str = ""
    actionable: bool = True
    status: str = OUTCOME_PENDING
    action_steps: list[int] = field(default_factory=list)
    evidence: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.outcome_id,
            "description": self.description,
            "kind": self.kind,
            "expected_target": self.expected_target,
            "expected_text": self.expected_text,
            "actionable": self.actionable,
            "status": self.status,
            "action_steps": list(self.action_steps),
            "evidence": self.evidence,
        }


@dataclass(frozen=True)
class GoalEvaluation:
    """Result of final-state verification across all required outcomes."""
    status: str
    summary: str
    outcomes: list[dict[str, Any]]
    verified_count: int
    total_count: int
    failed_count: int
    skipped_count: int
    unverifiable_count: int


def _tokens(text: str) -> set[str]:
    cleaned = re.sub(r"[^a-z0-9]+", " ", str(text or "").lower())
    return {t for t in cleaned.split() if len(t) >= 2 and t not in _STOP_WORDS}


def _strip_quotes(text: str) -> str:
    s = str(text or "").strip()
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")):
        return s[1:-1].strip()
    return s


def _extract_quoted_or_rest(raw: str) -> tuple[str, str]:
    m = _QUOTED_RE.search(raw)
    if m:
        q = (m.group(1) if m.group(1) is not None else m.group(2)).strip()
        outside = (raw[:m.start()] + " " + raw[m.end():]).strip()
        return q, outside
    return "", raw.strip()


def _split_clauses(goal: str) -> list[str]:
    """Split a goal into independent clauses without breaking quotes, URLs, or idioms."""
    raw = " ".join(str(goal or "").strip().split())
    if not raw:
        return []

    # Protect quoted strings and URLs with placeholders during splitting.
    saved: list[str] = []

    def _stash(m: re.Match[str]) -> str:
        idx = len(saved)
        saved.append(m.group(0))
        return f"\x00{idx}\x00"

    protected = _QUOTED_RE.sub(_stash, raw)
    protected = _URL_RE.sub(_stash, protected)

    # Do not split idioms like "save and exit" when no other separator exists.
    if _UNSPLITTABLE_AND_RE.fullmatch(protected.strip()):
        return [raw]

    # Split on explicit sequential/list separators outside protected spans.
    # Avoid splitting "please wait" into a separate outcome.
    parts = re.split(
        r"\s*(?:;\s*|,\s+and\s+then\s+|\s+and\s+then\s+|\s+then\s+|,\s+and\s+|\s+after\s+that\s+|,\s+(?=(?:open|launch|type|write|enter|click|press|fill|scroll|navigate|go\s+to|visit|read|check|verify|close|switch|wait|submit|save|select)\b))",
        protected,
        flags=re.I,
    )

    # Split plain " and " only when the right-hand side begins with an action verb
    # or clearly starts a second clause.
    expanded: list[str] = []
    for p in parts:
        sub = re.split(
            r"\s+and\s+(?=(?:open|launch|start|run|type|write|enter|input|fill|click|press|tap|select|toggle|enable|disable|scroll|navigate|go\s+to|visit|read|extract|get|check|switch|focus|close|quit|submit|send|save|browser_)\b)",
            p,
            flags=re.I,
        )
        expanded.extend(sub)

    def _restore(s: str) -> str:
        return re.sub(r"\x00(\d+)\x00", lambda m: saved[int(m.group(1))], s)

    clauses: list[str] = []
    for part in expanded:
        c = _restore(part).strip(" .,\t\r\n")
        if not c:
            continue
        # Drop pure trailing "wait" / "please" filler clauses.
        if c.lower() in ("wait", "please", "please wait", "for me", "thank you", "thanks"):
            continue
        clauses.append(c)

    return clauses if clauses else [raw]


def _classify_clause(clause: str) -> tuple[str, str, str, bool]:
    """Return (kind, expected_target, expected_text, actionable)."""
    c = _TRAILING_FILLER_RE.sub("", clause.strip()).strip()
    if not c:
        return "informational", "", "", False

    m = _OPEN_RE.match(c)
    if m:
        rest = _strip_quotes(m.group(1).strip())
        url_m = _URL_RE.search(rest)
        if url_m:
            return "open_url", url_m.group(0).rstrip(".,;)"), "", True
        target = _TRAILING_FILLER_RE.sub("", rest).strip()
        target = re.sub(r"\b(?:in browser|on screen|for me)\b", "", target, flags=re.I).strip()
        return "open_app", target, "", True

    m = _TYPE_RE.match(c)
    if m:
        rest = m.group(1).strip()
        quoted, outside = _extract_quoted_or_rest(rest)
        if quoted:
            target = re.sub(r"^(?:in|into|to|on)\s+", "", outside, flags=re.I).strip()
            return "type_text", target, quoted, True
        # e.g., "type hello into notepad"
        in_m = re.match(r"(.+?)\s+(?:in|into|to|on)\s+(.+)$", rest, re.I)
        if in_m:
            return "type_text", in_m.group(2).strip(), _strip_quotes(in_m.group(1)), True
        return "type_text", "", _strip_quotes(rest), True

    m = _FILL_RE.match(c)
    if m:
        rest = m.group(1).strip()
        quoted, outside = _extract_quoted_or_rest(rest)
        with_m = re.match(r"(.+?)\s+(?:with|as|=)\s+(.+)$", rest, re.I)
        if with_m:
            return "browser_fill", _strip_quotes(with_m.group(1)), _strip_quotes(with_m.group(2)), True
        return "browser_fill", _strip_quotes(outside or rest), quoted, True

    m = _CLICK_RE.match(c)
    if m:
        verb_word = c.split()[0].lower()
        rest = _strip_quotes(m.group(1).strip())
        if verb_word == "press" and re.fullmatch(r"(?:enter|return|esc|escape|tab|space|[a-z0-9]+(?:\+[a-z0-9]+){1,3})", rest, re.I):
            return "press", rest.lower(), "", True
        if verb_word in ("click", "tap", "select", "choose", "toggle", "enable", "disable", "submit", "send", "save"):
            return "click", rest, "", True
        return "press", rest.lower(), "", True

    m = _SCROLL_RE.match(c)
    if m:
        return "scroll", (m.group(1) or "down").lower(), "", True

    m = _READ_RE.match(c)
    if m:
        return "browser_read", c, "", True

    m = _WAIT_RE.match(c)
    if m:
        return "wait", m.group(1).strip(), "", True

    m = _SWITCH_RE.match(c)
    if m:
        return "open_app", _strip_quotes(m.group(1).strip()), "", True

    m = _CLOSE_RE.match(c)
    if m:
        return "click", f"close {_strip_quotes(m.group(1).strip())}", "", True

    return "informational", "", "", False


def decompose_goal(
    goal: str,
    *,
    required_outcomes: Optional[list[str]] = None,
) -> list[RequiredOutcome]:
    """Decompose a task goal into explicit RequiredOutcome records."""
    if required_outcomes:
        raw_clauses = [str(x).strip() for x in required_outcomes if str(x).strip()]
    else:
        raw_clauses = _split_clauses(goal)

    if not raw_clauses:
        return []

    outcomes: list[RequiredOutcome] = []
    for idx, clause in enumerate(raw_clauses, start=1):
        kind, tgt, txt, actionable = _classify_clause(clause)
        outcomes.append(RequiredOutcome(
            outcome_id=f"O{idx}",
            description=clause,
            kind=kind,
            expected_target=tgt,
            expected_text=txt,
            actionable=actionable,
            status=OUTCOME_PENDING,
        ))
    return outcomes


class GoalTracker:
    """Tracks independent required outcomes and validates honest final completion."""

    def __init__(
        self,
        goal: str,
        *,
        required_outcomes: Optional[list[str]] = None,
    ) -> None:
        self.goal = str(goal or "").strip()
        self.outcomes = decompose_goal(self.goal, required_outcomes=required_outcomes)
        self._explicit_outcomes = bool(required_outcomes)
        self._last_verify_statuses: dict[int, str] = {}

    def _match_outcome(self, verb: str, args: dict[str, Any]) -> Optional[RequiredOutcome]:
        """Return the best matching unresolved outcome for an executed DSL command."""
        if not self.outcomes or verb in ("say", "done"):
            return None

        target_str = str(
            args.get("target")
            or args.get("name")
            or args.get("selector")
            or args.get("description")
            or args.get("keys")
            or args.get("direction")
            or ""
        ).strip().lower()
        text_str = str(args.get("text") or "").strip().lower()

        best: Optional[tuple[int, RequiredOutcome]] = None
        for oc in self.outcomes:
            if oc.status == OUTCOME_VERIFIED:
                continue
            score = 0
            oc_tgt = oc.expected_target.lower()
            oc_txt = oc.expected_text.lower()
            oc_toks = _tokens(oc.description)

            if verb == "open":
                is_url = target_str.startswith(("http://", "https://"))
                if is_url and oc.kind == "open_url":
                    score += 10
                elif (not is_url) and oc.kind == "open_app":
                    score += 10
                else:
                    continue  # Never let `open` satisfy a `type` or `click` outcome!
                if oc_tgt and (oc_tgt in target_str or target_str in oc_tgt):
                    score += 8
                score += len(_tokens(target_str) & oc_toks) * 2
            elif verb == "type":
                if oc.kind not in ("type_text", "browser_fill"):
                    continue
                score += 10
                if oc_txt and (oc_txt in text_str or text_str in oc_txt):
                    score += 10
                score += len(_tokens(text_str) & oc_toks) * 2
            elif verb == "browser_fill":
                if oc.kind not in ("browser_fill", "type_text"):
                    continue
                score += 11
                if oc_tgt and (oc_tgt in target_str or target_str in oc_tgt):
                    score += 6
                if oc_txt and (oc_txt in text_str or text_str in oc_txt):
                    score += 8
            elif verb == "browser_click":
                if oc.kind not in ("click", "browser_click", "open_url"):
                    continue
                score += 10
                if oc_tgt and (oc_tgt in target_str or target_str in oc_tgt):
                    score += 8
                score += len(_tokens(target_str) & oc_toks) * 2
            elif verb == "browser_read":
                if oc.kind != "browser_read":
                    continue
                score += 12
            elif verb in ("click", "point"):
                if oc.kind not in ("click", "browser_click", "generic"):
                    continue
                score += 8
                if oc_tgt and target_str and (oc_tgt in target_str or target_str in oc_tgt):
                    score += 8
                score += len(_tokens(target_str) & oc_toks) * 2
            elif verb == "press":
                if oc.kind not in ("press", "click", "generic"):
                    continue
                score += 8
                if oc_tgt and oc_tgt == target_str:
                    score += 8
            elif verb == "scroll":
                if oc.kind != "scroll":
                    continue
                score += 10
                if oc_tgt and oc_tgt == target_str:
                    score += 4
            elif verb == "wait":
                if oc.kind != "wait":
                    continue
                score += 10

            # Slightly prefer earlier pending outcomes on ties.
            if oc.status == OUTCOME_PENDING:
                score += 1

            if score >= 8 and (best is None or score > best[0]):
                best = (score, oc)

        if best is not None:
            return best[1]

        # Only fall back to an unmatched outcome when it is explicitly generic/informational
        # (never let an `open` step mark a `type` clause as completed).
        for oc in self.outcomes:
            if oc.status == OUTCOME_PENDING and oc.kind in ("generic", "informational"):
                return oc
        return None

    def record_step(
        self,
        step_index: int,
        verb: str,
        args: dict[str, Any],
        step_status: str,
        detail: str,
        verify_status: str = "",
        *,
        snap_before_title: str = "",
        snap_after_title: str = "",
    ) -> Optional[str]:
        """Update outcome tracking after executing one DSL command.

        Returns matched outcome_id, or None if step did not match an outcome.
        """
        oc = self._match_outcome(verb, args)
        if oc is None:
            return None

        oc.action_steps.append(step_index)
        self._last_verify_statuses[step_index] = verify_status
        det_low = str(detail or "").lower()

        if step_status == "cancelled":
            oc.status = OUTCOME_CANCELLED
            oc.evidence = f"step #{step_index} cancelled: {detail[:80]}"
            return oc.outcome_id

        if step_status in ("failed", "blocked"):
            oc.status = OUTCOME_FAILED
            oc.evidence = f"step #{step_index} {step_status}: {detail[:80]}"
            return oc.outcome_id

        # Honest verification: pixel change alone does NOT prove arbitrary goal success.
        screen_changed = (verify_status == "changed_unverified")
        explicit_done = ("status=done" in det_low) or ("verified=true" in det_low) or ("ok=true" in det_low)
        explicit_unverified = ("unverified" in det_low) or ("status=started" in det_low)
        title_changed = bool(
            snap_after_title
            and snap_before_title.strip().lower() != snap_after_title.strip().lower()
        )
        title_matches_target = bool(
            oc.expected_target
            and snap_after_title
            and oc.expected_target.lower() in snap_after_title.lower()
        )

        if verb == "open":
            # For explicit URL/app launch: require either title match after change,
            # or explicit status=done WITH settled screen change (never `started` alone).
            if title_changed and title_matches_target:
                oc.status = OUTCOME_VERIFIED
                oc.evidence = f"window changed to matching title {snap_after_title!r}"
            elif title_changed and oc.expected_target and oc.expected_target.lower() not in snap_after_title.lower():
                oc.status = OUTCOME_CHANGED_UNVERIFIED
                oc.evidence = f"screen changed to {snap_after_title!r}, target {oc.expected_target!r} not confirmed"
            elif explicit_done and screen_changed and not explicit_unverified:
                oc.status = OUTCOME_VERIFIED
                oc.evidence = f"open returned done and screen settled ({detail[:60]})"
            elif step_status == "success" and not explicit_unverified and verify_status == "":
                # No thumbnail grabber configured; rely cautiously on explicit done only.
                if explicit_done:
                    oc.status = OUTCOME_VERIFIED
                    oc.evidence = f"action returned explicit done ({detail[:60]})"
                else:
                    oc.status = OUTCOME_CHANGED_UNVERIFIED
                    oc.evidence = f"no post-action screen check ({detail[:60]})"
            else:
                oc.status = OUTCOME_CHANGED_UNVERIFIED
                oc.evidence = f"open dispatched ({verify_status or 'unverified'}): {detail[:60]}"
        elif verb in ("type", "browser_fill"):
            if "verified" in det_low and "unverified" not in det_low:
                oc.status = OUTCOME_VERIFIED
                oc.evidence = f"typed text verified ({detail[:60]})"
            elif explicit_done and not explicit_unverified:
                oc.status = OUTCOME_VERIFIED
                oc.evidence = f"fill completed ({detail[:60]})"
            elif step_status == "success" and not explicit_unverified and bool(re.search(r"\bok\b", det_low)):
                oc.status = OUTCOME_VERIFIED
                oc.evidence = f"type reported ok ({detail[:60]})"
            else:
                oc.status = OUTCOME_CHANGED_UNVERIFIED
                oc.evidence = f"text input dispatched without read-back proof ({detail[:60]})"
        elif verb == "browser_read":
            if step_status == "success" and not explicit_unverified:
                oc.status = OUTCOME_VERIFIED
                oc.evidence = f"browser_read returned content ({detail[:60]})"
            else:
                oc.status = OUTCOME_CHANGED_UNVERIFIED
                oc.evidence = f"browser_read unverified ({detail[:60]})"
        elif verb == "browser_click":
            if explicit_done and not explicit_unverified:
                oc.status = OUTCOME_VERIFIED
                oc.evidence = f"browser_click completed ({detail[:60]})"
            elif screen_changed or explicit_unverified:
                oc.status = OUTCOME_CHANGED_UNVERIFIED
                oc.evidence = f"browser_click changed state without final-state proof ({detail[:60]})"
            else:
                oc.status = OUTCOME_CHANGED_UNVERIFIED
                oc.evidence = f"browser_click dispatched without post-action proof ({detail[:60]})"
        elif verb in ("wait", "scroll", "press"):
            if step_status == "success":
                oc.status = OUTCOME_VERIFIED if not explicit_unverified else OUTCOME_CHANGED_UNVERIFIED
                oc.evidence = f"{verb} succeeded ({detail[:60]})"
            else:
                oc.status = OUTCOME_CHANGED_UNVERIFIED
                oc.evidence = f"{verb} unverified ({detail[:60]})"
        else:
            oc.status = OUTCOME_CHANGED_UNVERIFIED
            oc.evidence = f"{verb} changed screen without semantic verification"

        return oc.outcome_id

    def evaluate_final(
        self,
        *,
        latest_snap: Any = None,
        steps: Optional[list[Any]] = None,
        actions_executed: int = 0,
        final_verifier: Optional[Callable[[list[RequiredOutcome], Any, list[Any]], dict[str, tuple[Optional[bool], str]]]] = None,
        cancelled: bool = False,
        model_summary: str = "",
        model_emitted_done: bool = False,
    ) -> GoalEvaluation:
        """Verify final state of EVERY required outcome and compute honest task status."""
        step_list = list(steps or [])

        if cancelled:
            for oc in self.outcomes:
                if oc.status in (OUTCOME_PENDING, OUTCOME_IN_PROGRESS):
                    oc.status = OUTCOME_CANCELLED
                    oc.evidence = oc.evidence or "task cancelled before outcome finished"
            return self._build_eval(
                TASK_CANCELLED,
                model_summary or "task cancelled by user or stop controller",
            )

        # Apply authoritative caller-supplied final-state verifier when provided.
        if final_verifier is not None:
            try:
                verdicts = final_verifier(self.outcomes, latest_snap, step_list) or {}
            except Exception as exc:
                for oc in self.outcomes:
                    if oc.status != OUTCOME_FAILED:
                        oc.status = OUTCOME_UNVERIFIABLE
                        oc.evidence = f"final verifier error: {type(exc).__name__}"
                verdicts = {}
            for oc in self.outcomes:
                v = verdicts.get(oc.outcome_id)
                if v is None:
                    continue
                ok, reason = v
                if ok is True:
                    oc.status = OUTCOME_VERIFIED
                    oc.evidence = reason or "verified by final-state oracle"
                elif ok is False:
                    oc.status = OUTCOME_FAILED
                    oc.evidence = reason or "final state failed verification"
                else:
                    oc.status = OUTCOME_UNVERIFIABLE
                    oc.evidence = reason or "final state could not be verified in this environment"

        # Any actionable outcome with no executed action is explicitly skipped.
        for oc in self.outcomes:
            if oc.status == OUTCOME_PENDING and oc.actionable:
                oc.status = OUTCOME_SKIPPED
                oc.evidence = oc.evidence or "no action executed for this required outcome"

        # Check counts.
        n_total = len(self.outcomes)
        n_verified = sum(1 for o in self.outcomes if o.status == OUTCOME_VERIFIED)
        n_failed = sum(1 for o in self.outcomes if o.status == OUTCOME_FAILED)
        n_skipped = sum(1 for o in self.outcomes if o.status == OUTCOME_SKIPPED)
        n_changed = sum(1 for o in self.outcomes if o.status == OUTCOME_CHANGED_UNVERIFIED)
        n_unver = sum(1 for o in self.outcomes if o.status == OUTCOME_UNVERIFIABLE)
        n_cancelled = sum(1 for o in self.outcomes if o.status == OUTCOME_CANCELLED)
        n_actionable = sum(1 for o in self.outcomes if o.actionable)

        # Decision table — NEVER promote incomplete tasks to STATUS_SUCCESS!
        if n_cancelled > 0:
            return self._build_eval(
                TASK_CANCELLED,
                model_summary or "task cancelled before all outcomes completed",
            )

        if n_failed > 0:
            failed_desc = "; ".join(f"{o.outcome_id}:{o.evidence}" for o in self.outcomes if o.status == OUTCOME_FAILED)[:160]
            if n_verified > 0:
                return self._build_eval(
                    TASK_PARTIAL_SUCCESS,
                    f"partial completion ({n_verified}/{n_total} verified, {n_failed} failed: {failed_desc})",
                )
            return self._build_eval(
                TASK_FAILED,
                f"final verification failed ({n_failed}/{n_total} failed: {failed_desc})",
            )

        # All outcomes explicitly verified.
        if n_total > 0 and n_verified == n_total:
            return self._build_eval(
                TASK_SUCCESS,
                model_summary or f"all {n_total} required outcome(s) verified",
            )

        # Pure informational/conversational query with zero actionable outcomes & no failed oracle.
        if n_actionable == 0 and actions_executed == 0 and n_unver == 0 and n_skipped == 0 and not self._explicit_outcomes:
            if model_emitted_done:
                return self._build_eval(TASK_SUCCESS, model_summary or "completed informational response")
            return self._build_eval(TASK_FAILED, model_summary or "task did not complete")

        # Partial success: some outcomes verified, others skipped/unverified/changed.
        if n_verified > 0 and (n_skipped > 0 or n_changed > 0 or n_unver > 0):
            incomplete = "; ".join(
                f"{o.outcome_id}({o.status})" for o in self.outcomes if o.status != OUTCOME_VERIFIED
            )
            prefix = "premature completion rejected — " if model_emitted_done else ""
            return self._build_eval(
                TASK_PARTIAL_SUCCESS,
                f"{prefix}only {n_verified}/{n_total} outcome(s) verified; incomplete: {incomplete}",
            )

        if n_unver > 0 and n_verified == 0:
            reasons = "; ".join(f"{o.outcome_id}: {o.evidence}" for o in self.outcomes if o.status == OUTCOME_UNVERIFIABLE)[:160]
            return self._build_eval(
                TASK_UNVERIFIABLE,
                f"could not verify final state ({reasons})",
            )

        if n_changed > 0 and n_verified == 0:
            if n_skipped > 0:
                incomplete = ", ".join(o.outcome_id for o in self.outcomes if o.status == OUTCOME_SKIPPED)
                return self._build_eval(
                    TASK_CHANGED_UNVERIFIED,
                    f"incomplete multi-step task: screen changed, but {incomplete} never executed",
                )
            return self._build_eval(
                TASK_CHANGED_UNVERIFIED,
                model_summary or f"screen changed without verified completion ({n_changed}/{n_total} unverified)",
            )

        if n_skipped > 0:
            missing = ", ".join(f"{o.outcome_id} ({o.description[:40]})" for o in self.outcomes if o.status == OUTCOME_SKIPPED)[:160]
            prefix = "model emitted done with skipped outcome(s): " if model_emitted_done else "skipped outcome(s): "
            return self._build_eval(TASK_FAILED, f"{prefix}{missing}")

        return self._build_eval(
            TASK_FAILED,
            model_summary or "task did not satisfy required outcomes",
        )

    def _build_eval(self, status: str, summary: str) -> GoalEvaluation:
        return GoalEvaluation(
            status=status,
            summary=summary,
            outcomes=[o.to_dict() for o in self.outcomes],
            verified_count=sum(1 for o in self.outcomes if o.status == OUTCOME_VERIFIED),
            total_count=len(self.outcomes),
            failed_count=sum(1 for o in self.outcomes if o.status == OUTCOME_FAILED),
            skipped_count=sum(1 for o in self.outcomes if o.status == OUTCOME_SKIPPED),
            unverifiable_count=sum(1 for o in self.outcomes if o.status == OUTCOME_UNVERIFIABLE),
        )
