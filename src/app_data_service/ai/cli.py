"""Explicit administrative setup for the shared checkpoint database."""

import os

import psycopg

from .checkpoint import setup_checkpoint_database


def setup_checkpoint(args, _urls):
    dsn = os.environ.get("APP_DATA_AI_CHECKPOINT_MIGRATION_DSN") or os.environ.get(
        "APP_DATA_BOARD_AGENT_CHECKPOINT_MIGRATION_DSN"
    )
    if not dsn:
        raise ValueError("APP_DATA_AI_CHECKPOINT_MIGRATION_DSN is required")
    try:
        setup_checkpoint_database(dsn, args.runtime_role)
    except psycopg.Error as error:
        raise ValueError(
            f"Agent checkpoint setup failed (SQLSTATE {error.sqlstate or 'unknown'})"
        ) from None
    return {"checkpoint": "postgres", "initialized": True}


def register_commands(commands):
    command = commands.add_parser(
        "init-ai-checkpoint", help="Initialize shared assistant checkpoints"
    )
    command.add_argument("--runtime-role", required=True)
    command.set_defaults(needs_database=False, handler=setup_checkpoint)
