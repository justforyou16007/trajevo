"""Command line: ``trajevo gateway|spawn|sim|bundle|trace|leakage|check|audit|export|layout``.

Every command prints JSON. Exit codes: 0 ok, 1 a gate said no (reasons in the output),
2 usage / configuration / tool error (anything unexpected also exits 2, never 1).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import sys
from pathlib import Path
from typing import Any

from trajevo.config import Config, ConfigError, load_config

EXIT_OK, EXIT_GATE, EXIT_ERROR = 0, 1, 2


def _emit(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _gate(problems: list[str], extra: dict[str, Any] | None = None) -> int:
    _emit({"ok": not problems, "problems": problems, **(extra or {})})
    return EXIT_OK if not problems else EXIT_GATE


def _config(args: argparse.Namespace) -> Config:
    return load_config(args.config)


# --- gateway -----------------------------------------------------------------------------


def _cmd_gateway(args: argparse.Namespace) -> int:
    from trajevo.gateway import Gateway, RegistryResolver

    config = _config(args)
    token = os.environ.get(config.gateway.admin_token_env, "")
    if not token:
        raise ConfigError(f"set {config.gateway.admin_token_env} (the admin token spawn/sim use)")
    # each side only serves (and needs credentials for) the endpoints it uses
    endpoints = {name: config.endpoints[name] for name in config.side_endpoints(args.side)}
    gateway = Gateway(endpoints, RegistryResolver(), config.gateway.read_timeout_s, admin_token=token,
                      allowed_paths=config.gateway.allowed_paths)

    async def serve() -> None:
        await gateway.start(config.gateway.host, config.gateway.port)
        print(f"gateway on {config.gateway.url}/r/<endpoint>/<key>/...", file=sys.stderr, flush=True)
        try:
            await asyncio.Event().wait()
        finally:
            await gateway.stop()

    try:
        asyncio.run(serve())
    except KeyboardInterrupt:
        pass
    return EXIT_OK


# --- spawn ---------------------------------------------------------------------------------


def _pairs(values: list[str] | None) -> dict[str, Path]:
    out = {}
    for value in values or []:
        name, sep, path = value.partition("=")
        if not sep or not name:
            raise ConfigError(f"--input expects NAME=PATH, got {value!r}")
        out[name] = Path(path)
    return out


def _cmd_spawn(args: argparse.Namespace) -> int:
    from trajevo import spawn
    from trajevo.check import parse_output_check

    config = _config(args)
    if args.action == "teacher":
        checks = [parse_output_check(spec, config) for spec in args.check or []]
        prompt = Path(args.prompt_file).read_text(encoding="utf-8")
        origin = {"iter": args.iter} if args.iter is not None else {}
        result = asyncio.run(spawn.run_teacher(
            config, args.role, prompt, _pairs(args.input), args.output or [], Path(args.dest), checks,
            optional_outputs=args.optional_output or [], hint=args.hint or "", origin=origin,
        ))
        _emit(result)
        return EXIT_OK if result["ok"] else EXIT_GATE
    if args.action == "open":
        state = asyncio.run(spawn.open_session(config, args.harness, Path(args.task), Path(args.out)))
        _emit({"ok": True, "handle": args.out, "key": state["key"], "task_sha256": state["task_sha256"],
               "budget_s": state["budget_s"]})
        return EXIT_OK
    if args.action == "turn":
        prompt = Path(args.prompt_file).read_text(encoding="utf-8-sig") if args.prompt_file else None
        turn = asyncio.run(spawn.run_turn(config, Path(args.handle), prompt))
        if args.result_out:
            _write_text(Path(args.result_out), turn.get("result") or "")
        _emit(turn)
        failed = turn.get("timed_out") or turn.get("returncode") not in (0, None) or turn.get("is_error")
        return EXIT_GATE if failed else EXIT_OK
    if args.action == "close":
        state = asyncio.run(spawn.close_session(config, Path(args.handle)))
        _emit({"ok": True, "closed": state["closed"], "turns": len(state["turns"])})
        return EXIT_OK
    state = asyncio.run(spawn.run_rollout(config, args.harness, Path(args.task), Path(args.out)))
    _emit({"ok": True, "closed": state["closed"], "turns": state["turns"]})
    return EXIT_OK


# --- sim / bundle / trace / leakage ------------------------------------------------------


def _write_text(path: Path, text: str) -> None:
    """Exactly ``text`` as UTF-8 (no BOM, no added newline): relayed messages are compared."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _cmd_sim(args: argparse.Namespace) -> int:
    from trajevo import sim

    if args.action == "init":
        sim.init_dialogue(Path(args.dialogue), Path(args.instruction).read_text(encoding="utf-8-sig"))
        _emit({"ok": True})
        return EXIT_OK
    config = _config(args)
    reply = Path(args.assistant_file).read_text(encoding="utf-8-sig")
    result = asyncio.run(sim.next_turn(config, Path(args.dialogue), Path(args.user_sim), Path(args.log),
                                       reply, args.turn))
    if args.message_out and result.get("message") is not None:
        _write_text(Path(args.message_out), result["message"])
    _emit(result)
    return EXIT_OK


def _cmd_bundle(args: argparse.Namespace) -> int:
    from trajevo import bundle

    if args.action == "pack-task":
        manifest = bundle.pack_task(Path(args.task), Path(args.out), _config(args))
    elif args.action == "pack-result":
        harness_files = _config(args).harness_files if args.config else bundle.DEFAULT_HARNESS_FILES
        manifest = bundle.pack_result(Path(args.rollout), Path(args.out), keep=args.keep, harness_files=harness_files)
    else:
        manifest = bundle.unpack(Path(args.bundle), Path(args.dest), args.kind)
    _emit({"ok": True, "kind": manifest["kind"], "n_files": len(manifest["files"]),
           "skipped": manifest.get("skipped", {})})
    return EXIT_OK


def _cmd_trace(args: argparse.Namespace) -> int:
    from trajevo import trace

    config = _config(args)
    dirs = [Path(d) for d in args.rollouts]
    if args.stats:
        _emit(trace.stats_over(config, dirs))
        return EXIT_OK
    reports = [trace.trace_rollout(config, d) for d in dirs]
    _emit(reports[0] if len(reports) == 1 else reports)
    return EXIT_OK if all(r["exportable"] for r in reports) else EXIT_GATE


def _cmd_leakage(args: argparse.Namespace) -> int:
    from trajevo.leakage import check_task, index_for, write_record

    config = _config(args)
    cfg = config.leakage
    index = index_for(cfg, config.require_task_texts())
    if not index.names:
        raise ConfigError("external_eval.task_texts_dir contains no *.txt files")
    if args.corpus:
        from trajevo.leakage import CORPUS_RECORD, check_corpus
        from trajevo.storage import write_json

        corpus = Path(args.corpus)
        if args.tasks:
            raise ConfigError("give either task dirs or --corpus, not both")
        if not corpus.is_dir():
            raise ConfigError(f"--corpus {corpus} is not a directory")
        record = check_corpus(corpus, index, cfg)
        write_json(corpus / CORPUS_RECORD, record)
        _emit({"ok": record["passed"], "n_files": len(record["files"]), "flagged": record["flagged"],
               "reasons": {rel: record["files"][rel]["reasons"] for rel in record["flagged"]}})
        return EXIT_OK if record["passed"] else EXIT_GATE
    if not args.tasks:
        raise ConfigError("leakage needs task dirs (or --corpus DIR)")
    results = {}
    for task in (Path(t) for t in args.tasks):
        record = check_task(task, index, cfg)
        write_record(task, record)
        results[task.name] = {k: record[k] for k in ("passed", "reasons", "max_containment")}
    ok = all(r["passed"] for r in results.values())
    _emit({"ok": ok, "tasks": results})
    return EXIT_OK if ok else EXIT_GATE


# --- check / export / layout ----------------------------------------------------------------


def _cmd_check(args: argparse.Namespace) -> int:
    from trajevo import check

    kind = args.kind
    if kind == "directions" and args.config:
        config = _config(args)
        return _gate(check.check_directions(Path(args.path), config.run_root, config.lineage))
    if kind in ("directions", "rubric", "validation"):
        problems = getattr(check, f"check_{kind}")(Path(args.path))
        return _gate(problems)
    if kind == "blueprint":
        if args.config:
            config = _config(args)
            return _gate(check.check_blueprint(Path(args.path), config.build, config.corpus.dir))
        return _gate(check.check_blueprint(Path(args.path)))
    if kind == "grade":
        return _gate(check.check_grade(Path(args.path), Path(args.rubric)))
    if kind == "skill":
        return _gate(check.check_skill(Path(args.path)))
    if kind == "task":
        if args.config:
            config = _config(args)
            return _gate(check.check_task(Path(args.path), config.harness_files, config.build, config.corpus.dir))
        return _gate(check.check_task(Path(args.path)))
    config = _config(args)
    if kind == "outcome":
        outcome, problems = check.outcome_from_files(
            Path(args.rubric), [Path(g) for g in args.grades], config.grading.pass_threshold
        )
        if outcome is not None and args.write:
            check.write_outcome(Path(args.write), outcome)
        return _gate(problems, {"outcome": outcome.model_dump() if outcome else None})
    if kind == "selection":
        from trajevo.storage import RunLayout

        layout = RunLayout(config.require_run_root(), args.iter)
        return _gate(check.check_selection(layout.selection, layout.iter_dir))
    return _gate(_config_problems(config, args.side), {"side": args.side})


def _config_problems(config: Config, side: str) -> list[str]:
    """Everything a run needs on one side. The generation side runs gateway + spawn only: it
    must not need (or hold) benchmark texts, rubrics or the simulated user's contract."""
    from trajevo.spawn import sandbox_problems

    requirements = [config.require_environment]
    if side == "local":
        requirements += [config.require_compaction_markers, config.require_task_texts, config.require_run_root,
                         config.require_pool_path, config.require_sim_endpoint]
    problems = []
    for requirement in requirements:
        try:
            requirement()
        except ConfigError as exc:
            problems.append(str(exc))
    problems.extend(sandbox_problems(config))
    missing = [n for n in config.side_endpoints(side)
               if config.endpoints[n].api_key_env and not os.environ.get(config.endpoints[n].api_key_env)]
    if missing:
        problems.append(f"credential env var not set for endpoints {missing}")
    if side == "local" and (config.rollout.sim_system_file is None or not config.rollout.sim_system_file.is_file()):
        problems.append("rollout.sim_system_file is missing")
    return problems


def _cmd_export(args: argparse.Namespace) -> int:
    from trajevo.export import run_export

    summary = run_export(_config(args), args.iter)
    _emit(summary)
    return EXIT_OK


def _cmd_audit(args: argparse.Namespace) -> int:
    from trajevo import audit

    config = _config(args)
    if args.action == "lock":
        result = audit.lock_anchors(config)
        _emit(result)
        return EXIT_OK if result["ok"] else EXIT_GATE
    if args.iter is None:
        raise ConfigError("audit check needs --iter")
    result = audit.audit(config, args.iter)
    _emit({"ok": result["passed"], **result})
    return EXIT_OK if result["passed"] else EXIT_GATE


def _cmd_layout(args: argparse.Namespace) -> int:
    from trajevo.storage import RunLayout

    _emit(RunLayout(_config(args).require_run_root(), args.iter).describe())
    return EXIT_OK


# --- parser ------------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="trajevo")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    def with_config(p: argparse.ArgumentParser) -> argparse.ArgumentParser:
        p.add_argument("--config", required=True)
        return p

    gateway = with_config(sub.add_parser("gateway", help="logging gateway with key registry"))
    gateway.add_argument("--side", choices=["local", "generation"], default="local",
                         help="generation: serve only the harness endpoints")
    gateway.set_defaults(func=_cmd_gateway)

    spawn = sub.add_parser("spawn", help="isolated claude-code sessions")
    spawn_sub = spawn.add_subparsers(dest="action", required=True)
    teacher = with_config(spawn_sub.add_parser("teacher", help="one teacher attempt"))
    teacher.add_argument("--role", required=True)
    teacher.add_argument("--dest", required=True, help="where declared outputs are copied")
    teacher.add_argument("--prompt-file", required=True)
    teacher.add_argument("--input", action="append", help="NAME=PATH copied into the scratch dir")
    teacher.add_argument("--output", action="append", help="required output (file or dir)")
    teacher.add_argument("--optional-output", action="append")
    teacher.add_argument("--check", action="append", help="KIND:PATH[@RUBRIC], e.g. rubric:rubric_1.json")
    teacher.add_argument("--hint", help="short label for keys and logs (e.g. the task id)")
    teacher.add_argument("--iter", type=int)
    opener = with_config(spawn_sub.add_parser("open", help="open a rollout session handle"))
    turn = with_config(spawn_sub.add_parser("turn", help="run one turn of an open session"))
    closer = with_config(spawn_sub.add_parser("close", help="drain, copy the workspace back, clean up"))
    single = with_config(spawn_sub.add_parser("rollout", help="open + first turn + close"))
    for p in (opener, single):
        p.add_argument("--harness", required=True)
        p.add_argument("--task", required=True, help="unpacked task dir (instruction.md + workspace/)")
        p.add_argument("--out", required=True, help="rollout dir (the session handle)")
    for p in (turn, closer):
        p.add_argument("--handle", required=True)
    turn.add_argument("--prompt-file", help="the user's message (turns after the first only)")
    turn.add_argument("--result-out", help="write the student's reply here (exact text, for sim next)")
    spawn.set_defaults(func=_cmd_spawn)

    sim = sub.add_parser("sim", help="simulated user (local side)")
    sim_sub = sim.add_subparsers(dest="action", required=True)
    init = sim_sub.add_parser("init")
    init.add_argument("--dialogue", required=True)
    init.add_argument("--instruction", required=True)
    nxt = with_config(sim_sub.add_parser("next"))
    nxt.add_argument("--dialogue", required=True)
    nxt.add_argument("--user-sim", required=True)
    nxt.add_argument("--log", required=True, help="local sim log, e.g. <rollout>/sim.jsonl")
    nxt.add_argument("--assistant-file", required=True, help="the student's reply (spawn turn --result-out)")
    nxt.add_argument("--turn", type=int, required=True, help="the student turn it answers (n in spawn turn's output)")
    nxt.add_argument("--message-out", help="write the user's next message here (exact text, for spawn turn)")
    sim.set_defaults(func=_cmd_sim)

    bundle = sub.add_parser("bundle", help="whitelisted transfer between local and generation side")
    bundle_sub = bundle.add_subparsers(dest="action", required=True)
    pt = with_config(bundle_sub.add_parser("pack-task"))
    pt.add_argument("--task", required=True)
    pt.add_argument("--out", required=True)
    pr = bundle_sub.add_parser("pack-result", help="pack and delete the generation-side rollout dir")
    pr.add_argument("--config", help="optional: take harness_files from this config")
    pr.add_argument("--rollout", required=True)
    pr.add_argument("--out", required=True)
    pr.add_argument("--keep", action="store_true", help="debugging only: keep the rollout dir")
    up = bundle_sub.add_parser("unpack")
    up.add_argument("--bundle", required=True)
    up.add_argument("--dest", required=True)
    up.add_argument("--kind", required=True, choices=["task", "result"])
    bundle.set_defaults(func=_cmd_bundle)

    trace = with_config(sub.add_parser("trace", help="segment, check and classify rollouts"))
    trace.add_argument("rollouts", nargs="+")
    trace.add_argument("--stats", action="store_true", help="aggregate statistics only (writes nothing)")
    trace.set_defaults(func=_cmd_trace)

    leakage = with_config(sub.add_parser("leakage", help="check tasks (or a corpus) against the benchmark texts"))
    leakage.add_argument("tasks", nargs="*")
    leakage.add_argument("--corpus", help="screen collected material file by file instead of tasks")
    leakage.set_defaults(func=_cmd_leakage)

    check = sub.add_parser("check", help="schema gates")
    check.add_argument("kind", choices=["directions", "rubric", "validation", "grade", "skill", "task", "blueprint",
                                        "outcome", "selection", "config"])
    check.add_argument("path", nargs="?")
    check.add_argument("--rubric")
    check.add_argument("--grades", nargs="*", default=[])
    check.add_argument("--write", help="outcome: write outcome.json here")
    check.add_argument("--config")
    check.add_argument("--iter", type=int)
    check.add_argument("--side", choices=["local", "generation"], default="local",
                       help="config: which side's requirements to check")
    check.set_defaults(func=_cmd_check)

    export = with_config(sub.add_parser("export", help="SFT/pairs behind the evidence gate"))
    export.add_argument("--iter", type=int, required=True)
    export.set_defaults(func=_cmd_export)

    audit = sub.add_parser("audit", help="check the judge against the locked anchor set")
    audit_sub = audit.add_subparsers(dest="action", required=True)
    with_config(audit_sub.add_parser("lock", help="freeze the hand-graded anchor set"))
    checker = with_config(audit_sub.add_parser("check", help="agreement of this iteration's judges"))
    checker.add_argument("--iter", type=int)
    audit.set_defaults(func=_cmd_audit)

    layout = with_config(sub.add_parser("layout", help="directory conventions of an iteration"))
    layout.add_argument("--iter", type=int, required=True)
    layout.set_defaults(func=_cmd_layout)

    return parser


def _validate_check_args(args: argparse.Namespace) -> None:
    if args.command != "check":
        return
    needs_path = {"directions", "rubric", "validation", "grade", "skill", "task", "blueprint"}
    if args.kind in needs_path and not args.path:
        raise ConfigError(f"check {args.kind} needs a path")
    if args.kind in ("grade", "outcome") and not args.rubric:
        raise ConfigError(f"check {args.kind} needs --rubric")
    if args.kind in ("outcome", "selection", "config") and not args.config:
        raise ConfigError(f"check {args.kind} needs --config")
    if args.kind == "selection" and args.iter is None:
        raise ConfigError("check selection needs --iter")


def _utf8_streams() -> None:
    """Every command prints UTF-8 JSON, whatever the console's code page (GBK on Chinese
    Windows would otherwise crash on the first non-ASCII character)."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")


def _unwind_on_termination() -> None:
    """SIGTERM / SIGHUP (e.g. the operator's shell going away) unwind like Ctrl-C, so running
    sessions are killed and keys unregistered instead of being orphaned. (A SIGKILL cannot be
    caught: on Windows the kill-on-close Job Object still ends the tree.)"""

    def handler(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt

    for name in ("SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)
        if sig is not None:
            signal.signal(sig, handler)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    if argv is None:  # a real process, not a test calling main()
        _utf8_streams()
        _unwind_on_termination()
    try:
        _validate_check_args(args)
        return args.func(args)
    except KeyboardInterrupt:
        raise
    except Exception as exc:  # noqa: BLE001 - every failure must exit 2, never look like a gate verdict
        logging.getLogger("trajevo").debug("command failed", exc_info=True)
        _emit({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
