"""Command line: ``trajevo data|feedback|run|collect|check-env|leakage|trace|handoff``.

Every command prints JSON. Exit codes: 0 ok, 1 a check said no (reasons in the output),
2 usage / configuration / tool error (anything unexpected also exits 2, never 1).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import sys
from pathlib import Path
from typing import Any

from trajevo.config import ConfigError, ExportConfig, LeakageConfig, load_config

EXIT_OK, EXIT_CHECK, EXIT_ERROR = 0, 1, 2


def _emit(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _verdict(problems: list[str], extra: dict[str, Any] | None = None) -> int:
    _emit({"ok": not problems, "problems": problems, **(extra or {})})
    return EXIT_OK if not problems else EXIT_CHECK


def _path(value: str | None) -> Path | None:
    return Path(value).resolve() if value else None


def _cmd_data(args: argparse.Namespace) -> int:
    """Generate feedback if missing, then author and calibrate tasks by business scenario."""
    from trajevo.hub import Hub, check_run_root
    from trajevo.inputs import run_feedback

    config = load_config(args.config)
    check_run_root(config.run_root, args.resume)  # reject collisions before any paid feedback session
    feedback = _path(args.feedback) or config.feedback
    if feedback is None:
        raise ConfigError("give --feedback or set feedback in the config")
    out: dict[str, Any] = {}
    if not feedback.is_file():
        if args.resume:
            raise ConfigError(f"cannot resume: feedback {feedback} does not exist")
        sources = [_path(args.results) or config.results_dir, _path(args.source), _path(args.previous_stats)]
        if not any(sources) and not args.prompt.strip():
            raise ConfigError(f"{feedback} does not exist: give --source / --prompt / --results / --previous-stats to write it "
                              "first, or run trajevo feedback")
        texts = config.benchmark_texts_dir if args.source or args.prompt.strip() else None
        if (args.source or args.prompt.strip()) and texts is None:
            raise ConfigError("set benchmark_texts_dir to save the task contamination index")
        record = asyncio.run(run_feedback(config, feedback, results=sources[0], previous_stats=sources[2],
                                          source=sources[1], texts_out=texts, prompt=args.prompt))
        out["feedback_run"] = {k: record[k] for k in ("ok", "problems", "duration_s", "cost_usd")}
        if not record["ok"]:
            return _verdict(record["problems"], out)
        config = load_config(args.config)  # benchmark texts may have just been written
    only = [d for d in args.scenarios.split(",") if d.strip()] if args.scenarios else None
    out.update(asyncio.run(Hub(config, feedback=feedback, only=only, resume=args.resume).run()))
    ok = out["export"].get("target_reached") is not False
    _emit({"ok": ok, **out})
    return EXIT_OK if ok else EXIT_CHECK


def _cmd_feedback(args: argparse.Namespace) -> int:
    from trajevo.inputs import run_feedback

    config = load_config(args.config)
    results = _path(args.results) or config.results_dir
    record = asyncio.run(run_feedback(config, Path(args.out).resolve(), results=results,
                                      previous_stats=_path(args.previous_stats), previous_feedback=_path(args.previous_feedback),
                                      source=_path(args.source), texts_out=_path(args.texts_out), prompt=args.prompt))
    _emit({**record, "texts_out": args.texts_out})
    return EXIT_OK if record["ok"] else EXIT_CHECK


def _cmd_collect(args: argparse.Namespace) -> int:
    from trajevo.inputs import run_collect

    config = load_config(args.config)
    result = asyncio.run(run_collect(config, Path(args.feedback).resolve(), Path(args.out).resolve(), args.n))
    problems = [p for c in result["collectors"] for p in c.get("problems", [])]
    return _verdict(problems, result)


def _cmd_check_env(args: argparse.Namespace) -> int:
    from trajevo.tasks import check_env

    return _verdict(check_env(Path(args.task)))


def _cmd_leakage(args: argparse.Namespace) -> int:
    from trajevo.leakage import check_task, index_for

    if args.config:
        config = load_config(args.config)
        cfg, texts = config.leakage, config.require_benchmark_texts()
    elif args.texts:
        cfg, texts = LeakageConfig(), Path(args.texts)
    else:
        raise ConfigError("give --config or --texts")
    report = check_task(Path(args.task), index_for(cfg, texts), cfg)
    return _verdict(report["reasons"], {k: v for k, v in report.items() if k not in ("passed", "reasons")})


def _cmd_trace(args: argparse.Namespace) -> int:
    from trajevo.tasks import load_spec
    from trajevo.trajectory import analyse, render_transcript

    export = load_config(args.config).export if args.config else ExportConfig()
    task = Path(args.task)
    report, segments = analyse(task, load_spec(task), Path(args.out), export)
    if args.transcript:
        Path(args.transcript).write_text(render_transcript(segments), encoding="utf-8")
    problems = [] if report["clean"] else [report["reason"] or "not clean", *report["issues"]]
    return _verdict(problems, {"report": report})


def _cmd_handoff(args: argparse.Namespace) -> int:
    from trajevo.tasks import check_env, handoff

    problems = check_env(Path(args.task))
    if problems:
        return _verdict(problems)
    manifest = handoff(Path(args.task), Path(args.out), args.id or "manual")
    return _verdict([], {"handoff": str(Path(args.out)), "components": [c["kind"] for c in manifest["components"]]})


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="trajevo", description="TrajEvo: generate data, get trajectories, accept")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("data", help="feedback (if missing) -> one environment per scenario -> calibrated tasks "
                                    "and their trajectories")
    p.add_argument("--config", required=True)
    p.add_argument("--resume", action="store_true", help="resume the existing run in run_root; otherwise require a fresh run")
    p.add_argument("--feedback", help="feedback.md (default: config feedback); written first when missing")
    p.add_argument("--scenarios", help="comma-separated scenarios to run (numbers or s01 …; default: all)")
    p.add_argument("--source", help="dataset file or directory for feedback when feedback.md is missing")
    p.add_argument("--prompt", default="", help="optional free-form request for feedback generation")
    p.add_argument("--results", help="feedback input when feedback.md is missing: evaluation results")
    p.add_argument("--previous-stats", help="feedback input when feedback.md is missing: the last export/stats.json")
    p.set_defaults(func=_cmd_data)

    p = sub.add_parser("feedback", help="one exploratory skill session -> business-scenario feedback")
    p.add_argument("--config", required=True)
    p.add_argument("--results", help="evaluation results (default: config results_dir)")
    p.add_argument("--previous-stats", help="a previous run's export/stats.json")
    p.add_argument("--previous-feedback", help="a previous run's feedback.md")
    p.add_argument("--source", help="dataset file or directory; the agent inspects its format and contents")
    p.add_argument("--prompt", default="", help="optional free-form request, scope or source URLs")
    p.add_argument("--texts-out", help="also write the benchmark task texts here (benchmark_texts_dir)")
    p.add_argument("--out", required=True)
    p.set_defaults(func=_cmd_feedback)

    p = sub.add_parser("collect", help="feedback.md -> materials dir (collect / fetch-* skills)")
    p.add_argument("--config", required=True)
    p.add_argument("--feedback", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--n", type=int, default=2, help="collectors in parallel")
    p.set_defaults(func=_cmd_collect)

    p = sub.add_parser("check-env", help="check a task directory against the environment format")
    p.add_argument("task")
    p.set_defaults(func=_cmd_check_env)

    p = sub.add_parser("leakage", help="run the leakage scripts on a task directory")
    p.add_argument("task")
    p.add_argument("--config")
    p.add_argument("--texts", help="benchmark texts dir (without --config)")
    p.set_defaults(func=_cmd_leakage)

    p = sub.add_parser("trace", help="analyse an executor result dir")
    p.add_argument("out", help="the executor's result dir (gateway.jsonl, workspace/, result.json)")
    p.add_argument("--task", required=True)
    p.add_argument("--config")
    p.add_argument("--transcript", help="write the judge transcript here")
    p.set_defaults(func=_cmd_trace)

    p = sub.add_parser("handoff", help="write the handoff dir of a task (public execution inputs; hides tests and reference solutions)")
    p.add_argument("task")
    p.add_argument("out")
    p.add_argument("--id", help="handoff id (opaque; default 'manual')")
    p.set_defaults(func=_cmd_handoff)
    return parser


def _utf8_streams() -> None:
    """Every command prints UTF-8 JSON, whatever the console's code page (GBK on Chinese
    Windows would otherwise crash on the first non-ASCII character)."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")


def _unwind_on_termination() -> None:
    """SIGTERM / SIGHUP unwind like Ctrl-C, so running sessions are killed, not orphaned."""

    def handler(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt

    for name in ("SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)
        if sig is not None:
            signal.signal(sig, handler)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stderr)
    if argv is None:  # a real process, not a test calling main()
        _utf8_streams()
        _unwind_on_termination()
    try:
        return args.func(args)
    except KeyboardInterrupt:
        raise
    except Exception as exc:  # noqa: BLE001 - every failure must exit 2, never look like a check verdict
        logging.getLogger("trajevo").debug("command failed", exc_info=True)
        _emit({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
