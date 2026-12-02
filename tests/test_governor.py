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
    assert attention(row)["basis"] == "export_claims_no_input_explicit_enablement"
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
        return Response(
            "r",
            True,
            result={
                "untrusted": "\x1b[31m",
                "attention": {"claimed": True, "basis": "export_claims_human_input"},
            },
        )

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
    output = capsys.readouterr().out
    assert "\x1b" not in output
    assert '"claimed": true' in output
    assert "export_claims_human_input" in output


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
        write_notice(config, notice("m-new", body="new question"))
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


@pytest.mark.parametrize("seconds", [True, 59, 60, 2592001])
def test_heartbeat_must_be_bounded_and_longer_than_collection(
    config: g.Config, seconds: object
) -> None:
    raw = document(config)
    raw["heartbeat_seconds"] = seconds
    with pytest.raises(g.GovernorError):
        g.parse_config(raw)


def test_four_unchanged_collections_deliver_once_then_small_heartbeat(
    config: g.Config, tmp_path: Path
) -> None:
    # Refresh claims without changing revision or input. Only presentation age and
    # collected_at change. Stay within the same drought classification.
    from dromon.model import MessageDelivered

    config = replace(
        config, projects=(replace(config.projects[0], drought=86400),), heartbeat=600
    )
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
        collector = daemon.governor_collector
        assert collector is not None
        for i in range(4):
            now = NOW + timedelta(seconds=i * 60)
            collector.collect(now, i * 60)
            daemon.publish_governor(now)
            if daemon.governor_pending is not None:
                log.append(MessageDelivered(daemon.governor_pending))
                daemon.governor_pending = None
        assert len(log.state.messages) == 1
        # A fresh export at the heartbeat deadline avoids a meaningful stale change.
        path = config.projects[0].status
        assert path is not None
        now = NOW + timedelta(seconds=600)
        path.write_bytes(
            gs.snapshot(gs.StatusExport("alpha", path), 1, text(now), STAMP)
        )
        collector.collect(now, 600)
        daemon.publish_governor(now)
        assert len(log.state.messages) == 2
        key = daemon.governor_pending
        assert key is not None
        body = log.state.messages[key].body
        assert len(body.encode()) < 512
        assert json.loads(body)["kind"] == "governor_heartbeat"
        assert "untrusted_excerpt" not in body


def test_quiet_hours_defer_changed_digest_and_heartbeat(
    config: g.Config, tmp_path: Path
) -> None:
    from dromon.model import MessageDelivered

    config = replace(config, quiet_start=23 * 60, quiet_end=0, heartbeat=600)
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
        collector = daemon.governor_collector
        assert collector is not None
        collector.collect(NOW, 0)
        daemon.publish_governor(NOW)
        assert not log.state.messages
        assert collector.rows  # Observation continues.
        end = NOW + timedelta(hours=1)
        daemon.publish_governor(end)
        key = daemon.governor_pending
        assert key is not None
        log.append(MessageDelivered(key))
        before = len(log.state.messages)
        # Enter the next quiet interval after heartbeat becomes due.
        daemon.publish_governor(NOW + timedelta(days=1))
        assert len(log.state.messages) == before


def test_carriage_return_is_invalid_record_not_permanent_partial(
    config: g.Config,
) -> None:
    damaged = notice().replace(b"a question", b"a\rquestion")
    payload = damaged + notice("m-after")
    write_notice(config, payload)
    collector, row = collect(config)
    assert relay(row)["cursor"] == len(payload)
    assert relay(row)["reason"] == "invalid_notice"
    retained = cast(list[dict[str, object]], relay(row)["retained_notices"])
    assert [issue["id"] for issue in retained] == ["m-after"]
    collector.collect(NOW, 60)
    assert relay(collector.rows["alpha"])["cursor"] == len(payload)


def test_complete_data_without_cursor_progress_reports_stall(
    config: g.Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_notice(config, notice())
    # Fault injection exercises the progress monitor independently of the parser.
    monkeypatch.setattr(g, "MAX_RECORDS", 0)
    collector, _ = collect(config)
    collector.collect(NOW, 60)
    assert relay(collector.rows["alpha"])["reason"] == "cursor_stalled"
    monkeypatch.setattr(g, "MAX_RECORDS", 128)
    collector.collect(NOW, 120)
    assert relay(collector.rows["alpha"])["cursor"] == len(notice())
    assert relay(collector.rows["alpha"])["reason"] != "cursor_stalled"


def test_valid_notice_with_duplicate_key_is_rejected(config: g.Config) -> None:
    payload = notice().replace(b'"v":1', b'"v":1,"v":1')
    assert payload != notice()
    write_notice(config, payload)
    _, row = collect(config)
    assert relay(row)["reason"] == "invalid_notice"
    assert relay(row)["retained_notices"] == []


def test_rotation_identity_detected_when_size_and_anchor_match(
    config: g.Config,
) -> None:
    payload = notice()
    write_notice(config, payload)
    collector, _ = collect(config)
    path = config.projects[0].relay
    path.rename(path.with_suffix(".old"))
    path.write_bytes(payload)  # Same size and identical preceding anchor.
    path.chmod(0o600)
    collector.collect(NOW, 60)
    assert relay(collector.rows["alpha"])["reason"] == "rotation_gap"


def test_attention_staleness_bound_exact_and_claimed(config: g.Config) -> None:
    _, fresh = collect(config, NOW + timedelta(seconds=300))
    assert attention(fresh)["state"] == "drought"
    assert attention(fresh)["claimed"] is True
    assert attention(fresh)["basis"] == "export_claims_human_input"
    _, old = collect(config, NOW + timedelta(seconds=301))
    assert attention(old)["reason"] == "stale_status"
    assert attention(old)["claimed"] is True


def test_excerpt_escapes_control_characters_before_outer_json(config: g.Config) -> None:
    body = "x\x1b\r\n\t\x00\u2028"
    write_notice(config, notice(body=body))
    _, row = collect(config)
    issues = cast(list[dict[str, object]], relay(row)["retained_notices"])
    assert issues[0]["untrusted_excerpt"] == json.dumps(body, ensure_ascii=True)[1:-1]
    assert "\x1b" not in str(issues[0]["untrusted_excerpt"])


def test_valid_export_over_size_bound_rejected(config: g.Config) -> None:
    path = config.projects[0].status
    assert path is not None
    valid = path.read_bytes()
    # Valid JSON with padding defeats a test that only detects malformed input.
    path.write_bytes(valid + b" " * (gs.MAX_EXPORT_BYTES + 1 - len(valid)))
    _, row = collect(config)
    assert attention(row)["reason"] == "status_unavailable_or_invalid"


@pytest.mark.parametrize("terminated", [False, True])
def test_oversized_record_marks_gap_and_advances(
    config: g.Config, terminated: bool
) -> None:
    # Whitespace padding keeps the JSON valid when terminated, so removing the
    # record bound would otherwise accept it. Clear the unrelated initial gap.
    payload = notice().rstrip(b"\n")
    payload += b" " * (g.MAX_LINE + 1 - len(payload))
    if terminated:
        payload += b"\n" + notice("m-after")
    write_notice(config, payload)
    collector = g.Collector(config, cursors={"alpha": g.Cursor(gap=False)})
    collector.collect(NOW, 0)
    cursor = collector.cursors["alpha"]
    assert cursor.gap is True
    assert relay(collector.rows["alpha"])["reason"] == "oversized_record"
    assert cursor.offset == len(payload)


def test_owner_refusal_with_simulated_uid(
    config: g.Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A real differently owned file requires unavailable chown privileges. The
    # adapter branch can still be checked with a simulated effective identity.
    actual = os.getuid()
    monkeypatch.setattr(g.os, "getuid", lambda: actual + 1)
    assert relay(collect(config)[1])["reason"] == "source_unavailable_or_invalid"


def test_changed_content_recurrence_and_restart_dedup(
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
        collector = daemon.governor_collector
        assert collector is not None
        collector.collect(NOW, 0)
        original = collector.rows["alpha"]
        for row in (
            original,
            {**original, "work_state": "different_observation"},
            original,
        ):
            collector.rows["alpha"] = row
            daemon.publish_governor(NOW)
            key = daemon.governor_pending
            assert key is not None
            log.append(MessageDelivered(key))
        assert len(log.state.messages) == 3
        restarted = Daemon(
            paths,
            log,
            STAMP,
            held_scheduler(log),
            project=ProjectConfig(governor=config),
        )
        assert restarted.governor_collector is not None
        restarted.governor_collector.rows["alpha"] = original
        restarted.publish_governor(NOW)
        assert len(log.state.messages) == 3


def test_active_project_revisions_do_not_repeat_unchanged_digest(
    config: g.Config, tmp_path: Path
) -> None:
    from dromon.model import MessageDelivered, LineCreated

    config = replace(config, projects=(replace(config.projects[0], drought=86400),))
    source_path = config.projects[0].status
    assert source_path is not None
    paths = ProjectPaths(tmp_path, tmp_path, tmp_path)
    with (
        EventLog(paths.event_log) as log,
        EventLog(tmp_path / "managed.jsonl") as managed,
    ):
        log.append(OperatorRegistered("ana"))
        daemon = Daemon(
            paths,
            log,
            STAMP,
            held_scheduler(log),
            project=ProjectConfig(governor=config),
        )
        collector = daemon.governor_collector
        assert collector is not None
        identities: list[str] = []
        revisions: list[int] = []
        for i in range(4):
            # Real unrelated managed events advance its export revision while the
            # claimed input, notices and attention classification stay fixed.
            managed.append(LineCreated(f"worker{i}", "claude-opus-5-5", "subscription"))
            now = NOW + timedelta(seconds=i * 60)
            source_path.write_bytes(
                gs.snapshot(
                    gs.StatusExport("alpha", source_path),
                    managed.last_seq,
                    text(now),
                    STAMP,
                )
            )
            collector.collect(now, i * 60)
            identity, body = g.digest(collector.document(now))
            identities.append(identity)
            revisions.append(
                json.loads(body)["projects"][0]["attention"]["snapshot_revision"]
            )
            daemon.publish_governor(now)
            if daemon.governor_pending is not None:
                log.append(MessageDelivered(daemon.governor_pending))
                daemon.governor_pending = None
        assert revisions == [1, 2, 3, 4]  # Still present in the actual digest body.
        assert len(set(identities)) == 1
        assert len(log.state.messages) == 1


def test_persistent_partial_record_is_reported_then_recovers(config: g.Config) -> None:
    complete, tail = notice("first"), notice("second")
    write_notice(config, complete + tail[:20])
    collector, row = collect(config)
    assert relay(row)["cursor"] == len(complete)
    collector.collect(NOW, 60)
    for i in range(2, 6):
        row = collector.rows["alpha"]
        assert relay(row)["reason"] == "partial_record"
        assert relay(row)["history_complete"] is False
        assert relay(row)["cursor"] == len(complete)
        collector.collect(NOW, i * 60)
    write_notice(config, complete + tail)
    collector.collect(NOW, 360)
    assert relay(collector.rows["alpha"])["cursor"] == len(complete + tail)
    assert relay(collector.rows["alpha"])["reason"] != "partial_record"
    assert collector.cursors["alpha"].partial_passes == 0


def test_governor_digest_refuses_hardlinked_outbound_relay(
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
        protected = tmp_path / "protected"
        protected.mkdir(mode=0o700)
        outside = tmp_path / "outside"
        outside.write_bytes(b"sentinel")
        outside.chmod(0o600)
        destination = protected / "own.jsonl"
        os.link(outside, destination)
        report = forward_pending(log, {"ana": FileRelay(destination, (protected,))})
        assert len(report.failed) == 1
        assert not log.state.messages[key].delivered
        assert outside.read_bytes() == b"sentinel"
