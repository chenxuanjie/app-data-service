import argparse

from app_data_service.ai import cli as ai_cli
from app_data_service.modules.board_game_agent.cli import register_commands as board_commands


def test_new_and_legacy_admin_commands_share_the_checkpoint_initializer(monkeypatch):
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers()
    ai_cli.register_commands(commands)
    board_commands(commands)
    seen = []
    monkeypatch.setattr(
        ai_cli, "setup_checkpoint_database", lambda dsn, role: seen.append((dsn, role))
    )
    monkeypatch.delenv("APP_DATA_AI_CHECKPOINT_MIGRATION_DSN", raising=False)
    monkeypatch.setenv("APP_DATA_BOARD_AGENT_CHECKPOINT_MIGRATION_DSN", "legacy-migration-fixture")
    old = parser.parse_args(["board-init-agent-checkpoint", "--runtime-role", "app_runtime"])
    assert old.handler(old, None)["initialized"]
    monkeypatch.setenv("APP_DATA_AI_CHECKPOINT_MIGRATION_DSN", "shared-migration-fixture")
    new = parser.parse_args(["init-ai-checkpoint", "--runtime-role", "app_runtime"])
    assert new.handler(new, None)["initialized"]
    assert seen == [
        ("legacy-migration-fixture", "app_runtime"),
        ("shared-migration-fixture", "app_runtime"),
    ]
