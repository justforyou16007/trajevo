"""Key-error extraction for compiler output.

Vendored from the distillation pilot unchanged.

Why: the agent baseline cleared these ops on ~6-second feedback cycles with
4k+ Bash calls each, reading raw make output every time. A bounded repair round
that must re-read 4000 characters of make spam burns its reasoning budget on
noise; what the model needs is the 1-5 distinct errors, each as
(file, line, message), not the 60 lines of make's dependency-graph chatter
around them.

Design rule: only lines the COMPILER emitted as errors (or linker/loader as
undefined symbols) survive. Everything else — progress bars, "make[2]: Entering
directory", warnings without errors, repeated duplicates of the same error
across aic/aiv object builds — is dropped.
"""
from __future__ import annotations

import re
from typing import Dict, List

# The compiler states what broke and where. Capture both, keep the message.
_FILE_LINE_ERR = re.compile(r"([\w./+-]+\.(?:cpp|h|cc|hpp)):(\d+)(?::\d+)?:\s*(?:fatal\s+)?error:\s*(.+)")
_UNDEF_SYMBOL = re.compile(r"undefined (?:symbol|reference)[^\n]*?([A-Za-z_]\w+)")
_BACKEND_ERR = re.compile(r"fatal error:\s*(error in backend:.+)")

# Lines that look like errors but are make's plumbing, not diagnostics.
_NOISE = re.compile(
    r"^(?:make(?:\[\d+\])?:|\s+|\*{3})"  # make[2]: *** [target] Error 1
)


def extract_key_errors(build_log: str, limit: int = 6) -> Dict[str, List[dict]]:
    """Distil a build log into (at most `limit`) distinct actionable errors.

    Returns {"errors": [{"file","line","msg"}], "count_seen": N} where
    count_seen is the number of diagnostic lines BEFORE de-duplication, so a
    40-error cascade still reports "40 errors, 3 distinct".
    """
    errors: List[dict] = []
    seen: set = set()
    n_diag = 0
    for line in (build_log or "").splitlines():
        m = _FILE_LINE_ERR.search(line)
        if m:
            n_diag += 1
            entry = {"file": m.group(1), "line": int(m.group(2)),
                     "msg": m.group(3).strip()[:200]}
            key = (entry["file"], entry["msg"])
            if key not in seen and len(errors) < limit:
                seen.add(key)
                errors.append(entry)
            continue
        m = _UNDEF_SYMBOL.search(line)
        if m:
            n_diag += 1
            entry = {"file": "(link)", "line": 0,
                     "msg": "undefined symbol: " + m.group(1)[:120]}
            if entry["msg"] not in seen and len(errors) < limit:
                seen.add(entry["msg"])
                errors.append(entry)
            continue
        m = _BACKEND_ERR.search(line)
        if m:
            n_diag += 1
            entry = {"file": "(backend)", "line": 0, "msg": m.group(1)[:200]}
            if entry["msg"] not in seen and len(errors) < limit:
                seen.add(entry["msg"])
                errors.append(entry)
    return {"errors": errors, "count_seen": n_diag}


def render_key_errors(extracted: Dict[str, List[dict]]) -> str:
    """Compact human/model-facing rendering, bounded to ~600 chars."""
    errs = extracted.get("errors") or []
    if not errs:
        return ""
    lines = []
    for e in errs:
        loc = f"{e['file']}:{e['line']}" if e.get("line") else e["file"]
        lines.append(f"- {loc}: {e['msg']}")
    out = "\n".join(lines)
    extra = extracted.get("count_seen", len(errs)) - len(errs)
    if extra > 0:
        out += f"\n(另有 {extra} 条重复/次要错误未列出)"
    return out[:900]
