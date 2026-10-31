from __future__ import annotations

import io
import json
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

from conftest import FIXTURES
from trajevo.config import LeakageConfig
from trajevo.leakage import LeakageIndex, check_task, file_text, screen_materials, tokens
from trajevo.inputs import _quarantine, check_materials

CFG = LeakageConfig()
EVAL_TEXT = "Migrate the inventory service config to schema v2 and write a short report of what changed"
ZH_BENCH = "根据《二〇二五年度客户名单》和《通知撰写指南》，起草一批随文件寄出的通知，同时输出纯文本和文档两种格式。"
UNRELATED = LeakageIndex.build([("x.txt", "unrelated benchmark text about something else entirely here")], 8)


def test_no_external_corpus_keeps_label_and_private_answer_checks(tmp_path):
    empty = LeakageIndex.build([], 8)
    task = _task(tmp_path, 'Process fresh records for ReferenceSuite.')
    report = check_task(task, empty, LeakageConfig(benchmark_labels=['ReferenceSuite']))
    assert any('benchmark labels' in r for r in report['reasons'])
    secret = 'The private approval passphrase is ivory meadow lantern orbit.'
    (task / 'solution').mkdir()
    (task / 'solution/solve.sh').write_text(secret)
    (task / 'environment/workspace/answer.txt').write_text(secret)
    report = check_task(task, empty, LeakageConfig())
    assert not report['passed'] and report['reasons']


def _task(root: Path, instruction: str, files: dict[str, str | bytes] | None = None,
          rubric: list[dict] | None = None) -> Path:
    (root / "environment/workspace").mkdir(parents=True)
    (root / "instruction.md").write_text(instruction, encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests/criteria.json").write_text(json.dumps({"items": rubric or [{"id": "r1", "criterion": "done"}]},
                                                 ensure_ascii=False), encoding="utf-8")
    for name, data in (files or {}).items():
        path = root / "environment/workspace" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
    return root


def test_containment_survives_padding(tmp_path: Path) -> None:
    index = LeakageIndex.build([("a.txt", EVAL_TEXT)], 8)
    padding = " ".join(f"filler sentence {i} about cooking pasta." for i in range(300))
    assert index.closest(f"{padding} {EVAL_TEXT} {padding}")[0] == 1.0
    leaked = check_task(_task(tmp_path / "a", f"Please: {EVAL_TEXT}"), index, CFG)
    assert not leaked["passed"] and "too similar" in leaked["reasons"][0]
    clean = check_task(_task(tmp_path / "b", "Summarise the meeting notes into three action items."), index, CFG)
    assert clean["passed"] and clean["max_containment"] < 0.3
    assert "a.txt" not in json.dumps(leaked)  # benchmark names are never written down


def test_task_metadata_is_scanned_for_copied_content_and_benchmark_labels(tmp_path):
    task = _task(tmp_path, "Process the fresh records according to their policy.")
    metadata = task / "task.toml"
    metadata.write_text('[task]\nname="fresh-task"\nkeywords=["reference-suite"]\n')
    report = check_task(task, UNRELATED, LeakageConfig(benchmark_labels=['ReferenceSuite']))
    assert any("task.toml" in reason and "benchmark labels" in reason for reason in report["reasons"])
    metadata.write_text('[task]\nname="fresh-task"\ndescription=' + json.dumps(EVAL_TEXT) + '\n')
    report = check_task(task, LeakageIndex.build([("source", EVAL_TEXT)], 8), CFG)
    assert any("too similar" in reason for reason in report["reasons"])


@pytest.mark.parametrize('label,visible', [('ReferenceSuite','reference_suite'),
    ('Dataset+[v3]','DATASET+[v3]'), ('内部测评','内部测评')])
def test_any_configured_dataset_label_is_checked(tmp_path, label, visible):
    task = _task(tmp_path, f'Complete the fresh task. Source: {visible}')
    assert check_task(task, UNRELATED, LeakageConfig())['passed']
    report = check_task(task, UNRELATED, LeakageConfig(benchmark_labels=[label]))
    assert not report['passed'] and any('benchmark labels' in r for r in report['reasons'])


@pytest.mark.parametrize('location', ['instruction.md', 'task.toml', 'solution/solve.sh'])
def test_final_task_detects_partial_copy_from_a_long_source(tmp_path, location):
    original=' '.join(f'caseword{i}' for i in range(250))
    excerpt=' '.join(f'caseword{i}' for i in range(30,55))
    index=LeakageIndex.build([('source',original)],8)
    assert index.closest(excerpt)[0] < CFG.max_containment
    task = _task(tmp_path, 'Process the new records.')
    path = task / location
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(excerpt, encoding='utf-8')
    report = check_task(task, index, CFG)
    assert not report['passed'] and any('verbatim span' in reason for reason in report['reasons'])


def test_identical_benchmark_file(tmp_path: Path) -> None:
    index = LeakageIndex.from_texts_dir(FIXTURES / "task_texts", 30, 64)
    bench = (FIXTURES / "task_texts" / "bench-002.txt").read_text(encoding="utf-8")
    copied = check_task(_task(tmp_path, "Please help.", {"notes.md": bench.replace("\n", "\r\n") + "  "}), index, CFG)
    assert not copied["passed"] and any("verbatim" in r for r in copied["reasons"])


def test_chinese_text_is_shingled_per_character() -> None:
    assert tokens("起草通知 draft v2") == ["起", "草", "通", "知", "draft", "v2"]
    index = LeakageIndex.build([("zh.txt", ZH_BENCH)], 8)
    edited = ZH_BENCH.replace("二〇二五", "二〇二六").replace("通知", "公告", 1)
    assert index.closest("请帮忙：" + ZH_BENCH)[0] == 1.0
    assert index.closest(edited)[0] > 0.5
    assert index.closest("请把会议纪要整理成三条待办事项，并发给项目组。")[0] < 0.1


def _docx(text: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", f"<w:document><w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>")
        archive.writestr("word/comments.xml", "<w:comments><w:p><w:t>secret comment</w:t></w:p></w:comments>")
    return buffer.getvalue()


def test_office_files_are_read_and_unknown_binaries_fail_closed(tmp_path: Path) -> None:
    index = LeakageIndex.build([("zh.txt", ZH_BENCH)], 8)
    leaked = check_task(_task(tmp_path / "a", "请完成任务。", {"guide.docx": _docx(ZH_BENCH)}), index, CFG)
    assert not leaked["passed"] and "too similar" in leaked["reasons"][0]
    text, ok = file_text(tmp_path / "a" / "environment/workspace" / "guide.docx", 10**6)
    assert ok and "secret comment" in (text or "")
    binary = _task(tmp_path / "b", "请完成任务。", {"spec.pdf": b"%PDF-1.7\x00\x01binary", "chart.png": b"\x89PNG\x00"})
    record = check_task(binary, index, CFG)
    assert not record["passed"] and record["unchecked_files"] == ["environment/workspace/spec.pdf"]  # images are fine
    assert check_task(binary, index, LeakageConfig(allow_unchecked_binaries=True))["passed"]


RUBRIC = [{"id": "r1", "criterion": "报告按地区汇总上季度收入", "guide": "5 = 每个地区都有汇总"},
          {"id": "r2", "criterion": "交付前核对了全部数字"}]


def test_rubric_copied_into_shipped_files(tmp_path: Path) -> None:
    copy = json.dumps({"items": RUBRIC}, ensure_ascii=False)
    task = _task(tmp_path / "a", "写季度报告。", {"copy.json": copy}, RUBRIC)
    assert any("environment contains most of tests/criteria.json" in r for r in check_task(task, UNRELATED, CFG)["reasons"])
    skill = _task(tmp_path / "b", "写季度报告。", rubric=RUBRIC)
    (skill / "environment/skills" / "s").mkdir(parents=True)
    (skill / "environment/skills" / "s" / "SKILL.md").write_text(copy, encoding="utf-8")
    assert any("environment contains most of tests/criteria.json" in r for r in check_task(skill, UNRELATED, CFG)["reasons"])
    exact = _task(tmp_path / "d", "写季度报告。", rubric=RUBRIC)
    shutil.copyfile(exact / "tests/criteria.json", exact / "environment/workspace" / "r.json")
    assert any("is a copy of tests/criteria.json" in r for r in check_task(exact, UNRELATED, CFG)["reasons"])


def test_user_sim_copied_into_the_instruction(tmp_path: Path) -> None:
    script = "Persona: the finance lead who only reveals the threshold of five hundred euros when asked directly"
    task = _task(tmp_path, f"Hello. {script}")
    (task / "user_sim.md").write_text(script, encoding="utf-8")
    assert any("instruction.md contains most of user_sim.md" in r for r in check_task(task, UNRELATED, CFG)["reasons"])


def test_git_history_is_read_through_git(tmp_path: Path) -> None:
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    rubric = [{"id": "r1", "criterion": "the parser handles quoted commas inside every field"},
              {"id": "r2", "criterion": "the tests cover empty input and a trailing newline"}]
    task = _task(tmp_path, "Fix the parser.", {"parser.py": "def parse(line):\n    return line.split(',')\n"}, rubric)
    ws = task / "environment/workspace"

    def git(*args: str) -> None:
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=ws, check=True,
                       capture_output=True)

    git("init", "-q")
    (ws / "notes.md").write_text(" ".join(i["criterion"] for i in rubric), encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "solution notes")
    (ws / "notes.md").unlink()  # removed from the tree, still in the history
    git("commit", "-qam", "cleanup")
    record = check_task(task, UNRELATED, CFG)
    assert record["unchecked_files"] == []
    assert any("environment contains most of tests/criteria.json" in r for r in record["reasons"])


def test_materials_are_screened_and_quarantined(tmp_path: Path) -> None:
    index = LeakageIndex.build([("a.txt", EVAL_TEXT)], 8)
    root = tmp_path / "c0"
    (root / "d").mkdir(parents=True)
    (root / "d" / "ok.md").write_text("A checklist for verifying outputs.", encoding="utf-8")
    (root / "d" / "bench.md").write_text(f"Found online: {EVAL_TEXT}", encoding="utf-8")
    (root / "d" / "scan.pdf").write_bytes(b"%PDF-1.7\x00\x01")
    (root / "manifest.jsonl").write_text("".join(json.dumps({"file": f"d/{n}", "kind": "document", "format": n[-3:]})
                                                 + "\n" for n in ("ok.md", "bench.md", "scan.pdf")),
                                         encoding="utf-8")
    assert check_materials(root) == []
    flagged = screen_materials(root, index, CFG)
    assert sorted(flagged) == ["d/bench.md", "d/scan.pdf"]
    _quarantine(root, tmp_path / "q", flagged)
    assert sorted(p.name for p in (root / "d").iterdir()) == ["ok.md"]
    assert (tmp_path / "q" / "d" / "bench.md").exists()
    assert check_materials(root) == []  # the manifest no longer lists the moved files
    kept = [json.loads(line)["file"] for line in (tmp_path / "q" / "manifest.jsonl").read_text(encoding="utf-8").splitlines()]
    assert kept == ["d/bench.md", "d/scan.pdf"]  # their rows are kept with them
    (root / "manifest.jsonl").write_text(json.dumps({"file": "nope.md"}) + "\n", encoding="utf-8")
    assert "do not exist" in check_materials(root)[0]


def test_dockerfile_is_checked(tmp_path: Path) -> None:
    task = _task(tmp_path, "Run the nightly job.", rubric=RUBRIC)
    private = (task / "tests/criteria.json").read_text(encoding="utf-8")
    (task / "environment/Dockerfile").write_text("FROM python:3.12\n# " + private, encoding="utf-8")
    assert any("contains most of tests/criteria.json" in r for r in check_task(task, UNRELATED, CFG)["reasons"])


def test_git_materials_are_screened_through_git(tmp_path: Path) -> None:
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    index = LeakageIndex.build([("a.txt", EVAL_TEXT)], 8)
    repo = tmp_path / "m" / "repos" / "tool"
    repo.mkdir(parents=True)

    def git(*args: str) -> None:
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=repo, check=True,
                       capture_output=True)

    git("init", "-q")
    (repo / "README.md").write_text("A small tool.", encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "init")
    assert screen_materials(tmp_path / "m", index, CFG) == {}  # .git objects are not "binaries"
    (repo / "old.md").write_text(EVAL_TEXT, encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "add")
    (repo / "old.md").unlink()
    git("commit", "-qam", "remove")
    assert screen_materials(tmp_path / "m", index, CFG) == {"repos/tool": ["too similar to a benchmark task"]}


def test_gb18030_benchmark_texts(tmp_path: Path) -> None:
    (tmp_path / "zh.txt").write_bytes(ZH_BENCH.encode("gb18030"))
    index = LeakageIndex.from_texts_dir(tmp_path, 8, 256)
    assert index.closest("请帮忙：" + ZH_BENCH)[0] == 1.0


def test_latin1_text_is_readable(tmp_path: Path) -> None:
    (tmp_path / "LICENSE.txt").write_bytes("Copyright \u00a9 2015 Example. All rights reserved.\n".encode("latin-1"))
    text, ok = file_text(tmp_path / "LICENSE.txt", 10**6)
    assert ok and "2015 Example" in (text or "")
    (tmp_path / "blob.dat").write_bytes(bytes(range(1, 32)) * 50 + b"\xa9")
    assert file_text(tmp_path / "blob.dat", 10**6) == (None, True)  # binary without printable runs


def test_binaries_and_archives_are_read(tmp_path: Path) -> None:
    import gzip
    import io
    import tarfile
    import zipfile

    wording = EVAL_TEXT.encode("utf-8")
    # a packet capture / legacy xls: wording in a binary shows in its printable runs
    (tmp_path / "trace.pcap").write_bytes(b"\xd4\xc3\xb2\xa1\x00\x00" + wording + b"\x00\x01")
    (tmp_path / "old.xls").write_bytes(b"\xd0\xcf\x11\xe0\x00" + EVAL_TEXT.encode("utf-16-le") + b"\x00\x00")
    for name in ("trace.pcap", "old.xls"):
        text, ok = file_text(tmp_path / name, 10**6)
        assert ok and EVAL_TEXT.split()[3] in (text or "")
    # compressed streams and archives are read member by member, nested ones too
    (tmp_path / "log.txt.gz").write_bytes(gzip.compress(wording))
    inner = io.BytesIO()
    with tarfile.open(fileobj=inner, mode="w") as tar:
        info = tarfile.TarInfo("notes/a.md")
        info.size = len(wording)
        tar.addfile(info, io.BytesIO(wording))
    with zipfile.ZipFile(tmp_path / "bundle.zip", "w") as archive:
        archive.writestr("data/rows.csv", "a,b\n1,2\n")
        archive.writestr("inner.tar.gz", gzip.compress(inner.getvalue()))
    for name in ("log.txt.gz", "bundle.zip"):
        text, ok = file_text(tmp_path / name, 10**6)
        assert ok and EVAL_TEXT.split()[3] in (text or ""), name
    index = LeakageIndex.build([("bench", EVAL_TEXT)], 8)
    assert screen_materials(tmp_path, index, LeakageConfig(), skip=()).keys() >= {"bundle.zip", "log.txt.gz", "trace.pcap"}
    # sealed or oversized containers cannot be checked
    (tmp_path / "x.7z").write_bytes(b"7z\xbc\xaf" + bytes(64))
    assert file_text(tmp_path / "x.7z", 10**6) == (None, False)
    (tmp_path / "big.gz").write_bytes(gzip.compress(bytes(4096)))
    assert file_text(tmp_path / "big.gz", 2048) == (None, False)



def test_material_kinds_and_reference_share(tmp_path: Path) -> None:
    root = tmp_path / "c0"
    (root / "d").mkdir(parents=True)
    for name in ("a.csv", "b.md", "c.md"):
        (root / "d" / name).write_text("x", encoding="utf-8")
    rows = [{"file": "d/a.csv", "kind": "data", "format": "csv"}, {"file": "d/b.md", "kind": "reference", "format": "md"},
            {"file": "d/c.md", "kind": "reference", "format": "md"}]
    (root / "manifest.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    assert check_materials(root) == []
    (root / "manifest.jsonl").write_text(json.dumps({"file": "d/a.csv", "kind": "dialogues"}) + "\n",
                                         encoding="utf-8")
    assert "needs kind" in check_materials(root)[0]


def test_pdf_text_and_opaque_data(tmp_path: Path) -> None:
    pypdf = pytest.importorskip("pypdf")
    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=200, height=200)
    with (tmp_path / "blank.pdf").open("wb") as fh:
        writer.write(fh)
    assert file_text(tmp_path / "blank.pdf", 10**6) == (None, True)  # no text layer: images only
    (tmp_path / "arr.npz").write_bytes(b"PK" + bytes(range(256)))
    assert file_text(tmp_path / "arr.npz", 10**6) == (None, True)
