"""The managed export boundary, including refusals and durable attention."""

import asyncio
import json
import os
from pathlib import Path
from typing import cast

import pytest

from dromon import governorstatus as gs
from dromon.codec import decode, encode
from dromon.daemon import Daemon
from dromon.eventlog import EventLog, LogError
from dromon.model import (
    InvalidField,
    LineAddress,
    LineCreated,
    MessageKind,
    MessageSent,
    OperatorAddress,
    OperatorInputRecorded,
    OperatorRegistered,
)
from dromon.paths import ProjectPaths
from dromon.projectconfig import ProjectConfig, parse
from dromon.protocol import Operation, Request
from test_daemon import held_scheduler

NOW = "2026-12-01T23:00:00Z"
LATER = "2026-12-02T00:00:00Z"


@pytest.fixture
def paths(tmp_path: Path) -> ProjectPaths:
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    return ProjectPaths(tmp_path, state, state)


def config(paths: ProjectPaths) -> gs.StatusExport:
    return gs.StatusExport("sample", paths.state_dir / "attention.json")


def command(operation: str, args: dict[str, object] | None = None) -> bytes:
    return (
        json.dumps({"v": 1, "id": "r", "op": operation, "args": args or {}}) + "\n"
    ).encode()


def test_export_is_off_by_default_and_strictly_parsed() -> None:
    assert parse("version = 1").governor_status_export is None
    found = parse(
        "version = 1\n[governor_status_export]\n"
        'project = "sample"\npath = "/state/attention.json"'
    )
    assert found.governor_status_export == gs.StatusExport(
        "sample", Path("/state/attention.json")
    )


@pytest.mark.parametrize(
    "value",
    [
        True,
        [],
        {},
        {"project": "sample", "path": "relative"},
        {"project": "sample", "path": "/state/../outside"},
        {"project": "sample", "path": "/state//attention.json"},
        {"project": "sample", "path": "/state/attention.json", "enabled": True},
        {"project": "bad project", "path": "/state/attention.json"},
        {"project": "sample", "path": True},
        {"project": "sample", "path": "/state/\x00"},
    ],
)
def test_bad_export_configuration_is_refused(value: object) -> None:
    with pytest.raises(gs.ExportError):
        gs.parse_export(value)


def test_snapshot_is_bounded_metadata_with_explicit_absence(
    paths: ProjectPaths,
) -> None:
    payload = gs.snapshot(config(paths), 7, NOW, None)
    assert len(payload) <= gs.MAX_EXPORT_BYTES
    assert json.loads(payload) == {
        "version": 1,
        "project": "sample",
        "snapshot_revision": 7,
        "generated_at": NOW,
        "last_operator_input": None,
    }
    assert (
        json.loads(gs.snapshot(config(paths), 8, LATER, NOW))["last_operator_input"]
        == NOW
    )


@pytest.mark.parametrize("revision", [-1, True, 2**63])
def test_invalid_revision_is_refused(paths: ProjectPaths, revision: int) -> None:
    with pytest.raises(gs.ExportError):
        gs.snapshot(config(paths), revision, NOW, None)


def test_invalid_export_time_is_refused(paths: ProjectPaths) -> None:
    with pytest.raises(InvalidField):
        gs.snapshot(config(paths), 0, "yesterday", None)


def test_atomic_replacement_keeps_old_reader_and_private_mode(
    paths: ProjectPaths,
) -> None:
    export = config(paths)
    first = gs.snapshot(export, 1, NOW, None)
    second = gs.snapshot(export, 2, LATER, NOW)
    gs.write_export(export, paths, first)
    with export.path.open("rb") as old_reader:
        gs.write_export(export, paths, second)
        assert old_reader.read() == first
    assert export.path.read_bytes() == second
    assert export.path.stat().st_mode & 0o777 == 0o600
    assert sorted(p.name for p in paths.state_dir.iterdir()) == [export.path.name]


def test_unallowlisted_path_is_refused_without_creation(paths: ProjectPaths) -> None:
    outside = gs.StatusExport("sample", paths.root / "outside.json")
    with pytest.raises(gs.ExportError, match="outside protected"):
        gs.write_export(outside, paths, b"{}")
    assert not outside.path.exists()


@pytest.mark.parametrize(
    "kind", ["link", "hardlink", "fifo", "public", "foreign", "deep"]
)
def test_unsafe_existing_destination_is_unchanged(
    paths: ProjectPaths,
    kind: str,
) -> None:
    export = config(paths)
    target = paths.state_dir / "untouched"
    target.write_bytes(b"untouched")
    target.chmod(0o600)
    if kind == "link":
        export.path.symlink_to(target)
    elif kind == "hardlink":
        os.link(target, export.path)
    elif kind == "fifo":
        os.mkfifo(export.path, mode=0o600)
    elif kind == "public":
        export.path.write_bytes(b"untouched")
        export.path.chmod(0o644)
    elif kind == "deep":
        export.path.write_bytes(b"[" * 2000 + b"]" * 2000)
        export.path.chmod(0o600)
    else:
        export.path.write_bytes(b"unrelated private state")
        export.path.chmod(0o600)
    before = export.path.lstat()
    with pytest.raises(OSError):
        gs.write_export(export, paths, gs.snapshot(export, 1, NOW, None))
    assert export.path.lstat() == before
    assert target.read_bytes() == b"untouched"


def test_symlinked_parent_is_refused(paths: ProjectPaths) -> None:
    real = paths.state_dir / "real"
    real.mkdir(mode=0o700)
    alias = paths.state_dir / "alias"
    alias.symlink_to(real, target_is_directory=True)
    export = gs.StatusExport("sample", alias / "attention.json")
    with pytest.raises(OSError):
        gs.write_export(export, paths, b"{}")
    assert not (real / "attention.json").exists()


def test_public_ancestor_below_state_boundary_is_refused(paths: ProjectPaths) -> None:
    public = paths.state_dir / "public"
    public.mkdir(mode=0o755)
    public.chmod(0o755)
    private = public / "private"
    private.mkdir(mode=0o700)
    export = gs.StatusExport("sample", private / "attention.json")
    with pytest.raises(OSError):
        gs.write_export(export, paths, b"{}")
    assert not export.path.exists()


def test_oversized_write_and_failed_replace_preserve_previous_snapshot(
    paths: ProjectPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    export = config(paths)
    first = gs.snapshot(export, 1, NOW, None)
    gs.write_export(export, paths, first)
    with pytest.raises(gs.ExportError):
        gs.write_export(export, paths, b"x" * (gs.MAX_EXPORT_BYTES + 1))

    def fail(*args: object, **kwargs: object) -> None:
        raise OSError("injected failure")

    monkeypatch.setattr(gs.os, "replace", fail)
    with pytest.raises(OSError):
        gs.write_export(export, paths, gs.snapshot(export, 2, LATER, NOW))
    assert export.path.read_bytes() == first
    assert sorted(p.name for p in paths.state_dir.iterdir()) == [export.path.name]


def test_attention_survives_replay_and_clock_rollback(paths: ProjectPaths) -> None:
    with EventLog(paths.event_log) as log:
        for at in (LATER, NOW):
            event = OperatorInputRecorded("send", at)
            assert decode(encode(event)) == event
            log.append(event)
        log.write_snapshot()
    with EventLog(paths.event_log, snapshots=True) as log:
        assert log.start.snapshot == "used"
        assert log.state.last_operator_input == LATER
    with EventLog(paths.event_log) as log:
        assert log.state.last_operator_input == LATER


@pytest.mark.parametrize("action, at", [("status", NOW), ("send", "bad time")])
def test_invalid_attention_event_is_refused(action: str, at: str) -> None:
    with pytest.raises(InvalidField):
        OperatorInputRecorded(action, at)


@pytest.mark.parametrize("operation", ["send", "answer", "release"])
def test_decoded_operator_attempt_counts_even_when_action_is_refused(
    paths: ProjectPaths,
    operation: str,
) -> None:
    with EventLog(paths.event_log) as log:
        daemon = Daemon(paths, log, NOW, held_scheduler(log))
        response = asyncio.run(daemon.respond_operator(command(operation)))
        assert not response.ok
        assert log.state.last_operator_input is not None
        assert log.last_seq == 1


def test_reads_malformed_input_internal_calls_and_quoted_text_do_not_count(
    paths: ProjectPaths,
) -> None:
    with EventLog(paths.event_log) as log:
        daemon = Daemon(paths, log, NOW, held_scheduler(log))
        asyncio.run(daemon.respond_operator(command("status")))
        asyncio.run(daemon.respond_operator(b"malformed\n"))
        daemon.execute(Request("r", Operation.RELEASE, {}))
        log.append(LineCreated("alpha", "claude-opus-5-5", "subscription"))
        log.append(OperatorRegistered("ana"))
        log.append(
            MessageSent(
                "m",
                LineAddress("alpha"),
                OperatorAddress("ana"),
                MessageKind.NOTE,
                "@ana says send, answer and release now",
            )
        )
        assert log.state.last_operator_input is None


def test_attention_storage_failure_prevents_action(
    paths: ProjectPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with EventLog(paths.event_log) as log:
        daemon = Daemon(paths, log, NOW, held_scheduler(log))

        def fail(event: object) -> None:
            raise LogError("injected failure")

        monkeypatch.setattr(log, "append", fail)
        response = asyncio.run(daemon.respond_operator(command("send")))
        assert not response.ok
        assert "action not attempted" in cast(str, response.error_message)
        assert log.last_seq == 0


def test_successful_operator_send_records_attention_before_message(
    paths: ProjectPaths,
) -> None:
    with EventLog(paths.event_log) as log:
        log.append(LineCreated("alpha", "claude-opus-5-5", "subscription"))
        daemon = Daemon(paths, log, NOW, held_scheduler(log))
        response = asyncio.run(
            daemon.respond_operator(
                command(
                    "send",
                    {"recipient": "alpha", "body": "work", "operator": "ana"},
                )
            )
        )
        assert response.ok
        assert log.state.last_operator_input is not None
        assert len(log.state.messages) == 1


def test_reload_cannot_redirect_export(paths: ProjectPaths) -> None:
    config_file = paths.state_dir / "dromon.toml"
    config_file.write_text(
        'version = 1\n[governor_status_export]\nproject = "sample"\n'
        f'path = "{paths.state_dir / "attention.json"}"\n'
    )
    with EventLog(paths.event_log) as log:
        daemon = Daemon(paths, log, NOW, held_scheduler(log))
        response = daemon.execute(Request("r", Operation.RELOAD_PROJECT, {}))
        assert not response.ok
        assert "restart" in cast(str, response.error_message)
        assert daemon.project.governor_status_export is None


def test_export_loop_writes_once_and_stops_without_a_model(
    paths: ProjectPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with EventLog(paths.event_log) as log:
        log.append(OperatorInputRecorded("send", NOW))
        daemon = Daemon(
            paths,
            log,
            NOW,
            held_scheduler(log),
            project=ProjectConfig(governor_status_export=config(paths)),
        )
        write = gs.write_export

        def write_and_stop(
            export: gs.StatusExport,
            project_paths: ProjectPaths,
            payload: bytes,
        ) -> None:
            write(export, project_paths, payload)
            # The worker only writes files. Signal completion on the event loop.

        monkeypatch.setattr(gs, "write_export", write_and_stop)

        async def run() -> None:
            task = asyncio.create_task(daemon.export_governor_status())
            try:
                async with asyncio.timeout(5):
                    while not config(paths).path.exists():
                        await asyncio.sleep(0.01)
                daemon.stop_requested.set()
                await task
            finally:
                daemon.stop_requested.set()
                await task

        asyncio.run(run())
        exported = json.loads(config(paths).path.read_bytes())
        assert exported["last_operator_input"] == NOW
        assert exported["snapshot_revision"] == log.last_seq
        assert daemon.governor_export_error is None


def test_disabled_export_creates_no_file(paths: ProjectPaths) -> None:
    with EventLog(paths.event_log) as log:
        daemon = Daemon(paths, log, NOW, held_scheduler(log))
        assert daemon.governor_status_payload() is None
        daemon.stop_requested.set()
        asyncio.run(daemon.export_governor_status())
        assert not config(paths).path.exists()


@pytest.mark.parametrize("verification", ["pending", "failed"])
def test_unverified_restore_cannot_be_exported(
    paths: ProjectPaths,
    verification: str,
) -> None:
    with EventLog(paths.event_log) as log:
        daemon = Daemon(
            paths,
            log,
            NOW,
            held_scheduler(log),
            project=ProjectConfig(governor_status_export=config(paths)),
        )
        log.start.verified = verification
        with pytest.raises(gs.ExportError, match="not verified"):
            daemon.governor_status_payload()


def test_export_failure_is_reported_without_stopping_daemon(
    paths: ProjectPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with EventLog(paths.event_log) as log:
        daemon = Daemon(
            paths,
            log,
            NOW,
            held_scheduler(log),
            project=ProjectConfig(governor_status_export=config(paths)),
        )

        async def stop_after_failure() -> None:
            async def fail(*args: object) -> None:
                daemon.stop_requested.set()
                raise OSError("untrusted detail must not reach status")

            monkeypatch.setattr(asyncio, "to_thread", fail)
            await daemon.export_governor_status()

        asyncio.run(stop_after_failure())
        assert daemon.status()["governor_status_export"] == {
            "enabled": True,
            "error": "write_failed",
        }
        assert not config(paths).path.exists()


def test_export_refuses_valid_snapshot_with_outside_hardlink(
    paths: ProjectPaths,
) -> None:
    export = config(paths)
    outside = paths.root / "outside.json"
    previous = gs.snapshot(export, 1, NOW, None)
    outside.write_bytes(previous)
    outside.chmod(0o600)
    os.link(outside, export.path)
    with pytest.raises(OSError, match="^the output file has multiple links$"):
        gs.write_export(export, paths, gs.snapshot(export, 2, LATER, NOW))
    assert export.path.read_bytes() == previous
    assert outside.read_bytes() == previous
