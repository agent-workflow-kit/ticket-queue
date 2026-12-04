"""A real process running a ``pre-claim`` hook (issue #46): a SIGINT during the hook."""

from __future__ import annotations

import signal
from pathlib import Path

from .claimhelpers import FakeBins, claim_rows, config_file, good, live
from .helpers import wait_until
from .outboxhelpers import dies
from .preclaimhelpers import single
from .readhelpers import seed_ok
from .test_cmd_claim_process import finish, start


def test_sigint_during_the_hook_kills_its_group_and_writes_no_claim(
    tmp_path: Path, fakebin: FakeBins
) -> None:
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    body = f"echo $$ > {hooks}/leader\nsleep 300 &\necho $! > {hooks}/child\nwait"
    cfg = config_file(tmp_path, single(hooks, body, timeout="60s"))
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    proc = start(["--config", str(cfg), "claim", "AB-1", "--holder", "h"])
    try:
        wait_until("the hook to be running", lambda: (hooks / "child").exists())
        proc.send_signal(signal.SIGINT)
        ((code, _, err),) = finish([proc])
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=30)
    assert code == 130, err
    assert claim_rows() == []
    for name in ("leader", "child"):
        assert dies(int((hooks / name).read_text())), name
