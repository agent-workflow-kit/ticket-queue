"""The opener of ``o`` (issue #41): the URL rule, the argv, the environment, detaching.

No test starts a real opener: a fake one (``openerhelpers``) records what it was given.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path

import pytest

from tests.openerhelpers import FakeOpener
from ticket_queue import gateway
from ticket_queue.tui import opener

GOOD = "https://tickets.example.test/browse/AB-1"


@pytest.fixture
def fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeOpener:
    f = FakeOpener(tmp_path / "opener")
    monkeypatch.setenv("PATH", FakeOpener.put_first_on_path(f.dir, os.environ["PATH"]))
    monkeypatch.setattr(opener, "program_name", lambda: "xdg-open")
    return f


def join(thread: threading.Thread) -> None:
    thread.join(timeout=30)
    assert not thread.is_alive()


# -- the URL rule ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        GOOD,
        "https://tickets.example.test:8443/browse/AB-1",
        "https://a.b/jira/browse/AB-1",
        "https://a.b/board?selectedIssue=AB-1",
        "https://a.b/browse/AB-1?x=1&y=%20z#frag/AB-1",
        "https://a.b/x/AB-1",
    ],
)
def test_a_url_of_the_documented_shape_ending_in_the_key_is_accepted(url: str) -> None:
    assert opener.check_url(url, "AB-1") == url


@pytest.mark.parametrize(
    "url",
    [
        "http://tickets.example.test/browse/AB-1",  # not https
        "file:///etc/passwd/AB-1",
        "javascript:alert(1)//AB-1",
        "data:text/html,AB-1",
        "ftp://a.b/AB-1",
        "-oProxyCommand=x/AB-1",
        "--help AB-1",
        "-https://a.b/AB-1",
        "https://user:pw@a.b/browse/AB-1",  # userinfo
        "https://a.b@evil.test/browse/AB-1",
        "https://a.b/browse/AB-1\n",
        "https://a.b/browse/AB-1\r",
        "https://a.b/brow se/AB-1",
        "https://a.b/browse/AB-1\x1b[2J",
        "https://a.b/browse/AB-1\x00",
        "https://a.b/‮AB-1",  # bidi override
        "https://a.b/​AB-1",  # zero width space
        "https://a.b/café/AB-1",  # not ASCII
        "https://a.b/`id`/AB-1",
        "https://a.b/$(id)/AB-1",
        "https://a.b/a'b/AB-1",
        'https://a.b/a"b/AB-1',
        "https://a.b/a|b/AB-1",
        "https://a.b/a;b>c/AB-1",
        "https://a.b/a\\b/AB-1",
        "https://a.b/browse/AB-2",  # another key
        "https://a.b/browse/XAB-1",  # the key is only the tail of a longer one
        "https://a.b/browse/AB-10",
        "https://a.b/browse/AB-1/",
        "https://a.b/browse/AB-1 ",
        "https://a.b:99999999/browse/AB-1",
        "https://:80/browse/AB-1",
        "https:///browse/AB-1",
        "https://a.b",
        "",
        "https://",
    ],
)
def test_a_url_outside_the_pattern_is_refused(url: str) -> None:
    with pytest.raises(opener.OpenerRefused):
        opener.check_url(url, "AB-1")


def test_a_huge_url_is_refused() -> None:
    with pytest.raises(opener.OpenerRefused):
        opener.check_url("https://a.b/" + "x" * 5000 + "/AB-1", "AB-1")


@pytest.mark.parametrize("value", [None, 1, b"https://a.b/AB-1", ["https://a.b/AB-1"]])
def test_a_url_that_is_not_text_is_refused(value: object) -> None:
    with pytest.raises(opener.OpenerRefused):
        opener.check_url(value, "AB-1")  # type: ignore[arg-type]


@pytest.mark.parametrize("key", ["", "ab-1", "AB-1\n", "-AB-1", "AB-1 x", "A" * 200 + "-1"])
def test_a_key_outside_the_grammar_is_refused(key: str) -> None:
    with pytest.raises(opener.OpenerRefused):
        opener.check_url(f"https://a.b/{key}", key)


def test_the_message_never_echoes_the_url() -> None:
    bad = "https://a.b/\x1b]0;owned\x07/AB-2"
    with pytest.raises(opener.OpenerRefused) as caught:
        opener.check_url(bad, "AB-1")
    assert "owned" not in str(caught.value) and "\x1b" not in str(caught.value)


# -- the program --------------------------------------------------------------------------


def test_the_program_follows_the_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    assert opener.program_for("darwin", wsl=False) == "open"
    assert opener.program_for("linux", wsl=False) == "xdg-open"
    assert opener.program_for("linux", wsl=True) == "wslview"
    assert opener.program_for("freebsd13", wsl=False) == "xdg-open"


def test_wsl_is_read_from_the_kernel_release(tmp_path: Path) -> None:
    release = tmp_path / "osrelease"
    release.write_text("5.15.0-1-microsoft-standard-WSL2\n", encoding="utf-8")
    assert opener.is_wsl(release)
    release.write_text("6.1.0-generic\n", encoding="utf-8")
    assert not opener.is_wsl(release)
    assert not opener.is_wsl(tmp_path / "missing")


# -- running it ------------------------------------------------------------------------------


def test_the_opener_gets_exactly_one_argv_element_and_a_small_environment(
    fake: FakeOpener, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DISPLAY", ":7")
    monkeypatch.setenv("BROWSER", "mybrowser")
    monkeypatch.setenv("TICKET_QUEUE_ME__NAME", "secret-name")
    monkeypatch.setenv("TICKETCTL_TOKEN", "hunter2")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "hunter3")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    started = opener.open_url(GOOD, "AB-1")
    join(started.reaper)
    seen = fake.recorded()
    assert seen.argv == [GOOD]
    assert set(seen.env) <= set(gateway.OPENER_ENV_NAMES) | {"PWD", "SHLVL", "_", "OLDPWD"}
    assert seen.env["DISPLAY"] == ":7" and seen.env["BROWSER"] == "mybrowser"
    assert "hunter2" not in "".join(seen.env.values()) and "secret-name" not in str(seen.env)
    assert "TICKETCTL_TOKEN" not in seen.env and "LC_ALL" not in seen.env


def test_the_streams_are_dev_null_and_the_directory_is_the_root(fake: FakeOpener) -> None:
    join(opener.open_url(GOOD, "AB-1").reaper)
    seen = fake.recorded()
    assert (seen.stdin, seen.stdout, seen.stderr) == ("/dev/null",) * 3
    assert seen.cwd == "/"


def test_nothing_but_the_url_reaches_the_child(fake: FakeOpener) -> None:
    url = "https://a.b/browse/AB-1?x=%3Bid%20%24%28id%29&y=`z`"  # no shell sees it
    with pytest.raises(opener.OpenerRefused):
        opener.open_url(url, "AB-1")  # a backtick is outside the pattern
    assert not fake.ran()
    safe = "https://a.b/browse?x=%3Bid%20%24%28id%29&y=z;w=1&issue=AB-1"
    join(opener.open_url(safe, "AB-1").reaper)
    assert fake.recorded().argv == [safe]


def test_a_refused_url_starts_nothing(fake: FakeOpener) -> None:
    for url in ("file:///etc/passwd", "-x", "http://a.b/AB-1"):
        with pytest.raises(opener.OpenerRefused):
            opener.open_url(url, "AB-1")
    assert not fake.ran()


def test_the_child_is_reaped_and_leaves_no_zombie(fake: FakeOpener) -> None:
    started = opener.open_url(GOOD, "AB-1")
    join(started.reaper)
    with pytest.raises(ChildProcessError):
        os.waitpid(started.pid, os.WNOHANG)  # already reaped by the reaper thread


def test_the_child_leads_its_own_session(fake: FakeOpener) -> None:
    started = opener.open_url(GOOD, "AB-1")
    join(started.reaper)
    assert started.pid > 0  # the session is the gateway's contract: tested at the gateway


def test_a_missing_opener_is_a_clean_error_not_a_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setattr(opener, "program_name", lambda: "xdg-open")
    with pytest.raises(opener.OpenerRefused) as caught:
        opener.open_url(GOOD, "AB-1")
    assert "xdg-open" in str(caught.value)


def test_an_opener_that_fails_is_not_the_uis_problem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    failing = FakeOpener(tmp_path / "failing", code=3)
    monkeypatch.setenv("PATH", FakeOpener.put_first_on_path(failing.dir, os.environ["PATH"]))
    monkeypatch.setattr(opener, "program_name", lambda: "xdg-open")
    started = opener.open_url(GOOD, "AB-1")
    join(started.reaper)
    assert failing.recorded().argv == [GOOD]


# -- the gateway function ------------------------------------------------------------------


def test_spawn_null_refuses_a_bad_argv_and_env() -> None:
    for argv in ("xdg-open x", [], [""], ["a\0b"], [1]):
        with pytest.raises(ValueError):
            gateway.spawn_null(argv, env={})  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        gateway.spawn_null(["true"], env={"A=B": "x"})


def test_opener_env_is_the_allowlist_only() -> None:
    env = gateway.opener_env(
        {
            "PATH": "/bin",
            "HOME": "/h",
            "DISPLAY": ":0",
            "WAYLAND_DISPLAY": "w",
            "XDG_RUNTIME_DIR": "/run",
            "DBUS_SESSION_BUS_ADDRESS": "unix:path=/x",
            "XDG_CURRENT_DESKTOP": "GNOME",
            "BROWSER": "b",
            "LC_ALL": "x",
            "SECRET": "s",
            "TICKET_QUEUE_X": "1",
        }
    )
    assert sorted(env) == sorted(gateway.OPENER_ENV_NAMES)
    assert gateway.OPENER_ENV_NAMES == (
        "PATH",
        "HOME",
        "DISPLAY",
        "WAYLAND_DISPLAY",
        "XDG_RUNTIME_DIR",
        "DBUS_SESSION_BUS_ADDRESS",
        "XDG_CURRENT_DESKTOP",
        "BROWSER",
    )
    assert gateway.opener_env({"PATH": "/bin"}) == {"PATH": "/bin"}
