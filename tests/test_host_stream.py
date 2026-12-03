# SPDX-License-Identifier: Apache-2.0
"""A remote command left running, tried with local commands in place of ssh. Each prints the
markers `SshRunner` has the remote shell print (`run.Markers`) around its own output."""

from __future__ import annotations

import sys

import pytest

from tt_harness.host import run

CHATTY = r"""
import sys
sys.stdout.buffer.write(b'fake-login-banner TTHR listening {"baud": 1}\n\x00\x00')
sys.stdout.buffer.write(START + b'\n')
sys.stdout.buffer.write(b'TTHR listening {"baud": 9600}\n')
sys.stdout.flush()
print('TTHR received {"bytes": 3}')
sys.stdout.buffer.write(b'\n' + END + b' 3\n')
sys.exit(3)
"""


def _stream(script: str) -> run._SshStream:
    markers = run.Markers.new()
    prelude = f"START = {markers.start!r}\nEND = {markers.end!r}\n"
    return run._SshStream([sys.executable, "-c", prelude + script], markers)


def _marked(body: str) -> str:
    return f"import sys\nsys.stdout.buffer.write(START + b'\\n')\nsys.stdout.flush()\n{body}\n"


def test_stream_finds_its_lines_after_the_start_marker_only():
    stream = _stream(CHATTY)
    try:
        # The banner's line, before the start marker, is not read.
        assert stream.expect("listening", 20) == {"baud": 9600}
        assert stream.expect("received", 20) == {"bytes": 3}
        assert stream.wait(20) == 3
    finally:
        stream.kill()


def test_stream_that_ends_without_the_line_is_an_error_with_what_it_said():
    stream = _stream(_marked("print('Traceback: no module named serial')"))
    try:
        with pytest.raises(run.RunError, match="no module named serial"):
            stream.expect("listening", 20)
    finally:
        stream.kill()


def test_stream_never_reports_what_came_before_its_start_marker():
    stream = _stream("print('Password: hunter2-on-the-motd')\nprint('ssh: connect: refused')")
    try:
        with pytest.raises(run.RunError) as e:
            stream.expect("listening", 20)
    finally:
        stream.kill()
    assert "hunter2" not in str(e.value)
    assert "ssh: connect: refused" in str(e.value)  # ssh's own line is kept


def test_stream_with_an_unreadable_line_is_an_error():
    stream = _stream(_marked("print('TTHR listening {oops')"))
    try:
        with pytest.raises(run.RunError, match="unreadable"):
            stream.expect("listening", 20)
    finally:
        stream.kill()


def test_stream_that_stays_silent_times_out_and_can_be_killed():
    stream = _stream("import time; time.sleep(600)")
    try:
        with pytest.raises(run.RunError, match="within"):
            stream.expect("listening", 0.3)
        with pytest.raises(run.RunError, match="did not end"):
            stream.wait(0.1)
    finally:
        stream.kill()
    assert stream.wait(1) != 0
