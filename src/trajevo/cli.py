"""Command line entry point: ``trajevo run|status|gateway|segments``."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path

from trajevo.config import load_config
from trajevo.loop import STAGES, run_iteration
from trajevo.storage import RunLayout


async def _run_cancellable(coro):
    """SIGTERM cancels the run, so cleanup (killing CLIs, removing scratch dirs) still happens."""
    task = asyncio.ensure_future(coro)
    if sys.platform != "win32":
        import signal

        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    return await task


def _cmd_run(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    only = args.stages.split(",") if args.stages else None
    summary = asyncio.run(_run_cancellable(run_iteration(config, args.iter, only=only, force=args.force)))
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if "incomplete" in summary:
        print(f"stage {summary['incomplete']!r} is incomplete; fix the cause and re-run", file=sys.stderr)
        return 1
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    layout = RunLayout(config.run_root, args.iter)
    for stage in STAGES:
        summary = layout.stage_summary(stage)
        mark = "done" if summary is not None else "pending"
        print(f"{stage:<9} {mark:<8} {json.dumps(summary, ensure_ascii=False) if summary else ''}")
    return 0


def _cmd_gateway(args: argparse.Namespace) -> int:
    """Standalone gateway for Phase 0: every rollout id logs to <log-dir>/<id>.jsonl."""
    from trajevo.gateway import Gateway, directory_resolver

    config = load_config(args.config)
    log_dir = Path(args.log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)

    async def serve() -> None:
        gateway = Gateway(config.endpoints, directory_resolver(log_dir), config.gateway.read_timeout_s)
        await gateway.start(config.gateway.host, config.gateway.port)
        print(f"gateway on {config.gateway.url}/r/<endpoint>/<rollout_id>/... -> logs in {log_dir}")
        try:
            await asyncio.Event().wait()
        finally:
            await gateway.stop()

    try:
        asyncio.run(serve())
    except KeyboardInterrupt:
        pass
    return 0


def _cmd_segments(args: argparse.Namespace) -> int:
    """Inspect a gateway log: how calls were split into segments (Phase 0 calibration)."""
    from trajevo.config import TrajectoryConfig
    from trajevo.trajectory import build_segments, render_transcript, rollout_issues, summarize

    markers = load_config(args.config).trajectory.compaction_markers if args.config else TrajectoryConfig().compaction_markers
    segments = build_segments(Path(args.log), markers)
    for s in segments:
        issues = f" issues={list(s.issues)}" if s.issues else ""
        print(f"#{s.index} {s.kind:<12} compacted={s.compacted} calls={s.n_calls} seq={s.first_seq}..{s.last_seq} msgs={len(s.messages)}{issues}")
    print(json.dumps(summarize(segments)))
    print(json.dumps({"rollout_issues": rollout_issues(segments)}))
    if args.transcript:
        Path(args.transcript).write_text(render_transcript(segments), encoding="utf-8")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="trajevo")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="run (the remaining stages of) one iteration")
    run.add_argument("--config", required=True)
    run.add_argument("--iter", type=int, required=True)
    run.add_argument("--stages", help=f"comma-separated subset of {','.join(STAGES)}")
    run.add_argument("--force", action="store_true",
                     help="re-run the selected stages and invalidate all later stages "
                          "(finished items are reused; delete them to recompute)")
    run.set_defaults(func=_cmd_run)

    status = sub.add_parser("status", help="show stage markers of an iteration")
    status.add_argument("--config", required=True)
    status.add_argument("--iter", type=int, required=True)
    status.set_defaults(func=_cmd_status)

    gateway = sub.add_parser("gateway", help="standalone logging gateway (Phase 0)")
    gateway.add_argument("--config", required=True)
    gateway.add_argument("--log-dir", required=True)
    gateway.set_defaults(func=_cmd_gateway)

    segments = sub.add_parser("segments", help="split a gateway log into segments")
    segments.add_argument("--log", required=True)
    segments.add_argument("--config")
    segments.add_argument("--transcript", help="also write the judge transcript here")
    segments.set_defaults(func=_cmd_segments)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
