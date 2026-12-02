"""Snapshot bytes stay independent of subsequent source edits."""

from pathlib import Path

import pytest

from dromon import gatesnapshot, spawn
from dromon.scheduler import Scheduler

REAL_MAKE_SNAPSHOT = Scheduler._make_snapshot  # pyright: ignore[reportPrivateUsage]

pytestmark = pytest.mark.real_git_status


def source_at(root: Path) -> Path:
    source = root / "source"
    source.mkdir()
    spawn.run(["git", "init", "-q", str(source)], check=True, timeout=20)
    (source / "tracked").write_text("original")
    (source / ".gitignore").write_text("ignored\n")
    spawn.run(["git", "-C", str(source), "add", "."], check=True, timeout=20)
    return source


def test_copy_covers_untracked_and_preserves_index(tmp_path: Path) -> None:
    source = source_at(tmp_path)
    (source / "new").write_text("new input")
    (source / "ignored").write_text("cache")
    index = (source / ".git/index").read_bytes()
    target = tmp_path / "snapshot"
    result = gatesnapshot.capture(source, target)
    assert result.files == 3
    assert result.bytes == sum(p.stat().st_size for p in target.iterdir())
    assert (source / ".git/index").read_bytes() == index
    assert not (target / "ignored").exists()
    (source / "tracked").write_text("later")
    (source / "new").unlink()
    assert (target / "tracked").read_text() == "original"
    assert (target / "new").read_text() == "new input"


def test_digest_depends_on_copied_bytes(tmp_path: Path) -> None:
    source = source_at(tmp_path)
    first = gatesnapshot.capture(source, tmp_path / "one")
    second = gatesnapshot.capture(source, tmp_path / "two")
    assert first.digest == second.digest
    (source / "tracked").write_text("changed")
    assert gatesnapshot.capture(source, tmp_path / "three").digest != first.digest


def test_link_is_refused(tmp_path: Path) -> None:
    source = source_at(tmp_path)
    (source / "link").symlink_to(source / "tracked")
    with pytest.raises(gatesnapshot.SnapshotRefused):
        gatesnapshot.capture(source, tmp_path / "snapshot")


def test_byte_bound_refuses_large_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = source_at(tmp_path)
    monkeypatch.setattr(gatesnapshot, "MAX_BYTES", 1)
    with pytest.raises(gatesnapshot.SnapshotRefused, match="byte bound"):
        gatesnapshot.capture(source, tmp_path / "snapshot")


def test_prepared_git_tree_runs_independently(tmp_path: Path) -> None:
    import sys

    from test_queue_same_tree import project
    from test_run_tree import git

    source = project(tmp_path / "source")
    (source / "new.py").write_text("print('snapshot input')\n")
    head = git(source, "rev-parse", "HEAD").strip()
    tree, captured = gatesnapshot.prepare(tmp_path / "private", "r-copy", source, head)
    (source / "new.py").write_text("raise RuntimeError('moving source')\n")
    observed = spawn.run(
        [sys.executable, "new.py"],
        cwd=tree,
        capture_output=True,
        check=True,
        timeout=20,
    )
    assert observed.stdout == b"snapshot input\n"
    assert git(tree, "rev-parse", "HEAD").strip() == head
    assert captured.files == 7


def test_file_count_bound(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = source_at(tmp_path)
    monkeypatch.setattr(gatesnapshot, "MAX_FILES", 1)
    with pytest.raises((gatesnapshot.SnapshotRefused, ValueError)):
        gatesnapshot.capture(source, tmp_path / "snapshot")


def test_time_bound(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = source_at(tmp_path)
    monkeypatch.setattr(gatesnapshot, "SECONDS", 0.0)
    with pytest.raises(gatesnapshot.SnapshotRefused, match="time bound"):
        gatesnapshot.capture(source, tmp_path / "snapshot")


@pytest.mark.parametrize("queued", [False, True])
@pytest.mark.parametrize("integrity", ["unchanged", "changed", "unverifiable"])
def test_scheduler_runs_the_start_time_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, queued: bool, integrity: str
) -> None:
    import asyncio
    import sys

    from dromon.model import RunStarted
    from dromon.runregistry import RunPolicy
    from dromon import runs
    from test_queue_same_tree import project
    from test_queued_runs import Rig

    source = tmp_path / "source"
    source.mkdir()
    rig = Rig(source)
    original_environment = gatesnapshot.environment
    private_component = "/private-path-" + "sk-" + "a" * 40

    from collections.abc import Mapping, Sequence

    def private_environment(
        tree: Path,
        interpreter: dict[str, str],
        *,
        daemon_environment: Mapping[str, str] | None = None,
        writable_roots: Sequence[Path] = (),
        gate_path: str | None = None,
    ) -> dict[str, str]:
        value = original_environment(
            tree,
            interpreter,
            daemon_environment=daemon_environment,
            writable_roots=writable_roots,
            gate_path=gate_path,
        )
        value["PATH"] += ":" + private_component
        return value

    monkeypatch.setattr(gatesnapshot, "environment", private_environment)
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k no_tests_can_match")
    monkeypatch.setenv("PYTHONPATH", "/hostile/python/path")
    try:
        project(source)
        monkeypatch.setattr(Scheduler, "_make_snapshot", REAL_MAKE_SNAPSHOT)
        monkeypatch.setattr(rig.scheduler, "_checkout_dir", tmp_path / "private")
        rig.scheduler.set_runs(
            {
                "gate": (
                    sys.executable,
                    "-c",
                    "from pathlib import Path; print(Path('new').read_text())",
                )
            },
            slot_lease="slot",
            policies={"gate": RunPolicy(("alpha",))},
        )
        (source / "new").write_text("queued input")
        if queued:
            rig.queue("alpha")
        (source / "new").write_text("start input")
        rig.set_level("ok")
        if queued:
            rig.advance()
            started = next(iter(rig.log.state.runs.values())).started
        else:
            started = asyncio.run(rig.scheduler.start_run("alpha", "gate", "none"))
        assert isinstance(started, RunStarted)
        assert started.authorization == "runs.policies.gate:line:alpha"
        assert started.config_digest == rig.scheduler.run_config_digest()
        assert started.execution_dir == started.snapshot
        assert started.main_dir == str(source.resolve())
        assert started.main_commit is not None
        assert started.main_tree is not None
        assert started.interpreter == sys.executable
        assert started.snapshot is not None
        assert started.snapshot_digest is not None
        from dromon import codec
        import hashlib

        assert private_component not in codec.encode(started)
        assert started.gate_path_digest is not None
        assert started.gate_path_count is not None
        captured_env = private_environment(
            Path(started.snapshot or "/"),
            {},
            writable_roots=rig.scheduler._gate_writable_roots(),  # pyright: ignore[reportPrivateUsage]
        )
        assert (
            started.gate_path_digest
            == hashlib.sha256(captured_env["PATH"].encode()).hexdigest()
        )
        assert started.gate_path_count == len(captured_env["PATH"].split(":"))
        assert started.environment_names is not None
        assert "PYTHONPATH" not in started.environment_names
        assert "PYTEST_ADDOPTS" not in started.environment_names
        (source / "new").write_text("later input")
        assert (Path(started.snapshot) / "new").read_text() == "start input"
        if integrity != "unchanged":
            child = rig.scheduler._run_children[started.run_id]  # pyright: ignore[reportPrivateUsage]
            child.wait(timeout=20)
            if integrity == "changed":
                (Path(started.snapshot) / "new").write_text("modified after command")
            else:
                (Path(started.snapshot) / "unreadable").symlink_to("new")
        rig.finish(started.run_id)
        assert "start input" in (source / started.output_file).read_text()
        assert rig.log.state.runs[started.run_id].ended is not None
        ended = rig.log.state.runs[started.run_id].ended
        assert ended is not None
        assert f"inputs at run end were {integrity}" in ended.note
        assert ended.exit_code == 0
        assert ended.snapshot_integrity == integrity
        run = rig.log.state.runs[started.run_id]
        assert runs.failed(run) is (integrity != "unchanged")
        from dromon import cli
        from dromon import scheduler as scheduler_module

        view = scheduler_module._run_view(  # pyright: ignore[reportPrivateUsage]
            run, ("line", "alpha"), (), None
        )
        assert view["failed"] is (integrity != "unchanged")
        assert view["covers_snapshot"] is (integrity == "unchanged")
        assert view["gate_path_digest"] == started.gate_path_digest
        assert view["gate_path_count"] == started.gate_path_count
        details = cli._receipt_details(view)  # pyright: ignore[reportPrivateUsage]
        assert any(started.gate_path_digest in detail for detail in details)
        assert private_component not in str(view)
        assert private_component not in str(details)
        if integrity != "unchanged":
            assert "gate result: failed" in details
            assert "starting snapshot coverage is not established" in details
        shown = rig.scheduler.run_status(
            "alpha", tree_now=started.tree, content_now=started.content
        )
        if integrity != "unchanged":
            assert (
                "does not establish coverage of its starting snapshot digest" in shown
            )
            assert "covers the tree now" not in shown
            assert "gate verification failed" in shown
        if queued:
            history = rig.log.state.queue_ends
            assert next(iter(history.values())).run_id == started.run_id
    finally:
        rig.log.close()


def test_refused_prepare_removes_private_copy(tmp_path: Path) -> None:
    from test_queue_same_tree import project
    from test_run_tree import git

    source = project(tmp_path / "source")
    (source / "link").symlink_to(source / "a.txt")
    head = git(source, "rev-parse", "HEAD").strip()
    base = tmp_path / "private"
    with pytest.raises(gatesnapshot.SnapshotRefused):
        gatesnapshot.prepare(base, "r-refused", source, head)
    assert not (base / "r-refused").exists()


@pytest.mark.parametrize("tracked", [False, True])
@pytest.mark.parametrize("directory", ["secret", "nested/secret"])
def test_secret_paths_are_never_copied(
    tmp_path: Path, tracked: bool, directory: str
) -> None:
    source = source_at(tmp_path)
    prohibited = source / directory / "input"
    prohibited.parent.mkdir(parents=True)
    prohibited.write_text("synthetic test input")
    if tracked:
        spawn.run(["git", "-C", str(source), "add", "-f", "."], check=True, timeout=20)
    target = tmp_path / "snapshot"
    with pytest.raises(gatesnapshot.SnapshotRefused, match="secret directory"):
        gatesnapshot.capture(source, target)
    assert not target.exists()


def test_tracked_ignored_input_is_included(tmp_path: Path) -> None:
    source = source_at(tmp_path)
    (source / "ignored").write_text("tracked despite ignore")
    spawn.run(
        ["git", "-C", str(source), "add", "-f", "ignored"], check=True, timeout=20
    )
    target = tmp_path / "snapshot"
    gatesnapshot.capture(source, target)
    assert (target / "ignored").read_text() == "tracked despite ignore"


def test_end_integrity_detects_changes_and_refusal(tmp_path: Path) -> None:
    from test_queue_same_tree import project
    from test_run_tree import git

    source = project(tmp_path / "source")
    tree, captured = gatesnapshot.prepare(
        tmp_path / "private",
        "r-integrity",
        source,
        git(source, "rev-parse", "HEAD").strip(),
    )
    assert gatesnapshot.integrity(tree, captured.digest) == "unchanged"
    (tree / "a.txt").write_text("changed by command")
    assert gatesnapshot.integrity(tree, captured.digest) == "changed"
    (tree / "link").symlink_to(tree / "a.txt")
    assert gatesnapshot.integrity(tree, captured.digest) == "unverifiable"


def test_hostile_environment_cannot_deselect_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import sys

    from dromon import commitruns

    monkeypatch.setenv("PYTEST_ADDOPTS", "-k cannot_match")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "hostile"))
    tree = tmp_path / "input"
    tree.mkdir()
    (tree / "test_input.py").write_text("def test_expected(): assert True\n")
    environment = gatesnapshot.environment(
        tree, commitruns.interpreter_environment(Path(sys.executable))
    )
    assert set(environment) == {
        "PATH",
        "HOME",
        "TMPDIR",
        "LC_ALL",
        "UV_PYTHON",
        "UV_PYTHON_DOWNLOADS",
        "UV_CACHE_DIR",
    }
    assert "PYTEST_ADDOPTS" in os.environ
    result = spawn.run(
        [sys.executable, "-m", "pytest", "-q", "test_input.py"],
        cwd=tree,
        env=environment,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    assert "1 passed" in result.stdout


@pytest.mark.parametrize("integrity", ["changed", "unverifiable", None])
def test_invalid_snapshot_cannot_correct_a_failed_gate(integrity: str | None) -> None:
    from dataclasses import replace

    from dromon import runs
    from dromon.model import Run
    from test_runs import a_run
    from dromon.model import RunStatus

    failed = a_run("r-failed", RunStatus.EXITED, 1)
    candidate = a_run("r-candidate", RunStatus.EXITED, 0)
    assert candidate.ended is not None
    candidate = Run(
        replace(candidate.started, snapshot="/private/input", snapshot_digest="f" * 64),
        replace(candidate.ended, snapshot_integrity=integrity),
    )
    assert runs.failed(candidate)
    assert runs.corrections([failed, candidate]) == {}


def test_gate_path_filters_roots_links_relative_and_missing(tmp_path: Path) -> None:
    trusted = tmp_path / "tools"
    hostile = tmp_path / "line"
    tree = tmp_path / "input"
    for directory in (trusted, hostile, tree):
        directory.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(hostile, target_is_directory=True)
    value = gatesnapshot.environment(
        tree,
        {},
        daemon_environment={
            "PATH": (
                f"relative:{hostile}:{alias}:{tree}:{trusted}:{trusted}:/missing-dir"
            )
        },
        writable_roots=[hostile],
    )
    assert value["PATH"] == str(trusted)
    override = gatesnapshot.environment(
        tree,
        {},
        daemon_environment={"PATH": str(hostile)},
        writable_roots=[hostile],
        gate_path=str(trusted),
    )
    assert override["PATH"] == str(trusted)


@pytest.mark.parametrize("missing", ["uv", "git", "shellcheck"])
def test_gate_tool_preflight_names_only_missing_tool(
    tmp_path: Path, missing: str
) -> None:
    for name in ("uv", "git", "shellcheck"):
        if name != missing:
            executable = tmp_path / name
            executable.write_text("#!/bin/sh\nexit 0\n")
            executable.chmod(0o755)
    with pytest.raises(gatesnapshot.SnapshotRefused) as refused:
        gatesnapshot.check_tools(
            ("bash", "./scripts/check.sh"), {"PATH": str(tmp_path)}
        )
    assert str(refused.value) == f"gate required tool unavailable: {missing}"


def test_gate_cache_is_explicit_and_independent_of_private_home(tmp_path: Path) -> None:
    tree = tmp_path / "input"
    tree.mkdir()
    cache = tmp_path / "shared-cache"
    source = {
        "PATH": "/usr/bin",
        "HOME": str(tmp_path / "operator"),
        "UV_CACHE_DIR": str(cache),
    }
    value = gatesnapshot.environment(tree, {}, daemon_environment=source)
    assert value["UV_CACHE_DIR"] == str(cache)
    assert value["HOME"] != source["HOME"]
    del source["UV_CACHE_DIR"]
    import sys

    expected = "Library/Caches/uv" if sys.platform == "darwin" else ".cache/uv"
    assert gatesnapshot.environment(tree, {}, daemon_environment=source)[
        "UV_CACHE_DIR"
    ] == str(Path(source["HOME"]) / expected)


def test_scheduler_refuses_missing_gate_tools_before_recording_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    from dromon import runs
    from test_queue_same_tree import project
    from test_queued_runs import Rig

    source = tmp_path / "source"
    source.mkdir()
    rig = Rig(source)
    try:
        project(source)
        monkeypatch.setattr(Scheduler, "_make_snapshot", REAL_MAKE_SNAPSHOT)
        monkeypatch.setattr(rig.scheduler, "_checkout_dir", tmp_path / "private")
        rig.scheduler.set_runs(
            {"gate": ("bash", "./scripts/check.sh")}, gate_path="/does-not-exist"
        )
        rig.set_level("ok")
        with pytest.raises(runs.RunRefused) as refused:
            asyncio.run(rig.scheduler.start_run("alpha", "gate", "none"))
        assert str(refused.value) == "gate required tool unavailable: uv"
        assert not rig.log.state.runs
    finally:
        rig.log.close()


@pytest.mark.parametrize("tool", ["uv", "git", "shellcheck"])
@pytest.mark.parametrize("grant", ["link", "file", "subtree", "snapshot"])
def test_preflight_rejects_tool_targets_under_write_grants(
    tmp_path: Path,
    tool: str,
    grant: str,
) -> None:
    trusted = tmp_path / "trusted"
    writable = tmp_path / "line"
    trusted.mkdir()
    writable.mkdir()
    for name in ("uv", "git", "shellcheck"):
        executable = trusted / name
        executable.write_text("#!/bin/sh\nexit 0\n")
        executable.chmod(0o755)
    target = trusted / tool
    roots: list[Path] = []
    snapshot: Path | None = None
    if grant in ("link", "snapshot"):
        target.unlink()
        planted = writable / tool
        planted.write_text("#!/bin/sh\nexit 0\n")
        planted.chmod(0o755)
        target.symlink_to(planted)
        if grant == "snapshot":
            snapshot = writable
        else:
            roots = [writable]
    elif grant == "file":
        roots = [target]
    else:
        subdir = trusted / "subdir"
        subdir.mkdir()
        planted = subdir / tool
        target.rename(planted)
        target.symlink_to(planted)
        roots = [subdir]
    with pytest.raises(gatesnapshot.SnapshotRefused) as refused:
        gatesnapshot.check_tools(
            ("bash", "./scripts/check.sh"),
            {"PATH": str(trusted)},
            writable_roots=roots,
            snapshot=snapshot,
        )
    assert str(refused.value) == f"gate required tool is line-writable: {tool}"


def test_preflight_accepts_trusted_tool_targets(tmp_path: Path) -> None:
    for name in ("uv", "git", "shellcheck"):
        executable = tmp_path / name
        executable.write_text("#!/bin/sh\nexit 0\n")
        executable.chmod(0o755)
    gatesnapshot.check_tools(("./scripts/check.sh",), {"PATH": str(tmp_path)})


def test_short_private_temporary_directory_and_cleanup(tmp_path: Path) -> None:
    import os
    import stat
    from dromon import commitruns
    from dromon.paths import project_paths, MAX_SOCKET_PATH_BYTES

    base = tmp_path / "private"
    run = base / "r-short"
    tree = run / "input"
    tree.mkdir(parents=True)
    env = gatesnapshot.environment(tree, {})
    temporary = Path(env["TMPDIR"])
    try:
        assert temporary.parent == Path("/tmp")  # noqa: S108
        assert stat.S_IMODE(temporary.stat().st_mode) == 0o700
        assert temporary.stat().st_uid == os.getuid()
        runtime = temporary / "drr12345678" / "run"
        assert (
            len(os.fsencode(project_paths(tree, runtime).socket))
            <= MAX_SOCKET_PATH_BYTES
        )
        assert gatesnapshot.environment(tree, {})["TMPDIR"] == str(temporary)
        commitruns.remove_checkout(base, "r-short")
        assert not temporary.exists()
    finally:
        if temporary.exists():
            gatesnapshot.remove_temporary(run)


def test_temporary_directory_rejects_link(tmp_path: Path) -> None:
    import shutil

    temporary = gatesnapshot.temporary_directory(tmp_path)
    temporary.rmdir()
    target = tmp_path / "target"
    target.mkdir()
    temporary.symlink_to(target, target_is_directory=True)
    try:
        with pytest.raises(OSError):
            gatesnapshot.temporary_directory(tmp_path)
    finally:
        temporary.unlink()
        shutil.rmtree(target)


@pytest.mark.parametrize("self_target", [False, True])
def test_temporary_cleanup_never_interprets_nested_markers(
    tmp_path: Path, self_target: bool
) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    temporary = gatesnapshot.temporary_directory(first)
    victim = gatesnapshot.temporary_directory(second)
    try:
        target = first if self_target else second
        (temporary / "gate-tmp").write_bytes((target / "gate-tmp").read_bytes())
        gatesnapshot.remove_temporary(first)
        assert not temporary.exists()
        assert victim.is_dir()
    finally:
        gatesnapshot.remove_temporary(second)


@pytest.mark.parametrize("replace", [False, True])
def test_temporary_reuse_refuses_missing_or_replaced_directory(
    tmp_path: Path, replace: bool
) -> None:
    import shutil

    temporary = gatesnapshot.temporary_directory(tmp_path)
    original = temporary.with_name(temporary.name + "-original")
    temporary.rename(original)
    if replace:
        temporary.mkdir(mode=0o700)
    try:
        with pytest.raises((OSError, gatesnapshot.SnapshotRefused)):
            gatesnapshot.temporary_directory(tmp_path)
        with pytest.raises((OSError, gatesnapshot.SnapshotRefused)):
            gatesnapshot.remove_temporary(tmp_path)
        assert temporary.exists() == replace
    finally:
        if replace:
            shutil.rmtree(temporary)
        original.rename(temporary)
        gatesnapshot.remove_temporary(tmp_path)


def test_temporary_name_is_recorded_before_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    mkdir = os.mkdir

    def interrupt(
        path: object, mode: int = 0o777, *, dir_fd: int | None = None
    ) -> None:
        del path, mode, dir_fd
        assert (tmp_path / "gate-tmp").read_text().startswith("dg-")
        raise OSError("interrupted before directory creation")

    monkeypatch.setattr(os, "mkdir", interrupt)
    with pytest.raises(OSError, match="interrupted"):
        gatesnapshot.temporary_directory(tmp_path)
    monkeypatch.setattr(os, "mkdir", mkdir)
    with pytest.raises(gatesnapshot.SnapshotRefused, match="incomplete"):
        gatesnapshot.temporary_directory(tmp_path)
