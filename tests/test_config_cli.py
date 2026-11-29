"""The config reaches the CLI: fail-fast errors, --config, me.name and the actor."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests.helpers import clean_env, run_cli, validate_against
from ticket_queue import cli, identity
from ticket_queue.cli import Context, Outcome, main


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)
    path.parent.chmod(0o700)
    return path


def test_invalid_config_exits_2_with_reason_and_key(tmp_path: Path) -> None:
    write(tmp_path / "config" / "ticket-queue" / "config.yaml", "claim: {ttl: forever}\n")
    result = run_cli(["--json", "list"], tmp_path)
    assert result.returncode == 2
    body = json.loads(result.stdout or result.stderr)
    validate_against("cli/error.json", body)
    assert body["error"]["code"] == "invalid_argument"
    assert body["error"]["reason"] == "invalid_config"
    assert "claim.ttl" in body["error"]["message"]
    assert "forever" not in body["error"]["message"]
    assert body["error"]["details"]["key"] == "claim.ttl"


def test_invalid_config_in_text_mode(tmp_path: Path) -> None:
    write(tmp_path / "config" / "ticket-queue" / "config.yaml", "surprise: 1\n")
    result = run_cli(["list"], tmp_path)
    assert result.returncode == 2
    assert "surprise" in result.stderr


def test_config_flag_selects_the_file(tmp_path: Path) -> None:
    path = write(tmp_path / "mine" / "c.yaml", "oops: 1\n")
    result = run_cli(["--json", "--config", str(path), "list"], tmp_path)
    assert result.returncode == 2
    assert "oops" in json.loads(result.stdout or result.stderr)["error"]["message"]


def test_config_flag_after_the_command(tmp_path: Path) -> None:
    path = write(tmp_path / "mine" / "c.yaml", "oops: 1\n")
    assert run_cli(["list", "--config", str(path)], tmp_path).returncode == 2


def test_missing_explicit_config_is_invalid_config(tmp_path: Path) -> None:
    result = run_cli(["--json", "--config", str(tmp_path / "none.yaml"), "list"], tmp_path)
    assert result.returncode == 2
    assert json.loads(result.stdout or result.stderr)["error"]["reason"] == "invalid_config"


def test_unsafe_config_reason(tmp_path: Path) -> None:
    path = write(tmp_path / "mine" / "c.yaml", "")
    path.chmod(0o666)
    result = run_cli(["--json", "--config", str(path), "list"], tmp_path)
    assert result.returncode == 2
    assert json.loads(result.stdout or result.stderr)["error"]["reason"] == "unsafe_path"


def test_environment_variable_error_reaches_the_cli(tmp_path: Path) -> None:
    env = clean_env(tmp_path) | {"TICKET_QUEUE_CLAIM__SCAN_LIMIT": "500"}
    result = subprocess.run(
        [sys.executable, "-m", "ticket_queue", "--json", "list"],
        capture_output=True,
        text=True,
        env=env,
        stdin=subprocess.DEVNULL,
        timeout=60,
        check=False,
    )
    assert result.returncode == 2
    message = json.loads(result.stdout or result.stderr)["error"]["message"]
    assert "claim.scan_limit" in message and "TICKET_QUEUE_CLAIM__SCAN_LIMIT" in message


def test_valid_config_reaches_the_handler_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write(tmp_path / "c" / "c.yaml", "claim: {ttl: 5h}\nme: {name: dana}\n")
    seen: list[Context] = []
    monkeypatch.setitem(cli.HANDLERS, "list", lambda ctx: (seen.append(ctx), Outcome())[1])
    assert main(["--config", str(path), "list"]) == 0
    assert seen[0].cfg.claim.ttl == "5h"
    assert seen[0].config == str(path)


def test_actor_uses_the_configured_me_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = write(tmp_path / "c" / "c.yaml", "me: {name: dana}\n")
    seen: list[Context] = []
    monkeypatch.setitem(cli.HANDLERS, "list", lambda ctx: (seen.append(ctx), Outcome())[1])
    monkeypatch.setattr(identity, "stdin_is_tty", lambda: True)
    assert main(["--config", str(path), "list"]) == 0
    assert (seen[0].actor, seen[0].actor_source) == ("human:dana", "default")


def test_actor_falls_back_to_the_os_user_without_me_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write(tmp_path / "c" / "c.yaml", "")
    seen: list[Context] = []
    monkeypatch.setitem(cli.HANDLERS, "list", lambda ctx: (seen.append(ctx), Outcome())[1])
    monkeypatch.setattr(identity, "stdin_is_tty", lambda: True)
    monkeypatch.setattr(identity, "os_me_name", lambda: "osuser")
    assert main(["--config", str(path), "list"]) == 0
    assert seen[0].actor == "human:osuser"


def test_actor_flag_still_wins_over_me_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write(tmp_path / "c" / "c.yaml", "me: {name: dana}\n")
    seen: list[Context] = []
    monkeypatch.setitem(cli.HANDLERS, "list", lambda ctx: (seen.append(ctx), Outcome())[1])
    assert main(["--config", str(path), "--actor", "auto:bot", "list"]) == 0
    assert (seen[0].actor, seen[0].actor_source) == ("auto:bot", "flag")


def test_tests_never_read_the_real_home(_isolated_home: Path) -> None:
    import os

    assert os.environ["HOME"] == str(_isolated_home)
    assert os.environ["XDG_CONFIG_HOME"].startswith(str(_isolated_home))
    assert not [n for n in os.environ if n.startswith("TICKET_QUEUE_")]


def test_hostile_tagged_scalar_is_invalid_config_even_with_verbose(tmp_path: Path) -> None:
    write(tmp_path / "config" / "ticket-queue" / "config.yaml", "claim: {ttl: !!bool TopSecret}\n")
    result = run_cli(["--json", "--verbose", "list"], tmp_path)
    assert result.returncode == 2
    assert json.loads(result.stdout or result.stderr)["error"]["reason"] == "invalid_config"
    assert "topsecret" not in (result.stdout + result.stderr).lower()
