"""Qwen3 chat-template application — non-thinking mode (enable_thinking=False).

We ship the low-latency non-thinking mode (§5.2): the template must never emit <think> blocks
during SFT formatting, and generation prompts close with an empty think tag per Qwen3 spec.

Since the stray `<tool_call>` leak (RESULTS.md §4) this module also owns the template *pin*: the
official chat template of the exact base revision lives byte-for-byte in
`templates/qwen3_4b_instruct_2507.jinja`, is forced onto the tokenizer before anything renders
(`pin_official_template`), and the completion-only split for TRL (`to_prompt_completion`) is
derived from the same pinned text — so train and serve cannot drift apart.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Protocol

#: The `pin_chat_template:` config value that names the pinned official template.
PIN_NAME = "official-qwen3-4b-instruct-2507"

#: Official chat template of Qwen/Qwen3-4B-Instruct-2507 at revision
#: cdbee75f17c01a7cc42f958dc650907174af0554, copied byte-for-byte from its tokenizer_config.json
#: (`chat_template` field). It contains no <think> logic at all — the 2507 Instruct line is
#: non-thinking by construction, which is why it is the template we pin and serve.
TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "qwen3_4b_instruct_2507.jinja"


class _Tokenizer(Protocol):
    def apply_chat_template(self, conversation: Any, **kwargs: Any) -> str: ...


def official_chat_template() -> str:
    """The pinned official chat-template text, read from the repo (never from the hub)."""
    return TEMPLATE_PATH.read_text(encoding="utf-8")


def pin_official_template(tokenizer: Any) -> str:
    """Set `tokenizer.chat_template` to the pinned official text; returns the text.

    Handles processors: HF's multimodal wrappers keep the real tokenizer under `.tokenizer`, and
    that is where `chat_template` must be set for `apply_chat_template` to see it.

    We pin *always*, not only when a config asks for it: the pinned file is byte-identical to what
    the base revision ships, so for the canonical base this is a no-op — and that no-op property
    is exactly what makes it safe to run unconditionally. It converts any future template drift
    (upstream hotfix, Unsloth patch, tokenizer re-init) into a pinned rendering instead of silent
    corruption hours into a training run.
    """
    text = official_chat_template()
    inner = getattr(tokenizer, "tokenizer", tokenizer)  # unwrap processors
    inner.chat_template = text
    return text


def format_for_sft(tokenizer: _Tokenizer, messages: list[dict[str, str]]) -> str:
    """Render a full conversation for SFT (no generation prompt)."""
    return tokenizer.apply_chat_template(
        messages,
        tokenize=False,
        add_generation_prompt=False,
        enable_thinking=False,
    )


def format_for_generation(tokenizer: _Tokenizer, messages: list[dict[str, str]]) -> str:
    """Render a prompt for inference-time generation (eval answering, judges)."""
    return tokenizer.apply_chat_template(
        messages,
        tokenize=False,
        add_generation_prompt=True,
        enable_thinking=False,
    )


def to_prompt_completion(tokenizer: _Tokenizer, messages: list[dict[str, str]]) -> tuple[str, str]:
    """Split a conversation into TRL's prompt-completion *text* format (plain strings).

    Returns `(prompt, completion)` such that `prompt + completion` reproduces the full pinned
    rendering byte-for-byte:

    * `prompt` — the template rendered over every message before the final assistant turn with
      `add_generation_prompt=True`, i.e. ending in the ChatML assistant opener.
    * `completion` — the final assistant content followed by the eos token and a newline, exactly
      what the official template emits after the assistant content (its assistant branch renders
      the content and then the eos-plus-newline close), so TRL's tokenized-prefix consistency
      check holds without warnings.

    Plain strings are the point: TRL re-renders *conversational* prompt-completion pairs through
    `apply_chat_template` itself, but passes text-format strings straight to the tokenizer — so
    the pinned rendering is what actually gets trained. This is pure string logic (no torch),
    hence it lives here rather than in `sft.py`.
    """
    if not messages or messages[-1].get("role") != "assistant":
        raise ValueError(
            "completion-only conversion needs a final assistant turn — the loss masks everything "
            "before it, so a record without one would contribute no training signal"
        )
    prompt = tokenizer.apply_chat_template(
        messages[:-1],
        tokenize=False,
        add_generation_prompt=True,
        enable_thinking=False,
    )
    eos = getattr(tokenizer, "eos_token", None) or "<|im_end|>"
    completion = messages[-1]["content"] + eos + "\n"
    return prompt, completion


def formatting_func(tokenizer: _Tokenizer) -> Any:
    """SFTTrainer `formatting_func` over record-schema rows. Always returns `list[str]`.

    The input shape varies and the output shape does not — that asymmetry is the whole subtlety,
    and getting either half wrong aborts the run minutes in (ADR-0007):

    * `_prepare_dataset` first probes with a **single example**,
      `formatting_func(next(iter(dataset)))`, where `messages` is one conversation — a list of
      `{role, content}` dicts. It still requires a list back, because it immediately takes
      `test_text[0]` to sniff for a duplicate BOS.
    * It then maps with `batched=True`, so `messages` is a list of conversations and the return
      must hold one string per conversation.

    Returning a bare string for the probe raises `Unsloth: The formatting_func should return a
    list of processed strings`; assuming the batched shape instead makes the probe iterate one
    conversation's individual messages and hand a bare dict to the chat template, which surfaces
    as `jinja2.UndefinedError: dict object has no element 0`. Both were hit, in that order.

    Disambiguated on the first element rather than on a `batched` flag, which is not passed: a
    conversation's elements are dicts, a batch's are lists.
    """

    def _fmt(row: dict[str, Any]) -> list[str]:
        messages = row["messages"]
        if messages and isinstance(messages[0], dict):
            return [format_for_sft(tokenizer, messages)]  # single example → one-element list
        return [format_for_sft(tokenizer, conv) for conv in messages]

    return _fmt


def assert_non_thinking(rendered: str) -> None:
    """Guard: a template drift that reintroduces thinking mode — or leaks chat-template control
    tags into a rendered probe — must fail loudly *before* hours of training, not in front of a
    user (RESULTS.md §4).
    """
    if "<tool_call>" in rendered:
        raise ValueError(
            "chat template rendered a stray <tool_call> control tag into the probe — the exact "
            "prefix the served model leaked (RESULTS.md §4); refuse to train on a template "
            "that emits it"
        )
    if "<think>" in rendered and "</think>" not in rendered.split("<think>", 1)[1][:16]:
        raise ValueError(
            "chat template emitted an open <think> block — enable_thinking=False regressed"
        )
