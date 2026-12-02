"""The cause of a failed turn. **Round 15 follow-up of 2026-11-05.** A turn could end
as failed with no reason recorded anywhere, since ``line_turn_ended`` carried only the
fact. Each failed turn now records one fixed word for its cause, with the daemon's
exception type or the engine's listed result subtype as its class where one exists,
and never the engine's own text, and ``line_status`` and the daemon log show it. Each
cause is reached here through a real turn of the scheduler where one can be, and
through the classifier where the path cannot be reached without a race."""

import asyncio
import json
from collections.abc import Callable, Generator, Sequence
from pathlib import Path
from typing import Any, cast

import pytest
from claude_agent_sdk import SdkMcpTool

from dromon import evidence
from dromon.codec import DecodeError, decode, encode
from dromon.driver import Strategy
from dromon.engine import (
    ConfinementBreach,
    EngineClosed,
    EngineRefused,
    TurnReport,
)
from dromon.eventlog import EventLog, read_entries
from dromon.limits import Limits
from dromon.model import (
    FailureCause,
    InvalidField,
    LineAddress,
    LineTurnEnded,
    OperatorAddress,
)
from dromon.scheduler import (
    RESULT_FAILURES,
    LineSpec,
    Scheduler,
    failure_text,
    raised_failure,
    reported_failure,
)

HAIKU = "claude-haiku-5-5"
ANA = OperatorAddress("ana")
ENGINE_TEXT = "the engine said something private about /a/path and a token"
"""Text an engine might give, which no recorded cause may carry."""


class Recorder:
    """An engine whose next turn runs the action its world holds, which may raise,
    and otherwise reports the subtype its world holds, ``success`` when unset."""

    def __init__(self, world: "World", spec: LineSpec) -> None:
        self.world = world
        self.spec = spec
        self.session_id = spec.session_id

    async def run_turn(self, prompt: str) -> TurnReport:
        del prompt
        action = self.world.actions.pop(self.spec.line_id, None)
        if action is not None:
            action()
        subtype = self.world.subtypes.pop(self.spec.line_id, "success")
        return TurnReport(
            subtype,
            1,
            "ok",
            (),
            None,
            None,
            "session-1",
            None,
            0.0,
            failure_reason=self.world.reason,
            failure_class=self.world.failure_class,
        )


class World:
    reason: str | None = None
    failure_class: str | None = None

    def __init__(self, path: Path, root: Path) -> None:
        self.path = path
        self.root = root
        self.actions: dict[str, Callable[[], None]] = {}
        self.subtypes: dict[str, str] = {}
        self.build_error: Exception | None = None
        """An error building the engine raises, before any engine runs."""
        self.log = EventLog(path)
        self.scheduler = self.start()
        self.scheduler.ensure_operator("ana")
        self.scheduler.create_line("alpha", HAIKU, Strategy.SUBSCRIPTION)

    def build(self, spec: LineSpec, tools: Sequence[SdkMcpTool[Any]]) -> Recorder:
        del tools
        if self.build_error is not None:
            raise self.build_error
        return Recorder(self, spec)

    def start(self) -> Scheduler:
        return Scheduler(
            self.log,
            self.build,
            tick_seconds=0,
            limits=Limits(max_autonomous_turns=50, max_cost_usd=30.0),
            root=self.root,
            protected=(self.root / ".dromon",),
        )

    def restart(self) -> None:
        self.log.close()
        self.log = EventLog(self.path)
        self.scheduler = self.start()

    def turn(self) -> None:
        """Run one turn of ``alpha``, woken by an operator's note."""

        async def settle() -> None:
            stop = asyncio.Event()
            loop = asyncio.create_task(self.scheduler.run(stop))
            await asyncio.sleep(0)
            self.scheduler.send(ANA, LineAddress("alpha"), "go on")
            await self.scheduler.idle()
            stop.set()
            await loop

        asyncio.run(settle())

    def status(self, *, detail: bool) -> dict[str, Any]:
        tool = next(
            t for t in self.scheduler.own_tools("alpha") if t.name == "line_status"
        )

        async def invoke() -> dict[str, Any]:
            return await tool.handler({"detail": detail})

        result = asyncio.run(invoke())
        assert result.get("is_error") is not True
        return cast(dict[str, Any], json.loads(result["content"][0]["text"]))

    def ends(self) -> list[LineTurnEnded]:
        return [
            entry.event
            for entry in read_entries(self.path)
            if isinstance(entry.event, LineTurnEnded) and entry.event.line_id == "alpha"
        ]


@pytest.fixture
def world(tmp_path: Path) -> Generator[World]:
    root = tmp_path.resolve() / "project"
    (root / ".dromon").mkdir(parents=True)
    target = World(tmp_path / "events.sqlite", root)
    yield target
    target.log.close()


def raising(error: Exception) -> Callable[[], None]:
    def act() -> None:
        raise error

    return act


def last_end(world: World) -> LineTurnEnded:
    return world.ends()[-1]


def assert_recorded(world: World, cause: FailureCause, error_class: str | None) -> None:
    """The latest turn's end records ``cause`` and ``error_class``, and both views of
    ``line_status`` give them. ``current`` follows the line's own failed flag, which
    the notice of a hold clears, as ``Line.failed`` says."""
    end = last_end(world)
    assert (end.failed, end.failure, end.failure_class) == (True, cause, error_class)
    expected = {
        "cause": cause.value,
        "error_class": error_class,
        "closing_reason": end.closing_reason,
        "current": world.log.state.lines["alpha"].failed,
    }
    assert world.status(detail=False)["last_failure"] == expected
    assert world.status(detail=True)["last_failure"] == expected


# Each cause through a real turn.


def test_a_turn_that_succeeds_records_no_failure(world: World) -> None:
    world.turn()
    end = last_end(world)
    assert (end.failed, end.failure, end.failure_class) == (None, None, None)
    assert world.status(detail=True)["last_failure"] is None


def test_an_engine_that_raises_records_engine_error_and_its_type(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.actions["alpha"] = raising(RuntimeError(ENGINE_TEXT))
    world.turn()
    assert_recorded(world, FailureCause.ENGINE_ERROR, "RuntimeError")
    assert (
        "dromond: line alpha turn ended as failed, cause engine_error, class"
        " RuntimeError"
    ) in capsys.readouterr().err


def test_a_line_not_held_for_its_failure_shows_it_as_current(world: World) -> None:
    """A line that mailed an operator during its failed turn is not held, so it
    stands failed and its failure is current. A refusal, which a closed engine also
    is, sends the line a notice of the stop, which clears the flag, so a plain error
    is used here."""

    def act() -> None:
        world.scheduler.send(LineAddress("alpha"), ANA, "this turn is about to fail")
        raise RuntimeError(ENGINE_TEXT)

    world.actions["alpha"] = act
    world.turn()
    assert world.log.state.lines["alpha"].held_by is None
    assert world.status(detail=True)["last_failure"] == {
        "cause": "engine_error",
        "error_class": "RuntimeError",
        "closing_reason": ENGINE_TEXT,
        "current": True,
    }


def test_an_engine_that_closes_records_engine_closed(world: World) -> None:
    world.actions["alpha"] = raising(EngineClosed(ENGINE_TEXT))
    world.turn()
    assert_recorded(world, FailureCause.ENGINE_CLOSED, "EngineClosed")


@pytest.mark.parametrize("error", [EngineRefused, ConfinementBreach])
def test_a_refusal_records_refused_and_its_type(
    world: World, error: type[EngineRefused]
) -> None:
    world.actions["alpha"] = raising(error(ENGINE_TEXT))
    world.turn()
    assert_recorded(world, FailureCause.REFUSED, error.__name__)


def test_an_engine_that_cannot_be_built_records_not_started(world: World) -> None:
    world.build_error = OSError(ENGINE_TEXT)
    world.turn()
    assert_recorded(world, FailureCause.NOT_STARTED, "OSError")


def test_a_refusal_before_the_engine_runs_is_a_refusal(world: World) -> None:
    """A refusal names its check, which says more than that the engine never ran."""
    world.build_error = EngineRefused(ENGINE_TEXT)
    world.turn()
    assert_recorded(world, FailureCause.REFUSED, "EngineRefused")


@pytest.mark.parametrize(
    ("subtype", "cause"), sorted(RESULT_FAILURES.items(), key=lambda item: item[0])
)
def test_each_listed_subtype_records_its_cause_and_itself_as_class(
    world: World, subtype: str, cause: FailureCause
) -> None:
    world.subtypes["alpha"] = subtype
    world.turn()
    assert_recorded(world, cause, subtype)


def test_an_unlisted_subtype_records_engine_reported_without_the_engine_text(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.subtypes["alpha"] = ENGINE_TEXT
    world.turn()
    assert_recorded(world, FailureCause.ENGINE_REPORTED, None)
    assert ENGINE_TEXT not in encode(last_end(world))
    assert (
        "dromond: line alpha turn ended as failed, cause engine_reported\n"
        in capsys.readouterr().err
    )


def test_a_failure_after_the_engine_reported_records_unknown(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(line_id: str, report: TurnReport) -> None:
        del line_id, report
        raise KeyError(ENGINE_TEXT)

    monkeypatch.setattr(world.scheduler, "_record_session", broken)
    world.turn()
    assert_recorded(world, FailureCause.UNKNOWN, "KeyError")


def test_a_failed_turn_no_path_named_records_unknown(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """The end of a turn the scheduler marked failed without naming a cause still
    records one, ``unknown``, so no failed turn is recorded without a cause."""
    world.scheduler._failed.add("alpha")  # pyright: ignore[reportPrivateUsage]
    world.scheduler._end_turn("alpha", None, None)  # pyright: ignore[reportPrivateUsage]
    end = last_end(world)
    assert (end.failed, end.failure, end.failure_class) == (
        True,
        FailureCause.UNKNOWN,
        None,
    )
    assert "cause unknown" in capsys.readouterr().err


# What the line and the log keep.


def test_the_failure_stays_shown_after_a_later_turn_clears_failed(
    world: World,
) -> None:
    world.actions["alpha"] = raising(EngineClosed(ENGINE_TEXT))
    world.turn()
    world.scheduler.release("alpha")
    world.turn()
    assert world.status(detail=True)["last_failure"] == {
        "cause": "engine_closed",
        "error_class": "EngineClosed",
        "closing_reason": ENGINE_TEXT,
        "current": False,
    }


def test_a_later_failure_replaces_the_earlier(world: World) -> None:
    world.actions["alpha"] = raising(EngineClosed(ENGINE_TEXT))
    world.turn()
    world.scheduler.release("alpha")
    world.subtypes["alpha"] = "error_max_turns"
    world.turn()
    assert_recorded(world, FailureCause.LIMIT, "error_max_turns")


def test_the_failure_survives_a_restart(world: World) -> None:
    world.actions["alpha"] = raising(RuntimeError(ENGINE_TEXT))
    world.turn()
    before = world.status(detail=True)["last_failure"]
    world.restart()
    assert world.status(detail=True)["last_failure"] == before


def test_a_failure_logged_before_causes_reads_as_unknown(world: World) -> None:
    world.log.append(LineTurnEnded("alpha", None, None, True))
    assert world.status(detail=True)["last_failure"] == {
        "cause": "unknown",
        "error_class": None,
        "closing_reason": None,
        "current": True,
    }


def test_the_daemon_status_summary_gives_the_failure(world: World) -> None:
    world.actions["alpha"] = raising(EngineClosed(ENGINE_TEXT))
    world.turn()
    (summary,) = world.scheduler.line_summaries()
    assert summary["last_failure"] == world.status(detail=True)["last_failure"]
    assert summary["last_failure"] is not None


# The classifier, for the paths a real turn reaches only through a race.


def test_an_error_while_an_operator_stops_the_turn_is_interrupted() -> None:
    """An operator's stop cancels the turn, and a turn cancelled cleanly is not a
    failure. An engine that raises its own error as it is cancelled reaches the
    handler with the line marked interrupted, which only a race in a real turn
    reaches, so the classifier is asked directly."""
    assert raised_failure(
        EngineClosed(ENGINE_TEXT), started=True, returned=False, interrupted=True
    ) == (FailureCause.INTERRUPTED, "EngineClosed")


@pytest.mark.parametrize(
    ("error", "started", "returned", "cause"),
    [
        (RuntimeError(), False, False, FailureCause.NOT_STARTED),
        (RuntimeError(), True, False, FailureCause.ENGINE_ERROR),
        (RuntimeError(), True, True, FailureCause.UNKNOWN),
        (EngineRefused(), False, False, FailureCause.REFUSED),
        (EngineRefused(), True, False, FailureCause.REFUSED),
        (EngineClosed(), True, False, FailureCause.ENGINE_CLOSED),
        (EngineClosed(), True, True, FailureCause.UNKNOWN),
    ],
)
def test_the_stage_and_type_choose_the_cause(
    error: Exception, started: bool, returned: bool, cause: FailureCause
) -> None:
    assert raised_failure(
        error, started=started, returned=returned, interrupted=False
    ) == (cause, type(error).__name__)


def test_a_type_name_that_is_not_an_identifier_gives_no_class() -> None:
    odd = cast(type[Exception], type("not an identifier", (Exception,), {}))
    long = cast(type[Exception], type("E" * 65, (Exception,), {}))
    for kind in (odd, long):
        assert raised_failure(
            kind(), started=True, returned=False, interrupted=False
        ) == (FailureCause.ENGINE_ERROR, None)


def test_an_unlisted_subtype_gives_no_class() -> None:
    assert reported_failure("success but not") == (FailureCause.ENGINE_REPORTED, None)


def test_every_listed_subtype_is_a_valid_class() -> None:
    for subtype, cause in RESULT_FAILURES.items():
        LineTurnEnded("alpha", None, None, True, cause, subtype)


def test_the_log_text_gives_the_class_only_when_there_is_one() -> None:
    assert failure_text((FailureCause.LIMIT, None)) == "limit"
    assert failure_text((FailureCause.LIMIT, "length")) == "limit, class length"


# The record's own checks and its encoding.


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ((None, None, FailureCause.UNKNOWN), "failure is given only with failed"),
        ((None, True, None, "RuntimeError"), "failure_class is given only with"),
        ((None, True, FailureCause.UNKNOWN, "has space"), "failure_class must be"),
        ((None, True, FailureCause.UNKNOWN, "E" * 65), "failure_class must be"),
        ((None, True, FailureCause.UNKNOWN, ""), "failure_class must be"),
        ((None, True, "unknown"), "failure must be a failure cause"),
    ],
)
def test_the_record_refuses_a_malformed_failure(
    fields: tuple[object, ...], message: str
) -> None:
    with pytest.raises(InvalidField, match=message):
        LineTurnEnded("alpha", None, *fields)  # pyright: ignore[reportArgumentType]


def test_the_wire_omits_the_failure_when_null_and_round_trips_it() -> None:
    plain = LineTurnEnded("alpha", None)
    assert "failure" not in json.loads(encode(plain))["data"]
    failed = LineTurnEnded("alpha", None, None, True, FailureCause.LIMIT, "length")
    data = json.loads(encode(failed))["data"]
    assert (data["failure"], data["failure_class"]) == ("limit", "length")
    assert decode(encode(failed)) == failed


def test_the_wire_refuses_a_cause_it_does_not_know() -> None:
    document = json.loads(encode(LineTurnEnded("alpha", None, None, True)))
    document["data"]["failure"] = "the engine's own words"
    with pytest.raises(DecodeError, match="failure has no value"):
        decode(json.dumps(document))


@pytest.mark.parametrize(
    "message, expected",
    [
        ("transport vanished\nsecond line private", "transport vanished"),
        ("x" * 240 + "hidden suffix", "x" * 240),
        ("Authorization: Bearer abcdef123", "Authorization: *** ***"),
        ("token=abcdef123", "token=***"),
    ],
)
def test_closing_reason_is_bounded_and_masked(
    world: World, message: str, expected: str
) -> None:
    world.actions["alpha"] = raising(EngineClosed(message))
    world.turn()
    end = last_end(world)
    assert end.closing_reason == expected
    assert decode(encode(end)) == end
    assert "hidden suffix" not in encode(end)
    assert "second line private" not in encode(end)
    assert "abcdef123" not in encode(end)


def test_closing_reason_withheld_when_screening_fails(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise RuntimeError("screen unavailable")

    monkeypatch.setattr(world.scheduler, "discloses", refuse)
    world.actions["alpha"] = raising(EngineClosed("private diagnostic"))
    world.turn()
    assert last_end(world).closing_reason is None
    assert "private diagnostic" not in encode(last_end(world))


@pytest.mark.parametrize("text", ["x" * 241, "first\nsecond", "tab\there"])
def test_closing_reason_contract(text: str) -> None:
    with pytest.raises(InvalidField, match="closing_reason"):
        LineTurnEnded(
            "alpha", None, None, True, FailureCause.ENGINE_CLOSED, "EngineClosed", text
        )


def test_closing_reason_disclosure_is_withheld(world: World) -> None:
    world.scheduler.set_disclosure_terms(("private diagnostic",))
    world.actions["alpha"] = raising(EngineClosed("private diagnostic"))
    world.turn()
    assert last_end(world).closing_reason is None
    assert "private diagnostic" not in encode(last_end(world))


def test_exception_class_is_also_disclosure_screened(world: World) -> None:
    world.scheduler.set_disclosure_terms(("engineclosed",))
    world.actions["alpha"] = raising(EngineClosed("transport vanished"))
    world.turn()
    end = last_end(world)
    assert end.closing_reason is None
    assert end.failure_class is None
    assert "EngineClosed" not in encode(end)


def test_disclosure_crossing_the_reason_cut_is_withheld(world: World) -> None:
    term = "private diagnostic across boundary"
    world.scheduler.set_disclosure_terms((term,))
    world.actions["alpha"] = raising(EngineClosed("x" * 230 + term))
    world.turn()
    assert last_end(world).closing_reason is None
    assert last_end(world).failure_class is None


def test_closing_reason_does_not_use_scratch_screening(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("automatic diagnostic spent scratch budget")

    monkeypatch.setattr(world.scheduler, "_screen_scratch", refuse)
    world.scheduler.set_disclosure_terms(("unrelated term",))
    world.actions["alpha"] = raising(EngineClosed("transport vanished"))
    world.turn()
    assert last_end(world).closing_reason == "transport vanished"


def stderr_of(text: str) -> evidence.StderrTail:
    tail = evidence.StderrTail()
    tail.append(text.encode())
    return tail


def test_the_tail_follows_the_message_in_the_closing_reason(world: World) -> None:
    error = EngineClosed("transport vanished", stderr=stderr_of("Error: refused\n"))
    world.actions["alpha"] = raising(error)
    world.turn()
    assert last_end(world).closing_reason == (
        f"transport vanished{evidence.STDERR_JOINER}Error: refused"
    )


@pytest.mark.parametrize("secret", ["alpha-line1\nbravo-line2", "pass  with  gaps"])
def test_a_configured_secret_with_whitespace_in_the_tail_is_masked(
    world: World, secret: str
) -> None:
    """Round 18 audit of ababdcd, finding 2, through the scheduler itself."""
    world.log.secrets = lambda: (secret,)
    tail = stderr_of(f"Error: refused with {secret} as given\n")
    world.actions["alpha"] = raising(EngineClosed("transport vanished", stderr=tail))
    world.turn()
    end = last_end(world)
    assert end.closing_reason == (
        f"transport vanished{evidence.STDERR_JOINER}Error: refused with *** as given"
    )
    assert secret not in encode(end)
    assert " ".join(secret.split()) not in encode(end)
    assert secret.split()[0] not in encode(end)


def test_a_secret_across_a_kept_turns_mark_is_masked(world: World) -> None:
    """Round 18 audit of 5afb120, its own case, through the scheduler itself."""
    literal = "secret-value"
    world.log.secrets = lambda: (literal,)
    tail = stderr_of("old secret-")
    tail.mark_turn()
    tail.append(b"value tail\n")
    world.actions["alpha"] = raising(EngineClosed("transport vanished", stderr=tail))
    world.turn()
    end = last_end(world)
    assert end.closing_reason == f"transport vanished{evidence.STDERR_JOINER}*** tail"
    assert "ret-value" not in encode(end) and "secret-" not in encode(end)


def test_the_first_line_of_the_reason_is_home_masked(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 18 audit of 5afb120. Only the tail was home masked."""
    monkeypatch.setenv("HOME", "/home/alex")
    tail = stderr_of("Error: cannot open /home/alex/.codex: denied\n")
    error = EngineClosed("cannot open '/home/alex': denied", stderr=tail)
    world.actions["alpha"] = raising(error)
    world.turn()
    end = last_end(world)
    assert end.closing_reason == (
        f"cannot open '~': denied{evidence.STDERR_JOINER}"
        "Error: cannot open ~/.codex: denied"
    )
    assert "alex" not in encode(end)


def test_a_disclosure_term_in_the_tail_withholds_the_reason(world: World) -> None:
    world.scheduler.set_disclosure_terms(("private diagnostic",))
    tail = stderr_of("Error: private diagnostic\n")
    world.actions["alpha"] = raising(EngineClosed("transport vanished", stderr=tail))
    world.turn()
    assert last_end(world).closing_reason is None
    assert "private diagnostic" not in encode(last_end(world))


def test_literal_credential_crossing_reason_cut_is_masked(world: World) -> None:
    literal = "opaquevalue" * 3
    world.log.secrets = lambda: (literal,)
    world.actions["alpha"] = raising(EngineClosed("x" * 230 + literal))
    world.turn()
    end = last_end(world)
    assert end.closing_reason == "x" * 230 + "***"
    assert literal[:10] not in encode(end)


@pytest.mark.parametrize(
    "reason, expected",
    [
        ("provider refused this request", "provider refused this request"),
        ("hostile\n\x1b[31m\x00text", "hostile  [31m text"),
        ("x" * 500, "x" * 240),
        ("x" * 65537, None),
        ("token=abcdef123", "token=***"),
    ],
)
def test_reported_reason_reaches_end_status_and_hold(
    world: World, reason: str, expected: str | None, capsys: pytest.CaptureFixture[str]
) -> None:
    world.reason = reason
    world.failure_class = "provider_safety_refusal"
    world.subtypes["alpha"] = "failed"
    world.turn()
    end = last_end(world)
    assert end.closing_reason == expected
    assert end.failure_class == "provider_safety_refusal"
    assert end.failure == FailureCause.REFUSED
    assert decode(encode(end)) == end
    assert world.status(detail=False)["last_failure"]["closing_reason"] == expected
    line = world.log.state.lines["alpha"]
    assert line.held_by is not None
    question = world.log.state.messages[line.held_by]
    diagnostic_log = capsys.readouterr().err
    assert "provider_safety_refusal" in diagnostic_log
    assert "provider_safety_refusal" in question.body
    assert "Untrusted engine diagnostic" not in question.body
    if expected:
        assert expected not in question.body
        assert expected not in diagnostic_log


def test_reported_reason_screen_fails_closed(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.reason = "private text"

    def discloses(*args: str) -> bool:
        return True

    monkeypatch.setattr(world.scheduler, "discloses", discloses)
    world.subtypes["alpha"] = "failed"
    world.turn()
    assert last_end(world).closing_reason is None


def test_reported_reason_screen_sees_suffix_before_truncation(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def discloses(*texts: str) -> bool:
        return any("withhold-this" in text for text in texts)

    monkeypatch.setattr(world.scheduler, "discloses", discloses)
    world.reason = "x" * 300 + "withhold-this"
    world.subtypes["alpha"] = "failed"
    world.turn()
    assert last_end(world).closing_reason is None


@pytest.mark.parametrize("separator", ["\x1b", "\t", "\n", "\x00", "\u200b"])
def test_control_separated_credential_is_masked(world: World, separator: str) -> None:
    world.reason = f"token{separator}=unregistered-value"
    world.subtypes["alpha"] = "failed"
    world.turn()
    end = last_end(world)
    assert end.closing_reason is not None
    assert "unregistered-value" not in encode(end)
    assert "***" in end.closing_reason
    line = world.log.state.lines["alpha"]
    assert line.held_by is not None
    assert "unregistered-value" not in world.log.state.messages[line.held_by].body
