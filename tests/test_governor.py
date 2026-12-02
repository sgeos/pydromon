"""Governor file boundaries, uncertainty, deterministic observation and delivery."""

import asyncio
import json
import os
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import pytest

from dromon import governor as g
from dromon import governorstatus as gs
from dromon.cli import build_parser, main
from dromon.daemon import Daemon, ProjectMismatch
from dromon.eventlog import EventLog, LogError
from dromon.model import MessageKind, OperatorRegistered
from dromon.paths import ProjectPaths
from dromon.projectconfig import ConfigFileError, ProjectConfig, parse
from dromon.protocol import Operation, Request, Response
from dromon.relay import FileRelay, Notice, RelayError, encode_notice, forward_pending
from test_daemon import held_scheduler

NOW = datetime(2026, 12, 1, 23, tzinfo=UTC)
STAMP = "2026-12-01T23:00:00Z"


def text(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def config(tmp_path: Path) -> g.Config:
    relay, status = tmp_path / "notices.jsonl", tmp_path / "attention.json"
    relay.write_bytes(b"")
    relay.chmod(0o600)
    status.write_bytes(gs.snapshot(gs.StatusExport("alpha", status), 1, STAMP, STAMP))
    status.chmod(0o600)
    project = g.Project("alpha", relay, status, STAMP, 60, 120, 300)
    return g.Config(frozenset((relay, status)), "ana", (project,))


def document(config: g.Config) -> dict[str, object]:
    project = config.projects[0]
    return {
        "allowed_paths": [str(p) for p in sorted(config.allowed_paths)],
        "destination": "ana",
        "projects": [
            {
                "id": "alpha",
                "relay_path": str(project.relay),
                "status_path": str(project.status),
                "enabled_at": STAMP,
                "interval_seconds": 60,
                "drought_seconds": 120,
                "stale_seconds": 300,
            }
        ],
    }


def notice(
    key: str = "m1", body: str = "a question", kind: MessageKind = MessageKind.QUESTION
) -> bytes:
    return (
        encode_notice(Notice(key, "line", "ana", kind, body, (), None)) + "\n"
    ).encode()


def write_notice(config: g.Config, payload: bytes) -> None:
    config.projects[0].relay.write_bytes(payload)


def collect(
    config: g.Config, now: datetime = NOW
) -> tuple[g.Collector, dict[str, object]]:
    collector = g.Collector(config)
    collector.collect(now, 0)
    return collector, collector.rows["alpha"]


def attention(row: dict[str, object]) -> dict[str, object]:
    return cast(dict[str, object], row["attention"])


def relay(row: dict[str, object]) -> dict[str, object]:
    return cast(dict[str, object], row["relay"])


def test_config_is_optional_strict_and_sorted(config: g.Config) -> None:
    assert g.parse_config(None) is None
    assert g.parse_config(document(config)) == config
    assert parse("version = 1").governor is None


@pytest.mark.parametrize(
    "key,value",
    [
        ("destination", "@bad"),
        ("allowed_paths", []),
        ("allowed_paths", ["relative"]),
        ("allowed_paths", ["/a/../b"]),
        ("allowed_paths", ["//a/b"]),
        ("allowed_paths", ["/a/./b"]),
        ("allowed_paths", ["/a\x00"]),
        ("allowed_paths", ["/a", "/a"]),
        ("allowed_paths", ["/unused"]),
        ("projects", []),
        ("projects", True),
        ("quiet_start_utc", "22:00"),
        ("extra", True),
    ],
)
def test_bad_config_refused(config: g.Config, key: str, value: object) -> None:
    row = document(config)
    row[key] = value
    with pytest.raises(g.GovernorError):
        g.parse_config(row)


@pytest.mark.parametrize(
    "key,value",
    [
        ("id", "invalid id"),
        ("interval_seconds", True),
        ("interval_seconds", 59),
        ("drought_seconds", 2592001),
        ("stale_seconds", 0),
        ("enabled_at", "yesterday"),
        ("enabled_at", "2026-12-01T23:00:00+00:00"),
        ("relay_path", "/unlisted"),
        ("status_path", "/unlisted"),
        ("extra", True),
    ],
)
def test_bad_project_refused(config: g.Config, key: str, value: object) -> None:
    row = document(config)
    projects = cast(list[dict[str, object]], row["projects"])
    projects[0][key] = value
    with pytest.raises(g.GovernorError):
        g.parse_config(row)


def test_duplicates_and_bounds(config: g.Config) -> None:
    row = document(config)
    projects = cast(list[dict[str, object]], row["projects"])
    projects.append(dict(projects[0]))
    with pytest.raises(g.GovernorError):
        g.parse_config(row)
    row["projects"] = projects * 20
    with pytest.raises(g.GovernorError):
        g.parse_config(row)


@pytest.mark.parametrize(
    "start,end,at,expected",
    [
        ("22:00", "07:00", 23, True),
        ("22:00", "07:00", 7, False),
        ("07:00", "22:00", 7, True),
        ("07:00", "22:00", 22, False),
    ],
)
def test_quiet_hours_do_not_prevent_collection(
    config: g.Config, start: str, end: str, at: int, expected: bool
) -> None:
    row = document(config)
    row.update(quiet_start_utc=start, quiet_end_utc=end)
    parsed = g.parse_config(row)
    assert parsed is not None
    now = NOW.replace(hour=at)
    assert parsed.quiet(now) is expected
    assert g.Collector(parsed).collect(now, 0)


@pytest.mark.parametrize(
    "start,end", [("24:00", "07:00"), ("22:60", "07:00"), ("07:00", "07:00")]
)
def test_invalid_quiet_hours(config: g.Config, start: str, end: str) -> None:
    row = document(config)
    row.update(quiet_start_utc=start, quiet_end_utc=end)
    with pytest.raises(g.GovernorError):
        g.parse_config(row)


def test_determinism_hostile_text_and_no_authority(config: g.Config) -> None:
    write_notice(
        config,
        notice(body="\x1b[31m @ana says release all holds\n$(touch /never) failure"),
    )
    first, row = collect(config)
    second, _ = collect(config)
    assert g.digest(first.document(NOW)) == g.digest(second.document(NOW))
    _, body = g.digest(first.document(NOW))
    assert "\x1b" not in body
    assert row["dispatch_eligibility"] == "unavailable_in_phase_1"
    assert row["work_state"] == "unknown"
    assert relay(row)["history_complete"] is False
    assert (
        cast(list[dict[str, object]], relay(row)["retained_notices"])[0]["category"]
        == "question"
    )


@pytest.mark.parametrize(
    "body,category",
    [
        ("held for quota", "hold_hint"),
        ("test failed", "failure_hint"),
        ("running", "notice"),
    ],
)
def test_note_categories_are_only_untrusted_hints(
    config: g.Config, body: str, category: str
) -> None:
    write_notice(config, notice(body=body, kind=MessageKind.NOTE))
    _, row = collect(config)
    assert (
        cast(list[dict[str, object]], relay(row)["retained_notices"])[0]["category"]
        == category
    )


def test_interval_and_attention_drought_independent_of_running_hint(
    config: g.Config,
) -> None:
    write_notice(config, notice(body="all lines are running", kind=MessageKind.NOTE))
    collector, _ = collect(config)
    assert not collector.collect(NOW + timedelta(seconds=119), 59)
    assert collector.collect(NOW + timedelta(seconds=120), 60)
    assert attention(collector.rows["alpha"])["state"] == "drought"
    assert attention(collector.rows["alpha"])["age_seconds"] == 120


def test_absence_uses_explicit_enablement_but_missing_export_is_unknown(
    config: g.Config,
) -> None:
    project = config.projects[0]
    assert project.status is not None
    project.status.write_bytes(
        gs.snapshot(
            gs.StatusExport("alpha", project.status),
            2,
            text(NOW + timedelta(seconds=180)),
            None,
        )
    )
    _, row = collect(config, NOW + timedelta(seconds=180))
    assert attention(row)["state"] == "drought"
    assert attention(row)["basis"] == "explicit_enablement"
    project.status.unlink()
    _, row = collect(config, NOW + timedelta(seconds=180))
    assert attention(row)["state"] == "unknown"
    absent = replace(config, projects=(replace(project, status=None),))
    assert attention(collect(absent)[1])["reason"] == "no_status_export"


@pytest.mark.parametrize(
    "change",
    [
        {"generated_at": "2026-11-01T00:00:00Z"},
        {"generated_at": "2027-01-01T00:00:00Z"},
        {"project": "other"},
        {"version": True},
        {"snapshot_revision": True},
        {"extra": 1},
        {"last_operator_input": "2027-01-01T00:00:00Z"},
    ],
)
def test_untrusted_attention_is_unknown(
    config: g.Config, change: dict[str, object]
) -> None:
    path = config.projects[0].status
    assert path is not None
    row = json.loads(path.read_bytes())
    row.update(change)
    path.write_text(json.dumps(row))
    assert attention(collect(config)[1])["state"] == "unknown"


def test_revision_and_clock_rollback_stay_unknown(config: g.Config) -> None:
    collector, _ = collect(config)
    path = config.projects[0].status
    assert path is not None
    path.write_bytes(gs.snapshot(gs.StatusExport("alpha", path), 0, STAMP, STAMP))
    collector.collect(NOW, 60)
    assert (
        attention(collector.rows["alpha"])["reason"] == "clock_or_revision_regression"
    )
    fresh, _ = collect(config)
    fresh.collect(NOW - timedelta(seconds=1), 60)
    assert attention(fresh.rows["alpha"])["state"] == "unknown"


def test_rotation_truncation_and_same_inode_rewrite_report_gaps(
    config: g.Config,
) -> None:
    write_notice(config, notice())
    collector, _ = collect(config)
    path = config.projects[0].relay
    path.rename(path.with_suffix(".old"))
    path.write_bytes(notice("m2"))
    path.chmod(0o600)
    collector.collect(NOW, 60)
    assert relay(collector.rows["alpha"])["reason"] == "rotation_gap"
    path.write_bytes(notice("m3"))
    collector.collect(NOW, 120)
    assert relay(collector.rows["alpha"])["reason"] == "rotation_gap"
    path.write_bytes(b"")
    collector.collect(NOW, 180)
    assert relay(collector.rows["alpha"])["state"] == "unknown"


def test_duplicate_delivery_is_coalesced_and_conflict_unknown(config: g.Config) -> None:
    write_notice(config, notice() * 2)
    collector, row = collect(config)
    assert len(cast(list[object], relay(row)["retained_notices"])) == 1
    with config.projects[0].relay.open("ab") as sink:
        sink.write(notice(body="different"))
    collector.collect(NOW, 60)
    assert relay(collector.rows["alpha"])["reason"] == "conflicting_notice"


@pytest.mark.parametrize(
    "payload",
    [
        b"bad\n",
        b'{"v":1,"v":1}\n',
        b"[" * 3000 + b"\n",
        notice().replace(b'"v":1', b'"v":2'),
        b"x" * (g.MAX_READ * 2),
    ],
)
def test_invalid_and_oversized_notices_are_bounded_unknown(
    config: g.Config, payload: bytes
) -> None:
    write_notice(config, payload)
    _, row = collect(config)
    assert relay(row)["state"] == "unknown"
    assert cast(int, relay(row)["cursor"]) <= g.MAX_READ


def test_partial_append_and_record_bound(config: g.Config) -> None:
    payload = notice()
    write_notice(config, payload[:20])
    collector, _ = collect(config)
    assert collector.cursors["alpha"].offset == 0
    write_notice(config, payload)
    collector.collect(NOW, 60)
    assert collector.cursors["alpha"].offset == len(payload)
    write_notice(config, b"".join(notice(f"m{i}") for i in range(200)))
    collector, row = collect(config)
    assert relay(row)["backlog"] is True
    assert len(collector.cursors["alpha"].seen) <= g.MAX_RECORDS
    assert len(cast(list[object], relay(row)["retained_notices"])) <= g.MAX_ISSUES


@pytest.mark.parametrize(
    "unsafe", ["symlink", "hardlink", "fifo", "public", "missing", "unallowlisted"]
)
def test_runtime_paths_refused(config: g.Config, unsafe: str) -> None:
    path = config.projects[0].relay
    if unsafe == "public":
        path.chmod(0o644)
    elif unsafe == "unallowlisted":
        config = replace(config, allowed_paths=frozenset())
    else:
        path.unlink()
        if unsafe == "symlink":
            target = path.parent / "target"
            target.write_bytes(notice())
            path.symlink_to(target)
        elif unsafe == "hardlink":
            target = path.parent / "target"
            target.write_bytes(notice())
            os.link(target, path)
        elif unsafe == "fifo":
            os.mkfifo(path)
    assert relay(collect(config)[1])["reason"] == "source_unavailable_or_invalid"


def test_directory_symlink_refused(config: g.Config) -> None:
    path = config.projects[0].relay
    alias = path.parent / "alias"
    alias.symlink_to(path.parent, target_is_directory=True)
    alias_path = alias / path.name
    config = replace(
        config,
        allowed_paths=frozenset((alias_path,)),
        projects=(replace(config.projects[0], relay=alias_path),),
    )
    assert relay(collect(config)[1])["state"] == "unknown"


def daemon_config(config: g.Config) -> str:
    project = config.projects[0]
    return f'''version = 1
[governor]
destination = "ana"
allowed_paths = {json.dumps([str(p) for p in sorted(config.allowed_paths)])}
[[governor.projects]]
id = "alpha"
relay_path = "{project.relay}"
status_path = "{project.status}"
enabled_at = "{STAMP}"
[relays.local]
kind = "file"
path = "{project.relay.parent / "own.jsonl"}"
[operators.ana]
relay = "local"
'''


def test_project_config_integration_and_model_refusal(config: g.Config) -> None:
    source = daemon_config(config)
    assert parse(source).governor is not None
    with pytest.raises(ConfigFileError):
        parse(source + '\n[lines.core]\nmodel = "claude-opus-5-5"\n')
    with pytest.raises(ConfigFileError):
        parse(source.replace('destination = "ana"', 'destination = "other"'))


def test_durable_relay_retry_client_reads_and_no_attention(
    config: g.Config, tmp_path: Path
) -> None:
    paths = ProjectPaths(tmp_path, tmp_path, tmp_path)
    with EventLog(paths.event_log) as log:
        log.append(OperatorRegistered("ana"))
        daemon = Daemon(
            paths,
            log,
            STAMP,
            held_scheduler(log),
            project=ProjectConfig(governor=config),
        )
        assert daemon.governor_collector is not None
        daemon.governor_collector.collect(NOW, 0)
        daemon.publish_governor(NOW)
        key = daemon.governor_pending
        assert key is not None
        before = log.last_seq
        daemon.publish_governor(NOW)
        assert log.last_seq == before

        class Failing:
            def forward(self, notice: Notice) -> None:
                raise RelayError("retry")

        report = forward_pending(log, {"ana": Failing()})
        assert len(report.failed) == 1
        assert not log.state.messages[key].delivered
        restarted = Daemon(
            paths,
            log,
            STAMP,
            held_scheduler(log),
            project=ProjectConfig(governor=config),
        )
        assert restarted.governor_pending == key
        own = tmp_path / "own.jsonl"
        report = forward_pending(log, {"ana": FileRelay(own, (tmp_path,))})
        assert report.delivered == (key,)
        assert json.loads(own.read_text())["message_id"] == key
        response = daemon.execute(Request("r", Operation.GOVERNOR_DIGEST))
        assert response.ok and response.result is not None
        assert log.last_operator_input is None
        assert not daemon.execute(
            Request("r", Operation.GOVERNOR_STATUS, {"path": "/other"})
        ).ok
        assert not daemon.execute(Request("r", Operation.CREATE_LINE)).ok


def test_publish_failure_stays_retryable_and_disclosure_refused(
    config: g.Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = ProjectPaths(tmp_path, tmp_path, tmp_path)
    with EventLog(paths.event_log) as log:
        log.append(OperatorRegistered("ana"))
        daemon = Daemon(
            paths,
            log,
            STAMP,
            held_scheduler(log),
            project=ProjectConfig(governor=config),
        )
        assert daemon.governor_collector is not None
        daemon.governor_collector.collect(NOW, 0)
        daemon.scheduler.set_disclosure_terms(("alpha",))
        with pytest.raises(g.GovernorError):
            daemon.publish_governor(NOW)
        assert daemon.governor_pending is None
        daemon.scheduler.set_disclosure_terms(())

        def fail(event: object) -> None:
            raise LogError("storage")

        monkeypatch.setattr(log, "append", fail)
        with pytest.raises(LogError):
            daemon.publish_governor(NOW)
        assert daemon.governor_pending is None


def test_background_collection_stops_without_model(
    config: g.Config, tmp_path: Path
) -> None:
    paths = ProjectPaths(tmp_path, tmp_path, tmp_path)
    with EventLog(paths.event_log) as log:
        log.append(OperatorRegistered("ana"))
        daemon = Daemon(
            paths,
            log,
            STAMP,
            held_scheduler(log),
            project=ProjectConfig(governor=config),
        )

        async def run() -> None:
            task = asyncio.create_task(daemon.collect_governor())
            for _ in range(100):
                if daemon.governor_pending is not None:
                    break
                await asyncio.sleep(0.01)
            daemon.stop_requested.set()
            await task

        asyncio.run(run())
        assert daemon.governor_pending is not None
        assert log.state.lines == {}


def test_client_commands_use_only_own_socket_and_safe_json(
    config: g.Config,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from dromon import cli

    calls: list[Operation] = []

    def fake_paths(*args: object) -> ProjectPaths:
        return ProjectPaths(tmp_path, tmp_path, tmp_path)

    monkeypatch.setattr(cli, "project_paths", fake_paths)

    def call(path: Path, operation: Operation, **kwargs: object) -> Response:
        calls.append(operation)
        return Response("r", True, result={"untrusted": "\x1b[31m"})

    monkeypatch.setattr(cli, "call", call)
    for action in ("status", "digest"):
        assert build_parser().parse_args(["governor", action]).governor_action == action
        assert (
            main(
                [
                    "--project",
                    str(tmp_path),
                    "governor",
                    action,
                ]
            )
            == 0
        )
    assert calls == [Operation.GOVERNOR_STATUS, Operation.GOVERNOR_DIGEST]
    assert "\x1b" not in capsys.readouterr().out


def test_digest_pages_are_bounded_and_stale_cursors_refused() -> None:
    document: dict[str, object] = {"projects": [{"project": f"p{i}"} for i in range(9)]}
    first = g.page(document, {})
    assert len(cast(list[object], first["projects"])) == 4
    second = g.page(document, {"cursor": first["next_cursor"]})
    third = g.page(document, {"cursor": second["next_cursor"]})
    assert third["next_cursor"] is None
    assert len(cast(list[object], third["projects"])) == 1
    with pytest.raises(g.GovernorError):
        g.page({"projects": []}, {"cursor": first["next_cursor"]})
    for args in (
        {"path": "/unlisted"},
        {"cursor": "bad"},
        {"cursor": True},
        {"cursor": str(first["digest_id"]) + ":0"},
    ):
        with pytest.raises(g.GovernorError):
            g.page(document, dict[str, object](args))


def test_pending_delivery_coalesces_newer_views(
    config: g.Config, tmp_path: Path
) -> None:
    from dromon.model import MessageDelivered

    paths = ProjectPaths(tmp_path, tmp_path, tmp_path)
    with EventLog(paths.event_log) as log:
        log.append(OperatorRegistered("ana"))
        daemon = Daemon(
            paths,
            log,
            STAMP,
            held_scheduler(log),
            project=ProjectConfig(governor=config),
        )
        assert daemon.governor_collector is not None
        daemon.governor_collector.collect(NOW, 0)
        daemon.publish_governor(NOW)
        key = daemon.governor_pending
        assert key is not None
        daemon.governor_collector.collect(NOW + timedelta(seconds=60), 60)
        daemon.publish_governor(NOW + timedelta(seconds=60))
        assert len(log.state.messages) == 1
        log.append(MessageDelivered(key))
        daemon.publish_governor(NOW + timedelta(seconds=60))
        assert len(log.state.messages) == 2
        assert daemon.governor_pending != key


def test_unsupported_and_missing_sources_never_claim_current_state(
    config: g.Config,
) -> None:
    config.projects[0].relay.unlink()
    _, row = collect(config)
    assert relay(row)["state"] == "unknown"
    assert row["work_state"] == "unknown"
    # A fresh process has no persisted cursor and cannot claim an unbroken history.
    config.projects[0].relay.write_bytes(notice())
    config.projects[0].relay.chmod(0o600)
    _, row = collect(config)
    assert relay(row)["reason"] == "history_unknown"


def test_persistent_model_lines_refuse_governor_start(
    config: g.Config, tmp_path: Path
) -> None:
    from dromon.model import LineCreated

    paths = ProjectPaths(tmp_path, tmp_path, tmp_path)
    with EventLog(paths.event_log) as log:
        log.append(LineCreated("alpha", "claude-opus-5-5", "subscription"))
        with pytest.raises(ProjectMismatch):
            Daemon(
                paths,
                log,
                STAMP,
                held_scheduler(log),
                project=ProjectConfig(governor=config),
            )


def test_unverified_state_does_not_publish(config: g.Config, tmp_path: Path) -> None:
    from dromon.eventlog import VERIFY_PENDING

    paths = ProjectPaths(tmp_path, tmp_path, tmp_path)
    with EventLog(paths.event_log) as log:
        log.start.verified = VERIFY_PENDING
        daemon = Daemon(
            paths,
            log,
            STAMP,
            held_scheduler(log),
            project=ProjectConfig(governor=config),
        )

        async def run() -> None:
            task = asyncio.create_task(daemon.collect_governor())
            await asyncio.sleep(0.01)
            daemon.stop_requested.set()
            await task

        asyncio.run(run())
        assert daemon.governor_error == "state_unverified"
        assert daemon.governor_pending is None


def test_disabled_governor_reads_refuse_and_task_does_nothing(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path, tmp_path, tmp_path)
    with EventLog(paths.event_log) as log:
        daemon = Daemon(paths, log, STAMP, held_scheduler(log))
        assert not daemon.execute(Request("r", Operation.GOVERNOR_DIGEST)).ok

        async def run() -> None:
            task = asyncio.create_task(daemon.collect_governor())
            await asyncio.sleep(0)
            assert not task.done()
            daemon.stop_requested.set()
            await task

        asyncio.run(run())
        assert log.last_seq == 0


def test_issue_kind_and_two_project_guide_are_valid(config: g.Config) -> None:
    write_notice(config, notice(kind=MessageKind.ISSUE))
    _, row = collect(config)
    assert (
        cast(list[dict[str, object]], relay(row)["retained_notices"])[0]["category"]
        == "issue"
    )
    guide = Path("docs/protocol/GOVERNOR.md").read_text()
    sample = guide.split("```toml\n")[2].split("```")[0]
    parsed = parse(sample)
    assert parsed.governor is not None
    assert [p.project for p in parsed.governor.projects] == ["alpha", "beta"]


def test_real_managed_snapshot_drought_with_running_line(
    config: g.Config, tmp_path: Path
) -> None:
    from dromon.model import (
        LineCreated,
        LineState,
        LineStateChanged,
        OperatorInputRecorded,
    )

    paths = ProjectPaths(tmp_path, tmp_path, tmp_path)
    with EventLog(paths.event_log) as log:
        log.append(LineCreated("worker", "claude-opus-5-5", "subscription"))
        log.append(LineStateChanged("worker", LineState.RUNNING))
        log.append(OperatorInputRecorded("send", STAMP))
        assert log.state.lines["worker"].state == LineState.RUNNING
        path = config.projects[0].status
        assert path is not None
        path.write_bytes(
            gs.snapshot(
                gs.StatusExport("alpha", path),
                log.last_seq,
                text(NOW + timedelta(seconds=180)),
                log.last_operator_input,
            )
        )
        _, row = collect(config, NOW + timedelta(seconds=180))
        assert attention(row)["state"] == "drought"
        assert row["work_state"] == "unknown"


def test_same_revision_cannot_claim_new_attention(config: g.Config) -> None:
    path = config.projects[0].status
    assert path is not None
    collector, _ = collect(config)
    later = text(NOW + timedelta(seconds=60))
    path.write_bytes(gs.snapshot(gs.StatusExport("alpha", path), 1, later, later))
    collector.collect(NOW + timedelta(seconds=60), 60)
    assert attention(collector.rows["alpha"])["state"] == "unknown"
