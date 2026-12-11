"""CLI entry point for `python -m mcteam`."""

import argparse
from collections.abc import Sequence
from pathlib import Path

from mcteam.config import read_env
from mcteam.world import prepare_world


def main(argv: Sequence[str] | None = None) -> int:
    """Parse CLI arguments and dispatch subcommands."""
    parser = argparse.ArgumentParser(prog="mcteam")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("prepare-world", help="Download server, generate world archive, and clone mine-ai-mcp")

    args = parser.parse_args(argv)
    if args.command == "prepare-world":
        archive = prepare_world(root=Path("."), env=read_env())
        print(f"World prepared: {archive}")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
