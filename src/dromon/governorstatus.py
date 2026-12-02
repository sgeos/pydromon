"""Managed-side observation export, without governor command authority.

Pure snapshots and a bounded atomic file adapter map to records and host file
operations in the ports. Only the operator socket records attention. Neither
operator-looking message text nor an agent's operator-authority tool is evidence
of human input. The existing operator socket boundary is trusted, not biometric
proof that a human operated a client. Same-user host compromise is out of scope.
"""

import contextlib
import json
import os
import secrets
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from dromon.model import ID_PATTERN, parse_due
from dromon.paths import ProjectPaths
from dromon.privatefiles import open_directory

MAX_EXPORT_BYTES = 4096


class ExportError(ValueError):
    """An export configuration or snapshot is invalid."""


@dataclass(frozen=True, slots=True)
class StatusExport:
    project: str
    path: Path


def parse_export(value: object) -> StatusExport | None:
    """Absence disables export. Unknown keys and noncanonical paths fail closed."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ExportError("governor_status_export must be a table")
    table = cast(dict[str, object], value)
    if set(table) != {"project", "path"}:
        raise ExportError("governor_status_export requires only project and path")
    project, path = table["project"], table["path"]
    if not isinstance(project, str) or ID_PATTERN.fullmatch(project) is None:
        raise ExportError("governor_status_export.project must be an identifier")
    if (
        not isinstance(path, str)
        or not path.startswith("/")
        or "\x00" in path
        or str(Path(path)) != path
        or ".." in Path(path).parts
    ):
        raise ExportError(
            "governor_status_export.path must be a canonical absolute path"
        )
    return StatusExport(project, Path(path))


def snapshot(
    config: StatusExport,
    revision: int,
    generated_at: str,
    last_operator_input: str | None,
) -> bytes:
    """Metadata only. No bodies, paths, credentials or inferred human activity."""
    parse_due(generated_at)
    if last_operator_input is not None:
        parse_due(last_operator_input)
    if type(revision) is not int or not 0 <= revision < 2**63:
        raise ExportError("invalid snapshot revision")
    payload = {
        "version": 1,
        "project": config.project,
        "snapshot_revision": revision,
        "generated_at": generated_at,
        "last_operator_input": last_operator_input,
    }
    encoded = (
        json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode()
    if len(encoded) > MAX_EXPORT_BYTES:
        raise ExportError("status export exceeds its byte limit")
    return encoded


def _private(info: os.stat_result, *, directory: bool) -> None:
    if not directory and info.st_nlink > 1:
        raise OSError("the output file has multiple links")
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if (
        not expected(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
        or (not directory and info.st_nlink != 1)
    ):
        raise OSError("status export requires private owned directories and files")


def write_export(config: StatusExport, paths: ProjectPaths, payload: bytes) -> None:
    """Replace within an existing protected directory using held descriptors.

    Never follow a link, change existing permissions, create directories or truncate
    an existing file. A failed write preserves the previous snapshot, which becomes
    stale. A directory sync failure may occur after replacement, so callers report
    failure without claiming that the previous bytes survived. File operations can
    block in the host kernel, an existing host-level limitation.
    """
    path = config.path
    if (
        not path.is_absolute()
        or ".." in path.parts
        or not any(
            base in path.parents for base in (paths.state_dir, paths.runtime_dir)
        )
    ):
        raise ExportError("status export path is outside protected project directories")
    if len(payload) > MAX_EXPORT_BYTES:
        raise ExportError("status export exceeds its byte limit")
    temporary = f".governor-status-{secrets.token_hex(16)}"
    directory = open_directory(path.parent)
    descriptor: int | None = None
    try:
        _private(os.fstat(directory), directory=True)
        # Validate all directories below the trusted state or runtime boundary.
        # open_directory already refused symbolic links in every ancestor.
        for base in (paths.state_dir, paths.runtime_dir):
            if base in path.parents:
                for parent in (path.parent, *path.parent.parents):
                    if parent == base or base in parent.parents:
                        opened = open_directory(parent)
                        try:
                            _private(os.fstat(opened), directory=True)
                        finally:
                            os.close(opened)
        try:
            existing = os.open(
                path.name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=directory,
            )
        except FileNotFoundError:
            pass
        else:
            try:
                _private(os.fstat(existing), directory=False)
                previous = os.read(existing, MAX_EXPORT_BYTES + 1)
                if len(previous) > MAX_EXPORT_BYTES:
                    raise OSError("existing status export is too large")
                try:
                    document: object = json.loads(previous)
                except (ValueError, UnicodeError, RecursionError) as error:
                    raise OSError(
                        "existing destination is not a status export"
                    ) from error
                if not isinstance(document, dict):
                    raise OSError("existing destination is not a status export")
                table = cast(dict[str, object], document)
                if (
                    type(table.get("version")) is not int
                    or table.get("version") != 1
                    or table.get("project") != config.project
                    or set(table)
                    != {
                        "version",
                        "project",
                        "snapshot_revision",
                        "generated_at",
                        "last_operator_input",
                    }
                ):
                    raise OSError("existing destination is not this project's export")
            finally:
                os.close(existing)
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=directory,
        )
        with os.fdopen(descriptor, "wb") as stream:
            descriptor = None
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path.name, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        if descriptor is not None:
            os.close(descriptor)
        try:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=directory)
        finally:
            os.close(directory)
