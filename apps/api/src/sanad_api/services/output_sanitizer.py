"""Defensive sanitizer for the stray control-token leak (RESULTS.md §4).

The served Qwen3 checkpoint has prefixed otherwise-correct answers with stray chat-template
control tags — <tool_call> / </tool_call> (and, in principle, <think> pairs) — before
the real content (ml/evals/reports/demo_x86-local.json, p5_e2e.json). The root cause is still
under investigation (ops/runbooks/toolcall-diagnose.py); this module is the gateway-side stopgap
so clients never see the junk.

Hard invariants:

* Only a *leading stray run* is removed: control tags at the very start of the answer, optionally
  separated by whitespace, plus the whitespace right after the run. It stops at the first other
  character. Tags later in the text are content — never touched.
* A real tool call is never removed: a leading <tool_call> followed (after optional whitespace) by a
  JSON object opener "{" is a tool call the template rendered legitimately, and the run stops
  right before it.
* Everything operates on Python ``str`` (Unicode code points), never bytes: a code point cannot
  be split, and only whole ASCII tags and ASCII whitespace are ever removed, so an Arabic
  grapheme cluster or combining diacritic can never be torn apart (prime directive 3).
"""

from __future__ import annotations

import re

#: The four chat-template control tags this sanitizer knows about.
CONTROL_TAGS: tuple[str, ...] = ("<tool_call>", "</tool_call>", "<think>", "</think>")

#: A stray tag is any control tag EXCEPT a leading <tool_call> that is followed (after optional
#: whitespace) by a JSON "{": that one is a real tool call, and the negative lookahead makes the
#: stray-run match stop right before it, so the call always survives intact.
_STRAY_TAG = r"(?:</tool_call>|</think>|<think>|<tool_call>(?!\s*\{))"

#: A leading stray run: control tags optionally separated by whitespace, plus the whitespace
#: right after the run. Because every iteration must contain a tag, clean text — even text with
#: leading whitespace — never matches, so a clean answer passes through byte-identical.
_LEADING_RUN = re.compile(r"(?:\s*" + _STRAY_TAG + r")+[ \t\r\n]*")

#: The real-tool-call shape: leading <tool_call> followed by a JSON object opener.
_REAL_TOOL_CALL = re.compile(r"\s*<tool_call>\s*\{")

#: Every proper prefix of every control tag ("<", "<t", … "</tool_call"): what a half-delivered
#: tag looks like mid-stream.
_TAG_PREFIXES = "|".join(
    re.escape(prefix)
    for prefix in sorted(
        {tag[:i] for tag in CONTROL_TAGS for i in range(1, len(tag))}, key=len, reverse=True
    )
)

#: The *undecided* shape: text that could still grow into a leading stray run (or into a real
#: tool call) — zero or more complete stray tags, optional separating whitespace, and optionally
#: a partial tag. A buffer matching this in full is held; anything else is decided.
_POTENTIAL_RUN = re.compile(r"(?:\s*" + _STRAY_TAG + r")*\s*(?:" + _TAG_PREFIXES + r")?\Z")


def strip_leading_control_tokens(text: str) -> str:
    """Remove ONLY a leading run of stray control tags (and the whitespace after it).

    Stops at the first other character; never removes a real tool call (leading <tool_call> before
    a JSON "{"); leaves tags later in the text untouched; returns empty/whitespace-only input
    unchanged.
    """
    if not text or not text.strip():
        return text
    if _REAL_TOOL_CALL.match(text):
        return text
    match = _LEADING_RUN.match(text)
    if match is None or match.end() == 0:
        return text
    return text[match.end() :]


class LeadingControlStreamSanitizer:
    """Streaming companion of `strip_leading_control_tokens` with the same final output.

    `feed(delta)` returns the text that can be forwarded immediately; `flush()` returns whatever
    was still buffered at end of stream. Concatenating every `feed` result plus `flush()` equals
    `strip_leading_control_tokens` applied to the full text — for ANY chunk splitting.

    While undecided, the buffer holds the ENTIRE text seen so far, and only for as long as that
    text still matches the undecided shape: a partial tag like "<tool_", inter-tag
    whitespace, or a complete tag whose follower (another stray tag, a real call's "{", or plain
    content) has not arrived yet. The first delta that settles the question decides it exactly
    once — strip the stray run, or pass the real call / clean start through — and from then on
    the sanitizer is a pure passthrough, so mid-stream tokens never wait and later control tags
    in the text are never touched.
    """

    def __init__(self) -> None:
        self._buffer = ""
        self._decided = False

    def feed(self, delta: str) -> str:
        if self._decided:
            return delta
        self._buffer += delta
        return self._settle()

    def flush(self) -> str:
        """End of stream: no more text can arrive, so the buffer is decided NOW — whatever it
        holds goes through the same one-shot function (a completed stray run is stripped; an
        undecided partial like "<tool_" is real content and released verbatim)."""
        if self._decided:
            return ""
        self._decided = True
        out, self._buffer = strip_leading_control_tokens(self._buffer), ""
        return out

    def _settle(self) -> str:
        candidate = self._buffer
        if _REAL_TOOL_CALL.match(candidate):
            # Definitively a real tool call: pass through unchanged, now and forever.
            self._decided = True
            self._buffer = ""
            return candidate
        if _POTENTIAL_RUN.match(candidate):
            # Every character could still participate in a leading run or real call — including
            # a complete stray run followed by a half-delivered next tag. Hold it all; emitting
            # now could leak (undecided tag) or wrongly delete (a run that one-shot would merge).
            return ""
        stripped = strip_leading_control_tokens(candidate)
        if stripped != candidate:
            # The leading stray run is complete AND maximal — the undecided shape above would
            # have held anything that could still extend it — so what follows is real content.
            self._decided = True
            self._buffer = ""
            return stripped
        # Position 0 can never be part of a leading run: the answer is clean. Decide once and
        # pass everything through from here on (mid-text control tags are content, untouched).
        self._decided = True
        self._buffer = ""
        return candidate
