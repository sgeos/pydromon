"""Phase one file observation, pure policy and one bounded host-file adapter.

No source text is authority. These records and bounded scans map directly to the
Rust and Keleusma ports. File descriptors and monotonic scheduling remain host
operations. A restart deliberately reports a history gap instead of claiming a
persisted source cursor. Relay delivery uses the daemon's durable ordinary mail.
"""

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import cast

from dromon.governorstatus import MAX_EXPORT_BYTES
from dromon.model import ID_PATTERN, parse_due
from dromon.privatefiles import open_regular

MAX_PROJECTS = 16
MAX_READ = 65536
MAX_RECORDS = 128
MAX_LINE = 16384
MAX_ISSUES = 4
MAX_SEEN = 256
MAX_SECONDS = 30 * 86400


class GovernorError(ValueError):
    """An invalid operator configuration or untrusted source."""


def _table(value: object, keys: set[str]) -> dict[str, object]:
    if not isinstance(value, dict):
        raise GovernorError("governor requires tables")
    result = cast(dict[str, object], value)
    if not set(result) <= keys:
        raise GovernorError("unknown governor key")
    return result


def _id(value: object) -> str:
    if not isinstance(value, str) or ID_PATTERN.fullmatch(value) is None:
        raise GovernorError("governor requires identifiers")
    return value


def _path(value: object) -> Path:
    if (
        not isinstance(value, str)
        or not value.startswith("/")
        or value.startswith("//")
        or "\x00" in value
        or str(Path(value)) != value
        or ".." in Path(value).parts
        or len(value.encode()) > 4096
    ):
        raise GovernorError("governor paths must be canonical absolute paths")
    return Path(value)


def _seconds(value: object) -> int:
    if type(value) is not int or not 60 <= value <= MAX_SECONDS:
        raise GovernorError("governor intervals must be 60 through 2592000 seconds")
    return value


def _date(value: object) -> datetime:
    if (
        not isinstance(value, str)
        or re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value
        )
        is None
    ):
        raise GovernorError("governor timestamps must be canonical UTC seconds")
    try:
        return parse_due(value)
    except ValueError as error:
        raise GovernorError("invalid governor timestamp") from error


def _minute(value: object) -> int:
    if (
        not isinstance(value, str)
        or re.fullmatch(r"[0-2][0-9]:[0-5][0-9]", value) is None
    ):
        raise GovernorError("quiet hours require HH:MM UTC")
    hour, minute = map(int, value.split(":"))
    if hour > 23:
        raise GovernorError("invalid quiet hour")
    return hour * 60 + minute


@dataclass(frozen=True, slots=True)
class Project:
    project: str
    relay: Path
    status: Path | None
    enabled_at: str
    interval: int
    drought: int
    stale: int


@dataclass(frozen=True, slots=True)
class Config:
    allowed_paths: frozenset[Path]
    destination: str
    projects: tuple[Project, ...]
    quiet_start: int | None = None
    quiet_end: int | None = None
    heartbeat: int = 3600

    def quiet(self, now: datetime) -> bool:
        start, end = self.quiet_start, self.quiet_end
        if start is None or end is None:
            return False
        minute = now.hour * 60 + now.minute
        if start < end:
            return start <= minute < end
        return minute >= start or minute < end


def parse_config(value: object) -> Config | None:
    """Validate a separate exact file allowlist before any host operation."""
    if value is None:
        return None
    table = _table(
        value,
        {
            "allowed_paths",
            "destination",
            "projects",
            "quiet_start_utc",
            "quiet_end_utc",
            "heartbeat_seconds",
        },
    )
    allowed = table.get("allowed_paths")
    projects = table.get("projects")
    if (
        not isinstance(allowed, list)
        or not 1 <= len(cast(list[object], allowed)) <= MAX_PROJECTS * 2
    ):
        raise GovernorError("governor requires 1 through 32 allowed paths")
    paths = tuple(_path(p) for p in cast(list[object], allowed))
    if len(set(paths)) != len(paths):
        raise GovernorError("duplicate allowed path")
    if (
        not isinstance(projects, list)
        or not 1 <= len(cast(list[object], projects)) <= MAX_PROJECTS
    ):
        raise GovernorError("governor requires 1 through 16 projects")
    result: list[Project] = []
    used: set[Path] = set()
    for raw in cast(list[object], projects):
        row = _table(
            raw,
            {
                "id",
                "relay_path",
                "status_path",
                "enabled_at",
                "interval_seconds",
                "drought_seconds",
                "stale_seconds",
            },
        )
        relay = _path(row.get("relay_path"))
        status = None if "status_path" not in row else _path(row["status_path"])
        for path in (relay,) if status is None else (relay, status):
            if path not in paths or path in used:
                raise GovernorError("source path is unallowlisted or reused")
            used.add(path)
        enabled = row.get("enabled_at")
        _date(enabled)
        result.append(
            Project(
                _id(row.get("id")),
                relay,
                status,
                cast(str, enabled),
                _seconds(row.get("interval_seconds", 300)),
                _seconds(row.get("drought_seconds", 86400)),
                _seconds(row.get("stale_seconds", 300)),
            )
        )
    if len({p.project for p in result}) != len(result):
        raise GovernorError("duplicate governor project")
    start, end = table.get("quiet_start_utc"), table.get("quiet_end_utc")
    if (start is None) != (end is None):
        raise GovernorError("both quiet hours are required")
    first = None if start is None else _minute(start)
    last = None if end is None else _minute(end)
    if first is not None and first == last:
        raise GovernorError("equal quiet endpoints are ambiguous")
    heartbeat = _seconds(table.get("heartbeat_seconds", 3600))
    if heartbeat <= max(p.interval for p in result):
        raise GovernorError("heartbeat must exceed every collection interval")
    return Config(
        frozenset(paths),
        _id(table.get("destination")),
        tuple(sorted(result, key=lambda p: p.project)),
        first,
        last,
        heartbeat,
    )


def _open(config: Config, path: Path) -> int:
    # Checked on every read, including callers constructing records directly.
    if path not in config.allowed_paths or _path(str(path)) != path:
        raise GovernorError("source path is not allowlisted")
    descriptor = open_regular(path)
    found = os.fstat(descriptor)
    if found.st_uid != os.getuid() or found.st_mode & 0o077:
        os.close(descriptor)
        raise GovernorError("source must be private and owned")
    return descriptor


def _json(data: bytes) -> dict[str, object]:
    def unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise GovernorError("duplicate source field")
            result[key] = value
        return result

    value: object = json.loads(data, object_pairs_hook=unique)
    if not isinstance(value, dict):
        raise GovernorError("source must be an object")
    return cast(dict[str, object], value)


@dataclass(slots=True)
class Cursor:
    identity: tuple[int, int] | None = None
    offset: int = 0
    anchor: bytes = b""
    gap: bool = True
    issues: dict[str, dict[str, object]] = field(
        default_factory=dict[str, dict[str, object]]
    )
    seen: dict[str, str] = field(default_factory=dict[str, str])
    revision: int | None = None
    generation: datetime | None = None
    last_input: datetime | None = None
    rollback: bool = False
    last_now: datetime | None = None
    stalled_passes: int = 0
    partial_passes: int = 0


def _notice(row: dict[str, object]) -> tuple[str, dict[str, object]]:
    if (
        set(row)
        != {
            "v",
            "message_id",
            "sender",
            "operator_id",
            "kind",
            "body",
            "choices",
            "reply_to",
        }
        or type(row["v"]) is not int
        or row["v"] != 1
    ):
        raise GovernorError("unsupported notice schema")
    key = _id(row["message_id"])
    _id(row["operator_id"])
    sender, body, kind = row["sender"], row["body"], row["kind"]
    if (
        not isinstance(sender, str)
        or len(sender) > 256
        or not isinstance(body, str)
        or len(body.encode()) > MAX_LINE
        or kind not in ("note", "question", "issue")
    ):
        raise GovernorError("invalid notice fields")
    choices = row["choices"]
    if (
        not isinstance(choices, list)
        or len(cast(list[object], choices)) > 32
        or not all(
            isinstance(c, str) and len(c) <= 256 for c in cast(list[object], choices)
        )
    ):
        raise GovernorError("invalid notice choices")
    if row["reply_to"] is not None:
        _id(row["reply_to"])
    # A hint in untrusted prose cannot establish a real hold or failure.
    lower = body.lower()
    category = (
        "question"
        if kind == "question"
        else "issue"
        if kind == "issue"
        else "failure_hint"
        if "fail" in lower or "error" in lower
        else "hold_hint"
        if "hold" in lower or "held" in lower
        else "notice"
    )
    excerpt = json.dumps(body[:64], ensure_ascii=True)[1:-1][:192]
    return key, {"id": key, "category": category, "untrusted_excerpt": excerpt}


def _relay(config: Config, project: Project, cursor: Cursor) -> dict[str, object]:
    reason = "history_unknown" if cursor.gap else None
    try:
        descriptor = _open(config, project.relay)
        with os.fdopen(descriptor, "rb") as source:
            info = os.fstat(source.fileno())
            identity = (info.st_dev, info.st_ino)
            if cursor.identity is not None:
                source.seek(max(0, cursor.offset - len(cursor.anchor)))
                if (
                    cursor.identity != identity
                    or info.st_size < cursor.offset
                    or source.read(len(cursor.anchor)) != cursor.anchor
                ):
                    cursor.offset = 0
                    cursor.anchor = b""
                    cursor.gap = True
                    cursor.partial_passes = 0
                    reason = "rotation_gap"
            cursor.identity = identity
            source.seek(cursor.offset)
            data = source.read(MAX_READ + 1)
            bounded = len(data) > MAX_READ
            data = data[:MAX_READ]
            consumed = 0
            records = 0
            # JSON Lines has exactly one delimiter. Raw carriage returns inside
            # a record must reach validation rather than impersonate a partial tail.
            lines = data.split(b"\n")
            for index, piece in enumerate(lines[:MAX_RECORDS]):
                line = piece + b"\n" if index < len(lines) - 1 else piece
                if not line.endswith(b"\n"):
                    # Leave a partial append for next time. An oversized record is
                    # skipped in bounded chunks and permanently records a gap.
                    if len(line) >= MAX_LINE:
                        consumed += len(line)
                        cursor.gap = True
                        reason = "oversized_record"
                    break
                consumed += len(line)
                records += 1
                if len(line) > MAX_LINE:
                    cursor.gap = True
                    reason = "oversized_record"
                    continue
                try:
                    row = _json(line)
                    key, issue = _notice(row)
                    digest = hashlib.sha256(line).hexdigest()
                    if key in cursor.seen:
                        if cursor.seen[key] != digest:
                            cursor.gap = True
                            reason = "conflicting_notice"
                        continue
                    cursor.seen[key] = digest
                    if len(cursor.seen) > MAX_SEEN:
                        del cursor.seen[next(iter(cursor.seen))]
                        cursor.gap = True
                        reason = "dedup_window_exceeded"
                    cursor.issues[key] = issue
                    if len(cursor.issues) > MAX_ISSUES:
                        del cursor.issues[next(iter(cursor.issues))]
                except (ValueError, UnicodeError, RecursionError):
                    cursor.gap = True
                    reason = "invalid_notice"
            if consumed == 0 and b"\n" in data:
                cursor.stalled_passes = min(2, cursor.stalled_passes + 1)
            else:
                cursor.stalled_passes = 0
            if consumed < len(data) and b"\n" not in data[consumed:]:
                cursor.partial_passes = min(2, cursor.partial_passes + 1)
            else:
                cursor.partial_passes = 0
            cursor.offset += consumed
            source.seek(max(0, cursor.offset - 64))
            cursor.anchor = source.read(min(64, cursor.offset))
            backlog = bounded or records == MAX_RECORDS and consumed < len(data)
            if cursor.stalled_passes >= 2:
                reason = "cursor_stalled"
            elif backlog:
                reason = "collection_backlog"
            elif cursor.partial_passes >= 2 or consumed < len(data) and reason is None:
                reason = "partial_record"
            return {
                "state": "unknown" if reason else "observed",
                "reason": reason,
                "history_complete": False,
                "backlog": backlog,
                "cursor": cursor.offset,
                "retained_notices": list(cursor.issues.values()),
                "retention_limit": MAX_ISSUES,
            }
    except (OSError, ValueError, UnicodeError, RecursionError):
        cursor.gap = True
        return {
            "state": "unknown",
            "reason": "source_unavailable_or_invalid",
            "history_complete": False,
            "retained_notices": list(cursor.issues.values()),
        }


def _attention(
    config: Config, project: Project, cursor: Cursor, now: datetime
) -> dict[str, object]:
    if cursor.last_now is not None and now < cursor.last_now:
        cursor.rollback = True
    cursor.last_now = max(now, cursor.last_now or now)
    if project.status is None:
        return {"state": "unknown", "reason": "no_status_export"}
    try:
        descriptor = _open(config, project.status)
        with os.fdopen(descriptor, "rb") as source:
            data = source.read(MAX_EXPORT_BYTES + 1)
        if len(data) > MAX_EXPORT_BYTES:
            raise GovernorError("oversized status")
        row = _json(data)
        if (
            set(row)
            != {
                "version",
                "project",
                "snapshot_revision",
                "generated_at",
                "last_operator_input",
            }
            or type(row["version"]) is not int
            or row["version"] != 1
            or row["project"] != project.project
        ):
            raise GovernorError("unsupported status schema")
        revision = row["snapshot_revision"]
        if type(revision) is not int or not 0 <= revision < 2**63:
            raise GovernorError("invalid status revision")
        generated = _date(row["generated_at"])
        last = (
            None
            if row["last_operator_input"] is None
            else _date(row["last_operator_input"])
        )
        if (
            cursor.revision is not None
            and revision < cursor.revision
            or cursor.generation is not None
            and revision == cursor.revision
            and last != cursor.last_input
            or cursor.generation is not None
            and generated < cursor.generation
            or cursor.last_input is not None
            and (last is None or last < cursor.last_input)
        ):
            cursor.rollback = True
        cursor.revision = max(revision, cursor.revision or revision)
        cursor.generation = max(generated, cursor.generation or generated)
        if last is not None:
            cursor.last_input = max(last, cursor.last_input or last)
        enabled = _date(project.enabled_at)
        if (
            cursor.rollback
            or generated > now
            or last is not None
            and last > generated
            or enabled > now
        ):
            return {"state": "unknown", "reason": "clock_or_revision_regression"}
        if int((now - generated).total_seconds()) > project.stale:
            return {"state": "unknown", "reason": "stale_status"}
        baseline = last if last is not None else enabled
        age = max(0, int((now - baseline).total_seconds()))
        return {
            "state": "drought" if age >= project.drought else "recent",
            "age_seconds": age,
            "basis": "export_claims_human_input"
            if last is not None
            else "export_claims_no_input_explicit_enablement",
            "claimed": True,
            "last_operator_input": row["last_operator_input"],
            "snapshot_revision": revision,
        }
    except (OSError, ValueError, UnicodeError, RecursionError):
        return {"state": "unknown", "reason": "status_unavailable_or_invalid"}


@dataclass(slots=True)
class Collector:
    config: Config
    cursors: dict[str, Cursor] = field(default_factory=dict[str, Cursor])
    rows: dict[str, dict[str, object]] = field(
        default_factory=dict[str, dict[str, object]]
    )
    due: dict[str, float] = field(default_factory=dict[str, float])

    def collect(self, now: datetime, monotonic: float) -> bool:
        """Sequential bounded scans. Quiet hours do not suppress observation."""
        changed = False
        for project in self.config.projects:
            if monotonic < self.due.get(project.project, monotonic):
                continue
            cursor = self.cursors.setdefault(project.project, Cursor())
            self.rows[project.project] = {
                "project": project.project,
                "collected_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "relay": _relay(self.config, project, cursor),
                "attention": {
                    **_attention(self.config, project, cursor, now),
                    "claimed": True,
                },
                "work_state": "unknown",
                "dispatch_eligibility": "unavailable_in_phase_1",
            }
            self.due[project.project] = monotonic + project.interval
            changed = True
        return changed

    def collect_snapshot(self, now: datetime, monotonic: float) -> dict[str, object]:
        """Return a completed view for publication by the event-loop owner."""
        self.collect(now, monotonic)
        return self.document(now)

    def document(self, now: datetime) -> dict[str, object]:
        return {
            "version": 1,
            "untrusted_source_data": True,
            "quiet_hours": self.config.quiet(now),
            "projects": [
                self.rows.get(
                    p.project,
                    {
                        "project": p.project,
                        "state": "unknown",
                        "reason": "not_collected",
                    },
                )
                for p in self.config.projects
            ],
        }


def digest(document: dict[str, object]) -> tuple[str, str]:
    """Stable content identity for normal durable mail and at least once delivery."""
    body = json.dumps(
        document, sort_keys=True, ensure_ascii=True, separators=(",", ":")
    )
    if len(body.encode()) > 48000:
        raise GovernorError("digest exceeds byte bound")
    # Ignore only our schema's clock-derived presentation fields, never source text.
    stable = {key: value for key, value in document.items() if key != "quiet_hours"}
    rows = cast(list[dict[str, object]], document.get("projects", []))
    stable["projects"] = [
        {
            **{
                key: value
                for key, value in row.items()
                if key not in {"collected_at", "attention"}
            },
            **(
                {
                    "attention": {
                        key: value
                        for key, value in cast(
                            dict[str, object], row["attention"]
                        ).items()
                        if key not in {"age_seconds", "snapshot_revision"}
                    }
                }
                if "attention" in row
                else {}
            ),
        }
        for row in rows
    ]
    identity = json.dumps(
        stable, sort_keys=True, ensure_ascii=True, separators=(",", ":")
    )
    return "m-gov-" + hashlib.sha256(identity.encode()).hexdigest()[:32], body


def delivery_id(content_id: str, revision: int) -> str:
    """Distinguish a recurring state transition using the durable local revision."""
    return (
        "m-gov-" + hashlib.sha256(f"{content_id}:{revision}".encode()).hexdigest()[:32]
    )


def heartbeat(config: Config, now: datetime) -> tuple[str, str]:
    """Small liveness notice without source text, bounded to one identity per slot."""
    body = json.dumps(
        {
            "version": 1,
            "kind": "governor_heartbeat",
            "projects": len(config.projects),
            "interval_seconds": config.heartbeat,
            "slot": int(now.timestamp()) // config.heartbeat,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return "m-gov-" + hashlib.sha256(body.encode()).hexdigest()[:32], body


def page(document: dict[str, object], args: dict[str, object]) -> dict[str, object]:
    """Four projects per stable digest page. A changed view invalidates cursors."""
    if set(args) - {"cursor"}:
        raise GovernorError("governor digest accepts only cursor")
    _, body = digest(document)
    # Pages bind the entire displayed view, including timestamps.
    key = "m-gov-" + hashlib.sha256(body.encode()).hexdigest()[:32]
    offset = 0
    cursor = args.get("cursor")
    if cursor is not None:
        if (
            not isinstance(cursor, str)
            or re.fullmatch(r"m-gov-[0-9a-f]{32}:[0-9]{1,2}", cursor) is None
        ):
            raise GovernorError("invalid governor digest cursor")
        prefix, raw = cursor.split(":")
        offset = int(raw)
        if prefix != key or offset == 0 or offset % 4 or offset >= MAX_PROJECTS:
            raise GovernorError("stale or invalid governor digest cursor")
    rows = cast(list[dict[str, object]], document.get("projects", []))
    if offset and offset >= len(rows):
        raise GovernorError("cursor is past this digest")
    return {
        **document,
        "digest_id": key,
        "projects": rows[offset : offset + 4],
        "next_cursor": f"{key}:{offset + 4}" if offset + 4 < len(rows) else None,
    }
