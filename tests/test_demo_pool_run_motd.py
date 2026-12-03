# SPDX-License-Identifier: Apache-2.0
"""A whole `demo_pool_run.py run` against a fake broker and a fake board host whose login
prints a message of the day with a password in it before every command's output (as
`SshRunner` receives it, between its markers), and whose probe finds another user's process
with a password in its arguments: neither reaches the console log, the run JSON, the error
JSON or the run's stdout and stderr."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from board_fakes import NOW, probe, terminal
from test_demo_console import ID, DemoHost, FakeFirmware, build_result, reference

from tt_harness import demo_build
from tt_harness.host import run as hw

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "demo_pool_run.py"
SECRET = "hunter2-shared-password"
MOTD = f"Welcome to the board host. Password: {SECRET}\n".encode()
ARGS_SECRET = "s3cr3t-in-argv"


@pytest.fixture(scope="module")
def script():
    spec = importlib.util.spec_from_file_location("demo_pool_run_motd_script", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        del sys.modules[spec.name]


class MotdTransport:
    """`DemoHost` as `SshRunner` receives it: every command's stdout and stderr is the
    login's message of the day, then the command's own output between fresh markers, which
    `Markers.between` takes out again as `SshRunner.run` does; the relay's stream starts
    with the message of the day and its start marker too, in small pieces, which
    `LoginSkip` drops as `_SshDuplex` does (`MotdDuplex`). A failing probe (`probe_fails`)
    ends with status 1 and a traceback of its own; a silent relay never listens."""

    def __init__(self, host: DemoHost, probe_fails=False, relay_silent=False) -> None:
        self.host = host
        self.probe_fails = probe_fails
        self.relay_silent = relay_silent

    def run(self, argv, *, input=None, timeout):
        done = self.host.run(argv, input=input, timeout=timeout)
        if self.probe_fails and list(argv)[:3] == ["python3", "-", "probe"]:
            done = hw.Result(1, b"", PROBE_TRACEBACK)
        markers = hw.Markers.new()
        status = f" {done.returncode}".encode()
        out, code = markers.between(
            MOTD + markers.start + b"\n" + done.stdout + b"\n" + markers.end + status + b"\n"
        )
        err, _ = markers.between(
            MOTD + markers.start + b"\n" + done.stderr + b"\n" + markers.end + b"\n"
        )
        assert code == done.returncode
        return hw.Result(code, out, err)

    def duplex(self, argv):
        return MotdDuplex(self.host.duplex(argv), silent=self.relay_silent)


PROBE_TRACEBACK = b"Traceback (most recent call last):\nOSError: [Errno 5] probe: I/O error\n"
RELAY_FAILS = b"relay: cannot open the UART\n"


class MotdDuplex:
    """The relay as `_SshDuplex` passes it on: the raw stream is the message of the day,
    the start marker, then the relay's bytes; `LoginSkip` drops the first two."""

    def __init__(self, inner, silent: bool) -> None:
        self.inner = inner
        markers = hw.Markers.new()
        self.skip = hw.LoginSkip(markers)
        self.login = MOTD + markers.start + b"\n"  # sent 7 bytes a read: split anywhere
        # A relay that never listens: its one line, then nothing; `_Listening` quotes what
        # it was given in its error, so the login text must not be among it.
        self.silent = RELAY_FAILS if silent else None

    def write(self, data: bytes) -> None:
        self.inner.write(data)

    def read(self, timeout_s: float) -> bytes:
        while self.login:
            raw, self.login = self.login[:7], self.login[7:]
            if passed := self.skip.feed(raw):
                return passed
        if self.silent is not None:
            said, self.silent = self.silent, b""
            return self.skip.feed(said)
        return self.skip.feed(self.inner.read(timeout_s))

    def close(self) -> None:
        self.inner.close()


def _built(tmp_path: Path) -> demo_build.DemoBuildResult:
    built = build_result(tmp_path)
    record = {"bitstream_sha256": hashlib.sha256(built.bitstream.read_bytes()).hexdigest()}
    demo_build.record_path(built.bitstream.parent).write_text(json.dumps(record))
    return built


def _cli():
    expires = (datetime.now(UTC) + timedelta(hours=3)).isoformat()
    calls: list[list[str]] = []

    def call(args):
        calls.append(args)
        if args[0] == "release":
            return {"released": args[1]}
        return {
            "claim_id": "c-1",
            "board": "ps1:pi3",
            "expires": expires,
            "in_use": {"verdict": "idle"},
        }

    return call, calls


OTHER_USER = {
    "pid": 9001,
    "user": "visitor",
    "args": f"/usr/bin/picocom --login-password {ARGS_SECRET} /dev/ttyUSB1",
    "why": ["runs picocom"],
}


@pytest.mark.parametrize(
    "case",
    ["good load", "board busy", "probe fails", "relay silent", "load fails"],
    ids=lambda c: c.replace(" ", "-"),
)
def test_no_login_text_or_process_argument_reaches_any_output(
    script, tmp_path: Path, monkeypatch, capfd, case: str
) -> None:
    monkeypatch.setattr(script, "WORK", tmp_path / "work")
    built = _built(tmp_path)
    monkeypatch.setattr(script, "existing_build", lambda pid, tc: built)
    monkeypatch.setattr(script, "_reference", lambda pid: reference())
    seen = probe(terminals=[terminal(70_000)])
    if case == "board busy":
        seen = probe(terminals=[terminal(70_000)], processes=[OTHER_USER])
    host = DemoHost(FakeFirmware(), probe=seen)
    if case == "load fails":
        host.loader_rc = 1
    call, calls = _cli()
    args = SimpleNamespace(board_id="ps1:pi3", known_hosts=None, toolchain=["vivado"], ids=[ID])
    runner = MotdTransport(
        host, probe_fails=case == "probe fails", relay_silent=case == "relay silent"
    )
    code = script._cmd_run(args, script.Broker(call), runner=runner)
    assert calls[-1] == ["release", "c-1"]

    run_json = script.work_dir(ID) / "run-vivado-1.json"
    doc = json.loads(run_json.read_text())
    if case == "good load":
        assert code == 0 and doc["atspeed"]["verdict"] == "exact"
        log = script.work_dir(ID) / "run-vivado-1" / "console.log"
        assert log.is_file() and b"demo ok" in log.read_bytes()  # the relay's bytes got through
    elif case == "board busy":
        assert code == 2 and "process 9001 (picocom) runs picocom" in doc["error"]
    elif case == "probe fails":
        assert code == 2 and doc["error"].startswith(
            "board busy: the activity check failed: the probe failed with status 1: "
        )
        assert "OSError: [Errno 5] probe: I/O error" in doc["error"]
    elif case == "relay silent":
        assert code == 2 and doc["error"] == (
            "FAILED: RunError: the console relay did not start listening: "
            "'relay: cannot open the UART\\n'"
        )
    else:
        assert code == 2 and "JTAG init failed" in doc["error"]
    captured = capfd.readouterr()
    outputs = {"stdout": captured.out, "stderr": captured.err}
    for path in sorted((tmp_path / "work").rglob("*")):
        if path.is_file():
            outputs[str(path)] = path.read_bytes().decode(errors="replace")
    assert len(outputs) > 2
    for name, text in outputs.items():
        for secret in (SECRET, "Welcome to the board host", ARGS_SECRET, "visitor"):
            assert secret not in text, f"{secret!r} in {name}"
    assert NOW  # the probe's clock (board_fakes)
