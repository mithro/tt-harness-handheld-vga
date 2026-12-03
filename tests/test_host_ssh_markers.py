# SPDX-License-Identifier: Apache-2.0
"""`SshRunner` with a fake `ssh` whose login prints a message of the day with a password in
it, on stdout and stderr, before the command runs (as a board host's login may): the line
must reach no result, error, stream or relay output."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from board_fakes import BOARD

from tt_harness.host import run

SECRET = "hunter2-shared-password"
MOTD = f"Welcome to the board host. Password: {SECRET}"

FAKE_SSH = """#!{python}
# A stand-in for ssh: the login's message of the day, then the remote command line (the
# last argument) run by the local shell, as the board host's shell would run it.
import os, sys
sys.stdout.write({motd!r}); sys.stdout.flush()
sys.stderr.write({motd!r}); sys.stderr.flush()
os.execv("/bin/sh", ["sh", "-c", sys.argv[-1]])
"""


@pytest.fixture(params=["\n", ""], ids=["motd-with-newline", "motd-without-newline"])
def runner(request, tmp_path: Path, monkeypatch) -> run.SshRunner:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    ssh = bin_dir / "ssh"
    ssh.write_text(FAKE_SSH.format(python=sys.executable, motd=MOTD + request.param))
    ssh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return run.SshRunner(BOARD)


def test_a_command_returns_only_its_own_output_and_status(runner) -> None:
    done = runner.run(["echo", "hello"], timeout=30)
    assert (done.returncode, done.stdout, done.stderr) == (0, b"hello\n", b"")
    failed = runner.run(["ls", "/nonexistent-tthr-path"], timeout=30)
    assert failed.returncode != 0 and failed.stdout == b""
    assert b"nonexistent-tthr-path" in failed.stderr and SECRET.encode() not in failed.stderr


def test_a_failure_reason_has_no_login_text(runner) -> None:
    with pytest.raises(run.RunError) as e:
        run._must(runner, ["ls", "/nonexistent-tthr-path"], "listing")
    assert "nonexistent-tthr-path" in str(e.value)
    assert SECRET not in str(e.value) and "Welcome" not in str(e.value)


def test_the_activity_check_reports_no_login_text(runner) -> None:
    # The real probe, run here: the UART does not exist, so the board reads busy, with the
    # reasons and notes of the probe alone.
    activity = run.board_activity(BOARD, runner)
    text = " ".join(activity.reasons + activity.notes)
    assert activity.busy and "does not exist" in text
    assert SECRET not in text


def test_a_stream_and_a_relay_pass_on_nothing_from_the_login(runner) -> None:
    stream = runner.start(["ls", "/nonexistent-tthr-path"])
    try:
        with pytest.raises(run.RunError) as e:
            stream.expect("listening", 30)
    finally:
        stream.kill()
    assert "nonexistent-tthr-path" in str(e.value) and SECRET not in str(e.value)

    relay = runner.duplex(["cat"])
    try:
        relay.write(b"ping\n")
        got = b""
        while b"ping\n" not in got:
            chunk = relay.read(10)
            assert chunk, f"nothing more from the relay after {got!r}"
            got += chunk
        assert got == b"ping\n"  # the message of the day is not among the relayed bytes
    finally:
        relay.close()

    broken = runner.duplex(["ls", "/nonexistent-tthr-path"])
    try:
        with pytest.raises(EOFError) as e:
            while True:
                broken.read(10)
    finally:
        broken.close()
    assert "nonexistent-tthr-path" in str(e.value) and SECRET not in str(e.value)
