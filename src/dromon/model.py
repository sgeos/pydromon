"""The Dromon data model, as events and the state they build.

Every change to the daemon's durable state is one event. State is never written
directly. It is rebuilt by applying events in order, so the event list is the
specification of the data model. ``docs/protocol/EVENT_LOG.md`` is normative and this
module follows it.

Parties. Session lines, operators and external agents are all addresses. An operator
question is a message from a line to an operator, and the answer is the operator's
reply, so questions travel by the same path as every other message. There may be any
number of operators, each addressed separately. An external agent is a harness outside
the daemon, such as another Claude Code session, registered with an access level and a
token hash, and its messages are untrusted data like a line's.

Trust. The model checks that each event is well formed and applicable to the current
state. It does not authenticate anyone. Attribution, such as which operator sent a
reply, is the daemon's responsibility before it appends an event.

Porting note. Events are frozen plain records, the state is maps of frozen records, and
each event has one explicit check, so each maps onto a Rust enum and a ``match``.
"""

import re
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Final, assert_never, cast

ID_PATTERN: Final = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
"""Identifiers. ASCII only, so every port compares them bytewise."""

MODEL_PATTERN: Final = re.compile(
    r"[a-z0-9][a-z0-9._-]{0,63}(:[a-z0-9][a-z0-9._/-]{0,127})?"
)
"""The model a line runs, the ``engine`` field of ``line_created`` and ``line_rebound``.
It is an identifier, or an engine-qualified name as ``dromon.driver.ENGINE_OF`` gives
it, an identifier, one colon and the harness's own identifier, which may also hold
``/``, as Pi's ``openai/gpt-6-luna`` does.

The colon and the slash are needed so that a line can be created on Pi, Cursor Agent or
Antigravity at all, which the identifier pattern refused until 2026-10-31. Nothing else
changes. The name stays ASCII and lowercase, so every port still compares it bytewise,
it holds at most one colon, so the engine is the text before it, and it never begins
with ``@``, ``&`` or ``!``, so it never reads as an address.

**Assumption.** No harness identifier in the packaged catalogue holds an uppercase
letter or a character outside this set. A model that did would need this pattern
widened, which is a change to the log's grammar."""

OPERATOR_PREFIX: Final = "@"
"""Marks an operator address. It never appears in an identifier, so a line address and
an operator address cannot be confused even when their identifiers are equal."""

AGENT_PREFIX: Final = "&"
"""Marks an external agent's address, distinct from both other kinds."""

TOKEN_HASH: Final = re.compile(r"[0-9a-f]{64}")
"""A SHA-256 digest in lowercase hexadecimal, the only form a token is stored in."""

MAX_TEXT_BYTES: Final = 1024 * 1024
"""Upper bound on the UTF-8 size of a message body."""

MAX_LEASE_NOTE_BYTES: Final = 500
"""Upper bound on the UTF-8 size of the note a lease is acquired with."""

MAX_CLOSE_REASON_BYTES: Final = 500
"""Upper bound on the UTF-8 size of the reason an acknowledgement records, which is a
short account and never a reply."""

MAX_OPEN_ISSUES_PER_LINE: Final = 5
"""At most five unclosed issues from one line may burden an operator."""

ISSUE_RATE_WINDOW_MESSAGES: Final = 20
MAX_ISSUES_PER_LINE_IN_WINDOW: Final = 3
"""At most three issues in a line's last twenty sent messages, including the new one.
This replay-deterministic rate limit does not depend on wall-clock time, so it slows a
line by messages, not by time. ``MAX_OPEN_ISSUES_PER_LINE`` is the bound that holds,
since only an operator frees an open slot."""

MAX_CONFIG_BYTES: Final = 256 * 1024
"""Upper bound on the UTF-8 size of a line's stored tool configuration."""

MAX_SESSION_BYTES: Final = 256
"""Upper bound on an engine's session identifier."""

MAX_CHOICES: Final = 16
MAX_CHOICE_BYTES: Final = 1024

MAX_WAKE_NOTE_BYTES: Final = 2000
"""Upper bound on the UTF-8 size of a scheduled wake's note."""

DUE_FORMAT: Final = "%Y-%m-%dT%H:%M:%SZ"
"""A scheduled wake's due time, Coordinated Universal Time to the second, such as
``2026-10-26T09:30:00Z``. One fixed form, so every port compares it the same way."""

WITHHELD_WAKE_NOTE: Final = (
    "Your scheduled wake fell due. Its note was withheld, because it contains a term"
    " from the project's disclosure list."
)
"""The body a scheduled wake fires with in place of a note that the project's
disclosure list, read again since the wake was scheduled, now covers. Fixed, so it
never reveals the term."""

DUE_PATTERN: Final = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z"
)

INSTANT_ECHO_CHARACTERS: Final = 40
"""The most characters of a malformed time that its error repeats, twice the length of
the form, so a near miss is shown whole and a long value is cut."""


class InvalidField(ValueError):
    """A record field is outside the data model, such as a malformed identifier."""


class EventRejected(ValueError):
    """A well-formed event does not apply to the current state."""


def check_id(name: str, value: object) -> None:
    """Raise ``InvalidField`` unless ``value`` is a valid identifier."""
    if not isinstance(value, str) or ID_PATTERN.fullmatch(value) is None:
        raise InvalidField(f"{name} is not a valid identifier: {value!r}")


def check_model(name: str, value: object) -> None:
    """Raise ``InvalidField`` unless ``value`` is a valid model name."""
    if not isinstance(value, str) or MODEL_PATTERN.fullmatch(value) is None:
        raise InvalidField(f"{name} is not a valid model name: {value!r}")


def check_optional_id(name: str, value: object) -> None:
    """Raise ``InvalidField`` unless ``value`` is ``None`` or a valid identifier."""
    if value is not None:
        check_id(name, value)


def check_text(name: str, value: object, limit: int = MAX_TEXT_BYTES) -> None:
    """Raise ``InvalidField`` unless ``value`` is encodable text within ``limit`` bytes.

    Lone surrogates are rejected because they have no UTF-8 encoding, and a port reading
    the log as UTF-8 could not represent them.
    """
    if not isinstance(value, str):
        raise InvalidField(f"{name} is not text: {value!r}")
    try:
        size = len(value.encode("utf-8"))
    except UnicodeEncodeError as error:
        raise InvalidField(f"{name} is not valid Unicode text") from error
    if size > limit:
        raise InvalidField(f"{name} is {size} bytes, over the limit of {limit}")


def parse_due(value: str) -> datetime:
    """The instant a due time names, or ``InvalidField`` unless it is a valid time in
    exactly the ``DUE_FORMAT`` form."""
    if DUE_PATTERN.fullmatch(value) is None:
        raise InvalidField(
            f"due is not a time of the form YYYY-MM-DDTHH:MM:SSZ: {value!r}"
        )
    try:
        return datetime.strptime(value, DUE_FORMAT).replace(tzinfo=UTC)
    except ValueError as error:
        raise InvalidField(f"due is not a valid time: {value!r}") from error


def format_due(instant: datetime) -> str:
    """``instant``, which must be aware, as a due time."""
    if instant.tzinfo is None:
        raise InvalidField("a due time needs an aware instant")
    return instant.astimezone(UTC).strftime(DUE_FORMAT)


def check_member(name: str, value: object, kind: type[StrEnum]) -> None:
    """Raise ``InvalidField`` unless ``value`` is a member of ``kind``."""
    if not isinstance(value, kind):
        raise InvalidField(f"{name} is not a {kind.__name__}: {value!r}")


def check_choices(value: object) -> None:
    """Raise ``InvalidField`` unless ``value`` holds distinct, bounded choices."""
    if not isinstance(value, tuple):
        raise InvalidField(f"choices is not a tuple: {value!r}")
    choices: tuple[object, ...] = value  # pyright: ignore[reportUnknownVariableType]
    if len(choices) > MAX_CHOICES:
        raise InvalidField(f"choices has more than {MAX_CHOICES} entries")
    for choice in choices:
        check_text("choice", choice, MAX_CHOICE_BYTES)
    if len(set(choices)) != len(choices):
        raise InvalidField("choices repeat an entry")


# Addresses.


@dataclass(frozen=True, slots=True)
class LineAddress:
    line_id: str

    def __post_init__(self) -> None:
        check_id("line_id", self.line_id)

    def __str__(self) -> str:
        return self.line_id


@dataclass(frozen=True, slots=True)
class OperatorAddress:
    operator_id: str

    def __post_init__(self) -> None:
        check_id("operator_id", self.operator_id)

    def __str__(self) -> str:
        return OPERATOR_PREFIX + self.operator_id


@dataclass(frozen=True, slots=True)
class AgentAddress:
    agent_id: str

    def __post_init__(self) -> None:
        check_id("agent_id", self.agent_id)

    def __str__(self) -> str:
        return AGENT_PREFIX + self.agent_id


type LocalAddress = LineAddress | OperatorAddress | AgentAddress
"""A party of this daemon."""

REMOTE_SEPARATOR: Final = ":"
"""Separates a peer's name from the address of one of its parties. It never appears in
an identifier, so a remote address splits at its first colon without ambiguity."""

LONGEST_EXPIRY_HOURS: Final = 24 * 90
"""The longest a peer's ``expire_hours`` may be, and so the longest any Dromon daemon
resends one message to a peer."""
CLOCK_MARGIN_HOURS: Final = 24
"""Allowance for the difference between two daemons' wall clocks."""
RECEIVED_KEY_HOURS: Final = LONGEST_EXPIRY_HOURS + CLOCK_MARGIN_HOURS
"""How long the key of a received message is kept. Decided by the operator on
2026-10-28, keys older than the longest expiry are dropped, so the set is bounded by
the mail one window can bring. A sender stops resending a message once it expires, so
an older key would never see a resend. **Inference.** A sender whose clock runs more
than the margin behind, or a daemon that is not Dromon, could resend past the window,
and that resend would be recorded as a new message."""
MAX_OUTBOX: Final = 1000
"""The most messages that may wait for one peer. A send past it is refused at once."""


@dataclass(frozen=True, slots=True)
class RemoteAddress:
    """A party of a peer, written ``peer:party`` with the party as the peer writes it.

    It begins with the peer's identifier, never with ``@`` or ``&``, so a remote
    operator can never be read as a local one. One level only, since the party is
    always local to the peer, so no address routes through a second peer.
    """

    peer_id: str
    party: LocalAddress

    def __post_init__(self) -> None:
        check_id("peer_id", self.peer_id)
        check_local_address("party", self.party)

    def __str__(self) -> str:
        return f"{self.peer_id}{REMOTE_SEPARATOR}{self.party}"


type Address = LocalAddress | RemoteAddress

HARNESS_TEXT: Final = "!dromon"
"""How the harness's own address is written. An identifier never begins with ``!``, so
no other address reads as it."""


@dataclass(frozen=True, slots=True)
class HarnessAddress:
    """The harness itself, as the sender of the notes it writes on its own account,
    such as a failover or an outage of a peer. Decided by the operator on 2026-10-28,
    since a note recorded as from a line the line did not write misattributes it.

    No party can claim it. ``parse_address`` and ``parse_any_address`` refuse its text,
    so no client, line, agent or peer input can name it, and only the daemon's own code
    and the decoding of its log construct it. It sends notes and never receives mail,
    so nothing replies to it."""

    def __str__(self) -> str:
        return HARNESS_TEXT


HARNESS: Final = HarnessAddress()

type Sender = Address | HarnessAddress
"""Who a message is from. Only the harness sends without being addressable."""


def parse_address(text: str) -> LocalAddress:
    """Return the local address written as ``text``: ``line``, ``@operator`` or
    ``&agent``. A remote address is refused, as text that is not an address, and so is
    the harness's address, which no input may name."""
    if text == HARNESS_TEXT:
        raise InvalidField("the harness's address is reserved to the harness")
    if text.startswith(OPERATOR_PREFIX):
        return OperatorAddress(text.removeprefix(OPERATOR_PREFIX))
    if text.startswith(AGENT_PREFIX):
        return AgentAddress(text.removeprefix(AGENT_PREFIX))
    return LineAddress(text)


def parse_any_address(text: str) -> Address:
    """Return the address written as ``text``, local or ``peer:party``."""
    peer_id, separator, party = text.partition(REMOTE_SEPARATOR)
    if not separator:
        return parse_address(text)
    return RemoteAddress(peer_id, parse_address(party))


def parse_sender(text: str) -> Sender:
    """Return the sender written as ``text``, which may be the harness. Only the
    decoding of the daemon's own log calls it, never the decoding of any input."""
    if text == HARNESS_TEXT:
        return HARNESS
    return parse_any_address(text)


def check_address(name: str, value: object) -> None:
    """Raise ``InvalidField`` unless ``value`` is an address."""
    if not isinstance(
        value, LineAddress | OperatorAddress | AgentAddress | RemoteAddress
    ):
        raise InvalidField(f"{name} is not an address: {value!r}")


def check_sender(name: str, value: object) -> None:
    """Raise ``InvalidField`` unless ``value`` is an address or the harness."""
    if not isinstance(value, HarnessAddress):
        check_address(name, value)


def check_local_address(name: str, value: object) -> None:
    """Raise ``InvalidField`` unless ``value`` is a local address."""
    if not isinstance(value, LineAddress | OperatorAddress | AgentAddress):
        raise InvalidField(f"{name} is not a local address: {value!r}")


def check_operator_address(name: str, value: object) -> None:
    """Raise ``InvalidField`` unless ``value`` is an operator address."""
    if not isinstance(value, OperatorAddress):
        raise InvalidField(f"{name} is not an operator address: {value!r}")


def check_remote_address(name: str, value: object) -> None:
    """Raise ``InvalidField`` unless ``value`` is a remote address."""
    if not isinstance(value, RemoteAddress):
        raise InvalidField(f"{name} is not a remote address: {value!r}")


# Enumerations.


class LineState(StrEnum):
    IDLE = "idle"
    RUNNING = "running"
    STOPPED = "stopped"


LINE_TRANSITIONS: Final[frozenset[tuple[LineState, LineState]]] = frozenset(
    {
        (LineState.IDLE, LineState.RUNNING),
        (LineState.RUNNING, LineState.IDLE),
        (LineState.IDLE, LineState.STOPPED),
        (LineState.RUNNING, LineState.STOPPED),
        (LineState.STOPPED, LineState.IDLE),
    }
)
"""Every permitted change of a line's state. A change to the same state is not one."""


class HoldCause(StrEnum):
    """Why the daemon held a line, in one word another line may read. **Task of
    2026-10-31.** A line's hold question is mail to an operator, and its text may
    carry an engine's error, so other lines are shown this closed word and never the
    text. A hold recorded before the field has no cause."""

    AUTONOMOUS_TURNS = "autonomous_turns"
    COST = "cost"
    DISCLOSURE_CHECKS = "disclosure_checks"
    GIT_SSH_CHANGED = "git_ssh_changed"
    PLAN_LIMIT = "plan_limit"
    INFERRED_LIMIT = "inferred_limit"
    TURN_FAILED = "turn_failed"
    STOPPED = "stopped"


class FailureCause(StrEnum):
    """Why a turn failed, in one fixed word. **Round 15 follow-up of 2026-11-05.** A
    turn that ended as failed had recorded nothing but the fact, so neither the
    operator nor the line could say afterwards what had happened. The word is chosen
    by the daemon from where the turn stood and from the daemon's own type for the
    failure, never from an engine's text, which may carry anything.

    ``NOT_STARTED``, a failure before the engine was given the prompt, as when the
    prompt could not be composed or the engine could not be built. ``REFUSED``, a check
    of the daemon or the driver refused the turn. ``ENGINE_ERROR``, the engine raised
    during the turn. ``ENGINE_CLOSED``, the engine's process or connection ended before
    the turn's result. ``ENGINE_REPORTED``, the engine reported the turn as ended
    without success. ``LIMIT``, the engine reported a turn, token or budget limit of
    its own. ``INTERRUPTED``, the engine reported or raised an interruption the driver
    did not ask for, or a failure came while an operator stopped the turn.
    ``UNKNOWN``, none of these, as a failure in the daemon after the engine returned.
    A plan limit holds the line rather than failing it, so it has no word here."""

    NOT_STARTED = "not_started"
    REFUSED = "refused"
    ENGINE_ERROR = "engine_error"
    ENGINE_CLOSED = "engine_closed"
    ENGINE_REPORTED = "engine_reported"
    LIMIT = "limit"
    INTERRUPTED = "interrupted"
    UNKNOWN = "unknown"


FAILURE_CLASS_PATTERN: Final = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")
"""A failure's class, the daemon's own exception type or a result subtype from the
fixed table in ``dromon.scheduler``, at most 64 characters. Neither carries an
engine's free text."""


def check_failure_class(value: object) -> None:
    """Refuse a failure class that is not a short identifier."""
    if not isinstance(value, str) or FAILURE_CLASS_PATTERN.fullmatch(value) is None:
        raise InvalidField(
            "failure_class must be a letter and at most 63 more letters, digits or"
            " underscores"
        )


class MessageKind(StrEnum):
    NOTE = "note"
    QUESTION = "question"
    ISSUE = "issue"
    """A harness or operator-experience issue a line raises with an operator unasked.
    It asks no answer, and it is open until the operator replies to it or
    acknowledges it. ``docs/protocol/LINE_CONFIG.md`` records why it is a kind of
    mail rather than a tracker. **Rollback hazard.** A daemon older than this kind
    refuses a log that holds one, since its codec knows only notes and questions."""


class ReturnCode(StrEnum):
    """Why mail between daemons was refused or returned. Fixed, so a peer cannot put
    its own text into a sender's prompt by refusing."""

    UNKNOWN_PEER = "unknown_peer"
    REFUSED = "refused"
    TOO_LARGE = "too_large"
    UNKNOWN_REPLY = "unknown_reply"
    DISCLOSURE = "disclosure"
    EXPIRED = "expired"
    MALFORMED = "malformed"
    CONFLICT = "conflict"
    FULL = "full"


RETURN_MEANINGS: Final[dict[ReturnCode, str]] = {
    ReturnCode.UNKNOWN_PEER: "its peer is no longer declared",
    ReturnCode.REFUSED: (
        "the policy of the peer or of this daemon refuses its sender or recipient,"
        " or the recipient does not exist there"
    ),
    ReturnCode.TOO_LARGE: "its body exceeds the limit for the peer",
    ReturnCode.UNKNOWN_REPLY: "the peer does not know the message it replies to",
    ReturnCode.DISCLOSURE: "it now holds a term of the disclosure list",
    ReturnCode.EXPIRED: "it waited too long and no copy of it reached the peer",
    ReturnCode.MALFORMED: "the peer found an address in it malformed",
    ReturnCode.CONFLICT: "the peer holds a different message under its identifier",
    ReturnCode.FULL: "the recipient has as much mail waiting as the peer allows",
}
"""What each code tells the sender of returned mail, in Dromon's own words."""


def returned_note(message_id: str, recipient: "Address", code: ReturnCode) -> str:
    """The note a line receives when its mail to a peer is returned."""
    return (
        f"Your message {message_id} to {recipient} was returned undelivered with the"
        f" code {code.value}, which means {RETURN_MEANINGS[code]}. It was not sent"
        " again."
    )


def unconfirmed_note(message_id: str, recipient: "Address") -> str:
    """The note a line receives when its mail to a peer expired after a copy of it
    may have reached the peer."""
    return (
        f"Your message {message_id} to {recipient} expired after a copy of it may have"
        " reached the peer, so it may or may not have been delivered. It was not sent"
        " again."
    )


class AgentAccess(StrEnum):
    """What an external agent may do. Each level includes every level before it."""

    NONE = "none"
    OBSERVE = "observe"
    MESSAGE = "message"
    MANAGE = "manage"
    OPERATOR = "operator"

    @property
    def rank(self) -> int:
        return ACCESS_ORDER.index(self)


ACCESS_ORDER: Final = (
    AgentAccess.NONE,
    AgentAccess.OBSERVE,
    AgentAccess.MESSAGE,
    AgentAccess.MANAGE,
    AgentAccess.OPERATOR,
)


class QuestionStatus(StrEnum):
    OPEN = "open"
    ANSWERED = "answered"
    WITHDRAWN = "withdrawn"
    SUPERSEDED = "superseded"


# Events. Each validates its own fields on construction, so an event that exists is
# well formed, whether it was built in code or decoded from the log.


@dataclass(frozen=True, slots=True)
class LineCreated:
    """A new line, with the engine model and the driver strategy it runs on."""

    line_id: str
    engine: str
    strategy: str

    def __post_init__(self) -> None:
        check_id("line_id", self.line_id)
        check_model("engine", self.engine)
        check_id("strategy", self.strategy)


@dataclass(frozen=True, slots=True)
class LineStateChanged:
    line_id: str
    state: LineState

    def __post_init__(self) -> None:
        check_id("line_id", self.line_id)
        check_member("state", self.state, LineState)


MAX_SEALED_VALUES: Final = 4096
"""The most sealed values one ``line_configured`` names."""

MAX_SEALED_STEP_BYTES: Final = 4096
"""The longest step of a sealed value's location, the longest text a line
configuration admits."""

SEALED_PLACES: Final = (
    ("mcp_servers", 4, ("env", "headers")),
    ("settings", 3, ("env",)),
)
"""Where a sealed value may stand. The first step, how many steps, and the table the
step before the last names, so a location reads ``mcp_servers``, a server, ``env`` or
``headers``, and a key, or ``settings``, ``env`` and a key."""


@dataclass(frozen=True, slots=True)
class SealedValue:
    """Where a value of a line's configuration was taken out of the log, and the
    digest that ties the event to the value kept in the sealed store beside the log.

    **Task of 2026-11-01.** ``at`` is the location as the steps of its path in the
    configuration's canonical JSON, where the text holds ``dromon.sealed.SEALED_TEXT``
    in its place. ``digest`` is an HMAC-SHA256 of the value under a random key kept
    only in the store, in lowercase hexadecimal, so the log alone tells nothing of the
    value, not even whether two lines share one. The model checks the form only, as
    for the configuration text itself."""

    at: tuple[str, ...]
    digest: str

    def __post_init__(self) -> None:
        if not self.at:
            raise InvalidField("a sealed value has no location")
        place = next((p for p in SEALED_PLACES if p[0] == self.at[0]), None)
        if place is None or len(self.at) != place[1] or self.at[-2] not in place[2]:
            raise InvalidField(f"a sealed value cannot stand at {list(self.at)!r}")
        for step in self.at:
            check_text("a sealed value's step", step, MAX_SEALED_STEP_BYTES)
            if not step:
                raise InvalidField("a sealed value's location has an empty step")
        check_text("a sealed value's digest", self.digest)
        if TOKEN_HASH.fullmatch(self.digest) is None:
            raise InvalidField("a sealed value's digest is not a SHA-256 hex digest")


@dataclass(frozen=True, slots=True)
class LineConfigured:
    """A line's tool configuration, as the canonical JSON of ``dromon.lineconfig``.

    The model checks only that it is bounded text. The daemon validates its meaning
    before appending, and decodes it again when it builds the line's engine.

    **Task of 2026-11-01.** ``sealed`` names each value the daemon took out of the
    text into the sealed store, as ``dromon.sealed`` describes, in the order of
    their locations, each location once. It is left out of the wire when empty, so a
    configuration with no literal value is written as before. **Rollback hazard.** A
    daemon older than the field refuses an event that gives it.
    """

    line_id: str
    config: str
    sealed: tuple[SealedValue, ...] = ()

    def __post_init__(self) -> None:
        check_id("line_id", self.line_id)
        check_text("config", self.config, MAX_CONFIG_BYTES)
        if len(self.sealed) > MAX_SEALED_VALUES:
            raise InvalidField(f"sealed names more than {MAX_SEALED_VALUES} values")
        places = [value.at for value in self.sealed]
        if places != sorted(set(places)):
            raise InvalidField("sealed must name each location once, in order")


@dataclass(frozen=True, slots=True)
class LineSession:
    """The engine session a line's next turn resumes, recorded after each turn.

    It lets a restarted daemon continue a line's conversation, so an answer reaches a
    line that still remembers its question.
    """

    line_id: str
    engine_session: str

    def __post_init__(self) -> None:
        check_id("line_id", self.line_id)
        check_text("engine_session", self.engine_session, MAX_SESSION_BYTES)
        if not self.engine_session:
            raise InvalidField("engine_session is empty")


MAX_COST_MICRO_USD: Final = 10**15
"""The largest running cost total an event records, in millionths of a dollar."""


@dataclass(frozen=True, slots=True)
class LineCostMarked:
    """The running cost total an engine reported for a line's session after its last
    turn, in whole millionths of a dollar, since the log admits no fractions. It lets
    a restarted daemon measure the next turn from there, because the engine restores
    a resumed session's total. One is recorded after each turn whose engine reports a
    total."""

    line_id: str
    engine_session: str
    total_micro_usd: int

    def __post_init__(self) -> None:
        check_id("line_id", self.line_id)
        check_text("engine_session", self.engine_session, MAX_SESSION_BYTES)
        if not self.engine_session:
            raise InvalidField("engine_session is empty")
        total = self.total_micro_usd
        if type(total) is not int or not 0 <= total <= MAX_COST_MICRO_USD:
            raise InvalidField(
                f"total_micro_usd must be a whole number from 0 to {MAX_COST_MICRO_USD}"
            )


@dataclass(frozen=True, slots=True)
class LineCostRecorded:
    """The cost of one turn of a line, or of one spend between its turns such as a
    compaction, in whole millionths of a dollar, or ``None`` when it is unknown.
    **Round 15, item 1, required by the operator.** The scheduler's cost since a
    release is held in memory and reset by each release, so nothing kept a line's
    whole cost or its turns across releases and restarts. ``State.line_costs`` sums
    these events, which no release resets.

    ``estimated`` is ``True`` when Dromon estimated the cost from the engine's token
    counts and its price table, as ``dromon.prices`` gives it, and ``None`` when the
    engine reported the cost or none is known. ``between`` is ``True`` for a spend
    outside a turn of Dromon's, which is not counted as a turn, and ``None`` for a
    turn. ``partial`` is ``True`` when a known subtotal omits unpriced calls.
    ``False`` is refused for these flags, so each fact has one encoding and the
    wire omits it when null."""

    line_id: str
    cost_micro_usd: int | None
    estimated: bool | None = None
    between: bool | None = None
    partial: bool | None = None
    """True when the numeric cost is only the known subtotal. Null otherwise."""

    def __post_init__(self) -> None:
        check_id("line_id", self.line_id)
        cost = self.cost_micro_usd
        if cost is not None and (
            type(cost) is not int or not 0 <= cost <= MAX_COST_MICRO_USD
        ):
            raise InvalidField(
                f"cost_micro_usd must be null or a whole number from 0 to"
                f" {MAX_COST_MICRO_USD}"
            )
        if self.estimated is not None and self.estimated is not True:
            raise InvalidField("estimated must be true or null")
        if self.between is not None and self.between is not True:
            raise InvalidField("between must be true or null")
        if self.partial is not None and self.partial is not True:
            raise InvalidField("partial must be true or null")
        if self.partial is True and cost is None:
            raise InvalidField("a partial cost needs a cost")
        if self.estimated is True and cost is None:
            raise InvalidField("an estimated cost needs a cost")


@dataclass(frozen=True, slots=True)
class LineSessionCleared:
    """A line's next turn starts a new engine session, as an operator asked.

    The engine keeps the old session. Dromon only stops resuming it.
    """

    line_id: str

    def __post_init__(self) -> None:
        check_id("line_id", self.line_id)


@dataclass(frozen=True, slots=True)
class LineRebound:
    """A line now runs ``engine``, a model, with the driver ``strategy``, as an operator
    asked. Its identity, mailbox, configuration and overrides stay, and its next turn
    starts a new engine session."""

    line_id: str
    engine: str
    strategy: str

    def __post_init__(self) -> None:
        check_id("line_id", self.line_id)
        check_model("engine", self.engine)
        check_id("strategy", self.strategy)


@dataclass(frozen=True, slots=True)
class LineOverridden:
    """The settings an operator changed for a line from a client, as the canonical
    JSON of ``dromon.overrides``, replacing the line's earlier overrides whole."""

    line_id: str
    overrides: str

    def __post_init__(self) -> None:
        check_id("line_id", self.line_id)
        check_text("overrides", self.overrides, MAX_CONFIG_BYTES)


@dataclass(frozen=True, slots=True)
class ProjectOverridden:
    """The settings an operator changed for the whole project from a client,
    replacing the earlier project overrides whole."""

    overrides: str

    def __post_init__(self) -> None:
        check_text("overrides", self.overrides, MAX_CONFIG_BYTES)


@dataclass(frozen=True, slots=True)
class LineHeld:
    """The daemon stopped waking a line until an operator answers ``question_id``,
    for ``cause``, or for a cause not recorded when ``cause`` is ``None``."""

    line_id: str
    question_id: str
    cause: HoldCause | None = None

    def __post_init__(self) -> None:
        check_id("line_id", self.line_id)
        check_id("question_id", self.question_id)


@dataclass(frozen=True, slots=True)
class LineReleased:
    """A held line may be woken again."""

    line_id: str

    def __post_init__(self) -> None:
        check_id("line_id", self.line_id)


@dataclass(frozen=True, slots=True)
class LineHibernated:
    """An operator hibernated the line. **Decided by the operator on 2026-10-27.**
    The line keeps its mail, its session and its pending scheduled wake, and starts
    no turn until it is awakened. A turn already running finishes. The operator
    renamed it from mute the same day, and ``line_muted`` still decodes as this."""

    line_id: str

    def __post_init__(self) -> None:
        check_id("line_id", self.line_id)


@dataclass(frozen=True, slots=True)
class LineAwakened:
    """A hibernated line may be woken again, by the mail and wakes it kept.
    ``line_unmuted`` still decodes as this."""

    line_id: str

    def __post_init__(self) -> None:
        check_id("line_id", self.line_id)


@dataclass(frozen=True, slots=True)
class MessagePrioritized:
    """A note to a line is priority mail, which ends the line's running turn at its
    next safe point and leads the turn that follows. Appended right after the
    ``message_sent`` it marks, while the note is undelivered."""

    message_id: str

    def __post_init__(self) -> None:
        check_id("message_id", self.message_id)


MAX_TURN_KEYS: Final = 64
"""The most correlation keys one ``turn_correlated`` lists."""

MAX_TURN_KEY_COUNT: Final = 1_000_000
"""The largest count of keys one turn may record as carried."""

MAX_CORRELATIONS: Final = 4096
"""The most correlation keys the state totals. The key used least recently is
dropped to make room for a new one, so a long-running daemon stays bounded."""


@dataclass(frozen=True, slots=True)
class MessageCorrelated:
    """An external agent's note to a line carries a correlation key, which names the
    agent's own task, so the turns the note starts can be totalled under it.
    Appended right after the ``message_sent`` it marks, while the note is
    undelivered. **Queue of 2026-10-28, item A4.** The key has the form of an
    identifier."""

    message_id: str
    key: str

    def __post_init__(self) -> None:
        check_id("message_id", self.message_id)
        check_id("key", self.key)


@dataclass(frozen=True, slots=True)
class TurnCorrelated:
    """A line's turn ended that delivered at least one correlated note, with the
    keys those notes carried and the turn's cost in whole millionths of a dollar,
    or ``None`` when the engine reported none. ``key_count`` is how many distinct
    keys the turn carried, so a reader sees that a turn counted under two keys cost
    its amount once, not twice. ``keys`` lists them sorted, the first
    ``MAX_TURN_KEYS`` when there were more."""

    line_id: str
    keys: tuple[str, ...]
    key_count: int
    cost_micro_usd: int | None

    def __post_init__(self) -> None:
        check_id("line_id", self.line_id)
        if not 1 <= len(self.keys) <= MAX_TURN_KEYS:
            raise InvalidField(f"keys must list from 1 to {MAX_TURN_KEYS} keys")
        for key in self.keys:
            check_id("key", key)
        if list(self.keys) != sorted(set(self.keys)):
            raise InvalidField("keys must be distinct and sorted")
        count = self.key_count
        if type(count) is not int or not len(self.keys) <= count <= MAX_TURN_KEY_COUNT:
            raise InvalidField("key_count must count at least the keys listed")
        if count > len(self.keys) and len(self.keys) < MAX_TURN_KEYS:
            raise InvalidField(
                f"keys must list every key when the turn carried at most"
                f" {MAX_TURN_KEYS}"
            )
        cost = self.cost_micro_usd
        if cost is not None and (
            type(cost) is not int or not 0 <= cost <= MAX_COST_MICRO_USD
        ):
            raise InvalidField(
                f"cost_micro_usd must be null or a whole number from 0 to"
                f" {MAX_COST_MICRO_USD}"
            )


@dataclass(frozen=True, slots=True)
class LineTurnEnded:
    """The last checked-out commit observed as a line's turn ended."""

    line_id: str
    workdir_commit: str | None
    unreported: bool | None = None
    """``True`` when the engine returned no report for the turn, as when its prompt
    could not be composed, a check before the engine failed, the engine raised or the
    turn was cancelled. The daemon then cannot say that the prompt reached the engine.
    ``None`` otherwise, and in a log written before the field. **Round 8 review, ON1,
    of 2026-10-30.** Such a turn retires no own note, as
    ``State.reported_turn_ends`` says. ``False`` is refused, so the fact has one
    encoding and the wire omits it when null."""
    failed: bool | None = None
    """``True`` when the turn failed, so the line stands as failed until something
    reaches it, as ``Line.failed`` says, and ``None`` otherwise and in a log written
    before the field. **Round 14 task of 2026-11-01.** ``False`` is refused, as for
    ``unreported``. **Rollback hazard.** A daemon older than the field refuses an
    event that gives it."""
    failure: FailureCause | None = None
    """Why the turn failed, given only with ``failed``. **Round 15 follow-up of
    2026-11-05.** The scheduler gives it with every failed turn. ``None`` in a log
    written before the field, whose failed turns read as of unknown cause.
    **Rollback hazard.** A daemon older than the field refuses an event that gives
    it."""
    failure_class: str | None = None
    """The daemon's exception type or the engine's result subtype behind
    ``failure``, as ``check_failure_class`` bounds it, given only with ``failure``
    and only where one exists."""

    closing_reason: str | None = None
    """Credential-masked and disclosure-screened exception or untrusted engine
    reason, at most 240 characters. Absent on old events or when screening
    withholds it."""

    recoverable: bool | None = None
    """A recorded failure that permits the next turn without a failure hold."""
    retry_messages: tuple[str, ...] = ()
    """Mail not submitted to the engine, atomically made deliverable again."""

    def __post_init__(self) -> None:
        if self.recoverable is not None and (
            self.recoverable is not True or self.failed is not True
        ):
            raise InvalidField("recoverable requires a failed turn")
        if self.retry_messages and self.recoverable is not True:
            raise InvalidField("retry_messages requires a recoverable turn")
        if self.retry_messages and self.unreported is not True:
            raise InvalidField("retry_messages requires an unreported turn")
        if len(set(self.retry_messages)) != len(self.retry_messages):
            raise InvalidField("retry_messages must be unique")
        for message_id in self.retry_messages:
            check_id("message_id", message_id)
        if self.closing_reason is not None and (
            self.failure is None
            or len(self.closing_reason) > 240
            or any(ord(char) < 32 or ord(char) == 127 for char in self.closing_reason)
        ):
            raise InvalidField("invalid closing_reason")
        check_id("line_id", self.line_id)
        if self.workdir_commit is not None:
            check_commit("workdir_commit", self.workdir_commit)
        if self.unreported is not None and self.unreported is not True:
            raise InvalidField("unreported must be true or null")
        if self.failed is not None and self.failed is not True:
            raise InvalidField("failed must be true or null")
        if self.failure is not None:
            if not isinstance(self.failure, FailureCause):  # pyright: ignore[reportUnnecessaryIsInstance]
                raise InvalidField("failure must be a failure cause")
            if self.failed is not True:
                raise InvalidField("failure is given only with failed")
        if self.failure_class is not None:
            check_failure_class(self.failure_class)
            if self.failure is None:
                raise InvalidField("failure_class is given only with failure")


MAX_DISCLOSURE_CHECKS: Final = 10
"""The most failing ``check_disclosure`` calls and disclosure refusals one line may
have within ``DISCLOSURE_CHECK_WINDOW_SECONDS``, and the most failure times the state
keeps for a line. **Proposed for item B2 of 2026-10-28.** Each answer says whether a
text holds a listed term, so an unbounded tool would let a line test candidate words
one by one and recover the list. **Task of 2026-11-05, item 1, the operator's
decision.** A check that passes spends nothing of this limit, which so bounds the
terms a line can confirm an hour. **Round 15 review, D1, the operator's decision.**
Passes alone were then free, which let a line try candidates without bound, so
``MAX_DISCLOSURE_PASSES`` and ``MAX_DISCLOSURE_BYTES`` bound them. The disclosure
guard is against accidents and not against a line that tries to evade it, as
``dromon.disclosure`` says."""

MAX_DISCLOSURE_PASSES: Final = 60
"""The most passing ``check_disclosure`` calls one line may have within
``DISCLOSURE_CHECK_WINDOW_SECONDS``, and the most pass times the state keeps for a
line. **Round 15 review, D1, the operator's decision.** The audit measured about 1,300
free passes of 16 MiB an hour on one daemon, about 130 times the candidates ten
counted checks allowed, which put a short term within reach of a few failures. This
limit bounds the candidate texts a line may try an hour. It counts the
``check_disclosure`` tool and, since the round 15 re-review, each ``write_scratch``
whose text the list screens, since the audit screened 100 texts of 256 KiB in two
seconds through it for nothing. Another tool's text that passes the screen is still
free, as it always was, and each such text is at most what that tool accepts, which
for a note or a brief is far less than a scratch file."""

MAX_DISCLOSURE_BYTES: Final = 64 * 1024 * 1024
"""The most bytes one line's ``check_disclosure`` calls and screened ``write_scratch``
texts may read and match within ``DISCLOSURE_CHECK_WINDOW_SECONDS``, passes and
failures together. **Round 15 review,
D1.** It bounds the candidate bytes a line may test an hour, at less than the 160 MiB
that ten counted checks of 16 MiB allowed before passes were free, and the daemon's
time spent matching for one line. A check whose content would cross it is refused by
its size before it is read."""

MAX_DISCLOSURE_SIZES: Final = MAX_DISCLOSURE_CHECKS + MAX_DISCLOSURE_PASSES
"""The most checked sizes the state keeps for a line. A window holds at most this many
checks, since any further one is refused, so the byte total of the window is exact."""

DISCLOSURE_CHECK_WINDOW_SECONDS: Final = 3600
"""The window ``MAX_DISCLOSURE_CHECKS``, ``MAX_DISCLOSURE_PASSES`` and
``MAX_DISCLOSURE_BYTES`` apply to."""

MAX_DISCLOSURE_MATCHES: Final = 1_000_000
"""The largest count of matching lines one ``disclosure_checked`` records."""


@dataclass(frozen=True, slots=True)
class DisclosureChecked:
    """A line checked a text or a file against the project's disclosure list, at
    ``checked_at``, and ``matched_lines`` of its lines held a listed term, or a line
    tool refused a text for disclosure, which the operator decided on 2026-10-28
    counts as a check. Neither the text, its name nor any term is recorded.
    **Item B2 of 2026-10-28.** The
    record makes the rate limit survive a restart of the daemon, and shows an
    operator how often each line asked.

    **Round 15 review, D1.** ``checked_bytes`` is how many bytes a
    ``check_disclosure`` call read and matched, so the hourly ceiling on bytes survives
    a restart too. It is null for a tool's refusal and in a record from before the
    field, which count as no bytes. **Round 15 re-review.** A ``write_scratch``
    screening records its bytes too, both when the text passes and when it is
    refused. **Rollback hazard.** A daemon from before the field
    refuses a log that holds it, as ``docs/protocol/EVENT_LOG.md`` records."""

    line_id: str
    checked_at: str
    matched_lines: int
    checked_bytes: int | None = None

    def __post_init__(self) -> None:
        check_id("line_id", self.line_id)
        check_instant("checked_at", self.checked_at)
        count = self.matched_lines
        if type(count) is not int or not 0 <= count <= MAX_DISCLOSURE_MATCHES:
            raise InvalidField(
                f"matched_lines must be a whole number from 0 to"
                f" {MAX_DISCLOSURE_MATCHES}"
            )
        size = self.checked_bytes
        if size is not None and (
            type(size) is not int or not 0 <= size <= MAX_DISCLOSURE_BYTES
        ):
            raise InvalidField(
                f"checked_bytes must be null or a whole number from 0 to"
                f" {MAX_DISCLOSURE_BYTES}"
            )


@dataclass(frozen=True, slots=True)
class OperatorInputRecorded:
    """A decoded action request on the authenticated operator socket.

    This records attention, not successful execution or human biological identity.
    Only fixed action names and a canonical time are retained.
    """

    action: str
    at: str

    def __post_init__(self) -> None:
        if self.action not in ("send", "answer", "release"):
            raise InvalidField("operator input action is not supported")
        check_text("at", self.at)
        parse_due(self.at)


@dataclass(frozen=True, slots=True)
class OperatorRegistered:
    operator_id: str

    def __post_init__(self) -> None:
        check_id("operator_id", self.operator_id)


@dataclass(frozen=True, slots=True)
class AgentRegistered:
    """An external agent, with its access and the SHA-256 of its token, or with an
    empty hash for an agent admitted without a token. Registering an agent again
    replaces its access and hash, and restores it if it was revoked."""

    agent_id: str
    access: AgentAccess
    token_sha256: str

    def __post_init__(self) -> None:
        check_id("agent_id", self.agent_id)
        check_member("access", self.access, AgentAccess)
        if self.token_sha256 and TOKEN_HASH.fullmatch(self.token_sha256) is None:
            raise InvalidField("token_sha256 is not a SHA-256 hex digest")


@dataclass(frozen=True, slots=True)
class AgentRevoked:
    """The agent may no longer connect, send or receive."""

    agent_id: str

    def __post_init__(self) -> None:
        check_id("agent_id", self.agent_id)


PEER_TRANSPORTS: Final = frozenset({"unix", "tls"})
"""The transports of ``docs/architecture/FEDERATION.md``. Phase 1 builds ``unix``."""

MAX_PEER_POLICY_BYTES: Final = 64 * 1024
"""Upper bound on a peer's recorded policy, which lists at most three times 256
addresses of at most 66 bytes each, with room for the rest."""


@dataclass(frozen=True, slots=True)
class PeerDeclared:
    """A peer daemon that the project file declares, or a change to its transport or
    policy. Recorded at start from the project file. The policy is canonical JSON text
    that the federation module writes and reads, and never holds a token, so the model
    keeps it whole and does not interpret it."""

    peer_id: str
    transport: str
    policy: str

    def __post_init__(self) -> None:
        check_id("peer_id", self.peer_id)
        if self.transport not in PEER_TRANSPORTS:
            raise InvalidField(f"transport is not a peer transport: {self.transport!r}")
        check_text("policy", self.policy, MAX_PEER_POLICY_BYTES)


@dataclass(frozen=True, slots=True)
class PeerRemoved:
    """The project file no longer declares the peer. Its token digest is cleared, so a
    peer declared again needs a new token."""

    peer_id: str

    def __post_init__(self) -> None:
        check_id("peer_id", self.peer_id)


@dataclass(frozen=True, slots=True)
class PeerKeyed:
    """The SHA-256 of the token this daemon issued for the peer to present, or an empty
    digest that revokes the token. Only the digest is ever stored."""

    peer_id: str
    token_sha256: str

    def __post_init__(self) -> None:
        check_id("peer_id", self.peer_id)
        if self.token_sha256 and TOKEN_HASH.fullmatch(self.token_sha256) is None:
            raise InvalidField("token_sha256 is not a SHA-256 hex digest")


PEER_SCOPES: Final = frozenset({"local", "remote"})
"""Where an open peer was found, the per-user registry or a TLS key that no declared
peer pins. ``docs/architecture/FEDERATION.md`` specifies both under open federation."""


@dataclass(frozen=True, slots=True)
class PeerOpened:
    """An open peer first seen, which the project file does not declare. ``local``
    names a daemon of the per-user registry by its federation name, and ``remote``
    names an undeclared key on another machine by its pin. Its policy is the
    project file's ``[federation.open]``, read at each use, so nothing of it is
    recorded here."""

    peer_id: str
    scope: str
    opened_at: str

    def __post_init__(self) -> None:
        check_id("peer_id", self.peer_id)
        if self.scope not in PEER_SCOPES:
            raise InvalidField(f"scope is not a peer scope: {self.scope!r}")
        check_instant("opened_at", self.opened_at)


MAX_REQUEST_KEY_CHARS: Final = 128
"""The longest request key a keyed tool call may give, in characters."""
MAX_REQUEST_KEYS_PER_PARTY: Final = 256
"""How many request keys the state keeps for each party and tool, the oldest
forgotten first."""
REQUEST_SEND: Final = "send_message"
REQUEST_ASK: Final = "ask_operator"
REQUEST_WAKE: Final = "wake_after"
"""The tools whose keyed calls the state remembers, named as the line tools are."""


@dataclass(frozen=True, slots=True)
class RequestStamp:
    """The ``request_key`` a keyed call of ``send_message``, ``ask_operator`` or
    ``wake_after`` gave, with the SHA-256 digest of its other arguments. **Task of
    2026-10-29, round 5.** It is recorded in the event the call appended, so no crash
    can leave the act without its key, and a retry after a daemon restart repeats
    the first result instead of acting again."""

    key: str
    digest: str

    def __post_init__(self) -> None:
        check_text("request key", self.key)
        if (
            not 1 <= len(self.key) <= MAX_REQUEST_KEY_CHARS
            or not self.key.isprintable()
        ):
            raise InvalidField(
                f"request key must be text of 1 to {MAX_REQUEST_KEY_CHARS} printable"
                " characters"
            )
        check_text("request digest", self.digest, 64)
        if DIGEST_PATTERN.fullmatch(self.digest) is None:
            raise InvalidField("request digest must be a SHA-256 hex digest")


@dataclass(frozen=True, slots=True)
class MessageSent:
    """A message between any two parties, or a note from the harness to a line or an
    operator. A question is a message of kind question from a line to an operator, and
    a reply names the message it answers."""

    message_id: str
    sender: Sender
    recipient: Address
    kind: MessageKind
    body: str
    choices: tuple[str, ...] = ()
    reply_to: str | None = None
    request: RequestStamp | None = None
    """The request key of the ``send_message`` or ``ask_operator`` call that sent
    it, or ``None``, absent from the wire, when the call gave none."""
    asks_reply: bool | None = None
    """Whether a note asks its recipient for a reply, as its sender said, or
    ``None``, absent from the wire, when the sender said nothing. **Round 14 task of
    2026-11-01.** A note that asks nothing is not counted as unanswered, and a note
    whose sender said nothing asks a reply unless it is itself a reply, as
    ``dromon.mailbox.asks_reply`` decides. Only a note carries it. **Rollback
    hazard.** A daemon older than this field refuses an event that gives it."""

    def __post_init__(self) -> None:
        check_id("message_id", self.message_id)
        check_sender("sender", self.sender)
        check_address("recipient", self.recipient)
        check_member("kind", self.kind, MessageKind)
        check_text("body", self.body)
        check_choices(self.choices)
        check_optional_id("reply_to", self.reply_to)
        if self.kind is MessageKind.NOTE and self.choices:
            raise InvalidField("only a question has choices")
        if self.asks_reply is not None:
            if type(self.asks_reply) is not bool:
                raise InvalidField("asks_reply is not a boolean")
            if self.kind is not MessageKind.NOTE:
                raise InvalidField("only a note says whether it asks a reply")


@dataclass(frozen=True, slots=True)
class MessageReceived:
    """A note a peer delivered, from one of its parties to a local one.

    One event records the message and its idempotency key, the peer and the peer's own
    identifier for the message, so a crash cannot record one without the other. Only
    notes cross between daemons, and ``reply_to`` names a local message, the one the
    remote sender answers. ``received_at`` dates the key, which is kept for
    ``RECEIVED_KEY_HOURS`` only, as the operator decided on 2026-10-28.
    """

    message_id: str
    sender: RemoteAddress
    recipient: LocalAddress
    body: str
    reply_to: str | None
    origin_id: str
    received_at: str
    priority_asked: bool = False
    """Whether the peer's envelope asked for priority. A ``message_prioritized``
    follows when the receiver honours it, so a note that asked and is not priority
    mail had its priority declined, which its header says."""

    def __post_init__(self) -> None:
        check_id("message_id", self.message_id)
        check_remote_address("sender", self.sender)
        check_local_address("recipient", self.recipient)
        check_text("body", self.body)
        check_optional_id("reply_to", self.reply_to)
        check_id("origin_id", self.origin_id)
        check_instant("received_at", self.received_at)


@dataclass(frozen=True, slots=True)
class MessageDelivered:
    """The message reached its recipient's mailbox, by a turn, a relay or a client.
    For a recipient of a peer, the peer accepted it."""

    message_id: str

    def __post_init__(self) -> None:
        check_id("message_id", self.message_id)


@dataclass(frozen=True, slots=True)
class MessageReturned:
    """Mail to a peer left its outbox undelivered, for the fixed reason ``code``.

    When a line sent it, the same event records a note from the line to itself under
    ``note_id``, as ``task_noted`` does, so its next turn says what was returned and
    why. Mail an operator or an agent sent has no note, and shows as returned where
    sent mail is listed.
    """

    message_id: str
    code: ReturnCode
    note_id: str | None

    def __post_init__(self) -> None:
        check_id("message_id", self.message_id)
        check_member("code", self.code, ReturnCode)
        check_optional_id("note_id", self.note_id)


@dataclass(frozen=True, slots=True)
class MessageUnconfirmed:
    """Mail to a peer left its outbox when a copy of it may have reached the peer
    without an answer, so whether it was delivered is unknown. Decision 12 of the
    federation design. ``note_id`` is as for ``MessageReturned``."""

    message_id: str
    note_id: str | None

    def __post_init__(self) -> None:
        check_id("message_id", self.message_id)
        check_optional_id("note_id", self.note_id)


@dataclass(frozen=True, slots=True)
class MessageAcknowledged:
    """The recipient marked the message dealt with, without sending a reply.

    The sender sees the difference between an acknowledgement and a reply, because a
    sender may still be expecting a reply. A question stays open until it is answered
    or withdrawn, whether or not it is acknowledged.

    **Round 14 task of 2026-11-01.** ``reason`` is the recipient's short account of
    why it closed the message without a reply, such as the report that answered it,
    or ``None``, absent from the wire, when it gave none. It is shown only in the
    recipient's own mailbox. **Rollback hazard.** A daemon older than the field
    refuses an event that gives it.
    """

    message_id: str
    reason: str | None = None

    def __post_init__(self) -> None:
        check_id("message_id", self.message_id)
        if self.reason is not None:
            check_text("reason", self.reason, MAX_CLOSE_REASON_BYTES)
            if not self.reason.strip():
                raise InvalidField("reason is empty")


@dataclass(frozen=True, slots=True)
class MessageRead:
    """The recipient opened the message. Reading never obliges an answer."""

    message_id: str

    def __post_init__(self) -> None:
        check_id("message_id", self.message_id)


@dataclass(frozen=True, slots=True)
class WakeRequested:
    wake_id: str
    line_id: str
    message_id: str

    def __post_init__(self) -> None:
        check_id("wake_id", self.wake_id)
        check_id("line_id", self.line_id)
        check_id("message_id", self.message_id)


@dataclass(frozen=True, slots=True)
class WakeIssued:
    wake_id: str

    def __post_init__(self) -> None:
        check_id("wake_id", self.wake_id)


@dataclass(frozen=True, slots=True)
class WakeScheduled:
    """A line's one scheduled wake, replacing any earlier one it had.

    When ``due`` has passed, the daemon records ``note`` as a ``message_sent`` from the
    line to itself, under the ``message_id`` reserved here, which wakes the line as any
    mail does, or records ``WITHHELD_WAKE_NOTE`` instead when the note now discloses a
    listed term. Recording that one message is the whole of firing, so a crash either
    leaves the wake pending or fired, never both.
    """

    line_id: str
    message_id: str
    due: str
    note: str
    task_id: str | None = None
    request: RequestStamp | None = None
    """The request key of the ``wake_after`` call that scheduled it, or ``None``,
    absent from the wire, when the call gave none."""

    def __post_init__(self) -> None:
        check_id("line_id", self.line_id)
        check_id("message_id", self.message_id)
        check_text("due", self.due, len("YYYY-MM-DDTHH:MM:SSZ"))
        parse_due(self.due)
        check_text("note", self.note, MAX_WAKE_NOTE_BYTES)
        if self.task_id is not None:
            check_text("task_id", self.task_id, MAX_TASK_ID_BYTES)


type RequestedAct = MessageSent | WakeScheduled
"""An event that records the act of a keyed tool call."""


def request_slot(event: RequestedAct) -> tuple[str, str]:
    """The party and tool whose keys ``event``'s request key belongs to. A note is
    ``send_message``'s and a question ``ask_operator``'s, by the sender's address,
    and a wake is ``wake_after``'s, by its line."""
    if isinstance(event, WakeScheduled):
        return event.line_id, REQUEST_WAKE
    tool = REQUEST_ASK if event.kind is MessageKind.QUESTION else REQUEST_SEND
    return str(event.sender), tool


@dataclass(frozen=True, slots=True)
class WakeWithdrawn:
    """The daemon withdrew a line's pending scheduled wake before it fell due, so it
    never fires. Its ``message_id`` is kept, and no later message, task note or
    scheduled wake may take it. Only the daemon records it, when the wake
    ``compact_session`` scheduled has lost its purpose because an earlier turn
    already made the compaction it was for, when an operator's interrupt stops the
    line's turn, and, from the audit of round 14, when an operator retires the line."""

    line_id: str
    message_id: str

    def __post_init__(self) -> None:
        check_id("line_id", self.line_id)
        check_id("message_id", self.message_id)


MAX_TASK_STATUS_BYTES: Final = 32
MAX_TASK_NOTE_BYTES: Final = 8192
"""The largest task-end note, which fits a quoted command and the head of the task's
output."""
MAX_TASK_ID_BYTES: Final = 128


@dataclass(frozen=True, slots=True)
class TaskNoted:
    """A note from a line to itself saying that a background task of its engine
    ended. An end between turns wakes the line unless its engine has already begun
    an admitted turn on it. An end during a turn or for a task the line stopped is
    recorded as delivered without a wake. Only the daemon records it, when the line's
    engine reports the end, and recording it is the whole of sending, so it needs no
    separate ``message_sent``. If a pending wake names this task, applying this event
    withdraws that wake atomically with the task note. A line may also send itself
    a note with ``message_sent``, and the daemon records ``restart_noted``."""

    line_id: str
    message_id: str
    task_id: str
    status: str
    body: str

    def __post_init__(self) -> None:
        check_id("line_id", self.line_id)
        check_id("message_id", self.message_id)
        check_text("task_id", self.task_id, MAX_TASK_ID_BYTES)
        check_text("status", self.status, MAX_TASK_STATUS_BYTES)
        check_text("body", self.body, MAX_TASK_NOTE_BYTES)


MAX_TASK_RECORDS: Final = 10
"""How many of each line's latest ``task_recorded`` events the state keeps."""

MAX_TASK_COMMAND_BYTES: Final = 2048
MAX_TASK_PATH_BYTES: Final = 1024
MAX_TASK_OUTPUT_BYTES: Final = 2**53
MAX_EXIT_CODE: Final = 2**31
DIGEST_PATTERN: Final = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True, slots=True)
class TaskRecorded:
    """A background task of a line's engine ended between turns, with its command,
    final status, exit code, output file and the SHA-256 digest and size of its
    output where the daemon could read it, the commit checked out where the line
    works, empty when none was read, and when the daemon learned of the end.
    **Item B3 of 2026-10-28.** It lets the other seats of a role check a gate the
    owner ran without running it again. It is recorded for every end the engine
    reports, whether or not a note wakes the line, and never wakes it."""

    line_id: str
    task_id: str
    command: str
    status: str
    exit_code: int | None
    output_file: str | None
    output_digest: str | None
    output_bytes: int | None
    workdir_commit: str
    ended_at: str

    def __post_init__(self) -> None:
        check_id("line_id", self.line_id)
        check_text("task_id", self.task_id, MAX_TASK_ID_BYTES)
        check_text("command", self.command, MAX_TASK_COMMAND_BYTES)
        check_text("status", self.status, MAX_TASK_STATUS_BYTES)
        code = self.exit_code
        if code is not None and (
            type(code) is not int or not -MAX_EXIT_CODE <= code < MAX_EXIT_CODE
        ):
            raise InvalidField("exit_code must be null or a 32-bit whole number")
        if self.output_file is not None:
            check_text("output_file", self.output_file, MAX_TASK_PATH_BYTES)
        digest = self.output_digest
        if digest is not None:
            check_text("output_digest", digest, 64)
            if DIGEST_PATTERN.fullmatch(digest) is None:
                raise InvalidField("output_digest must be null or a SHA-256 hex digest")
        size = self.output_bytes
        if size is not None and (
            type(size) is not int or not 0 <= size <= MAX_TASK_OUTPUT_BYTES
        ):
            raise InvalidField("output_bytes must be null or a whole number")
        if (digest is None) != (size is None):
            raise InvalidField("output_digest and output_bytes are given together")
        check_commit("workdir_commit", self.workdir_commit)
        check_instant("ended_at", self.ended_at)


MAX_RESTART_NOTE_BYTES: Final = 2048
"""The largest note that a restart ended a line's turn."""


@dataclass(frozen=True, slots=True)
class RestartNoted:
    """A note from a line to itself saying that a daemon restart ended its turn at a
    safe point, which wakes the line once the restarted daemon runs, so the line's
    work continues. Only the daemon records it, as the turn ends, and recording it is
    the whole of sending, as for ``TaskNoted``. Restart to upgrade, decided by the
    operator on 2026-10-27."""

    line_id: str
    message_id: str
    body: str

    def __post_init__(self) -> None:
        check_id("line_id", self.line_id)
        check_id("message_id", self.message_id)
        check_text("body", self.body, MAX_RESTART_NOTE_BYTES)


MAX_LEFT_PROCESSES: Final = 64
MAX_LEFT_COMMAND_BYTES: Final = 1024
MAX_LEFT_MORE: Final = 1_000_000
LEFT_CAUSES: Final = frozenset({"exited", "stopped", "orphaned", "detached", "swept"})
"""Why processes were left: the engine exited, Dromon stopped it, or the daemon died,
each under the ``leave_background`` stop policy, or they had left the engine's
process tree and were found by the line's process mark, or the daemon's sweep of a
launcher that had exited found them still running. **Review N1.**"""


@dataclass(frozen=True, slots=True)
class ProcessesLeft:
    """Processes a line's engine left running, with their pids and commands, which
    the line's status shows. Only the daemon records it, from a launcher's report or
    from the process mark. It is a record, and does not make the processes Dromon's
    to end."""

    line_id: str
    cause: str
    pids: tuple[int, ...]
    commands: tuple[str, ...]
    more: int = 0
    """How many more were left than are named."""

    def __post_init__(self) -> None:
        check_id("line_id", self.line_id)
        if self.cause not in LEFT_CAUSES:
            raise InvalidField(f"cause must be one of {sorted(LEFT_CAUSES)}")
        if len(self.pids) != len(self.commands):
            raise InvalidField("pids and commands must be as many")
        if not self.pids or len(self.pids) > MAX_LEFT_PROCESSES:
            raise InvalidField(f"pids must name 1 to {MAX_LEFT_PROCESSES} processes")
        for pid in self.pids:
            if type(pid) is not int or not 1 < pid < 2**31:
                raise InvalidField("a pid must be a whole number above 1")
        for command in self.commands:
            check_text("command", command, MAX_LEFT_COMMAND_BYTES)
        if type(self.more) is not int or not 0 <= self.more <= MAX_LEFT_MORE:
            raise InvalidField(f"more must be a whole number from 0 to {MAX_LEFT_MORE}")


MAX_STOP_NOTE_BYTES: Final = 1024


@dataclass(frozen=True, slots=True)
class StopUnverified:
    """A stop of a line's engine that Dromon could not verify was complete, which
    the line's status shows as the latest: the launcher could not read the process
    table, or exited before it finished its stop and was swept by the daemon. Only
    the daemon records it. **Review F2 and N1.**"""

    line_id: str
    note: str

    def __post_init__(self) -> None:
        check_id("line_id", self.line_id)
        check_text("note", self.note, MAX_STOP_NOTE_BYTES)
        if not self.note:
            raise InvalidField("note must not be empty")


MAX_WALK_LIMIT_BYTES: Final = 1024


@dataclass(frozen=True, slots=True)
class WalkLimited:
    """What the daemon's platform keeps the launcher's walk of the process table from
    reaching, which every line's status shows, or empty text where nothing is beyond
    it. Only the daemon records it, as it starts, and only when it differs from the
    log's, so a platform's gap is recorded once. **Review F1.**"""

    note: str

    def __post_init__(self) -> None:
        check_text("note", self.note, MAX_WALK_LIMIT_BYTES)


@dataclass(frozen=True, slots=True)
class QuestionWithdrawn:
    message_id: str

    def __post_init__(self) -> None:
        check_id("message_id", self.message_id)


@dataclass(frozen=True, slots=True)
class QuestionSuperseded:
    message_id: str
    superseded_by: str

    def __post_init__(self) -> None:
        check_id("message_id", self.message_id)
        check_id("superseded_by", self.superseded_by)


HANDOFF_CAUSES: Final = frozenset({"rebound", "cleared"})
HANDOFF_OUTCOMES: Final = frozenset({"given", "opted_out"})
MAX_HANDOFF_MESSAGES: Final = 64


@dataclass(frozen=True, slots=True)
class ContextHandedOff:
    """A line's first turn in a new engine session, after ``line_rebound`` or
    ``line_session_cleared``, ran with a context handoff, a selection from the line's
    mail, or ran without one because the line opted out. **Row 13 of the T3 Code
    review.** It records which messages were selected, and the size and digest of the
    text the prompt carried, so the selection can be checked against the log. Only
    the daemon records it, once the engine ran the turn, which ends the handoff."""

    line_id: str
    cause: str
    outcome: str
    message_ids: tuple[str, ...]
    chars: int
    sha256: str

    def __post_init__(self) -> None:
        check_id("line_id", self.line_id)
        if self.cause not in HANDOFF_CAUSES:
            raise InvalidField(f"cause must be one of {sorted(HANDOFF_CAUSES)}")
        if self.outcome not in HANDOFF_OUTCOMES:
            raise InvalidField(f"outcome must be one of {sorted(HANDOFF_OUTCOMES)}")
        if len(self.message_ids) > MAX_HANDOFF_MESSAGES:
            raise InvalidField(f"at most {MAX_HANDOFF_MESSAGES} messages are selected")
        for message_id in self.message_ids:
            check_id("message_id", message_id)
        if type(self.chars) is not int or not 0 <= self.chars <= MAX_TEXT_BYTES:
            raise InvalidField(
                f"chars must be a whole number from 0 to {MAX_TEXT_BYTES}"
            )
        given = self.outcome == "given"
        if given and TOKEN_HASH.fullmatch(self.sha256) is None:
            raise InvalidField("sha256 is not a SHA-256 hex digest")
        if not given and (self.sha256 or self.chars or self.message_ids):
            raise InvalidField("a handoff the line opted out of selects nothing")


# Roles, seats and ownership. ``docs/architecture/ROLES.md``, approved by the operator
# on 2026-10-27. A role is a line of work with one worktree, its seats are lines, and
# at most one seat owns the role, which is to say may write its worktree.

MAX_WORKDIR_BYTES: Final = 1024
DEFAULT_HANDOFF_SECONDS: Final = 3600
"""How long an owner asked to hand a role over has before the operator is asked
whether to recover it instead. One hour, configurable per role, as the operator
decided on 2026-10-27."""
MIN_HANDOFF_SECONDS: Final = 60
MAX_HANDOFF_SECONDS: Final = 86400
DEFAULT_HANDOFF_BELOW_PERCENT: Final = 10
"""The stated budget below which an owner is asked to prepare a handoff, as the
operator asked on 2026-10-27. **Assumption.** Ten percent is a starting value the
operator may change per role. Zero turns the planned handoff by budget off."""
MAX_ROLE_SEATS: Final = 16
MAX_ROLE_REVIEWS: Final = 16
"""The most roles one role may name as reviewed, a bound on the diversity check,
which compares the owner of each pair. **Round 15, item 5.**"""
"""The most seats a role's declared order names, a bound on every walk of it."""
MAX_ROLE_NOTE_BYTES: Final = 64 * 1024
"""The largest journal entry, which fits the handoff template with room to spare."""
MAX_BUDGET_NOTE_BYTES: Final = 1024
COMMIT_PATTERN: Final = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
"""A git commit, SHA-1 or SHA-256, in lowercase hexadecimal."""


class FailoverPolicy(StrEnum):
    """What the harness does when a role's owner cannot act."""

    AUTOMATIC = "automatic"
    """The harness passes the role to the next usable seat in the declared order."""
    ASK = "ask"
    """The harness changes no owner, and an operator decides."""


class OwnershipCause(StrEnum):
    DECLARED = "declared"
    """The project file named the first owner."""
    HANDOFF = "handoff"
    """The owner passed the role to a successor, with a handoff entry."""
    RECOVERY = "recovery"
    """A seat or an operator took the role while its owner could not act."""
    OPERATOR = "operator"
    """An operator gave the role to a seat, or left it vacant."""
    RELINQUISHED = "relinquished"
    """The owner gave the role up with no successor."""
    FAILOVER = "failover"
    """The harness itself passed the role from an owner it observed unable to act to
    the next usable seat, under the role's automatic failover policy."""


class RoleHolder(StrEnum):
    """What decides a role's terms and seats, which ``role_held`` records. A role
    with no ``role_held`` is held by the file, as every role was before round 10."""

    FILE = "file"
    """The project file, which a start and a reload apply to the role."""
    OPERATOR = "operator"
    """An operator's ``dromon role`` command, which the file no longer undoes."""


class RoleNoteKind(StrEnum):
    HANDOFF = "handoff"
    RECOVERY = "recovery"
    NOTE = "note"


class BudgetSource(StrEnum):
    OPERATOR = "operator"
    ENGINE = "engine"


def check_instant(name: str, value: object) -> None:
    """Raise ``InvalidField`` unless ``value`` is a time in the ``DUE_FORMAT`` form.
    The model never reads the log's own ``recorded_at``, so an event whose time
    matters carries it. Text of the wrong length, such as one with fractional seconds
    or an offset, is refused with the same message as any other malformed time, so a
    caller always learns the one form accepted. The value is echoed only up to a bound,
    so a long one cannot make the error long."""
    if not isinstance(value, str):
        raise InvalidField(f"{name} is not text: {type(value).__name__}")
    try:
        parse_due(value)
    except InvalidField as error:
        shown = value[:INSTANT_ECHO_CHARACTERS]
        if len(value) > INSTANT_ECHO_CHARACTERS:
            shown += "..."
        raise InvalidField(
            f"{name} is not a valid time of the form YYYY-MM-DDTHH:MM:SSZ: {shown!r}"
        ) from error


def check_workdir(value: object) -> None:
    """Raise ``InvalidField`` unless ``value`` is a relative path inside the project,
    written with ``/`` and without ``.`` or ``..`` steps, or ``.`` for the project
    root itself. The daemon resolves it and refuses a protected directory."""
    check_text("workdir", value, MAX_WORKDIR_BYTES)
    if not isinstance(value, str):  # Unreachable, since check_text refuses it.
        raise InvalidField(f"{value!r} is not text")
    if value == ".":
        return
    if not value or value.startswith("/") or "\\" in value or "\x00" in value:
        raise InvalidField(f"workdir is not a relative path: {value!r}")
    if any(step in ("", ".", "..") for step in value.split("/")):
        raise InvalidField(f"workdir has an empty, . or .. step: {value!r}")


def check_commit(name: str, value: object) -> None:
    """Raise ``InvalidField`` unless ``value`` is a commit, or empty where the daemon
    could not read one."""
    check_text(name, value, 64)
    if not isinstance(value, str):  # Unreachable, since check_text refuses it.
        raise InvalidField(f"{value!r} is not text")
    if value and COMMIT_PATTERN.fullmatch(value) is None:
        raise InvalidField(f"{name} is not a commit: {value!r}")


def check_reviews(role_id: str, reviews: object) -> None:
    """Refuse a ``reviews`` that is not a tuple of at most ``MAX_ROLE_REVIEWS``
    distinct role identifiers other than ``role_id``. **Round 15, item 5.**"""
    if type(reviews) is not tuple:
        raise InvalidField(
            f"reviews must be a list of at most {MAX_ROLE_REVIEWS} role identifiers"
        )
    names = cast(tuple[object, ...], reviews)
    if len(names) > MAX_ROLE_REVIEWS:
        raise InvalidField(
            f"reviews must be a list of at most {MAX_ROLE_REVIEWS} role identifiers"
        )
    for name in names:
        check_id("reviews", name)
    if len(set(names)) != len(names):
        raise InvalidField("reviews names a role twice")
    if role_id in names:
        raise InvalidField(f"role {role_id} cannot review itself")


@dataclass(frozen=True, slots=True)
class RoleDeclared:
    """A role and its worktree, relative to the project root, with how long a
    planned handoff may take, its seats in the declared order a failover follows,
    its failover policy, and the stated budget below which its owner is asked to
    prepare a handoff. Declaring a role again changes these, and is refused when
    nothing changes or when the worktree would change while a seat owns it. The
    order may name a line before it is bound, since the seats are bound after the
    role, and a failover skips any name that is not a seat of the role.

    **Round 15, item 5.** ``reviews`` names the roles whose work this role reviews,
    distinct, at most ``MAX_ROLE_REVIEWS``, and never the role itself. The model
    does not require them to exist, since a role named here may be retired later
    and the project file declares its roles in name order. The file and the role
    commands require each to exist when it is written, which is where an operator
    can correct it. It changes nothing the harness enforces. It tells a reviewer
    that runs the same engine and model as an author's owner."""

    role_id: str
    workdir: str
    handoff_seconds: int = DEFAULT_HANDOFF_SECONDS
    seats: tuple[str, ...] = ()
    failover: FailoverPolicy = FailoverPolicy.AUTOMATIC
    handoff_below_percent: int = DEFAULT_HANDOFF_BELOW_PERCENT
    reviews: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        check_id("role_id", self.role_id)
        check_workdir(self.workdir)
        if type(self.seats) is not tuple or len(self.seats) > MAX_ROLE_SEATS:
            raise InvalidField(f"seats must be a list of at most {MAX_ROLE_SEATS}")
        for seat in self.seats:
            check_id("seats", seat)
        if len(set(self.seats)) != len(self.seats):
            raise InvalidField("seats names a line twice")
        check_reviews(self.role_id, self.reviews)
        check_member("failover", self.failover, FailoverPolicy)
        percent = self.handoff_below_percent
        if type(percent) is not int or not 0 <= percent <= 100:
            raise InvalidField(
                "handoff_below_percent must be a whole number from 0 to 100"
            )
        seconds = self.handoff_seconds
        if type(seconds) is not int or not (
            MIN_HANDOFF_SECONDS <= seconds <= MAX_HANDOFF_SECONDS
        ):
            raise InvalidField(
                "handoff_seconds must be a whole number from"
                f" {MIN_HANDOFF_SECONDS} to {MAX_HANDOFF_SECONDS}"
            )


@dataclass(frozen=True, slots=True)
class SeatBound:
    """A line becomes a seat of a role, or a seat's ``may_own`` changes. A seat whose
    ``may_own`` is false may read and advise but never own. A line is a seat of at
    most one role."""

    line_id: str
    role_id: str
    may_own: bool

    def __post_init__(self) -> None:
        check_id("line_id", self.line_id)
        check_id("role_id", self.role_id)
        if type(self.may_own) is not bool:
            raise InvalidField("may_own must be true or false")


@dataclass(frozen=True, slots=True)
class SeatUnbound:
    """A line stops being a seat of its role, by an operator's command. The line stays
    a line, with its configuration, mailbox, leases and state, and only the role's
    tools and its place in the role leave it. An owner cannot be unbound, so its
    role is vacated or handed over first. Round 10."""

    line_id: str
    role_id: str

    def __post_init__(self) -> None:
        check_id("line_id", self.line_id)
        check_id("role_id", self.role_id)


@dataclass(frozen=True, slots=True)
class RoleRetired:
    """An operator retires a role that is vacant and has no seat left. Its journal
    stays in the log, readable entry by entry, and its identifier is never declared
    again, as every identifier of the log is never reused. Round 10."""

    role_id: str
    by: OperatorAddress
    retired_at: str

    def __post_init__(self) -> None:
        check_id("role_id", self.role_id)
        check_operator_address("by", self.by)
        check_instant("retired_at", self.retired_at)


@dataclass(frozen=True, slots=True)
class LineRetired:
    """An operator retires a line, which is hibernated, idle and a seat of no role.
    **Round 14, item 4.** The line stays in the log with its mail, which can still be
    read, and starts no turn again. Mail to it is refused, the one-writer rule no
    longer reads it, and its identifier is never used again, as every identifier of
    the log is never reused. A line that only the log knew, such as one a client
    created and the project file never declared, can so be taken out of the rules
    that read every line."""

    line_id: str
    by: OperatorAddress
    retired_at: str

    def __post_init__(self) -> None:
        check_id("line_id", self.line_id)
        check_operator_address("by", self.by)
        check_instant("retired_at", self.retired_at)


@dataclass(frozen=True, slots=True)
class RoleHeld:
    """Whether the project file or an operator's commands decide a role's terms and
    seats from now. A command that changes a role records ``operator``, and a start or
    a reload records ``file`` once the file's table agrees with the role again, as
    ``docs/architecture/ROLES.md`` gives. ``by`` is the operator who made the change,
    or the project's operator for the file. Round 10."""

    role_id: str
    holder: RoleHolder
    by: OperatorAddress
    held_at: str

    def __post_init__(self) -> None:
        check_id("role_id", self.role_id)
        check_member("holder", self.holder, RoleHolder)
        check_operator_address("by", self.by)
        check_instant("held_at", self.held_at)


@dataclass(frozen=True, slots=True)
class OwnershipChanged:
    """A role's owner changes from ``previous`` to ``owner``, either of which may be
    ``None`` for a vacant role. It applies only while ``previous`` is the current
    owner, so of two changes that race only the first applies. ``by`` is the seat or
    operator that made it, and ``entry_id`` the journal entry it rests on, which a
    handoff requires. The model checks the change is consistent. The daemon checks
    that ``by`` had the authority, such as harness-observed exhaustion for a seat's
    own recovery. ``back_to``, only on a handoff, is the seat the role returns to
    when ``owner`` next relinquishes without naming a successor, for a short
    alternation between two seats."""

    role_id: str
    owner: str | None
    previous: str | None
    cause: OwnershipCause
    by: LocalAddress
    entry_id: str | None
    changed_at: str
    back_to: str | None = None

    def __post_init__(self) -> None:
        check_id("role_id", self.role_id)
        check_optional_id("owner", self.owner)
        check_optional_id("previous", self.previous)
        check_member("cause", self.cause, OwnershipCause)
        check_local_address("by", self.by)
        check_optional_id("entry_id", self.entry_id)
        check_instant("changed_at", self.changed_at)
        check_optional_id("back_to", self.back_to)
        if self.owner == self.previous:
            raise InvalidField("owner and previous are the same")
        if self.back_to is not None and (
            self.cause is not OwnershipCause.HANDOFF or self.back_to == self.owner
        ):
            raise InvalidField("back_to is a handoff's, and names another seat")
        cause = self.cause
        if self.owner is None and cause not in (
            OwnershipCause.RELINQUISHED,
            OwnershipCause.OPERATOR,
        ):
            raise InvalidField(f"a {cause} change names an owner")
        if cause is OwnershipCause.RELINQUISHED and self.owner is not None:
            raise InvalidField("a relinquished role has no owner")
        if cause is OwnershipCause.DECLARED and self.previous is not None:
            raise InvalidField("a declared owner replaces no owner")
        if cause is OwnershipCause.HANDOFF and (
            self.previous is None or self.entry_id is None
        ):
            raise InvalidField("a handoff names the previous owner and its entry")
        operator_only = (OwnershipCause.DECLARED, OwnershipCause.OPERATOR)
        if cause in operator_only and not isinstance(self.by, OperatorAddress):
            raise InvalidField(f"a {cause} change is made by an operator")
        from_owner = (OwnershipCause.HANDOFF, OwnershipCause.RELINQUISHED)
        if cause in from_owner and (
            self.previous is None or self.by != LineAddress(self.previous)
        ):
            raise InvalidField(f"a {cause} change is made by the previous owner")
        if (
            cause is OwnershipCause.RECOVERY
            and isinstance(self.by, LineAddress)
            and self.by.line_id != self.owner
        ):
            raise InvalidField("a seat recovers a role only for itself")
        # The log has no address for the harness itself, so a failover names the
        # seat it made owner, and its cause and the entry it rests on say the
        # harness made it.
        if cause is OwnershipCause.FAILOVER and (
            self.previous is None
            or self.entry_id is None
            or self.by != LineAddress(str(self.owner))
        ):
            raise InvalidField(
                "a failover names the previous owner and its entry, and is recorded"
                " by the seat made owner"
            )
        if cause is OwnershipCause.RECOVERY and isinstance(self.by, AgentAddress):
            raise InvalidField("an external agent does not recover a role")


@dataclass(frozen=True, slots=True)
class RoleNoted:
    """An entry in a role's journal by one of its seats. A handoff or recovery entry
    is written by the current owner, a note by any seat. The daemon stamps both
    commits itself, read from ``HEAD``, so the stamp is observed and not claimed,
    and leaves one empty when it cannot read it."""

    role_id: str
    entry_id: str
    line_id: str
    kind: RoleNoteKind
    body: str
    workdir_commit: str
    daemon_commit: str
    noted_at: str

    def __post_init__(self) -> None:
        check_id("role_id", self.role_id)
        check_id("entry_id", self.entry_id)
        check_id("line_id", self.line_id)
        check_member("kind", self.kind, RoleNoteKind)
        check_text("body", self.body, MAX_ROLE_NOTE_BYTES)
        if not self.body:
            raise InvalidField("body must not be empty")
        check_commit("workdir_commit", self.workdir_commit)
        check_commit("daemon_commit", self.daemon_commit)
        check_instant("noted_at", self.noted_at)


MAX_BRIEF_FIELD_BYTES: Final = 4096
"""The largest text field of a standing brief."""
MAX_BRIEF_ARTIFACTS: Final = 32
"""The most artifact paths a standing brief names."""
MAX_BRIEF_PATH_BYTES: Final = 1024
"""The longest artifact path a standing brief names."""
MAX_BRIEF_BYTES: Final = 16 * 1024
"""The largest standing brief, its text fields and paths together, so every place
that shows a brief is bounded by one size whatever the fields hold."""


@dataclass(frozen=True, slots=True)
class BriefSet:
    """A line's standing brief, its current task, open decisions, artifact paths and
    next action, replacing its previous brief. **Task of 2026-10-29.** It carries a
    line's task across a new engine session and a change of a role's owner, which
    mail alone did not. The text is the line's own and untrusted. The daemon stamps
    both commits and the time itself, leaving a commit empty when it cannot read it.
    An artifact path is a single line of text, since every view shows it on one."""

    line_id: str
    task: str
    decisions: str
    artifacts: tuple[str, ...]
    next_action: str
    workdir_commit: str
    daemon_commit: str
    set_at: str
    workdir_dirty: str | None = None
    """**Review of 49236ad, item 4.** The SHA-256 of the worktree's ``git status``
    entries when the brief was set, each changed or untracked path with its status
    letters, or ``None`` when they could not be read or the brief predates the
    field. Edits inside a path already dirty do not change it."""

    def __post_init__(self) -> None:
        check_id("line_id", self.line_id)
        if (
            self.workdir_dirty is not None
            and DIGEST_PATTERN.fullmatch(self.workdir_dirty) is None
        ):
            raise InvalidField("workdir_dirty must be a SHA-256 digest in hex")
        for name, value in (
            ("task", self.task),
            ("decisions", self.decisions),
            ("next_action", self.next_action),
        ):
            check_text(name, value, MAX_BRIEF_FIELD_BYTES)
        if not self.task:
            raise InvalidField("task must not be empty")
        if len(self.artifacts) > MAX_BRIEF_ARTIFACTS:
            raise InvalidField(f"at most {MAX_BRIEF_ARTIFACTS} artifacts are named")
        for path in self.artifacts:
            check_text("artifact", path, MAX_BRIEF_PATH_BYTES)
            if not path or "\n" in path or "\r" in path:
                raise InvalidField("an artifact is a non-empty path on one line")
        size = sum(
            len(text.encode("utf-8"))
            for text in (self.task, self.decisions, self.next_action, *self.artifacts)
        )
        if size > MAX_BRIEF_BYTES:
            raise InvalidField(
                f"a brief is at most {MAX_BRIEF_BYTES} bytes, not {size}"
            )
        check_commit("workdir_commit", self.workdir_commit)
        check_commit("daemon_commit", self.daemon_commit)
        check_instant("set_at", self.set_at)


@dataclass(frozen=True, slots=True)
class BudgetStated:
    """What remains of a provider's plan, as an operator states it or an engine
    reports it at a plan limit, replacing the provider's earlier statement. An engine
    may name a window, whose snapshot is kept beside other unexpired windows. It is a
    snapshot with its time, never adjusted by later turns, since a turn's cost does
    not convert reliably to a plan's percentage."""

    provider: str
    remaining_percent: int | None
    resets_at: str | None
    source: BudgetSource
    note: str
    stated_at: str
    window: str | None = None

    def __post_init__(self) -> None:
        check_id("provider", self.provider)
        percent = self.remaining_percent
        if percent is not None and (
            type(percent) is not int or not 0 <= percent <= 100
        ):
            raise InvalidField("remaining_percent must be a whole number from 0 to 100")
        if self.resets_at is not None:
            check_instant("resets_at", self.resets_at)
        if percent is None and self.resets_at is None:
            raise InvalidField(
                "a budget states a remaining percentage, a reset or both"
            )
        check_member("source", self.source, BudgetSource)
        check_text("note", self.note, MAX_BUDGET_NOTE_BYTES)
        check_instant("stated_at", self.stated_at)
        check_optional_id("window", self.window)


@dataclass(frozen=True, slots=True)
class BudgetHandoffRequested:
    """The harness asked a role's owner to prepare a handoff after its provider
    budget crossed below the role threshold. A budget above the threshold re-arms it."""

    provider: str
    role_id: str
    remaining_percent: int
    threshold: int
    requested_at: str

    def __post_init__(self) -> None:
        check_id("provider", self.provider)
        check_id("role_id", self.role_id)
        if (
            type(self.remaining_percent) is not int
            or not 1 <= self.remaining_percent <= 100
        ):
            raise InvalidField("remaining_percent must be a whole number from 1 to 100")
        if type(self.threshold) is not int or not 0 <= self.threshold <= 100:
            raise InvalidField("threshold must be a whole number from 0 to 100")
        if self.remaining_percent >= self.threshold:
            raise InvalidField("remaining_percent is not below threshold")
        check_instant("requested_at", self.requested_at)


@dataclass(frozen=True, slots=True)
class LeaseAcquired:
    """A line took a lease the project declares, from ``acquired_at`` until
    ``expires``. **Task of 2026-10-31.** A lease is an event, so a restart keeps its
    holder and both times, and expiry stays its bound. Expiry maintenance records
    its release. Inventories enforce expiry even before maintenance. The state
    holds at most one lease for each name ever declared.

    A lease also ends without an event of its own, as applying another event ends
    it. ``line_session_cleared`` and ``line_rebound`` end every lease of their line,
    as the daemon ended them in memory before. ``ownership_changed`` from one seat to
    another passes the previous owner's leases to the new owner, keeping both
    times, so the role's resource stays guarded across a change of seat and the
    successor can release it. **Decided on 2026-10-31,** as ``ROLES.md`` records.

    **Round 14 task of 2026-11-01.** ``note`` is the holder's short account of what
    it holds the lease for, shown in the lease inventory, or ``None``, absent from
    the wire, when it gave none. **Rollback hazard.** A daemon older than the field
    refuses an event that gives it."""

    name: str
    line_id: str
    acquired_at: str
    expires: str
    note: str | None = None

    def __post_init__(self) -> None:
        check_id("name", self.name)
        check_id("line_id", self.line_id)
        check_instant("acquired_at", self.acquired_at)
        check_instant("expires", self.expires)
        if parse_due(self.expires) <= parse_due(self.acquired_at):
            raise InvalidField("a lease expires after it is acquired")
        if self.note is not None:
            check_text("note", self.note, MAX_LEASE_NOTE_BYTES)
            if not self.note.strip():
                raise InvalidField("note is empty")


@dataclass(frozen=True, slots=True)
class LeaseCapped:
    """Shorten a held lease in one durable event, preserving its holder and note.
    A past expiry remains recorded until expiry maintenance removes it."""

    name: str
    line_id: str
    expires: str

    def __post_init__(self) -> None:
        check_id("name", self.name)
        check_id("line_id", self.line_id)
        check_instant("expires", self.expires)


class LeaseEnd(StrEnum):
    """Why a lease ended, including observed expiry and a lowered reload limit.
    A removed declaration ends it as ``undeclared``."""

    RELEASED = "released"
    UNDECLARED = "undeclared"
    EXPIRED = "expired"
    LIMIT_LOWERED = "limit_lowered"


@dataclass(frozen=True, slots=True)
class LeaseReleased:
    """A line's lease ended before it expired, or a lease whose name the project no
    longer declares ended, expired or not. **Task of 2026-10-31.**"""

    name: str
    line_id: str
    cause: LeaseEnd

    def __post_init__(self) -> None:
        check_id("name", self.name)
        check_id("line_id", self.line_id)
        check_member("cause", self.cause, LeaseEnd)


MAX_RUN_ARGUMENTS: Final = 64
MAX_RUN_ARGUMENT_BYTES: Final = 1024
MAX_RUN_NOTE_BYTES: Final = 1024

MAX_RUN_TAIL_BYTES: Final = 2048
"""The most bytes of a failed run's output tail that ``run_ended`` keeps. **Task of
2026-11-05, item 2.** Enough for a traceback's last frames or a gate's failing step,
and small enough that a run that fails often does not swell the log."""


COVERAGE_NAMES: Final = (
    "passed",
    "failed",
    "skipped",
    "deselected",
    "xfailed",
    "xpassed",
    "errors",
    "warnings",
)
"""The counts of pytest's final line that a receipt keeps, in the order pytest and this
project print them. **Round 18, item 2.** A fixed list, so that no text of the output
reaches the log through a name, and ``error`` and ``errors`` are one name."""

MAX_COVERAGE_COUNT: Final = 10**9
"""The largest count kept. A suite that large is not this project's, and the bound
keeps a forged line of digits from growing the event."""


class RunStatus(StrEnum):
    """How a supervised run ended. ``exited`` and ``stopped`` come from the receipt
    its supervisor wrote, ``stopped`` when ``stop_run`` asked it to end. ``lost``
    means that its supervisor is gone without a receipt, or that its process
    identifier now belongs to another process, so how the command ended is
    unknown."""

    EXITED = "exited"
    STOPPED = "stopped"
    LOST = "lost"


def run_scope(line_id: str, role_id: str | None) -> tuple[str, str]:
    """Whose runs a run counts among. A seat's run is its role's, so a successor
    seat finds it, and any other line's run is its own."""
    return ("role", role_id) if role_id is not None else ("line", line_id)


@dataclass(frozen=True, slots=True)
class RunRegistryReloaded:
    """Operator audit of a validated run registry replacement."""

    operator_id: str
    previous_digest: str
    config_digest: str
    reloaded_at: str

    def __post_init__(self) -> None:
        check_id("operator_id", self.operator_id)
        for value in (self.previous_digest, self.config_digest):
            if DIGEST_PATTERN.fullmatch(value) is None:
                raise InvalidField("registry digest must be SHA-256")
        parse_due(self.reloaded_at)


@dataclass(frozen=True, slots=True)
class RunStarted:
    """The daemon started a project-declared command for a line under a supervisor,
    with the supervisor's process identifier and the start time the process table
    gives for it, which together tell the supervisor from a later process that
    reuses the identifier. **Task of 2026-10-31.** ``previous`` is the latest run of
    the same scope when this one started, or ``None`` for the first, so a run is
    started only by a line that has seen its predecessor's record.
    ``docs/architecture/RUNS.md`` is normative."""

    run_id: str
    line_id: str
    role_id: str | None
    previous: str | None
    command: str
    """The name the project file declares the command under."""
    argv: tuple[str, ...]
    workdir: str
    """The absolute working directory of the line, which holds the output file, and
    where the command runs unless ``checkout`` is given."""
    output_file: str
    """Where its output goes, relative to ``workdir``."""
    pid: int
    process_started: str
    started_at: str
    commit: str | None = None
    """**Round 14, item 1.** The full commit a commit command ran, which the daemon
    checked out for it, or ``None`` for a run in the line's working directory."""
    checkout: str | None = None
    """The absolute directory the command of a commit run ran in, the daemon's
    detached checkout of ``commit``, given exactly when ``commit`` is. ``workdir``
    then holds only the output file."""
    tree: str | None = None
    """**Round 16, item 5.** The SHA-256 ``readiness.tree_digest`` gave for the
    working directory as the run started, or ``None`` for a commit run, for a run
    recorded before the field, or where the tree could not be read. A later digest
    that differs says the run no longer covers the tree."""
    workdir_commit: str | None = None
    """**Round 16, item 3.** The commit ``HEAD`` named in the line's working
    directory when a run there started, read by the daemon from the checkout's own
    files, or ``None`` for a commit run, whose ``commit`` names what ran, and where it
    could not be read. It says nothing of uncommitted changes, which the command also
    ran with.

    **Review of 16de365. The worktree's own claim.** It is what the nearest ``.git``
    at or above the working directory says, and the line can write both. It can move
    ``HEAD`` with its own git where its sandbox lets it write the git directory, and
    where it works in a subdirectory of a checkout it can create a ``.git`` there
    naming any commit. Reading only a ``.git`` at the declared directory's root was
    considered and does not help, since the line can create one exactly there. So
    the receipt says the commit is the worktree's own ``HEAD``, which the line can
    move, and a reader who must know what ran starts a commit run, whose ``commit``
    the daemon checked out itself. It follows ``tree``, which main recorded first at
    ``STATE_VERSION`` 4, and raised the version to 5."""
    dirty_paths: int | None = None
    """**Round 18, item 2.** How many paths ``git status`` listed as changed or
    untracked in the working directory as the run started, so ``0`` is a clean tree
    and anything else is a run of uncommitted work, which ``workdir_commit`` alone
    cannot say. ``None`` for a commit run, whose checkout is the commit and holds
    nothing else, and where the status could not be read, which a receipt words as
    unknown and never as clean. Counted by the daemon, and like ``workdir_commit`` it
    describes what the daemon read and not what the line can change after."""
    admitted_by: str | None = None
    """**Round 18, item 1.** The operator whose override admitted this run while the
    machine status deferred runs, or ``None`` for a run the status allowed. It says the
    run started at a status the project defers runs at, by that operator's decision,
    which ``run_admitted`` records with its time and expiry."""
    content: str | None = None
    """**Round 19.** The SHA-256 ``readiness.content_digest`` gave for the working
    directory as the run started, the tracked content whether committed or not, or
    ``None`` for a commit run, for a run recorded before the field, or where the
    content could not be told. Where ``tree`` differs later and this does not, the
    run still covers the files, as after a commit of exactly the tree it ran."""
    authorization: str | None = None
    config_digest: str | None = None
    execution_dir: str | None = None
    main_commit: str | None = None
    main_tree: str | None = None
    interpreter: str | None = None
    main_dir: str | None = None

    snapshot: str | None = None
    snapshot_digest: str | None = None
    environment_names: str | None = None
    gate_path_digest: str | None = None
    gate_path_count: int | None = None

    def __post_init__(self) -> None:
        if (self.gate_path_digest is None) != (self.gate_path_count is None):
            raise InvalidField("gate PATH digest and count must be given together")
        if self.gate_path_digest is not None:
            if DIGEST_PATTERN.fullmatch(self.gate_path_digest) is None:
                raise InvalidField("gate_path_digest must be a SHA-256 digest")
            if (
                type(self.gate_path_count) is not int
                or not 0 <= self.gate_path_count <= 16384
            ):
                raise InvalidField("gate_path_count must be a bounded directory count")
        if self.environment_names is not None:
            check_text("environment_names", self.environment_names, 512)
            names = self.environment_names.split(",")
            if names != sorted(set(names)) or any(
                re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", name) is None for name in names
            ):
                raise InvalidField("environment_names must be sorted variable names")
        if (self.snapshot is None) != (self.snapshot_digest is None):
            raise InvalidField("snapshot path and digest must be given together")
        if self.snapshot is not None:
            check_text("snapshot", self.snapshot, MAX_TASK_PATH_BYTES)
            if not self.snapshot.startswith("/") or self.commit is not None:
                raise InvalidField("snapshot must be an absolute working tree run path")
            if DIGEST_PATTERN.fullmatch(self.snapshot_digest or "") is None:
                raise InvalidField("snapshot_digest must be a SHA-256 digest")
        check_id("run_id", self.run_id)
        for name in ("authorization", "execution_dir", "interpreter", "main_dir"):
            value = getattr(self, name)
            if value is not None:
                check_text(name, value, MAX_TASK_PATH_BYTES)
        for name in ("execution_dir", "interpreter", "main_dir"):
            value = getattr(self, name)
            if value is not None and not value.startswith("/"):
                raise InvalidField(f"{name} must be absolute")
        for name in ("config_digest", "main_tree"):
            value = getattr(self, name)
            if value is not None and DIGEST_PATTERN.fullmatch(value) is None:
                raise InvalidField(f"{name} must be a SHA-256 digest")
        if (
            self.main_commit is not None
            and COMMIT_PATTERN.fullmatch(self.main_commit) is None
        ):
            raise InvalidField("main_commit must be a full hexadecimal commit")
        if self.tree is not None and DIGEST_PATTERN.fullmatch(self.tree) is None:
            raise InvalidField("tree must be null or a SHA-256 digest in hex")
        if self.tree is not None and self.commit is not None:
            raise InvalidField("a commit run records no tree")
        if self.content is not None and (
            DIGEST_PATTERN.fullmatch(self.content) is None or self.commit is not None
        ):
            raise InvalidField(
                "content must be null or a SHA-256 digest in hex, and a commit run"
                " has none"
            )
        if self.dirty_paths is not None and (
            type(self.dirty_paths) is not int
            or not 0 <= self.dirty_paths < 2**31
            or self.commit is not None
        ):
            raise InvalidField(
                "dirty_paths must be null or a whole number, and a commit run has none"
            )
        check_optional_id("admitted_by", self.admitted_by)
        check_id("line_id", self.line_id)
        check_optional_id("role_id", self.role_id)
        check_optional_id("previous", self.previous)
        if self.commit is not None and COMMIT_PATTERN.fullmatch(self.commit) is None:
            raise InvalidField("commit must be null or a full hexadecimal commit")
        if self.workdir_commit is not None and (
            COMMIT_PATTERN.fullmatch(self.workdir_commit) is None
        ):
            raise InvalidField(
                "workdir_commit must be null or a full hexadecimal commit"
            )
        if self.workdir_commit is not None and self.commit is not None:
            raise InvalidField("workdir_commit is given only for a run in a worktree")
        if (self.commit is None) != (self.checkout is None):
            raise InvalidField("checkout is given exactly when commit is")
        if self.checkout is not None:
            check_text("checkout", self.checkout, MAX_TASK_PATH_BYTES)
            if not self.checkout.startswith("/"):
                raise InvalidField(f"checkout is not absolute: {self.checkout!r}")
        check_id("command", self.command)
        if not 0 < len(self.argv) <= MAX_RUN_ARGUMENTS:
            raise InvalidField(f"argv must hold 1 to {MAX_RUN_ARGUMENTS} arguments")
        for argument in self.argv:
            check_text("an argument", argument, MAX_RUN_ARGUMENT_BYTES)
        if not self.argv[0]:
            raise InvalidField("argv names no program")
        check_text("workdir", self.workdir, MAX_TASK_PATH_BYTES)
        if not self.workdir.startswith("/"):
            raise InvalidField(f"workdir is not absolute: {self.workdir!r}")
        check_text("output_file", self.output_file, MAX_TASK_PATH_BYTES)
        if type(self.pid) is not int or not 1 < self.pid < 2**31:
            raise InvalidField("pid must be a whole number above 1")
        check_instant("process_started", self.process_started)
        check_instant("started_at", self.started_at)


@dataclass(frozen=True, slots=True)
class RunEnded:
    """A supervised run ended, with its supervisor's receipt where one was found,
    the SHA-256 digest and size of its output file where the daemon could read it,
    and a note on what was found. **Task of 2026-10-31.**

    **Task of 2026-11-05, item 2.** ``output_tail`` is the last lines of a failed
    run's output, as ``runs.failure_tail`` cuts them, so a failure keeps its reason
    once the output file is gone or rewritten. It is the command's own output, which
    a writing line can shape, so it is untrusted data wherever it is shown. Null for
    a run that passed, for a lost run, and where the output could not be read."""

    run_id: str
    status: RunStatus
    exit_code: int | None
    output_digest: str | None
    output_bytes: int | None
    note: str
    ended_at: str
    output_tail: str | None = None
    coverage: tuple[tuple[str, int], ...] | None = None
    """**Round 18, item 2.** The counts the run's output ends with, as
    ``runs.gate_counts`` reads them from pytest's final line, each a name of
    ``COVERAGE_NAMES`` and a whole number, in the order the line gives them. They are
    the output's own claim, which a writing line can shape, as the note's summary is,
    and they are the numbers alone, so they carry no text. ``None`` where the output
    holds no final line or could not be read, and for a lost run, which has no
    result."""

    snapshot_integrity: str | None = None

    def __post_init__(self) -> None:
        if self.snapshot_integrity not in (
            None,
            "unchanged",
            "changed",
            "unverifiable",
        ):
            raise InvalidField("snapshot_integrity must name a verification outcome")
        check_id("run_id", self.run_id)
        if self.coverage is not None:
            seen: set[str] = set()
            for name, count in self.coverage:
                if name not in COVERAGE_NAMES or name in seen:
                    raise InvalidField(f"coverage names {name!r} twice or not at all")
                seen.add(name)
                if type(count) is not int or not 0 <= count <= MAX_COVERAGE_COUNT:
                    raise InvalidField(f"coverage count for {name} is not a count")
            if not self.coverage or self.status is RunStatus.LOST:
                raise InvalidField("coverage is given for a run that has a result")
        if self.output_tail is not None:
            check_text("output_tail", self.output_tail, MAX_RUN_TAIL_BYTES)
            if any(
                not character.isprintable() and character != "\n"
                for character in self.output_tail
            ):
                raise InvalidField(
                    "output_tail holds only printable characters and newlines"
                )
        check_member("status", self.status, RunStatus)
        code = self.exit_code
        if code is not None and (
            type(code) is not int or not -MAX_EXIT_CODE <= code < MAX_EXIT_CODE
        ):
            raise InvalidField("exit_code must be null or a 32-bit whole number")
        if self.status is RunStatus.LOST and code is not None:
            raise InvalidField("a lost run has no exit code")
        digest = self.output_digest
        if digest is not None and DIGEST_PATTERN.fullmatch(digest) is None:
            raise InvalidField("output_digest must be null or a SHA-256 hex digest")
        size = self.output_bytes
        if size is not None and (
            type(size) is not int or not 0 <= size <= MAX_TASK_OUTPUT_BYTES
        ):
            raise InvalidField("output_bytes must be null or a whole number")
        if digest is not None and size is None:
            raise InvalidField("output_digest is given with output_bytes")
        check_text("note", self.note, MAX_RUN_NOTE_BYTES)
        check_instant("ended_at", self.ended_at)


@dataclass(frozen=True, slots=True)
class CommitRunRefused:
    """A commit run's start failed in its checks or its checkout, which ran on the
    commit worker, so its scope starts no commit run for a cooldown after
    ``refused_at``. **Round 14, review of 1449c5c, C3.** A failed start recorded
    nothing before, so a line could repeat it without bound, each holding the
    worker for minutes. ``commitruns.REFUSED_COOLDOWN_SECONDS`` gives the cooldown,
    which is the reader's to apply, so the event holds the instant alone."""

    line_id: str
    role_id: str | None
    command: str
    commit: str
    reason: str
    refused_at: str

    def __post_init__(self) -> None:
        check_id("line_id", self.line_id)
        check_optional_id("role_id", self.role_id)
        check_id("command", self.command)
        if COMMIT_PATTERN.fullmatch(self.commit) is None:
            raise InvalidField("commit must be a full hexadecimal commit")
        check_text("reason", self.reason, MAX_RUN_NOTE_BYTES)
        check_instant("refused_at", self.refused_at)


class RunClearance(StrEnum):
    """Why a lost run no longer blocks its scope. ``empty`` means reconciliation
    found no process in its supervisor's process group or session, and ``operator``
    that an operator cleared it after inspection."""

    EMPTY = "empty"
    OPERATOR = "operator"


@dataclass(frozen=True, slots=True)
class RunCleared:
    """A lost run no longer blocks its scope, with the operator who cleared it where
    one did. **Task of 2026-10-31.** A lost run's command may still run, so its
    scope starts no other run until this is recorded."""

    run_id: str
    cause: RunClearance
    operator_id: str | None
    cleared_at: str

    def __post_init__(self) -> None:
        check_id("run_id", self.run_id)
        check_member("cause", self.cause, RunClearance)
        check_optional_id("operator_id", self.operator_id)
        if (self.operator_id is not None) != (self.cause is RunClearance.OPERATOR):
            raise InvalidField("operator_id is given exactly when an operator cleared")
        check_instant("cleared_at", self.cleared_at)


MAX_QUEUED_RUNS: Final = 8
"""The most runs that wait in the queue at once, and so the most lines with one.
**Round 17, item 1.** A line has one run at a time, so a queued run is also its one, and
the bound is the number of lines allowed to wait on the machine. Eight is the size of
the fleets this daemon is run for. The queue never grows past it, and a start that
would is refused with the queue's state, so no line waits unseen behind a full one."""

MAX_QUEUE_REASON_BYTES: Final = 512

DEFAULT_QUEUE_MAX_AGE_SECONDS: Final = 7200
"""How long a queued run may wait before it is dropped, by default. **Review of
883c00f, finding 1.** A queue without a bound lets a slot holder that keeps renewing,
or a machine status that never clears, hold a line's run and so its other starts
indefinitely. Two hours is eight runs, the queue's limit, of a quarter of an hour each,
which is about the length of the full gate, so the last of a full queue still starts,
and a wait longer than that means the slot or the machine is stuck and the line should
hear so and decide."""

MIN_QUEUE_MAX_AGE_SECONDS: Final = 60
MAX_QUEUE_MAX_AGE_SECONDS: Final = 86400
"""The bounds of the project's ``runs.queue_max_age_seconds``. A minute is the least
that outlasts one look of the queue, and a day is the longest a line's start is kept
without a person seeing it."""


class QueueEnd(StrEnum):
    """How a queued run left the queue. ``started`` means its run began, and
    ``dropped`` that it never will, with the reason in the event."""

    STARTED = "started"
    DROPPED = "dropped"


@dataclass(frozen=True, slots=True)
class RunQueued:
    """A line's start of a declared run waited, for a reason that passes, so the
    daemon keeps the start and begins it when nothing holds it back. **Round 17,
    item 1.** It holds what ``start_run`` needs to begin the run later, the command,
    the run the line had read as the latest, a commit for a commit command and the
    values of its parameters, and what the line's working directory was when it asked.
    ``arguments`` are the values as the line gave them, never the command as it will
    run, which is built again at the start from the project's declaration, so a
    command the file changed meanwhile runs as declared then.

    A start is dropped, with ``run_dequeued``, when the line can no longer be the one
    that asked, or its worktree is not the one it asked about, as ``workdir`` and
    ``workdir_commit`` say. **Porting note.** The queue is a map from a queue
    identifier to this record, ordered by arrival, so it is a bounded queue of plain
    records in any language."""

    queue_id: str
    line_id: str
    command: str
    previous: str | None
    commit: str | None
    arguments: tuple[tuple[str, str], ...]
    workdir: str
    workdir_commit: str | None
    queued_at: str
    reason: str
    content: str | None = None
    """**Round 19.** ``readiness.content_digest`` of the working directory as the
    start was queued, or ``None`` for a commit command, for an entry recorded before
    the field, or where the content could not be told. When ``HEAD`` moves and this
    is unchanged, ``run_retargeted`` keeps the start rather than dropping it."""

    def __post_init__(self) -> None:
        check_id("queue_id", self.queue_id)
        check_id("line_id", self.line_id)
        check_id("command", self.command)
        check_optional_id("previous", self.previous)
        if self.commit is not None and COMMIT_PATTERN.fullmatch(self.commit) is None:
            raise InvalidField("commit must be null or a full hexadecimal commit")
        if self.content is not None and (
            DIGEST_PATTERN.fullmatch(self.content) is None or self.commit is not None
        ):
            raise InvalidField(
                "content must be null or a SHA-256 digest in hex, and a commit"
                " command has none"
            )
        if len(self.arguments) > MAX_RUN_ARGUMENTS:
            raise InvalidField(f"at most {MAX_RUN_ARGUMENTS} arguments")
        names: set[str] = set()
        for name, value in self.arguments:
            check_id("argument name", name)
            check_text("argument value", value, MAX_RUN_ARGUMENT_BYTES)
            if name in names:
                raise InvalidField(f"argument {name} is given twice")
            names.add(name)
        if list(self.arguments) != sorted(self.arguments):
            raise InvalidField("arguments are not sorted by name")
        check_text("workdir", self.workdir, MAX_RUN_ARGUMENT_BYTES)
        if self.workdir_commit is not None and (
            COMMIT_PATTERN.fullmatch(self.workdir_commit) is None
        ):
            raise InvalidField("workdir_commit must be null or a full commit")
        check_instant("queued_at", self.queued_at)
        check_text("reason", self.reason, MAX_QUEUE_REASON_BYTES)


@dataclass(frozen=True, slots=True)
class RunDequeued:
    """A queued run left the queue, because its run started, with ``run_id``, or
    because it was dropped, with the reason the line is told. **Round 17, item 1.**
    The event of ``started`` follows the run's own ``run_started``, so a daemon that
    stopped between the two finds the line's latest run is not the one the queued
    start read, and drops the start instead of beginning a second run."""

    queue_id: str
    outcome: QueueEnd
    run_id: str | None
    reason: str
    at: str

    def __post_init__(self) -> None:
        check_id("queue_id", self.queue_id)
        check_member("outcome", self.outcome, QueueEnd)
        check_optional_id("run_id", self.run_id)
        if (self.run_id is not None) != (self.outcome is QueueEnd.STARTED):
            raise InvalidField("run_id is given exactly when the run started")
        check_text("reason", self.reason, MAX_QUEUE_REASON_BYTES)
        check_instant("at", self.at)


@dataclass(frozen=True, slots=True)
class RunRetargeted:
    """A queued run in a working directory now targets ``to_commit``, where it
    targeted ``from_commit``, since ``HEAD`` moved there and the content the run
    would test, ``content``, is the content it was queued for. **Round 19, at core's
    and ops' request.** The operator committed a line's uncommitted tree exactly,
    after memory pressure had held runs for hours, and every such start was dropped
    and lost its place. Both commits are recorded, so the receipt of the run that
    begins can be read against the commit it was asked for. ``from_commit`` is
    ``None`` where ``HEAD`` could not be read as the start was queued."""

    queue_id: str
    from_commit: str | None
    to_commit: str
    content: str
    at: str

    def __post_init__(self) -> None:
        check_id("queue_id", self.queue_id)
        if self.from_commit is not None and (
            COMMIT_PATTERN.fullmatch(self.from_commit) is None
        ):
            raise InvalidField("from_commit must be null or a full commit")
        if COMMIT_PATTERN.fullmatch(self.to_commit) is None:
            raise InvalidField("to_commit must be a full commit")
        if self.from_commit == self.to_commit:
            raise InvalidField("a retarget moves to another commit")
        if DIGEST_PATTERN.fullmatch(self.content) is None:
            raise InvalidField("content must be a SHA-256 digest in hex")
        check_instant("at", self.at)


MIN_ADMIT_SECONDS: Final = 60
DEFAULT_ADMIT_SECONDS: Final = 3600
MAX_ADMIT_SECONDS: Final = 14400
"""How long the operator's override of the machine status may last. **Round 18, item
1.** An hour by default, which holds several gates of a quarter of an hour each, and
four hours at most, since an override is a decision about one shared machine at one
time, and one that outlives the session in which it was made is a standing exemption
that nobody has looked at. A longer one is made again, which is one command."""

MAX_ADMIT_REASON_BYTES: Final = 512


@dataclass(frozen=True, slots=True)
class RunAdmitted:
    """The operator admitted runs while the machine status defers them, one at a time,
    until ``expires_at``. **Round 18, item 1.** On 2026-11-16 memory pressure from
    applications outside Dromon held every line's gate for hours, and the operator ran
    the gates by hand, which left no record and no limit. This is the operator's
    decision as the daemon's own record, with its time and its expiry, so a run that
    started under it says so and the override ends by itself.

    The override lifts the deferral at ``elevated`` and at a status that cannot be read,
    which counts as elevated. It never lifts ``critical``, where nothing starts. It
    admits one run at a time, any scope's, so a pressured machine carries one gate, and
    it leaves every other refusal and the project's slot as they are. A second
    ``run_admitted`` replaces the first, so the operator extends or shortens it by
    making another. **Porting note.** A single optional record in the state, replaced
    whole, and expiry is read from the clock, never recorded as an event of its own."""

    operator_id: str
    admitted_at: str
    expires_at: str
    reason: str

    def __post_init__(self) -> None:
        check_id("operator_id", self.operator_id)
        check_instant("admitted_at", self.admitted_at)
        check_instant("expires_at", self.expires_at)
        seconds = (
            parse_due(self.expires_at) - parse_due(self.admitted_at)
        ).total_seconds()
        if not MIN_ADMIT_SECONDS <= seconds <= MAX_ADMIT_SECONDS:
            raise InvalidField(
                f"an override lasts {MIN_ADMIT_SECONDS} to {MAX_ADMIT_SECONDS} seconds"
            )
        check_text("reason", self.reason, MAX_ADMIT_REASON_BYTES)


@dataclass(frozen=True, slots=True)
class RunAdmissionEnded:
    """The operator ended the override before it expired. **Round 18, item 1.** A run
    already admitted runs on, since only the operator decides to stop work."""

    operator_id: str
    ended_at: str

    def __post_init__(self) -> None:
        check_id("operator_id", self.operator_id)
        check_instant("ended_at", self.ended_at)


type Event = (
    LineCreated
    | LineStateChanged
    | LineConfigured
    | LineSession
    | LineSessionCleared
    | LineRebound
    | LineOverridden
    | ProjectOverridden
    | LineHeld
    | LineReleased
    | LineHibernated
    | LineAwakened
    | OperatorRegistered
    | OperatorInputRecorded
    | AgentRegistered
    | AgentRevoked
    | MessageSent
    | MessageReceived
    | MessageDelivered
    | MessageReturned
    | MessageUnconfirmed
    | MessageRead
    | MessageAcknowledged
    | MessagePrioritized
    | MessageCorrelated
    | TurnCorrelated
    | LineTurnEnded
    | DisclosureChecked
    | WakeRequested
    | WakeIssued
    | WakeScheduled
    | WakeWithdrawn
    | TaskNoted
    | TaskRecorded
    | RestartNoted
    | LineCostMarked
    | LineCostRecorded
    | ProcessesLeft
    | StopUnverified
    | WalkLimited
    | QuestionWithdrawn
    | QuestionSuperseded
    | ContextHandedOff
    | RoleDeclared
    | SeatBound
    | SeatUnbound
    | RoleRetired
    | LineRetired
    | RoleHeld
    | OwnershipChanged
    | RoleNoted
    | BriefSet
    | BudgetStated
    | BudgetHandoffRequested
    | LeaseAcquired
    | LeaseCapped
    | LeaseReleased
    | RunRegistryReloaded
    | RunStarted
    | RunEnded
    | RunCleared
    | CommitRunRefused
    | RunQueued
    | RunDequeued
    | RunRetargeted
    | RunAdmitted
    | RunAdmissionEnded
    | PeerDeclared
    | PeerRemoved
    | PeerKeyed
    | PeerOpened
)


# State records. They are frozen and replaced whole on change, so a shallow copy of the
# state maps is an independent snapshot.


@dataclass(frozen=True, slots=True)
class Line:
    engine: str
    strategy: str
    state: LineState
    config: str | None = None
    """The latest ``line_configured`` text, or ``None`` for the default."""
    sealed: tuple[SealedValue, ...] = ()
    """The values the latest ``line_configured`` sealed, which its text holds as
    ``dromon.sealed.SEALED_TEXT``."""
    engine_session: str | None = None
    """The engine session the line's next turn resumes, if one was recorded."""
    held_by: str | None = None
    """The question whose answer releases the line, while the line is held."""
    hold_cause: HoldCause | None = None
    """The cause its ``line_held`` recorded, while the line is held."""
    overrides: str | None = None
    """The latest ``line_overridden`` text, or ``None`` when nothing was overridden."""
    rebound: bool = False
    """Whether ``line_rebound``, rather than ``line_created``, set the current
    binding."""
    cost_mark: tuple[str, int] | None = None
    """The session and running cost total, in millionths of a dollar, of the line's
    latest ``line_cost_marked``."""
    left: ProcessesLeft | None = None
    """The line's latest ``processes_left``."""
    unverified: StopUnverified | None = None
    """The line's latest ``stop_unverified``."""
    handoff: str | None = None
    """Why the line's next turn starts a new engine session and is owed a context
    handoff, ``rebound`` or ``cleared``, until ``context_handed_off`` ends it."""
    hibernated: bool = False
    """Whether an operator hibernated the line, from ``line_hibernated`` until
    ``line_awakened``."""
    failed: bool = False
    """Whether the line's last turn failed and nothing has reached it since.
    **Round 14 task of 2026-11-01.** Set by a ``line_turn_ended`` that gives
    ``failed``, and cleared by one that does not, by a new message to the line, by
    ``line_released`` and by a restart note, the events at which the scheduler
    clears its own record, so a restarted daemon shows a failed line as failed."""
    last_failure: FailureCause | None = None
    """The cause of the line's latest failed turn, kept after ``failed`` clears so
    an operator can still ask why. **Round 15 follow-up of 2026-11-05.** ``None``
    when no turn failed, or when the latest failed one was logged before causes
    were, which ``line_status`` reads as unknown with ``failed``."""
    last_closing_reason: str | None = None
    last_failure_class: str | None = None
    """The class behind ``last_failure``, where one was recorded."""


@dataclass(frozen=True, slots=True)
class Agent:
    access: AgentAccess
    token_sha256: str
    """Empty for an agent admitted without a token."""
    revoked: bool = False


@dataclass(frozen=True, slots=True)
class Message:
    sender: Sender
    recipient: Address
    kind: MessageKind
    body: str
    choices: tuple[str, ...]
    reply_to: str | None
    delivered: bool = False
    read: bool = False
    acknowledged: bool = False
    status: QuestionStatus | None = None
    """The question's lifecycle, or ``None`` for a note."""
    answered_by: str | None = None
    superseded_by: str | None = None
    priority: bool = False
    """Whether ``message_prioritized`` marked the note as priority mail."""
    restart_note: bool = False
    """Whether ``restart_noted`` recorded the note, so its header can say so in the
    restarted daemon, which holds nothing else of the restart."""
    origin_id: str | None = None
    """The peer's own identifier for a message ``message_received`` recorded, or
    ``None`` for local mail."""
    returned: ReturnCode | None = None
    """Why ``message_returned`` took mail to a peer from its outbox, if it did."""
    unconfirmed: bool = False
    """Whether ``message_unconfirmed`` took mail to a peer from its outbox."""
    priority_asked: bool = False
    """Whether the peer that delivered the note asked for priority, as
    ``message_received`` records."""
    correlation: str | None = None
    """The key ``message_correlated`` gave the note, if any."""
    reported_ends_at_delivery: int | None = None
    """The recipient line's count of reported turn ends, ``State.reported_turn_ends``,
    when ``message_delivered`` was applied, or ``None`` until then and for mail to any
    other party. **Round 8 task of 2026-10-30.** A later count means that a turn of
    the line whose engine reported it ended after the message reached the line, which
    retires an own note from ``own_notes``, as ``dromon.mailbox.counts_own_note``
    says."""
    asks_reply: bool | None = None
    """What the note's ``message_sent`` said of asking a reply, or ``None``. For a
    correction it is whether it asks, true when the note it corrects asked or when
    its sender said true, so a correction never lowers an ask."""
    replied: bool = False
    """Whether the recipient has sent a reply naming this message. **Round 14 task
    of 2026-11-01.** Kept as the reply applies, so the unanswered count reads it
    without a scan of every message the log holds. It agrees with
    ``dromon.mailbox.replied_ids`` of the recipient by construction."""
    corrected_by: str | None = None
    """The first later note from the same sender to the same recipient that names
    this one with ``reply_to``, a correction, which closes this one for the
    recipient's unanswered count, or ``None``."""
    closed_reason: str | None = None
    """The reason the recipient gave when it acknowledged the message, or ``None``."""
    thread: str | None = None
    """The identifier of the first message of the thread this one belongs to, its
    own for a message that names no ``reply_to``, and its parent's thread otherwise.
    ``None`` only for a message the model made itself, which no reply names, and
    which ``thread_of`` reads as its own thread. **Round 15, item 2.**"""
    answered_in_thread: str | None = None
    """The recipient line's reply that closed this operator note by answering a
    later note of the same operator in the same thread, or ``None``. **Round 15,
    item 2.**"""


def thread_of(message_id: str, message: Message) -> str:
    """The thread ``message``, stored under ``message_id``, belongs to."""
    return message_id if message.thread is None else message.thread


def asks_reply_of(message: Message) -> bool:
    """Whether ``message`` asks its recipient for a reply, the rule
    ``dromon.mailbox.asks_reply`` gives the views. Kept here so that a correction can
    apply it to the note it corrects as the correction applies.

    **Round 14 review, M1, required by the operator on 2026-11-01.** A question and an
    issue always ask. A note asks when its sender said so. A sender's ``False`` is
    honoured only for a note to a line, since a line could otherwise send an operator
    a note whose body asks a decision and leave it out of the operator's unanswered
    count. Any other note asks unless it is itself a reply, as for a note whose
    sender said nothing."""
    if message.kind is not MessageKind.NOTE:
        return True
    if message.asks_reply is True:
        return True
    if message.asks_reply is False and isinstance(message.recipient, LineAddress):
        return False
    return message.reply_to is None


@dataclass(frozen=True, slots=True)
class Correlation:
    """The totals of one correlation key, from every ``turn_correlated`` that
    listed it. A turn's whole cost counts under each key it carried, so the totals
    of several keys may count one turn more than once, and ``shared_turns`` says how
    many of these turns carried more than one key."""

    turns: int = 0
    shared_turns: int = 0
    cost_micro_usd: int = 0
    """The sum of the known costs, held at ``MAX_COST_MICRO_USD``."""
    unknown_cost_turns: int = 0
    """The turns whose engine reported no cost, which may still have cost
    something."""


@dataclass(frozen=True, slots=True)
class LineCost:
    """A line's whole cost and turns, from every ``line_cost_recorded`` of the
    line, which no release resets. **Round 15, item 1.** Each sum is held at
    ``MAX_COST_MICRO_USD``."""

    turns: int = 0
    """The turns recorded, leaving out spends between turns."""
    between: int = 0
    """The spends between turns recorded, such as compactions outside a turn."""
    reported_micro_usd: int = 0
    """The sum of the costs the engine reported."""
    estimated_micro_usd: int = 0
    """The sum of the costs Dromon estimated from tokens."""
    unknown: int = 0
    """The turns and spends of unknown cost, which may still have cost something."""

    @property
    def total_micro_usd(self) -> int:
        return min(
            self.reported_micro_usd + self.estimated_micro_usd, MAX_COST_MICRO_USD
        )


@dataclass(frozen=True, slots=True)
class Peer:
    """A declared peer, as the latest ``peer_declared`` and ``peer_keyed`` left it."""

    transport: str
    policy: str
    token_sha256: str = ""
    """The digest of the token the peer presents, or empty when none is issued."""
    removed: bool = False
    scope: str = ""
    """Empty for a declared peer, or the ``peer_opened`` scope of an open one."""


@dataclass(frozen=True, slots=True)
class Wake:
    line_id: str
    message_id: str
    issued: bool


@dataclass(frozen=True, slots=True)
class ScheduledWake:
    """A line's pending scheduled wake, until its note is recorded."""

    message_id: str
    due: str
    note: str
    task_id: str | None = None


@dataclass(frozen=True, slots=True)
class Role:
    workdir: str
    handoff_seconds: int
    owner: str | None = None
    """The seat that may write the role's worktree, or ``None`` while it is vacant."""
    changed: OwnershipChanged | None = None
    """The role's latest ``ownership_changed``, which a former owner's next turn is
    told of."""
    seats: tuple[str, ...] = ()
    """The declared order of the role's seats, which a failover follows."""
    failover: FailoverPolicy = FailoverPolicy.AUTOMATIC
    handoff_below_percent: int = DEFAULT_HANDOFF_BELOW_PERCENT
    reviews: tuple[str, ...] = ()
    """The roles whose work this role reviews. **Round 15, item 5.**"""


@dataclass(frozen=True, slots=True)
class Seat:
    role_id: str
    may_own: bool


@dataclass(frozen=True, slots=True)
class Run:
    """A supervised run, with its end once ``run_ended`` records it, and for a lost
    run its clearance once ``run_cleared`` records it."""

    started: RunStarted
    ended: RunEnded | None = None
    cleared: RunCleared | None = None

    @property
    def blocks(self) -> bool:
        """Whether its scope may start no other run. An open run blocks, and so does
        a lost one until it is cleared, since its command may still run."""
        if self.ended is None:
            return True
        return self.ended.status is RunStatus.LOST and self.cleared is None


type RoleTerms = tuple[str, int, tuple[str, ...], FailoverPolicy, int, tuple[str, ...]]


def role_terms(role: Role | RoleDeclared) -> RoleTerms:
    """What a declaration of a role sets, so a declaration that changes none of it
    is known as such."""
    return (
        role.workdir,
        role.handoff_seconds,
        role.seats,
        role.failover,
        role.handoff_below_percent,
        role.reviews,
    )


@dataclass(frozen=True, slots=True)
class LineMail:
    """What a line's mail says of it without its content, read from the indexes
    ``State`` keeps as events apply. **Task of 2026-11-01.** ``asking`` is whether the
    line has a question open to an operator, ``unread`` how many messages to it it has
    not opened, its own notes left out and mail still waiting for delivery counted,
    and ``oldest_unread`` the first of those in log order."""

    asking: bool
    unread: int
    oldest_unread: str | None


@dataclass(slots=True)
class State:
    """Everything the event log records, keyed by identifier.

    Identifiers are never reused within their kind, even after a line stops or a
    question closes, so a resent event is rejected rather than applied twice.
    """

    lines: dict[str, Line] = field(default_factory=dict[str, Line])
    operators: set[str] = field(default_factory=set[str])
    messages: dict[str, Message] = field(default_factory=dict[str, Message])
    wakes: dict[str, Wake] = field(default_factory=dict[str, Wake])
    agents: dict[str, Agent] = field(default_factory=dict[str, Agent])
    project_overrides: str | None = None
    """The latest ``project_overridden`` text, or ``None``."""
    scheduled: dict[str, ScheduledWake] = field(
        default_factory=dict[str, ScheduledWake]
    )
    """Each line's pending scheduled wake, keyed by line. At most one per line."""
    fired_dues: dict[str, str] = field(default_factory=dict[str, str])
    """The due time of each scheduled wake that has fired, keyed by its note's message
    identifier, so a turn can say when the wake was due."""
    hold_questions: set[str] = field(default_factory=set[str])
    """Every question Dromon asked on a line's behalf when it held the line, so an
    operator's reply to one is not counted as mail the line must answer."""

    withdrawn_wakes: set[str] = field(default_factory=set[str])
    """The identifier of every withdrawn scheduled wake, which no later message,
    task note or scheduled wake may take, so a reply reference to it cannot reach
    another message. **Round 7 review, F1.**"""
    walk_limit: str = ""
    """The latest ``walk_limited`` note, empty when none is recorded."""
    roles: dict[str, Role] = field(default_factory=dict[str, Role])
    seats: dict[str, Seat] = field(default_factory=dict[str, Seat])
    """Each seat's binding, keyed by line. A line is a seat of at most one role."""
    role_entries: dict[str, RoleNoted] = field(default_factory=dict[str, RoleNoted])
    """Every role's journal entries, keyed by entry, in the order they were noted."""
    budgets: dict[str, BudgetStated] = field(default_factory=dict[str, BudgetStated])
    """Each provider's effective budget, the latest unwindowed statement or lowest
    remaining percentage among its unexpired engine windows, keyed by provider."""
    budget_windows: dict[str, dict[str, BudgetStated]] = field(
        default_factory=dict[str, dict[str, BudgetStated]]
    )
    """Each engine-reported provider window, keyed by provider and window, so a
    provider's visible budget is the most constrained unexpired window."""
    budget_handoffs: set[tuple[str, str]] = field(default_factory=set[tuple[str, str]])
    """Provider-role pairs whose owner has been asked to hand off after a low-budget
    crossing. Rebuilt from budget and request events; cleared only above threshold."""
    peers: dict[str, Peer] = field(default_factory=dict[str, Peer])
    """Every peer ever declared, keyed by peer, including removed ones."""
    received: dict[tuple[str, str], str] = field(
        default_factory=dict[tuple[str, str], str]
    )
    """The idempotency keys of ``message_received``, each peer and origin identifier
    with the local identifier it was given, in the order received. A key older than
    ``RECEIVED_KEY_HOURS`` is dropped when a later message is received, so the set is
    bounded by the mail of that window."""
    received_times: dict[tuple[str, str], datetime] = field(
        default_factory=dict[tuple[str, str], datetime]
    )
    """When each key in ``received`` was received, from its event."""
    outbox: dict[str, dict[str, None]] = field(
        default_factory=dict[str, dict[str, None]]
    )
    """Each peer's outbox, the mail to its parties neither delivered, returned nor
    unconfirmed, in the order sent. A peer with none has no entry. The inner maps are
    ordered sets."""
    waiting_from: dict[str, int] = field(default_factory=dict[str, int])
    """How many messages received from each peer are not yet delivered. A peer with
    none has no entry."""
    waiting_for: dict[LocalAddress, int] = field(
        default_factory=dict[LocalAddress, int]
    )
    """How many messages received from all peers each local party has not yet been
    delivered. A party with none has no entry."""
    correlations: dict[str, Correlation] = field(default_factory=dict[str, Correlation])
    """The totals of each correlation key, the key used least recently first, at most
    ``MAX_CORRELATIONS``."""
    disclosure_checks: dict[str, tuple[str, ...]] = field(
        default_factory=dict[str, tuple[str, ...]]
    )
    """When each line's checks against the disclosure list failed, or a tool refused
    its text, oldest first, at most ``MAX_DISCLOSURE_CHECKS`` times per line, for the
    rate limit."""
    disclosure_passes: dict[str, tuple[str, ...]] = field(
        default_factory=dict[str, tuple[str, ...]]
    )
    """When each line's ``check_disclosure`` calls passed, oldest first, at most
    ``MAX_DISCLOSURE_PASSES`` times per line. **Round 15 review, D1.**"""
    disclosure_sizes: dict[str, tuple[tuple[str, int], ...]] = field(
        default_factory=dict[str, tuple[tuple[str, int], ...]]
    )
    """When each line's ``check_disclosure`` calls ran and how many bytes each read,
    oldest first, at most ``MAX_DISCLOSURE_SIZES`` per line. **Round 15 review,
    D1.**"""
    task_records: dict[str, tuple[TaskRecorded, ...]] = field(
        default_factory=dict[str, tuple[TaskRecorded, ...]]
    )
    """Each line's latest background task ends, oldest first, at most
    ``MAX_TASK_RECORDS`` per line, which its role's seats read."""
    last_turn_commits: dict[str, str | None] = field(
        default_factory=dict[str, str | None]
    )
    """The worktree commit recorded as each line's latest turn ended."""
    turn_start_counts: dict[str, int] = field(default_factory=dict[str, int])
    """Each line's number of recorded turn starts, reconstructed from
    ``line_state_changed`` events to ``running``."""
    reported_turn_ends: dict[str, int] = field(default_factory=dict[str, int])
    """Each line's number of reported turn ends, reconstructed from the
    ``line_turn_ended`` events that are not ``unreported``. The daemon records the
    event however the turn ended, and a failed or held turn whose engine still
    returned a report counts. **Round 8 task of 2026-10-30.** Compared with a
    message's ``reported_ends_at_delivery``, it says whether such a turn ended after
    the message was delivered, from the order of events alone, so replay agrees.
    **Round 8 review, ON1.** A turn with no report is left out, because its engine may
    never have received the notes delivered into it."""
    role_change_turn_starts: dict[str, dict[str, int]] = field(
        default_factory=dict[str, dict[str, int]]
    )
    """Each seat's turn-start count when its role last changed owner. A turn counts
    toward its notice only if its end follows a greater count."""
    role_change_ended_turns: dict[str, set[str]] = field(
        default_factory=dict[str, set[str]]
    )
    """Seats that ended a turn started after each role's latest ownership change.
    The event order rebuilds this across a restart, so a role notice is repeated only
    if that seat has not ended a post-change turn."""

    briefs: dict[str, BriefSet] = field(default_factory=dict[str, BriefSet])
    """Each line's latest standing brief, keyed by line. A line with none has no
    entry."""
    mail_since_brief: dict[str, str] = field(default_factory=dict[str, str])
    """The newest message from an operator to each line sent after the line's latest
    ``brief_set``, keyed by line, or no entry when none was. **Task of 2026-10-30.**
    A turn that leads with the brief says so, since the task may have changed in
    that mail. Built from the order of events alone, so replay agrees."""

    requests: dict[tuple[str, str], dict[str, RequestedAct]] = field(
        default_factory=dict[tuple[str, str], dict[str, RequestedAct]]
    )
    """The keyed calls that acted, by party and tool, then by key, each with the
    event that recorded the act, the oldest first, at most
    ``MAX_REQUEST_KEYS_PER_PARTY`` for each party and tool. Replay rebuilds it from
    the events alone, so the bound holds after a restart as before it."""

    retired_roles: dict[str, RoleRetired] = field(
        default_factory=dict[str, RoleRetired]
    )
    """Every retired role, keyed by role, whose identifier is never declared again.
    Bounded by the roles ever declared. Round 10."""
    role_holders: dict[str, RoleHeld] = field(default_factory=dict[str, RoleHeld])
    """Each role's latest ``role_held``. A role with no entry is held by the file.
    Round 10."""
    leases: dict[str, LeaseAcquired] = field(default_factory=dict[str, LeaseAcquired])
    """Each lease by name, with its present holder, which may have expired. Task of
    2026-10-31."""
    runs: dict[str, Run] = field(default_factory=dict[str, Run])
    """Every supervised run, keyed by run, in the order started. Like messages they
    are kept, so a run identifier is never reused. Task of 2026-10-31."""
    latest_runs: dict[tuple[str, str], str] = field(
        default_factory=dict[tuple[str, str], str]
    )
    """Each scope's latest run, by ``run_scope``."""
    unread_mail: dict[str, dict[str, None]] = field(
        default_factory=dict[str, dict[str, None]]
    )
    """Each line's mail it has not opened, by the rule of ``LineMail.unread``, in log
    order. A line with none has no entry. The inner maps are ordered sets.
    **Task of 2026-11-01.** Another line's view of the line reads its count and its
    oldest here, so that ``line_status`` scans no messages. Every write of
    ``messages`` goes through ``_put_message``, which keeps it, so replay rebuilds it
    from the events alone."""
    open_asked: dict[str, dict[str, None]] = field(
        default_factory=dict[str, dict[str, None]]
    )
    """Each line's questions to an operator still open, in the order asked, kept by
    ``_put_message`` as ``unread_mail`` is. A line with none has no entry. The inner
    maps are ordered sets. **Task of 2026-11-01.**"""
    open_thread_notes: dict[str, dict[str, None]] = field(
        default_factory=dict[str, dict[str, None]]
    )
    """Each operator's notes to a line that are not yet answered, by
    ``_thread_key`` of line, operator and thread, in the order sent, kept by
    ``_put_message`` as ``unread_mail`` is. **Round 15, item 2.** A reply by the
    line to one of them closes the earlier ones of the same key, so the index lets
    a reply find them without scanning every message. Bounded by the unanswered
    operator notes."""
    retired_lines: dict[str, LineRetired] = field(
        default_factory=dict[str, LineRetired]
    )
    """Every retired line, keyed by line, each of which also stays in ``lines``.
    Bounded by the lines ever created. **Round 14, item 4.**"""
    commit_refusals: dict[tuple[str, str], CommitRunRefused] = field(
        default_factory=dict[tuple[str, str], CommitRunRefused]
    )
    """Each scope's latest refused commit run start, by ``run_scope``, bounded by
    the scopes. **Round 14, review of 1449c5c, C3.**"""
    line_costs: dict[str, LineCost] = field(default_factory=dict[str, LineCost])
    """Each line's whole cost and turns, from ``line_cost_recorded``, which no
    release resets. Bounded by the lines ever created. **Round 15, item 1.**"""
    queued_runs: dict[str, RunQueued] = field(default_factory=dict[str, RunQueued])
    queue_history: dict[str, RunQueued] = field(default_factory=dict[str, RunQueued])
    queue_ends: dict[str, RunDequeued] = field(default_factory=dict[str, RunDequeued])
    queue_retargets: dict[str, RunRetargeted] = field(
        default_factory=dict[str, RunRetargeted]
    )
    """The runs that wait to start, by queue identifier, oldest first, which is the
    order they start in. Bounded by ``MAX_QUEUED_RUNS``. **Round 17, item 1.**"""
    run_admission: RunAdmitted | None = None
    """The operator's override of the machine status, while one is recorded and not
    ended. It may be past its expiry, which the reader judges by the clock. At most one,
    so the state is bounded. **Round 18, item 1.**"""
    last_operator_input: str | None = None
    """Latest recorded operator input time, never inferred from message text."""

    def holder_of(self, role_id: str) -> RoleHolder:
        """What decides ``role_id``'s terms and seats now."""
        held = self.role_holders.get(role_id)
        return RoleHolder.FILE if held is None else held.holder

    def accepts_budget(self, budget: BudgetStated) -> bool:
        """Keep window observations ordered by observation time and reset generation.

        A delayed snapshot cannot recover an active low window. Unwindowed
        statements remain explicit overrides, subject to observation ordering.
        """
        stated = parse_due(budget.stated_at)
        windows = self.budget_windows.get(budget.provider, {})
        previous = (
            windows.get(budget.window)
            if budget.window is not None
            else self.budgets.get(budget.provider)
        )
        if budget.window is None:
            return all(
                parse_due(item.stated_at) <= stated
                for item in (*windows.values(), *((previous,) if previous else ()))
            )
        if budget.resets_at is not None and parse_due(budget.resets_at) <= stated:
            return False
        if previous is None:
            # A provider-wide statement also orders later window observations.
            previous = self.budgets.get(budget.provider) if not windows else None
        if previous is None:
            return True
        if parse_due(previous.stated_at) > stated:
            return False
        if previous.window == budget.window and previous.resets_at is not None:
            if budget.resets_at is None:
                return False
            if parse_due(budget.resets_at) < parse_due(previous.resets_at):
                return False
        return True

    def effective_budget(self, provider: str, now: datetime) -> BudgetStated | None:
        """The provider's latest unwindowed statement, or its lowest remaining
        window snapshot whose reset has not passed at ``now``. A provider with only
        expired window snapshots has no effective budget."""
        windows = self.budget_windows.get(provider)
        if windows is None:
            return self.budgets.get(provider)
        active = [
            budget
            for budget in windows.values()
            if budget.resets_at is None or now < parse_due(budget.resets_at)
        ]
        if not active:
            return None
        return min(
            active,
            key=lambda budget: (
                101 if budget.remaining_percent is None else budget.remaining_percent
            ),
        )

    def copy(self) -> "State":
        """Return an independent snapshot. The records are frozen, so maps suffice."""
        return State(
            dict(self.lines),
            set(self.operators),
            dict(self.messages),
            dict(self.wakes),
            dict(self.agents),
            self.project_overrides,
            dict(self.scheduled),
            dict(self.fired_dues),
            set(self.hold_questions),
            set(self.withdrawn_wakes),
            self.walk_limit,
            dict(self.roles),
            dict(self.seats),
            dict(self.role_entries),
            dict(self.budgets),
            {
                provider: dict(windows)
                for provider, windows in self.budget_windows.items()
            },
            set(self.budget_handoffs),
            dict(self.peers),
            dict(self.received),
            dict(self.received_times),
            {peer_id: dict(waiting) for peer_id, waiting in self.outbox.items()},
            dict(self.waiting_from),
            dict(self.waiting_for),
            dict(self.correlations),
            dict(self.disclosure_checks),
            dict(self.disclosure_passes),
            dict(self.disclosure_sizes),
            dict(self.task_records),
            dict(self.last_turn_commits),
            dict(self.turn_start_counts),
            dict(self.reported_turn_ends),
            {
                role_id: dict(line_counts)
                for role_id, line_counts in self.role_change_turn_starts.items()
            },
            {
                role_id: set(line_ids)
                for role_id, line_ids in self.role_change_ended_turns.items()
            },
            dict(self.briefs),
            dict(self.mail_since_brief),
            {slot: dict(acts) for slot, acts in self.requests.items()},
            dict(self.retired_roles),
            dict(self.role_holders),
            dict(self.leases),
            dict(self.runs),
            dict(self.latest_runs),
            {line_id: dict(mail) for line_id, mail in self.unread_mail.items()},
            {line_id: dict(asked) for line_id, asked in self.open_asked.items()},
            {key: dict(notes) for key, notes in self.open_thread_notes.items()},
            dict(self.retired_lines),
            dict(self.commit_refusals),
            dict(self.line_costs),
            dict(self.queued_runs),
            dict(self.queue_history),
            dict(self.queue_ends),
            dict(self.queue_retargets),
            self.run_admission,
            self.last_operator_input,
        )

    def line_mail(self, line_id: str) -> LineMail:
        """What ``line_id``'s mail says of it, from the indexes alone, so the cost
        does not grow with the messages the log holds."""
        unread = self.unread_mail.get(line_id, {})
        return LineMail(
            bool(self.open_asked.get(line_id)),
            len(unread),
            next(iter(unread), None),
        )

    def open_questions(self, operator_id: str) -> list[str]:
        """The open questions addressed to ``operator_id``, in the order asked."""
        operator = OperatorAddress(operator_id)
        return [
            message_id
            for message_id, m in self.messages.items()
            if m.recipient == operator and m.status is QuestionStatus.OPEN
        ]

    def check(self, event: Event) -> None:
        """Raise ``EventRejected`` unless ``event`` applies to this state.

        Never mutates, so a caller can check, persist and only then apply.
        """
        match event:
            case LineCreated():
                if event.line_id in self.lines:
                    raise EventRejected(f"line {event.line_id} exists")
            case LineStateChanged():
                self._check_line_state(event)
            case (
                LineConfigured()
                | LineSession()
                | LineSessionCleared()
                | LineOverridden()
            ):
                self._line(event.line_id)
            case ProjectOverridden():
                pass
            case LineRebound():
                line = self._line(event.line_id)
                if (line.engine, line.strategy) == (event.engine, event.strategy):
                    raise EventRejected(
                        f"line {event.line_id} already runs {event.engine} with the"
                        f" {event.strategy} strategy"
                    )
            case LineHeld():
                if self._line(event.line_id).held_by is not None:
                    raise EventRejected(f"line {event.line_id} is held")
                question = self._open_question(event.question_id)
                if question.sender != LineAddress(event.line_id):
                    raise EventRejected(
                        f"question {event.question_id} is not from line {event.line_id}"
                    )
            case LineReleased():
                if self._line(event.line_id).held_by is None:
                    raise EventRejected(f"line {event.line_id} is not held")
            case LineHibernated():
                if self._line(event.line_id).hibernated:
                    raise EventRejected(f"line {event.line_id} is hibernated")
            case LineAwakened():
                if not self._line(event.line_id).hibernated:
                    raise EventRejected(f"line {event.line_id} is not hibernated")
                self._check_not_retired(event.line_id)
            case LineRetired():
                self._check_line_retired(event)
            case OperatorRegistered():
                if event.operator_id in self.operators:
                    raise EventRejected(f"operator {event.operator_id} exists")
            case OperatorInputRecorded():
                pass
            case AgentRegistered():
                pass
            case AgentRevoked():
                agent = self.agents.get(event.agent_id)
                if agent is None or agent.revoked:
                    raise EventRejected(f"no agent {event.agent_id} to revoke")
            case MessageSent():
                self._check_message_sent(event)
                self._check_request(event)
            case MessageReceived():
                self._check_message_received(event)
            case MessageDelivered():
                message = self._message(event.message_id)
                if message.delivered:
                    raise EventRejected(f"message {event.message_id} was delivered")
                if message.returned is not None or message.unconfirmed:
                    raise EventRejected(
                        f"message {event.message_id} left its peer's outbox"
                    )
            case MessageReturned():
                self._check_outbox_end(event.message_id, event.note_id)
            case MessageUnconfirmed():
                self._check_outbox_end(event.message_id, event.note_id)
            case MessageAcknowledged():
                message = self._message(event.message_id)
                if not message.delivered:
                    raise EventRejected(f"message {event.message_id} was not delivered")
                if message.acknowledged:
                    raise EventRejected(f"message {event.message_id} was acknowledged")
            case MessageRead():
                message = self._message(event.message_id)
                if not message.delivered:
                    raise EventRejected(f"message {event.message_id} was not delivered")
                if message.read:
                    raise EventRejected(f"message {event.message_id} was read")
            case MessagePrioritized():
                self._check_prioritized(event)
            case MessageCorrelated():
                self._check_correlated(event)
            case LineTurnEnded():
                self._line(event.line_id)
                for message_id in event.retry_messages:
                    message = self._message(message_id)
                    if not message.delivered or message.recipient != LineAddress(
                        event.line_id
                    ):
                        raise EventRejected("retry mail must be delivered to this line")
            case TurnCorrelated() | DisclosureChecked() | TaskRecorded():
                self._line(event.line_id)
            case WakeRequested():
                self._check_wake_requested(event)
            case WakeIssued():
                self._check_wake_issued(event)
            case WakeScheduled():
                self._check_wake_scheduled(event)
                self._check_request(event)
            case WakeWithdrawn():
                self._line(event.line_id)
                pending = self.scheduled.get(event.line_id)
                if pending is None or pending.message_id != event.message_id:
                    raise EventRejected(
                        f"line {event.line_id} has no pending scheduled wake"
                        f" {event.message_id}"
                    )
            case TaskNoted():
                self._check_task_noted(event)
            case RestartNoted():
                self._check_noted(event.line_id, event.message_id)
            case LineCostMarked() | LineCostRecorded():
                self._line(event.line_id)
            case ProcessesLeft() | StopUnverified():
                self._line(event.line_id)
            case WalkLimited():
                pass
            case QuestionWithdrawn():
                self._open_question(event.message_id)
            case QuestionSuperseded():
                self._check_superseded(event)
            case ContextHandedOff():
                line = self._line(event.line_id)
                if line.handoff != event.cause:
                    raise EventRejected(
                        f"line {event.line_id} is owed no handoff for {event.cause}"
                    )
            case RoleDeclared():
                self._check_role_declared(event)
            case SeatBound():
                self._check_seat_bound(event)
            case SeatUnbound():
                self._check_seat_unbound(event)
            case RoleRetired():
                self._check_role_retired(event)
            case RoleHeld():
                self._role(event.role_id)
                self._require_party(event.by)
                if self.holder_of(event.role_id) is event.holder:
                    raise EventRejected(
                        f"role {event.role_id} is held by the {event.holder} already"
                    )
            case OwnershipChanged():
                self._check_ownership_changed(event)
            case RoleNoted():
                self._check_role_noted(event)
            case BriefSet():
                self._line(event.line_id)
            case BudgetStated():
                pass
            case BudgetHandoffRequested():
                role = self.roles.get(event.role_id)
                if role is None or role.owner is None:
                    raise EventRejected(f"role {event.role_id} has no owner")
                if role.handoff_below_percent != event.threshold:
                    raise EventRejected(
                        f"role {event.role_id} threshold changed before the"
                        " handoff request"
                    )
                budget = self.effective_budget(
                    event.provider, parse_due(event.requested_at)
                )
                if (
                    budget is None
                    or budget.remaining_percent != event.remaining_percent
                ):
                    raise EventRejected(
                        f"provider {event.provider} budget changed before the"
                        " handoff request"
                    )
                key = (event.provider, event.role_id)
                if key in self.budget_handoffs:
                    raise EventRejected(
                        f"role {event.role_id} was already asked at this budget"
                        " crossing"
                    )
            case LeaseAcquired():
                self._line(event.line_id)
                held = self.leases.get(event.name)
                if held is not None and parse_due(held.expires) > parse_due(
                    event.acquired_at
                ):
                    raise EventRejected(
                        f"lease {event.name} is held by line {held.line_id} until"
                        f" {held.expires}"
                    )
            case LeaseCapped():
                held = self.leases.get(event.name)
                if held is None or held.line_id != event.line_id:
                    raise EventRejected(
                        f"line {event.line_id} holds no lease {event.name}"
                    )
                if not (
                    parse_due(held.acquired_at)
                    < parse_due(event.expires)
                    < parse_due(held.expires)
                ):
                    raise EventRejected("a lease cap must shorten its duration")
            case LeaseReleased():
                held = self.leases.get(event.name)
                if held is None or held.line_id != event.line_id:
                    raise EventRejected(
                        f"line {event.line_id} holds no lease {event.name}"
                    )
            case RunRegistryReloaded():
                if event.operator_id not in self.operators:
                    raise EventRejected(f"no operator {event.operator_id}")
            case RunStarted():
                self._check_run_started(event)
            case RunEnded():
                run = self.runs.get(event.run_id)
                if run is None:
                    raise EventRejected(f"no run {event.run_id}")
                if run.ended is not None:
                    raise EventRejected(f"run {event.run_id} has ended")
            case RunCleared():
                run = self.runs.get(event.run_id)
                if run is None:
                    raise EventRejected(f"no run {event.run_id}")
                if run.ended is None or run.ended.status is not RunStatus.LOST:
                    raise EventRejected(f"run {event.run_id} is not lost")
                if run.cleared is not None:
                    raise EventRejected(f"run {event.run_id} is cleared already")
                if (
                    event.operator_id is not None
                    and event.operator_id not in self.operators
                ):
                    raise EventRejected(f"no operator {event.operator_id}")
            case CommitRunRefused():
                self._live_line(event.line_id)
                seat = self.seats.get(event.line_id)
                if event.role_id != (None if seat is None else seat.role_id):
                    raise EventRejected(
                        f"line {event.line_id}'s refused start belongs to its own scope"
                    )
            case RunQueued():
                self._live_line(event.line_id)
                if event.queue_id in self.queued_runs or event.queue_id in self.runs:
                    raise EventRejected(f"{event.queue_id} is in use")
                if any(q.line_id == event.line_id for q in self.queued_runs.values()):
                    raise EventRejected(
                        f"line {event.line_id} has a queued run already"
                    )
                if len(self.queued_runs) >= MAX_QUEUED_RUNS:
                    raise EventRejected(
                        f"the queue holds {MAX_QUEUED_RUNS} runs, which is its limit"
                    )
            case RunDequeued():
                if event.queue_id not in self.queued_runs:
                    raise EventRejected(f"no queued run {event.queue_id}")
                if event.run_id is not None and event.run_id not in self.runs:
                    raise EventRejected(f"no run {event.run_id}")
            case RunRetargeted():
                queued = self.queued_runs.get(event.queue_id)
                if queued is None:
                    raise EventRejected(f"no queued run {event.queue_id}")
                if queued.commit is not None:
                    raise EventRejected(
                        f"{event.queue_id} is a commit command, which names its commit"
                    )
                if queued.workdir_commit != event.from_commit:
                    raise EventRejected(
                        f"{event.queue_id} targets {queued.workdir_commit}, not"
                        f" {event.from_commit}"
                    )
                if queued.content != event.content:
                    raise EventRejected(
                        f"{event.queue_id} was queued for other content, so it is"
                        " dropped rather than retargeted"
                    )
            case RunAdmitted():
                if event.operator_id not in self.operators:
                    raise EventRejected(f"no operator {event.operator_id}")
            case RunAdmissionEnded():
                if event.operator_id not in self.operators:
                    raise EventRejected(f"no operator {event.operator_id}")
                if self.run_admission is None:
                    raise EventRejected("no override of the machine status is recorded")
            case PeerDeclared():
                peer = self.peers.get(event.peer_id)
                if (
                    peer is not None
                    and not peer.removed
                    and (peer.transport, peer.policy) == (event.transport, event.policy)
                ):
                    raise EventRejected(f"peer {event.peer_id} is declared as that")
            case PeerRemoved():
                self._peer(event.peer_id)
            case PeerKeyed():
                peer = self._peer(event.peer_id)
                if peer.scope:
                    raise EventRejected(
                        f"peer {event.peer_id} is open, and an open peer has no token"
                    )
                if not event.token_sha256 and not peer.token_sha256:
                    raise EventRejected(f"peer {event.peer_id} has no token to revoke")
            case PeerOpened():
                peer = self.peers.get(event.peer_id)
                if peer is not None and not peer.removed:
                    raise EventRejected(
                        f"peer {event.peer_id} is "
                        + ("open already" if peer.scope else "declared")
                    )
            case _:
                assert_never(event)

    def apply(self, event: Event) -> None:
        """Check ``event``, then apply it. A rejection leaves the state unchanged."""
        self.check(event)
        match event:
            case LineCreated():
                self.lines[event.line_id] = Line(
                    event.engine, event.strategy, LineState.IDLE
                )
            case LineStateChanged():
                line = self.lines[event.line_id]
                self.lines[event.line_id] = replace(line, state=event.state)
                if event.state is LineState.RUNNING:
                    self.turn_start_counts[event.line_id] = (
                        self.turn_start_counts.get(event.line_id, 0) + 1
                    )
            case LineConfigured():
                line = self.lines[event.line_id]
                self.lines[event.line_id] = replace(
                    line, config=event.config, sealed=event.sealed
                )
            case LineHeld():
                line = self.lines[event.line_id]
                self.lines[event.line_id] = replace(
                    line, held_by=event.question_id, hold_cause=event.cause
                )
                self.hold_questions.add(event.question_id)
            case LineReleased():
                line = self.lines[event.line_id]
                self.lines[event.line_id] = replace(
                    line, held_by=None, hold_cause=None, failed=False
                )
            case LineHibernated():
                line = self.lines[event.line_id]
                self.lines[event.line_id] = replace(line, hibernated=True)
            case LineAwakened():
                line = self.lines[event.line_id]
                self.lines[event.line_id] = replace(line, hibernated=False)
            case LineRetired():
                self.retired_lines[event.line_id] = event
            case LineSession():
                line = self.lines[event.line_id]
                self.lines[event.line_id] = replace(
                    line, engine_session=event.engine_session
                )
            case LineSessionCleared():
                line = self.lines[event.line_id]
                self.lines[event.line_id] = replace(
                    line, engine_session=None, handoff="cleared"
                )
                self._end_leases(event.line_id)
            case LineRebound():
                line = self.lines[event.line_id]
                self.lines[event.line_id] = replace(
                    line,
                    engine=event.engine,
                    strategy=event.strategy,
                    engine_session=None,
                    rebound=True,
                    handoff="rebound",
                )
                self._end_leases(event.line_id)
            case ContextHandedOff():
                line = self.lines[event.line_id]
                self.lines[event.line_id] = replace(line, handoff=None)
            case LineOverridden():
                line = self.lines[event.line_id]
                self.lines[event.line_id] = replace(line, overrides=event.overrides)
            case ProjectOverridden():
                self.project_overrides = event.overrides
            case OperatorRegistered():
                self.operators.add(event.operator_id)
            case OperatorInputRecorded():
                self.last_operator_input = max(
                    self.last_operator_input or event.at, event.at
                )
            case AgentRegistered():
                self.agents[event.agent_id] = Agent(event.access, event.token_sha256)
            case AgentRevoked():
                agent = self.agents[event.agent_id]
                self.agents[event.agent_id] = replace(agent, revoked=True)
            case MessageSent():
                self._apply_message_sent(event)
                self._remember_request(event)
                if isinstance(event.sender, OperatorAddress) and isinstance(
                    event.recipient, LineAddress
                ):
                    self.mail_since_brief[event.recipient.line_id] = event.message_id
            case MessageReceived():
                self._apply_message_received(event)
            case MessageDelivered():
                message = self.messages[event.message_id]
                ends = (
                    self.reported_turn_ends.get(message.recipient.line_id, 0)
                    if isinstance(message.recipient, LineAddress)
                    else None
                )
                self._put_message(
                    event.message_id,
                    replace(message, delivered=True, reported_ends_at_delivery=ends),
                )
                if isinstance(message.sender, RemoteAddress) and not isinstance(
                    message.recipient, RemoteAddress
                ):
                    _decrement(self.waiting_from, message.sender.peer_id)
                    _decrement(self.waiting_for, message.recipient)
                self._leave_outbox(event.message_id, message)
            case MessageReturned():
                message = self.messages[event.message_id]
                self._put_message(
                    event.message_id, replace(message, returned=event.code)
                )
                self._leave_outbox(event.message_id, message)
                self._note_end(
                    message,
                    event.note_id,
                    returned_note(event.message_id, message.recipient, event.code),
                )
            case MessageUnconfirmed():
                message = self.messages[event.message_id]
                self._put_message(event.message_id, replace(message, unconfirmed=True))
                self._leave_outbox(event.message_id, message)
                self._note_end(
                    message,
                    event.note_id,
                    unconfirmed_note(event.message_id, message.recipient),
                )
            case MessageRead():
                message = self.messages[event.message_id]
                self._put_message(event.message_id, replace(message, read=True))
            case MessageAcknowledged():
                message = self.messages[event.message_id]
                if message.sender == HARNESS:
                    for provider, role_id in tuple(self.budget_handoffs):
                        if (
                            message.body.startswith(
                                "Dromon asks you to prepare a handoff of role "
                                f"{role_id} to "
                            )
                            and f"since its provider {provider}'s stated budget is "
                            in message.body
                        ):
                            self.budget_handoffs.discard((provider, role_id))
                self._put_message(
                    event.message_id,
                    replace(message, acknowledged=True, closed_reason=event.reason),
                )
            case MessagePrioritized():
                message = self.messages[event.message_id]
                self._put_message(event.message_id, replace(message, priority=True))
            case MessageCorrelated():
                message = self.messages[event.message_id]
                self._put_message(
                    event.message_id, replace(message, correlation=event.key)
                )
            case TurnCorrelated():
                self._total_correlated(event)
            case LineTurnEnded():
                self.last_turn_commits[event.line_id] = event.workdir_commit
                line = self.lines[event.line_id]
                if event.failed is True:
                    self.lines[event.line_id] = replace(
                        line,
                        failed=event.recoverable is not True,
                        last_failure=event.failure,
                        last_failure_class=event.failure_class,
                        last_closing_reason=event.closing_reason,
                    )
                elif line.failed:
                    self.lines[event.line_id] = replace(line, failed=False)
                for message_id in event.retry_messages:
                    message = self.messages[message_id]
                    self._put_message(
                        message_id,
                        replace(
                            message, delivered=False, reported_ends_at_delivery=None
                        ),
                    )
                    if isinstance(message.sender, RemoteAddress):
                        peer_id = message.sender.peer_id
                        self.waiting_from[peer_id] = (
                            self.waiting_from.get(peer_id, 0) + 1
                        )
                        self.waiting_for[LineAddress(event.line_id)] = (
                            self.waiting_for.get(LineAddress(event.line_id), 0) + 1
                        )
                if event.unreported is None:
                    self.reported_turn_ends[event.line_id] = (
                        self.reported_turn_ends.get(event.line_id, 0) + 1
                    )
                seat = self.seats.get(event.line_id)
                if (
                    seat is not None
                    and self.roles[seat.role_id].changed is not None
                    and self.turn_start_counts.get(event.line_id, 0)
                    > self.role_change_turn_starts.get(seat.role_id, {}).get(
                        event.line_id, 0
                    )
                ):
                    self.role_change_ended_turns.setdefault(seat.role_id, set()).add(
                        event.line_id
                    )
            case TaskRecorded():
                records = self.task_records.get(event.line_id, ())
                self.task_records[event.line_id] = (*records, event)[-MAX_TASK_RECORDS:]
            case DisclosureChecked():
                # Task of 2026-11-05, item 1. Only a failure counts against the
                # limit, so a check that passed is recorded and keeps no time here. A
                # log from before that task replays with its passes no longer
                # counted, which only widens the window. Round 15 review, D1. A pass
                # now keeps its time under its own limit, and a check that read bytes
                # keeps their count. A log from before the field has no sizes, which
                # only widens the byte window.
                if event.matched_lines > 0:
                    times = self.disclosure_checks.get(event.line_id, ())
                    self.disclosure_checks[event.line_id] = (
                        *times,
                        event.checked_at,
                    )[-MAX_DISCLOSURE_CHECKS:]
                else:
                    passes = self.disclosure_passes.get(event.line_id, ())
                    self.disclosure_passes[event.line_id] = (
                        *passes,
                        event.checked_at,
                    )[-MAX_DISCLOSURE_PASSES:]
                if event.checked_bytes is not None:
                    sizes = self.disclosure_sizes.get(event.line_id, ())
                    self.disclosure_sizes[event.line_id] = (
                        *sizes,
                        (event.checked_at, event.checked_bytes),
                    )[-MAX_DISCLOSURE_SIZES:]
            case WakeRequested():
                self.wakes[event.wake_id] = Wake(
                    event.line_id, event.message_id, issued=False
                )
            case WakeIssued():
                wake = self.wakes[event.wake_id]
                self.wakes[event.wake_id] = replace(wake, issued=True)
            case WakeScheduled():
                self.scheduled[event.line_id] = ScheduledWake(
                    event.message_id, event.due, event.note, event.task_id
                )
                self._remember_request(event)
            case WakeWithdrawn():
                del self.scheduled[event.line_id]
                self.withdrawn_wakes.add(event.message_id)
            case LineCostRecorded():
                self._total_cost(event)
            case LineCostMarked():
                line = self.lines[event.line_id]
                self.lines[event.line_id] = replace(
                    line, cost_mark=(event.engine_session, event.total_micro_usd)
                )
            case ProcessesLeft():
                line = self.lines[event.line_id]
                self.lines[event.line_id] = replace(line, left=event)
            case StopUnverified():
                line = self.lines[event.line_id]
                self.lines[event.line_id] = replace(line, unverified=event)
            case WalkLimited():
                self.walk_limit = event.note
            case TaskNoted():
                pending = self.scheduled.get(event.line_id)
                if (
                    pending is not None
                    and pending.task_id is not None
                    and pending.task_id == event.task_id
                ):
                    del self.scheduled[event.line_id]
                    self.withdrawn_wakes.add(pending.message_id)
                address = LineAddress(event.line_id)
                self._put_message(
                    event.message_id,
                    Message(
                        address,
                        address,
                        MessageKind.NOTE,
                        event.body,
                        (),
                        None,
                    ),
                )
            case RestartNoted():
                address = LineAddress(event.line_id)
                self._put_message(
                    event.message_id,
                    Message(
                        address,
                        address,
                        MessageKind.NOTE,
                        event.body,
                        (),
                        None,
                        restart_note=True,
                    ),
                )
            case QuestionWithdrawn():
                self._close(event.message_id, QuestionStatus.WITHDRAWN)
            case QuestionSuperseded():
                self._close(
                    event.message_id,
                    QuestionStatus.SUPERSEDED,
                    superseded_by=event.superseded_by,
                )
            case RoleDeclared():
                role = self.roles.get(event.role_id)
                self.roles[event.role_id] = (
                    Role(
                        event.workdir,
                        event.handoff_seconds,
                        seats=event.seats,
                        failover=event.failover,
                        handoff_below_percent=event.handoff_below_percent,
                        reviews=event.reviews,
                    )
                    if role is None
                    else replace(
                        role,
                        workdir=event.workdir,
                        handoff_seconds=event.handoff_seconds,
                        seats=event.seats,
                        failover=event.failover,
                        handoff_below_percent=event.handoff_below_percent,
                        reviews=event.reviews,
                    )
                )
            case SeatBound():
                self.seats[event.line_id] = Seat(event.role_id, event.may_own)
                if (
                    self.roles[event.role_id].changed is not None
                    and event.role_id in self.role_change_turn_starts
                ):
                    self.role_change_turn_starts[event.role_id][event.line_id] = (
                        self.turn_start_counts.get(event.line_id, 0)
                    )
            case SeatUnbound():
                del self.seats[event.line_id]
                self.role_change_turn_starts.get(event.role_id, {}).pop(
                    event.line_id, None
                )
                self.role_change_ended_turns.get(event.role_id, set()).discard(
                    event.line_id
                )
            case RoleRetired():
                del self.roles[event.role_id]
                self.role_change_turn_starts.pop(event.role_id, None)
                self.role_change_ended_turns.pop(event.role_id, None)
                self.role_holders.pop(event.role_id, None)
                self.retired_roles[event.role_id] = event
            case RoleHeld():
                self.role_holders[event.role_id] = event
            case OwnershipChanged():
                role = self.roles[event.role_id]
                self.roles[event.role_id] = replace(
                    role, owner=event.owner, changed=event
                )
                self.role_change_turn_starts[event.role_id] = {
                    line_id: self.turn_start_counts.get(line_id, 0)
                    for line_id, seat in self.seats.items()
                    if seat.role_id == event.role_id
                }
                self.role_change_ended_turns[event.role_id] = set()
                if event.previous is not None and event.owner is not None:
                    for name, lease in list(self.leases.items()):
                        if lease.line_id == event.previous:
                            self.leases[name] = replace(lease, line_id=event.owner)
            case RoleNoted():
                self.role_entries[event.entry_id] = event
            case BriefSet():
                self.briefs[event.line_id] = event
                self.mail_since_brief.pop(event.line_id, None)
            case BudgetStated():
                if not self.accepts_budget(event):
                    return
                if event.window is None:
                    self.budget_windows.pop(event.provider, None)
                    self.budgets[event.provider] = event
                else:
                    windows = self.budget_windows.setdefault(event.provider, {})
                    stated = parse_due(event.stated_at)
                    for name, budget in tuple(windows.items()):
                        if (
                            budget.resets_at is not None
                            and parse_due(budget.resets_at) <= stated
                        ):
                            del windows[name]
                    windows[event.window] = event
                    self.budgets[event.provider] = min(
                        windows.values(),
                        key=lambda budget: (
                            101
                            if budget.remaining_percent is None
                            else budget.remaining_percent
                        ),
                    )
                current = self.effective_budget(
                    event.provider, parse_due(event.stated_at)
                )
                if current is not None and current.remaining_percent is not None:
                    for role_id, role in self.roles.items():
                        if current.remaining_percent > role.handoff_below_percent:
                            self.budget_handoffs.discard((event.provider, role_id))
            case BudgetHandoffRequested():
                self.budget_handoffs.add((event.provider, event.role_id))
            case LeaseAcquired():
                self.leases[event.name] = event
            case LeaseCapped():
                self.leases[event.name] = replace(
                    self.leases[event.name], expires=event.expires
                )
            case LeaseReleased():
                del self.leases[event.name]
            case RunRegistryReloaded():
                pass
            case RunStarted():
                self.runs[event.run_id] = Run(event)
                self.latest_runs[run_scope(event.line_id, event.role_id)] = event.run_id
            case RunEnded():
                run = self.runs[event.run_id]
                self.runs[event.run_id] = replace(run, ended=event)
            case RunCleared():
                run = self.runs[event.run_id]
                self.runs[event.run_id] = replace(run, cleared=event)
            case CommitRunRefused():
                scope = run_scope(event.line_id, event.role_id)
                self.commit_refusals[scope] = event
            case RunQueued():
                self.queued_runs[event.queue_id] = event
            case RunDequeued():
                self.queue_history[event.queue_id] = self.queued_runs.pop(
                    event.queue_id
                )
                self.queue_ends[event.queue_id] = event
                if len(self.queue_history) > 4:
                    oldest = next(iter(self.queue_history))
                    del self.queue_history[oldest]
                    del self.queue_ends[oldest]
                    self.queue_retargets.pop(oldest, None)
            case RunRetargeted():
                self.queue_retargets[event.queue_id] = event
                queued = self.queued_runs[event.queue_id]
                self.queued_runs[event.queue_id] = replace(
                    queued, workdir_commit=event.to_commit
                )
            case RunAdmitted():
                self.run_admission = event
            case RunAdmissionEnded():
                self.run_admission = None
            case PeerDeclared():
                peer = self.peers.get(event.peer_id)
                # A declared table replaces an open peer of its name whole, so its
                # own policy governs from then on.
                self.peers[event.peer_id] = (
                    Peer(event.transport, event.policy)
                    if peer is None or peer.removed or peer.scope
                    else replace(peer, transport=event.transport, policy=event.policy)
                )
            case PeerRemoved():
                peer = self.peers[event.peer_id]
                self.peers[event.peer_id] = replace(peer, token_sha256="", removed=True)
            case PeerKeyed():
                peer = self.peers[event.peer_id]
                self.peers[event.peer_id] = replace(
                    peer, token_sha256=event.token_sha256
                )
            case PeerOpened():
                self.peers[event.peer_id] = Peer(
                    "unix" if event.scope == "local" else "tls", "", scope=event.scope
                )
            case _:
                assert_never(event)

    def _end_leases(self, line_id: str) -> None:
        for name in [n for n, lease in self.leases.items() if lease.line_id == line_id]:
            del self.leases[name]

    def _check_run_started(self, event: RunStarted) -> None:
        """A run is started once, for a line, under its role if the line is a seat,
        by the role's owner, while no run of its scope blocks, and naming the
        scope's latest run as ``previous``. A lost run blocks until it is cleared."""
        if event.run_id in self.runs:
            raise EventRejected(f"run {event.run_id} exists")
        self._live_line(event.line_id)
        seat = self.seats.get(event.line_id)
        role_id = None if seat is None else seat.role_id
        if event.role_id != role_id:
            raise EventRejected(
                f"line {event.line_id}'s run belongs to"
                f" {'no role' if role_id is None else f'role {role_id}'}"
            )
        if role_id is not None and self.roles[role_id].owner != event.line_id:
            raise EventRejected(f"line {event.line_id} does not own role {role_id}")
        latest = self.latest_runs.get(run_scope(event.line_id, event.role_id))
        if latest is not None and self.runs[latest].ended is None:
            raise EventRejected(f"run {latest} has not ended")
        if latest is not None and self.runs[latest].blocks:
            raise EventRejected(f"run {latest} is lost and not cleared")
        if event.previous != latest:
            raise EventRejected(
                f"the latest run is {latest or 'none'}, not {event.previous or 'none'}"
            )

    # Lookups that turn a missing identifier into a rejection.

    def _peer(self, peer_id: str) -> Peer:
        """A declared peer that is not removed."""
        peer = self.peers.get(peer_id)
        if peer is None or peer.removed:
            raise EventRejected(f"no peer {peer_id}")
        return peer

    def _line(self, line_id: str) -> Line:
        line = self.lines.get(line_id)
        if line is None:
            raise EventRejected(f"no line {line_id}")
        return line

    def _live_line(self, line_id: str) -> Line:
        line = self._line(line_id)
        if line.state is LineState.STOPPED:
            raise EventRejected(f"line {line_id} is stopped")
        return line

    def _require_party(self, address: Address) -> None:
        match address:
            case LineAddress():
                self._line(address.line_id)
            case OperatorAddress():
                if address.operator_id not in self.operators:
                    raise EventRejected(f"no operator {address.operator_id}")
            case AgentAddress():
                agent = self.agents.get(address.agent_id)
                if agent is None or agent.revoked:
                    raise EventRejected(f"no agent {address.agent_id}")
            case RemoteAddress():
                # The remote party's existence is the peer's to check.
                self._peer(address.peer_id)
            case _:
                assert_never(address)

    def _message(self, message_id: str) -> Message:
        message = self.messages.get(message_id)
        if message is None:
            raise EventRejected(f"no message {message_id}")
        return message

    def _open_question(self, message_id: str) -> Message:
        message = self._message(message_id)
        if message.kind is not MessageKind.QUESTION:
            raise EventRejected(f"message {message_id} is not a question")
        if message.status is not QuestionStatus.OPEN:
            raise EventRejected(f"question {message_id} is {message.status}")
        return message

    # Per-event checks.

    def _check_line_state(self, event: LineStateChanged) -> None:
        line = self._line(event.line_id)
        if (line.state, event.state) not in LINE_TRANSITIONS:
            raise EventRejected(
                f"line {event.line_id} cannot go from {line.state} to {event.state}"
            )
        if event.state is LineState.RUNNING:
            self._check_not_retired(event.line_id)

    def _check_not_retired(self, line_id: str) -> None:
        retired = self.retired_lines.get(line_id)
        if retired is not None:
            raise EventRejected(
                f"line {line_id} was retired by {retired.by} at {retired.retired_at}"
            )

    def _check_line_retired(self, event: LineRetired) -> None:
        line = self._line(event.line_id)
        self._require_party(event.by)
        self._check_not_retired(event.line_id)
        if line.state is LineState.RUNNING:
            raise EventRejected(
                f"line {event.line_id} is in a turn, so it is retired once the turn"
                " ends"
            )
        if not line.hibernated:
            raise EventRejected(
                f"line {event.line_id} is hibernated before it is retired"
            )
        seat = self.seats.get(event.line_id)
        if seat is not None:
            raise EventRejected(
                f"line {event.line_id} is a seat of role {seat.role_id}, which is"
                " unbound before it is retired"
            )

    def _reserver(self, message_id: str) -> str | None:
        """The line whose pending scheduled wake reserves ``message_id``, if any."""
        for line_id, pending in self.scheduled.items():
            if pending.message_id == message_id:
                return line_id
        return None

    def _is_firing(self, event: MessageSent) -> bool:
        """Whether ``event`` is the note of its sender's pending scheduled wake, which
        clears the wake when it applies."""
        if not isinstance(event.sender, LineAddress) or event.sender != event.recipient:
            return False
        pending = self.scheduled.get(event.sender.line_id)
        return (
            pending is not None
            and pending.message_id == event.message_id
            and event.kind is MessageKind.NOTE
            and event.body in (pending.note, WITHHELD_WAKE_NOTE)
            and event.reply_to is None
        )

    def _check_message_sent(self, event: MessageSent) -> None:
        if event.message_id in self.messages:
            raise EventRejected(f"message {event.message_id} exists")
        self._check_withdrawn(event.message_id)
        if isinstance(event.sender, RemoteAddress):
            raise EventRejected("mail from a peer is recorded by message_received")
        if isinstance(event.sender, HarnessAddress):
            self._check_harness_note(event)
        if isinstance(event.recipient, RemoteAddress):
            # The daemon's outbound policy is checked before the append, since it is
            # configuration rather than log. The log holds what replay needs.
            if event.kind is not MessageKind.NOTE:
                raise EventRejected("only notes go to a peer")
            peer_id = event.recipient.peer_id
            if len(self.outbox.get(peer_id, {})) >= MAX_OUTBOX:
                raise EventRejected(
                    f"{MAX_OUTBOX} messages already wait for peer {peer_id}"
                )
        if not isinstance(event.sender, HarnessAddress):
            self._require_party(event.sender)
        self._require_party(event.recipient)
        if isinstance(event.recipient, LineAddress):
            # Round 14, item 4. A retired line starts no turn, so no turn of it would
            # receive the mail.
            self._check_not_retired(event.recipient.line_id)
        firing = self._is_firing(event)
        # Decided by the operator on 2026-10-27. A line may send itself a note, for a
        # note to a later turn or to test a tool. No operator or agent may, since no
        # turn of theirs would receive it.
        if event.sender == event.recipient and not isinstance(
            event.sender, LineAddress
        ):
            raise EventRejected(f"{event.sender} cannot message itself")
        reserver = self._reserver(event.message_id)
        if reserver is not None and not firing:
            raise EventRejected(
                f"message {event.message_id} is reserved by line {reserver}'s"
                " scheduled wake"
            )
        if event.kind is MessageKind.QUESTION:
            if not isinstance(event.sender, LineAddress):
                raise EventRejected("only a line asks a question")
            if not isinstance(event.recipient, OperatorAddress):
                raise EventRejected("a question is addressed to an operator")
            self._live_line(event.sender.line_id)
        if event.kind is MessageKind.ISSUE:
            if not isinstance(event.sender, LineAddress):
                raise EventRejected("only a line raises an issue")
            if not isinstance(event.recipient, OperatorAddress):
                raise EventRejected("an issue is raised with an operator")
            if event.reply_to is not None or event.choices:
                raise EventRejected("an issue opens a thread, and has no choices")
            self._check_issue_limits(event.sender.line_id)
        if event.reply_to is not None:
            self._check_reply(event, event.reply_to)

    def _check_issue_limits(self, line_id: str) -> None:
        """Bound a line's open issues and issue rate using replayed message order."""
        sender = LineAddress(line_id)
        replies = {
            (message.sender, message.reply_to)
            for message in self.messages.values()
            if message.reply_to is not None
        }
        open_issues = sum(
            message.kind is MessageKind.ISSUE
            and message.sender == sender
            and not message.acknowledged
            and (message.recipient, message_id) not in replies
            for message_id, message in self.messages.items()
        )
        if open_issues >= MAX_OPEN_ISSUES_PER_LINE:
            raise EventRejected(
                f"at most {MAX_OPEN_ISSUES_PER_LINE} issues may remain open;"
                " wait for an operator reply or acknowledgment"
            )
        recent = [
            message for message in self.messages.values() if message.sender == sender
        ][-(ISSUE_RATE_WINDOW_MESSAGES - 1) :]
        issue_count = sum(message.kind is MessageKind.ISSUE for message in recent)
        if issue_count >= MAX_ISSUES_PER_LINE_IN_WINDOW:
            raise EventRejected(
                f"at most {MAX_ISSUES_PER_LINE_IN_WINDOW} issues are allowed in"
                f" {ISSUE_RATE_WINDOW_MESSAGES} sent messages; wait for a reply"
            )

    def _check_harness_note(self, event: MessageSent) -> None:
        """The harness sends notes on its own account to a line or an operator of
        this daemon. It asks nothing and answers nothing, since no party writes to
        it, and it sends nothing to a peer, whose envelope would carry an address the
        peer could not answer."""
        if event.kind is not MessageKind.NOTE:
            raise EventRejected("the harness sends only notes")
        if event.reply_to is not None:
            raise EventRejected("the harness replies to nothing")
        if not isinstance(event.recipient, LineAddress | OperatorAddress):
            raise EventRejected("the harness writes only to a line or an operator")

    def _check_message_received(self, event: MessageReceived) -> None:
        if event.message_id in self.messages:
            raise EventRejected(f"message {event.message_id} exists")
        self._check_withdrawn(event.message_id)
        reserver = self._reserver(event.message_id)
        if reserver is not None:
            raise EventRejected(
                f"message {event.message_id} is reserved by line {reserver}'s"
                " scheduled wake"
            )
        peer_id = event.sender.peer_id
        self._peer(peer_id)
        earlier = self.received.get((peer_id, event.origin_id))
        if earlier is not None:
            raise EventRejected(
                f"peer {peer_id} delivered {event.origin_id} before, as {earlier}"
            )
        self._require_party(event.recipient)
        if event.reply_to is not None:
            parent = self._message(event.reply_to)
            if (parent.sender, parent.recipient) != (event.recipient, event.sender):
                raise EventRejected(
                    f"a reply to {event.reply_to} must go from {parent.recipient}"
                    f" to {parent.sender}"
                )

    def _check_outbox_end(self, message_id: str, note_id: str | None) -> None:
        """Mail may leave its peer's outbox once, by delivery, return or expiry. A
        line sender is owed a note under ``note_id``, a new identifier, and any other
        sender is not."""
        message = self._message(message_id)
        if not isinstance(message.recipient, RemoteAddress):
            raise EventRejected(f"message {message_id} is not to a peer")
        if message.delivered or message.returned is not None or message.unconfirmed:
            raise EventRejected(f"message {message_id} left its peer's outbox")
        if not isinstance(message.sender, LineAddress):
            if note_id is not None:
                raise EventRejected(f"{message.sender} is not a line, so has no note")
            return
        if note_id is None:
            raise EventRejected(f"line {message.sender} is owed a note")
        if note_id in self.messages:
            raise EventRejected(f"message {note_id} exists")
        self._check_withdrawn(note_id)
        reserver = self._reserver(note_id)
        if reserver is not None:
            raise EventRejected(
                f"message {note_id} is reserved by line {reserver}'s scheduled wake"
            )

    def _check_prioritized(self, event: MessagePrioritized) -> None:
        message = self._message(event.message_id)
        if message.priority:
            raise EventRejected(f"message {event.message_id} is priority mail")
        if message.kind is not MessageKind.NOTE:
            raise EventRejected(f"message {event.message_id} is not a note")
        recipient = message.recipient
        if isinstance(recipient, RemoteAddress):
            # Mail to a peer's line is marked while it waits in the outbox, so the
            # forwarder's envelope asks the peer for priority.
            if message.returned is not None or message.unconfirmed:
                raise EventRejected(f"message {event.message_id} left its outbox")
            recipient = recipient.party
        if not isinstance(recipient, LineAddress):
            raise EventRejected(f"message {event.message_id} is not to a line")
        if message.delivered:
            raise EventRejected(f"message {event.message_id} was delivered")

    def _check_correlated(self, event: MessageCorrelated) -> None:
        message = self._message(event.message_id)
        if message.correlation is not None:
            raise EventRejected(f"message {event.message_id} has a correlation key")
        if not isinstance(message.sender, AgentAddress):
            raise EventRejected(f"message {event.message_id} is not from an agent")
        if message.kind is not MessageKind.NOTE:
            raise EventRejected(f"message {event.message_id} is not a note")
        if not isinstance(message.recipient, LineAddress):
            raise EventRejected(f"message {event.message_id} is not to a line")
        if message.delivered:
            raise EventRejected(f"message {event.message_id} was delivered")

    def _total_cost(self, event: LineCostRecorded) -> None:
        """Add one turn or spend to its line's whole cost."""
        total = self.line_costs.get(event.line_id, LineCost())
        known = event.cost_micro_usd
        reported = known if known is not None and event.estimated is None else 0
        estimated = known if known is not None and event.estimated is True else 0
        self.line_costs[event.line_id] = LineCost(
            total.turns + (0 if event.between else 1),
            total.between + (1 if event.between else 0),
            min(total.reported_micro_usd + reported, MAX_COST_MICRO_USD),
            min(total.estimated_micro_usd + estimated, MAX_COST_MICRO_USD),
            total.unknown + (1 if known is None or event.partial else 0),
        )

    def _total_correlated(self, event: TurnCorrelated) -> None:
        """Add a turn to each key it lists, moving each to the most recent end, and
        drop the keys used least recently beyond ``MAX_CORRELATIONS``."""
        shared = 1 if event.key_count > 1 else 0
        known = event.cost_micro_usd
        for key in event.keys:
            total = self.correlations.pop(key, Correlation())
            self.correlations[key] = Correlation(
                total.turns + 1,
                total.shared_turns + shared,
                min(total.cost_micro_usd + (known or 0), MAX_COST_MICRO_USD),
                total.unknown_cost_turns + (1 if known is None else 0),
            )
        # Bounded by MAX_TURN_KEYS, the most keys one event can add. The order is the
        # dictionary's insertion order, a porting hazard, since a Rust port needs an
        # ordered map to drop the same keys on replay.
        while len(self.correlations) > MAX_CORRELATIONS:
            del self.correlations[next(iter(self.correlations))]

    def _check_reply(self, event: MessageSent, reply_to: str) -> None:
        """A reply goes back from the parent's recipient to its sender. **Round 14
        task of 2026-11-01.** A note may also name a note its own sender sent to the
        same recipient, as a correction of it, which closes the earlier one for the
        recipient's unanswered count."""
        parent = self._message(reply_to)
        reply = (parent.sender, parent.recipient) == (event.recipient, event.sender)
        correction = (parent.sender, parent.recipient) == (
            event.sender,
            event.recipient,
        )
        if not reply and not correction:
            raise EventRejected(
                f"a reply to {reply_to} must go from {parent.recipient}"
                f" to {parent.sender}, or correct it from {parent.sender}"
                f" to {parent.recipient}"
            )
        if not reply:
            if parent.kind is not MessageKind.NOTE or event.kind is not (
                MessageKind.NOTE
            ):
                raise EventRejected(f"only a note corrects a note, and {reply_to}")
            return
        if parent.kind is MessageKind.QUESTION:
            if parent.status is not QuestionStatus.OPEN:
                raise EventRejected(f"question {reply_to} is {parent.status}")
            if event.kind is MessageKind.QUESTION:
                raise EventRejected(f"an answer to {reply_to} cannot be a question")

    def _check_wake_requested(self, event: WakeRequested) -> None:
        if event.wake_id in self.wakes:
            raise EventRejected(f"wake {event.wake_id} exists")
        self._live_line(event.line_id)
        message = self._message(event.message_id)
        if message.recipient != LineAddress(event.line_id):
            raise EventRejected(
                f"message {event.message_id} is not for line {event.line_id}"
            )

    def _check_wake_issued(self, event: WakeIssued) -> None:
        wake = self.wakes.get(event.wake_id)
        if wake is None:
            raise EventRejected(f"no wake {event.wake_id}")
        if wake.issued:
            raise EventRejected(f"wake {event.wake_id} was issued")
        line = self._line(wake.line_id)
        if line.state is not LineState.IDLE:
            raise EventRejected(f"line {wake.line_id} is {line.state}, not idle")

    def _check_withdrawn(self, message_id: str) -> None:
        if message_id in self.withdrawn_wakes:
            raise EventRejected(
                f"message {message_id} was the identifier of a withdrawn wake"
            )

    def _check_wake_scheduled(self, event: WakeScheduled) -> None:
        self._line(event.line_id)
        if event.message_id in self.messages:
            raise EventRejected(f"message {event.message_id} exists")
        self._check_withdrawn(event.message_id)
        reserver = self._reserver(event.message_id)
        if reserver is not None and reserver != event.line_id:
            raise EventRejected(
                f"message {event.message_id} is reserved by line {reserver}'s"
                " scheduled wake"
            )

    def _check_request(self, event: RequestedAct) -> None:
        """A keyed act needs a party that may hold keys, and a key its party and tool
        have not kept, since a call that repeats a kept key repeats its result and
        records nothing. The harness and the wake that fires never give a key."""
        if event.request is None:
            return
        if isinstance(event, MessageSent) and isinstance(event.sender, HarnessAddress):
            raise EventRejected("the harness gives no request key")
        if isinstance(event, MessageSent) and self._is_firing(event):
            raise EventRejected("a firing wake gives no request key")
        slot = request_slot(event)
        if event.request.key in self.requests.get(slot, {}):
            party, tool = slot
            raise EventRejected(
                f"request key {event.request.key!r} of {party} for {tool} acted before"
            )

    def _remember_request(self, event: RequestedAct) -> None:
        """Keep ``event`` as the act of its request key, forgetting the oldest key of
        its party and tool beyond ``MAX_REQUEST_KEYS_PER_PARTY``."""
        if event.request is None:
            return
        acts = self.requests.setdefault(request_slot(event), {})
        acts[event.request.key] = event
        while len(acts) > MAX_REQUEST_KEYS_PER_PARTY:
            del acts[next(iter(acts))]

    def _check_task_noted(self, event: TaskNoted) -> None:
        self._check_noted(event.line_id, event.message_id)

    def _check_noted(self, line_id: str, message_id: str) -> None:
        """A note the daemon records from a line to itself needs the line, and a
        new identifier that no scheduled wake reserves or withdrew."""
        self._line(line_id)
        if message_id in self.messages:
            raise EventRejected(f"message {message_id} exists")
        self._check_withdrawn(message_id)
        reserver = self._reserver(message_id)
        if reserver is not None:
            raise EventRejected(
                f"message {message_id} is reserved by line {reserver}'s scheduled wake"
            )

    def _check_superseded(self, event: QuestionSuperseded) -> None:
        old = self._open_question(event.message_id)
        if event.superseded_by == event.message_id:
            raise EventRejected(f"question {event.message_id} cannot supersede itself")
        new = self._open_question(event.superseded_by)
        if new.sender != old.sender:
            raise EventRejected(
                f"question {event.superseded_by} is from another line than"
                f" {event.message_id}"
            )

    def _role(self, role_id: str) -> Role:
        role = self.roles.get(role_id)
        if role is None:
            raise EventRejected(f"no role {role_id}")
        return role

    def _seat(self, line_id: str, role_id: str) -> Seat:
        """The seat ``line_id`` holds in ``role_id``, or a rejection."""
        seat = self.seats.get(line_id)
        if seat is None or seat.role_id != role_id:
            raise EventRejected(f"line {line_id} is not a seat of role {role_id}")
        return seat

    def _check_role_declared(self, event: RoleDeclared) -> None:
        retired = self.retired_roles.get(event.role_id)
        if retired is not None:
            raise EventRejected(
                f"role {event.role_id} was retired by {retired.by} at"
                f" {retired.retired_at}, and a role identifier is never declared again"
            )
        role = self.roles.get(event.role_id)
        if role is None:
            return
        if role_terms(role) == role_terms(event):
            raise EventRejected(f"role {event.role_id} is declared so already")
        if role.workdir != event.workdir and role.owner is not None:
            raise EventRejected(
                f"role {event.role_id} changes its worktree only while vacant,"
                f" and {role.owner} owns it"
            )

    def _check_seat_bound(self, event: SeatBound) -> None:
        self._line(event.line_id)
        self._check_not_retired(event.line_id)
        role = self._role(event.role_id)
        seat = self.seats.get(event.line_id)
        if seat is not None and seat.role_id != event.role_id:
            raise EventRejected(
                f"line {event.line_id} is a seat of role {seat.role_id}"
            )
        if seat is not None and seat.may_own == event.may_own:
            raise EventRejected(
                f"line {event.line_id} is bound to role {event.role_id} so already"
            )
        if not event.may_own and role.owner == event.line_id:
            raise EventRejected(
                f"line {event.line_id} owns role {event.role_id}, so it must give"
                " the role up before it can be barred from owning it"
            )

    def _check_seat_unbound(self, event: SeatUnbound) -> None:
        role = self._role(event.role_id)
        self._seat(event.line_id, event.role_id)
        if role.owner == event.line_id:
            raise EventRejected(
                f"line {event.line_id} owns role {event.role_id}, so the role is"
                " vacated or handed over before the seat is unbound"
            )

    def _check_role_retired(self, event: RoleRetired) -> None:
        role = self._role(event.role_id)
        self._require_party(event.by)
        if role.owner is not None:
            raise EventRejected(
                f"role {event.role_id} is owned by {role.owner}, so it is vacated or"
                " handed over before it is retired"
            )
        bound = sorted(
            line for line, seat in self.seats.items() if seat.role_id == event.role_id
        )
        if bound:
            raise EventRejected(
                f"role {event.role_id} still has seats {', '.join(bound)}, which are"
                " unbound before it is retired"
            )

    def _check_ownership_changed(self, event: OwnershipChanged) -> None:
        role = self._role(event.role_id)
        if role.owner != event.previous:
            raise EventRejected(
                f"role {event.role_id} is owned by {role.owner or 'no seat'},"
                f" not {event.previous or 'no seat'}"
            )
        self._require_party(event.by)
        if isinstance(event.by, LineAddress):
            self._seat(event.by.line_id, event.role_id)
        if event.owner is not None:
            if not self._seat(event.owner, event.role_id).may_own:
                raise EventRejected(
                    f"line {event.owner} may not own role {event.role_id}"
                )
            self._live_line(event.owner)
        if (
            event.back_to is not None
            and not self._seat(event.back_to, event.role_id).may_own
        ):
            raise EventRejected(
                f"line {event.back_to} may not own role {event.role_id}"
            )
        if event.entry_id is not None:
            entry = self.role_entries.get(event.entry_id)
            if entry is None or entry.role_id != event.role_id:
                raise EventRejected(
                    f"role {event.role_id} has no entry {event.entry_id}"
                )
            if event.cause is OwnershipCause.HANDOFF and (
                entry.kind is not RoleNoteKind.HANDOFF
                or entry.line_id != event.previous
                or self.latest_entry(event.role_id) != event.entry_id
            ):
                raise EventRejected(
                    f"entry {event.entry_id} is not the latest entry of role"
                    f" {event.role_id}, a handoff by {event.previous}"
                )

    def latest_entry(self, role_id: str) -> str | None:
        """The identifier of ``role_id``'s latest journal entry, if it has one."""
        for entry_id in reversed(self.role_entries):
            if self.role_entries[entry_id].role_id == role_id:
                return entry_id
        return None

    def _check_role_noted(self, event: RoleNoted) -> None:
        if event.entry_id in self.role_entries:
            raise EventRejected(f"entry {event.entry_id} exists")
        role = self._role(event.role_id)
        self._seat(event.line_id, event.role_id)
        if event.kind is not RoleNoteKind.NOTE and role.owner != event.line_id:
            raise EventRejected(
                f"a {event.kind} entry of role {event.role_id} is written by its"
                f" owner, not {event.line_id}"
            )

    # Mutations.

    def _put_message(self, message_id: str, message: Message) -> None:
        """Store ``message`` under ``message_id``, keeping ``unread_mail`` and
        ``open_asked``. The one write path of ``messages``. A message keeps its
        place in an index while it stays in it, so each stays in log order."""
        previous = self.messages.get(message_id)
        _index_move(
            self.unread_mail,
            message_id,
            None if previous is None else _unread_line(previous),
            _unread_line(message),
        )
        _index_move(
            self.open_asked,
            message_id,
            None if previous is None else _asking_line(previous),
            _asking_line(message),
        )
        _index_move(
            self.open_thread_notes,
            message_id,
            None if previous is None else _thread_key(message_id, previous),
            _thread_key(message_id, message),
        )
        self.messages[message_id] = message
        if previous is None and isinstance(message.recipient, LineAddress):
            # Round 14. New mail to a line clears its failure, as the scheduler's
            # send clears it, so a restart reads the same condition.
            line = self.lines.get(message.recipient.line_id)
            if line is not None and line.failed:
                self.lines[message.recipient.line_id] = replace(line, failed=False)

    def _thread_for(self, message_id: str, reply_to: str | None) -> str:
        """The thread a new message joins, its parent's, or its own when it names
        none or its parent is not held."""
        parent = None if reply_to is None else self.messages.get(reply_to)
        if reply_to is None or parent is None:
            return message_id
        return thread_of(reply_to, parent)

    def _earlier_in_thread(self, message_id: str, message: Message) -> list[str]:
        """The open notes ``open_thread_notes`` holds before ``message_id`` under its
        key, those a reply to it closes. **Round 15, item 2, required by the
        operator.** An operator note counts as answered once the line replies to a
        later note from the same operator in the same thread. Bounded by the open
        notes of one key, and stops at ``message_id`` itself."""
        key = _thread_key(message_id, message)
        if key is None:
            return []
        earlier: list[str] = []
        for note_id in self.open_thread_notes.get(key, {}):
            if note_id == message_id:
                return earlier
            earlier.append(note_id)
        # The parent was not in its own key's index, which _put_message rules out.
        return []

    def _apply_message_sent(self, event: MessageSent) -> None:
        if self._is_firing(event) and isinstance(event.sender, LineAddress):
            fired = self.scheduled.pop(event.sender.line_id)
            self.fired_dues[event.message_id] = fired.due
        status = QuestionStatus.OPEN if event.kind is MessageKind.QUESTION else None
        asks = event.asks_reply
        if event.reply_to is not None:
            parent = self.messages[event.reply_to]
            if event.sender != parent.recipient:
                # A correction stands in for the note it corrects, so it asks what
                # that note asked. Otherwise a correction, which is a reply by its
                # form, would ask nothing, and correcting a task would drop it from
                # the recipient's count. Round 14 review, M1. It may raise the ask
                # but never lower it, so a sender cannot correct an ask away.
                asks = asks_reply_of(parent) or asks is True
        self._put_message(
            event.message_id,
            Message(
                event.sender,
                event.recipient,
                event.kind,
                event.body,
                event.choices,
                event.reply_to,
                status=status,
                asks_reply=asks,
                thread=self._thread_for(event.message_id, event.reply_to),
            ),
        )
        if event.reply_to is not None:
            parent = self.messages[event.reply_to]
            if event.sender == parent.recipient:
                # Found before the parent leaves the index, since its place there
                # is what makes the others earlier.
                earlier = self._earlier_in_thread(event.reply_to, parent)
                parent = replace(parent, replied=True)
                if parent.status is QuestionStatus.OPEN:
                    parent = replace(
                        parent,
                        status=QuestionStatus.ANSWERED,
                        answered_by=event.message_id,
                    )
                for note_id in earlier:
                    self._put_message(
                        note_id,
                        replace(
                            self.messages[note_id],
                            answered_in_thread=event.message_id,
                        ),
                    )
            elif parent.corrected_by is None:
                parent = replace(parent, corrected_by=event.message_id)
            self._put_message(event.reply_to, parent)
        if isinstance(event.recipient, RemoteAddress):
            self.outbox.setdefault(event.recipient.peer_id, {})[event.message_id] = None

    def _leave_outbox(self, message_id: str, message: Message) -> None:
        if not isinstance(message.recipient, RemoteAddress):
            return
        peer_id = message.recipient.peer_id
        waiting = self.outbox.get(peer_id)
        if waiting is None:
            return
        waiting.pop(message_id, None)
        if not waiting:
            del self.outbox[peer_id]

    def _note_end(self, message: Message, note_id: str | None, body: str) -> None:
        """Record the note a line sender is owed when its mail leaves the outbox
        undelivered, from the line to itself."""
        if note_id is None or not isinstance(message.sender, LineAddress):
            return
        self._put_message(
            note_id,
            Message(message.sender, message.sender, MessageKind.NOTE, body, (), None),
        )

    def _forget_old_keys(self, now: datetime) -> None:
        """Drop the received keys older than ``RECEIVED_KEY_HOURS`` before ``now``,
        oldest first. Keys are kept in the order received, so the loop stops at the
        first key young enough. A wall clock set back can leave an old key behind a
        younger one until that one ages too, which keeps a key longer, never
        shorter. Bounded by the number of keys."""
        cutoff = now - timedelta(hours=RECEIVED_KEY_HOURS)
        for _ in range(len(self.received_times)):
            key = next(iter(self.received_times))
            if self.received_times[key] >= cutoff:
                return
            del self.received_times[key]
            self.received.pop(key, None)

    def _apply_message_received(self, event: MessageReceived) -> None:
        peer_id = event.sender.peer_id
        received_at = parse_due(event.received_at)
        self._forget_old_keys(received_at)
        self._put_message(
            event.message_id,
            Message(
                event.sender,
                event.recipient,
                MessageKind.NOTE,
                event.body,
                (),
                event.reply_to,
                origin_id=event.origin_id,
                priority_asked=event.priority_asked,
                thread=self._thread_for(event.message_id, event.reply_to),
            ),
        )
        if event.reply_to is not None:
            parent = self.messages[event.reply_to]
            self._put_message(event.reply_to, replace(parent, replied=True))
        self.received[(peer_id, event.origin_id)] = event.message_id
        self.received_times[(peer_id, event.origin_id)] = received_at
        self.waiting_from[peer_id] = self.waiting_from.get(peer_id, 0) + 1
        self.waiting_for[event.recipient] = self.waiting_for.get(event.recipient, 0) + 1

    def _close(
        self,
        message_id: str,
        status: QuestionStatus,
        *,
        superseded_by: str | None = None,
    ) -> None:
        question = self.messages[message_id]
        self._put_message(
            message_id, replace(question, status=status, superseded_by=superseded_by)
        )


def _decrement[K](counts: dict[K, int], key: K) -> None:
    """Lower ``key``'s count by one, removing it at zero, so that a map of waiting
    counts holds only the parties and peers with mail waiting."""
    left = counts.get(key, 0) - 1
    if left > 0:
        counts[key] = left
    else:
        counts.pop(key, None)


def _unread_line(message: Message) -> str | None:
    """The line whose ``unread_mail`` holds ``message``, or ``None``. Mail to a line
    it has not opened, from anyone but the line itself, delivered or not."""
    recipient = message.recipient
    if (
        not isinstance(recipient, LineAddress)
        or message.read
        or message.sender == recipient
    ):
        return None
    return recipient.line_id


def _asking_line(message: Message) -> str | None:
    """The line whose ``open_asked`` holds ``message``, or ``None``. A line's
    question to an operator that is still open."""
    sender = message.sender
    if (
        not isinstance(sender, LineAddress)
        or not isinstance(message.recipient, OperatorAddress)
        or message.status is not QuestionStatus.OPEN
    ):
        return None
    return sender.line_id


def _thread_key(message_id: str, message: Message) -> str | None:
    """The key under which ``open_thread_notes`` holds ``message``, or ``None``. An
    operator's note to a line that is neither replied to, acknowledged, corrected
    nor answered in its thread. Identifiers hold no ``/``, so the key is unique."""
    sender = message.sender
    recipient = message.recipient
    if (
        not isinstance(sender, OperatorAddress)
        or not isinstance(recipient, LineAddress)
        or message.kind is not MessageKind.NOTE
        or message.replied
        or message.acknowledged
        or message.corrected_by is not None
        or message.answered_in_thread is not None
    ):
        return None
    thread = thread_of(message_id, message)
    return f"{recipient.line_id}/{sender.operator_id}/{thread}"


def _index_move(
    index: dict[str, dict[str, None]],
    message_id: str,
    before: str | None,
    after: str | None,
) -> None:
    """Move ``message_id`` in ``index`` from line ``before`` to line ``after``,
    either ``None`` for no line, leaving it in place when both are the same, and
    dropping a line's entry once it holds nothing."""
    if before == after:
        return
    if before is not None:
        held = index.get(before)
        if held is not None:
            held.pop(message_id, None)
            if not held:
                del index[before]
    if after is not None:
        index.setdefault(after, {})[message_id] = None
