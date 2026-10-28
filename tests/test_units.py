from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest

from conftest import FIXTURES
from trajevo.config import ExportConfig, LeakageConfig
from trajevo.leakage import (
    LeakageIndex,
    check_task,
    containment,
    index_for,
    record_problem,
    shingles,
    tokens,
    write_record,
)
from trajevo.storage import RunLayout, task_digest, write_json, write_jsonl
from trajevo.token_count import make_counter

EVAL_TEXT = "Migrate the inventory service config to schema v2 and write a short report of what changed"


def test_containment_survives_padding() -> None:
    index = LeakageIndex.build([("a.txt", EVAL_TEXT)], 8)
    padding = " ".join(f"filler sentence {i} about cooking pasta." for i in range(300))
    assert index.closest(f"{padding} {EVAL_TEXT.upper()}! {padding}")[0] == 1.0
    assert index.closest(padding)[0] == 0.0
    assert index.closest("Migrate the payroll service config to schema v3 and email the team")[0] < 0.3


def test_short_eval_text_is_too_generic_to_judge() -> None:
    index = LeakageIndex.build([("short.txt", "Fix the failing tests")], 8)
    assert index.closest("Please fix the failing tests in the parser module")[0] == 0.0
    assert containment(frozenset(), shingles("x", 8)) == 0.0


def _task(root: Path, instruction: str, files: dict[str, str | bytes] | None = None) -> Path:
    task = root / "task"
    (task / "workspace").mkdir(parents=True)
    (task / "instruction.md").write_text(instruction, encoding="utf-8")
    write_json(task / "rubric.json", {"title": "t", "items": []})
    for rel, data in (files or {}).items():
        target = task / "workspace" / rel
        target.write_bytes(data if isinstance(data, bytes) else data.encode())
    return task


CFG = LeakageConfig()


def test_index_from_texts_dir_and_task_check(tmp_path: Path) -> None:
    index = LeakageIndex.from_texts_dir(FIXTURES / "task_texts", 8, 64)
    assert index.names == ("bench-001.txt", "bench-002.txt") and index.digest
    bench = (FIXTURES / "task_texts" / "bench-001.txt").read_text(encoding="utf-8")
    clean = check_task(_task(tmp_path / "a", "Summarise the meeting notes into three action items."), index, CFG)
    assert clean["passed"] and clean["max_containment"] < 0.3
    copied = check_task(_task(tmp_path / "b", "Please help.", {"notes.md": bench.replace("\n", "\r\n") + "  "}), index, CFG)
    assert not copied["passed"] and any("verbatim" in r for r in copied["reasons"])
    assert "bench-001" not in json.dumps(copied)  # benchmark names are never written down


ZH_BENCH = "根据《二〇二五年度客户名单》和《通知撰写指南》，起草一批随文件寄出的通知，同时输出纯文本和文档两种格式。"


def test_chinese_text_is_shingled_per_character(tmp_path: Path) -> None:
    assert tokens("起草通知 draft v2") == ["起", "草", "通", "知", "draft", "v2"]
    index = LeakageIndex.build([("zh.txt", ZH_BENCH)], 8)
    edited = ZH_BENCH.replace("二〇二五", "二〇二六").replace("通知", "公告", 1)
    assert index.closest("请帮忙：" + ZH_BENCH)[0] == 1.0
    assert index.closest(edited)[0] > 0.5  # small edits do not hide a copy
    assert index.closest("请把会议纪要整理成三条待办事项，并发给项目组。")[0] < 0.1


def _docx(text: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", f"<w:document><w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>")
    return buffer.getvalue()


def test_office_files_are_read_and_unknown_binaries_fail_closed(tmp_path: Path) -> None:
    index = LeakageIndex.build([("zh.txt", ZH_BENCH)], 8)
    leaked = check_task(_task(tmp_path / "a", "请完成任务。", {"guide.docx": _docx(ZH_BENCH)}), index, CFG)
    assert not leaked["passed"] and "too similar" in leaked["reasons"][0]
    binary = _task(tmp_path / "b", "请完成任务。", {"spec.pdf": b"%PDF-1.7\x00\x01binary", "chart.png": b"\x89PNG\x00"})
    record = check_task(binary, index, CFG)
    assert not record["passed"] and record["unchecked_files"] == ["spec.pdf"]  # images are fine
    assert check_task(binary, index, LeakageConfig(allow_unchecked_binaries=True))["passed"]


def test_rubric_and_user_sim_in_the_workspace(tmp_path: Path) -> None:
    index = LeakageIndex.build([("x.txt", "unrelated benchmark text about something else entirely here")], 8)
    rubric = {"title": "季度报告", "items": [
        {"id": "r1", "text": "报告按地区汇总上季度收入", "kind": "judgment", "critical": True},
        {"id": "r2", "text": "交付前核对了全部数字", "kind": "judgment"}]}
    task = _task(tmp_path, "写季度报告。", {"copy.json": json.dumps(rubric, ensure_ascii=False)})
    write_json(task / "rubric.json", rubric)
    assert any("rubric.json" in r for r in check_task(task, index, CFG)["reasons"])


def test_leakage_record_goes_stale(tmp_path: Path) -> None:
    index = LeakageIndex.from_texts_dir(FIXTURES / "task_texts", 8, 256)
    task = _task(tmp_path, "Summarise the meeting notes into three action items.", {"a.txt": "x"})
    assert "no leakage record" in (record_problem(task) or "")
    record = check_task(task, index, CFG)
    write_record(task, record)
    assert record_problem(task, record["index_sha256"]) is None
    assert "index or leakage settings changed" in (record_problem(task, "other") or "")
    assert check_task(task, index, LeakageConfig(max_containment=0.2))["index_sha256"] != record["index_sha256"]
    (task / "user_sim.md").write_text("Persona: busy.", encoding="utf-8")
    assert "changed after" in (record_problem(task) or "")
    write_record(task, {**check_task(task, index, CFG), "passed": False, "reasons": ["x"]})
    assert "failed" in (record_problem(task) or "")


def test_task_digest_covers_task_files_only(tmp_path: Path) -> None:
    task = _task(tmp_path, "go", {"a.txt": "1"})
    first = task_digest(task)
    (task / "leakage.json").write_text("{}")
    (task / "status.json").write_text("{}")
    assert task_digest(task) == first
    (task / "workspace" / "a.txt").write_text("2")
    assert task_digest(task) != first


def test_layout_and_jsonl(tmp_path: Path) -> None:
    layout = RunLayout(tmp_path, 3)
    assert layout.iter_dir.name == "iter_003"
    assert layout.rollout_dir("t", "r") == tmp_path / "iter_003" / "tasks" / "t" / "rollouts" / "r"
    described = layout.describe()
    assert described["selection"].endswith("selection.json") and "user_sim.md" in " ".join(described["task"]["files"])
    n = write_jsonl(tmp_path / "a.jsonl", [{"a": 1}, {"b": "中文"}])
    assert n == 2 and json.loads((tmp_path / "a.jsonl").read_text(encoding="utf-8").splitlines()[1]) == {"b": "中文"}


def test_token_counter_estimate() -> None:
    assert make_counter(ExportConfig(max_tokens=None)) is None
    count = make_counter(ExportConfig(max_tokens=1000, chars_per_token=2.0))
    assert count is not None
    assert 50 < count([{"role": "user", "content": "x" * 100}], None) < 80
    assert count([{"role": "user", "content": "中" * 100}], None) > 100


def test_token_counter_needs_transformers(monkeypatch) -> None:
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "transformers":
            raise ImportError("no transformers")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(RuntimeError, match="transformers"):
        make_counter(ExportConfig(max_tokens=1000, tokenizer="some/model"))


def test_instruction_and_user_sim_must_not_carry_the_rubric(tmp_path: Path) -> None:
    index = LeakageIndex.build([("x.txt", "unrelated benchmark text about something else entirely here")], 8)
    rubric = {"title": "Quarterly report", "items": [
        {"id": "r1", "text": "result csv has the columns date and total in this order", "kind": "deterministic",
         "critical": True, "how_to_verify": "head -1 result.csv"},
        {"id": "r2", "text": "the summary mentions the three largest regions by revenue", "kind": "judgment"},
        {"id": "r3", "text": "the report states the currency used for every figure", "kind": "judgment"}]}
    # one requirement repeated in the instruction is normal (the expected output must be derivable)
    single = _task(tmp_path, "Write the report: result csv has the columns date and total in this order.",
                   {"data.csv": "a,b\n"})
    write_json(single / "rubric.json", rubric)
    assert check_task(single, index, CFG)["passed"]
    copied = " ".join(i["text"] for i in rubric["items"]) + ". Check with head -1 result.csv."
    task = _task(tmp_path / "copied", copied, {"data.csv": "a,b\n"})
    write_json(task / "rubric.json", rubric)
    assert any("instruction.md contains most of rubric.json" in r for r in check_task(task, index, CFG)["reasons"])
    clean = _task(tmp_path / "c", "Write the quarterly report from data.csv.", {"data.csv": "a,b\n"})
    write_json(clean / "rubric.json", rubric)
    (clean / "user_sim.md").write_text("Persona: CFO. " + rubric["items"][1]["text"] + ". " +
                                       rubric["items"][2]["text"] + ". Run head -1 result.csv.", encoding="utf-8")
    assert any("user_sim.md contains most of rubric.json" in r for r in check_task(clean, index, CFG)["reasons"])


def test_text_files_are_decoded_strictly(tmp_path: Path) -> None:
    from trajevo.leakage import file_text

    (tmp_path / "gbk.txt").write_bytes("季度报告".encode("gb18030"))
    (tmp_path / "late_nul.txt").write_bytes(b"x" * 10000 + b"\x00")
    (tmp_path / "fake.pdf").write_bytes(b"%PDF-1.4 plain looking head")
    assert file_text(tmp_path / "gbk.txt", 10**6) == ("季度报告", True)
    assert file_text(tmp_path / "late_nul.txt", 10**6) == (None, False)  # NUL anywhere means binary
    assert file_text(tmp_path / "fake.pdf", 10**6) == (None, False)


def test_current_digest_matches_the_built_index(tmp_path: Path) -> None:
    from conftest import base_config
    from trajevo.config import Config
    from trajevo.leakage import current_digest, settings_digest

    data = base_config(tmp_path, "http://x")
    config = Config.model_validate(data)
    index = index_for(config.leakage, config.require_task_texts())
    assert current_digest(config) == settings_digest(index, config.leakage)


def test_git_history_is_read_through_git(tmp_path: Path) -> None:
    import shutil
    import subprocess

    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    index = LeakageIndex.build([("x.txt", "unrelated benchmark text about something else entirely here")], 8)
    rubric = {"title": "t", "items": [
        {"id": "r1", "text": "the parser handles quoted commas inside every field", "kind": "judgment", "critical": True},
        {"id": "r2", "text": "the tests cover empty input and a trailing newline", "kind": "judgment"}]}
    task = _task(tmp_path, "Fix the parser.", {"parser.py": "def parse(line):\n    return line.split(',')\n"})
    write_json(task / "rubric.json", rubric)
    ws = task / "workspace"

    def git(*args: str) -> None:
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=ws, check=True,
                       capture_output=True)

    git("init", "-q")
    (ws / "notes.md").write_text(" ".join(i["text"] for i in rubric["items"]), encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "solution notes")
    (ws / "notes.md").unlink()  # removed from the tree, still in the history
    git("commit", "-qam", "cleanup")
    record = check_task(task, index, CFG)
    assert record["unchecked_files"] == []  # .git is read through git, not treated as binary
    assert any("workspace contains most of rubric.json" in r for r in record["reasons"])


def test_office_comments_and_properties_are_read(tmp_path: Path) -> None:
    from trajevo.leakage import file_text

    docx = tmp_path / "a.docx"
    with zipfile.ZipFile(docx, "w") as z:
        z.writestr("word/document.xml",
                   "<w:document><w:p><w:r><w:t>Hel</w:t></w:r><w:r><w:t>lo</w:t></w:r></w:p></w:document>")
        z.writestr("word/comments.xml", "<w:comments><w:p><w:t>secret comment</w:t></w:p></w:comments>")
        z.writestr("docProps/core.xml", "<cp:keywords>hidden keyword</cp:keywords>")
    text, ok = file_text(docx, 10**6)
    assert ok and "Hello" in text and "secret comment" in text and "hidden keyword" in text


def test_transcript_bytes_survive_carriage_returns(tmp_path: Path) -> None:
    from trajevo.storage import write_text_exact

    text = "a,b\r\n1,2\r\nprogress 10%\rprogress 100%\n"
    write_text_exact(tmp_path / "t.md", text)
    assert (tmp_path / "t.md").read_bytes() == text.encode("utf-8")


def test_concurrent_pool_rebuilds_are_serialized(tmp_path: Path) -> None:
    import threading

    from conftest import base_config
    from trajevo.config import Config
    from trajevo.export import rebuild_pool

    config = Config.model_validate(base_config(tmp_path, "http://x"))
    for n in range(3):
        export = config.run_root / f"iter_{n:03d}" / "export"
        write_jsonl(export / "sft.jsonl", [{"iter": n, "i": i} for i in range(500)])
        write_json(export / "summary.json", {"index_sha256": "current" if n < 2 else "old"})
    errors: list[BaseException] = []

    def rebuild() -> None:
        try:
            assert rebuild_pool(config, "current") == (1000, ["iter_002"])
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=rebuild) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert len(config.pool_path.read_text(encoding="utf-8").splitlines()) == 1000
    assert not list(config.pool_path.parent.glob(".*.tmp"))


def test_corpus_is_screened_file_by_file(tmp_path: Path, capsys) -> None:
    import yaml

    from conftest import base_config
    from trajevo.cli import EXIT_GATE, EXIT_OK, main

    corpus = tmp_path / "corpus"
    (corpus / "docs").mkdir(parents=True)
    (corpus / "docs" / "guide.md").write_text("How to reconcile quarterly invoices with the ledger.", encoding="utf-8")
    config = tmp_path / "c.yaml"
    config.write_text(yaml.safe_dump(base_config(tmp_path, "http://x")), encoding="utf-8")
    assert main(["leakage", "--config", str(config), "--corpus", str(corpus)]) == EXIT_OK
    capsys.readouterr()
    bench = (FIXTURES / "task_texts" / "bench-001.txt").read_text(encoding="utf-8")
    (corpus / "docs" / "copied.txt").write_text(bench, encoding="utf-8")
    (corpus / "scan.pdf").write_bytes(b"%PDF-1.4\x00")
    assert main(["leakage", "--config", str(config), "--corpus", str(corpus)]) == EXIT_GATE
    out = json.loads(capsys.readouterr().out)
    assert out["flagged"] == ["docs/copied.txt", "scan.pdf"] and "bench-001" not in json.dumps(out)
    assert (corpus / ".leakage.json").exists()
