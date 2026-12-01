"""Run policy boundaries, atomic registry reload and checkout provenance."""

import asyncio
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from dromon import codec, runs
from dromon import scheduler as scheduler_module
from dromon.driver import Strategy
from dromon.eventlog import EventLog, read_entries
from dromon.lineconfig import LineConfig, WorkdirAccess
from dromon.model import (
    InvalidField,
    OperatorRegistered,
    OwnershipCause,
    OwnershipChanged,
    RoleDeclared,
    RunRegistryReloaded,
    RunStarted,
    SeatBound,
)
from dromon.paths import project_paths
from dromon.projectconfig import ConfigFileError, parse
from dromon.runregistry import RunPolicy
from test_config_ops import attached, loaded, write_file
from test_queued_runs import Rig
from test_runs import ANA, AT, HAIKU, python_command, scheduler_on, wait_for_supervisor


@pytest.mark.parametrize(
    "body",
    [
        "[runs.policies.missing]\nlines=['alpha']",
        "[runs.policies.gate]\nlines='alpha'",
        "[runs.policies.gate]\nroles=['Bad']",
        "[runs.policies.gate]\nother=[]",
        "[runs.policies.gate]\nlines=" + str(["alpha"] * 129),
    ],
)
def test_bad_run_policies_are_refused(body: str) -> None:
    with pytest.raises(ConfigFileError):
        parse("version=1\n[runs.commands]\ngate=['make']\n" + body)


def test_policy_is_default_deny_and_parses_sorted_identifiers() -> None:
    config = parse(
        "version=1\n[runs.commands]\ngate=['make']\n"
        "[runs.policies.gate]\nlines=['beta','alpha','alpha']\n"
    )
    assert config.run_policies == {"gate": RunPolicy(("alpha", "beta"))}
    assert parse("version=1\n").run_policies == {}
    with pytest.raises(InvalidField):
        RunPolicy(roles=("Bad",))


@pytest.mark.parametrize("policy", [None, RunPolicy(), RunPolicy(("alpha",))])
def test_start_records_authority_or_refuses_without_side_effects(
    tmp_path: Path, policy: RunPolicy | None
) -> None:
    (tmp_path / "reports").mkdir()
    with EventLog(tmp_path / "events.sqlite") as log:
        scheduler = scheduler_on(log, tmp_path)
        scheduler.create_line("alpha", HAIKU, Strategy.SUBSCRIPTION)
        scheduler.set_runs(
            {"gate": python_command("print('ok')")},
            policies={} if policy is None else {"gate": policy},
        )
        before = log.last_seq
        if policy == RunPolicy():
            with pytest.raises(runs.RunRefused, match="does not allow"):
                asyncio.run(scheduler.start_run("alpha", "gate", "none"))
            assert log.last_seq == before
            assert not log.state.runs
            assert not (tmp_path / "tmp" / "runs").exists()
            return
        run = asyncio.run(scheduler.start_run("alpha", "gate", "none"))
        assert run.authorization == (
            "legacy-unrestricted" if policy is None else "runs.policies.gate:line:alpha"
        )
        assert run.config_digest == scheduler.run_config_digest()
        assert codec.decode(codec.encode(run)) == run
        wait_for_supervisor(scheduler, run.run_id)


def test_role_policy_preserves_ownership_and_write_requirements(tmp_path: Path) -> None:
    (tmp_path / "reports").mkdir()
    with EventLog(tmp_path / "events.sqlite") as log:
        scheduler = scheduler_on(log, tmp_path)
        for name in ("alpha", "beta"):
            scheduler.create_line(name, HAIKU, Strategy.SUBSCRIPTION)
        for event in (
            OperatorRegistered("ana"),
            RoleDeclared("core", "."),
            SeatBound("alpha", "core", True),
            SeatBound("beta", "core", True),
            OwnershipChanged(
                "core", "alpha", None, OwnershipCause.DECLARED, ANA, None, AT
            ),
        ):
            log.append(event)
        scheduler.set_runs(
            {"gate": python_command("print('ok')")},
            policies={"gate": RunPolicy(roles=("core",))},
        )
        with pytest.raises(runs.RunRefused, match="only role core's owner"):
            asyncio.run(scheduler.start_run("beta", "gate", "none"))
        scheduler.configure_line("alpha", LineConfig(workdir_access=WorkdirAccess.READ))
        with pytest.raises(runs.RunRefused, match="only read"):
            asyncio.run(scheduler.start_run("alpha", "gate", "none"))
        scheduler.configure_line("alpha", LineConfig())
        run = asyncio.run(scheduler.start_run("alpha", "gate", "none"))
        assert run.authorization == "runs.policies.gate:role:core"
        wait_for_supervisor(scheduler, run.run_id)


@pytest.mark.parametrize("phase", ["before-launch", "supervisor-ready"])
@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("read", "only read"),
        ("owner", "only role core's owner"),
        ("workdir", "working directory changed"),
    ],
)
def test_permission_changes_during_preparation_refuse_before_command_release(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
    change: str,
    reason: str,
) -> None:
    """Includes audit's revoke-before-launch probe and the final launch suspension."""
    (tmp_path / "reports").mkdir()
    alternate = tmp_path / "alternate"
    alternate.mkdir()
    marker = tmp_path / "executed"
    with EventLog(tmp_path / "events.sqlite") as log:
        scheduler = scheduler_on(log, tmp_path)
        for name in ("alpha", "beta"):
            scheduler.create_line(name, HAIKU, Strategy.SUBSCRIPTION)
        if change == "owner":
            for event in (
                OperatorRegistered("ana"),
                RoleDeclared("core", "."),
                SeatBound("alpha", "core", True),
                SeatBound("beta", "core", True),
                OwnershipChanged(
                    "core", "alpha", None, OwnershipCause.DECLARED, ANA, None, AT
                ),
            ):
                log.append(event)
        scheduler.set_runs(
            {
                "gate": python_command(
                    f"from pathlib import Path; Path({str(marker)!r}).touch()"
                )
            },
            policies={"gate": RunPolicy(("alpha",))},
        )

        def revoke() -> None:
            if change == "owner":
                scheduler.give_ownership(ANA, "core", "beta")
            else:
                config = (
                    LineConfig(workdir_access=WorkdirAccess.READ)
                    if change == "read"
                    else LineConfig(workdir=str(alternate))
                )
                scheduler.configure_line("alpha", config)

        if phase == "before-launch":
            original = scheduler._launch_run  # pyright: ignore[reportPrivateUsage]

            async def before_launch(
                start: scheduler_module._RunStart,  # pyright: ignore[reportPrivateUsage]
                commit: str | None,
            ) -> RunStarted:
                revoke()
                return await original(start, commit)

            monkeypatch.setattr(scheduler, "_launch_run", before_launch)
        else:
            worker = scheduler._process_worker  # pyright: ignore[reportPrivateUsage]
            original_worker = worker.run

            async def after_ready[T](
                function: Callable[[], T], discard: Callable[[T], None] | None = None
            ) -> T:
                result = await original_worker(function, discard)
                if isinstance(result, runs.Launched):
                    revoke()
                return result

            monkeypatch.setattr(worker, "run", after_ready)
        with pytest.raises(runs.RunRefused, match=reason):
            asyncio.run(scheduler.start_run("alpha", "gate", "none"))
        assert not log.state.runs
        assert not marker.exists()


def test_runs_only_reload_is_validated_logged_and_isolated(
    tmp_path: Path, short_runtime: Path
) -> None:
    paths = project_paths(tmp_path, short_runtime)
    paths.state_dir.mkdir()
    initial = loaded(paths, "[runs.commands]\ngate=['make']\n")
    with attached(paths, project=initial) as client:
        scheduler = client.daemon.scheduler
        scheduler.set_runs(initial.run_commands)
        before = scheduler.run_config_digest()
        write_file(
            paths,
            "[daemon]\nsession_name='unrelated-{variant-}'\n"
            "[runs.commands]\ngate=['make','proof']\n"
            "[runs.policies.gate]\nroles=['ops']\n",
        )
        result = client.ok("reload_project", {"runs_only": True, "operator": "ana"})
        assert result["runs_digest"] != before
        assert client.daemon.project.session_name == initial.session_name
        assert client.daemon.project.run_commands["gate"] == ("make", "proof")
        event = read_entries(paths.event_log)[-1].event
        assert isinstance(event, RunRegistryReloaded)
        assert event.previous_digest == before
        assert event.config_digest == result["runs_digest"]
        assert codec.decode(codec.encode(event)) == event
        seq = client.daemon.log.last_seq
        write_file(paths, "[runs.commands]\ngate=[]\n")
        response = client.ask("reload_project", {"runs_only": True, "operator": "ana"})
        assert not response.ok
        assert client.daemon.log.last_seq == seq
        assert scheduler.run_config_digest() == result["runs_digest"]


def test_reload_refuses_changed_open_command_and_keeps_other_commands_reloadable(
    tmp_path: Path, short_runtime: Path
) -> None:
    from test_runs import started

    paths = project_paths(tmp_path, short_runtime)
    paths.state_dir.mkdir()
    initial = loaded(paths, "[runs.commands]\ngate=['make']\nother=['echo']\n")
    with attached(paths, project=initial) as client:
        client.daemon.scheduler.set_runs(initial.run_commands)
        client.daemon.log.append(started())
        write_file(paths, "[runs.commands]\ngate=['make','new']\nother=['echo']\n")
        before = client.daemon.log.last_seq
        refused = client.ask("reload_project", {"runs_only": True, "operator": "ana"})
        assert not refused.ok and "open or starting" in (refused.error_message or "")
        assert client.daemon.log.last_seq == before
        write_file(paths, "[runs.commands]\ngate=['make']\nother=['echo','new']\n")
        client.ok("reload_project", {"runs_only": True, "operator": "ana"})


def test_receipt_distinguishes_main_and_execution_checkout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "main"
    role = root / "role"
    role.mkdir(parents=True)
    (root / "reports").mkdir()

    def head(path: Path) -> str:
        return ("a" if path == root else "b") * 40

    def tree(path: Path) -> tuple[str, int]:
        return ("c" if path == root else "d") * 64, 0

    monkeypatch.setattr(scheduler_module, "read_head_commit", head)
    monkeypatch.setattr(scheduler_module, "_tree_state", tree)
    with EventLog(root / "events.sqlite") as log:
        scheduler = scheduler_on(log, root)
        scheduler.create_line("alpha", HAIKU, Strategy.SUBSCRIPTION)
        scheduler.configure_line("alpha", LineConfig(workdir=str(role)))
        run = asyncio.run(scheduler.start_run("alpha", "gate", "none"))
        assert run.execution_dir == str(role)
        assert run.main_dir == str(root)
        assert run.workdir_commit == "b" * 40
        assert run.main_commit == "a" * 40
        assert run.tree == "d" * 64
        assert run.main_tree == "c" * 64
        assert run.interpreter == sys.executable
        assert "supervisor interpreter" in scheduler.run_status("alpha")
        assert scheduler.runs_view(None)[0]["main_commit"] == run.main_commit
        wait_for_supervisor(scheduler, run.run_id)
        assert codec.decode(codec.encode(run)) == run
        for name in (
            "config_digest",
            "main_commit",
            "main_tree",
            "execution_dir",
            "main_dir",
            "interpreter",
        ):
            with pytest.raises(InvalidField):
                replace(run, **{name: "invalid"})


def test_a_queued_command_cannot_be_replaced(tmp_path: Path) -> None:
    rig = Rig(tmp_path.resolve())
    try:
        rig.queue()
        before = rig.scheduler.run_config_digest()
        with pytest.raises(runs.RunRefused, match="open or starting"):
            rig.scheduler.set_runs({"gate": ("make",)}, slot_lease="slot")
        assert rig.scheduler.run_config_digest() == before
    finally:
        rig.log.close()


def test_registry_digest_ignores_mapping_order_and_covers_policy(
    tmp_path: Path,
) -> None:
    with EventLog(tmp_path / "events.sqlite") as log:
        scheduler = scheduler_on(log, tmp_path)
        scheduler.set_runs({"one": ("echo",), "two": ("true",)})
        before = scheduler.run_config_digest()
        scheduler.set_runs({"two": ("true",), "one": ("echo",)})
        assert scheduler.run_config_digest() == before
        scheduler.set_runs(
            {"two": ("true",), "one": ("echo",)}, policies={"one": RunPolicy()}
        )
        assert scheduler.run_config_digest() != before


def test_reload_during_argument_validation_refuses_stale_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dromon import runparams

    (tmp_path / "reports").mkdir()
    with EventLog(tmp_path / "events.sqlite") as log:
        scheduler = scheduler_on(log, tmp_path)
        scheduler.create_line("alpha", HAIKU, Strategy.SUBSCRIPTION)
        before = log.last_seq

        async def change_registry(prepared: runparams.Prepared) -> tuple[str, ...]:
            del prepared
            scheduler.set_runs({"gate": ("echo",)}, policies={"gate": RunPolicy()})
            return ("echo",)

        monkeypatch.setattr(runparams, "match", change_registry)
        with pytest.raises(runs.RunRefused, match="registry changed"):
            asyncio.run(scheduler.start_run("alpha", "gate", "none"))
        assert log.last_seq == before
        assert not log.state.runs


def test_unmodified_registry_reload_is_allowed_during_open_run(
    tmp_path: Path,
) -> None:
    from test_runs import started

    with EventLog(tmp_path / "events.sqlite") as log:
        scheduler = scheduler_on(log, tmp_path)
        scheduler.create_line("alpha", HAIKU, Strategy.SUBSCRIPTION)
        log.append(started())
        scheduler.set_runs({"gate": python_command("print('gate passed')")})
        with pytest.raises(runs.RunRefused, match="open or starting"):
            scheduler.set_runs(
                {"gate": python_command("print('gate passed')")},
                policies={"gate": RunPolicy()},
            )


def test_registry_event_requires_operator_and_valid_digests() -> None:
    from dromon.model import EventRejected, State

    event = RunRegistryReloaded("ana", "a" * 64, "b" * 64, AT)
    state = State()
    with pytest.raises(EventRejected, match="no operator"):
        state.check(event)
    state.apply(OperatorRegistered("ana"))
    state.apply(event)
    with pytest.raises(InvalidField):
        replace(event, config_digest="bad")
    with pytest.raises(InvalidField):
        replace(event, reloaded_at="bad")


@pytest.mark.parametrize("operator", ["Bad", "", 1])
def test_runs_reload_refuses_bad_operator_before_logging(
    tmp_path: Path,
    short_runtime: Path,
    operator: object,
) -> None:
    paths = project_paths(tmp_path, short_runtime)
    paths.state_dir.mkdir()
    with attached(paths) as client:
        before = client.daemon.log.last_seq
        response = client.ask(
            "reload_project", {"runs_only": True, "operator": operator}
        )
        assert not response.ok
        assert client.daemon.log.last_seq == before


def test_runs_only_cli_sends_operator_identity(
    tmp_path: Path,
    short_runtime: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dromon import cli, exits
    from dromon.paths import ProjectPaths
    from dromon.protocol import Operation

    def call(
        paths: ProjectPaths, name: str, operation: Operation, args: dict[str, object]
    ) -> dict[str, object]:
        assert name == "reload"
        assert operation is Operation.RELOAD_PROJECT
        assert args == {"runs_only": True, "operator": "ana"}
        return {"runs_digest": "a" * 64}

    monkeypatch.setattr(cli, "_call", call)
    arguments = cli.build_parser().parse_args(
        ["reload", "--runs-only", "--operator", "ana"]
    )
    assert cli._reload(project_paths(tmp_path, short_runtime), arguments) == exits.OK  # pyright: ignore[reportPrivateUsage]
