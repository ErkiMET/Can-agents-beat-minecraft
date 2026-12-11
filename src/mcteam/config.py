"""Settings from the git-ignored `.env` (task 2.5). Values are never printed."""

import os
from pathlib import Path

from dotenv import dotenv_values

REQUIRED = ("LEHMUS_API_KEY", "LEHMUS_BASE_URL", "MODEL")


def read_env(path: Path = Path(".env")) -> dict[str, str]:
    """Return `.env` merged under the process environment."""
    return {k: v for k, v in dotenv_values(path).items() if v is not None} | dict(os.environ)


def load_env(path: Path = Path(".env")) -> dict[str, str]:
    """Return `.env` merged under the process environment; stop if a required key is missing."""
    env = read_env(path)
    missing = [k for k in REQUIRED if not env.get(k)]
    if missing:
        raise SystemExit(f"missing in {path}: {', '.join(missing)}")
    return env
