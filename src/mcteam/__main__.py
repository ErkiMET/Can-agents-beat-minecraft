"""CLI entry point for `python -m mcteam`."""

import argparse
import os
from collections.abc import Sequence
from pathlib import Path

from dotenv import dotenv_values

from mcteam.world import prepare_world


def _read_env(path: Path = Path(".env")) -> dict[str, str]:
    return {k: v for k, v in dotenv_values(path).items() if v is not None} | dict(os.environ)


def main(argv: Sequence[str] | None = None) -> int:
    """Parse CLI arguments and dispatch subcommands."""
    parser = argparse.ArgumentParser(prog="mcteam")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("prepare-world", help="Download server, generate world archive, and clone mine-ai-mcp")

    args = parser.parse_args(argv)
    if args.command == "prepare-world":
        archive = prepare_world(root=Path("."), env=_read_env())
        print(f"World prepared: {archive}")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
