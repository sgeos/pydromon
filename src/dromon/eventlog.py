"""The append-only event log, stored in SQLite.

The log is the daemon's only durable state. Opening a log replays every event into a
``State``, and appending an event checks it against that state before it is stored, so
the stored sequence is always one that replays without error. ``replay`` rebuilds the
state from a log file alone, which is how recovery and a newly attached client agree
with the daemon. ``docs/protocol/EVENT_LOG.md`` is normative.

Assumptions and failure modes.

- One process writes a log. An append checks inside its transaction that no other
  writer has appended since this process last read, and raises ``LogConflict`` if one
  has, rather than storing an event checked against stale state.
- Triggers reject ``UPDATE`` and ``DELETE``, so the log is append-only through SQLite.
  Anyone with write access to the file can still alter it, so the triggers guard against
  mistakes, not against an adversary. File permissions are the security boundary.
- A row that fails to decode or to apply makes the whole log unreadable, reported as
  ``LogCorrupt`` with its sequence number. Nothing skips a bad row silently.
- A new log file is created readable and writable by its owner only, since it holds
  message bodies and operator answers. SQLite gives its journal the same mode. An
  existing file keeps its mode, and the directory's permissions are the caller's
  concern.
- ``recorded_at`` is metadata from an injected clock. It is stored but never read by the
  model, so replay is deterministic whatever the clock returned.
"""

import os
import sqlite3
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from types import TracebackType
from typing import Final, Self, cast

from dromon import credentials, statesnapshot
from dromon.codec import DecodeError, decode, encode
from dromon.mailbox import counts_unanswered
from dromon.model import (
    Event,
    EventRejected,
    Line,
    LineAwakened,
    LineCreated,
    LineHeld,
    LineHibernated,
    LineReleased,
    LineAddress,
    LineMail,
    LineStateChanged,
    MessageAcknowledged,
    MessageRead,
    MessageReceived,
    MessageSent,
    State,
    RoleNoted,
    check_failure_class,
)

SCHEMA_VERSION: Final = 1
"""Stored in ``PRAGMA user_version``. A log with any other version is refused."""

_SCHEMA: Final = (
    """CREATE TABLE events (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        recorded_at TEXT NOT NULL,
        payload TEXT NOT NULL
    ) STRICT""",
    """CREATE TRIGGER events_no_update BEFORE UPDATE ON events
    BEGIN SELECT RAISE(ABORT, 'the event log is append-only'); END""",
    """CREATE TRIGGER events_no_delete BEFORE DELETE ON events
    BEGIN SELECT RAISE(ABORT, 'the event log is append-only'); END""",
    f"PRAGMA user_version = {SCHEMA_VERSION}",
)

type Clock = Callable[[], str]


def utc_now() -> str:
    """Return the current time in Coordinated Universal Time, ISO 8601 with ``Z``."""
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


class LogError(Exception):
    """The event log cannot be used."""


class LogCorrupt(LogError):
    """A stored row cannot be replayed."""


class LogConflict(LogError):
    """Another writer appended to the log since this process last read it."""


@dataclass(frozen=True, slots=True)
class Entry:
    seq: int
    recorded_at: str
    event: Event


class RestoreMismatch(StrEnum):
    """Why a state restored from a snapshot was not confirmed by a full replay of the
    log, in fixed words. **Review of 49236ad, item 1.**

    ``state_differs`` means the replay's state or recorded times encode to another
    digest than the snapshot's. ``log_corrupt`` means the log could not be replayed
    through the snapshot's ``seq``. ``check_failed`` means the check itself could not
    run, as when the copy of the log cannot be written, and names the exception's
    type. Each is treated alike, since a state that was not confirmed is not
    trusted."""

    STATE_DIFFERS = "state_differs"
    LOG_CORRUPT = "log_corrupt"
    CHECK_FAILED = "check_failed"


@dataclass(frozen=True, slots=True)
class Restored:
    """What a start that restored from a snapshot keeps to check it later."""

    seq: int
    first_row: str
    nth_row: str
    digest: str


VERIFY_NONE: Final = "none"
"""No snapshot was used, so nothing is checked."""
VERIFY_PENDING: Final = "pending"
VERIFY_PASSED: Final = "passed"
VERIFY_FAILED: Final = "failed"


class EventLog:
    """An open event log and the state its events build.

    Opening a path that does not exist creates an empty log. Not safe to share between
    threads. Use one instance per process and one writer per log file.
    """

    def __init__(
        self, path: Path, clock: Clock = utc_now, *, snapshots: bool = False
    ) -> None:
        """Open the log at ``path``, creating it if absent, and rebuild the state.
        **Round 15, item 4.** With ``snapshots`` the state is restored from the
        snapshot beside the log when it can be trusted, and the events after it are
        replayed, and a snapshot is written as the log grows and when it closes, as
        ``dromon.statesnapshot`` specifies. Without it, as in every test that does
        not ask, nothing is read or written beside the log."""
        _create_private(path)
        self._connection = sqlite3.connect(path, isolation_level=None)
        self._clock = clock
        self.path = path
        self._times = RecordedTimes()
        self._snapshots = snapshots
        self.restored: Restored | None = None
        """The snapshot this process restored from, until its check ends."""
        started = time.monotonic()
        try:
            _initialize(self._connection)
            self.start = self._open(snapshots)
        except BaseException:
            self._connection.close()
            raise
        self._newest_role_entries: dict[str, RoleNoted] = {}
        for entry in self._state.role_entries.values():
            self._newest_role_entries[entry.role_id] = entry
        self.start.seconds = time.monotonic() - started
        self.opened_seq = self._last_seq
        """The newest sequence number when this process opened the log."""
        self.opened_bytes = self.size_bytes()
        """The log's size when this process opened it, or ``None`` if unknown."""
        self.secrets: credentials.SecretSource | None = None
        """Where the literal secret values come from, which the daemon sets, so that
        ``append`` masks them as ``credentials`` says. ``None`` masks by pattern
        only."""

    def newest_role_entry(self, role_id: str) -> RoleNoted | None:
        """Newest journal entry in constant time. Rebuilt once on open, including
        snapshot restores, and updated only after a successful append. The index
        holds one entry per role and does not alter the persisted format."""
        return self._newest_role_entries.get(role_id)

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        """Close the log, first writing a snapshot of a log that grew since the last
        one, when snapshots are on, so the next start replays little."""
        try:
            if self._snapshots and self._last_seq > self.start.snapshot_seq:
                self.write_snapshot()
        finally:
            self._connection.close()

    def _open(self, snapshots: bool) -> "StartReport":
        """Rebuild the state, from the snapshot when ``snapshots`` and it can be
        trusted, and otherwise from every event."""
        if not snapshots:
            self._state, self._last_seq = _replay(self._connection, self._times)
            return StartReport("off", 0, None, self._last_seq)
        reason: str | None = None
        with _transaction(self._connection, "BEGIN") as reading:
            try:
                loaded = statesnapshot.read(
                    statesnapshot.snapshot_path(self.path),
                    SCHEMA_VERSION,
                    lambda seq: _row(reading, seq),
                )
            except statesnapshot.SnapshotRefused as refused:
                loaded = None
                reason = str(refused)
        if loaded is None:
            self._state, self._last_seq = _replay(self._connection, self._times)
            return StartReport("ignored", 0, reason, self._last_seq)
        self._times.restore(loaded.times)
        self._state, self._last_seq = _replay(
            self._connection, self._times, loaded.state, loaded.seq
        )
        self.restored = Restored(
            loaded.seq, loaded.first_row, loaded.nth_row, loaded.digest
        )
        return StartReport(
            "used",
            loaded.seq,
            None,
            self._last_seq - loaded.seq,
            verified=VERIFY_PENDING,
        )

    @property
    def restore_failed(self) -> bool:
        """Whether the state this process restored was not confirmed by a full
        replay, so no line may start a turn until a restart."""
        return self.start.verified == VERIFY_FAILED

    @property
    def restore_unconfirmed(self) -> bool:
        """Whether the state this process restored awaits its check or failed it, so
        that no line may start a turn. **Re-review of 2cede6e, required by the
        operator.** A turn started while the check runs would append events checked
        only against the restored state, and could still be running when the check
        fails."""
        return self.start.verified in (VERIFY_PENDING, VERIFY_FAILED)

    def restore_checked(
        self, mismatch: tuple[RestoreMismatch, str | None] | None
    ) -> None:
        """Record the end of the check of the restored state. **Review of 49236ad,
        item 1.** A pass lets snapshots be written again. A mismatch deletes the
        snapshot, so the next start replays the whole log, and writes none for the
        rest of this process, whose state is not trusted. A snapshot that cannot be
        deleted is recorded in ``write_failure``, and the next start's own check
        then finds it again."""
        if self.start.verified != VERIFY_PENDING:
            raise ValueError("no check of a restored state is pending")
        self.restored = None
        if mismatch is None:
            self.start.verified = VERIFY_PASSED
            return
        self.start.verified = VERIFY_FAILED
        self.start.mismatch, self.start.mismatch_class = mismatch
        self._snapshots = False
        try:
            statesnapshot.snapshot_path(self.path).unlink(missing_ok=True)
        except OSError as error:
            self.start.write_failure = (
                f"the snapshot could not be deleted: {type(error).__name__}"
            )

    def write_snapshot(self) -> None:
        """Write a snapshot of the state at the newest event. A failure is recorded
        in ``start.write_failure`` and never raised, since a snapshot is a cache.
        **Review of 49236ad, item 1.** None is written while a restored state awaits
        its check, or after it failed, since the state written would be the one not
        yet confirmed. A stop before the check ends leaves the earlier snapshot, which
        the next start checks again."""
        if self._last_seq < 1 or self.start.verified in (
            VERIFY_PENDING,
            VERIFY_FAILED,
        ):
            return
        try:
            with _transaction(self._connection, "BEGIN") as reading:
                first = _row(reading, 1)
                nth = _row(reading, self._last_seq)
            if first is None or nth is None:
                raise LogError("the log has no row to digest")
            statesnapshot.write(
                statesnapshot.snapshot_path(self.path),
                schema_version=SCHEMA_VERSION,
                seq=self._last_seq,
                first_row=statesnapshot.row_digest(*first),
                nth_row=statesnapshot.row_digest(*nth),
                state=self._state,
                times=self._times.maps(),
            )
        except (OSError, TypeError, ValueError, LogError, sqlite3.Error) as error:
            self.start.write_failure = f"{type(error).__name__}: {error}"
            return
        self.start.snapshot_seq = self._last_seq
        self.start.write_failure = None

    @property
    def state(self) -> State:
        """A snapshot of the current state. Changing it does not change the log."""
        return self._state.copy()

    def size_bytes(self) -> int | None:
        """The bytes the log takes on disk, its database file and any SQLite write
        ahead log or rollback journal beside it, or ``None`` when a file cannot be
        read. Row 14 of the T3 Code review. Nothing compacts the log yet."""
        total = 0
        for suffix in ("", "-wal", "-journal"):
            try:
                total += self.path.with_name(self.path.name + suffix).stat().st_size
            except FileNotFoundError:
                continue
            except OSError:
                return None
        return total

    def line(self, line_id: str) -> Line:
        """The record of ``line_id``, read without the copy ``state`` makes, which
        is safe since a record is frozen. Raises ``KeyError`` for a line the log does
        not hold."""
        return self._state.lines[line_id]

    def line_mail(self, line_id: str) -> LineMail:
        """What ``line_id``'s mail says of it, read without the copy ``state`` makes,
        at a cost that does not grow with the messages the log holds. **Task of
        2026-11-01.**"""
        return self._state.line_mail(line_id)

    @property
    def times(self) -> "RecordedTimes":
        """When the events this log holds were recorded, as far as views need it.
        The model never reads it."""
        return self._times

    @property
    def last_operator_input(self) -> str | None:
        """Bounded metadata read without copying the complete project state."""
        return self._state.last_operator_input

    def message_delivery(self, message_id: str) -> bool | None:
        """One bounded mail lookup without copying the complete project state."""
        message = self._state.messages.get(message_id)
        return None if message is None else message.delivered

    @property
    def last_seq(self) -> int:
        """The sequence number of the newest event, or 0 for an empty log."""
        return self._last_seq

    def _secret_values(self) -> tuple[str, ...]:
        """The literal secret values to mask. Raises ``credentials.SecretsUnavailable``
        when the source raises, so that the event is refused and not stored masked by
        pattern alone, which would leave a literal value in the log with no sign that
        it was missed. **Review of 03ccbf3.** The error's text names the kind of the
        failure and never its message, which could hold a value."""
        if self.secrets is None:
            return ()
        try:
            return tuple(self.secrets())
        except Exception as error:  # noqa: BLE001
            raise credentials.SecretsUnavailable(
                "the literal secret values could not be read"
                f" ({type(error).__name__}), so this event was not stored. Try again"
            ) from None

    def scrub_text(self, text: str) -> str:
        """Mask credentials before a caller bounds text for an event.

        Scrubbing only after a cut could retain a prefix of a literal secret.
        A missing credential source fails closed as it does during append.
        """
        return credentials.scrub_text(text, self._secret_values())

    def append(self, event: Event) -> Entry:
        """Check ``event`` against the current state, store it, then apply it. Its
        free text is first masked by ``credentials.scrub_event``, so the stored event
        and the state hold the masked text.

        Raises ``EventRejected`` if the event does not apply, and ``LogConflict`` if
        another writer appended first. In both cases nothing is stored and the state is
        unchanged.
        """
        values = self._secret_values() if credentials.has_text(event) else ()
        event = credentials.scrub_event(event, values)
        self._state.check(event)
        payload = encode(event)
        recorded_at = _timestamp(self._clock)
        expected = self._last_seq + 1
        with _transaction(self._connection, "BEGIN IMMEDIATE") as connection:
            newest = _newest_seq(connection)
            if newest != self._last_seq:
                raise LogConflict(
                    f"the log is at {newest}, but this process read {self._last_seq}"
                )
            cursor = connection.execute(
                "INSERT INTO events (recorded_at, payload) VALUES (?, ?)",
                (recorded_at, payload),
            )
            if cursor.lastrowid != expected:
                raise LogCorrupt(f"the log assigned {cursor.lastrowid}, not {expected}")
        self._state.apply(event)
        if isinstance(event, RoleNoted):
            self._newest_role_entries[event.role_id] = event
        self._last_seq = expected
        entry = Entry(expected, recorded_at, event)
        self._times.note(entry, self._state)
        if (
            self._snapshots
            and expected - self.start.snapshot_seq >= statesnapshot.SNAPSHOT_EVERY
        ):
            # Round 15, item 4. The append is already stored, so a snapshot that
            # fails to write is only recorded.
            self.write_snapshot()
        return entry


@dataclass(slots=True)
class StartReport:
    """How this process rebuilt the state when it opened the log. **Round 15, item
    4.** ``snapshot`` is ``off`` when snapshots were not asked for, ``used`` when the
    state was restored from one, or ``ignored`` with the ``reason`` when one could not
    be trusted, which ``reason`` names, and the whole log was replayed."""

    snapshot: str
    snapshot_seq: int
    """The sequence number of the snapshot used or last written, or 0."""
    reason: str | None
    replayed: int
    """The events applied at the open, after the snapshot when one was used."""
    seconds: float = 0.0
    write_failure: str | None = None
    """Why the latest snapshot this process tried to write was not written."""
    verified: str = VERIFY_NONE
    """Whether a full replay confirmed a restored state, ``none`` when none was
    restored, then ``pending``, ``passed`` or ``failed``. **Review of 49236ad, item
    1.**"""
    mismatch: RestoreMismatch | None = None
    mismatch_class: str | None = None
    """The exception's type for ``check_failed``, an identifier and never its text."""

    def wire(self) -> dict[str, object]:
        """The report as a status gives it. Whole milliseconds, since the client
        protocol carries no floats."""
        return {
            "snapshot": self.snapshot,
            "snapshot_seq": self.snapshot_seq or None,
            "reason": self.reason,
            "replayed": self.replayed,
            "open_milliseconds": round(self.seconds * 1000),
            "write_failure": self.write_failure,
            "verified": self.verified,
            "mismatch": None if self.mismatch is None else self.mismatch.value,
            "mismatch_class": self.mismatch_class,
            "restart_required": self.verified == VERIFY_FAILED,
        }


LINE_CHANGES: Final = (
    LineCreated,
    LineStateChanged,
    LineHeld,
    LineReleased,
    LineHibernated,
    LineAwakened,
)
"""The events that change whether a line is running, idle, held or hibernated, whose
time ``RecordedTimes.line_changed`` keeps."""


class RecordedTimes:
    """The ``recorded_at`` of each line's latest ``LINE_CHANGES`` event and of each
    unread message's first event, kept as the log is replayed and appended to.

    **Task of 2026-10-31.** Lines are shown how long another line has stood as it
    is and how old its oldest unread mail is, and reading the whole log for each
    ``line_status`` would cost a full scan each time. The times are the clock's
    text, never parsed here, and the model never reads them, so replay stays
    deterministic. They follow the clock, which may step backwards, so an age read
    from them can be wrong by as much as the clock was.

    **Task of 2026-11-01, answering review r13.** A message's time is kept only
    while it is in ``State.unread_mail``, the only messages whose age is shown, so
    the map is bounded by the unread mail rather than by every message the log has
    held. Mail enters that index only when it is sent or received, and leaves it
    only when it is read, so these two events keep the map.

    **Round 14 task of 2026-11-01.** The time of each message counted as unanswered
    is kept too, so a line listing its unanswered mail sees how long each has
    waited. A message enters when it is sent or received counted, and leaves when a
    reply, a correction or an acknowledgement takes it out of the count, so the map
    is bounded by the unanswered mail. A reply to a hold question is never counted,
    and the hold questions are only added to, so no later event puts a message back
    in the count. **Porting note.** A port keeps the same three maps beside its
    state."""

    def __init__(self) -> None:
        self.line_changed: dict[str, str] = {}
        """When each line last started or stopped running, was held or released,
        or was hibernated or awakened, or was created."""
        self.message_recorded: dict[str, str] = {}
        """When each unread message to a line was sent or received, by its
        identifier."""
        self.unanswered_recorded: dict[str, str] = {}
        """When each message counted as unanswered was sent or received, by its
        identifier."""

    def maps(self) -> dict[str, dict[str, str]]:
        """The three maps by the names ``dromon.statesnapshot`` keeps them under."""
        return {
            "line_changed": self.line_changed,
            "message_recorded": self.message_recorded,
            "unanswered_recorded": self.unanswered_recorded,
        }

    def restore(self, maps: dict[str, dict[str, str]]) -> None:
        """Take the three maps from a snapshot, in their order."""
        self.line_changed = dict(maps["line_changed"])
        self.message_recorded = dict(maps["message_recorded"])
        self.unanswered_recorded = dict(maps["unanswered_recorded"])

    def unanswered_since(self, message_id: str) -> str | None:
        """When ``message_id`` was sent or received, while it is counted as
        unanswered, or ``None``."""
        return self.unanswered_recorded.get(message_id)

    def note(self, entry: Entry, state: State) -> None:
        """Note ``entry``'s time, with ``state`` as it stands once the entry is
        applied."""
        event = entry.event
        if isinstance(event, LINE_CHANGES):
            self.line_changed[event.line_id] = entry.recorded_at
        elif isinstance(event, MessageSent | MessageReceived):
            recipient = event.recipient
            if isinstance(recipient, LineAddress) and event.message_id in (
                state.unread_mail.get(recipient.line_id, {})
            ):
                self.message_recorded.setdefault(event.message_id, entry.recorded_at)
            if counts_unanswered(state, state.messages[event.message_id]):
                self.unanswered_recorded.setdefault(event.message_id, entry.recorded_at)
            if event.reply_to is not None:
                # Round 15, item 2. A reply closes the message it names and can
                # close earlier notes of its thread, which only the state names, so
                # every kept time is read again. Bounded by the unanswered mail, as
                # the map is.
                for message_id in list(self.unanswered_recorded):
                    self._drop_answered(state, message_id)
        elif isinstance(event, MessageRead):
            self.message_recorded.pop(event.message_id, None)
        elif isinstance(event, MessageAcknowledged):
            self._drop_answered(state, event.message_id)

    def _drop_answered(self, state: State, message_id: str) -> None:
        """Forget ``message_id``'s time once it is no longer counted."""
        message = state.messages.get(message_id)
        if message is None or not counts_unanswered(state, message):
            self.unanswered_recorded.pop(message_id, None)


def replay(path: Path) -> State:
    """Rebuild the state from the log at ``path``, opened read-only."""
    connection = _connect_read_only(path)
    try:
        state, _ = _replay(connection)
        return state
    finally:
        connection.close()


def replay_through(path: Path, seq: int) -> tuple[State, dict[str, dict[str, str]]]:
    """The state and the recorded times of the log at ``path`` after its first
    ``seq`` events, read only, as ``dromond --check`` compares them with a snapshot
    taken at ``seq``. Raises ``LogCorrupt`` when the log holds fewer."""
    connection = _connect_read_only(path)
    times = RecordedTimes()
    try:
        state, last = _replay(connection, times, through=seq)
    finally:
        connection.close()
    if last != seq:
        raise LogCorrupt(f"the log holds {last} events, fewer than {seq}")
    return state, times.maps()


class _PastCopy(Exception):
    """A snapshot names a row past the copy's bound, so the copy cannot judge it."""

    def __init__(self, seq: int) -> None:
        super().__init__(seq)
        self.seq = seq


def check_snapshot(
    snapshot_file: Path, log_copy: Path, through: int | None = None
) -> tuple[bool, str]:
    """Whether the snapshot at ``snapshot_file`` agrees with a full replay of the log
    copy at ``log_copy``, with a sentence saying so. **Round 15, item 4.** The copy
    is replayed from its first event up to the snapshot's ``seq`` and its state and
    recorded times are encoded and compared with the snapshot's, byte for byte. A
    difference means the code applies events differently from the code that wrote
    the snapshot without raising ``STATE_VERSION``, and fails the check. No snapshot,
    or one a start would ignore, passes with its reason, since a start would then
    replay the whole log, which is always correct.

    **Round 16, item 2.** ``through`` is the last event copied from the live log,
    as ``snapshot`` returns it. The check appends its own events to the copy after
    that bound, so a row past it is the check's and not the live log's, and a
    snapshot naming one is neither read against it nor compared, and passes with
    that reason. Without the bound, a snapshot the daemon wrote during the copy was
    checked against the check's own rows. Inference from reading the code, not
    observed, is that such a snapshot was then refused and passed without any
    comparison, and that it could fail only where the check's row at its ``seq``
    had the same time and payload as the live row. The caller holds a snapshot read
    before the copy began, with ``hold_snapshot``, so a snapshot within the bound is
    compared. Each answer names the snapshot's event and the bound."""
    bound = "" if through is None else f", and the copy of the log ends at {through}"

    def row(seq: int) -> tuple[str, str] | None:
        if through is not None and seq > through:
            raise _PastCopy(seq)
        return _row(reading, seq)

    connection = _connect_read_only(log_copy)
    try:
        with _transaction(connection, "BEGIN") as reading:
            try:
                loaded = statesnapshot.read(snapshot_file, SCHEMA_VERSION, row)
            except statesnapshot.SnapshotRefused as refused:
                return (
                    True,
                    f"the snapshot is not used, so nothing is compared: {refused}",
                )
            except _PastCopy as past:
                return True, (
                    f"the snapshot is at event {past.seq}, past the copy of the log,"
                    f" which ends at event {through}, so nothing is compared"
                )
    finally:
        connection.close()
    state, times = replay_through(log_copy, loaded.seq)
    replayed = statesnapshot.canonical(statesnapshot.encode_state(state, times))
    stored = statesnapshot.canonical(
        statesnapshot.encode_state(loaded.state, loaded.times)
    )
    if replayed != stored:
        return False, (
            f"the snapshot at event {loaded.seq} differs from a full replay of the"
            f" log{bound}, so this code applies events differently from the code that"
            " wrote it without a new state version"
        )
    return True, (
        f"the snapshot at event {loaded.seq} agrees with a full replay{bound}"
    )


def hold_snapshot(snapshot_file: Path, held: Path) -> str | None:
    """Copy the snapshot at ``snapshot_file`` to ``held``, which must not exist and
    is created owner only, and give ``None``, or give why it is not used and copy
    nothing. **Round 16, item 2.** ``dromond --check`` holds the snapshot before it
    copies the log, so the snapshot it compares lies within the copy, since the
    daemon writes a snapshot only after the event it names is committed. The file
    is read under the rules a start reads it by, so a snapshot a start would refuse
    for its kind, its owner or its size is refused here in the same words.
    Blocking."""
    try:
        raw = statesnapshot.read_bytes(snapshot_file)
    except statesnapshot.SnapshotRefused as refused:
        return f"the snapshot is not used, so nothing is compared: {refused}"
    try:
        descriptor = os.open(
            held, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600
        )
    except OSError as error:
        raise LogError(f"cannot create a copy of the snapshot at {held}") from error
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(raw)
    return None


def snapshot_since_held(snapshot_file: Path, held: Path) -> str:
    """A sentence saying whether the snapshot at ``snapshot_file`` is still the one
    ``hold_snapshot`` copied to ``held``, read as a start reads it. Blocking.

    **Round 16 review, finding 2.** ``dromond --check`` compares only the held
    snapshot, and the live daemon may write a later one before it stops, which is
    the one a successor restores. That one names an event past the copy, so the
    check cannot replay to it, and copying the log again would race the daemon the
    same way. **Decided by core, for review.** The check therefore reads the live
    snapshot again as it ends and says whether it is the one compared. A later one
    does not fail the check, since a busy daemon writes one in most checks. The
    successor compares a snapshot it restores with a full replay of the log as it
    starts, and holds every line when they differ, so a later snapshot is still
    checked, though after the stop rather than before it."""
    try:
        now: bytes | None = statesnapshot.read_bytes(snapshot_file)
    except statesnapshot.SnapshotRefused:
        now = None
    try:
        before: bytes | None = held.read_bytes()
    except FileNotFoundError:
        before = None
    if now == before:
        if now is None:
            return (
                "there is still no snapshot a start would use, so a successor"
                " replays the whole log"
            )
        return "the live snapshot is the one this check held as it began"
    if now is None:
        return (
            "the live snapshot changed after this check held one, and a start would"
            " not use it now, so a successor replays the whole log"
        )
    return (
        "the daemon wrote a snapshot after the one this check held, which this check"
        " did not compare, and a successor that restores it compares it with a full"
        " replay of the log as it starts and holds every line if they differ"
    )


def verify_restored(
    log_path: Path, copy_path: Path, restored: Restored
) -> tuple[RestoreMismatch, str | None] | None:
    """Whether a full replay of the log at ``log_path`` through ``restored.seq``
    gives the state and times the restored snapshot held, ``None`` when it does, or
    the mismatch. **Review of 49236ad, item 1, required by the operator.** A start
    that restored from a snapshot runs this off the event loop, so a snapshot whose
    digests are valid but whose state is not the replay is caught, which before only
    ``dromond --check`` did.

    The log is first copied to ``copy_path``, which must not exist, in the bounded
    ranges ``snapshot`` uses, so the replay holds no lock on the live log and the
    daemon's commits wait at most for one range. The copy's events through ``seq``
    are replayed, and the digest ``statesnapshot.body_digest`` gives for their state
    and times is compared with the digest the restored file named, which ``read``
    verified. A file whose state decodes to the replay but was not written in the
    canonical form this code writes also differs, which fails closed. Blocking.

    **Trust.** The snapshot sits beside the log, on the same protected boundary,
    since ``protected_dirs`` holds the state directory. Whoever can forge the
    snapshot can also alter the log, so this check detects corruption, a forgotten
    ``STATE_VERSION`` and a file changed by a process that could write it but not
    the log, and never a determined owner of the files."""
    try:
        snapshot(log_path, copy_path)
        state, times = replay_through(copy_path, restored.seq)
        replayed = statesnapshot.body_digest(
            schema_version=SCHEMA_VERSION,
            seq=restored.seq,
            first_row=restored.first_row,
            nth_row=restored.nth_row,
            state=state,
            times=times,
        )
    except LogCorrupt:
        return RestoreMismatch.LOG_CORRUPT, None
    except Exception as error:  # noqa: BLE001, any failure leaves the state unconfirmed
        return RestoreMismatch.CHECK_FAILED, _error_class(error)
    if replayed != restored.digest:
        return RestoreMismatch.STATE_DIFFERS, None
    return None


def _error_class(error: BaseException) -> str | None:
    """``error``'s type name when it is a bounded identifier, or ``None``."""
    name = type(error).__name__
    try:
        check_failure_class(name)
    except ValueError:
        return None
    return name


def read_entries(path: Path) -> list[Entry]:
    """Return every entry of the log at ``path`` in order, opened read-only.

    Each entry is decoded but not applied. The whole log is loaded into memory, and a
    paged reader is technical debt for when logs grow large.
    """
    connection = _connect_read_only(path)
    try:
        with _transaction(connection, "BEGIN") as reading:
            return list(_entries(reading))
    finally:
        connection.close()


SNAPSHOT_ROWS: Final = 2000
"""The most events a snapshot reads in one range. A range holds the live log's read
lock while it is read, which keeps the daemon's next commit waiting, so ranges are
kept small, by this count and by ``SNAPSHOT_BYTES``."""

SNAPSHOT_BYTES: Final = 1024 * 1024
"""About the most bytes a snapshot reads in one range. A message body may be up to
1 MiB, so 2,000 such events would be 2 GiB, and the count alone would not bound the
lock. A range stops at the first event that brings it to this size, so it reads at
most this much plus one event, which is at most a little over 2 MiB, and always at
least one event, whatever its size."""

SNAPSHOT_PAUSE_SECONDS: Final = 0.001
"""The pause after each range, with no lock held, in which a waiting commit of the
daemon goes through."""


def snapshot(
    source: Path,
    destination: Path,
    *,
    rows: int = SNAPSHOT_ROWS,
    max_bytes: int = SNAPSHOT_BYTES,
    pause_seconds: float = SNAPSHOT_PAUSE_SECONDS,
) -> int:
    """Copy the log at ``source`` to ``destination`` as it stood when the copy
    began, and give the sequence number of the last event copied, never writing
    ``source``, so a check can open the copy and append to it
    while a daemon still writes the original. ``destination`` must not exist, and is
    created owner only, since the log holds message bodies and answers.

    **Decided by the operator on 2026-10-31, after audit's re-review of P1.** The
    log keeps SQLite's rollback journal, in which a reader's lock keeps a writer's
    commit waiting, and SQLite's online backup starts again from the first page
    whenever the source is written between its steps, so on a busy, large log it
    would never finish. The copy is therefore made from the schema and the rows. The
    schema's statements and ``user_version`` are copied exactly. The newest sequence
    number is read once, and the events up to it are copied in ranges by sequence
    number, each at most ``rows`` events and about ``max_bytes`` bytes, read through
    one cursor that is closed before the range is written, with a pause of
    ``pause_seconds`` and no lock after it. The table is append only, its triggers
    refuse an update or a delete, so a range once read never changes, and an event
    appended during the copy lies above the bound and is left out. The copy
    therefore finishes in at most as many ranges as there are events below the
    bound, and the daemon's commits wait at most for one range to be read, a little
    over 2 MiB at the defaults. A snapshot can still delay a daemon's write by that
    much.

    **The source is attached read-only**, with ``mode=ro``. A transaction the copy
    begins with ``BEGIN IMMEDIATE`` would otherwise take the write lock of every
    attached database, the live log's included, and keep the daemon's commits
    waiting for the whole copy. A test pins this.

    A ``source`` that does not exist, or holds no schema yet, leaves the copy empty,
    and opening ``destination`` then creates an empty log, as a first start would.
    The schema version is not checked here, so the code that opens the copy refuses
    an unknown one in its own words. Any table other than ``events``, which no
    version holds yet, is copied whole in one statement. The schema's statements are
    the log's own, from an owner-only file the daemon wrote, and are trusted as the
    log is. Raises ``LogError`` when the source cannot be read or the copy cannot be
    written.

    Porting note. The copy is plain SQL over an attached database, which a port
    that keeps SQLite keeps. A port with another store copies the events below a
    sequence bound read once, as here."""
    if rows < 1 or max_bytes < 1:
        raise ValueError("a snapshot copies at least one row at a time")
    if not source.exists():
        return 0
    try:
        descriptor = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except OSError as error:
        raise LogError(f"cannot create a copy of the log at {destination}") from error
    os.close(descriptor)
    try:
        copying = sqlite3.connect(
            destination.resolve().as_uri(), uri=True, isolation_level=None
        )
        try:
            copying.execute(
                "ATTACH DATABASE ? AS source", (f"{source.resolve().as_uri()}?mode=ro",)
            )
            tables = _copy_schema(copying)
            bound = (
                _copy_events(copying, rows, max_bytes, pause_seconds)
                if "events" in tables
                else 0
            )
            for table in sorted(tables - {"events"}):
                # The name is the log's own, from its schema, quoted as an
                # identifier, which SQL cannot take as a parameter.
                name = table.replace('"', '""')
                copying.execute(
                    f'INSERT INTO main."{name}" SELECT * FROM source."{name}"'  # noqa: S608
                )
            copying.execute("DETACH DATABASE source")
        finally:
            copying.close()
    except sqlite3.Error as error:
        raise LogError(f"cannot copy the event log at {source}: {error}") from error
    return bound


def _copy_schema(copying: sqlite3.Connection) -> set[str]:
    """Create the attached source's schema in the copy, statement for statement,
    with its ``user_version``, and give the names of its tables. SQLite's own
    objects, such as ``sqlite_sequence``, are made by SQLite itself."""
    found: list[tuple[str, str, str]] = copying.execute(
        "SELECT type, name, sql FROM source.sqlite_schema"
        " WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\'"
        " ORDER BY rowid"
    ).fetchall()
    version: int = copying.execute("PRAGMA source.user_version").fetchone()[0]
    with _transaction(copying, "BEGIN IMMEDIATE") as creating:
        for _, _, statement in found:
            creating.execute(statement)
        creating.execute(f"PRAGMA main.user_version = {int(version)}")
    return {name for kind, name, _ in found if kind == "table"}


def _copy_events(
    copying: sqlite3.Connection, rows: int, max_bytes: int, pause_seconds: float
) -> int:
    """Copy the events up to the newest sequence number when the copy begins, and
    give that number, in
    ranges of at most ``rows`` events and about ``max_bytes`` bytes. Each range is
    read through one cursor, which holds the live log's read lock, and the cursor is
    closed once the range is read, before anything is written, so the lock is held
    only while a range is read. A range always takes one event, however large, so
    every range copies at least one and the loop, bounded by the count of events,
    ends. A copy that stops short of the bound is refused."""
    bound: int = copying.execute(
        "SELECT coalesce(max(seq), 0) FROM source.events"
    ).fetchone()[0]
    copied = 0
    for _ in range(bound):
        if copied >= bound:
            break
        reading = copying.execute(
            "SELECT seq, * FROM source.events WHERE seq > ? AND seq <= ?"
            " ORDER BY seq LIMIT ?",
            (copied, bound, rows),
        )
        batch: list[tuple[object, ...]] = []
        last = copied
        size = 0
        try:
            for row in reading:
                found = tuple(cast(tuple[object, ...], row))
                if not isinstance(found[0], int) or found[0] <= last:
                    raise LogError("the log's events are not in sequence order")
                last = found[0]
                batch.append(found[1:])
                size += _row_bytes(found[1:])
                if size >= max_bytes:
                    break
        finally:
            reading.close()
        if not batch:
            break
        marks = ", ".join("?" * len(batch[0]))
        with _transaction(copying, "BEGIN IMMEDIATE") as writing:
            writing.executemany(f"INSERT INTO main.events VALUES ({marks})", batch)  # noqa: S608
        copied = last
        time.sleep(pause_seconds)
    if copied != bound:
        raise LogError(f"the copy of the log stopped at event {copied} of {bound}")
    return bound


def _row_bytes(row: tuple[object, ...]) -> int:
    """About how many bytes ``row`` takes, as UTF-8 for text."""
    total = 0
    for value in row:
        if isinstance(value, str):
            total += len(value.encode("utf-8", "surrogatepass"))
        elif isinstance(value, bytes):
            total += len(value)
        else:
            total += 8
    return total


def _create_private(path: Path) -> None:
    """Create ``path`` as an empty owner-only file unless it already exists."""
    try:
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return
    os.close(descriptor)


def _connect_read_only(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise LogError(f"no event log at {path}")
    uri = f"{path.resolve().as_uri()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True, isolation_level=None)
    try:
        version = _user_version(connection)
        if version != SCHEMA_VERSION:
            raise LogError(f"unsupported schema version {version}")
    except BaseException:
        connection.close()
        raise
    return connection


class _transaction:
    """Begin a transaction, commit it on success and roll it back on any exception.

    The connection is in autocommit mode, so every transaction boundary is explicit here
    rather than implied by the driver.
    """

    def __init__(self, connection: sqlite3.Connection, begin: str) -> None:
        self._connection = connection
        self._begin = begin

    def __enter__(self) -> sqlite3.Connection:
        self._connection.execute(self._begin)
        return self._connection

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._connection.execute("ROLLBACK" if kind is not None else "COMMIT")


def _timestamp(clock: Clock) -> str:
    # The clock is trusted code, so its type is left to the type checker. An empty
    # string is still refused, since it would make the metadata meaningless.
    recorded_at = clock()
    if not recorded_at:
        raise LogError(f"the clock returned {recorded_at!r}, not a timestamp")
    return recorded_at


def _user_version(connection: sqlite3.Connection) -> int:
    version: int = connection.execute("PRAGMA user_version").fetchone()[0]
    return version


def _newest_seq(connection: sqlite3.Connection) -> int:
    query = "SELECT coalesce(max(seq), 0) FROM events"
    newest: int = connection.execute(query).fetchone()[0]
    return newest


def _initialize(connection: sqlite3.Connection) -> None:
    with _transaction(connection, "BEGIN IMMEDIATE") as creating:
        version = _user_version(creating)
        if version == SCHEMA_VERSION:
            return
        if version != 0:
            raise LogError(f"unsupported schema version {version}")
        objects: int = creating.execute(
            "SELECT count(*) FROM sqlite_schema"
        ).fetchone()[0]
        if objects != 0:
            raise LogError("the file is a database, but not a Dromon event log")
        for statement in _SCHEMA:
            creating.execute(statement)


def _row(connection: sqlite3.Connection, seq: int) -> tuple[str, str] | None:
    """The ``recorded_at`` and ``payload`` of row ``seq``, or ``None`` past the end."""
    found = connection.execute(
        "SELECT recorded_at, payload FROM events WHERE seq = ?", (seq,)
    ).fetchone()
    if found is None:
        return None
    recorded_at, payload = cast(tuple[object, object], found)
    if not isinstance(recorded_at, str) or not isinstance(payload, str):
        raise LogCorrupt(f"row {seq} is not text")
    return recorded_at, payload


def _entries(
    connection: sqlite3.Connection, after: int = 0, through: int | None = None
) -> Iterator[Entry]:
    """Yield each stored entry after ``after``, up to ``through`` when given, in
    order, checking that the sequence has no gaps."""
    rows = connection.execute(
        "SELECT seq, recorded_at, payload FROM events WHERE seq > ? AND seq <= ?"
        " ORDER BY seq",
        (after, (1 << 62) if through is None else through),
    )
    expected = after + 1
    for seq, recorded_at, payload in rows:
        if seq != expected:
            raise LogCorrupt(f"the log skips from {expected - 1} to {seq}")
        try:
            event = decode(payload)
        except DecodeError as error:
            raise LogCorrupt(f"event {seq} does not decode: {error}") from error
        yield Entry(seq, recorded_at, event)
        expected += 1


def _replay(
    connection: sqlite3.Connection,
    times: RecordedTimes | None = None,
    start: State | None = None,
    after: int = 0,
    through: int | None = None,
) -> tuple[State, int]:
    """Apply every stored event after ``after`` to ``start``, or to an empty state,
    inside one read transaction, up to ``through`` when given, and note their times
    in ``times`` when it is given."""
    state = State() if start is None else start
    last_seq = after
    with _transaction(connection, "BEGIN") as reading:
        for entry in _entries(reading, after, through):
            try:
                state.apply(entry.event)
            except EventRejected as error:
                raise LogCorrupt(
                    f"event {entry.seq} does not apply: {error}"
                ) from error
            if times is not None:
                times.note(entry, state)
            last_seq = entry.seq
    return state, last_seq
