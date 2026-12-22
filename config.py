"""Configuration loader for the Discord Moderation Bot.

Loads environment variables from .env via python-dotenv.
"""

from __future__ import annotations

import os
from pathlib import Path
from dotenv import load_dotenv

# Load .env if present
env_path = Path(".env")
if env_path.exists():
    load_dotenv(dotenv_path=env_path)

DISCORD_TOKEN: str = os.environ.get("DISCORD_TOKEN", "")
TYPESAFE_API_KEY: str = os.environ.get("TYPESAFE_API_KEY", "")
GEMINI_API_KEY: str = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL: str = os.environ.get("GEMINI_MODEL", "gemini-decision-2")

# Existing installs that only have a TypeSafe key keep using Jev.
AI_PROVIDER: str = os.environ.get("AI_PROVIDER", "").lower() or (
    "jev" if TYPESAFE_API_KEY and not GEMINI_API_KEY else "gemini"
)
if AI_PROVIDER not in ("gemini", "jev"):
    raise ValueError("AI_PROVIDER must be 'gemini' or 'jev'")

# Free-tier limits for gemini-decision-2 (per Google project). Raise them on a paid tier.
GEMINI_RPM: int = int(os.environ.get("GEMINI_RPM", "200"))
GEMINI_TPM: int = int(os.environ.get("GEMINI_TPM", "50000"))
GEMINI_RPD: int = int(os.environ.get("GEMINI_RPD", "10000"))
MAX_BATCH_SIZE: int = int(os.environ.get("MAX_BATCH_SIZE", "25"))

# For testing: apply every rule to staff and administrators too.
MODERATE_STAFF: bool = os.environ.get("MODERATE_STAFF", "").strip().lower() in ("1", "true", "yes")

DATABASE_PATH: str = os.environ.get("DATABASE_PATH", "bot_data.db")
COMMAND_PREFIX: str = os.environ.get("COMMAND_PREFIX", "!")
CONTAINER_FOOTER: str = os.environ.get("CONTAINER_FOOTER", "Built by [@brainstormity](https://x.com/brainstormity)")
