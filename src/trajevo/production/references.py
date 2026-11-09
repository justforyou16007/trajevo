"""The run's reference corpus: one text per original task of the material the operator named,
written by the desk (task-texts skill) under `references/texts/` and frozen before production. It
lets the host refuse copies (`evaluation/leakage.py`) and show the judge the originals closest to a
submitted task, so it can tell a renamed variant from a task of its own."""
from __future__ import annotations

import math
import os
import pickle
from collections import Counter
from pathlib import Path

from trajevo.core.config import Config, ConfigError
from trajevo.core.fsutil import copy_tree, write_json
from trajevo.core.state import Store, tree_digest
from trajevo.evaluation.leakage import LeakageIndex, tokens


def declare(store: Store, config: Config, texts: Path | None, reason: str) -> dict:
    """Freeze the reference texts (`texts`), or declare there are none and why. Done once: the
    corpus of a run that has submissions never changes."""
    if not reason.strip():
        raise ConfigError("say what the reference material is, or why there is none")
    destination = store.root / "references/texts"
    if texts is not None:
        texts = texts.resolve()
        if not texts.is_dir() or not any(texts.rglob("*.txt")):
            raise ConfigError(f"{texts} holds no .txt files; write one text per original task with the task-texts skill")
        references = {"status": "ready", "reason": reason.strip(), "sha256": tree_digest(texts),
                      "count": len(list(texts.rglob("*.txt")))}
    else:
        if destination.exists() and any(destination.rglob("*.txt")):
            raise ConfigError("references/texts holds texts; declare them, or remove them first")
        references = {"status": "not_applicable", "reason": reason.strip()}
    # Refused before anything is copied: the corpus the submissions were checked against stays.
    previous = store.references()
    if previous and previous != references and store.submissions():
        raise ConfigError("this run already has submissions checked against its references; fork it to change them")
    if texts is not None and texts != destination.resolve():
        copy_tree(texts, destination)
    write_json(store.root / "references/scope.json", references)
    return references


def _checked(store: Store) -> dict:
    references = store.references()
    if not references:
        raise ConfigError("the run's references are not declared yet: `trajevo references` first")
    if references["status"] == "ready" and tree_digest(store.root / "references/texts") != references["sha256"]:
        raise ConfigError("the reference corpus changed after it was declared; fork the run")
    return references


def _cached(cache: Path):
    """A cache another process may be writing: unreadable counts as absent."""
    if cache.is_file():
        try:
            return pickle.loads(cache.read_bytes())
        except (pickle.PickleError, EOFError, AttributeError, ValueError):
            return None
    return None


def _publish(cache: Path, value) -> None:
    temporary = cache.with_name(f"{cache.name}.{os.getpid()}.tmp")
    temporary.write_bytes(pickle.dumps(value))
    os.replace(temporary, cache)


def index(store: Store, config: Config) -> LeakageIndex:
    """The n-gram index of the originals, cached next to them."""
    references = _checked(store)
    if references["status"] == "not_applicable":
        return LeakageIndex.build([], config.leakage.ngram)
    cache = store.root / "references" / f".index-{references['sha256'][:16]}-{config.leakage.ngram}.pickle"
    if (built := _cached(cache)) is not None:
        return built
    built = LeakageIndex.from_texts_dir(store.root / "references/texts", config.leakage.ngram, config.leakage.min_shared_file_bytes)
    _publish(cache, built)
    return built


def _vectors(store: Store) -> tuple[dict[str, float], dict[str, dict[str, float]]]:
    references = _checked(store)
    cache = store.root / "references" / f".tfidf-{references.get('sha256', 'none')[:16]}.pickle"
    if (cached := _cached(cache)) is not None:
        return cached
    docs = {path.relative_to(store.root / "references/texts").as_posix(): Counter(tokens(path.read_text(encoding="utf-8", errors="replace")))
            for path in sorted((store.root / "references/texts").rglob("*.txt"))}
    frequency = Counter(word for counts in docs.values() for word in counts)
    idf = {word: math.log((1 + len(docs)) / (1 + count)) + 1 for word, count in frequency.items()}
    vectors = {}
    for name, counts in docs.items():
        vector = {word: count * idf[word] for word, count in counts.items()}
        norm = math.sqrt(sum(value * value for value in vector.values())) or 1
        vectors[name] = {word: value / norm for word, value in vector.items()}
    _publish(cache, (idf, vectors))
    return idf, vectors


def nearest(store: Store, text: str, k: int) -> list[tuple[str, float, str]]:
    """The `k` originals whose wording is most like `text` (TF-IDF cosine), with their texts."""
    if k <= 0 or _checked(store)["status"] != "ready":
        return []
    idf, vectors = _vectors(store)
    counts = Counter(tokens(text))
    query = {word: count * idf.get(word, 0) for word, count in counts.items() if word in idf}
    norm = math.sqrt(sum(value * value for value in query.values())) or 1
    scores = sorted(((sum(value / norm * vector.get(word, 0) for word, value in query.items()), name)
                     for name, vector in vectors.items()), reverse=True)[:k]
    root = store.root / "references/texts"
    return [(name, round(score, 3), (root / name).read_text(encoding="utf-8", errors="replace")) for score, name in scores]


