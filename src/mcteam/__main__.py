"""CLI entry point for `python -m mcteam`."""

import argparse
import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path

from mcteam.config import read_env
from mcteam.launcher import DEFAULT_MINUTES, run_team
from mcteam.live_view import latest_run_log, tail_run_log
from mcteam.world import prepare_world


def main(argv: Sequence[str] | None = None) -> int:
    """Parse CLI arguments and dispatch subcommands."""
    parser = argparse.ArgumentParser(prog="mcteam")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("prepare-world", help="Download server, generate world archive, and clone mine-ai-mcp")

    run_p = sub.add_parser("run", help="Run the Minecraft agent team (or offline dry run)")
    run_p.add_argument("--minutes", type=float, default=DEFAULT_MINUTES, help="Time-box in minutes (default: 30)")
    run_p.add_argument("--sim", choices=("on", "off"), default="off", help="Enable or disable SIM between-run loop (default: off)")
    run_p.add_argument("--players", help="Comma-separated roles to run, e.g. Portal-Nether,Miner-Smith (default: all three)")
    run_p.add_argument("--dry-run", action="store_true", help="Run all 6 agents offline against fakes")

    watch_p = sub.add_parser("watch", help="Tail a run.jsonl file in colourised live view")
    watch_p.add_argument("path", nargs="?", help="Path to run.jsonl (default: latest under runs/)")
    watch_p.add_argument("--no-color", action="store_true", help="Disable ANSI colours")

    args = parser.parse_args(argv)
    if args.command == "prepare-world":
        archive = prepare_world(root=Path("."), env=read_env())
        print(f"World prepared: {archive}")
        return 0
    if args.command == "run":
        result = asyncio.run(
            run_team(
                root=Path("."),
                minutes=args.minutes,
                sim_enabled=(args.sim == "on"),
                dry_run=args.dry_run,
                players=[p.strip() for p in args.players.split(",")] if args.players else None,
            )
        )
        ladder_max = result.summary.get("ladder", {}).get("max", 0)
        print(
            f"Run finished: end_reason={result.end_reason} "
            f"duration={result.summary.get('duration_s', 0)}s "
            f"ladder={ladder_max} log={result.log_path}"
        )
        return 0
    if args.command == "watch":
        target = Path(args.path) if args.path else latest_run_log()
        use_color = not args.no_color and sys.stdout.isatty()
        tail_run_log(target, color=use_color)
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
