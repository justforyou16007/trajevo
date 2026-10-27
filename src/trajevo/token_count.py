"""Length of an SFT record in tokens, to drop segments that exceed the training window."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any

from trajevo.config import ExportConfig

log = logging.getLogger(__name__)

Counter = Callable[[list[dict[str, Any]], list[dict[str, Any]] | None], int]


def _estimator(chars_per_token: float) -> Counter:
    """ASCII text at ``chars_per_token``; other characters (CJK etc.) count about one token each."""

    def count(messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None) -> int:
        text = json.dumps(messages, ensure_ascii=False) + json.dumps(tools or [], ensure_ascii=False)
        wide = sum(1 for ch in text if ord(ch) > 0x2E7F)
        return int((len(text) - wide) / chars_per_token) + wide + 1

    return count


def _hf_counter(name: str) -> Counter:
    try:
        from transformers import AutoTokenizer  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError("export.tokenizer is set but `transformers` is not installed") from exc
    tokenizer = AutoTokenizer.from_pretrained(name)  # never trust_remote_code: no code from the repo runs

    def count(messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None) -> int:
        ids = tokenizer.apply_chat_template(messages, tools=tools, tokenize=True)
        return len(ids)

    return count


def make_counter(cfg: ExportConfig) -> Counter | None:
    """None when no length limit is configured."""
    if cfg.max_tokens is None:
        return None
    if cfg.tokenizer:
        return _hf_counter(cfg.tokenizer)
    log.warning("export.max_tokens without export.tokenizer: lengths are estimated (%.1f chars/token)",
                cfg.chars_per_token)
    return _estimator(cfg.chars_per_token)
