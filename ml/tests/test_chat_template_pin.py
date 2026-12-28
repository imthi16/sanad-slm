"""The pinned official chat template + completion-only split — no torch, no weights, no hub.

The stray-control-tag leak (RESULTS.md §4) turned on a template the training path never pinned:
whatever `apply_chat_template` happened to render is what got trained. These tests hold the
other side of that fix:

* `train/templates/qwen3_4b_instruct_2507.jinja` is the official chat template of the exact
  base revision (byte-for-byte), contains no thinking-mode logic at all, and `pin_official_template`
  forces it onto the tokenizer (including through a processor wrapper);
* the guard fails loudly on a probe rendering that leaks a <tool_call> tag or an open
  <think> block;
* `to_prompt_completion` splits a conversation into TRL prompt-completion text such that
  prompt + completion reproduces the pinned rendering byte-for-byte (rendered here through the
  REAL pinned Jinja text, not a mock of it);
* the v0.2 config is the old config plus exactly two flags, and the old config is untouched
  (configs are immutable — CLAUDE.md §5.2).
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import jinja2
import pytest
import yaml
from chat_template import (
    PIN_NAME,
    TEMPLATE_PATH,
    assert_non_thinking,
    format_for_sft,
    official_chat_template,
    pin_official_template,
    to_prompt_completion,
)

ML_ROOT = Path(__file__).resolve().parents[1]
CONFIGS = ML_ROOT / "configs" / "train"
OLD_CONFIG = CONFIGS / "qwen3-4b-qlora-dora.yaml"
V02_CONFIG = CONFIGS / "qwen3-4b-qlora-dora-v0.2-completion-only.yaml"

#: sha256 of the canonical config as committed — configs are immutable, so the test fails if the
#: file is ever mutated instead of copied into a new versioned file (CLAUDE.md §5.2).
OLD_CONFIG_SHA256 = "4a70cdc191edc8cd6d77c15edafc579f82d6fc6845349cb1cfe482daec573fbc"

IMS = "<|im_start|>"
IME = "<|im_end|>"
TC = "<tool_call>"
TCC = "</tool_call>"
TH = "<think>"
THC = "</think>"

SYSTEM = {"role": "system", "content": "أنت مساعد مصرفي."}
USER = {"role": "user", "content": "ما هو الحد الأدنى للرصيد؟"}
ASSISTANT = {"role": "assistant", "content": "الحد الأدنى هو ٣٠٠٠ درهم."}
USER_EN = {"role": "user", "content": "What is the minimum balance?"}
ASSISTANT_EN = {"role": "assistant", "content": "AED 3,000."}
CONVERSATION = [SYSTEM, USER, ASSISTANT, USER_EN, ASSISTANT_EN]


class PinnedTemplateTokenizer:
    """Renders the REAL pinned Jinja text — no ChatML mock; the template itself is under test."""

    eos_token = IME

    def __init__(self, template: str | None = None) -> None:
        self.chat_template: str | None = template
        self.calls: list[tuple[Any, dict[str, Any]]] = []

    def apply_chat_template(self, conversation: Any, **kwargs: Any) -> str:
        self.calls.append((conversation, kwargs))
        if self.chat_template is None:
            raise ValueError("chat_template was never pinned on this tokenizer")
        return (
            jinja2.Environment(autoescape=False)
            .from_string(self.chat_template)
            .render(
                messages=conversation,
                add_generation_prompt=kwargs.get("add_generation_prompt", False),
            )
        )


class WrappedTokenizer:
    """Stands in for a HF processor: the real tokenizer hides under `.tokenizer`."""

    def __init__(self) -> None:
        self.tokenizer = PinnedTemplateTokenizer()

    def apply_chat_template(self, conversation: Any, **kwargs: Any) -> str:
        return self.tokenizer.apply_chat_template(conversation, **kwargs)


# ── the pinned template ─────────────────────────────────────────────


def test_pinned_template_file_matches_the_module_constant() -> None:
    text = official_chat_template()
    assert TEMPLATE_PATH.name == "qwen3_4b_instruct_2507.jinja"
    assert text == TEMPLATE_PATH.read_text(encoding="utf-8")
    assert text  # non-empty


def test_pinned_template_has_no_thinking_mode() -> None:
    """The 2507 Instruct line is non-thinking by construction: an unguarded <think> would be
    drift back to the thinking template of the Qwen3 base line."""
    text = official_chat_template()
    assert TH not in text
    assert THC not in text


def test_pinned_template_is_chatml_with_tool_call_support() -> None:
    """Sanity on the pin's identity: ChatML markers and the tool-call protocol are present —
    this is the Instruct-2507 template, not some other model's."""
    text = official_chat_template()
    assert IMS in text
    assert IME in text
    assert TC in text and TCC in text


def test_pin_sets_the_chat_template() -> None:
    tok = PinnedTemplateTokenizer()  # ships WITHOUT a template, like a drifted load
    returned = pin_official_template(tok)
    assert tok.chat_template == official_chat_template()
    assert returned == tok.chat_template


def test_pin_unwraps_a_processor() -> None:
    proc = WrappedTokenizer()
    pin_official_template(proc)
    assert proc.tokenizer.chat_template == official_chat_template()


def test_pin_name_matches_the_config_value() -> None:
    cfg = yaml.safe_load(V02_CONFIG.read_text(encoding="utf-8"))
    assert cfg["pin_chat_template"] == PIN_NAME


# ── the guard ───────────────────────────────────────────────────────


def test_guard_accepts_the_pinned_probe_rendering() -> None:
    tok = PinnedTemplateTokenizer()
    pin_official_template(tok)
    probe = format_for_sft(tok, [USER, ASSISTANT])
    assert_non_thinking(probe)  # must not raise


def test_guard_rejects_a_leaked_tool_call_tag() -> None:
    with pytest.raises(ValueError, match="stray"):
        assert_non_thinking(f"{TC}\n\n{ASSISTANT['content']}")


def test_guard_rejects_an_open_think_block() -> None:
    with pytest.raises(ValueError, match="open"):
        assert_non_thinking(f"{TH}\nlet me reason first\nanswer")


def test_guard_accepts_a_closed_think_block() -> None:
    """Pre-existing contract: a properly closed think block is not the regressed case."""
    assert_non_thinking(f"{TH}ok{THC}answer")


# ── completion-only split ───────────────────────────────────────────


def test_to_prompt_completion_splits_at_the_final_assistant_turn() -> None:
    tok = PinnedTemplateTokenizer(official_chat_template())
    prompt, completion = to_prompt_completion(tok, [USER, ASSISTANT])
    assert prompt == f"{IMS}user\n{USER['content']}{IME}\n{IMS}assistant\n"
    assert completion == ASSISTANT["content"] + IME + "\n"


def test_prompt_plus_completion_reproduces_the_full_pinned_rendering() -> None:
    """The load-bearing property: TRL trains on prompt+completion, and the completion mask is
    only correct if that concatenation equals the full rendering byte-for-byte."""
    tok = PinnedTemplateTokenizer(official_chat_template())
    prompt, completion = to_prompt_completion(tok, CONVERSATION)
    assert prompt + completion == format_for_sft(tok, CONVERSATION)


def test_prompt_covers_every_earlier_turn_with_generation_prompt() -> None:
    tok = PinnedTemplateTokenizer(official_chat_template())
    prompt, completion = to_prompt_completion(tok, CONVERSATION)
    assert SYSTEM["content"] in prompt and USER_EN["content"] in prompt
    assert ASSISTANT["content"] in prompt  # the earlier assistant turn is prompt context
    assert ASSISTANT_EN["content"] in completion  # only the FINAL turn is completion
    assert prompt.endswith(f"{IMS}assistant\n")
    assert tok.calls[0][1]["add_generation_prompt"] is True
    assert tok.calls[0][0] == CONVERSATION[:-1]


def test_to_prompt_completion_requires_a_final_assistant_turn() -> None:
    tok = PinnedTemplateTokenizer(official_chat_template())
    with pytest.raises(ValueError, match="final assistant turn"):
        to_prompt_completion(tok, [USER])
    with pytest.raises(ValueError, match="final assistant turn"):
        to_prompt_completion(tok, [])


# ── configs ─────────────────────────────────────────────────────────


def test_v02_config_parses_and_carries_the_two_new_flags() -> None:
    cfg = yaml.safe_load(V02_CONFIG.read_text(encoding="utf-8"))
    assert cfg["pin_chat_template"] == "official-qwen3-4b-instruct-2507"
    assert cfg["train"]["completion_only_loss"] is True


def test_v02_config_is_the_old_config_plus_exactly_the_two_flags() -> None:
    """Configs are immutable: v0.2 must be a COPY — every pre-existing value identical
    (including `packing: true`, which was explicitly not to be flipped), plus the two additions.
    """
    old = yaml.safe_load(OLD_CONFIG.read_text(encoding="utf-8"))
    new = yaml.safe_load(V02_CONFIG.read_text(encoding="utf-8"))
    assert set(new) - set(old) == {"pin_chat_template"}
    assert set(new["train"]) - set(old["train"]) == {"completion_only_loss"}
    for key, value in old.items():
        if key == "train":
            for tkey, tvalue in value.items():
                assert new["train"][tkey] == tvalue, f"train.{tkey} drifted"
        else:
            assert new[key] == value, f"{key} drifted"
    assert new["train"]["packing"] is True


def test_old_config_is_untouched() -> None:
    raw = OLD_CONFIG.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == OLD_CONFIG_SHA256
    cfg = yaml.safe_load(raw.decode("utf-8"))
    assert "pin_chat_template" not in cfg
    assert "completion_only_loss" not in cfg["train"]


# ── sft wiring (static) ─────────────────────────────────────────────


def test_sft_pins_before_the_probe_and_repins_before_saving() -> None:
    src = (ML_ROOT / "train" / "sft.py").read_text(encoding="utf-8")
    first_pin = src.index("pin_official_template(tokenizer)")
    assert first_pin < src.index("assert_non_thinking(probe)"), "pin must precede the probe"
    assert first_pin < src.index("FastLanguageModel.get_peft_model")
    assert src.count("pin_official_template(tokenizer)") == 2, "must re-pin before saving"
    assert src.index("pin_official_template(tokenizer)", first_pin + 1) < src.index(
        "tokenizer.save_pretrained"
    )
