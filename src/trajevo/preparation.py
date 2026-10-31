"""Published input provenance and the scope of external-reference checks."""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from trajevo.config import Config, ConfigError, execution_root
from trajevo.fsutil import read_json
from trajevo.leakage import LeakageIndex, index_for


def request_for(prompt: str) -> dict[str, str]:
    if not prompt.strip():
        raise ConfigError('give a nonempty --prompt: text, paths or links')
    return {'prompt': prompt, 'cwd': str(execution_root())}


def reference_info(path: Path) -> dict[str, str]:
    try:
        info = read_json(path)
    except (OSError, ValueError) as exc:
        raise ConfigError('references.json must describe ready or not_applicable and a reason') from exc
    if (not isinstance(info, dict) or info.get('status') not in ('ready', 'not_applicable')
            or not isinstance(info.get('reason'), str) or not info['reason'].strip()):
        raise ConfigError('references.json needs status ready or not_applicable and a nonempty reason')
    return {'status': info['status'], 'reason': info['reason']}


def corpus_digest(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob('*.txt')):
        if path.is_file():
            digest.update(path.relative_to(root).as_posix().encode('utf-8') + b'\0')
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def reference_index(config: Config, info: dict[str, str], texts: Path) -> LeakageIndex:
    if info['status'] == 'ready':
        return index_for(config.leakage, texts)
    if any(p.is_file() for p in texts.rglob('*.txt')):
        raise ConfigError('references are not_applicable but task texts exist')
    return LeakageIndex.build([], config.leakage.ngram, min_file_bytes=config.leakage.min_shared_file_bytes)


def prepared_inputs(config: Config, prompt: str | None = None) -> dict[str, Any]:
    try:
        record = read_json(config.run_root / 'inputs.json')
    except (OSError, ValueError) as exc:
        raise ConfigError('inputs.json is missing or invalid: prepare inputs with --prompt and a new --out') from exc
    if (not isinstance(record, dict) or not isinstance(record.get('request'), dict)
            or not isinstance(record.get('references'), dict)):
        raise ConfigError('inputs.json is not a valid input record')
    if any(not isinstance(record['request'].get(key), str) or not record['request'][key].strip()
           for key in ('prompt', 'cwd')):
        raise ConfigError('inputs.json has invalid request provenance')
    if prompt is not None and record['request'] != request_for(prompt):
        raise ConfigError('input prompt or invocation directory changed: use a new --out directory')
    info = record['references']
    if info.get('status') not in ('ready', 'not_applicable') or not isinstance(info.get('reason'), str) or not info['reason'].strip():
        raise ConfigError('inputs.json has invalid reference-check provenance')
    if corpus_digest(config.benchmark_texts_dir) != record.get('corpus_sha256'):
        raise ConfigError('reference corpus changed or is missing: use a new --out directory')
    if not config.feedback.is_file():
        raise ConfigError('prepared feedback.md is missing')
    return record


def prepared_index(config: Config) -> LeakageIndex:
    record = prepared_inputs(config)
    return reference_index(config, record['references'], config.benchmark_texts_dir)
