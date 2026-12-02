"""Synthetic aliases never permit output through a second file name."""

import os
from pathlib import Path

import pytest

from dromon import (
    client,
    launcher,
    runs,
    statesnapshot,
    teacher,
    cursor,
    launchsmoke,
    commitruns,
)
from dromon.model import RunStatus, State
from dromon.paths import ProjectPaths
from test_role_scratch import World, TREE
from dromon.scheduler import LineToolRefused


def alias(target: Path, outside: Path) -> None:
    outside.write_bytes(b"sentinel")
    outside.chmod(0o600)
    os.link(outside, target)


def test_scratch_does_not_truncate_outside_alias(tmp_path: Path) -> None:
    world = World(tmp_path / "project")
    try:
        scratch = world.root / TREE / "tmp"
        scratch.mkdir(exist_ok=True)
        outside = tmp_path / "outside"
        alias(scratch / "alias", outside)
        with pytest.raises(LineToolRefused):
            world.scheduler.write_scratch_file("alpha", "alias", "replacement")
        assert outside.read_bytes() == b"sentinel"
    finally:
        world.log.close()


@pytest.mark.parametrize(
    "kind", ["launcher", "receipt", "snapshot", "client", "teacher"]
)
def test_output_refuses_existing_hardlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    target = tmp_path / "output"
    outside = tmp_path / "outside"

    def no_process(*args: object, **kwargs: object) -> int:
        del args, kwargs
        raise AssertionError("must refuse before starting a process")

    if kind == "launcher":
        alias(target.with_name(target.name + ".part"), outside)
        assert launcher._write_private(target, {"value": "replacement"}) is None  # pyright: ignore[reportPrivateUsage]
    elif kind == "receipt":
        alias(target.with_name(f".{target.name}.{os.getpid()}"), outside)
        with pytest.raises(OSError):
            runs.write_receipt(target, runs.Receipt(RunStatus.EXITED, 0, ""))
    elif kind == "snapshot":
        alias(target.with_name(target.name + ".writing"), outside)
        with pytest.raises(OSError):
            statesnapshot.write(
                target,
                schema_version=1,
                seq=0,
                first_row="",
                nth_row="",
                state=State(),
                times={name: {} for name in statesnapshot.TIMES_FIELDS},
            )
    elif kind == "client":
        paths = ProjectPaths(tmp_path, tmp_path, tmp_path)
        alias(paths.daemon_output, outside)
        monkeypatch.setattr(os, "posix_spawn", no_process)
        with pytest.raises(OSError):
            client.start(paths)
    else:
        alias(target, outside)
        monkeypatch.setattr(teacher.spawn, "start", no_process)
        with pytest.raises(OSError):
            teacher._start_detached(["synthetic"], {}, target)  # pyright: ignore[reportPrivateUsage]
    assert outside.read_bytes() == b"sentinel"


@pytest.mark.parametrize("kind", ["cursor", "stand-in", "attributes"])
def test_generated_text_refuses_existing_alias(tmp_path: Path, kind: str) -> None:
    outside = tmp_path / "outside"
    if kind == "cursor":
        alias(tmp_path / "cli-config.json", outside)
        with pytest.raises(OSError):
            cursor.write_configuration(tmp_path, (), ())
    elif kind == "stand-in":
        alias(tmp_path / "stand-in", outside)
        with pytest.raises(OSError):
            launchsmoke._write_stand_in(tmp_path, "stand-in")  # pyright: ignore[reportPrivateUsage]
    else:
        info = tmp_path / ".git" / "info"
        info.mkdir(parents=True)
        alias(info / "attributes", outside)
        with pytest.raises(commitruns.CommitRefused):
            commitruns._no_filters(tmp_path)  # pyright: ignore[reportPrivateUsage]
    assert outside.read_bytes() == b"sentinel"
