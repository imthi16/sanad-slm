"""Defensive <tool_call> leak sanitizer — unit tests plus SSE integration through the gateway.

The sanitizer exists because served answers were prefixed with stray chat-template control tags
(RESULTS.md §4; samples below are verbatim from ml/evals/reports/demo_x86-local.json and
p5_e2e.json). Two contracts matter and are tested hard here:

1. `strip_leading_control_tokens` removes ONLY a leading stray run, never a real tool call
   (a leading <tool_call> before a JSON "{"), never a tag later in the text, and never
   anything that is not a whole ASCII tag or whitespace — Arabic text and diacritics pass through
   code-point-identical.
2. The streaming helper converges to the same final text for EVERY chunk splitting: the
   concatenation of all `feed` outputs plus `flush` equals the one-shot result.
"""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from sanad_api.services.output_sanitizer import (
    LeadingControlStreamSanitizer,
    strip_leading_control_tokens,
)

UPSTREAM = "http://vllm.test/v1/chat/completions"

TC = "<tool_call>"
TCC = "</tool_call>"
TH = "<think>"
THC = "</think>"
IMS = "<|im_start|>"
IME = "<|im_end|>"

#: Verbatim leaked prefixes from ml/evals/reports (demo_x86-local.json, p5_e2e.json).
LEAK_1 = TC + "\n\n" + TCC + "\n\n"
LEAK_2 = TC + "\n\n" + TC + "\n"
LEAK_3 = TCC + "\n\n" + TC + "\n\n"
LEAK_4 = TC + "\n\n" + TC + "\n\n"

ARABIC = "عادةً ما يبدأ الحد الأدنى للرصيد لفتح حساب توفير بـ 100 دولار أمريكي"
ENGLISH = "To open a corporate bank account in the UAE you need a valid trade licence."
CODE_SWITCH = "نعم، يمكن استخدام الـ mobile banking app لتحويل الأموال دولياً"

#: A real tool call: leading <tool_call> followed by a JSON object — must NEVER be stripped.
REAL_TOOL_CALL = TC + '\n{"name": "get_balance", "arguments": {}}\n' + TCC


# ── one-shot stripping: the real leaks ──────────────────────────────


@pytest.mark.parametrize(
    ("leak", "answer"),
    [
        (LEAK_1, ENGLISH),
        (LEAK_2, ARABIC),
        (LEAK_3, ENGLISH),
        (LEAK_4, CODE_SWITCH),
    ],
)
def test_strips_the_real_leaked_prefixes(leak: str, answer: str) -> None:
    assert strip_leading_control_tokens(leak + answer) == answer


def test_strips_leading_whitespace_before_and_inside_the_run() -> None:
    text = "  \n" + TC + " \n " + TCC + "\n\t" + ARABIC
    assert strip_leading_control_tokens(text) == ARABIC


def test_strips_think_tags_too() -> None:
    assert strip_leading_control_tokens(TH + "\n\n" + THC + "\n" + ARABIC) == ARABIC


def test_a_lone_leading_open_tag_is_stripped() -> None:
    """A stray run that ends the string (or is followed by content) is stray by definition:
    a real call always shows its JSON object opener."""
    assert strip_leading_control_tokens(TC + "\n\n") == ""
    assert strip_leading_control_tokens(TC + ARABIC) == ARABIC


# ── one-shot stripping: what must survive ───────────────────────────


def test_real_tool_call_is_preserved() -> None:
    assert strip_leading_control_tokens(REAL_TOOL_CALL) == REAL_TOOL_CALL
    # …including with leading whitespace and whitespace before the brace
    padded = "\n  " + TC + " \n " + '{"name": "x", "arguments": {}}'
    assert strip_leading_control_tokens(padded) == padded


def test_stray_run_in_front_of_a_real_tool_call_keeps_the_call() -> None:
    """The run stops right before the tag that belongs to the real call."""
    text = TCC + "\n\n" + REAL_TOOL_CALL
    assert strip_leading_control_tokens(text) == REAL_TOOL_CALL


def test_mid_text_tags_are_untouched() -> None:
    text = "الحد الأدنى هو ٣٠٠٠ درهم.\n" + TC + "\nnot a stray tag\n" + TCC
    assert strip_leading_control_tokens(text) == text


def test_clean_text_passes_through_unchanged() -> None:
    for clean in (ARABIC, ENGLISH, CODE_SWITCH, "", " ", "\n\n", IMS + "user\n"):
        assert strip_leading_control_tokens(clean) == clean


def test_lookalike_text_is_not_a_tag() -> None:
    assert strip_leading_control_tokens("<tool_calls> not the tag") == "<tool_calls> not the tag"


def test_arabic_diacritics_and_graphemes_are_preserved() -> None:
    """The sanitizer works on str code points and removes only whole ASCII tags/whitespace, so
    a combining-mark sequence can never be torn: the output is code-point-identical input."""
    text = LEAK_1 + ARABIC
    stripped = strip_leading_control_tokens(text)
    assert stripped == ARABIC
    assert list(stripped) == list(ARABIC)  # every code point, in order, untouched
    marks = [c for c in stripped if "\u064b" <= c <= "\u0652"]  # Arabic combining marks
    assert marks and marks == [c for c in ARABIC if "\u064b" <= c <= "\u0652"]


# ── streaming helper ────────────────────────────────────────────────


def _run_stream(text: str, pieces: list[str]) -> str:
    """Feed `text` split into `pieces` through a fresh sanitizer; return the reassembled output."""
    sanitizer = LeadingControlStreamSanitizer()
    assert "".join(pieces) == text
    out = [sanitizer.feed(piece) for piece in pieces]
    out.append(sanitizer.flush())
    return "".join(out)


STREAM_SAMPLES = [
    LEAK_1 + ARABIC,
    LEAK_2 + ARABIC,
    LEAK_3 + ENGLISH,
    LEAK_4 + CODE_SWITCH,
    REAL_TOOL_CALL,
    TCC + "\n\n" + REAL_TOOL_CALL,
    ARABIC,
    "",
    " ",
    TH + "\n" + THC + "\n\n" + ENGLISH,
    "<tool_",  # undecided partial at end of stream
    TC + "\n\n",  # complete run, nothing after
    TCC + " x",  # run followed by content
]


def _splits(text: str) -> list[list[str]]:
    """Every possible 2-way split, plus every 3-way split boundary pair for short texts."""
    out: list[list[str]] = [[text], [t for t in text if True]]
    out += [[text[:i], text[i:]] for i in range(len(text) + 1)]
    if len(text) <= 40:
        out += [
            [text[:i], text[i:j], text[j:]]
            for i in range(len(text) + 1)
            for j in range(i, len(text) + 1)
        ]
    return out


@pytest.mark.parametrize("sample", STREAM_SAMPLES)
def test_every_split_gives_the_same_final_output(sample: str) -> None:
    expected = strip_leading_control_tokens(sample)
    for pieces in _splits(sample):
        assert _run_stream(sample, pieces) == expected, f"divergent output for split {pieces}"


def test_partial_tag_is_buffered_until_decided() -> None:
    sanitizer = LeadingControlStreamSanitizer()
    assert sanitizer.feed("<tool_") == ""  # could still become a tag
    assert sanitizer.feed("call>\n\n") == ""  # could still be a real call
    assert sanitizer.feed(ARABIC) == ARABIC  # decided: stray run → emit content
    assert sanitizer.flush() == ""


def test_completed_stray_run_is_consumed_by_feed_not_flush() -> None:
    """A whole stray run with nothing after it is decided during feed (one-shot strips it too,
    so the streaming contract holds), and flush is then empty."""
    sanitizer = LeadingControlStreamSanitizer()
    assert sanitizer.feed(TC + "\n") == ""
    assert sanitizer.flush() == ""
    assert strip_leading_control_tokens(TC + "\n") == ""


def test_uncompleted_partial_is_released_verbatim_on_flush() -> None:
    """An undecided partial tag at end of stream is real content: flush releases it unchanged,
    exactly like the one-shot function (which only strips WHOLE tags)."""
    sanitizer = LeadingControlStreamSanitizer()
    assert sanitizer.feed("<tool_") == ""
    assert sanitizer.flush() == "<tool_"
    assert strip_leading_control_tokens("<tool_") == "<tool_"


def test_decided_stream_is_pure_passthrough_afterwards() -> None:
    """Once the start is clean, later control tags must pass through mid-stream, immediately."""
    sanitizer = LeadingControlStreamSanitizer()
    assert sanitizer.feed("الجواب: ") == "الجواب: "
    assert sanitizer.feed(TC) == TC  # mid-text tag: forwarded unchanged, not buffered
    assert sanitizer.feed("\n") == "\n"
    assert sanitizer.flush() == ""


def test_clean_stream_never_buffers() -> None:
    sanitizer = LeadingControlStreamSanitizer()
    for piece in ("عاد", "ةً ما", " يبدأ", " الحد"):
        assert sanitizer.feed(piece) == piece
    assert sanitizer.flush() == ""


# ── SSE integration through /v1/chat/completions ────────────────────


def _sse_body(deltas: list[str], *, usage: bool = True) -> bytes:
    lines = []
    for d in deltas:
        chunk = {
            "id": "c1",
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": {"content": d}}],
        }
        lines.append(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n")
    final: dict[str, object] = {
        "id": "c1",
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
    }
    if usage:
        final["usage"] = {"prompt_tokens": 12, "completion_tokens": len(deltas)}
    lines.append(f"data: {json.dumps(final, ensure_ascii=False)}\n\n")
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode()


async def _collect_events(client: httpx.AsyncClient, payload: dict[str, object]) -> list[str]:
    events: list[str] = []
    async with client.stream("POST", "/v1/chat/completions", json=payload) as r:
        assert r.status_code == 200
        async for line in r.aiter_lines():
            if line.startswith("data: "):
                events.append(line[6:])
    return events


PAYLOAD: dict[str, object] = {
    "model": "sanad-bank-awq",
    "stream": True,
    "messages": [{"role": "user", "content": "ما هو الحد الأدنى للرصيد؟"}],
}


@respx.mock
@pytest.mark.anyio
async def test_sse_leak_split_across_chunks_is_sanitized(client: httpx.AsyncClient) -> None:
    """The leak arrives split mid-tag across SSE chunks (worst case: '<tool_' + '_call>…') and
    the client never sees a single control character of it."""
    leak = LEAK_2 + ARABIC  # <tool_call><tool_call> + answer
    deltas = [leak[:5], leak[5:9], leak[9:17], leak[17:26], leak[26:]]
    respx.post(UPSTREAM).mock(
        return_value=httpx.Response(
            200, content=_sse_body(deltas), headers={"content-type": "text/event-stream"}
        )
    )
    events = await _collect_events(client, PAYLOAD)

    content = []
    for e in events:
        if e == "[DONE]" or '"sanad.final"' in e:
            continue
        for choice in json.loads(e).get("choices", []):
            piece = choice.get("delta", {}).get("content")
            if piece is not None:
                content.append(piece)
    joined = "".join(content)
    assert joined == ARABIC
    assert TC not in joined and TCC not in joined
    # the final x_sanad frame and [DONE] still close the stream, in order
    assert any('"sanad.final"' in e for e in events)
    assert events[-1] == "[DONE]"


@respx.mock
@pytest.mark.anyio
async def test_sse_leak_whole_in_one_chunk_is_sanitized(client: httpx.AsyncClient) -> None:
    respx.post(UPSTREAM).mock(
        return_value=httpx.Response(
            200,
            content=_sse_body([LEAK_1 + ENGLISH]),
            headers={"content-type": "text/event-stream"},
        )
    )
    events = await _collect_events(client, PAYLOAD)
    chunks = [json.loads(e) for e in events if e != "[DONE]" and '"sanad.final"' not in e]
    joined = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks)
    assert joined == ENGLISH


@respx.mock
@pytest.mark.anyio
async def test_sse_clean_stream_stays_byte_identical(client: httpx.AsyncClient) -> None:
    """The §7.3 passthrough invariant: clean Arabic content chunks are forwarded as the original
    `data` strings — no re-serialization drift, diacritics verbatim."""
    clean_deltas = ["مرحباً", " بك", " في مصرف"]
    body = _sse_body(clean_deltas)
    respx.post(UPSTREAM).mock(
        return_value=httpx.Response(
            200, content=body, headers={"content-type": "text/event-stream"}
        )
    )
    events = await _collect_events(client, PAYLOAD)
    originals = [
        line[6:].strip() for line in body.decode().splitlines() if line.startswith("data: ")
    ]
    originals = [o for o in originals if o != "[DONE]"]
    # every upstream chunk appears byte-identical among the received events, in order
    received = events[: len(originals)]
    assert received == originals
    assert "مرحباً" in events[0]


@respx.mock
@pytest.mark.anyio
async def test_sse_buffered_tail_is_flushed_before_the_final_frame(
    client: httpx.AsyncClient,
) -> None:
    """A stream ending on an undecided partial run: the flush text (here: nothing survived the
    strip) must not corrupt the frame order — sanad.final is still the second-to-last event."""
    respx.post(UPSTREAM).mock(
        return_value=httpx.Response(
            200, content=_sse_body(["الجواب ", TC]), headers={"content-type": "text/event-stream"}
        )
    )
    events = await _collect_events(client, PAYLOAD)
    finals = [i for i, e in enumerate(events) if '"sanad.final"' in e]
    assert len(finals) == 1
    assert events[-1] == "[DONE]"
    assert events[finals[0] - 1] != "[DONE]"
    joined = "".join(
        piece
        for e in events[: finals[0]]
        for choice in json.loads(e).get("choices", [])
        for piece in [choice.get("delta", {}).get("content")]
        if isinstance(piece, str)
    )
    assert joined == "الجواب " + TC  # decided-clean start → later tag passes through untouched


@respx.mock
@pytest.mark.anyio
async def test_non_streaming_message_content_is_sanitized(client: httpx.AsyncClient) -> None:
    respx.post(UPSTREAM).mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "r1",
                "object": "chat.completion",
                "model": "sanad-bank-awq",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": LEAK_1 + ARABIC},
                    }
                ],
                "usage": {"prompt_tokens": 5, "completion_tokens": 9, "total_tokens": 14},
            },
        )
    )
    r = await client.post(
        "/v1/chat/completions",
        json={
            "model": "sanad-bank-awq",
            "messages": [{"role": "user", "content": "hi"}],
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["choices"][0]["message"]["content"] == ARABIC
    assert body["x_sanad"]["upstream"] == "vllm"  # augmentation still intact


@respx.mock
@pytest.mark.anyio
async def test_non_streaming_real_tool_call_is_preserved(client: httpx.AsyncClient) -> None:
    respx.post(UPSTREAM).mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "r1",
                "object": "chat.completion",
                "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": REAL_TOOL_CALL}}
                ],
                "usage": {"prompt_tokens": 5, "completion_tokens": 9, "total_tokens": 14},
            },
        )
    )
    r = await client.post(
        "/v1/chat/completions",
        json={"model": "sanad-bank-awq", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert r.json()["choices"][0]["message"]["content"] == REAL_TOOL_CALL


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
