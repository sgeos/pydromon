"""Missing retired workdirs remain exclusions without blocking unrelated gates."""

import asyncio
import sys
from pathlib import Path

import pytest

from dromon import gatesnapshot
from dromon.lineconfig import LineConfig
from dromon.model import OperatorAddress
from dromon.sandbox import parse_sandbox
from dromon.scheduler import LineToolRefused, Scheduler, START_RUN_TOOL_NAME
from test_gatesnapshot import REAL_MAKE_SNAPSHOT
from test_queue_same_tree import project
from test_queued_runs import Rig


@pytest.mark.real_git_status
def test_retired_missing_workdir_and_grants_do_not_block_snapshot_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    rig = Rig(source)
    try:
        project(source)
        stale = source / "retired"
        stale.mkdir()
        rig.scheduler.configure_line(
            "beta",
            LineConfig(
                workdir="retired",
                sandbox=parse_sandbox(
                    {
                        "enabled": True,
                        "filesystem": {
                            "allowWrite": [
                                "future-grant",
                                str(source / "missing-grant"),
                            ],
                        },
                    },
                    operator=True,
                ),
            ),
        )
        rig.scheduler.retire_line(OperatorAddress("ana"), "beta")
        stale.rmdir()
        roots = rig.scheduler._gate_writable_roots()  # pyright: ignore[reportPrivateUsage]
        assert stale in roots
        assert stale / "future-grant" in roots
        assert source / "missing-grant" in roots
        assert not stale.exists()
        assert not (source / "missing-grant").exists()
        # Later creation does not make these exclusions disappear.
        (stale / "future-grant").mkdir(parents=True)
        (source / "missing-grant").mkdir()
        tree = tmp_path / "input"
        tree.mkdir()
        env = gatesnapshot.environment(
            tree,
            {},
            daemon_environment={
                "PATH": (
                    f"{stale}:{stale / 'future-grant'}:"
                    f"{source / 'missing-grant'}:/usr/bin"
                ),
            },
            writable_roots=roots,
        )
        assert env["PATH"] == "/usr/bin"
        # Restore the missing state for the real scheduler start.
        (stale / "future-grant").rmdir()
        stale.rmdir()
        (source / "missing-grant").rmdir()
        monkeypatch.setattr(Scheduler, "_make_snapshot", REAL_MAKE_SNAPSHOT)
        monkeypatch.setattr(rig.scheduler, "_checkout_dir", tmp_path / "private")
        rig.scheduler.set_runs({"gate": (sys.executable, "-c", "print('ok')")})
        rig.set_level("ok")
        started = asyncio.run(rig.scheduler.start_run("alpha", "gate", "none"))
        assert started.snapshot is not None
        rig.finish(started.run_id)
        assert rig.log.state.runs[started.run_id].ended is not None
    finally:
        rig.log.close()


def test_run_tool_returns_workdir_refusal_as_tool_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = Rig(tmp_path)
    try:

        async def refuse(*args: object, **kwargs: object) -> None:
            del args, kwargs
            raise LineToolRefused("workdir private-configured-path is unavailable")

        monkeypatch.setattr(rig.scheduler, "start_run", refuse)
        tool = next(
            tool
            for tool in rig.scheduler.own_tools("alpha")
            if tool.name == START_RUN_TOOL_NAME
        )

        async def scenario() -> None:
            reply = await tool.handler({"command": "gate", "previous": "none"})
            assert reply.get("is_error") is True
            assert "working directory is unavailable" in str(reply["content"])
            assert "private-configured-path" not in str(reply)

        asyncio.run(scenario())
        assert not rig.log.state.runs
    finally:
        rig.log.close()


@pytest.mark.parametrize("grant", [False, True])
def test_gate_roots_preserve_link_before_parent(tmp_path: Path, grant: bool) -> None:
    source = tmp_path / "source"
    source.mkdir()
    outside = tmp_path / "outside"
    (outside / "child").mkdir(parents=True)
    real_tools = outside / "tools"
    real_tools.mkdir()
    lexical_tools = source / "tools"
    lexical_tools.mkdir()
    (source / "alias").symlink_to(outside / "child", target_is_directory=True)
    rig = Rig(source)
    try:
        config = (
            LineConfig(
                workdir=".",
                sandbox=parse_sandbox(
                    {"enabled": True, "filesystem": {"allowWrite": ["alias/../tools"]}},
                    operator=True,
                ),
            )
            if grant
            else LineConfig(workdir="alias/../tools")
        )
        rig.scheduler.configure_line("beta", config)
        roots = rig.scheduler._gate_writable_roots()  # pyright: ignore[reportPrivateUsage]
        raw = source / "alias" / ".." / "tools"
        assert raw in roots
        assert raw.resolve() == real_tools
        tree = tmp_path / "input"
        tree.mkdir()
        # Isolate this grant so broader temporary-directory exclusions cannot
        # hide a failure to exclude either spelling of the configured path.
        env = gatesnapshot.environment(
            tree,
            {},
            daemon_environment={"PATH": f"{real_tools}:{lexical_tools}:/usr/bin"},
            writable_roots=[raw],
        )
        assert env["PATH"] == "/usr/bin"
    finally:
        rig.log.close()
