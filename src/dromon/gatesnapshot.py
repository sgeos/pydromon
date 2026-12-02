"""Bounded private copies for working tree gates.

The caller owns the destination and removes it on refusal. Copies never follow
source links. The returned digest describes copied bytes rather than a moving
source tree. This is a capture interval, not an atomic filesystem transaction.
"""

import contextlib
import hashlib
import shutil
import sys
from collections.abc import Mapping, Sequence
import os
import stat
import time
import tempfile
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from dromon import readiness

MAX_BYTES: Final = 256 * 1024 * 1024
MAX_FILES: Final = 100_000
SECONDS: Final = 30.0
CHUNK: Final = 128 * 1024
FLAGS: Final = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC


class SnapshotRefused(ValueError):
    """A source cannot be copied within the snapshot contract."""


@dataclass(frozen=True, slots=True)
class Snapshot:
    digest: str
    files: int
    bytes: int
    seconds: float


def _remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise SnapshotRefused("snapshot time bound exceeded")
    return left


def _open(root: int, path: str) -> int:
    parts = path.split("/")
    if any(part in ("", ".", "..", ".git") for part in parts):
        raise SnapshotRefused("snapshot path is unsafe")
    directory = os.dup(root)
    try:
        for part in parts[:-1]:
            child = os.open(part, FLAGS | os.O_DIRECTORY, dir_fd=directory)
            os.close(directory)
            directory = child
        return os.open(parts[-1], FLAGS | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)


def capture(source: Path, destination: Path) -> Snapshot:
    """Copy tracked and nonignored untracked regular files to a new directory.

    Missing tracked paths remain absent. Links and special files are refused.
    Changes to an open file during copying are refused using its metadata before
    and after reading. Other files can change during capture. No source index is
    written and no source configuration executable is invoked by these reads.
    """
    started = time.monotonic()
    deadline = started + SECONDS
    root = -1
    try:
        # The shared listing reader bounds records, bytes and process lifetime.
        paths = readiness.snapshot_paths(source, MAX_FILES, _remaining(deadline))
        if any(
            "secret" in (part.casefold() for part in path.split("/")) for path in paths
        ):
            raise SnapshotRefused("snapshot input lies under a secret directory")
        destination.mkdir(mode=0o700)
        root = os.open(source, FLAGS | os.O_DIRECTORY)
        digest = hashlib.sha256(b"dromon-gate-snapshot-v1\0")
        count = total = 0
        for path in sorted(paths):
            _remaining(deadline)
            try:
                descriptor = _open(root, path)
            except FileNotFoundError:
                continue
            try:
                before = os.fstat(descriptor)
                if not stat.S_ISREG(before.st_mode):
                    raise SnapshotRefused("snapshot input is not a regular file")
                target = destination / path
                target.parent.mkdir(parents=True, exist_ok=True)
                mode = 0o755 if before.st_mode & stat.S_IXUSR else 0o644
                name = os.fsencode(path)
                digest.update(len(name).to_bytes(8, "big") + name)
                digest.update(mode.to_bytes(4, "big"))
                digest.update(before.st_size.to_bytes(8, "big"))
                with target.open("xb") as output:
                    while True:
                        _remaining(deadline)
                        block = os.read(descriptor, CHUNK)
                        if not block:
                            break
                        total += len(block)
                        if total > MAX_BYTES:
                            raise SnapshotRefused("snapshot byte bound exceeded")
                        output.write(block)
                        digest.update(block)
                after = os.fstat(descriptor)
                if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                    after.st_size,
                    after.st_mtime_ns,
                    after.st_ctime_ns,
                ):
                    raise SnapshotRefused("snapshot input changed while being copied")
                target.chmod(mode)
                count += 1
            finally:
                os.close(descriptor)
        _remaining(deadline)
        return Snapshot(digest.hexdigest(), count, total, time.monotonic() - started)
    except (OSError, readiness.ReadinessUnknown, readiness.TreeUncovered) as error:
        raise SnapshotRefused(str(error)) from error
    finally:
        if root >= 0:
            os.close(root)


def prepare(
    base: Path, run_id: str, source: Path, commit: str
) -> tuple[Path, Snapshot]:
    """Make a private copy with isolated repository metadata for gate commands."""
    import shutil

    from dromon import commitruns

    checkout = commitruns.make_checkout(
        base,
        run_id,
        source,
        commit,
        commitruns.git_environment(os.environ),
        populate=False,
    )
    try:
        copied = checkout.tree.parent / "input"
        result = capture(source, copied)
        (checkout.tree / ".git").rename(copied / ".git")
        shutil.rmtree(checkout.tree)
        return copied, result
    except BaseException:
        commitruns.remove_checkout(base, run_id)
        raise


def temporary_directory(parent: Path) -> Path:
    """Use a short private directory even when the snapshot lives deep in HOME.

    The private checkout keeps only its unpredictable basename for recovery.
    The command has the daemon user's authority, as with the checkout itself.
    """
    from dromon import commitruns

    marker = parent / "gate-tmp"
    try:
        descriptor = os.open(marker, FLAGS | os.O_NONBLOCK)
    except FileNotFoundError:
        created = Path(tempfile.mkdtemp(prefix="dg-", dir="/tmp"))  # noqa: S108
        try:
            with marker.open("x") as output:
                output.write(created.name)
        except BaseException:
            shutil.rmtree(created)
            raise
        return created
    with os.fdopen(descriptor) as source:
        info = os.fstat(source.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_size > 63
        ):
            raise SnapshotRefused("gate temporary directory record is invalid")
        name = source.read(64)
    if re.fullmatch(r"dg-[a-z0-9_]{8}", name) is None:
        raise SnapshotRefused("gate temporary directory name is invalid")
    temporary = Path("/tmp") / name  # noqa: S108
    commitruns._private_base(temporary)  # pyright: ignore[reportPrivateUsage]
    return temporary


def remove_temporary(parent: Path) -> None:
    """Remove only the checked private directory recorded by this checkout."""
    marker = parent / "gate-tmp"
    if not os.path.lexists(marker):
        return
    temporary = temporary_directory(parent)
    from dromon import commitruns

    commitruns._remove_entry(temporary.parent.resolve(), temporary.name)  # pyright: ignore[reportPrivateUsage]
    marker.unlink()


def environment(
    tree: Path,
    interpreter: dict[str, str],
    *,
    daemon_environment: Mapping[str, str] | None = None,
    writable_roots: Sequence[Path] = (),
    gate_path: str | None = None,
) -> dict[str, str]:
    """Keep operator tool locations without inheriting line tool configuration.

    Cache contents and tools outside writable roots are trusted daemon-user state.
    Resolving links rejects aliases into a writable root. This is a start-time
    observation and does not prevent another process replacing tools afterwards.
    """
    home = tree.parent / "run-home"
    temporary = temporary_directory(tree.parent)
    home.mkdir(mode=0o700, exist_ok=True)
    source = os.environ if daemon_environment is None else daemon_environment
    roots: list[str] = []
    for root in (tree, *writable_roots):
        roots.append(os.path.abspath(root).casefold())
        with contextlib.suppress(OSError, RuntimeError):
            roots.append(str(root.resolve()).casefold())
    directories: list[str] = []
    for entry in (source.get("PATH", "") if gate_path is None else gate_path).split(
        os.pathsep
    ):
        candidate = Path(entry)
        if not candidate.is_absolute() or any(ord(char) < 32 for char in entry):
            continue
        try:
            resolved = candidate.resolve(strict=True)
            if not resolved.is_dir() or any(
                os.path.commonpath([str(resolved).casefold(), root]) == root
                for root in roots
            ):
                continue
        except (OSError, RuntimeError):
            continue
        if str(resolved) not in directories:
            directories.append(str(resolved))
    if len(os.pathsep.join(directories)) > 16384:
        raise SnapshotRefused("gate PATH exceeds receipt bound")
    cache = source.get("UV_CACHE_DIR")
    if not cache:
        user_home = Path(source.get("HOME", str(Path.home())))
        if sys.platform == "darwin":
            cache = str(user_home / "Library/Caches/uv")
        else:
            cache = str(
                Path(source.get("XDG_CACHE_HOME", str(user_home / ".cache"))) / "uv"
            )
    if not Path(cache).is_absolute():
        raise SnapshotRefused("gate cache directory must be absolute")
    return {
        "PATH": os.pathsep.join(directories),
        "UV_CACHE_DIR": cache,
        "HOME": str(home),
        "TMPDIR": str(temporary),
        "LC_ALL": "C",
        **interpreter,
    }


def integrity(tree: Path, expected: str) -> str:
    """Bounded end check, including nonignored additions, outside the event loop.

    This detects final differences, not temporary edits restored before the check.
    The command and all other processes with the daemon's authority remain trusted.
    """
    import tempfile

    try:
        with tempfile.TemporaryDirectory(prefix="verify-", dir=tree.parent) as area:
            observed = capture(tree, Path(area) / "input")
        return "unchanged" if observed.digest == expected else "changed"
    except (SnapshotRefused, OSError):
        return "unverifiable"


def check_tools(
    argv: Sequence[str],
    environment: Mapping[str, str],
    *,
    writable_roots: Sequence[Path] = (),
    snapshot: Path | None = None,
) -> None:
    """Refuse a check.sh gate before launch with fixed tool names only."""
    from dromon import codex

    roots = (*writable_roots, *((snapshot,) if snapshot is not None else ()))
    if any(Path(argument).name == "check.sh" for argument in argv):
        for tool in ("uv", "git", "shellcheck"):
            found = shutil.which(tool, path=environment["PATH"])
            if found is None:
                raise SnapshotRefused(f"gate required tool unavailable: {tool}")

            try:
                selected = Path(found).absolute()
                resolved = selected.resolve(strict=True)
                # Reuse the Codex launch boundary for selected and resolved names.
                writable = codex._line_writable(selected, roots)  # pyright: ignore[reportPrivateUsage]
                writable = writable or any(
                    os.path.commonpath(
                        [str(resolved).casefold(), str(root.resolve()).casefold()]
                    )
                    == str(root.resolve()).casefold()
                    for root in roots
                )
            except (OSError, RuntimeError):
                raise SnapshotRefused(
                    f"gate required tool unavailable: {tool}"
                ) from None
            if writable:
                raise SnapshotRefused(f"gate required tool is line-writable: {tool}")
