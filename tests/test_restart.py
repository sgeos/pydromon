"""Restart to upgrade, driven by scripted engines and without sockets.

A restart is tested in three parts. The scheduler drains, ends turns at a safe point
and leaves notes. The daemon's ``restart`` request starts the watch that stops it for
a successor. ``dromon restart`` polls until a daemon with another process id answers.
The successor is a new ``Scheduler`` on the reopened event log, as the started daemon
builds one, since no test here may start a real daemon.
"""

import argparse
import asyncio
import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Coroutine, Iterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, cast

import pytest
from claude_agent_sdk import SdkMcpTool

from dromon import cli, client, daemon, eventlog, exits, fleet, launcher, launchsmoke
from dromon import registry, restart, spawn
from dromon.registry import REGISTRY_DIR_ENV
from dromon.activity import ActivityKind
from dromon.configview import Overrides
from dromon.daemon import Daemon, build_parser, start_successor, successor_args
from dromon.driver import Strategy
from dromon.engine import TurnReport
from dromon.eventlog import EventLog, read_entries, replay
from dromon.lineconfig import LineConfig, McpServer, encode_config
from dromon.model import (
    LineAddress,
    LineConfigured,
    LineCreated,
    LineTurnEnded,
    OperatorAddress,
    OperatorRegistered,
    RestartNoted,
)
from dromon.paths import ProjectPaths, ensure_private_dir, project_paths
from dromon.projectconfig import config_path
from dromon.sealed import SealedStore, store_path
from dromon.protocol import (
    ErrorCode,
    Operation,
    Request,
    Response,
    decode_response,
    encode_request,
    encode_response,
)
from dromon.scheduler import LineSpec, Scheduler

HAIKU = "claude-haiku-5-5"
ANA = OperatorAddress("ana")
ALPHA = LineAddress("alpha")
START = datetime(2026, 10, 27, 9, 0, 0, tzinfo=UTC)


class Scripted:
    """A line engine that waits at a gate, if one is set, then reaches
    ``safe_points`` safe points, at each of which it asks to be redirected, as a
    line's ``SteeredDriver`` does at each of its safe points, then waits at a
    second gate, if one is set, before it reports."""

    def __init__(self, spec: LineSpec, world: "World") -> None:
        self.spec = spec
        self.world = world
        self.session_id = spec.session_id

    async def run_turn(self, prompt: str) -> TurnReport:
        line_id = self.spec.line_id
        self.world.prompts.setdefault(line_id, []).append(prompt)
        self.world.sessions.setdefault(line_id, []).append(self.spec.session_id)
        gates = self.world.gates.get(line_id, [])
        if gates:
            await gates.pop(0).wait()
        reason: str | None = None
        for _ in range(self.world.safe_points):
            reason = self.spec.redirect()
            if reason is not None:
                break
        self.world.reasons.setdefault(line_id, []).append(reason)
        after = self.world.after.get(line_id, [])
        if after:
            await after.pop(0).wait()
        if line_id in self.world.raising:
            raise RuntimeError("the engine ended the turn without a result")
        if line_id in self.world.stopped_for:
            # The engine was asked to end and reports the reason it kept, as one
            # already stopped for another reason keeps that one.
            reason = self.world.stopped_for[line_id]
        subtype = "success" if reason is None else "error_during_execution"
        return TurnReport(subtype, 1, "ok", (), reason, None, "session-1", None, None)


class World:
    """A scheduler over a real event log, which ``restart`` replaces with a
    successor on the reopened log."""

    def __init__(self, path: Path, lines: Sequence[str]) -> None:
        self.path = path
        self.now = START
        self.monotonic = 0.0
        self.safe_points = 1
        self.gates: dict[str, list[asyncio.Event]] = {}
        self.after: dict[str, list[asyncio.Event]] = {}
        self.prompts: dict[str, list[str]] = {}
        self.sessions: dict[str, list[str | None]] = {}
        self.reasons: dict[str, list[str | None]] = {}
        self.raising: set[str] = set()
        """Lines whose engine raises once it has reached its safe points."""
        self.stopped_for: dict[str, str | None] = {}
        """Lines whose engine reports this ``interrupted_for`` though it was asked."""
        self.log = EventLog(path)
        self.scheduler = self._scheduler()
        self.scheduler.ensure_operator("ana")
        for line_id in lines:
            self.scheduler.create_line(line_id, HAIKU, Strategy.SUBSCRIPTION)

    def _scheduler(self) -> Scheduler:
        return Scheduler(
            self.log,
            self.build,
            tick_seconds=0,
            clock=lambda: self.monotonic,
            wall_clock=lambda: self.now,
        )

    def build(self, spec: LineSpec, tools: Sequence[SdkMcpTool[Any]]) -> Scripted:
        del tools
        return Scripted(spec, self)

    def restart(self) -> None:
        """Close the log and start a successor on it, as a restarted daemon does."""
        self.log.close()
        self.log = EventLog(self.path)
        self.scheduler = self._scheduler()
        self.scheduler.recover()

    def endings(self, line_id: str) -> list[str]:
        return [
            entry.text
            for entry in self.scheduler.activity.after(line_id, 0)
            if entry.kind is ActivityKind.TURN_ENDED
        ]

    def notices(self, line_id: str) -> list[str]:
        return [
            entry.text
            for entry in self.scheduler.activity.after(line_id, 0)
            if entry.kind is ActivityKind.NOTICE
        ]


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    target = World(tmp_path / "events.sqlite", ["alpha", "beta"])
    yield target
    target.log.close()


async def until(condition: Callable[[], bool]) -> None:
    """Yield to the loop until ``condition`` holds, within a bounded number of
    passes, so a test that would hang fails instead."""
    for _ in range(4000):
        if condition():
            return
        await asyncio.sleep(0.0005)
    raise AssertionError("the condition never held")


def run(target: World, act: Callable[[], Coroutine[Any, Any, None]]) -> None:
    async def settle() -> None:
        stop = asyncio.Event()
        loop = asyncio.create_task(target.scheduler.run(stop))
        await asyncio.sleep(0)
        await act()
        await target.scheduler.idle()
        stop.set()
        await loop

    asyncio.run(settle())


def restart_notes(target: World) -> list[RestartNoted]:
    return [
        entry.event
        for entry in read_entries(target.path)
        if isinstance(entry.event, RestartNoted)
    ]


async def nothing() -> None:
    pass


def counter(tasks: dict[str, int]) -> Callable[[str], int]:
    """A stand-in for ``Scheduler.kept_tasks`` that reads ``tasks``."""

    def count(line_id: str) -> int:
        return tasks.get(line_id, 0)

    return count


# The scheduler's drain.


def test_interrupt_ends_a_turn_at_a_safe_point_and_the_successor_resumes_it(
    world: World,
) -> None:
    gate = asyncio.Event()
    world.gates["alpha"] = [gate]

    async def act() -> None:
        world.scheduler.send(ANA, ALPHA, "work on it")
        await until(lambda: world.scheduler.running_lines() == ["alpha"])
        running = world.scheduler.begin_restart(restart.Mode.INTERRUPT, "ana", 60)
        assert running == ["alpha"]
        assert world.scheduler.restart_progress() is restart.Outcome.WAITING
        gate.set()
        await until(lambda: not world.scheduler.running_lines())
        assert world.scheduler.restart_progress() is restart.Outcome.READY

    run(world, act)
    assert world.reasons["alpha"] == [restart.REASON]
    assert world.endings("alpha")[-1] == (
        "error_during_execution, ended at a safe point for a daemon restart"
    )
    assert any("asked its turn to end" in text for text in world.notices("alpha"))
    (note,) = restart_notes(world)
    assert note.line_id == "alpha"
    assert note.body == restart.NOTE.format(operator="ana")
    # The draining daemon starts no turn for the note.
    assert len(world.prompts["alpha"]) == 1

    world.restart()
    run(world, nothing)
    assert len(world.prompts["alpha"]) == 2
    assert note.message_id in world.prompts["alpha"][1]
    assert "daemon restart" in world.prompts["alpha"][1]
    assert world.sessions["alpha"] == [None, "session-1"]


def test_wait_lets_a_turn_end_by_itself_and_leaves_no_note(world: World) -> None:
    gate = asyncio.Event()
    world.gates["alpha"] = [gate]

    async def act() -> None:
        world.scheduler.send(ANA, ALPHA, "work on it")
        await until(lambda: world.scheduler.running_lines() == ["alpha"])
        world.scheduler.begin_restart(restart.Mode.WAIT, "ana", 60)
        gate.set()
        await until(lambda: not world.scheduler.running_lines())
        assert world.scheduler.restart_progress() is restart.Outcome.READY

    run(world, act)
    assert world.reasons["alpha"] == [None]
    assert world.endings("alpha") == ["success"]
    assert restart_notes(world) == []


def test_a_drain_starts_no_turn_and_fires_no_wake_until_it_is_abandoned(
    world: World,
) -> None:
    message_id, _ = world.scheduler.schedule_wake("beta", 60, "look again")
    world.now = START + timedelta(seconds=120)
    world.scheduler.begin_restart(restart.Mode.WAIT, "ana", 60)

    async def act() -> None:
        world.scheduler.send(ANA, ALPHA, "hello")

    run(world, act)
    assert world.prompts == {}
    assert world.scheduler.seconds_until_next_wake() is None
    assert world.log.state.scheduled["beta"].message_id == message_id
    assert world.scheduler.restart_progress() is restart.Outcome.READY

    async def abandon() -> None:
        world.scheduler.abandon_restart("a test abandoned it")

    run(world, abandon)
    assert len(world.prompts["alpha"]) == 1
    assert "your scheduled wake, due" in world.prompts["beta"][0]
    assert world.scheduler.restart_status() == {
        "state": "abandoned",
        "mode": "wait",
        "operator": "ana",
        "reason": "a test abandoned it",
    }


def test_a_turn_with_no_safe_point_by_the_deadline_abandons_the_restart(
    world: World,
) -> None:
    gate = asyncio.Event()
    world.gates["alpha"] = [gate]
    world.safe_points = 0

    async def act() -> None:
        world.scheduler.send(ANA, ALPHA, "a long tool call")
        await until(lambda: world.scheduler.running_lines() == ["alpha"])
        world.scheduler.begin_restart(restart.Mode.INTERRUPT, "ana", 30)
        status = world.scheduler.restart_status()
        assert status is not None
        assert (status["state"], status["seconds_left"]) == ("waiting", 30)
        assert status["running"] == ["alpha"]
        world.monotonic = 29.0
        assert world.scheduler.restart_progress() is restart.Outcome.WAITING
        world.monotonic = 30.0
        assert world.scheduler.restart_progress() is restart.Outcome.ABANDONED
        # The turn is not cut. It runs on and ends by itself.
        assert world.scheduler.running_lines() == ["alpha"]
        gate.set()

    run(world, act)
    assert world.endings("alpha") == ["success"]
    status = world.scheduler.restart_status()
    assert status is not None and status["state"] == "abandoned"
    reason = cast(str, status["reason"])
    assert "lines alpha did not end within 30 seconds" in reason
    assert "could not be honoured" in reason
    assert any("was abandoned" in text for text in world.notices("alpha"))
    assert restart_notes(world) == []


def test_a_restart_abandoned_before_the_safe_point_asks_nothing(
    world: World,
) -> None:
    gate = asyncio.Event()
    world.gates["alpha"] = [gate]

    async def act() -> None:
        world.scheduler.send(ANA, ALPHA, "work on it")
        await until(lambda: world.scheduler.running_lines() == ["alpha"])
        world.scheduler.begin_restart(restart.Mode.INTERRUPT, "ana", 60)
        world.scheduler.abandon_restart("a test abandoned it")
        gate.set()

    run(world, act)
    assert world.reasons["alpha"] == [None]
    assert restart_notes(world) == []


def test_a_turn_ended_for_a_restart_then_abandoned_is_told_so_and_woken(
    world: World,
) -> None:
    gate = asyncio.Event()
    after = asyncio.Event()
    world.gates["alpha"] = [gate]
    world.after["alpha"] = [after]

    async def act() -> None:
        world.scheduler.send(ANA, ALPHA, "work on it")
        await until(lambda: world.scheduler.running_lines() == ["alpha"])
        world.scheduler.begin_restart(restart.Mode.INTERRUPT, "ana", 60)
        gate.set()
        await until(lambda: "alpha" in world.reasons)
        # The engine was asked to end, and the restart is abandoned before the
        # turn's report arrives.
        world.scheduler.abandon_restart("a test abandoned it")
        after.set()
        await until(lambda: not world.scheduler.running_lines())
        world.monotonic = 10_000.0

    run(world, act)
    assert world.reasons["alpha"][0] == restart.REASON
    (note,) = restart_notes(world)
    assert note.body == restart.ABANDONED_NOTE.format(operator="ana")
    assert len(world.prompts["alpha"]) == 2
    assert note.message_id in world.prompts["alpha"][1]


def asked_to_end(target: World, abandon: bool = False) -> None:
    """Run one turn of ``alpha`` that a restart in its interrupt mode asks to end,
    abandoning the restart before the report arrives when ``abandon`` is set."""
    gate = asyncio.Event()
    after = asyncio.Event()
    target.gates["alpha"] = [gate]
    target.after["alpha"] = [after]

    async def act() -> None:
        target.scheduler.send(ANA, ALPHA, "work on it")
        await until(lambda: target.scheduler.running_lines() == ["alpha"])
        target.scheduler.begin_restart(restart.Mode.INTERRUPT, "ana", 60)
        gate.set()
        await until(lambda: "alpha" in target.reasons)
        if abandon:
            target.scheduler.abandon_restart("a test abandoned it")
        after.set()
        await until(lambda: not target.scheduler.running_lines())
        target.monotonic = 10_000.0

    run(target, act)
    assert target.reasons["alpha"][0] == restart.REASON


@pytest.mark.parametrize("abandon", [False, True])
def test_a_turn_whose_report_names_another_stop_is_not_woken(
    world: World, abandon: bool
) -> None:
    """**Round 16 review, finding 1.** A Pi turn past ``max_turns`` is aborted, and
    a safe point dispatched after the abort records the restart's ask while the
    report keeps ``max_turns``. A note would wake a line its driver stopped."""
    world.stopped_for["alpha"] = "max_turns"
    asked_to_end(world, abandon=abandon)
    assert world.endings("alpha") == [
        "error_during_execution, interrupted by its driver: max_turns"
    ]
    assert restart_notes(world) == []
    line = world.log.state.lines["alpha"]
    assert not line.failed and line.held_by is None
    if not abandon:
        world.restart()
    run(world, nothing)
    assert len(world.prompts["alpha"]) == 1


@pytest.mark.parametrize("abandon", [False, True])
def test_a_turn_asked_to_end_whose_report_names_no_stop_is_not_woken(
    world: World, abandon: bool
) -> None:
    """Every engine records the restart's interrupt when it keeps none before it, so
    a report that names none was not ended by the restart."""
    world.stopped_for["alpha"] = None
    asked_to_end(world, abandon=abandon)
    assert world.endings("alpha") == ["success"]
    assert restart_notes(world) == []
    if not abandon:
        world.restart()
    run(world, nothing)
    assert len(world.prompts["alpha"]) == 1


def test_a_turn_asked_to_end_that_fails_is_held_and_not_woken(world: World) -> None:
    """A note would clear the failure, as any new mail does, so the failure stands,
    holds the line and asks an operator."""
    world.raising.add("alpha")
    asked_to_end(world)
    assert restart_notes(world) == []
    assert world.endings("alpha")[-1] == "failed"
    line = world.log.state.lines["alpha"]
    assert line.failed and line.held_by is not None
    world.restart()
    run(world, nothing)
    assert len(world.prompts["alpha"]) == 1


def test_the_note_of_a_restart_follows_the_turn_s_recorded_end(world: World) -> None:
    """The note is newer than the turn's end, so a successor replaying the log
    reads the line as reached by new mail."""
    asked_to_end(world)
    events = [entry.event for entry in read_entries(world.path)]
    ended = max(
        index
        for index, event in enumerate(events)
        if isinstance(event, LineTurnEnded) and event.line_id == "alpha"
    )
    noted = next(
        index for index, event in enumerate(events) if isinstance(event, RestartNoted)
    )
    assert noted > ended


def test_a_second_restart_is_refused_while_one_drains(world: World) -> None:
    world.scheduler.begin_restart(restart.Mode.WAIT, "ana", 60)
    with pytest.raises(restart.RestartRefused, match="draining already"):
        world.scheduler.begin_restart(restart.Mode.INTERRUPT, "ana", 60)


def test_a_restart_refuses_to_stop_background_tasks_unless_asked(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    tasks = {"alpha": 2}
    monkeypatch.setattr(world.scheduler, "kept_tasks", counter(tasks))
    with pytest.raises(restart.RestartRefused, match="2 background tasks") as refused:
        world.scheduler.begin_restart(restart.Mode.WAIT, "ana", 60)
    assert "lines alpha" in str(refused.value)
    assert world.scheduler.restart_status() is None
    world.scheduler.begin_restart(restart.Mode.WAIT, "ana", 60, end_tasks=True)
    assert world.scheduler.restart_progress() is restart.Outcome.READY


def test_tasks_that_begin_during_the_drain_abandon_the_restart(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    tasks: dict[str, int] = {}
    monkeypatch.setattr(world.scheduler, "kept_tasks", counter(tasks))
    world.scheduler.begin_restart(restart.Mode.WAIT, "ana", 60)
    tasks["beta"] = 1
    assert world.scheduler.restart_progress() is restart.Outcome.ABANDONED
    status = world.scheduler.restart_status()
    assert status is not None and "lines beta" in cast(str, status["reason"])


def test_a_hibernated_line_is_interrupted_by_a_restart_and_stays_hibernated_after(
    world: World,
) -> None:
    gate = asyncio.Event()
    world.gates["alpha"] = [gate]
    wake_id, _ = world.scheduler.schedule_wake("beta", 600, "later")
    world.scheduler.hibernate("beta")

    async def act() -> None:
        world.scheduler.send(ANA, ALPHA, "work on it")
        await until(lambda: world.scheduler.running_lines() == ["alpha"])
        world.scheduler.hibernate("alpha")
        world.scheduler.begin_restart(restart.Mode.INTERRUPT, "ana", 60)
        gate.set()

    run(world, act)
    assert world.reasons["alpha"] == [restart.REASON]
    world.restart()
    run(world, nothing)
    state = world.log.state
    assert state.lines["alpha"].hibernated and state.lines["beta"].hibernated
    assert state.scheduled["beta"].message_id == wake_id
    # The note waits for the awaken, like any mail of a hibernated line.
    assert len(world.prompts["alpha"]) == 1

    async def awaken() -> None:
        world.scheduler.awaken("alpha")

    run(world, awaken)
    assert len(world.prompts["alpha"]) == 2
    assert "daemon restart" in world.prompts["alpha"][1]


def test_priority_mail_takes_the_safe_point_before_a_restart(world: World) -> None:
    gate = asyncio.Event()
    world.gates["alpha"] = [gate]

    async def act() -> None:
        world.scheduler.send(ANA, ALPHA, "work on it")
        await until(lambda: world.scheduler.running_lines() == ["alpha"])
        world.scheduler.begin_restart(restart.Mode.INTERRUPT, "ana", 60)
        world.scheduler.send(ANA, ALPHA, "stop and look", priority=True)
        gate.set()

    run(world, act)
    (reason,) = world.reasons["alpha"]
    assert reason is not None and reason.startswith("priority mail")
    assert restart_notes(world) == []


# Pure parts.


@pytest.mark.parametrize(
    "value", [0, -1, 3601, 1.5, 30.0, float("nan"), float("inf"), True, "9"]
)
def test_check_wait_refuses_what_is_not_a_bounded_wait(value: object) -> None:
    with pytest.raises(restart.RestartRefused):
        restart.check_wait(value)


def test_check_wait_accepts_the_bounds_and_polls_pass_the_deadline() -> None:
    assert restart.check_wait(restart.MAX_WAIT_SECONDS) == restart.MAX_WAIT_SECONDS
    assert restart.check_wait(1) == 1
    for wait in (1, restart.DEFAULT_WAIT_SECONDS, restart.MAX_WAIT_SECONDS):
        assert restart.polls(wait) * restart.POLL_SECONDS > wait


def test_successor_args_read_back_as_the_same_command_line() -> None:
    given = Overrides(
        operator="ana",
        tick_seconds=0.1,
        max_autonomous_turns=7,
        max_cost_usd=2.5,
        cooldown_seconds=1.0 / 3.0,
    )
    parsed = build_parser().parse_args(successor_args(given, True))
    assert parsed.hold_wakes is True
    assert (
        Overrides(
            operator=parsed.operator,
            tick_seconds=parsed.tick_seconds,
            max_autonomous_turns=parsed.max_autonomous_turns,
            max_cost_usd=parsed.max_cost_usd,
            cooldown_seconds=parsed.cooldown_seconds,
        )
        == given
    )
    assert successor_args(Overrides(), False) == []


def test_start_successor_reports_a_successor_that_does_not_start(
    paths: ProjectPaths,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    started: list[Sequence[str]] = []

    def start(paths: ProjectPaths, args: Sequence[str]) -> int:
        started.append(args)
        return 4242

    monkeypatch.setattr(daemon.client, "start", start)
    assert start_successor(paths, ["--hold-wakes"]) == exits.OK
    assert started == [["--hold-wakes"]]
    assert "the successor is pid 4242" in capsys.readouterr().err

    def fail(paths: ProjectPaths, args: Sequence[str]) -> int:
        raise client.DaemonFailed("the daemon exited with status 1")

    monkeypatch.setattr(daemon.client, "start", fail)
    assert start_successor(paths, []) == exits.FAILURE
    error = capsys.readouterr().err
    assert "did not start: the daemon exited with status 1" in error
    assert "No daemon runs" in error


# The daemon's request.


def respond(target: Daemon, op: str, args: dict[str, object]) -> Response:
    line = (json.dumps({"id": "r", "op": op, "v": 1, "args": args}) + "\n").encode()
    return target.respond(line)


@pytest.fixture
def paths(tmp_path: Path, short_runtime: Path) -> ProjectPaths:
    """The project's paths. Their runtime directory is the shared short one, because
    ``project_paths`` refuses a socket path over macOS's limit, which a runtime
    directory under pytest's own temporary path can pass."""
    return project_paths(tmp_path, short_runtime)


def make_daemon(target: World, paths: ProjectPaths) -> Daemon:
    return Daemon(
        paths,
        target.log,
        "2026-10-27T09:00:00Z",
        target.scheduler,
        command_line=Overrides(tick_seconds=0.5),
        hold_wakes=True,
    )


def test_restart_drains_then_stops_for_a_successor_with_the_same_options(
    world: World, paths: ProjectPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(restart, "POLL_SECONDS", 1e-6)
    target = make_daemon(world, paths)
    gate = asyncio.Event()
    world.gates["alpha"] = [gate]

    async def go() -> None:
        stop = asyncio.Event()
        loop = asyncio.create_task(world.scheduler.run(stop))
        world.scheduler.send(ANA, ALPHA, "work on it")
        await until(lambda: world.scheduler.running_lines() == ["alpha"])
        response = respond(target, "restart", {"operator": "ana", "mode": "interrupt"})
        assert response.ok and response.result is not None
        assert response.result["running"] == ["alpha"]
        assert response.result["mode"] == "interrupt"
        assert response.result["wait_seconds"] == restart.DEFAULT_WAIT_SECONDS
        status = target.status()
        assert cast(dict[str, object], status["restart"])["state"] == "waiting"
        assert "daemon" in status
        gate.set()
        await until(target.stop_requested.is_set)
        stop.set()
        await loop

    asyncio.run(go())
    assert target.successor == ["--tick-seconds", "0.5", "--hold-wakes"]
    assert len(restart_notes(world)) == 1


def test_an_abandoned_restart_does_not_stop_the_daemon(
    world: World, paths: ProjectPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(restart, "POLL_SECONDS", 1e-6)
    target = make_daemon(world, paths)
    gate = asyncio.Event()
    world.gates["alpha"] = [gate]
    world.safe_points = 0

    async def go() -> None:
        stop = asyncio.Event()
        loop = asyncio.create_task(world.scheduler.run(stop))
        world.scheduler.send(ANA, ALPHA, "a long tool call")
        await until(lambda: world.scheduler.running_lines() == ["alpha"])
        response = respond(target, "restart", {"operator": "ana", "wait_seconds": 5})
        assert response.ok
        world.monotonic = 5.0
        await until(lambda: not target._watches)  # pyright: ignore[reportPrivateUsage]
        gate.set()
        await world.scheduler.idle()
        stop.set()
        await loop

    asyncio.run(go())
    assert not target.stop_requested.is_set()
    assert target.successor is None
    status = target.status()
    assert cast(dict[str, object], status["restart"])["state"] == "abandoned"


@pytest.mark.parametrize(
    ("args", "code", "text"),
    [
        ({}, ErrorCode.BAD_REQUEST, "operator"),
        (
            {"operator": "ana", "mode": "now"},
            ErrorCode.BAD_REQUEST,
            "wait or interrupt",
        ),
        ({"operator": "ana", "wait_seconds": 0}, ErrorCode.BAD_REQUEST, "from 1"),
        ({"operator": "ana", "wait_seconds": "9"}, ErrorCode.BAD_REQUEST, "number"),
        ({"operator": "ana", "end_tasks": "yes"}, ErrorCode.BAD_REQUEST, "boolean"),
        ({"operator": "ana", "force": True}, ErrorCode.BAD_REQUEST, "no force"),
        ({"operator": "@ana"}, ErrorCode.REJECTED, ""),
    ],
)
def test_a_bad_restart_is_refused_and_changes_nothing(
    world: World,
    paths: ProjectPaths,
    args: dict[str, object],
    code: ErrorCode,
    text: str,
) -> None:
    target = make_daemon(world, paths)

    async def go() -> Response:
        return respond(target, "restart", args)

    response = asyncio.run(go())
    assert not response.ok and response.error_code is code
    assert text in (response.error_message or "")
    assert world.scheduler.restart_status() is None


def test_a_restart_while_one_drains_is_rejected(
    world: World, paths: ProjectPaths
) -> None:
    target = make_daemon(world, paths)

    async def go() -> tuple[Response, Response]:
        first = respond(target, "restart", {"operator": "ana"})
        second = respond(target, "restart", {"operator": "ana"})
        world.scheduler.abandon_restart("the test is over")
        return first, second

    first, second = asyncio.run(go())
    assert first.ok
    assert second.error_code is ErrorCode.REJECTED
    assert "draining already" in (second.error_message or "")


# dromon restart.


def namespace(**given: object) -> argparse.Namespace:
    values: dict[str, object] = {
        "interrupt": False,
        "wait_seconds": 30,
        "end_tasks": False,
        "operator": "ana",
    }
    values.update(given)
    return argparse.Namespace(**values)


class Daemons:
    """Scripted answers for ``cli.call``: the old daemon's status, its answer to
    ``restart``, then the statuses the polls read."""

    def __init__(self, restarted: dict[str, object], polls: list[object]) -> None:
        self.restarted = restarted
        self.polls = polls
        self.sent: list[tuple[Operation, dict[str, object]]] = []
        self.status_calls = 0

    def __call__(
        self,
        socket: Path,
        operation: Operation,
        args: dict[str, object] | None = None,
        *,
        timeout_seconds: float = client.REQUEST_TIMEOUT_SECONDS,
    ) -> Response:
        del socket, timeout_seconds
        self.sent.append((operation, dict(args or {})))
        if operation is Operation.RESTART:
            return Response("r", ok=True, result=self.restarted)
        self.status_calls += 1
        if self.status_calls == 1:
            return Response("r", ok=True, result=status(1, "a" * 40))
        found = self.polls.pop(0) if self.polls else status(1, "a" * 40)
        if isinstance(found, Exception):
            raise found
        return Response("r", ok=True, result=cast(dict[str, object], found))


def status(
    pid: int, commit: str, state: Mapping[str, object] | None = None
) -> dict[str, object]:
    return {"pid": pid, "daemon": {"commit": commit}, "restart": state}


def test_the_restart_report_names_the_checkout_and_warns_when_it_differs() -> None:
    """Round 14, item 6. The loaded commit and the checkout's, and a warning when
    they differ, as when the checkout moved while the successor started."""
    before = status(1, "a" * 40)
    same = {"pid": 2, "daemon": {"commit": "b" * 40, "checkout_commit": "b" * 40}}
    moved = {"pid": 2, "daemon": {"commit": "b" * 40, "checkout_commit": "c" * 40}}
    said = cli._restarted(before, same)  # pyright: ignore[reportPrivateUsage]
    assert f"Its checkout is at {'b' * 40}" in said
    assert "Warning" not in said
    said = cli._restarted(before, moved)  # pyright: ignore[reportPrivateUsage]
    assert f"Its checkout is at {'c' * 40}" in said
    assert "Warning: the loaded commit differs from the checkout's" in said
    said = cli._restarted(before, status(2, "b" * 40))  # pyright: ignore[reportPrivateUsage]
    assert "Its checkout is at unknown" in said and "Warning" not in said


def no_sleep(seconds: float) -> None:
    del seconds


@pytest.fixture
def cli_paths(paths: ProjectPaths, monkeypatch: pytest.MonkeyPatch) -> ProjectPaths:
    monkeypatch.setattr(cli, "RESTART_POLL_SECONDS", 0.0)
    monkeypatch.setattr(cli, "_preflight", passes)
    monkeypatch.setattr(cli, "_ask_start_context", no_start_context)
    return paths


def no_start_context(paths: ProjectPaths, command: str) -> None:
    """A daemon that gives no start context, so these tests send what they did."""
    del paths, command


def passes(
    argv: Sequence[str],
    runtime_dir: Path | None = None,
    environment: Mapping[str, str] | None = None,
) -> None:
    """A preflight that passes, for the tests of what follows it."""
    del argv, runtime_dir, environment


def test_dromon_restart_waits_for_a_new_pid_and_names_both_commits(
    cli_paths: ProjectPaths,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    daemons = Daemons(
        {"restarting": True, "running": ["alpha"], "pid": 1},
        [
            status(1, "a" * 40, {"state": "waiting"}),
            client.DaemonNotRunning("gone"),
            status(2, "b" * 40),
        ],
    )
    monkeypatch.setattr(cli, "call", daemons)
    code = cli._restart(cli_paths, namespace(interrupt=True))  # pyright: ignore[reportPrivateUsage]
    assert code == exits.OK
    (operation, args) = daemons.sent[1]
    assert operation is Operation.RESTART
    assert args == {"operator": "ana", "mode": "interrupt", "wait_seconds": 30}
    out = capsys.readouterr().out
    assert "draining, with 1 turns running, for at most 30 seconds" in out
    assert f"restarted, pid 2, at commit {'b' * 40}, which was {'a' * 40}" in out


def test_dromon_restart_says_when_the_commit_did_not_change(
    cli_paths: ProjectPaths,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    daemons = Daemons({"restarting": True, "running": []}, [status(2, "a" * 40)])
    monkeypatch.setattr(cli, "call", daemons)
    code = cli._restart(cli_paths, namespace(end_tasks=True))  # pyright: ignore[reportPrivateUsage]
    assert code == exits.OK
    assert daemons.sent[1][1]["end_tasks"] is True
    assert daemons.sent[1][1]["mode"] == "wait"
    assert "the same commit as before" in capsys.readouterr().out


def test_dromon_restart_reports_an_abandoned_restart(
    cli_paths: ProjectPaths,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    abandoned = {"state": "abandoned", "reason": "the turns of lines alpha did not end"}
    daemons = Daemons(
        {"restarting": True, "running": ["alpha"]}, [status(1, "a" * 40, abandoned)]
    )
    monkeypatch.setattr(cli, "call", daemons)
    code = cli._restart(cli_paths, namespace())  # pyright: ignore[reportPrivateUsage]
    assert code == exits.FAILURE
    err = capsys.readouterr().err
    assert "abandoned, so the daemon runs on as before" in err
    assert "lines alpha did not end" in err


def test_dromon_restart_gives_up_once_its_bound_passes(
    cli_paths: ProjectPaths,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "RESTART_POLL_SECONDS", 1000.0)
    monkeypatch.setattr(cli.time, "sleep", no_sleep)
    daemons = Daemons({"restarting": True, "running": []}, [])
    monkeypatch.setattr(cli, "call", daemons)
    code = cli._restart(cli_paths, namespace(wait_seconds=1))  # pyright: ignore[reportPrivateUsage]
    assert code == exits.FAILURE
    assert "no restarted daemon answered" in capsys.readouterr().err
    assert daemons.status_calls >= 2


def test_dromon_restart_refused_by_the_daemon_is_a_failure(
    cli_paths: ProjectPaths,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def refuse(
        socket: Path, operation: Operation, args: dict[str, object] | None = None
    ) -> Response:
        if operation is Operation.STATUS:
            return Response("r", ok=True, result=status(1, "a" * 40))
        return Response(
            "r",
            ok=False,
            error_code=ErrorCode.REJECTED,
            error_message="a restart is draining already",
        )

    monkeypatch.setattr(cli, "call", refuse)
    assert cli._restart(cli_paths, namespace()) == exits.FAILURE  # pyright: ignore[reportPrivateUsage]
    assert "dromon restart: a restart is draining already" in capsys.readouterr().err


def test_dromon_restart_without_a_daemon_reports_not_running(
    cli_paths: ProjectPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    def absent(
        socket: Path, operation: Operation, args: dict[str, object] | None = None
    ) -> Response:
        raise client.DaemonNotRunning("no socket")

    monkeypatch.setattr(cli, "call", absent)
    assert cli._restart(cli_paths, namespace()) == exits.NOT_RUNNING  # pyright: ignore[reportPrivateUsage]


def test_dromon_restart_stops_nothing_when_the_installed_code_does_not_start(
    cli_paths: ProjectPaths,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sent: list[Operation] = []
    checked: list[list[str]] = []

    def record(
        socket: Path, operation: Operation, args: dict[str, object] | None = None
    ) -> Response:
        sent.append(operation)
        if operation is not Operation.STATUS:
            raise AssertionError("only the status may be asked for")
        found = status(1, "a" * 40)
        found["options"] = ["--hold-wakes"]
        return Response("r", ok=True, result=found)

    def refuse(
        argv: Sequence[str],
        runtime_dir: Path | None = None,
        environment: Mapping[str, str] | None = None,
    ) -> str:
        del environment
        assert runtime_dir == cli_paths.runtime_dir
        checked.append(list(argv))
        return "status 1: SyntaxError"

    monkeypatch.setattr(cli, "call", record)
    monkeypatch.setattr(cli, "_preflight", refuse)
    assert cli._restart(cli_paths, namespace()) == exits.FAILURE  # pyright: ignore[reportPrivateUsage]
    assert sent == [Operation.STATUS]
    assert checked and checked[0][-3:] == ["--hold-wakes", "--check", "--check-engines"]
    assert "was not stopped: status 1: SyntaxError" in capsys.readouterr().err


def test_the_preflight_reports_a_failing_and_a_passing_command() -> None:
    failing = (
        sys.executable,
        "-c",
        "import sys; print('broken', file=sys.stderr); sys.exit(3)",
    )
    assert cli._preflight(failing) == "status 3: broken"  # pyright: ignore[reportPrivateUsage]
    assert cli._preflight((sys.executable, "-c", "pass")) is None  # pyright: ignore[reportPrivateUsage]
    missing = cli._preflight(("/nonexistent/python",))  # pyright: ignore[reportPrivateUsage]
    assert missing is not None


def test_the_restart_subcommand_parses_its_options() -> None:
    parsed = cli.build_parser().parse_args(
        ["restart", "--interrupt", "--wait-seconds", "12", "--end-tasks"]
    )
    assert (parsed.interrupt, parsed.wait_seconds, parsed.end_tasks) == (
        True,
        12,
        True,
    )
    assert type(parsed.wait_seconds) is int
    plain = cli.build_parser().parse_args(["restart"])
    assert (plain.interrupt, plain.wait_seconds) == (
        False,
        restart.DEFAULT_WAIT_SECONDS,
    )


# Over the wire. The live check of 2026-10-27 found ``dromon restart`` failing at
# once, because its wait went out as a float, and its status read failing once the
# daemon's event-log rate was a fraction. The tests above give ``cli.call`` scripted
# answers, so neither reached the codec.


def test_dromon_restart_crosses_the_wire_to_a_daemon_whose_rates_are_known(
    world: World,
    paths: ProjectPaths,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(restart, "POLL_SECONDS", 1e-6)
    monkeypatch.setattr(cli, "RESTART_POLL_SECONDS", 0.0)
    monkeypatch.setattr(cli, "_preflight", passes)
    target = make_daemon(world, paths)
    world.monotonic = 67.0
    events = world.log.last_seq - world.log.opened_seq
    assert events * 3600 % 67 != 0, "the rate must have a fraction"
    sent: list[Operation] = []

    def wire(
        socket: Path,
        operation: Operation,
        args: dict[str, object] | None = None,
        *,
        timeout_seconds: float = client.REQUEST_TIMEOUT_SECONDS,
    ) -> Response:
        del socket, timeout_seconds
        sent.append(operation)
        request = encode_request(Request(f"w{len(sent)}", operation, dict(args or {})))
        response = decode_response(encode_response(target.respond(request)))
        if operation is Operation.RESTART:
            # The successor answers from here on, under another process id.
            monkeypatch.setattr(os, "getpid", lambda: 4242)
        return response

    monkeypatch.setattr(cli, "call", wire)

    async def go() -> int:
        stop = asyncio.Event()
        loop = asyncio.create_task(world.scheduler.run(stop))
        code = cli._restart(target.paths, namespace(wait_seconds=600))  # pyright: ignore[reportPrivateUsage]
        await until(target.stop_requested.is_set)
        stop.set()
        await loop
        return code

    assert asyncio.run(go()) == exits.OK
    assert sent[:3] == [Operation.STATUS, Operation.START_CONTEXT, Operation.RESTART]
    out = capsys.readouterr().out
    assert "for at most 600 seconds" in out
    assert "restarted, pid 4242" in out


def test_a_response_that_cannot_be_encoded_becomes_an_internal_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    class Writer:
        def __init__(self) -> None:
            self.data = bytearray()

        def write(self, data: bytes) -> None:
            self.data.extend(data)

        async def drain(self) -> None:
            return None

    writer = Writer()
    response = Response("r-1", ok=True, result={"rate": 0.5})
    asyncio.run(daemon._write(cast(asyncio.StreamWriter, writer), response))  # pyright: ignore[reportPrivateUsage]
    answer = decode_response(bytes(writer.data))
    assert (answer.request_id, answer.ok) == ("r-1", False)
    assert answer.error_code is ErrorCode.INTERNAL
    assert "result.rate is a float" in (answer.error_message or "")
    assert "could not be encoded" in capsys.readouterr().err


# The preflight. ``dromon restart`` runs the installed daemon's start checks in a
# process of their own, against the project file and a copy of the event log, before
# it asks the running daemon for anything that stops it. The incident of 2026-10-31
# was a project the new code refused only because of lines that were in the log and
# not in the file, which no check of the file alone could see. These tests use a
# contradiction of the same kind, a line whose model the log and the file disagree
# on, which neither the file nor the log shows alone.


CONTRADICTING: Final = 'version = 1\n[lines.alpha]\nmodel = "claude-opus-5-5"\n'
"""A project file that gives ``alpha`` another model than the log does."""

AGREEING: Final = (
    'version = 1\n[lines.alpha]\nmodel = "claude-haiku-5-5"\n'
    '[lines.gamma]\nmodel = "claude-haiku-5-5"\n'
)
"""A project file that agrees with the log and declares a new line ``gamma``, which
a start would create and a check creates only in its copy."""


@pytest.fixture
def live(paths: ProjectPaths) -> Iterator[World]:
    """A running daemon's world, whose log is the project's own event log."""
    ensure_private_dir(paths.state_dir)
    target = World(paths.event_log, ["alpha"])
    yield target
    target.log.close()


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def leftovers(paths: ProjectPaths) -> list[str]:
    return sorted(
        p.name
        for p in paths.runtime_dir.iterdir()
        if p.name.startswith(restart.CHECK_PREFIX)
    )


def aged(directory: Path, seconds: float) -> Path:
    """Make ``directory``, dated ``seconds`` ago."""
    directory.mkdir(mode=0o700)
    then = time.time() - seconds
    os.utime(directory, (then, then))
    return directory


def schema_of(path: Path) -> tuple[list[tuple[str, str]], int]:
    connection = sqlite3.connect(path)
    try:
        found = connection.execute(
            "SELECT name, sql FROM sqlite_schema WHERE sql IS NOT NULL ORDER BY name"
        ).fetchall()
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        return found, version
    finally:
        connection.close()


def test_a_snapshot_copies_in_ranges_and_keeps_the_schema_exact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Audit's finding P1. The copy holds the live log's read lock one range at a
    time, so the daemon's commits wait for a range, not for the whole copy."""
    source = tmp_path / "events.sqlite"
    world = World(source, [f"line{n}" for n in range(10)])
    world.log.close()
    pauses: list[float] = []
    monkeypatch.setattr(eventlog.time, "sleep", pauses.append)
    copy = tmp_path / "copy.sqlite"
    eventlog.snapshot(source, copy, rows=3, pause_seconds=0.25)
    assert len(pauses) > 3 and set(pauses) == {0.25}
    assert replay(copy) == replay(source)
    assert read_entries(copy) == read_entries(source)
    assert schema_of(copy) == schema_of(source)
    assert stat.S_IMODE(copy.stat().st_mode) == 0o600
    with EventLog(copy) as reopened:
        reopened.append(OperatorRegistered("zed"))
        assert reopened.last_seq == len(read_entries(source)) + 1
    connection = sqlite3.connect(copy)
    try:
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            connection.execute("DELETE FROM events")
    finally:
        connection.close()


def test_a_snapshot_finishes_while_the_daemon_writes_and_leaves_its_writes_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The source is written between every two ranges, as a busy daemon writes. A
    backup would start again at each write. The copy holds the log as it stood when
    the copy began, and finishes."""
    source = tmp_path / "events.sqlite"
    world = World(source, [f"line{n}" for n in range(10)])
    before = read_entries(source)
    written: list[str] = []

    def daemon_writes(seconds: float) -> None:
        del seconds
        line_id = f"during{len(written)}"
        world.scheduler.create_line(line_id, HAIKU, Strategy.SUBSCRIPTION)
        written.append(line_id)

    monkeypatch.setattr(eventlog.time, "sleep", daemon_writes)
    copy = tmp_path / "copy.sqlite"
    try:
        eventlog.snapshot(source, copy, rows=2)
    finally:
        world.log.close()
    assert len(written) >= len(before) // 2
    assert read_entries(copy) == before
    assert len(read_entries(source)) > len(before)
    assert not set(written) & set(replay(copy).lines)


def test_a_snapshot_copies_a_table_a_later_version_adds_whole(
    tmp_path: Path,
) -> None:
    source = tmp_path / "events.sqlite"
    world = World(source, ["alpha"])
    world.log.close()
    connection = sqlite3.connect(source)
    try:
        connection.execute('CREATE TABLE "odd ""name""" (x INTEGER)')
        connection.executemany('INSERT INTO "odd ""name""" VALUES (?)', [(1,), (2,)])
        connection.commit()
    finally:
        connection.close()
    copy = tmp_path / "copy.sqlite"
    eventlog.snapshot(source, copy)
    assert schema_of(copy) == schema_of(source)
    connection = sqlite3.connect(copy)
    try:
        found = connection.execute('SELECT x FROM "odd ""name""" ORDER BY x').fetchall()
    finally:
        connection.close()
    assert found == [(1,), (2,)]
    assert read_entries(copy) == read_entries(source)


def test_a_snapshot_copies_at_least_one_row_at_a_time(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="at least one row"):
        eventlog.snapshot(tmp_path / "a", tmp_path / "b", rows=0)
    with pytest.raises(ValueError, match="at least one row"):
        eventlog.snapshot(tmp_path / "a", tmp_path / "b", max_bytes=0)


def test_a_snapshot_attaches_the_live_log_read_only(tmp_path: Path) -> None:
    """Another connection holds the live log's write lock, as a daemon in the
    middle of a commit does. Attached read-only, the source takes no part in the
    copy's own ``BEGIN IMMEDIATE``, so the copy goes on. Attached without
    ``mode=ro``, that transaction would wait for the source's write lock, and here
    fail as locked, as was observed on 2026-10-31."""
    source = tmp_path / "events.sqlite"
    world = World(source, ["alpha"])
    world.log.close()
    holder = sqlite3.connect(source, isolation_level=None)
    try:
        holder.execute("BEGIN IMMEDIATE")
        started = time.monotonic()
        eventlog.snapshot(source, tmp_path / "copy.sqlite")
        assert time.monotonic() - started < 4.0
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert read_entries(tmp_path / "copy.sqlite") == read_entries(source)


def test_a_snapshot_range_is_bounded_by_bytes_as_well_as_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A body may be up to 1 MiB, so a count of rows alone would not bound how long
    a range holds the lock. A range stops at the event that reaches the byte bound,
    and always takes one."""
    source = tmp_path / "events.sqlite"
    world = World(source, [f"line{n}" for n in range(5)])
    world.log.close()
    events = len(read_entries(source))
    pauses: list[float] = []
    monkeypatch.setattr(eventlog.time, "sleep", pauses.append)
    eventlog.snapshot(source, tmp_path / "one.sqlite", max_bytes=1)
    assert len(pauses) == events
    pauses.clear()
    eventlog.snapshot(source, tmp_path / "all.sqlite")
    assert len(pauses) == 1
    assert read_entries(tmp_path / "one.sqlite") == read_entries(source)
    assert read_entries(tmp_path / "all.sqlite") == read_entries(source)


def test_a_sweep_removes_old_check_directories_and_nothing_else(
    tmp_path: Path,
) -> None:
    """Audit's finding P2."""
    old = aged(tmp_path / f"{restart.CHECK_PREFIX}old", restart.CHECK_SECONDS + 5)
    (old / "events.sqlite").write_text("a copy")
    then = time.time() - restart.CHECK_SECONDS - 5
    os.utime(old, (then, then))
    young = aged(tmp_path / f"{restart.CHECK_PREFIX}young", 1)
    other = aged(tmp_path / "keep-me", restart.CHECK_SECONDS + 5)
    plain = tmp_path / f"{restart.CHECK_PREFIX}file"
    plain.write_text("not a directory")
    target = aged(tmp_path / "target", restart.CHECK_SECONDS + 5)
    link = tmp_path / f"{restart.CHECK_PREFIX}link"
    link.symlink_to(target)
    assert restart.sweep_checks(tmp_path, restart.CHECK_SECONDS) == 1
    assert not old.exists()
    assert young.exists() and other.exists() and plain.exists()
    assert link.is_symlink() and target.exists()
    assert restart.sweep_checks(tmp_path, None) == 1
    assert not young.exists()
    assert restart.sweep_checks(tmp_path / "absent", None) == 0


def test_a_check_sweeps_what_a_killed_check_left(
    live: World, paths: ProjectPaths
) -> None:
    config_path(paths.state_dir).write_text(AGREEING)
    ensure_private_dir(paths.runtime_dir)
    killed = aged(
        paths.runtime_dir / f"{restart.CHECK_PREFIX}killed", restart.CHECK_SECONDS + 5
    )
    running = aged(paths.runtime_dir / f"{restart.CHECK_PREFIX}running", 1)
    assert daemon.run(paths, check_only=True) == exits.OK
    assert not killed.exists()
    assert running.exists()


def test_a_check_writes_nothing_in_the_operator_s_fleet_index(
    live: World,
    paths: ProjectPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A start makes the fleet index, and a check does not, as it registers nothing
    in the open-federation registry. The entry is written by
    ``fleet_registration``, which a check returns before, and which needs the
    process table, which an agent sandbox denies, so the entry is not asserted
    here."""
    registry_dir = tmp_path / "registry"
    monkeypatch.setenv(REGISTRY_DIR_ENV, str(registry_dir))
    config_path(paths.state_dir).write_text(AGREEING)
    assert daemon.run(paths, check_only=True) == exits.OK
    assert not fleet.index_directory(registry_dir).exists()

    async def no_serve(target: Daemon) -> None:
        del target

    live.log.close()
    monkeypatch.setattr(daemon, "serve", no_serve)
    monkeypatch.setattr(daemon, "environment_reading_works", lambda: False)
    assert daemon.run(paths) == exits.OK
    assert fleet.index_directory(registry_dir).is_dir()
    live.log = EventLog(paths.event_log)


def test_a_daemon_given_a_registry_directory_registers_there_only(
    paths: ProjectPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 14, item 7, decided by ops for the operator's review. A daemon given
    ``DROMON_REGISTRY_DIR`` makes the index there and leaves the default one
    untouched, since the override is an isolation boundary that every test relies
    on. A client given the same override finds it."""
    default = tmp_path / "home" / ".local" / "state" / "dromon" / "registry"
    monkeypatch.setattr(registry, "default_directory", lambda: default)
    given = tmp_path / "given"
    monkeypatch.setenv(REGISTRY_DIR_ENV, str(given))

    async def no_serve(target: Daemon) -> None:
        assert target.registry_dir == given

    monkeypatch.setattr(daemon, "serve", no_serve)
    monkeypatch.setattr(daemon, "environment_reading_works", lambda: False)
    assert daemon.run(paths) == exits.OK
    assert fleet.index_directory(given).is_dir()
    assert not default.exists()


def test_a_start_sweeps_every_check_directory(
    paths: ProjectPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_serve(target: Daemon) -> None:
        del target

    monkeypatch.setattr(daemon, "serve", no_serve)
    monkeypatch.setattr(daemon, "environment_reading_works", lambda: False)
    ensure_private_dir(paths.runtime_dir)
    young = aged(paths.runtime_dir / f"{restart.CHECK_PREFIX}young", 1)
    assert daemon.run(paths) == exits.OK
    assert not young.exists()


def test_a_preflight_that_times_out_sweeps_its_copy(
    paths: ProjectPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    ensure_private_dir(paths.runtime_dir)
    left = aged(paths.runtime_dir / f"{restart.CHECK_PREFIX}left", 1)

    def slow(*args: object, **kwargs: object) -> object:
        raise subprocess.TimeoutExpired("dromond", restart.CHECK_SECONDS)

    monkeypatch.setattr(spawn, "run", slow)
    found = cli._preflight(["dromond"], paths.runtime_dir)  # pyright: ignore[reportPrivateUsage]
    assert found is not None and "timed out" in found
    assert not left.exists()


def test_the_check_refuses_what_only_the_log_contradicts_and_writes_nothing(
    live: World, paths: ProjectPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path(paths.state_dir).write_text(CONTRADICTING)
    ensure_private_dir(paths.runtime_dir)
    lock = daemon.acquire_lock(paths.lock)
    paths.socket.write_text("the old daemon's socket")
    before = digest(paths.event_log)
    try:
        code = daemon.run(paths, check_only=True)
    finally:
        os.close(lock)
    assert code == exits.FAILURE
    err = capsys.readouterr().err
    assert "dromond: line alpha runs claude-haiku-5-5" in err
    assert digest(paths.event_log) == before
    assert paths.socket.read_text() == "the old daemon's socket"
    assert leftovers(paths) == []


def test_the_check_passes_and_leaves_the_log_as_it_was(
    live: World, paths: ProjectPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path(paths.state_dir).write_text(AGREEING)
    before = digest(paths.event_log)
    assert daemon.run(paths, check_only=True) == exits.OK
    err = capsys.readouterr().err
    assert daemon.CHECK_PASSED in err
    # Round 16 review, finding 2. As it ends, the check says whether the live
    # snapshot is still the one it held, and this log has none.
    assert "dromond: there is still no snapshot a start would use" in err
    assert digest(paths.event_log) == before
    assert "gamma" not in replay(paths.event_log).lines
    assert leftovers(paths) == []


LIVE_ENV_VALUE: Final = "live-token-value"
ROTATED_ENV_VALUE: Final = "rotated-token-value"
SEALED_PROJECT: Final = (
    'version = 1\n[lines.alpha]\nmodel = "claude-haiku-5-5"\n'
    "[lines.alpha.mcp_servers.search]\n"
    f'command = "search-mcp"\nenv = {{ TOKEN = "{ROTATED_ENV_VALUE}" }}\n'
)
"""A project file that gives ``alpha`` another sealed value than the live log holds,
so a check reconfigures ``alpha`` in its copy and seals the new value."""


def search_config(token: str) -> LineConfig:
    return LineConfig(
        mcp_servers=(
            (
                "search",
                McpServer("stdio", command="search-mcp", env=(("TOKEN", token),)),
            ),
        )
    )


def test_the_check_never_writes_the_live_sealed_store(
    live: World, paths: ProjectPaths
) -> None:
    """Audit's finding G1c. The check's copy of the log reconfigures ``alpha``, which
    in a writing store would keep the new value and prune the live one, which the
    live log still names. The live store must stay as it was, byte for byte."""
    live.scheduler.configure_line("alpha", search_config(LIVE_ENV_VALUE))
    store = store_path(paths.event_log)
    before = store.read_bytes()
    config_path(paths.state_dir).write_text(SEALED_PROJECT)
    assert daemon.run(paths, check_only=True) == exits.OK
    assert store.read_bytes() == before
    assert [
        p.name for p in paths.state_dir.iterdir() if p.name.startswith(store.name)
    ] == [store.name]
    kept = {value for _, value in SealedStore(store).read().values()}
    assert kept == {LIVE_ENV_VALUE}
    assert leftovers(paths) == []


def test_a_start_reports_each_line_configured_before_sealing(
    paths: ProjectPaths,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    async def no_serve(target: Daemon) -> None:
        del target

    monkeypatch.setattr(daemon, "serve", no_serve)
    monkeypatch.setattr(daemon, "environment_reading_works", lambda: False)
    ensure_private_dir(paths.state_dir)
    with EventLog(paths.event_log) as log:
        log.append(LineCreated("alpha", HAIKU, Strategy.SUBSCRIPTION.value))
        log.append(
            LineConfigured("alpha", encode_config(search_config(LIVE_ENV_VALUE)))
        )
    assert daemon.run(paths) == exits.OK
    err = capsys.readouterr().err
    assert "line alpha's configuration holds 1 literal" in err
    assert LIVE_ENV_VALUE not in err


def test_the_check_of_a_project_with_no_log_yet_passes(
    paths: ProjectPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    ensure_private_dir(paths.state_dir)
    config_path(paths.state_dir).write_text(AGREEING)
    assert daemon.run(paths, check_only=True) == exits.OK
    assert not paths.event_log.exists()
    assert daemon.CHECK_PASSED in capsys.readouterr().err


def test_a_log_the_new_code_cannot_read_is_refused_in_its_own_words(
    paths: ProjectPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    ensure_private_dir(paths.state_dir)
    paths.event_log.write_bytes(b"not a database at all, but long enough" * 40)
    assert daemon.run(paths, check_only=True) == exits.FAILURE
    assert "dromond:" in capsys.readouterr().err
    assert leftovers(paths) == []


def test_the_status_names_the_options_a_successor_and_a_preflight_take(
    world: World, paths: ProjectPaths
) -> None:
    target = make_daemon(world, paths)
    assert target.status()["options"] == ["--tick-seconds", "0.5", "--hold-wakes"]


def test_the_preflight_runs_the_daemon_s_check_with_the_running_options(
    paths: ProjectPaths,
) -> None:
    argv = cli._preflight_argv(paths, ["--tick-seconds", "0.5"])  # pyright: ignore[reportPrivateUsage]
    assert argv == [
        sys.executable,
        "-m",
        "dromon.daemon",
        "--project",
        str(paths.root),
        "--runtime-dir",
        str(paths.runtime_dir),
        "--tick-seconds",
        "0.5",
        "--check",
        "--check-engines",
    ]
    assert cli._options_of({"options": ["--hold-wakes", 3]}) == []  # pyright: ignore[reportPrivateUsage]
    assert cli._options_of({"options": "--hold-wakes"}) == []  # pyright: ignore[reportPrivateUsage]
    assert cli._options_of({}) == []  # pyright: ignore[reportPrivateUsage]
    assert cli._options_of({"options": ["--hold-wakes"]}) == ["--hold-wakes"]  # pyright: ignore[reportPrivateUsage]


def test_the_daemon_gives_its_interpreter_and_start_variables_on_the_client_socket(
    world: World, paths: ProjectPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 14, item 6. The successor runs on the daemon's interpreter with the
    daemon's environment, so the preflight asks for both."""
    target = make_daemon(world, paths)
    monkeypatch.setenv(REGISTRY_DIR_ENV, "/elsewhere/registry")
    monkeypatch.delenv("SSH_AUTH_SOCK", raising=False)
    response = target.respond(encode_request(Request("c", Operation.START_CONTEXT, {})))
    assert response.ok and response.result is not None
    assert response.result == {
        "interpreter": sys.executable,
        "environment": {REGISTRY_DIR_ENV: "/elsewhere/registry", "SSH_AUTH_SOCK": None},
        "secret_names": [],
    }
    refused = target.respond(
        encode_request(Request("d", Operation.START_CONTEXT, {"extra": "x"}))
    )
    assert not refused.ok
    # Neither the status nor any agent tool carries it.
    status = target.status()
    assert "interpreter" not in status and "environment" not in status


NONCE = "0f" * 32


HEX_RUN = r"[0-9a-f]{64}"
"""Any run of 64 hexadecimal digits, which a digest would be."""


def test_the_daemon_answers_only_whether_each_secret_agrees(
    world: World, paths: ProjectPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 16, item 6, and the review of 16de365. The daemon lists the granted
    names, and for the client's digests answers only same, differs or not granted,
    so neither a value nor a digest that could test a guess offline leaves it."""
    target = make_daemon(world, paths)
    target.line_secrets.update({"alpha": ("TOKEN_B", "TOKEN_A"), "beta": ("TOKEN_A",)})
    monkeypatch.setenv("TOKEN_A", "first-secret-value")
    monkeypatch.delenv("TOKEN_B", raising=False)
    monkeypatch.setenv("OTHER", "not-granted-value")
    plain = target.respond(encode_request(Request("d", Operation.START_CONTEXT, {})))
    assert plain.result is not None and "secrets" not in plain.result
    assert plain.result["secret_names"] == ["TOKEN_A", "TOKEN_B"]
    theirs = {
        "TOKEN_A": restart.secret_digest(NONCE, "first-secret-value"),
        "TOKEN_B": restart.secret_digest(NONCE, "exported-since"),
        "OTHER": restart.secret_digest(NONCE, "not-granted-value"),
    }
    asked = Request("c", Operation.START_CONTEXT, {"nonce": NONCE, "secrets": theirs})
    response = target.respond(encode_request(asked))
    assert response.ok and response.result is not None
    assert response.result["secrets"] == {
        "TOKEN_A": "same",
        "TOKEN_B": "differs",
        "OTHER": "not_granted",
    }
    encoded = encode_response(response).decode()
    assert "first-secret-value" not in encoded and "not-granted-value" not in encoded
    assert re.search(HEX_RUN, encoded) is None


@pytest.mark.parametrize(
    ("daemon_value", "shell_value", "verdict"),
    [
        ("old-value", "new-value", restart.SecretVerdict.DIFFERS),
        ("old-value", None, restart.SecretVerdict.DIFFERS),
        (None, "new-value", restart.SecretVerdict.DIFFERS),
        ("same-value", "same-value", restart.SecretVerdict.SAME),
        (None, None, restart.SecretVerdict.SAME),
    ],
)
def test_each_verdict_follows_both_values(
    daemon_value: str | None, shell_value: str | None, verdict: restart.SecretVerdict
) -> None:
    held = {} if daemon_value is None else {"API_TOKEN": daemon_value}
    theirs = {"API_TOKEN": restart.secret_digest(NONCE, shell_value)}
    granted = {"alpha": ("API_TOKEN",)}
    found = restart.compare_secrets(theirs, granted, held, NONCE)
    assert found == {"API_TOKEN": verdict}
    # A name no line is granted is never compared, whatever both sides hold.
    assert restart.compare_secrets(theirs, {}, held, NONCE) == {
        "API_TOKEN": restart.SecretVerdict.NOT_GRANTED
    }


GOOD_DIGEST = "ab" * 32

COMPARED = {"API_TOKEN": GOOD_DIGEST}
"""A granted name, so a nonce that passed the check would reach ``bytes.fromhex``."""

BAD_START_CONTEXTS: Final[list[dict[str, object]]] = [
    {"nonce": "0f" * 16, "secrets": COMPARED},
    {"nonce": "a" * 33, "secrets": COMPARED},
    {"nonce": "a" * 63, "secrets": COMPARED},
    {"nonce": "a" * 65, "secrets": COMPARED},
    {"nonce": "a" * 127, "secrets": COMPARED},
    {"nonce": "0F" * 32, "secrets": COMPARED},
    {"nonce": "zz" * 32, "secrets": COMPARED},
    {"nonce": 3, "secrets": COMPARED},
    {"nonce": NONCE},
    {"secrets": {}},
    {"nonce": NONCE, "secrets": {}, "extra": "x"},
    {"nonce": NONCE, "secrets": []},
    {"nonce": NONCE, "secrets": {"1A": None}},
    {"nonce": NONCE, "secrets": {"A-B": None}},
    {"nonce": NONCE, "secrets": {"A\nB": None}},
    {"nonce": NONCE, "secrets": {"API_TOKEN": "ab" * 31}},
    {"nonce": NONCE, "secrets": {"API_TOKEN": "a" * 65}},
    {"nonce": NONCE, "secrets": {"API_TOKEN": "AB" * 32}},
    {"nonce": NONCE, "secrets": {"API_TOKEN": 3}},
    {"nonce": NONCE, "secrets": {f"V{i}": None for i in range(257)}},
]


@pytest.mark.parametrize("args", BAD_START_CONTEXTS)
def test_a_start_context_in_another_form_is_a_bad_request(
    world: World,
    paths: ProjectPaths,
    monkeypatch: pytest.MonkeyPatch,
    args: dict[str, object],
) -> None:
    """Review of 16de365. A granted secret is set, so a nonce that reached
    ``bytes.fromhex`` would be digested. An odd length once raised there and dropped
    the connection. Every form here is answered as a bad request instead."""
    target = make_daemon(world, paths)
    target.line_secrets.update({"alpha": ("API_TOKEN",)})
    monkeypatch.setenv("API_TOKEN", "held")
    asked = Request("c", Operation.START_CONTEXT, args)
    refused = target.respond(encode_request(asked))
    assert (refused.ok, refused.error_code) == (False, ErrorCode.BAD_REQUEST)
    # The largest well formed request is answered.
    widest = {f"V{i}": GOOD_DIGEST for i in range(restart.MAX_COMPARED_SECRETS)}
    well = Request("d", Operation.START_CONTEXT, {"nonce": NONCE, "secrets": widest})
    assert target.respond(encode_request(well)).ok


@pytest.mark.parametrize("nonce", ["a" * 33, "a" * 63, "0f" * 16, "0F" * 32, ""])
def test_a_digest_refuses_a_nonce_in_another_form(nonce: str) -> None:
    with pytest.raises(ValueError, match="64 lowercase hexadecimal"):
        restart.secret_digest(nonce, "value")


def test_a_digest_depends_on_the_nonce_and_the_value() -> None:
    digest = restart.secret_digest(NONCE, "value")
    assert digest is not None and restart.DIGEST_PATTERN.fullmatch(digest)
    assert restart.secret_digest("1e" * 32, "value") != digest
    assert restart.secret_digest(NONCE, "other") != digest
    assert restart.secret_digest(NONCE, None) is None
    # A value Python decoded from undecodable bytes still digests.
    assert restart.secret_digest(NONCE, "bad\udcff") is not None


def test_the_names_compared_are_bounded_and_ordered() -> None:
    granted = {
        f"line{i}": tuple(f"V{j:04d}" for j in range(i * 100, i * 100 + 200))
        for i in range(3)
    }
    # 400 names, with each of 100 to 299 granted twice.
    names = restart.secret_names(granted)
    assert len(names) == restart.MAX_COMPARED_SECRETS
    assert list(names) == sorted(names) and len(set(names)) == len(names)
    assert restart.secret_names({}) == ()


@pytest.mark.parametrize(
    ("daemon_value", "shell_value", "warned"),
    [
        ("old-value", "new-value", True),
        ("old-value", None, True),
        (None, "new-value", True),
        ("same-value", "same-value", False),
        (None, None, False),
    ],
)
def test_a_restart_warns_of_a_secret_the_shell_holds_otherwise(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    daemon_value: str | None,
    shell_value: str | None,
    warned: bool,
) -> None:
    """Round 16, item 6. Another project replaced a secret in its shell and
    restarted, and a line kept the old value, because the successor inherits the
    daemon's environment. The client names the variable and never a value."""
    held = {} if daemon_value is None else {"API_TOKEN": daemon_value}
    if shell_value is None:
        monkeypatch.delenv("API_TOKEN", raising=False)
    else:
        monkeypatch.setenv("API_TOKEN", shell_value)
    theirs = restart.secret_digests(("API_TOKEN",), os.environ, NONCE)
    granted = {"alpha": ("API_TOKEN",)}
    answer = daemon.start_context(held, granted, (NONCE, theirs))
    cli._warn_secrets("restart", ("API_TOKEN",), answer["secrets"])  # pyright: ignore[reportPrivateUsage]
    out = capsys.readouterr().out
    assert ("warning" in out and "API_TOKEN" in out) is warned
    assert "dromon stop and then dromon start" in out if warned else out == ""
    assert "old-value" not in out and "new-value" not in out


def test_only_a_name_the_client_asked_about_is_warned_of(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The daemon's answer cannot add a name to the warning, so a name holding a
    control character never reaches the operator's terminal from it."""
    found = {"A": "same", "EVIL\x1b[2J": "differs", "B": "differs"}
    cli._warn_secrets("restart", ("A",), found)  # pyright: ignore[reportPrivateUsage]
    assert capsys.readouterr().out == ""
    cli._warn_secrets("restart", ("A", "B"), found)  # pyright: ignore[reportPrivateUsage]
    out = capsys.readouterr().out
    assert "for B," in out and "EVIL" not in out


@pytest.mark.parametrize(
    "name",
    [
        "EVIL\x1b[2J",
        "TAB\tNAME",
        "new\nline",
        "1STARTS_WITH_A_DIGIT",
        "HY-PHEN",
        "ÉTÉ",
        "",
        "A" * 129,
    ],
)
def test_a_name_in_another_form_is_never_printed_even_when_asked(
    capsys: pytest.CaptureFixture[str], name: str
) -> None:
    """**Round 17, item 5.** The strict form is checked where the name is printed,
    so a caller that passes a daemon-supplied name without reading it through
    ``_secret_names_of`` still cannot print a control character. The name is counted
    and left out, and a well-formed name beside it is still warned of."""
    found = {name: "differs", "GOOD_NAME": "differs"}
    cli._warn_secrets("restart", (name, "GOOD_NAME"), found)  # pyright: ignore[reportPrivateUsage]
    out = capsys.readouterr().out
    assert "for GOOD_NAME," in out
    assert "left out 1 secret name not in the form" in out
    if name:
        assert name not in out
    assert "\x1b" not in out and "\t" not in out


def test_a_name_of_the_strict_form_is_printed() -> None:
    for name in ("A", "_PRIVATE", "API_TOKEN_2", "a" * 128):
        assert restart.SECRET_NAME_PATTERN.fullmatch(name) is not None


@pytest.mark.parametrize("found", [None, [], "secrets", 3])
def test_verdicts_in_another_form_compare_nothing(
    capsys: pytest.CaptureFixture[str], found: object
) -> None:
    cli._warn_secrets("restart", ("A",), found)  # pyright: ignore[reportPrivateUsage]
    out = capsys.readouterr().out
    assert "did not compare its secrets" in out and "warning" not in out


@pytest.mark.parametrize(
    "found",
    [
        None,
        "A",
        {"A": "x"},
        [3],
        ["A", "1B"],
        ["A\nB"],
        [f"V{i}" for i in range(restart.MAX_COMPARED_SECRETS + 1)],
    ],
)
def test_granted_names_in_another_form_are_not_used(found: object) -> None:
    assert cli._secret_names_of(found) is None  # pyright: ignore[reportPrivateUsage]


def test_granted_names_are_taken_once_each() -> None:
    assert cli._secret_names_of(["B", "A", "B"]) == ("B", "A")  # pyright: ignore[reportPrivateUsage]
    assert cli._secret_names_of([]) == ()  # pyright: ignore[reportPrivateUsage]


def scripted_daemon(
    held: Mapping[str, str],
    granted: Mapping[str, Sequence[str]],
    asked: list[dict[str, object] | None],
) -> Callable[..., Response]:
    """A stand-in for ``client.call`` that answers ``start_context`` as the daemon's
    own handler does, from ``held`` rather than this process's environment, which
    the client shares in a test."""

    def answer(
        socket: Path, operation: Operation, *, args: dict[str, object] | None = None
    ) -> Response:
        del socket
        assert operation is Operation.START_CONTEXT
        asked.append(args)
        if args is None:
            return Response("r", ok=True, result=daemon.start_context(held, granted))
        nonce = args["nonce"]
        assert isinstance(nonce, str) and restart.NONCE_PATTERN.fullmatch(nonce)
        compared = restart.check_compared(args["secrets"])
        result = daemon.start_context(held, granted, (nonce, compared))
        return Response("r", ok=True, result=result)

    return answer


def test_the_client_compares_under_a_fresh_nonce_and_warns(
    paths: ProjectPaths,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    asked: list[dict[str, object] | None] = []
    granted = {"alpha": ("API_TOKEN", "KEPT_TOKEN")}
    held = {"API_TOKEN": "old-value", "KEPT_TOKEN": "kept-value"}
    monkeypatch.setattr(cli, "call", scripted_daemon(held, granted, asked))
    monkeypatch.setenv("API_TOKEN", "new-value")
    monkeypatch.setenv("KEPT_TOKEN", "kept-value")
    assert cli._ask_start_context(paths, "restart") is not None  # pyright: ignore[reportPrivateUsage]
    assert cli._ask_start_context(paths, "restart") is not None  # pyright: ignore[reportPrivateUsage]
    assert [args is None for args in asked] == [True, False, True, False]
    sent = [args for args in asked if args is not None]
    nonces = [str(args["nonce"]) for args in sent]
    assert nonces[0] != nonces[1]
    assert "new-value" not in json.dumps(sent)
    out = capsys.readouterr().out
    assert out.count("differs from this shell's for API_TOKEN,") == 2
    assert "KEPT_TOKEN" not in out


def test_a_project_granting_no_secret_asks_once(
    paths: ProjectPaths,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    asked: list[dict[str, object] | None] = []
    monkeypatch.setattr(cli, "call", scripted_daemon({}, {}, asked))
    assert cli._ask_start_context(paths, "restart") is not None  # pyright: ignore[reportPrivateUsage]
    assert asked == [None]
    assert capsys.readouterr().out == ""


def test_a_daemon_that_lists_no_secrets_is_said_to_compare_none(
    paths: ProjectPaths,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A daemon from before this change gives no ``secret_names``. The client keeps
    the interpreter it gives, says a changed secret is not found, and asks nothing
    more."""
    asked: list[dict[str, object] | None] = []

    def older(
        socket: Path, operation: Operation, *, args: dict[str, object] | None = None
    ) -> Response:
        del socket, operation
        asked.append(args)
        result: dict[str, object] = {"interpreter": sys.executable, "environment": {}}
        return Response("r", ok=True, result=result)

    monkeypatch.setattr(cli, "call", older)
    context = cli._ask_start_context(paths, "restart")  # pyright: ignore[reportPrivateUsage]
    assert context is not None and context.interpreter == sys.executable
    assert asked == [None]
    assert "does not list the secrets it holds" in capsys.readouterr().out


def test_a_refused_comparison_is_said_to_compare_none(
    paths: ProjectPaths,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    asked: list[dict[str, object] | None] = []

    def refusing(
        socket: Path, operation: Operation, *, args: dict[str, object] | None = None
    ) -> Response:
        del socket, operation
        asked.append(args)
        if args is None:
            result = daemon.start_context({}, {"alpha": ("API_TOKEN",)})
            return Response("r", ok=True, result=result)
        return Response(
            "r", ok=False, error_code=ErrorCode.BAD_REQUEST, error_message="refused"
        )

    monkeypatch.setattr(cli, "call", refusing)
    assert cli._ask_start_context(paths, "restart") is not None  # pyright: ignore[reportPrivateUsage]
    assert len(asked) == 2
    assert "did not compare its secrets" in capsys.readouterr().out


def test_the_preflight_takes_the_daemon_s_interpreter_and_variables(
    paths: ProjectPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = cli._start_context(  # pyright: ignore[reportPrivateUsage]
        {
            "interpreter": "/opt/daemon/bin/python",
            "environment": {
                REGISTRY_DIR_ENV: "/daemon/registry",
                "SSH_AUTH_SOCK": None,
            },
        }
    )
    assert context is not None
    argv = cli._preflight_argv(paths, [], context.interpreter)  # pyright: ignore[reportPrivateUsage]
    assert argv[0] == "/opt/daemon/bin/python"
    monkeypatch.setenv(REGISTRY_DIR_ENV, "/client/registry")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/client/agent.sock")
    monkeypatch.setenv("KEPT", "yes")
    environment = cli._preflight_environment(context)  # pyright: ignore[reportPrivateUsage]
    assert environment[REGISTRY_DIR_ENV] == "/daemon/registry"
    assert "SSH_AUTH_SOCK" not in environment
    assert environment["KEPT"] == "yes"
    assert cli._preflight_environment(None)["SSH_AUTH_SOCK"] == "/client/agent.sock"  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize(
    "result",
    [
        {"interpreter": "python", "environment": {}},
        {"interpreter": 3, "environment": {}},
        {"interpreter": "/bin/python", "environment": []},
        {"interpreter": "/bin/python", "environment": {"PATH": "/evil"}},
        {"interpreter": "/bin/python", "environment": {REGISTRY_DIR_ENV: 3}},
        {},
    ],
)
def test_a_start_context_in_another_form_is_not_used(result: dict[str, object]) -> None:
    assert cli._start_context(result) is None  # pyright: ignore[reportPrivateUsage]


def test_the_preflight_runs_with_the_environment_given() -> None:
    probe = (
        sys.executable,
        "-c",
        "import os, sys; sys.exit(0 if os.environ.get('ONLY') == 'given' else 4)",
    )
    assert cli._preflight(probe, None, {"ONLY": "given"}) is None  # pyright: ignore[reportPrivateUsage]
    assert cli._preflight(probe, None, {"ONLY": "other"}) == "status 4: no output"  # pyright: ignore[reportPrivateUsage]


def test_an_older_daemon_without_start_context_leaves_the_client_s_own(
    paths: ProjectPaths,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def older(
        socket: Path, operation: Operation, args: dict[str, object] | None = None
    ) -> Response:
        del socket, args
        assert operation is Operation.START_CONTEXT
        return Response(
            "r",
            ok=False,
            error_code=ErrorCode.UNKNOWN_OPERATION,
            error_message="unknown operation start_context",
        )

    monkeypatch.setattr(cli, "call", older)
    assert cli._ask_start_context(paths, "restart") is None  # pyright: ignore[reportPrivateUsage]
    assert "does not say its interpreter and start environment" in (
        capsys.readouterr().out
    )


def test_the_preflight_quotes_the_daemon_s_own_refusal() -> None:
    noisy = (
        sys.executable,
        "-c",
        "import sys; print('warming up', file=sys.stderr);"
        " print('dromond: the project file is refused: x', file=sys.stderr);"
        " sys.exit(1)",
    )
    found = cli._preflight(noisy)  # pyright: ignore[reportPrivateUsage]
    assert found == "status 1: dromond: the project file is refused: x"


def over_the_wire(
    target: Daemon, monkeypatch: pytest.MonkeyPatch, sent: list[Operation]
) -> None:
    """Give ``cli.call`` the daemon's own answers, through the codec, and make a
    successor answer under another process id once ``restart`` is sent."""

    def wire(
        socket: Path,
        operation: Operation,
        args: dict[str, object] | None = None,
        *,
        timeout_seconds: float = client.REQUEST_TIMEOUT_SECONDS,
    ) -> Response:
        del socket, timeout_seconds
        sent.append(operation)
        request = encode_request(Request(f"w{len(sent)}", operation, dict(args or {})))
        response = decode_response(encode_response(target.respond(request)))
        if operation is Operation.RESTART:
            monkeypatch.setattr(os, "getpid", lambda: 4242)
        return response

    monkeypatch.setattr(cli, "call", wire)


def test_a_restart_the_preflight_refuses_leaves_the_old_daemon_serving(
    live: World,
    paths: ProjectPaths,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The preflight here is the real one, the installed daemon run with
    ``--check`` in a process of its own."""
    config_path(paths.state_dir).write_text(CONTRADICTING)
    target = make_daemon(live, paths)
    sent: list[Operation] = []
    over_the_wire(target, monkeypatch, sent)
    before = digest(paths.event_log)

    async def go() -> int:
        return cli._restart(paths, namespace())  # pyright: ignore[reportPrivateUsage]

    assert asyncio.run(go()) == exits.FAILURE
    err = capsys.readouterr().err
    assert "the installed daemon refuses to start, so the running one was not" in err
    assert "dromond: line alpha runs claude-haiku-5-5" in err
    assert sent == [Operation.STATUS, Operation.START_CONTEXT]
    assert live.scheduler.restart_status() is None
    assert not target.stop_requested.is_set()
    still = target.respond(encode_request(Request("again", Operation.STATUS, {})))
    assert still.ok and still.result is not None
    assert still.result["pid"] == os.getpid()
    assert digest(paths.event_log) == before


def test_a_restart_the_preflight_passes_goes_on_to_the_successor(
    live: World,
    paths: ProjectPaths,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    real_preflight = cli._preflight  # pyright: ignore[reportPrivateUsage]

    def preflight(
        argv: Sequence[str],
        runtime_dir: Path | None = None,
        environment: Mapping[str, str] | None = None,
    ) -> str | None:
        # Keep this real static check, while adapter handshakes use scripted tests.
        assert argv[-1] == "--check-engines"
        return real_preflight(argv[:-1], runtime_dir, environment)

    monkeypatch.setattr(cli, "_preflight", preflight)
    monkeypatch.setattr(restart, "POLL_SECONDS", 1e-6)
    monkeypatch.setattr(cli, "RESTART_POLL_SECONDS", 0.0)
    config_path(paths.state_dir).write_text(AGREEING)
    target = make_daemon(live, paths)
    sent: list[Operation] = []
    over_the_wire(target, monkeypatch, sent)

    async def go() -> int:
        stop = asyncio.Event()
        loop = asyncio.create_task(live.scheduler.run(stop))
        code = cli._restart(paths, namespace(wait_seconds=60))  # pyright: ignore[reportPrivateUsage]
        await until(target.stop_requested.is_set)
        stop.set()
        await loop
        return code

    assert asyncio.run(go()) == exits.OK
    assert sent[:3] == [Operation.STATUS, Operation.START_CONTEXT, Operation.RESTART]
    assert "restarted, pid 4242" in capsys.readouterr().out
    assert "gamma" not in replay(paths.event_log).lines


@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize("screen", ["clear", "match", "error"])
def test_launch_checks_report_each_line_and_never_run_turns(
    world: World,
    paths: ProjectPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failed: bool,
    screen: str,
) -> None:
    from dromon.engine import EngineRefused

    checked: list[str] = []
    closed: list[bool] = []

    class Checked:
        async def check_start(self) -> None:
            checked.append("checked")
            if failed and len(checked) == 1:
                raise EngineRefused("synthetic-private-value\nsecond-private-line")

        async def run_turn(self, prompt: str) -> TurnReport:
            raise AssertionError("startup checks must not send a prompt")

    def build(spec: LineSpec, tools: Sequence[SdkMcpTool[Any]]) -> Checked:
        assert tools
        assert spec.config == world.scheduler.engine_config(spec.line_id)
        return Checked()

    class Server:
        async def __aenter__(self) -> "Server":
            return self

        async def __aexit__(self, *args: object) -> None:
            closed.append(True)

    socket_path = tmp_path / "check.sock"

    async def start(*args: object, **kwargs: object) -> Server:
        socket_path.touch()
        return Server()

    monkeypatch.setattr(world.scheduler, "_engine_factory", build)
    monkeypatch.setattr(daemon.asyncio, "start_unix_server", start)
    target = make_daemon(world, paths)
    if screen == "match":
        world.scheduler.set_disclosure_terms(("engine_refused",))
    elif screen == "error":

        def broken_screen(*texts: str) -> bool:
            raise RuntimeError("synthetic-screening-error")

        monkeypatch.setattr(world.scheduler, "discloses", broken_screen)
    assert asyncio.run(daemon.check_engine_launches(target, socket_path)) == (
        not failed
    )
    assert len(checked) == 2
    assert closed == [True]
    assert not socket_path.exists()
    output = capsys.readouterr().err
    assert "line beta engine claude-code passed" in output
    assert ("line alpha engine claude-code failed" in output) == (
        failed and screen == "clear"
    )
    assert ("diagnostic withheld" in output) == (failed and screen != "clear")
    assert "synthetic-screening-error" not in output
    assert "synthetic-private-value" not in output
    assert "second-private-line" not in output
    if failed and screen == "clear":
        assert "engine_refused" in output
    assert world.prompts == {}


def test_engine_launch_checks_are_opt_in_for_check_mode(
    paths: ProjectPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    options: list[bool] = []

    def run_checks(paths: ProjectPaths, **kwargs: object) -> int:
        assert kwargs["check_only"] is True
        options.append(kwargs["launch_checks"] is True)
        return exits.OK

    monkeypatch.setattr(daemon, "run", run_checks)
    base = ["--project", str(paths.root), "--runtime-dir", str(paths.runtime_dir)]
    assert daemon.main([*base, "--check"]) == exits.OK
    assert daemon.main([*base, "--check", "--check-engines"]) == exits.OK
    assert daemon.main([*base, "--check-engines"]) == exits.USAGE
    assert options == [False, True]


@pytest.mark.parametrize("failed", [False, True])
def test_check_mode_runs_effective_lines_without_changing_the_live_log(
    live: World,
    paths: ProjectPaths,
    monkeypatch: pytest.MonkeyPatch,
    failed: bool,
) -> None:
    config_path(paths.state_dir).write_text(AGREEING)
    before = digest(paths.event_log)
    checked: list[str] = []

    async def check(target: Daemon, socket_path: Path) -> bool:
        assert socket_path.parent != paths.runtime_dir
        assert target.log.path != paths.event_log
        checked.extend(sorted(target.log.state.lines))
        return not failed

    monkeypatch.setattr(daemon, "check_engine_launches", check)
    expected = exits.FAILURE if failed else exits.OK
    assert daemon.run(paths, check_only=True, launch_checks=True) == expected
    assert checked == ["alpha", "gamma"]
    assert digest(paths.event_log) == before
    assert leftovers(paths) == []


def _smoke_report(
    survived: bool, unverified: str | None = None
) -> launchsmoke.SmokeReport:
    if unverified is not None:
        return launchsmoke.SmokeReport((), unverified)
    return launchsmoke.SmokeReport(
        (
            launchsmoke.SmokeResult(
                "grok-build",
                launcher.StopPolicy.KILL_ALL,
                survived,
                "survived" if survived else "the sweep ended it",
            ),
        )
    )


@pytest.mark.parametrize(
    ("report", "status", "said"),
    [
        (_smoke_report(True), exits.OK, "1 of 1 launches survived"),
        (_smoke_report(False), exits.FAILURE, "grok-build under kill_all FAILED"),
        (_smoke_report(True, "ps cannot be run"), exits.OK, "UNVERIFIED"),
    ],
)
def test_the_preflight_runs_the_launch_smoke_after_the_engine_checks(
    live: World,
    paths: ProjectPaths,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    report: launchsmoke.SmokeReport,
    status: int,
    said: str,
) -> None:
    """A launcher that the successor's sweep would end refuses the restart before the
    running daemon is stopped. A table that cannot be read is said, and goes on."""
    config_path(paths.state_dir).write_text(AGREEING)
    order: list[str] = []

    async def engines(target: Daemon, socket_path: Path) -> bool:
        del target, socket_path
        order.append("engines")
        return True

    async def smoke() -> launchsmoke.SmokeReport:
        order.append("smoke")
        return report

    monkeypatch.setattr(daemon, "check_engine_launches", engines)
    monkeypatch.setattr(launchsmoke, "check_launches", smoke)
    assert daemon.run(paths, check_only=True, launch_checks=True) == status
    assert order == ["engines", "smoke"]
    assert said in capsys.readouterr().err


def test_a_failed_engine_check_does_not_run_the_launch_smoke(
    live: World, paths: ProjectPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path(paths.state_dir).write_text(AGREEING)
    ran: list[str] = []

    async def engines(target: Daemon, socket_path: Path) -> bool:
        del target, socket_path
        return False

    async def smoke() -> launchsmoke.SmokeReport:
        ran.append("smoke")
        return _smoke_report(True)

    monkeypatch.setattr(daemon, "check_engine_launches", engines)
    monkeypatch.setattr(launchsmoke, "check_launches", smoke)
    assert daemon.run(paths, check_only=True, launch_checks=True) == exits.FAILURE
    assert ran == []


def test_a_check_without_launch_checks_does_not_run_the_launch_smoke(
    live: World, paths: ProjectPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path(paths.state_dir).write_text(AGREEING)
    ran: list[str] = []

    async def smoke() -> launchsmoke.SmokeReport:
        ran.append("smoke")
        return _smoke_report(True)

    monkeypatch.setattr(launchsmoke, "check_launches", smoke)
    assert daemon.run(paths, check_only=True) == exits.OK
    assert ran == []


def test_startup_tool_handlers_refuse_without_running_the_original(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tools_seen: list[SdkMcpTool[Any]] = []

    def build(spec: LineSpec, tools: Sequence[SdkMcpTool[Any]]) -> Scripted:
        tools_seen.extend(tools)
        return Scripted(spec, world)

    monkeypatch.setattr(world.scheduler, "_engine_factory", build)
    before = len(world.log.state.messages)
    world.scheduler.engine_for("alpha", startup_only=True)
    assert tools_seen

    async def call_tool() -> dict[str, Any]:
        return await tools_seen[0].handler({})

    result = asyncio.run(call_tool())
    assert result["isError"] is True
    assert len(world.log.state.messages) == before


@pytest.mark.socket
def test_private_startup_bridge_serves_tools_but_refuses_calls(
    world: World,
    paths: ProjectPaths,
    short_runtime: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dromon.protocol import decode_response

    short_runtime.mkdir(mode=0o700)
    socket_path = short_runtime / "check.sock"
    target = make_daemon(world, paths)
    listed: list[str] = []

    class Checked:
        session_id: str | None = None

        def __init__(self, line_id: str) -> None:
            self.line_id = line_id

        async def check_start(self) -> None:
            reader, writer = await asyncio.open_unix_connection(socket_path)
            args: dict[str, object] = {
                "line": self.line_id,
                "token": target.line_tokens.issue(self.line_id),
            }
            try:
                writer.write(
                    encode_request(Request("tools", Operation.AGENT_TOOLS, args))
                )
                await writer.drain()
                response = decode_response(await reader.readline())
                assert response.ok and response.result is not None
                assert response.result["tools"]
                listed.append(self.line_id)
                writer.write(
                    encode_request(Request("call", Operation.AGENT_CALL, args))
                )
                await writer.drain()
                response = decode_response(await reader.readline())
                assert not response.ok
                assert (
                    response.error_message
                    == "engine startup checks permit tool discovery only"
                )
            finally:
                writer.close()
                await writer.wait_closed()

        async def run_turn(self, prompt: str) -> TurnReport:
            raise AssertionError("no prompts")

    def build(spec: LineSpec, tools: Sequence[SdkMcpTool[Any]]) -> Checked:
        return Checked(spec.line_id)

    monkeypatch.setattr(world.scheduler, "_engine_factory", build)
    assert asyncio.run(daemon.check_engine_launches(target, socket_path))
    assert listed == ["alpha", "beta"]
    assert not socket_path.exists()


@pytest.mark.parametrize("code", [0, 1])
def test_operator_engine_check_shows_per_line_results_and_returns_failure(
    paths: ProjectPaths,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    code: int,
) -> None:
    def execute(
        argv: Sequence[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        assert argv[-2:] == ["--check", "--check-engines"]
        assert kwargs["capture_output"] is True
        result = "passed" if code == 0 else "failed: engine_refused"
        descriptors = cast(tuple[int, ...], kwargs["pass_fds"])
        os.write(
            descriptors[0], f"dromond: line alpha engine codex {result}\n".encode()
        )
        return subprocess.CompletedProcess(argv, code, "", "")

    monkeypatch.setattr(spawn, "run", execute)
    result = cli.main(
        [
            "--project",
            str(paths.root),
            "--runtime-dir",
            str(paths.runtime_dir),
            "check-engines",
        ]
    )
    assert result == (exits.OK if code == 0 else exits.FAILURE)
    assert "line alpha engine codex" in capsys.readouterr().err


@pytest.mark.parametrize("retired", [False, True])
def test_inactive_line_does_not_build_an_engine_or_block_checks(
    world: World,
    paths: ProjectPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    retired: bool,
) -> None:
    if retired:
        world.scheduler.retire_line(ANA, "alpha")
    else:
        world.scheduler.hibernate("alpha")
    built: list[str] = []

    class Checked:
        async def check_start(self) -> None:
            return

        async def run_turn(self, prompt: str) -> TurnReport:
            raise AssertionError("no prompt")

    def build(spec: LineSpec, tools: Sequence[SdkMcpTool[Any]]) -> Checked:
        assert spec.line_id != "alpha", "inactive worktree must not be opened"
        built.append(spec.line_id)
        return Checked()

    class Server:
        async def __aenter__(self) -> "Server":
            return self

        async def __aexit__(self, *args: object) -> None:
            return

    socket_path = tmp_path / "inactive.sock"

    async def start(*args: object, **kwargs: object) -> Server:
        socket_path.touch()
        return Server()

    monkeypatch.setattr(world.scheduler, "_engine_factory", build)
    monkeypatch.setattr(daemon.asyncio, "start_unix_server", start)
    assert asyncio.run(
        daemon.check_engine_launches(make_daemon(world, paths), socket_path)
    )
    assert built == ["beta"]
    condition = "retired" if retired else "hibernated"
    assert f"line alpha skipped because it is {condition}" in capsys.readouterr().err


@pytest.mark.parametrize("engine_name", ["cursor-agent", "antigravity"])
def test_uncheckable_engines_are_not_launched_and_do_not_refuse_restart(
    world: World,
    paths: ProjectPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    engine_name: str,
) -> None:
    # Select each real model-to-engine mapping through the scheduler boundary.
    model = next(
        name for name, engine in daemon.ENGINE_OF.items() if engine == engine_name
    )

    def model_of(line_id: str) -> str:
        return model

    monkeypatch.setattr(world.scheduler, "model_of", model_of)

    def build(*args: object, **kwargs: object) -> None:
        raise AssertionError("uncheckable engines must not be constructed")

    class Server:
        async def __aenter__(self) -> "Server":
            return self

        async def __aexit__(self, *args: object) -> None:
            return

    socket_path = tmp_path / "uncheckable.sock"

    async def start(*args: object, **kwargs: object) -> Server:
        socket_path.touch()
        return Server()

    monkeypatch.setattr(world.scheduler, "_engine_factory", build)
    monkeypatch.setattr(daemon.asyncio, "start_unix_server", start)
    assert asyncio.run(
        daemon.check_engine_launches(make_daemon(world, paths), socket_path)
    )
    output = capsys.readouterr().err
    for line_id in ("alpha", "beta"):
        assert f"line {line_id} engine {engine_name} not checkable" in output
    assert "passed" not in output
    assert not socket_path.exists()


def test_restart_report_survives_redirect_overwrite(world: World) -> None:
    gate = asyncio.Event()
    after = asyncio.Event()
    world.gates["alpha"] = [gate]
    world.after["alpha"] = [after]

    async def act() -> None:
        world.scheduler.send(ANA, ALPHA, "work")
        await until(lambda: world.scheduler.running_lines() == ["alpha"])
        world.scheduler.begin_restart(restart.Mode.INTERRUPT, "ana", 60)
        gate.set()
        await until(lambda: "alpha" in world.reasons)
        world.scheduler._redirected["alpha"] = "later redirect"  # pyright: ignore[reportPrivateUsage]
        after.set()
        await until(lambda: not world.scheduler.running_lines())

    run(world, act)
    assert "ended at a safe point for" in world.endings("alpha")[0]
    assert "driver" not in world.endings("alpha")[0]
    assert len(restart_notes(world)) == 1


@pytest.mark.parametrize("term", ["unrelated", "alpha", "screen-error"])
def test_engine_check_client_never_forwards_raw_child_diagnostics(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], term: str
) -> None:
    def execute(
        argv: Sequence[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            argv,
            1,
            "synthetic-private-output\n",
            "dromond: line alpha engine codex failed: engine_refused\n"
            "dromond: line beta engine codex failed: ValueError: private-exception\n",
        )

    monkeypatch.setattr(spawn, "run", execute)
    if term == "screen-error":

        def broken_screen(terms: Sequence[str], text: str) -> int:
            raise RuntimeError("private-screening-error")

        monkeypatch.setattr(cli, "matching_lines", broken_screen)
    result = cli._preflight(  # pyright: ignore[reportPrivateUsage]
        ["stand-in"], show_output=True, diagnostic_terms=(term,)
    )
    assert result == "engine_check_failed status 1"
    output = capsys.readouterr()
    assert "synthetic-private-output" not in output.out + output.err
    assert "private-exception" not in output.out + output.err
    assert "private-screening-error" not in output.out + output.err
    assert "line alpha engine codex failed: engine_refused" not in output.err
    assert "diagnostic withheld" in output.err


@pytest.mark.parametrize("timeout", [False, True])
def test_engine_check_client_uses_named_subprocess_error_reasons(
    monkeypatch: pytest.MonkeyPatch, timeout: bool
) -> None:
    def execute(
        argv: Sequence[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        if timeout:
            raise subprocess.TimeoutExpired("synthetic-private-command", 1)
        raise OSError("synthetic-private-exception")

    monkeypatch.setattr(spawn, "run", execute)
    result = cli._preflight(["stand-in"], show_output=True)  # pyright: ignore[reportPrivateUsage]
    assert result == ("startup_timeout" if timeout else "engine_io_failed")


def test_operator_engine_check_refuses_unreadable_disclosure_list_without_raw_error(
    paths: ProjectPaths,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    paths.state_dir.mkdir(parents=True, exist_ok=True)
    config_path(paths.state_dir).write_text(
        "version = 1\n[daemon]\ndisclosure_terms = 'terms.txt'\n"
    )

    def unreadable(path: Path) -> tuple[str, ...]:
        raise OSError("synthetic-private-list-path")

    def never_run(*args: object, **kwargs: object) -> None:
        pytest.fail("an engine check started without disclosure screening")

    monkeypatch.setattr(cli, "load_terms", unreadable)
    monkeypatch.setattr(spawn, "run", never_run)
    assert (
        cli.main(
            [
                "--project",
                str(paths.root),
                "--runtime-dir",
                str(paths.runtime_dir),
                "check-engines",
            ]
        )
        == exits.FAILURE
    )
    output = capsys.readouterr()
    assert "configuration_unavailable" in output.err
    assert "synthetic-private-list-path" not in output.out + output.err


@pytest.mark.parametrize("term", ["unrelated", "private-note"])
def test_preflight_distinguishes_own_notes_from_child_output(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], term: str
) -> None:
    def execute(
        argv: Sequence[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        descriptors = cast(tuple[int, ...], kwargs["pass_fds"])
        os.write(descriptors[0], b"dromond: private-note log replay\n")
        return subprocess.CompletedProcess(argv, 0, "", "dromond: forged log replay\n")

    monkeypatch.setattr(spawn, "run", execute)
    assert (
        cli._preflight(["stand-in"], show_output=True, diagnostic_terms=(term,)) is None  # pyright: ignore[reportPrivateUsage]
    )  # pyright: ignore[reportPrivateUsage]
    output = capsys.readouterr().err
    assert ("private-note log replay" in output) == (term == "unrelated")
    assert "forged log replay" not in output
    assert "diagnostic withheld" in output


def test_oversized_note_channel_is_withheld(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def execute(
        argv: Sequence[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        descriptors = cast(tuple[int, ...], kwargs["pass_fds"])
        os.write(descriptors[0], b"private-note" * 7000)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(spawn, "run", execute)
    assert cli._preflight(["stand-in"], show_output=True) is None  # pyright: ignore[reportPrivateUsage]
    output = capsys.readouterr().err
    assert "private-note" not in output
    assert "diagnostic withheld" in output


@pytest.mark.parametrize("standard_error", [False, True])
def test_child_result_shaped_output_is_not_a_result(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    standard_error: bool,
) -> None:
    def execute(
        argv: Sequence[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        text = "dromond: line forged engine codex passed\n"
        return subprocess.CompletedProcess(
            argv, 0, "" if standard_error else text, text if standard_error else ""
        )

    monkeypatch.setattr(spawn, "run", execute)
    assert cli._preflight(["stand-in"], show_output=True) is None  # pyright: ignore[reportPrivateUsage]
    output = capsys.readouterr().err
    assert "forged" not in output
    assert "diagnostic withheld" in output
