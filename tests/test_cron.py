"""cron install and cron uninstall (issue #31).

Every test runs against ``tests/fakebin/crontab`` (a file in a temp directory). The autouse process
guard refuses the real ``crontab`` by name and by absolute path; the tests at the end prove it.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests import procguard
from tests.fakecrontab import FakeCrontab, executable_stub, private_dir
from tests.helpers import validate_against
from ticket_queue import cron, gateway, grammars
from ticket_queue.cli import main

START = re.compile(r"^# ticket-queue managed v[0-9]+ every=\S+$")  # what awkit matches
END = "# ticket-queue managed end"


class Env:
    """The test world: tool stubs, a fake crontab, safe system directories and the state dir."""

    def __init__(self, tmp: Path, fake: FakeCrontab, home: Path) -> None:
        self.fake = fake
        self.tq = executable_stub(fake.path, "ticket-queue")
        executable_stub(fake.path, "ticketctl")
        executable_stub(fake.path, "claude-session")
        self.sysdirs = tuple(
            str(private_dir(tmp / "sys" / n)) for n in ("usr-local-bin", "usr-bin", "bin")
        )
        self.state = home / "state" / "ticket-queue"

    @property
    def path_value(self) -> str:
        return ":".join([str(self.fake.path), *self.sysdirs])

    def block(self, interval: str = "15m", env_file: str | None = None) -> list[str]:
        return cron.build_block(interval, str(self.tq), self.path_value.split(":"), env_file)

    def text(self, interval: str = "15m", env_file: str | None = None) -> str:
        return "".join(line + "\n" for line in self.block(interval, env_file))


@pytest.fixture
def env(
    tmp_path: Path,
    fake_crontab: FakeCrontab,
    monkeypatch: pytest.MonkeyPatch,
    _isolated_home: Path,
) -> Env:
    e = Env(tmp_path, fake_crontab, _isolated_home)
    monkeypatch.setattr(cron, "SYSTEM_DIRS", e.sysdirs)
    monkeypatch.setattr(cron, "_private_group", lambda gid: False)  # per-test opt in
    return e


def run(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any], str]:
    code = main([*argv, "--json"])
    out = capsys.readouterr()
    return code, (json.loads(out.out) if out.out.strip() else {}), out.err


def install(capsys: pytest.CaptureFixture[str], *extra: str) -> tuple[int, dict[str, Any], str]:
    return run(["cron", "install", *extra], capsys)


def uninstall(capsys: pytest.CaptureFixture[str], *extra: str) -> tuple[int, dict[str, Any], str]:
    return run(["cron", "uninstall", *extra], capsys)


def error(body: dict[str, Any]) -> tuple[str, str | None]:
    return body["error"]["code"], body["error"]["reason"]


# --- the block ---------------------------------------------------------------------------------


def test_schedule_table() -> None:
    expected = {"1m": "*/1 * * * *", "2m": "*/2 * * * *", "15m": "*/15 * * * *"}
    expected |= {"30m": "*/30 * * * *", "1h": "0 */1 * * *", "2h": "0 */2 * * *"}
    expected |= {"12h": "0 */12 * * *", "24h": "0 0 * * *"}
    for interval, line in expected.items():
        assert cron.schedule(interval) == line
    assert {cron.schedule(i) for i in grammars.CRON_INTERVALS} >= set(expected.values())
    assert len({cron.schedule(i) for i in grammars.CRON_INTERVALS}) == len(grammars.CRON_INTERVALS)


def test_block_format_without_env_file() -> None:
    dirs = ["/home/u/.local/bin", "/usr/local/bin", "/usr/bin", "/bin"]
    assert cron.build_block("30m", "/home/u/.local/bin/ticket-queue", dirs, None) == [
        "# ticket-queue managed v1 every=30m",
        "PATH=/home/u/.local/bin:/usr/local/bin:/usr/bin:/bin",
        "*/30 * * * * '/home/u/.local/bin/ticket-queue' refresh --quiet",
        "17 3 * * * '/home/u/.local/bin/ticket-queue' prune --quiet",
        "# ticket-queue managed end",
    ]


def test_block_format_with_env_file_guards_both_lines() -> None:
    dirs = ["/opt", "/usr/local/bin", "/usr/bin", "/bin"]
    lines = cron.build_block("1h", "/opt/tq", dirs, "/h/e")
    guard = (
        "[ -O '/h/e' ] && [ ! -L '/h/e' ] || "
        "{ echo 'ticket-queue: env file guard failed' >&2; exit 1; }; . '/h/e'; "
    )
    assert lines[2] == f"0 */1 * * * {guard}'/opt/tq' refresh --quiet"
    assert lines[3] == f"17 3 * * * {guard}'/opt/tq' prune --quiet"


def test_the_guard_is_loud_and_the_line_parses(tmp_path: Path) -> None:
    """Run the guard through a real shell on a hostile-looking but allowed path."""
    env_file = tmp_path / "env"
    env_file.write_text("export X=1\n")
    env_file.chmod(0o600)
    tq = tmp_path / "tq"
    tq.write_text("#!/bin/sh\necho ran\n")
    tq.chmod(0o755)
    line = cron.build_block("1h", str(tq), [str(tmp_path)], str(env_file))[2]
    command = line.split(" ", 5)[5]
    ok = subprocess.run(["sh", "-c", command], capture_output=True, text=True, check=False)
    assert (ok.returncode, ok.stdout) == (0, "ran\n")
    env_file.chmod(0o600)
    link = tmp_path / "link"
    link.symlink_to(env_file)
    bad = cron.build_block("1h", str(tq), [str(tmp_path)], str(link))[2].split(" ", 5)[5]
    failed = subprocess.run(["sh", "-c", bad], capture_output=True, text=True, check=False)
    assert failed.returncode == 1
    assert "env file guard failed" in failed.stderr and failed.stdout == ""


@pytest.mark.parametrize("body", ["false\n", "[ -z x ] && true\n", "export X=1\n"])
def test_a_failing_last_command_in_the_env_file_does_not_stop_the_run(
    body: str, tmp_path: Path
) -> None:
    env_file = tmp_path / "env"
    env_file.write_text(body)
    env_file.chmod(0o600)
    tq = tmp_path / "tq"
    tq.write_text("#!/bin/sh\necho ran\n")
    tq.chmod(0o755)
    for index in (2, 3):
        line = cron.build_block("1h", str(tq), [str(tmp_path)], str(env_file))[index]
        command = line.split(" ", 5)[5]
        done = subprocess.run(["sh", "-c", command], capture_output=True, text=True, check=False)
        assert (done.returncode, done.stdout, done.stderr) == (0, "ran\n", "")


# --- install -----------------------------------------------------------------------------------


def test_install_into_no_crontab(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    code, body, _ = install(capsys)
    assert code == 0
    validate_against("cli/cron-install.json", body)
    assert body == {
        "installed": True,
        "changed": True,
        "interval": "15m",
        "block": env.block(),
        "dry_run": False,
    }
    assert env.fake.get() == env.text().encode()
    lines = env.block()
    assert START.fullmatch(lines[0]) and lines[-1] == END
    assert lines[1] == f"PATH={env.fake.path}:" + ":".join(env.sysdirs)
    assert lines[2] == f"*/15 * * * * '{env.tq}' refresh --quiet"


def test_install_runs_crontab_with_lc_all_c(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    install(capsys)
    assert {c["lc_all"] for c in env.fake.calls()} == {"C"}
    assert [c["argv"] for c in env.fake.calls()] == [["-l"], ["-l"], ["-l"], ["-"]]


def test_install_keeps_the_previous_text_and_a_private_state_dir(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fake.set(b"MAILTO=a\n0 * * * * x\n")
    assert install(capsys)[0] == 0
    previous = env.state / "crontab.previous"
    assert previous.read_bytes() == b"MAILTO=a\n0 * * * * x\n"
    assert previous.stat().st_mode & 0o777 == 0o600
    assert (env.state / "cron.lock").stat().st_mode & 0o777 == 0o600
    assert env.state.stat().st_mode & 0o777 == 0o700


def test_install_is_idempotent_and_does_not_write_again(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    install(capsys)
    before = env.fake.get()
    code, body, _ = install(capsys)
    assert code == 0 and body["changed"] is False and body["installed"] is True
    assert env.fake.get() == before
    assert len(env.fake.writes()) == 1


def test_reinstall_with_a_new_interval_replaces_the_block(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    install(capsys, "--interval", "15m")
    code, body, _ = install(capsys, "--interval", "2h")
    assert code == 0 and body["changed"] is True and body["interval"] == "2h"
    assert env.fake.get() == env.text("2h").encode()


OTHERS: list[bytes] = [
    b"",
    b"MAILTO=me\n0 5 * * * /bin/true\n",
    b"# only a comment\n\n\n",
    b"0 5 * * * /bin/true",  # no trailing newline
    b"0 5 * * * /bin/true\r\n# crlf\r\n",
    b"0 5 * * * /bin/echo \xff\xfe\x80 \xc3\x28\n",  # not UTF-8
    b"  # ticket-queue managed end\n# Ticket-Queue managed v1 every=1m\n",  # lookalikes
    b"\t\n \n",
]


# A block cannot follow an unterminated line, so such a "before" is not a combination.
PAIRS = [(b, a) for b in OTHERS if not b or b.endswith(b"\n") for a in OTHERS]


@pytest.mark.parametrize(("before", "after"), PAIRS)
def test_install_preserves_every_other_byte(
    before: bytes, after: bytes, env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    block = env.text("30m").encode()
    env.fake.set(before + block + after)
    code, body, _ = install(capsys, "--interval", "10m")
    assert code == 0 and body["changed"] is True
    assert env.fake.get() == before + env.text("10m").encode() + after


@pytest.mark.parametrize("original", OTHERS[1:])
def test_install_appends_after_existing_lines(
    original: bytes, env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fake.set(original)
    assert install(capsys)[0] == 0
    fixed = original if original.endswith(b"\n") else original + b"\n"
    assert env.fake.get() == fixed + env.text().encode()


def test_install_replaces_a_block_without_a_trailing_newline_in_place(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fake.set(b"a\n" + env.text("30m").encode().rstrip(b"\n"))
    install(capsys, "--interval", "10m")
    assert env.fake.get() == b"a\n" + env.text("10m").encode().rstrip(b"\n")


def test_install_recognizes_a_crlf_block(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    lines = env.block("30m")
    crlf = "".join(x + "\r\n" for x in lines).encode()
    env.fake.set(b"x\n" + crlf + b"y\n")
    assert install(capsys, "--interval", "30m")[1]["changed"] is True  # rewritten, not duplicated
    assert env.fake.get() == b"x\n" + env.text("30m").encode() + b"y\n"


@pytest.mark.parametrize("blanks", [" ", "\t", " \t \r"])
def test_a_marker_with_trailing_blanks_is_foreign_text(
    blanks: str, env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    lines = env.block("30m")
    lines[0] += blanks
    content = b"x\n" + "".join(x + "\n" for x in lines).encode()
    env.fake.set(content)
    code, body, _ = install(capsys, "--interval", "30m")
    assert code == 12 and error(body)[1] == "unsafe_block"  # an end line without a start line
    assert env.fake.get() == content


def test_an_end_line_with_trailing_blanks_does_not_end_the_block(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    lines = env.block("30m")
    lines[-1] += " "
    tail = (lines[-1] + "\n").encode()
    env.fake.set(b"x\n" + "".join(x + "\n" for x in lines[:-1]).encode() + tail)
    assert uninstall(capsys)[1]["removed"] is True
    assert env.fake.get() == b"x\n" + tail


def test_install_replaces_an_unterminated_block_it_wrote(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    lines = env.block("30m")[:-1]
    env.fake.set(b"x\n" + "".join(x + "\n" for x in lines).encode() + b"mine\n")
    assert install(capsys)[0] == 0
    assert env.fake.get() == b"x\n" + env.text().encode() + b"mine\n"


def test_install_with_env_file(
    env: Env, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = private_dir(tmp_path / "cfg", 0o700)
    ef = directory / "env.sh"
    ef.write_text("export A=1\n")
    ef.chmod(0o600)
    cfg = directory / "config.yaml"
    cfg.write_text(f"cron:\n  env_file: {ef}\n")
    cfg.chmod(0o600)
    code, body, _ = install(capsys, "--config", str(cfg))
    assert code == 0
    assert body["block"] == env.block(env_file=str(ef))
    assert f". '{ef}'" in body["block"][2] and f". '{ef}'" in body["block"][3]


# --- dry run -----------------------------------------------------------------------------------


def test_install_dry_run_prints_the_block_and_changes_nothing(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fake.set(b"keep\n")
    code, body, _ = install(capsys, "--dry-run")
    assert code == 0
    validate_against("cli/cron-install.json", body)
    assert body["dry_run"] is True and body["changed"] is True and body["block"] == env.block()
    assert env.fake.get() == b"keep\n"
    assert env.fake.writes() == []
    assert not env.state.exists()


def test_install_dry_run_reports_unchanged_for_a_current_block(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    install(capsys)
    code, body, _ = install(capsys, "--dry-run")
    assert code == 0 and body["changed"] is False and body["block"] == env.block()


def test_install_dry_run_text_shows_the_block(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["cron", "install", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "would" in out and env.block()[2] in out and END in out


def test_uninstall_dry_run(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    env.fake.set(b"a\n" + env.text().encode())
    code, body, _ = uninstall(capsys, "--dry-run")
    assert code == 0
    validate_against("cli/cron-uninstall.json", body)
    assert body == {"removed": True, "dry_run": True}
    assert env.fake.get() == b"a\n" + env.text().encode()
    assert env.fake.writes() == []
    assert not env.state.exists()


# --- uninstall ---------------------------------------------------------------------------------


def test_uninstall_removes_only_the_block(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    before, after = b"MAILTO=x\r\n0 1 * * * a \xff\n", b"\n0 2 * * * b"
    env.fake.set(before + env.text().encode() + after)
    code, body, _ = uninstall(capsys)
    assert code == 0
    validate_against("cli/cron-uninstall.json", body)
    assert body == {"removed": True, "dry_run": False}
    assert env.fake.get() == before + after
    assert (env.state / "crontab.previous").read_bytes() == before + env.text().encode() + after


def test_install_then_uninstall_restores_the_crontab(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    original = b"MAILTO=x\n0 1 * * * a\n"
    env.fake.set(original)
    install(capsys)
    uninstall(capsys)
    assert env.fake.get() == original


def test_uninstall_of_the_only_content_removes_the_crontab(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    install(capsys)
    assert uninstall(capsys)[1]["removed"] is True
    assert env.fake.get() is None
    assert env.fake.writes()[-1]["argv"] == ["-r"]


def test_uninstall_without_a_block_is_a_successful_no_op(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fake.set(b"0 1 * * * a\n")
    code, body, _ = uninstall(capsys)
    assert (code, body["removed"]) == (0, False)
    assert env.fake.get() == b"0 1 * * * a\n" and env.fake.writes() == []


def test_uninstall_with_no_crontab_at_all(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    code, body, _ = uninstall(capsys)
    assert (code, body["removed"]) == (0, False)
    assert env.fake.writes() == []


def test_uninstall_ignores_the_interval_but_validates_it(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    install(capsys)
    assert uninstall(capsys, "--interval", "1m")[1]["removed"] is True
    code, body, _ = uninstall(capsys, "--interval", "7m")
    assert code == 2 and error(body) == ("invalid_argument", "invalid_interval")


def test_uninstall_unterminated_block_removes_header_and_own_lines_only(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    lines = env.block("30m")[:-1]
    foreign = b"0 9 * * * /usr/bin/other\n"
    env.fake.set(b"a\n" + "".join(x + "\n" for x in lines).encode() + foreign + b"b\n")
    assert uninstall(capsys)[1]["removed"] is True
    assert env.fake.get() == b"a\n" + foreign + b"b\n"


def test_unterminated_block_with_a_foreign_path_line_keeps_it(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    lines = [env.block()[0], "PATH=/evil", env.block()[2]]
    text = b"".join(x.encode() + b"\n" for x in lines)
    env.fake.set(text)
    assert uninstall(capsys)[1]["removed"] is True
    assert env.fake.get() == b"PATH=/evil\n" + env.block()[2].encode() + b"\n"


# --- hostile existing crontabs -----------------------------------------------------------------


def hostile() -> dict[str, bytes]:
    head, end = "# ticket-queue managed v1 every=15m\n", END + "\n"
    own = "*/15 * * * * '/x/ticket-queue' refresh --quiet\n"
    return {
        "duplicate blocks": (head + own + end + head + own + end).encode(),
        "two headers one end": (head + head + end).encode(),
        "orphan end": b"a\n" + end.encode(),
        "end before start": (end + head + own).encode(),
        "foreign line inside": (head + "0 0 * * * rm -rf ~\n" + end).encode(),
        "comment inside": (head + "# hi\n" + end).encode(),
        "injected marker inside": (head + END + "\n" + "0 0 * * * x\n" + end).encode(),
        "blank inside": (head + "\n" + end).encode(),
    }


@pytest.mark.parametrize("name", sorted(hostile()))
@pytest.mark.parametrize("action", ["install", "uninstall"])
def test_hostile_crontabs_are_refused_and_untouched(
    name: str, action: str, env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    content = hostile()[name]
    env.fake.set(content)
    code, body, _ = run(["cron", action], capsys)
    assert code == 12 and error(body) == ("lower_failed", "unsafe_block")
    assert env.fake.get() == content and env.fake.writes() == []


def test_dry_run_refuses_a_hostile_crontab_too(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fake.set(hostile()["foreign line inside"])
    code, body, _ = install(capsys, "--dry-run")
    assert code == 12 and error(body)[1] == "unsafe_block"


# --- interval ----------------------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["", "0m", "7m", "15", "1d", "15M", " 15m", "15m\n", "1h;ls"])
def test_invalid_interval_touches_nothing(
    bad: str, env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    code, body, _ = install(capsys, "--interval", bad)
    assert code == 2 and error(body) == ("invalid_argument", "invalid_interval")
    assert env.fake.calls() == []


@pytest.mark.parametrize("interval", grammars.CRON_INTERVALS)
def test_every_accepted_interval_installs(
    interval: str, env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    code, body, _ = install(capsys, "--interval", interval)
    assert code == 0 and body["interval"] == interval
    assert body["block"][0] == f"# ticket-queue managed v1 every={interval}"
    assert body["block"][2].startswith(cron.schedule(interval) + " ")


# --- unsafe paths ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    ["a b", "a'b", "a;b", "a$(x)b", "a`x`b", "a\nb", "a%b", "a\\b", 'a"b', "a*b", "é", "a#b"],
)
def test_a_ticket_queue_path_with_unsafe_characters_is_refused(
    name: str,
    env: Env,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    directory = private_dir(tmp_path / name)
    executable_stub(directory, "ticket-queue")
    monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{env.fake.path}{os.pathsep}/usr/bin")
    code, body, _ = install(capsys)
    assert code == 2 and error(body) == ("invalid_argument", "unsafe_path")
    assert env.fake.writes() == []


def test_a_ticket_queue_directory_with_a_colon_is_refused(
    env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A colon passes the character set but would split the ``PATH=`` list."""
    (env.fake.path / "ticket-queue").unlink()
    monkeypatch.setenv("PATH", str(env.fake.path))
    directory = private_dir(tmp_path / "a:b")
    target = executable_stub(directory, "ticket-queue")
    monkeypatch.setattr("sys.argv", [str(target), "cron", "install"])
    code, body, _ = install(capsys)
    assert code == 2 and error(body)[1] == "unsafe_path" and env.fake.writes() == []


def test_a_group_or_world_writable_tool_directory_is_refused(
    env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for mode in (0o775, 0o757, 0o777):
        directory = private_dir(tmp_path / f"w{mode:o}", mode)
        executable_stub(directory, "claude-session")
        monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{os.environ['PATH']}")
        code, body, _ = install(capsys)
        assert code == 2 and error(body) == ("invalid_argument", "unsafe_path"), oct(mode)
    assert env.fake.writes() == []


def test_a_group_writable_ticket_queue_directory_is_refused(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fake.path.chmod(0o775)
    code, body, _ = install(capsys)
    assert code == 2 and error(body)[1] == "unsafe_path" and env.fake.writes() == []


def test_a_directory_owned_by_someone_else_is_refused(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cron, "_euid", lambda: os.geteuid() + 1)
    code, body, _ = install(capsys)
    assert code == 2 and error(body)[1] == "unsafe_path"


def test_a_relative_path_entry_holding_a_tool_is_refused(
    env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = private_dir(tmp_path / "rel")
    executable_stub(directory, "ticketctl")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", f"rel{os.pathsep}{os.environ['PATH']}")
    code, body, _ = install(capsys)
    assert code == 2 and error(body)[1] == "unsafe_path" and env.fake.writes() == []


def test_missing_sibling_tools_are_skipped_and_dirs_deduplicated(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PATH", str(env.fake.path))  # the poison directory holds stub siblings
    (env.fake.path / "ticketctl").unlink()
    (env.fake.path / "claude-session").unlink()
    code, body, _ = install(capsys)
    assert code == 0
    assert body["block"][1] == f"PATH={env.fake.path}:" + ":".join(env.sysdirs)


def test_a_tool_in_a_system_directory_is_listed_once_in_its_fixed_place() -> None:
    dirs = cron.path_entries(["/usr/bin", "/opt/t"], ("/usr/local/bin", "/usr/bin", "/bin"))
    assert dirs == ["/opt/t", "/usr/local/bin", "/usr/bin", "/bin"]


def test_ticket_queue_falls_back_to_argv0_without_resolving_links(
    env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (env.fake.path / "ticket-queue").unlink()
    monkeypatch.setenv("PATH", str(env.fake.path))  # no ticket-queue on PATH, not even the venv's
    real = private_dir(tmp_path / "real")
    target = executable_stub(real, "tq-real")
    link_dir = private_dir(tmp_path / "links")
    (link_dir / "tq").symlink_to(target)
    monkeypatch.setattr("sys.argv", [str(link_dir / "tq"), "cron", "install"])
    code, body, _ = install(capsys)
    assert code == 0
    assert body["block"][2].startswith(f"*/15 * * * * '{link_dir}/tq' refresh")
    assert str(link_dir) in body["block"][1].split("=")[1].split(":")


def test_without_a_ticket_queue_executable_install_is_refused(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (env.fake.path / "ticket-queue").unlink()
    monkeypatch.setenv("PATH", str(env.fake.path))
    monkeypatch.setattr("sys.argv", ["not-a-file", "cron", "install"])
    code, body, _ = install(capsys)
    assert code == 2 and error(body)[0] == "invalid_argument" and env.fake.writes() == []


# --- the env file ------------------------------------------------------------------------------


def make_env_file(tmp_path: Path, *, mode: int = 0o600, dir_mode: int = 0o700) -> Path:
    directory = private_dir(tmp_path / "envdir", dir_mode)
    path = directory / "env.sh"
    path.write_text("export A=1\n")
    path.chmod(mode)
    return path


def test_env_file_accepts_0600_and_0400(tmp_path: Path) -> None:
    for mode in (0o600, 0o400):
        cron.check_env_file(str(make_env_file(tmp_path, mode=mode)))


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o660, 0o700, 0o500, 0o602])
def test_env_file_with_a_wrong_mode_is_refused(tmp_path: Path, mode: int) -> None:
    with pytest.raises(cron.TqError) as exc:
        cron.check_env_file(str(make_env_file(tmp_path, mode=mode)))
    assert (exc.value.code, exc.value.reason) == ("invalid_argument", "unsafe_path")


def test_env_file_in_a_writable_directory_is_refused(tmp_path: Path) -> None:
    for dir_mode in (0o770, 0o707, 0o777):
        sub = tmp_path / f"d{dir_mode:o}"
        sub.mkdir()
        with pytest.raises(cron.TqError):
            cron.check_env_file(str(make_env_file(sub, dir_mode=dir_mode)))


def test_env_file_must_be_absolute_regular_owned_and_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    good = make_env_file(tmp_path)
    link = good.parent / "link"
    link.symlink_to(good)
    (good.parent / "sub").mkdir()
    for bad in ("env.sh", "", str(link), str(good.parent / "sub"), str(good.parent / "none")):
        with pytest.raises(cron.TqError):
            cron.check_env_file(bad)
    monkeypatch.setattr(cron, "_euid", lambda: os.geteuid() + 1)
    with pytest.raises(cron.TqError):
        cron.check_env_file(str(good))


@pytest.mark.parametrize("name", ["a b.sh", "a'b", "a;b", "a$b", "a\nb", "a%b"])
def test_env_file_with_unsafe_characters_is_refused(tmp_path: Path, name: str) -> None:
    directory = private_dir(tmp_path / "e", 0o700)
    path = directory / name
    path.write_text("x\n")
    path.chmod(0o600)
    with pytest.raises(cron.TqError) as exc:
        cron.check_env_file(str(path))
    assert exc.value.reason == "unsafe_path"


def test_install_refuses_a_bad_env_file_before_touching_the_crontab(
    env: Env, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ef = make_env_file(tmp_path, mode=0o644)
    cfg = tmp_path / "config.yaml"
    cfg.write_text(f"cron:\n  env_file: {ef}\n")
    cfg.chmod(0o600)
    code, body, _ = install(capsys, "--config", str(cfg))
    assert code == 2 and error(body)[1] == "unsafe_path"
    assert env.fake.calls() == []


# --- the crontab program -----------------------------------------------------------------------


def test_a_missing_crontab_is_tool_missing(
    env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    only = private_dir(tmp_path / "only-tq")
    executable_stub(only, "ticket-queue")
    monkeypatch.setenv("PATH", str(only))
    for action in ("install", "uninstall"):
        code, body, _ = run(["cron", action], capsys)
        assert code == 12 and error(body) == ("tool_missing", None)
    assert env.fake.calls() == []


def test_no_crontab_for_user_is_an_empty_crontab(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, _ = install(capsys)  # the fake answers "no crontab for user", exit 1
    assert code == 0


@pytest.mark.parametrize(
    "fail",
    [
        {"exit": 1, "stderr": "crontab: permission denied\n"},
        {"exit": 2, "stderr": "no crontab for user\n"},
        {"exit": 1, "stderr": ""},
        {"exit": 127, "stderr": "boom\n"},
    ],
)
@pytest.mark.parametrize("action", ["install", "uninstall"])
def test_a_failing_crontab_list_is_lower_failed(
    fail: dict[str, Any], action: str, env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fake.scenario(list_fail=fail)
    code, body, _ = run(["cron", action], capsys)
    assert code == 12 and error(body)[0] == "lower_failed"
    assert env.fake.writes() == [] and not (env.state / "crontab.previous").exists()


def test_a_failing_crontab_write_is_lower_failed_and_changes_nothing(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fake.set(b"keep\n")
    env.fake.scenario(write_fail={"exit": 1, "stderr": "bad crontab line\n\x1b[31m"})
    code, body, err = install(capsys)
    assert code == 12 and error(body)[0] == "lower_failed"
    assert "\x1b" not in json.dumps(body) and "\x1b" not in err  # child output stays out
    assert env.fake.get() == b"keep\n"


def test_a_failing_crontab_remove_is_lower_failed(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    install(capsys)
    env.fake.scenario(write_fail={"exit": 1, "stderr": "nope\n"})
    code, body, _ = uninstall(capsys)
    assert code == 12 and error(body)[0] == "lower_failed"
    assert env.fake.get() == env.text().encode()


def test_a_concurrent_edit_between_read_and_write_is_detected(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fake.set(b"one\n")
    env.fake.scenario(race={"after_list": 2, "set_hex": b"two\n".hex()})
    code, body, _ = install(capsys)
    assert code == 12 and error(body) == ("unavailable", "contended")
    assert env.fake.get() == b"two\n" and env.fake.writes() == []


def test_a_held_lock_is_contended(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cron, "LOCK_WAIT", 0.2)
    env.state.mkdir(parents=True, mode=0o700)
    with open(env.state / "cron.lock", "w") as held:
        os.fchmod(held.fileno(), 0o600)
        fcntl.flock(held, fcntl.LOCK_EX)
        code, body, _ = install(capsys)
    assert code == 12 and error(body) == ("unavailable", "contended")
    assert env.fake.writes() == []


def test_quiet_prints_nothing(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["cron", "install", "--quiet"]) == 0
    assert capsys.readouterr().out == ""


# --- the config --------------------------------------------------------------------------------


def broken_config(tmp_path: Path) -> Path:
    cfg = tmp_path / "broken.yaml"
    cfg.write_text("cron: [this is: not valid\n")
    cfg.chmod(0o600)
    return cfg


def test_uninstall_runs_with_a_broken_config(
    env: Env, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    install(capsys)
    code, body, _ = uninstall(capsys, "--config", str(broken_config(tmp_path)))
    assert code == 0 and body["removed"] is True


def test_uninstall_runs_with_a_missing_config_file(
    env: Env, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, _ = uninstall(capsys, "--config", str(tmp_path / "missing.yaml"))
    assert code == 0


def test_install_still_needs_a_valid_config(
    env: Env, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, _ = install(capsys, "--config", str(broken_config(tmp_path)))
    assert code == 2 and env.fake.calls() == []


# --- review round 1 ----------------------------------------------------------------------------


def _argv0_tq(env: Env, monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
    (env.fake.path / "ticket-queue").unlink()
    monkeypatch.setenv("PATH", str(env.fake.path))
    monkeypatch.setattr("sys.argv", [str(path), "cron", "install"])


def test_a_ticket_queue_link_to_a_world_writable_file_is_refused(
    env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = executable_stub(private_dir(tmp_path / "real"), "tq-real")
    target.chmod(0o777)
    link_dir = private_dir(tmp_path / "links")
    (link_dir / "tq").symlink_to(target)
    _argv0_tq(env, monkeypatch, link_dir / "tq")
    code, body, _ = install(capsys)
    assert code == 2 and error(body) == ("invalid_argument", "unsafe_path")
    assert env.fake.writes() == []


def test_a_ticket_queue_link_into_a_group_writable_directory_is_refused(
    env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = executable_stub(private_dir(tmp_path / "real", 0o775), "tq-real")
    link_dir = private_dir(tmp_path / "links")
    (link_dir / "tq").symlink_to(target)
    _argv0_tq(env, monkeypatch, link_dir / "tq")
    code, body, _ = install(capsys)
    assert code == 2 and error(body)[1] == "unsafe_path" and env.fake.writes() == []


def test_a_ticket_queue_file_owned_by_someone_else_is_refused(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cron, "_euid", lambda: os.geteuid() + 1)
    with pytest.raises(cron.TqError) as exc:
        cron.check_binary(str(env.tq))
    assert exc.value.reason == "unsafe_path"


def _tool_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = private_dir(tmp_path / "t775", 0o775)
    executable_stub(directory, "claude-session")
    monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{os.environ['PATH']}")
    return directory


def test_a_group_writable_directory_of_a_private_group_passes(
    env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _tool_dir(tmp_path, monkeypatch)
    gid = directory.stat().st_gid
    monkeypatch.setattr(cron, "_user_gid", lambda: gid)
    monkeypatch.setattr(cron, "_private_group", lambda g: g == gid)
    code, body, _ = install(capsys)
    assert code == 0 and str(directory) in body["block"][1]


def test_a_group_writable_directory_of_a_shared_group_is_refused(
    env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _tool_dir(tmp_path, monkeypatch)
    monkeypatch.setattr(cron, "_user_gid", lambda: directory.stat().st_gid)
    monkeypatch.setattr(cron, "_private_group", lambda g: False)
    code, body, _ = install(capsys)
    assert code == 2 and error(body)[1] == "unsafe_path" and "chmod g-w" in body["error"]["message"]


def test_a_group_writable_directory_of_another_group_is_refused(
    env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _tool_dir(tmp_path, monkeypatch)
    monkeypatch.setattr(cron, "_user_gid", lambda: directory.stat().st_gid + 1)
    monkeypatch.setattr(cron, "_private_group", lambda g: True)
    code, body, _ = install(capsys)
    assert code == 2 and error(body)[1] == "unsafe_path" and env.fake.writes() == []


def test_a_world_writable_directory_is_refused_even_for_a_private_group(
    env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _tool_dir(tmp_path, monkeypatch)
    directory.chmod(0o777)
    monkeypatch.setattr(cron, "_user_gid", lambda: directory.stat().st_gid)
    monkeypatch.setattr(cron, "_private_group", lambda g: True)
    code, body, _ = install(capsys)
    assert code == 2 and error(body)[1] == "unsafe_path"


def _binary_with_mode(env: Env, mode: int, private: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    env.tq.chmod(mode)
    gid = env.tq.stat().st_gid
    monkeypatch.setattr(cron, "_user_gid", lambda: gid)
    monkeypatch.setattr(cron, "_private_group", lambda g: private)


def test_a_group_writable_ticket_queue_file_of_a_private_group_passes(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    _binary_with_mode(env, 0o775, True, monkeypatch)
    cron.check_binary(str(env.tq))


def test_a_group_writable_ticket_queue_file_of_a_shared_group_is_refused(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    _binary_with_mode(env, 0o775, False, monkeypatch)
    with pytest.raises(cron.TqError) as exc:
        cron.check_binary(str(env.tq))
    assert exc.value.reason == "unsafe_path" and "chmod g-w" in exc.value.message


def test_a_world_writable_ticket_queue_file_is_refused_even_for_a_private_group(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    _binary_with_mode(env, 0o777, True, monkeypatch)
    with pytest.raises(cron.TqError) as exc:
        cron.check_binary(str(env.tq))
    assert exc.value.reason == "unsafe_path"


def test_private_group_needs_no_members_and_no_other_user(monkeypatch: pytest.MonkeyPatch) -> None:
    class Group:
        def __init__(self, members: list[str]) -> None:
            self.gr_mem = members

    class Passwd:
        def __init__(self, uid: int, gid: int) -> None:
            self.pw_uid, self.pw_gid = uid, gid

    monkeypatch.setattr(cron, "_euid", lambda: 1000)
    users = [Passwd(1000, 1000), Passwd(1001, 1001)]
    monkeypatch.setattr(cron.pwd, "getpwall", lambda: users)
    monkeypatch.setattr(cron.grp, "getgrgid", lambda g: Group([]))
    assert cron._real_private_group(1000) is True
    users.append(Passwd(1002, 1000))  # someone else has it as a primary group
    assert cron._real_private_group(1000) is False
    users.pop()
    monkeypatch.setattr(cron.grp, "getgrgid", lambda g: Group(["other"]))  # a supplementary member
    assert cron._real_private_group(1000) is False


def _state_dir_cases(env: Env, tmp_path: Path, kind: str) -> None:
    env.state.parent.mkdir(parents=True, exist_ok=True)
    if kind == "symlink":
        elsewhere = private_dir(tmp_path / "elsewhere", 0o700)
        env.state.symlink_to(elsewhere)
    elif kind == "0755":
        private_dir(env.state, 0o755)
    elif kind == "file":
        env.state.write_text("not a directory")
    else:
        private_dir(env.state, 0o700)
        (env.state / "cron.lock").write_text("")
        (env.state / "cron.lock").chmod(0o644)


@pytest.mark.parametrize("kind", ["symlink", "0755", "file", "lock0644"])
def test_an_unsafe_state_directory_is_refused_before_any_write(
    kind: str, env: Env, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _state_dir_cases(env, tmp_path, kind)
    code, body, _ = install(capsys)
    assert code == 2 and error(body) == ("invalid_argument", "unsafe_path"), kind
    assert env.fake.writes() == []
    code, body, _ = uninstall(capsys)  # no block: nothing to change, so the directory is not used
    assert code == 0 and body["removed"] is False


def test_a_planted_tmp_link_is_not_written_through(
    env: Env, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    private_dir(env.state, 0o700)
    victim = tmp_path / "victim"
    victim.write_text("precious")
    (env.state / "crontab.previous.tmp").symlink_to(victim)
    env.fake.set(b"keep\n")
    assert install(capsys)[0] == 0
    assert victim.read_text() == "precious"
    assert (env.state / "crontab.previous").read_bytes() == b"keep\n"
    assert not (env.state / "crontab.previous.tmp").exists()


def test_an_empty_old_crontab_does_not_overwrite_the_previous_copy(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fake.set(b"valuable\n")
    install(capsys, "--interval", "30m")
    uninstall(capsys)  # leaves "valuable"; previous holds the text with the block
    env.fake.set(b"")
    kept = (env.state / "crontab.previous").read_bytes()
    assert install(capsys)[0] == 0
    assert (env.state / "crontab.previous").read_bytes() == kept


def test_a_no_op_never_touches_the_state_directory(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fake.set(env.text().encode())
    code, body, _ = install(capsys)
    assert code == 0 and body["changed"] is False
    env.fake.set(b"plain\n")
    assert uninstall(capsys)[1]["removed"] is False
    assert not env.state.exists() and not env.state.parent.joinpath("ticket-queue").exists()
    assert env.fake.writes() == []


def test_a_change_made_by_another_program_before_the_lock_is_planned_afresh(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fake.set(b"one\n")
    env.fake.scenario(race={"after_list": 1, "set_hex": b"two\n".hex()})
    code, _, _ = install(capsys)
    assert code == 0
    assert env.fake.get() == b"two\n" + env.text().encode()
    assert (env.state / "crontab.previous").read_bytes() == b"two\n"


# --- the real crontab is out of reach ----------------------------------------------------------


@pytest.mark.parametrize("argv", [["crontab", "-l"], ["/usr/bin/crontab", "-l"], ["/bin/crontab"]])
def test_the_suite_refuses_the_real_crontab(argv: list[str]) -> None:
    with pytest.raises(procguard.RealBinaryBlocked):
        subprocess.run(argv, check=False)


def test_the_gateway_cannot_reach_the_real_crontab_without_the_fake() -> None:
    with pytest.raises(procguard.RealBinaryBlocked):
        gateway.crontab(["-l"])


def test_the_gateway_reaches_the_fake_crontab(fake_crontab: FakeCrontab) -> None:
    fake_crontab.set(b"x \xff\r\n")
    done = gateway.crontab(["-l"])
    assert done.returncode == 0
    assert done.stdout.encode("utf-8", "surrogateescape") == b"x \xff\r\n"
    assert fake_crontab.calls()[0]["lc_all"] == "C"
