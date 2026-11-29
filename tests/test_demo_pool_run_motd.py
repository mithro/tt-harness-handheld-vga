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
    `Markers.between` takes out again as `SshRunner.run` does; the relay's first bytes are
    the message of the day too, which `_SshDuplex` drops before its start marker (tested
    with a real fake ssh in `test_host_ssh_markers.py`)."""

    def __init__(self, host: DemoHost) -> None:
        self.host = host

    def run(self, argv, *, input=None, timeout):
        done = self.host.run(argv, input=input, timeout=timeout)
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
        return self.host.duplex(argv)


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
    "case", ["good load", "board busy", "load fails"], ids=lambda c: c.replace(" ", "-")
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
    code = script._cmd_run(args, script.Broker(call), runner=MotdTransport(host))
    assert calls[-1] == ["release", "c-1"]

    run_json = script.work_dir(ID) / "run-vivado-1.json"
    doc = json.loads(run_json.read_text())
    if case == "good load":
        assert code == 0 and doc["atspeed"]["verdict"] == "exact"
        log = script.work_dir(ID) / "run-vivado-1" / "console.log"
        assert log.is_file() and b"demo ok" in log.read_bytes()
    elif case == "board busy":
        assert code == 2 and "process 9001 (picocom) runs picocom" in doc["error"]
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
