"""Bounded private copies for working tree gates.

The caller owns the destination and removes it on refusal. Copies never follow
source links. The returned digest describes copied bytes rather than a moving
source tree. This is a capture interval, not an atomic filesystem transaction.
"""

import hashlib
import os
import stat
import time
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


def environment(tree: Path, interpreter: dict[str, str]) -> dict[str, str]:
    """Fixed gate environment with no inherited Python or tool configuration."""
    home = tree.parent / "home"
    temporary = tree.parent / "tmp"
    home.mkdir(mode=0o700, exist_ok=True)
    temporary.mkdir(mode=0o700, exist_ok=True)
    return {
        "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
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
