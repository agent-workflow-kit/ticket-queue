"""Loading: paths, drop-ins, file safety, hostile files, environment overrides, precedence."""

from __future__ import annotations

import os
import socket
from pathlib import Path

import pytest

from ticket_queue import config as config_module
from ticket_queue import inputfile
from ticket_queue.config import Config, default_config_path, load_config
from ticket_queue.exitcodes import TqError

BOARD = "boards:\n  main:\n    site: s\n    source: {query: q}\n"


def write(path: Path, text: str | bytes, mode: int = 0o600) -> Path:
    missing = [p for p in (path.parent, *path.parent.parents) if not p.exists()]
    for directory in reversed(missing):
        directory.mkdir(mode=0o700)
    if isinstance(text, bytes):
        path.write_bytes(text)
    else:
        path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


@pytest.fixture
def cfg_dir(tmp_path: Path) -> Path:
    d = tmp_path / "cfg"
    d.mkdir(mode=0o700)
    return d


def refusal(path: Path | None, env: dict[str, str] | None = None) -> TqError:
    with pytest.raises(TqError) as info:
        load_config(path, env=env or {})
    err = info.value
    assert err.code == "invalid_argument"
    assert err.exit_code == 2
    return err


# --- paths ------------------------------------------------------------------------------


def test_default_path_uses_xdg_config_home(tmp_path: Path) -> None:
    assert default_config_path({"XDG_CONFIG_HOME": str(tmp_path / "x"), "HOME": "/h"}) == (
        tmp_path / "x" / "ticket-queue" / "config.yaml"
    )


def test_default_path_falls_back_to_home_dot_config() -> None:
    assert default_config_path({"HOME": "/h"}) == Path("/h/.config/ticket-queue/config.yaml")


def test_relative_xdg_config_home_is_ignored() -> None:
    assert default_config_path({"XDG_CONFIG_HOME": "rel", "HOME": "/h"}) == Path(
        "/h/.config/ticket-queue/config.yaml"
    )


def test_missing_default_file_gives_defaults(tmp_path: Path) -> None:
    c = load_config(None, env={"XDG_CONFIG_HOME": str(tmp_path / "none")})
    assert c.claim.ttl == "72h" and c.boards == {}


def test_default_path_is_read_from_the_process_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(tmp_path / "x" / "ticket-queue" / "config.yaml", "claim: {ttl: 5h}\n")
    (tmp_path / "x" / "ticket-queue").chmod(0o700)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "x"))
    assert load_config().claim.ttl == "5h"


def test_missing_explicit_file_is_an_error(cfg_dir: Path) -> None:
    err = refusal(cfg_dir / "nope.yaml")
    assert err.reason == "invalid_config"


def test_empty_file_gives_defaults(cfg_dir: Path) -> None:
    assert load_config(write(cfg_dir / "config.yaml", ""), env={}).claim.ttl == "72h"


def test_config_dir_and_dropin_dir(cfg_dir: Path) -> None:
    c = load_config(write(cfg_dir / "config.yaml", ""), env={})
    assert c.config_dir == cfg_dir
    assert c.dropin_dir == cfg_dir / "config.d"


def test_top_level_list_refused(cfg_dir: Path) -> None:
    err = refusal(write(cfg_dir / "config.yaml", "- a\n"))
    assert err.reason == "invalid_config"


# --- drop-ins ---------------------------------------------------------------------------


def test_dropins_merge_in_lexical_order(cfg_dir: Path) -> None:
    write(cfg_dir / "config.yaml", "claim: {ttl: 1h, max_failures: 4}\n")
    write(cfg_dir / "config.d" / "20-b.yaml", "claim: {ttl: 3h}\n")
    write(cfg_dir / "config.d" / "10-a.yaml", "claim: {ttl: 2h, scan_limit: 7}\n")
    c = load_config(cfg_dir / "config.yaml", env={})
    assert c.claim.ttl == "3h"  # 20-b after 10-a after config.yaml
    assert c.claim.scan_limit == 7 and c.claim.max_failures == 4


def test_dropin_order_is_lexical_not_numeric(cfg_dir: Path) -> None:
    write(cfg_dir / "config.yaml", "")
    write(cfg_dir / "config.d" / "9.yaml", "claim: {ttl: 9h}\n")
    write(cfg_dir / "config.d" / "10.yaml", "claim: {ttl: 10h}\n")
    assert load_config(cfg_dir / "config.yaml", env={}).claim.ttl == "9h"


def test_only_yaml_dropins_are_read(cfg_dir: Path) -> None:
    write(cfg_dir / "config.yaml", "")
    write(cfg_dir / "config.d" / "a.yml", "claim: {ttl: 1h}\n")
    write(cfg_dir / "config.d" / "a.yaml.bak", "claim: {ttl: 1h}\n")
    write(cfg_dir / "config.d" / ".hidden.yaml", "claim: {ttl: 1h}\n")
    write(cfg_dir / "config.d" / ".90-browse-query.tmp", "not yaml: [")
    assert load_config(cfg_dir / "config.yaml", env={}).claim.ttl == "72h"


def test_dropins_next_to_an_explicit_config(cfg_dir: Path) -> None:
    other = cfg_dir / "sub"
    write(other / "mine.yaml", "")
    write(other / "config.d" / "a.yaml", "claim: {ttl: 4h}\n")
    assert load_config(other / "mine.yaml", env={}).claim.ttl == "4h"


def test_dropins_without_a_config_file(cfg_dir: Path) -> None:
    write(cfg_dir / "config.d" / "a.yaml", "claim: {ttl: 4h}\n")
    assert load_config(None, env={"XDG_CONFIG_HOME": str(cfg_dir.parent)}).claim.ttl == "72h"
    # the default path is <xdg>/ticket-queue; drop-ins live next to the (absent) file
    base = cfg_dir.parent / "ticket-queue"
    write(base / "config.d" / "a.yaml", "claim: {ttl: 4h}\n")
    base.chmod(0o700)
    (base / "config.d").chmod(0o700)
    assert load_config(None, env={"XDG_CONFIG_HOME": str(cfg_dir.parent)}).claim.ttl == "4h"


def test_hook_lists_append(cfg_dir: Path) -> None:
    write(cfg_dir / "config.yaml", "hooks:\n  post-claim: [{cmd: one}]\n  refresh_repeat: 1h\n")
    write(
        cfg_dir / "config.d" / "a.yaml",
        "hooks:\n  post-claim: [{cmd: two}]\n  refresh_repeat: 2h\n",
    )
    write(cfg_dir / "config.d" / "b.yaml", "hooks:\n  post-claim: [{cmd: three}]\n")
    h = load_config(cfg_dir / "config.yaml", env={}).hooks
    assert [e.cmd for e in h.post_claim] == ["one", "two", "three"]
    assert h.refresh_repeat == "2h"


def test_other_lists_replace(cfg_dir: Path) -> None:
    write(
        cfg_dir / "config.yaml",
        "ticketctl: {pass_env: [A, B]}\nrerank: {env_allowlist: [PATH, X]}\n",
    )
    write(cfg_dir / "config.d" / "a.yaml", "ticketctl: {pass_env: [C]}\n")
    c = load_config(cfg_dir / "config.yaml", env={})
    assert c.ticketctl.pass_env == ["C"]
    assert c.rerank.env_allowlist == ["PATH", "X"]


def test_board_lists_replace_and_maps_merge(cfg_dir: Path) -> None:
    write(
        cfg_dir / "config.yaml",
        BOARD + "    parent_deny: [A-1, A-2]\n    weights: {priority: 1, age: 2}\n",
    )
    write(
        cfg_dir / "config.d" / "a.yaml",
        "boards:\n  main:\n    parent_deny: [B-1]\n    weights: {priority: 9}\n",
    )
    b = load_config(cfg_dir / "config.yaml", env={}).boards["main"]
    assert b.parent_deny == ["B-1"]
    assert (b.weights.priority, b.weights.age) == (9, 2)


def test_board_order_config_then_dropins_and_override_keeps_slot(cfg_dir: Path) -> None:
    write(
        cfg_dir / "config.yaml",
        "boards:\n  zed: {site: s, source: {query: q}}\n  alpha: {site: s, source: {query: q}}\n",
    )
    write(
        cfg_dir / "config.d" / "20.yaml",
        "boards:\n  beta: {site: s, source: {query: q}}\n  zed: {goals: new}\n",
    )
    write(cfg_dir / "config.d" / "10.yaml", "boards:\n  gamma: {site: s, source: {query: q}}\n")
    c = load_config(cfg_dir / "config.yaml", env={})
    assert list(c.boards) == ["zed", "alpha", "gamma", "beta"]
    assert c.boards["zed"].goals == "new"


def test_dropin_can_define_a_board_missing_a_key_only_if_merged_result_is_valid(
    cfg_dir: Path,
) -> None:
    write(cfg_dir / "config.yaml", "boards: {main: {site: s}}\n")
    err = refusal(cfg_dir / "config.yaml")
    assert "boards.main.source" in err.message


def test_invalid_dropin_value_is_refused_naming_the_key(cfg_dir: Path) -> None:
    write(cfg_dir / "config.yaml", "")
    write(cfg_dir / "config.d" / "a.yaml", "claim: {ttl: forever}\n")
    err = refusal(cfg_dir / "config.yaml")
    assert err.reason == "invalid_config" and "claim.ttl" in err.message


def test_duplicate_key_across_files_is_a_merge_not_an_error(cfg_dir: Path) -> None:
    write(cfg_dir / "config.yaml", "claim: {ttl: 1h}\n")
    write(cfg_dir / "config.d" / "a.yaml", "claim: {ttl: 2h}\n")
    assert load_config(cfg_dir / "config.yaml", env={}).claim.ttl == "2h"


def test_too_many_dropins_refused(cfg_dir: Path) -> None:
    write(cfg_dir / "config.yaml", "")
    for i in range(config_module.DROPIN_MAX + 1):
        write(cfg_dir / "config.d" / f"{i:04d}.yaml", "")
    err = refusal(cfg_dir / "config.yaml")
    assert "drop-ins" in err.message


def test_hostile_dropin_never_reaches_the_application(cfg_dir: Path) -> None:
    write(cfg_dir / "config.yaml", "claim: {ttl: 1h}\n")
    write(cfg_dir / "config.d" / "a.yaml", "x: &a 1\ny: *a\n")
    err = refusal(cfg_dir / "config.yaml")
    assert err.reason == "invalid_config" and "a.yaml" in err.message


# --- file safety ------------------------------------------------------------------------


@pytest.mark.parametrize("mode", [0o664, 0o666, 0o620, 0o602, 0o622, 0o660])
def test_config_file_writable_by_group_or_others_refused(cfg_dir: Path, mode: int) -> None:
    err = refusal(write(cfg_dir / "config.yaml", "", mode=mode))
    assert err.reason == "unsafe_path"


@pytest.mark.parametrize("mode", [0o600, 0o400, 0o644, 0o640, 0o444])
def test_config_file_modes_that_are_fine(cfg_dir: Path, mode: int) -> None:
    load_config(write(cfg_dir / "config.yaml", "", mode=mode), env={})


@pytest.mark.parametrize("mode", [0o775, 0o777, 0o722, 0o702])
def test_config_d_writable_by_group_or_others_refused(cfg_dir: Path, mode: int) -> None:
    write(cfg_dir / "config.yaml", "")
    d = cfg_dir / "config.d"
    d.mkdir()
    d.chmod(mode)
    try:
        err = refusal(cfg_dir / "config.yaml")
    finally:
        d.chmod(0o700)
    assert err.reason == "unsafe_path" and "config.d" in err.message


@pytest.mark.parametrize("mode", [0o664, 0o666, 0o602])
def test_dropin_writable_by_group_or_others_refused(cfg_dir: Path, mode: int) -> None:
    write(cfg_dir / "config.yaml", "")
    write(cfg_dir / "config.d" / "a.yaml", "", mode=mode)
    err = refusal(cfg_dir / "config.yaml")
    assert err.reason == "unsafe_path" and "a.yaml" in err.message


def test_config_file_owned_by_another_user_refused(
    cfg_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write(cfg_dir / "config.yaml", "")
    monkeypatch.setattr(config_module, "_euid", lambda: os.stat(path).st_uid + 1)
    err = refusal(path)
    assert err.reason == "unsafe_path" and "another user" in err.message


def test_dropin_owned_by_another_user_refused(
    cfg_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(cfg_dir / "config.yaml", "")
    write(cfg_dir / "config.d" / "a.yaml", "")
    (cfg_dir / "config.d").chmod(0o700)
    real = config_module._check_owner_and_mode
    calls: list[str] = []

    def fake(st: os.stat_result, what: str) -> None:
        calls.append(what)
        if "a.yaml" in what:
            monkeypatch.setattr(config_module, "_euid", lambda: st.st_uid + 1)
        real(st, what)

    monkeypatch.setattr(config_module, "_check_owner_and_mode", fake)
    err = refusal(cfg_dir / "config.yaml")
    assert err.reason == "unsafe_path" and "drop-in" in err.message


def test_config_d_owned_by_another_user_refused(
    cfg_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(cfg_dir / "config.yaml", "")
    (cfg_dir / "config.d").mkdir(mode=0o700)
    real = config_module._check_owner_and_mode

    def fake(st: os.stat_result, what: str) -> None:
        if what.startswith("config directory"):
            monkeypatch.setattr(config_module, "_euid", lambda: st.st_uid + 1)
        real(st, what)

    monkeypatch.setattr(config_module, "_check_owner_and_mode", fake)
    err = refusal(cfg_dir / "config.yaml")
    assert err.reason == "unsafe_path" and "config.d" in err.message


def test_symlinked_config_file_refused_and_named(cfg_dir: Path) -> None:
    real = write(cfg_dir / "real.yaml", "")
    link = cfg_dir / "config.yaml"
    link.symlink_to(real)
    err = refusal(link)
    assert (
        err.reason == "unsafe_path" and "symbolic link" in err.message and str(link) in err.message
    )


def test_symlinked_dropin_refused(cfg_dir: Path) -> None:
    write(cfg_dir / "config.yaml", "")
    real = write(cfg_dir / "real.yaml", "")
    (cfg_dir / "config.d").mkdir(mode=0o700)
    (cfg_dir / "config.d" / "a.yaml").symlink_to(real)
    err = refusal(cfg_dir / "config.yaml")
    assert err.reason == "unsafe_path"


def test_dangling_symlink_refused_not_treated_as_missing(cfg_dir: Path) -> None:
    link = cfg_dir / "config.yaml"
    link.symlink_to(cfg_dir / "nowhere")
    assert refusal(link).reason == "unsafe_path"


def test_symlinked_config_d_refused(cfg_dir: Path) -> None:
    write(cfg_dir / "config.yaml", "")
    target = cfg_dir / "elsewhere"
    target.mkdir(mode=0o700)
    (cfg_dir / "config.d").symlink_to(target)
    err = refusal(cfg_dir / "config.yaml")
    assert err.reason == "unsafe_path" and "symbolic link" in err.message


def test_dangling_symlinked_config_d_refused(cfg_dir: Path) -> None:
    write(cfg_dir / "config.yaml", "")
    (cfg_dir / "config.d").symlink_to(cfg_dir / "nowhere")
    err = refusal(cfg_dir / "config.yaml")
    assert err.reason == "unsafe_path" and "symbolic link" in err.message


def test_socket_dropin_refused_as_not_a_regular_file(cfg_dir: Path) -> None:
    write(cfg_dir / "config.yaml", "")
    (cfg_dir / "config.d").mkdir(mode=0o700)
    s = socket.socket(socket.AF_UNIX)
    try:
        s.bind(str(cfg_dir / "config.d" / "10-x.yaml"))
        err = refusal(cfg_dir / "config.yaml")
        assert err.reason == "unsafe_path" and "not a regular file" in err.message
    finally:
        s.close()


def test_symlinked_parent_directory_is_fine(cfg_dir: Path, tmp_path: Path) -> None:
    write(cfg_dir / "config.yaml", "claim: {ttl: 6h}\n")
    link = tmp_path / "linked"
    link.symlink_to(cfg_dir)
    assert load_config(link / "config.yaml", env={}).claim.ttl == "6h"


def test_config_d_that_is_a_file_refused(cfg_dir: Path) -> None:
    write(cfg_dir / "config.yaml", "")
    write(cfg_dir / "config.d", "x")
    assert refusal(cfg_dir / "config.yaml").reason == "unsafe_path"


def test_directory_named_like_a_dropin_refused(cfg_dir: Path) -> None:
    write(cfg_dir / "config.yaml", "")
    (cfg_dir / "config.d" / "a.yaml").mkdir(parents=True, mode=0o700)
    (cfg_dir / "config.d").chmod(0o700)
    assert refusal(cfg_dir / "config.yaml").reason == "unsafe_path"


def test_config_path_that_is_a_directory_refused(cfg_dir: Path) -> None:
    assert refusal(cfg_dir).reason == "unsafe_path"


def test_fifo_is_refused_without_blocking(cfg_dir: Path) -> None:
    fifo = cfg_dir / "config.yaml"
    os.mkfifo(fifo, 0o600)
    assert refusal(fifo).reason == "unsafe_path"


def test_socket_refused(tmp_path: Path) -> None:
    sock_dir = tmp_path / "s"
    sock_dir.mkdir(mode=0o700)
    sock = sock_dir / "config.yaml"
    s = socket.socket(socket.AF_UNIX)
    try:
        s.bind(str(sock))
        err = refusal(sock)
        assert err.reason == "unsafe_path" and "not a regular file" in err.message
    finally:
        s.close()


@pytest.mark.parametrize("path", ["/dev/null", "/dev/zero", "/proc/self/status", "/proc/version"])
def test_device_and_proc_files_refused(path: str) -> None:
    if not Path(path).exists():
        pytest.skip("not on this platform")
    assert refusal(Path(path)).reason in {"unsafe_path", "invalid_config"}


def test_proc_file_check_applies_to_the_resolved_path(
    monkeypatch: pytest.MonkeyPatch, cfg_dir: Path
) -> None:
    path = write(cfg_dir / "config.yaml", "")
    monkeypatch.setattr(inputfile, "fd_path", lambda fd: "/proc/1/environ")
    assert "/proc" in refusal(path).message


def test_oversized_file_refused(cfg_dir: Path) -> None:
    pad = "# " + "x" * 1000 + "\n"
    big = write(cfg_dir / "config.yaml", pad * 300)  # about 300 KB
    err = refusal(big)
    assert err.reason == "invalid_config" and "256 KiB" in err.message


def test_file_of_exactly_the_cap_is_read(cfg_dir: Path) -> None:
    text = "# " + "x" * (config_module.CONFIG_FILE_MAX - 3) + "\n"
    assert len(text) == config_module.CONFIG_FILE_MAX
    load_config(write(cfg_dir / "config.yaml", text), env={})


def test_file_one_byte_over_the_cap_refused(cfg_dir: Path) -> None:
    text = "# " + "x" * (config_module.CONFIG_FILE_MAX - 2) + "\n"
    assert refusal(write(cfg_dir / "config.yaml", text)).reason == "invalid_config"


@pytest.mark.parametrize(
    "raw", [b"a: \xff\xfe\n", b"a: \xc3\n", b"\xef\xbb\xbf\x80", b"a: \xed\xa0\x80\n"]
)
def test_non_utf8_refused(cfg_dir: Path, raw: bytes) -> None:
    err = refusal(write(cfg_dir / "config.yaml", raw))
    assert err.reason == "invalid_config"


def test_utf16_file_refused(cfg_dir: Path) -> None:
    err = refusal(write(cfg_dir / "config.yaml", "claim: {ttl: 1h}\n".encode("utf-16")))
    assert err.reason == "invalid_config"


def test_error_message_never_echoes_file_content(cfg_dir: Path) -> None:
    err = refusal(write(cfg_dir / "config.yaml", "topsecret: [unclosed\n"))
    assert "topsecret" not in err.message
    err = refusal(write(cfg_dir / "config.yaml", "claim: {ttl: topsecret}\n"))
    assert "topsecret" not in err.message


@pytest.mark.parametrize(
    "text",
    [
        "a: &x 1\n",
        "a: *x\n",
        "a: !!python/name:os.system\n",
        "a: !custom 1\n",
        "<<: {a: 1}\n",
        "claim: {ttl: 1h, ttl: 2h}\n",
        "claim: {max_failures: .nan}\n",
        "weights: .inf\n",
        "a: " + "[" * 30 + "]" * 30 + "\n",
        "a: [\n",
        "\t- a\n",
        "a: b: c\n",
        "{{{{\n",
        "a: \x00\n",
    ],
)
def test_hostile_yaml_is_invalid_config(cfg_dir: Path, text: str) -> None:
    err = refusal(write(cfg_dir / "config.yaml", text))
    assert err.reason == "invalid_config"
    assert err.exit_code == 2


def test_deep_nesting_does_not_crash(cfg_dir: Path) -> None:
    err = refusal(write(cfg_dir / "config.yaml", "a: " + "[" * 200_000 + "\n"))
    assert err.reason == "invalid_config"


def test_wrong_types_name_the_key(cfg_dir: Path) -> None:
    err = refusal(write(cfg_dir / "config.yaml", "claim: [1, 2]\n"))
    assert "claim" in err.message


# --- environment ------------------------------------------------------------------------


def with_env(cfg_dir: Path, text: str, env: dict[str, str]) -> Config:
    return load_config(write(cfg_dir / "config.yaml", text), env=env)


def test_env_overrides_the_file(cfg_dir: Path) -> None:
    c = with_env(
        cfg_dir, "refresh: {stale_after: 1h}\n", {"TICKET_QUEUE_REFRESH__STALE_AFTER": "30m"}
    )
    assert c.refresh.stale_after == "30m"
    assert c.env_keys == {"refresh.stale_after": "TICKET_QUEUE_REFRESH__STALE_AFTER"}


def test_env_overrides_dropins_too(cfg_dir: Path) -> None:
    write(cfg_dir / "config.d" / "a.yaml", "refresh: {stale_after: 2h}\n")
    c = with_env(cfg_dir, "", {"TICKET_QUEUE_REFRESH__STALE_AFTER": "3h"})
    assert c.refresh.stale_after == "3h"


def test_env_parses_yaml_scalars(cfg_dir: Path) -> None:
    c = with_env(
        cfg_dir,
        "",
        {
            "TICKET_QUEUE_RERANK__ENABLED": "true",
            "TICKET_QUEUE_RERANK__TOP_N": "5",
            "TICKET_QUEUE_CLAIM__TTL": "30m",
            "TICKET_QUEUE_RERANK__MODEL": "'42'",
            "TICKET_QUEUE_CRON__ENV_FILE": "null",
            "TICKET_QUEUE_BROWSE__REFRESH_INTERVAL": "0",
        },
    )
    assert c.rerank.enabled is True
    assert c.rerank.top_n == 5
    assert c.claim.ttl == "30m"
    assert c.rerank.model == "42"
    assert c.cron.env_file is None
    assert c.browse.refresh_interval == 0


def test_env_can_create_a_missing_section(cfg_dir: Path) -> None:
    assert with_env(cfg_dir, "", {"TICKET_QUEUE_LOG__KEEP": "7"}).log.keep == 7


def test_env_sets_a_nested_scalar_of_an_underscored_section(cfg_dir: Path) -> None:
    c = with_env(
        cfg_dir,
        "",
        {"TICKET_QUEUE_HOOKS__REFRESH_REPEAT": "2h", "TICKET_QUEUE_TICKETCTL__DEFAULT_SITE": "d"},
    )
    assert c.hooks.refresh_repeat == "2h" and c.ticketctl.default_site == "d"


def test_env_value_failing_validation_names_key_and_variable_not_value(cfg_dir: Path) -> None:
    err = refusal(write(cfg_dir / "config.yaml", ""), {"TICKET_QUEUE_RERANK__TOP_N": "99"})
    assert "rerank.top_n" in err.message and "TICKET_QUEUE_RERANK__TOP_N" in err.message
    assert "99" not in err.message


def test_env_bad_type_refused(cfg_dir: Path) -> None:
    err = refusal(write(cfg_dir / "config.yaml", ""), {"TICKET_QUEUE_RERANK__ENABLED": "yes"})
    assert "rerank.enabled" in err.message


@pytest.mark.parametrize(
    "name",
    [
        "TICKET_QUEUE_BOARDS",
        "TICKET_QUEUE_BOARDS__MAIN__SITE",
        "TICKET_QUEUE_HOOKS__POST_CLAIM",
        "TICKET_QUEUE_HOOKS",
        "TICKET_QUEUE_RERANK__COMMAND",
        "TICKET_QUEUE_RERANK__ENV_ALLOWLIST",
        "TICKET_QUEUE_TICKETCTL__PASS_ENV",
        "TICKET_QUEUE_RERANK",
        "TICKET_QUEUE_HIDDEN__PROJECTS",
    ],
)
def test_structured_config_cannot_come_from_the_environment(cfg_dir: Path, name: str) -> None:
    err = refusal(write(cfg_dir / "config.yaml", ""), {name: "x"})
    assert err.reason == "invalid_config" and name in err.message


@pytest.mark.parametrize(
    "name",
    [
        "TICKET_QUEUE_NOPE",
        "TICKET_QUEUE_",
        "TICKET_QUEUE_RERANK__NOPE",
        "TICKET_QUEUE_rerank__model",
        "TICKET_QUEUE_RERANK__MODEL__X",
        "TICKET_QUEUE_CLAIM____TTL",
        "TICKET_QUEUE_ME__NAME__",
        "TICKET_QUEUE_\u212a",  # Kelvin sign lower-cases to an ASCII k
        "TICKET_QUEUE_REFRESH__MA\u212a_PAGES",
        "TICKET_QUEUE_\u0131",
    ],
)
def test_unknown_environment_names_are_refused(cfg_dir: Path, name: str) -> None:
    err = refusal(write(cfg_dir / "config.yaml", ""), {name: "x"})
    assert err.reason == "invalid_config"


@pytest.mark.parametrize("name", sorted(config_module.ENV_RESERVED))
def test_hook_variables_are_never_config_keys(cfg_dir: Path, name: str) -> None:
    c = with_env(cfg_dir, "", {name: "whatever"})
    assert c.claim.ttl == "72h" and c.env_keys == {}


def test_unrelated_variables_are_ignored(cfg_dir: Path) -> None:
    assert (
        with_env(
            cfg_dir, "", {"PATH": "/x", "TICKET_QUEUEX": "1", "OTHER_TICKET_QUEUE_A": "1"}
        ).env_keys
        == {}
    )


@pytest.mark.parametrize(
    "value",
    ["", "{a: 1}", "[1]", "- x", "&a b", "*a", "!!python/name:os.system", "!x y", ".nan", "a: b"],
)
def test_hostile_environment_values_refused(cfg_dir: Path, value: str) -> None:
    err = refusal(write(cfg_dir / "config.yaml", ""), {"TICKET_QUEUE_RERANK__MODEL": value})
    assert err.reason == "invalid_config"


def test_env_value_error_does_not_echo_value(cfg_dir: Path) -> None:
    err = refusal(
        write(cfg_dir / "config.yaml", ""), {"TICKET_QUEUE_RERANK__MODEL": "{topsecret: 1}"}
    )
    assert "topsecret" not in err.message


def test_env_cannot_hide_an_invalid_parent_in_the_file(cfg_dir: Path) -> None:
    err = refusal(
        write(cfg_dir / "config.yaml", "rerank: 5\n"), {"TICKET_QUEUE_RERANK__MODEL": "m"}
    )
    assert "rerank" in err.message


def test_env_wins_over_dropin_and_file_for_scalars_only(cfg_dir: Path) -> None:
    c = with_env(cfg_dir, "claim: {ttl: 1h, max_ttl: 9d}\n", {"TICKET_QUEUE_CLAIM__TTL": "2h"})
    assert (c.claim.ttl, c.claim.max_ttl) == ("2h", "9d")


# --- precedence -------------------------------------------------------------------------


def make(
    cfg_dir: Path, *, file: str = "", board: str = "", env: dict[str, str] | None = None
) -> Config:
    text = f"{file}\nboards:\n  main:\n    site: s\n    source: {{query: q}}\n{board}"
    return load_config(write(cfg_dir / "config.yaml", text), env=env or {})


def test_precedence_rerank_top_n_all_five_layers(cfg_dir: Path) -> None:
    key = "rerank.top_n"
    c = make(cfg_dir)
    assert c.resolve(key, board="main") == 20  # default
    c = make(cfg_dir, file="rerank: {top_n: 11}")
    assert c.resolve(key, board="main") == 11  # global config
    c = make(cfg_dir, file="rerank: {top_n: 11}", env={"TICKET_QUEUE_RERANK__TOP_N": "9"})
    assert c.resolve(key, board="main") == 9  # environment beats global config
    c = make(
        cfg_dir,
        file="rerank: {top_n: 11}",
        board="    rerank: {top_n: 7}\n",
        env={"TICKET_QUEUE_RERANK__TOP_N": "9"},
    )
    assert c.resolve(key, board="main") == 7  # the board beats the environment
    assert c.resolve(key, board="main", flag=5) == 5  # a flag beats the board
    assert c.resolve(key) == 9  # no board: the environment


def test_precedence_default_site(cfg_dir: Path) -> None:
    key = "ticketctl.default_site"
    c = make(
        cfg_dir,
        file="ticketctl: {default_site: file}",
        env={"TICKET_QUEUE_TICKETCTL__DEFAULT_SITE": "env"},
    )
    assert c.resolve(key) == "env"
    assert c.resolve(key, board="main") == "s"  # the board's own site
    assert c.resolve(key, board="main", flag="flag") == "flag"


def test_precedence_without_a_board_layer(cfg_dir: Path) -> None:
    key = "claim.ttl"
    assert make(cfg_dir).resolve(key, board="main") == "72h"
    assert make(cfg_dir, file="claim: {ttl: 5h}").resolve(key) == "5h"
    assert (
        make(cfg_dir, file="claim: {ttl: 5h}", env={"TICKET_QUEUE_CLAIM__TTL": "6h"}).resolve(key)
        == "6h"
    )
    assert make(cfg_dir).resolve(key, flag="1h") == "1h"


def test_precedence_dropin_beats_file_and_env_beats_dropin(cfg_dir: Path) -> None:
    write(cfg_dir / "config.d" / "a.yaml", "claim: {ttl: 2h}\n")
    assert make(cfg_dir, file="claim: {ttl: 1h}").resolve("claim.ttl") == "2h"
    assert (
        make(cfg_dir, file="claim: {ttl: 1h}", env={"TICKET_QUEUE_CLAIM__TTL": "3h"}).resolve(
            "claim.ttl"
        )
        == "3h"
    )


def test_flag_zero_and_false_are_values_not_absent(cfg_dir: Path) -> None:
    c = make(cfg_dir, file="browse: {refresh_interval: 5s}")
    assert c.resolve("browse.refresh_interval", flag=0) == 0
    assert c.resolve("rerank.enabled", flag=False) is False


@pytest.mark.parametrize(
    ("global_enabled", "board_enabled", "expected"),
    [
        (False, None, False),
        (False, True, False),
        (True, None, True),
        (True, True, True),
        (True, False, False),
        (False, False, False),
    ],
)
def test_rerank_enabled_global_is_a_gate(
    cfg_dir: Path, global_enabled: bool, board_enabled: bool | None, expected: bool
) -> None:
    board = (
        "" if board_enabled is None else f"    rerank: {{enabled: {str(board_enabled).lower()}}}\n"
    )
    c = make(cfg_dir, file=f"rerank: {{enabled: {str(global_enabled).lower()}}}", board=board)
    assert c.rerank_enabled("main") is expected


def test_resolve_unknown_key_raises(cfg_dir: Path) -> None:
    with pytest.raises(AttributeError):
        make(cfg_dir).resolve("claim.nope")


# --- me.name ----------------------------------------------------------------------------


def test_me_name_configured(cfg_dir: Path) -> None:
    assert make(cfg_dir, file="me: {name: dana}").me_name == "dana"


def test_me_name_from_environment(cfg_dir: Path) -> None:
    assert make(cfg_dir, env={"TICKET_QUEUE_ME__NAME": "erin"}).me_name == "erin"


def test_me_name_defaults_to_the_os_user(cfg_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("getpass.getuser", lambda: "o s:user")
    assert make(cfg_dir).me_name == "o_s_user"


def test_me_name_must_match_the_actor_grammar(cfg_dir: Path) -> None:
    err = refusal(write(cfg_dir / "config.yaml", "me: {name: 'a b'}\n"))
    assert "me.name" in err.message


def test_me_name_null_refused(cfg_dir: Path) -> None:
    assert "me.name" in refusal(write(cfg_dir / "config.yaml", "me: {name: ~}\n")).message


# --- round 1 hardening ------------------------------------------------------------------

SENTINEL = "TopSecretSentinel"
HOSTILE_SCALARS = [f"!!bool {SENTINEL}", '!!float ""', f"!!int {SENTINEL}", "!!int 1_000"]


@pytest.mark.parametrize("scalar", HOSTILE_SCALARS)
def test_explicit_core_tag_in_a_file_is_invalid_config(cfg_dir: Path, scalar: str) -> None:
    err = refusal(write(cfg_dir / "config.yaml", f"claim: {{max_failures: {scalar}}}\n"))
    assert err.reason == "invalid_config" and err.exit_code == 2
    assert SENTINEL.lower() not in err.message.lower()


@pytest.mark.parametrize("scalar", HOSTILE_SCALARS)
def test_explicit_core_tag_in_the_environment_is_invalid_config(cfg_dir: Path, scalar: str) -> None:
    err = refusal(write(cfg_dir / "config.yaml", ""), {"TICKET_QUEUE_CLAIM__MAX_FAILURES": scalar})
    assert err.reason == "invalid_config" and err.exit_code == 2
    assert SENTINEL.lower() not in err.message.lower()


def test_unexpected_parser_exception_becomes_the_generic_refusal(
    cfg_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(self: object) -> object:
        raise KeyError(SENTINEL.lower())

    monkeypatch.setattr("ticket_queue.yamlsafe._CoreLoader.get_single_data", boom)
    err = refusal(write(cfg_dir / "config.yaml", "a: 1\n"))
    assert err.reason == "invalid_config"
    assert SENTINEL.lower() not in err.message.lower()


def test_golden_update_variable_is_outside_the_config_prefix() -> None:
    from tests.golden import UPDATE_ENV

    assert not UPDATE_ENV.startswith(config_module.ENV_PREFIX)


def test_quoted_environment_values_keep_indicator_characters(cfg_dir: Path) -> None:
    assert with_env(cfg_dir, "", {"TICKET_QUEUE_ME__NAME": "'@bob'"}).me.name == "@bob"
    assert with_env(cfg_dir, "", {"TICKET_QUEUE_RERANK__MODEL": "'a: b'"}).rerank.model == "a: b"
    assert with_env(cfg_dir, "", {"TICKET_QUEUE_RERANK__MODEL": '"123"'}).rerank.model == "123"


def test_unquoted_indicator_environment_values_are_refused(cfg_dir: Path) -> None:
    for value in ("@bob", "a: b", "123"):
        err = refusal(write(cfg_dir / "config.yaml", ""), {"TICKET_QUEUE_ME__NAME": value})
        assert err.reason == "invalid_config"


BOARD_FILE = "boards:\n  main:\n    site: s\n    source: {query: q}\n    goals_file: g.md\n"


def test_dropin_can_switch_goals_file_to_goals(cfg_dir: Path) -> None:
    write(cfg_dir / "config.yaml", BOARD_FILE)
    write(cfg_dir / "config.d" / "10.yaml", "boards:\n  main: {goals: hi, goals_file: null}\n")
    b = load_config(cfg_dir / "config.yaml", env={}).boards["main"]
    assert b.goals == "hi" and b.goals_file is None


def test_dropin_can_switch_goals_to_goals_file(cfg_dir: Path) -> None:
    write(cfg_dir / "config.yaml", BOARD.replace("source:", "goals: hi\n    source:"))
    write(cfg_dir / "config.d" / "10.yaml", "boards:\n  main: {goals: null, goals_file: g.md}\n")
    b = load_config(cfg_dir / "config.yaml", env={}).boards["main"]
    assert b.goals == "" and b.goals_file == "g.md"


def test_dropin_can_switch_source_query_to_projects_and_back(cfg_dir: Path) -> None:
    write(cfg_dir / "config.yaml", BOARD)
    write(
        cfg_dir / "config.d" / "10.yaml",
        "boards:\n  main:\n    source: {query: null, projects: [PRJ]}\n",
    )
    assert load_config(cfg_dir / "config.yaml", env={}).boards["main"].source.projects == ["PRJ"]
    write(
        cfg_dir / "config.d" / "20.yaml",
        "boards:\n  main:\n    source: {projects: null, query: q2}\n",
    )
    source = load_config(cfg_dir / "config.yaml", env={}).boards["main"].source
    assert source.query == "q2" and source.projects is None


@pytest.mark.parametrize(
    "text",
    [
        "claim: {ttl: null}\n",
        "boards:\n  main: {site: null}\n",
        "boards:\n  main: {weights: null}\n",
        "me: {name: null}\n",
    ],
)
def test_null_elsewhere_is_still_refused(cfg_dir: Path, text: str) -> None:
    write(cfg_dir / "config.yaml", BOARD)
    write(cfg_dir / "config.d" / "10.yaml", text)
    assert refusal(cfg_dir / "config.yaml").reason == "invalid_config"


def test_null_goals_in_the_main_file_is_a_reset_too(cfg_dir: Path) -> None:
    write(cfg_dir / "config.yaml", BOARD.replace("source:", "goals: null\n    source:"))
    assert load_config(cfg_dir / "config.yaml", env={}).boards["main"].goals == ""


def test_unresolvable_descriptor_path_is_refused(
    monkeypatch: pytest.MonkeyPatch, cfg_dir: Path
) -> None:
    path = write(cfg_dir / "config.yaml", "")
    monkeypatch.setattr(inputfile, "fd_path", lambda fd: None)
    err = refusal(path)
    assert err.reason == "unsafe_path" and "location is unknown" in err.message
