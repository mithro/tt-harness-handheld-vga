# SPDX-License-Identifier: Apache-2.0
"""The boards the harness loads, by the fpgas.online broker's name, and their claims.

`BOARDS` maps the broker's board id (the one way to name a board: `run-demo --board-id`,
`scripts/demo_pool_run.py run --board-id`) to its host, SSH port and UART. The broker gives
none of these (its `status` and `boards` answers carry the id, condition and in-use verdict
only), so they are here, in one place (docs/arty-boards.md: ps1 pi3, port 10322, the Arty with
USB serial 210319A43AD3).

`Broker` claims and releases a board through the broker's CLI (`BROKER`, `broker_cli`; the one
way the harness reaches the broker; a fake in the tests). `claim` refuses a board whose in-use
check is not "idle" ("in use", or "unknown"). `claimed` is the context of one claim: the claim
before the body, its release on every way out of it; a release that fails, or a claim whose
state is unknown, is a loud WARNING (`warn`) naming the command to settle it by hand.
"""

from __future__ import annotations

import contextlib
import json
import signal
import subprocess
import sys
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime

from tt_harness.host.run import Board

BROKER = ("uvx", "--refresh", "--from", "fpgas-online-mcp@latest", "fpgas-online")
BROKER_TIMEOUT_S = 300.0
CLAIM_MAX_MIN = 240  # the broker's limit

BOARDS = {
    "ps1:pi3": Board(
        host="ps1.fpgas.online",
        port=10322,
        uart="/dev/serial/by-id/usb-Digilent_Digilent_USB_Device_210319A43AD3-if01-port0",
    ),
}
CLAIMS_COMMAND = " ".join((*BROKER, "claims"))
# Signals that end Python without its `finally` blocks; ignored (with SIGINT) while a claim
# is being released.
HELD_SIGNALS = (signal.SIGTERM, signal.SIGHUP)


def release_command(claim_id: str) -> str:
    """The command that releases `claim_id` by hand."""
    return " ".join((*BROKER, "release", claim_id))


class BrokerError(RuntimeError):
    """The broker refused or failed, and no claim of ours is held."""


class ClaimNotReleased(BrokerError):
    """A claim we hold (`claim_id`) could not be released: it is still held."""

    def __init__(self, claim_id: str, why: object) -> None:
        super().__init__(f"the claim {claim_id} was not released: {why}")
        self.claim_id = claim_id
        self.why = why


class ClaimStateUnknown(BrokerError):
    """The broker may or may not hold a claim for us, and its claim_id is not known."""


class BrokerUnanswered(BrokerError):
    """The broker command ended without an answer: killed by a signal, or stopped at
    `BROKER_TIMEOUT_S`. What it did is not known (a claim may have been made)."""


@dataclass(frozen=True)
class Claim:
    claim_id: str
    board: str
    expires: datetime  # UTC

    def left_s(self) -> float:
        return (self.expires - datetime.now(UTC)).total_seconds()


def broker_cli(args: list[str]) -> dict:
    """One broker command (`BROKER` + `args` + `--json`), its JSON answer; `BrokerError`
    when it fails (its own message, capped)."""
    try:
        done = subprocess.run(
            [*BROKER, *args, "--json"],
            capture_output=True,
            text=True,
            timeout=BROKER_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired as e:
        raise BrokerUnanswered(f"the broker command {args[0]} did not end: {e}") from e
    except OSError as e:
        raise BrokerError(f"the broker command {args[0]} could not run: {e}") from e
    if done.returncode < 0:
        name = signal.Signals(-done.returncode).name
        raise BrokerUnanswered(f"the broker command {args[0]} was killed by {name}")
    if done.returncode != 0:
        said = " ".join(done.stderr.split())[-400:]
        raise BrokerError(f"the broker refused {args[0]} (status {done.returncode}): {said}")
    try:
        return json.loads(done.stdout)
    except ValueError as e:
        raise BrokerError(f"the broker's answer to {args[0]} is not JSON: {e}") from e


def _capped(doc: object) -> str:
    return repr(doc)[:400]


class Broker:
    """Claims and releases a board through `call` (`broker_cli`, looked up when called; a
    fake in the tests).

    Once the broker's answer names a claim_id, that claim is ours, and `held` names it
    until it is released: `claim` releases it itself on every way out but returning it (an
    unusable answer, a claim that is not idle or is of another board, Ctrl-C), and returns
    it still `held`, for the caller to release. A release that fails is `ClaimNotReleased`
    (and the claim is no longer `held`: it is the caller's WARNING). Without a claim_id (an
    answer without one, Ctrl-C while the broker was claiming, a broker command killed by a
    signal or stopped at its time limit) the state is `ClaimStateUnknown`."""

    def __init__(self, call=None) -> None:
        self._call = call if call is not None else (lambda args: broker_cli(args))
        self.held: str | None = None

    def claim(self, board: str, purpose: str, minutes: int) -> Claim:
        try:
            doc = self._call(["claim", board, "--purpose", purpose, "--minutes", str(minutes)])
            self.held = _claim_id(doc)
            if self.held is None:
                raise ClaimStateUnknown(
                    f"the broker's claim answer has no claim_id: {_capped(doc)}"
                )
            return _parsed(doc, self.held, board)  # still held: the caller releases it
        except BaseException as e:
            claim_id = self.held
            if claim_id is None:
                if isinstance(e, KeyboardInterrupt):  # its cause: a signal is raised again
                    raise ClaimStateUnknown("interrupted while the broker was claiming") from e
                if isinstance(e, BrokerUnanswered):
                    raise ClaimStateUnknown(str(e)) from e
                raise
            try:
                self.release(claim_id)
            except ClaimNotReleased as r:  # both: why it was released, and why that failed
                raise ClaimNotReleased(
                    claim_id, f"{r.why}; it was being released because {type(e).__name__}: {e}"
                ) from e
            raise

    def release(self, claim_id: str) -> None:
        """Release `claim_id`, with SIGTERM, SIGHUP and Ctrl-C ignored while the broker
        releases it (a second one would stop the release; it ends by `BROKER_TIMEOUT_S`)."""
        try:
            with signals_held():
                self._call(["release", claim_id])
        except Exception as e:
            raise ClaimNotReleased(claim_id, f"{type(e).__name__}: {e}") from e
        except KeyboardInterrupt:
            raise ClaimNotReleased(claim_id, "interrupted while releasing") from None
        finally:
            if self.held == claim_id:
                self.held = None  # released, or the caller's WARNING


@contextlib.contextmanager
def signals_held():
    """SIGTERM, SIGHUP and SIGINT ignored inside (on the main thread; elsewhere signals are
    not delivered anyway), their handlers put back after. The broker's process inherits the
    ignoring."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    old = {sig: signal.signal(sig, signal.SIG_IGN) for sig in (*HELD_SIGNALS, signal.SIGINT)}
    try:
        yield
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)


def _claim_id(doc: object) -> str | None:
    found = doc.get("claim_id") if isinstance(doc, dict) else None
    return found if isinstance(found, str) and found else None


def _parsed(doc: dict, claim_id: str, board: str) -> Claim:
    """The claim the broker's answer describes; `BrokerError` unless it is an idle `board`."""
    try:
        claim = Claim(
            claim_id, str(doc["board"]), datetime.fromisoformat(doc["expires"]).astimezone(UTC)
        )
        verdict = doc["in_use"]["verdict"]
    except (KeyError, TypeError, ValueError) as e:
        raise BrokerError(
            f"the broker's claim answer is unusable ({e!r}): {_capped(doc)}; released"
        ) from e
    if verdict != "idle" or claim.board != board:
        raise BrokerError(
            f"the claim of {board} is for {claim.board!r} with the in-use check "
            f"{verdict!r}, not an idle {board}; released"
        )
    return claim


def warn(text: str) -> None:
    """A warning the operator must act on, on stdout and stderr."""
    line = f"*** WARNING: {text}"
    print(line, flush=True)
    print(line, file=sys.stderr, flush=True)


class NotClaimed(BrokerError):
    """`claimed` got no claim: the broker refused, or the claim's state is unknown (then
    after its WARNING)."""


@contextlib.contextmanager
def claimed(broker: Broker, board_id: str, purpose: str, minutes: int) -> Iterator[Claim]:
    """One claim of `board_id` around the body: `NotClaimed` (the body does not run) when the
    broker refuses or the claim's state is unknown; else the body runs with the claim, and
    the claim is released in a `finally` on every way out of it. A release that fails is a
    WARNING with the command to release it by hand; what the body raised is raised again.

    SIGTERM and SIGHUP are not turned into exceptions here (`scripts/demo_pool_run.py` does
    that for its long runs): one of them during the body ends the process without the
    release, which then expires with the claim's `minutes`."""
    if minutes > CLAIM_MAX_MIN:
        raise NotClaimed(f"a claim of {minutes} min is over the broker's {CLAIM_MAX_MIN}")
    try:
        claim = broker.claim(board_id, purpose, minutes)
    except ClaimNotReleased as e:
        warn(f"{e}. It is still held: release it with `{release_command(e.claim_id)}`")
        raise NotClaimed(str(e)) from e
    except ClaimStateUnknown as e:
        warn(
            f"the state of the claim of {board_id} is unknown ({e}). Check it with "
            f"`{CLAIMS_COMMAND}` and release any claim of ours"
        )
        raise NotClaimed(str(e)) from e
    try:
        yield claim
    finally:
        held = broker.held
        if held is not None:
            try:
                broker.release(held)
                print(f"released {held}", file=sys.stderr, flush=True)
            except ClaimNotReleased as e:
                warn(f"{e}. It is still held: release it with `{release_command(held)}`")
