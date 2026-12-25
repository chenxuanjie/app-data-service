"""Server-side sanitizer for internal citation protocol markers.

Mirrors the client-side `citation_text_sanitizer.dart` contract so that:
- Streaming non-rule deltas, buffered rule answers, persisted checkpoints,
  recovery `GET /{thread_id}` payloads, and SSE replays emit identical text.
- Recognized internal citation markers (`\\uE200cite...\\uE201`, `[[E...]]`,
  `[E...]`, `[W...]`, `[ev_...]`, `[turn0search0]`, `[cite:E01]`) are removed.
- Normal brackets (`[2人局]`, `[攻击牌]`), Markdown links (`[E01](url)`),
  reference links (`[E01][ref]`), reference definitions (`[E01]: url`), inline
  code spans, fenced code blocks, and surrounding punctuation are preserved.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

_MAX_PENDING_MARKER_LENGTH = 128

_EVIDENCE_ID_TOKEN_RE = re.compile(
    r"^(?:E(?:[0-9a-fA-F]{10})?\d{1,3}|W\d{1,3}|ev_[A-Za-z0-9_-]{1,32}|turn\d+(?:search|view|news|file)\d+)$"
)

_PUA_CITE_COMPLETE_RE = re.compile(
    r"^(?:\uE200\s*cite(?:[\uE202\s,;、]+[A-Za-z0-9_.:/-]{1,64})*\s*\uE201"
    r"|[\uE000-\uF8FF]\s*cite(?:[\uE000-\uF8FF\s,;、]+[A-Za-z0-9_.:/-]{1,64})+\s*[\uE000-\uE201\uE203-\uF8FF])$",
    re.IGNORECASE,
)

_PUA_CITE_PREFIX_RE = re.compile(
    r"^[\uE000-\uF8FF](?:\s*(?:c(?:i(?:t(?:e(?:[\uE000-\uF8FF\s,;、]+[A-Za-z0-9_.:/-]{0,64})*\s*)?)?)?)?)?$",
    re.IGNORECASE,
)

_PUA_TRUNCATED_TAIL_RE = re.compile(
    r"^[\uE000-\uF8FF]\s*cite(?:[\uE000-\uF8FF\s,;、]+[A-Za-z0-9_.:/-]{0,64})*\s*$",
    re.IGNORECASE,
)

_PUA_CONTROL_START_RE = re.compile(
    r"^[\uE200-\uE20F](?:\s*c(?:i(?:t(?:e)?)?)?)?$",
    re.IGNORECASE,
)

_DOUBLE_BRACKET_COMPLETE_RE = re.compile(
    r"^\[\[\s*(?:cite\s*:\s*)?"
    r"(?:E(?:[0-9a-fA-F]{10})?\d{1,3}|W\d{1,3}|ev_[A-Za-z0-9_-]{1,32}|turn\d+(?:search|view|news|file)\d+)"
    r"(?:\s*[,;、]\s*(?:E(?:[0-9a-fA-F]{10})?\d{1,3}|W\d{1,3}|ev_[A-Za-z0-9_-]{1,32}|turn\d+(?:search|view|news|file)\d+))*"
    r"\s*\]\]$"
)

_SINGLE_BRACKET_COMPLETE_RE = re.compile(
    r"^\[\s*(?:cite\s*:\s*)?"
    r"(?:E(?:[0-9a-fA-F]{10})?\d{1,3}|W\d{1,3}|ev_[A-Za-z0-9_-]{1,32}|turn\d+(?:search|view|news|file)\d+)"
    r"(?:\s*[,;、]\s*(?:E(?:[0-9a-fA-F]{10})?\d{1,3}|W\d{1,3}|ev_[A-Za-z0-9_-]{1,32}|turn\d+(?:search|view|news|file)\d+))*"
    r"\s*\]$"
)

_BRACKET_PREFIX_ALLOWED_RE = re.compile(
    r"^\[(?:\[)?\s*(?:c(?:i(?:t(?:e(?:\s*:\s*)?)?)?)?)?[A-Za-z0-9_,;、:\-\s]*\]?$"
)

_CITE_PREFIX_PARTIAL_RE = re.compile(r"^cite\s*:?\s*$")
_CITE_PREFIX_RE = re.compile(r"^cite\s*:\s*")
_PUA_CITE_HEAD_RE = re.compile(r"^[\uE000-\uF8FF]\s*cite", re.IGNORECASE)
_PUA_SPLIT_RE = re.compile(r"[\uE000-\uF8FF\s,;、]+")
_SEP_RE = re.compile(r"[,;、]")
_DIGITS_1_3_RE = re.compile(r"^\d{1,3}$")
_HEX_1_10_RE = re.compile(r"^[0-9a-fA-F]{1,10}$")
_HEX_10_DIGITS_RE = re.compile(r"^[0-9a-fA-F]{10}\d{1,3}$")
_W_PREFIX_RE = re.compile(r"^W\d{0,3}$")
_EV_PREFIX_RE = re.compile(r"^ev_[A-Za-z0-9_-]{0,32}$")
_TURN_PREFIX_RE = re.compile(r"^turn(\d+)(.*)$")
_ONLY_DIGITS_RE = re.compile(r"^\d*$")

_TERMINAL_PUNCTUATION = frozenset(".,;:!?)。，、；：！？）》」』”")


def _is_pua(ch: str) -> bool:
    code = ord(ch)
    return 0xE000 <= code <= 0xF8FF


def _is_horizontal_space(ch: str) -> bool:
    return ch in (" ", "\t")


def _is_valid_evidence_list(raw: str) -> bool:
    inner = raw.strip()
    if not inner:
        return False
    prefix = _CITE_PREFIX_RE.match(inner)
    if prefix:
        inner = inner[prefix.end() :].strip()
    if not inner:
        return False
    return all(_EVIDENCE_ID_TOKEN_RE.match(part.strip()) for part in _SEP_RE.split(inner))


def _is_evidence_token_prefix(token: str) -> bool:
    if not token or len(token) > 40:
        return False
    if token.startswith("E"):
        if len(token) == 1:
            return True
        rest = token[1:]
        return bool(
            _DIGITS_1_3_RE.match(rest) or _HEX_1_10_RE.match(rest) or _HEX_10_DIGITS_RE.match(rest)
        )
    if token.startswith("W"):
        return bool(_W_PREFIX_RE.match(token))
    if token.startswith("e"):
        return "ev_".startswith(token) or bool(_EV_PREFIX_RE.match(token))
    if token.startswith("t"):
        if "turn".startswith(token):
            return True
        matched = _TURN_PREFIX_RE.match(token)
        if not matched:
            return False
        suffix = matched.group(2)
        if not suffix:
            return True
        for kind in ("search", "view", "news", "file"):
            if kind.startswith(suffix):
                return True
            if suffix.startswith(kind):
                return bool(_ONLY_DIGITS_RE.match(suffix[len(kind) :]))
        return False
    return False


def _is_bracket_marker_prefix(candidate: str) -> bool:
    if not candidate or len(candidate) > _MAX_PENDING_MARKER_LENGTH:
        return False
    if not candidate.startswith("["):
        return False
    if not _BRACKET_PREFIX_ALLOWED_RE.match(candidate):
        return False
    is_double = candidate.startswith("[[")
    inner = candidate[2:] if is_double else candidate[1:]
    if inner.endswith("]"):
        if not is_double:
            return False
        return _is_valid_evidence_list(inner[:-1])
    inner = inner.lstrip()
    if not inner:
        return True
    if "cite:".startswith(inner) or (
        inner.startswith("cite") and _CITE_PREFIX_PARTIAL_RE.match(inner)
    ):
        return True
    if inner.startswith("cite"):
        prefix = _CITE_PREFIX_RE.match(inner)
        if not prefix:
            return False
        inner = inner[prefix.end() :]
        if not inner:
            return True
    parts = _SEP_RE.split(inner)
    for part in parts[:-1]:
        if not _EVIDENCE_ID_TOKEN_RE.match(part.strip()):
            return False
    tail = parts[-1].strip()
    if not tail:
        return True
    return _is_evidence_token_prefix(tail)


def _is_complete_removable_marker(text: str) -> bool:
    return bool(
        _PUA_CITE_COMPLETE_RE.match(text)
        or _DOUBLE_BRACKET_COMPLETE_RE.match(text)
        or _SINGLE_BRACKET_COMPLETE_RE.match(text)
    )


def _extract_marker_tokens(marker: str) -> list[str]:
    if _DOUBLE_BRACKET_COMPLETE_RE.match(marker):
        inner = marker[2:-2].strip()
    elif _SINGLE_BRACKET_COMPLETE_RE.match(marker):
        inner = marker[1:-1].strip()
    elif _PUA_CITE_COMPLETE_RE.match(marker):
        head = _PUA_CITE_HEAD_RE.match(marker)
        if not head:
            return []
        return [
            token
            for token in _PUA_SPLIT_RE.split(marker[head.end() :])
            if token and _EVIDENCE_ID_TOKEN_RE.match(token)
        ]
    else:
        return []
    prefix = _CITE_PREFIX_RE.match(inner)
    if prefix:
        inner = inner[prefix.end() :].strip()
    if not inner:
        return []
    return [part.strip() for part in _SEP_RE.split(inner) if part.strip()]


def _format_marker_replacement(marker: str, evidence_index: Mapping[str, int] | None) -> str:
    if evidence_index is None:
        return ""
    seen: set[int] = set()
    parts: list[str] = []
    for token in _extract_marker_tokens(marker):
        index = evidence_index.get(token)
        if type(index) is int and index >= 1 and index not in seen:
            seen.add(index)
            parts.append(f"[{index}]")
    return "".join(parts)


def sanitize_citation_text(text: str, evidence_index: Mapping[str, int] | None = None) -> str:
    """Sanitize complete assistant text in a single idempotent pass."""
    if not text:
        return text
    buf = CitationTextSanitizerBuffer(evidence_index=evidence_index)
    head = buf.add(text)
    tail = buf.finish()
    return head + tail


class CitationTextSanitizerBuffer:
    """Streaming citation marker sanitizer with a bounded tail buffer."""

    def __init__(self, evidence_index: Mapping[str, int] | None = None) -> None:
        self._evidence_index: dict[str, int] | None = (
            dict(evidence_index) if evidence_index is not None else None
        )
        self._pending: list[str] = []
        self._held_space = ""
        self._had_non_space_before_held_space = False
        self._removed_since_last_emit = False

        # Fenced code block state.
        self._at_line_start = True
        self._line_indent = 0
        self._fence_char: str | None = None
        self._fence_length = 0
        self._fence_candidate: list[str] = []

        # Inline code span state.
        self._inline_code_ticks = 0
        self._tick_run = 0
        self._inline_code_prev_newline = False

    def set_evidence_index(self, evidence_index: Mapping[str, int] | None) -> None:
        """Attach or clear the confirmed evidence-ID to 1-based display index mapping."""
        self._evidence_index = dict(evidence_index) if evidence_index is not None else None

    def add(self, chunk: str) -> str:
        if not chunk:
            return ""
        out: list[str] = []
        for ch in chunk:
            self._process_char(ch, out)
        return "".join(out)

    def finish(self) -> str:
        out: list[str] = []
        if self._fence_candidate:
            raw = "".join(self._fence_candidate)
            self._fence_candidate.clear()
            self._emit_literal(raw, out)
        if self._tick_run > 0:
            ticks = "`" * self._tick_run
            self._tick_run = 0
            self._emit_literal(ticks, out)
        if self._pending:
            candidate = "".join(self._pending)
            self._pending.clear()
            if _is_complete_removable_marker(candidate):
                self._consume_marker(candidate, out)
            elif _PUA_TRUNCATED_TAIL_RE.match(candidate) or _PUA_CONTROL_START_RE.match(candidate):
                self._mark_removed()
            else:
                self._emit_literal(candidate, out)
        if self._held_space:
            if not self._removed_since_last_emit:
                out.append(self._held_space)
            self._held_space = ""
            self._had_non_space_before_held_space = False
        self._removed_since_last_emit = False
        return "".join(out)

    def _process_char(self, ch: str, out: list[str]) -> None:
        # 1. Inside fenced code block: emit verbatim until matching closing fence.
        if self._fence_char is not None:
            self._flush_pending_as_literal(out)
            self._flush_held_space(out)
            out.append(ch)
            if ch == "\n":
                self._check_closing_fence()
                self._at_line_start = True
                self._line_indent = 0
                self._fence_candidate.clear()
            elif self._at_line_start:
                if ch == " " and not self._fence_candidate and self._line_indent < 4:
                    self._line_indent += 1
                elif ch == self._fence_char and self._line_indent <= 3:
                    self._fence_candidate.append(ch)
                elif self._fence_candidate and ch in (" ", "\t", "\r"):
                    pass
                else:
                    self._at_line_start = False
                    self._fence_candidate.clear()
            return

        # 2. Inside inline code span: emit verbatim until matching backticks or blank line.
        if self._inline_code_ticks > 0:
            self._flush_pending_as_literal(out)
            self._flush_held_space(out)
            if ch == "`":
                self._tick_run += 1
                out.append("`")
                return
            if self._tick_run > 0:
                if self._tick_run == self._inline_code_ticks:
                    self._inline_code_ticks = 0
                self._tick_run = 0
            if self._inline_code_ticks > 0:
                out.append(ch)
                if ch == "\n":
                    if self._inline_code_prev_newline:
                        self._inline_code_ticks = 0
                        self._inline_code_prev_newline = False
                    else:
                        self._inline_code_prev_newline = True
                    self._at_line_start = True
                    self._line_indent = 0
                elif ch != "\r":
                    self._inline_code_prev_newline = False
                    self._at_line_start = False
                return

        # 3. Buffered backtick run outside code spans.
        if self._tick_run > 0:
            if ch == "`":
                self._tick_run += 1
                return
            run = self._tick_run
            self._tick_run = 0
            if self._at_line_start and self._line_indent <= 3 and run >= 3:
                self._fence_char = "`"
                self._fence_length = run
                self._at_line_start = False
                self._flush_held_space(out)
                out.append("`" * run)
                out.append(ch)
                if ch == "\n":
                    self._at_line_start = True
                    self._line_indent = 0
                return
            self._inline_code_ticks = run
            self._flush_held_space(out)
            out.append("`" * run)
            self._at_line_start = False
            out.append(ch)
            if ch == "\n":
                self._at_line_start = True
                self._line_indent = 0
            return

        # 4. Tilde fence opening at line start.
        if self._fence_candidate:
            if ch == "~":
                self._fence_candidate.append("~")
                return
            tildes = "".join(self._fence_candidate)
            self._fence_candidate.clear()
            if len(tildes) >= 3:
                self._fence_char = "~"
                self._fence_length = len(tildes)
                self._at_line_start = False
                self._flush_held_space(out)
                out.append(tildes)
                out.append(ch)
                if ch == "\n":
                    self._at_line_start = True
                    self._line_indent = 0
                return
            self._emit_literal(tildes, out)

        # 5. Advance potential marker in _pending.
        if self._pending:
            current = "".join(self._pending)
            if _SINGLE_BRACKET_COMPLETE_RE.match(current):
                self._pending.clear()
                if ch in ("(", "[", ":"):
                    self._emit_literal(current, out)
                    self._process_char(ch, out)
                    return
                self._consume_marker(current, out)
                self._process_char(ch, out)
                return

            nxt = current + ch
            if len(nxt) <= _MAX_PENDING_MARKER_LENGTH:
                if _PUA_CITE_COMPLETE_RE.match(nxt) or _DOUBLE_BRACKET_COMPLETE_RE.match(nxt):
                    self._pending.clear()
                    self._consume_marker(nxt, out)
                    return
                if _SINGLE_BRACKET_COMPLETE_RE.match(nxt):
                    self._pending.append(ch)
                    return
                if (_is_pua(current[0]) and _PUA_CITE_PREFIX_RE.match(nxt)) or (
                    current.startswith("[") and _is_bracket_marker_prefix(nxt)
                ):
                    self._pending.append(ch)
                    return

            self._pending.clear()
            self._emit_literal(current, out)
            self._process_char(ch, out)
            return

        # 6. Opening code delimiters.
        if ch == "`":
            self._tick_run = 1
            return
        if ch == "~" and self._at_line_start and self._line_indent <= 3:
            self._fence_candidate.append("~")
            return

        # 7. Potential start of an internal citation marker.
        if _is_pua(ch) or ch == "[":
            self._pending.append(ch)
            return

        # 8. Normal text emission.
        self._emit_normal_char(ch, out)

    def _check_closing_fence(self) -> None:
        if len(self._fence_candidate) >= self._fence_length:
            self._fence_char = None
            self._fence_length = 0

    def _consume_marker(self, marker: str, out: list[str]) -> None:
        replacement = _format_marker_replacement(marker, self._evidence_index)
        if replacement:
            self._emit_literal(replacement, out)
        else:
            self._mark_removed()

    def _mark_removed(self) -> None:
        self._removed_since_last_emit = True

    def _flush_pending_as_literal(self, out: list[str]) -> None:
        if not self._pending:
            return
        raw = "".join(self._pending)
        self._pending.clear()
        self._emit_literal(raw, out)

    def _flush_held_space(self, out: list[str]) -> None:
        if not self._held_space:
            return
        out.append(self._held_space)
        self._held_space = ""
        self._had_non_space_before_held_space = False

    def _emit_literal(self, text: str, out: list[str]) -> None:
        for ch in text:
            self._emit_normal_char(ch, out)

    def _emit_normal_char(self, ch: str, out: list[str]) -> None:
        if ch == "\n":
            if self._held_space:
                if not self._removed_since_last_emit:
                    out.append(self._held_space)
                self._held_space = ""
            self._removed_since_last_emit = False
            self._had_non_space_before_held_space = False
            self._at_line_start = True
            self._line_indent = 0
            out.append("\n")
            return

        if self._at_line_start and ch == " ":
            self._line_indent += 1
            out.append(" ")
            return

        if _is_horizontal_space(ch):
            if self._removed_since_last_emit and self._held_space:
                return
            if self._removed_since_last_emit and self._at_line_start:
                return
            if not self._at_line_start and not self._held_space:
                self._held_space = ch
                self._had_non_space_before_held_space = True
                return
            self._flush_held_space(out)
            out.append(ch)
            return

        if self._held_space:
            drop_before_punct = (
                self._removed_since_last_emit
                and self._had_non_space_before_held_space
                and ch in _TERMINAL_PUNCTUATION
            )
            if not drop_before_punct:
                out.append(self._held_space)
            self._held_space = ""
            self._had_non_space_before_held_space = False

        self._removed_since_last_emit = False
        self._at_line_start = False
        out.append(ch)
