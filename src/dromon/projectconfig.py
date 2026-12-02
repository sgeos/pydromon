"""Per-project configuration, the ``.dromon/dromon.toml`` file.

The file declares a project's session lines, their engines and tools, its conversation
limits and its wake policy. It is built to grow with the project, in the direction of
Kubernetes manifests: profiles are reusable line templates, and every setting a line
has can be given per line. ``docs/protocol/PROJECT_CONFIG.md`` is normative.

Design notes from the settings of other harnesses, reviewed on 2026-10-25.

- Claude Code layers JSON settings, managed over command line over project local over
  shared project over user, merges lists across layers, and reports a broken file with
  its location. Codex and Grok Build use TOML in a user file and a project file, with
  managed and requirements files for organizations, and Codex adds profiles.
- Dromon uses TOML, read with the standard library, and validates strictly: an unknown
  key is an error rather than a silent typo. Every error names the file, and the line
  and column for a syntax error, or the key path and the line of its table otherwise.
- Precedence is command line flags over this file over built-in defaults. User and
  managed layers are not yet specified. A line's own keys replace its profile's whole,
  rather than merging lists, so a line's tools are always readable in one place. The
  ``sandbox`` and ``settings`` tables merge instead, so no layer drops a deny entry.

Trust. The file is operator configuration, committed with the project. It can grant a
line tools, MCP servers, hooks and credentials, so it deserves the review any such file
does. MCP servers may refer to secrets in the daemon's environment instead.
"""

import json
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Final, cast

from dromon.disclosure import DisclosureError, accepted_entries
from dromon.driver import ENGINE_OF, MODELS, Strategy
from dromon.limits import DEFAULT_LIMITS, Limits
from dromon.lineconfig import (
    ConfigError,
    LineConfig,
    check_instructions,
    config_from_document,
    references,
)
from dromon.model import (
    DEFAULT_HANDOFF_BELOW_PERCENT,
    DEFAULT_QUEUE_MAX_AGE_SECONDS,
    MAX_QUEUE_MAX_AGE_SECONDS,
    MIN_QUEUE_MAX_AGE_SECONDS,
    DEFAULT_HANDOFF_SECONDS,
    MAX_ROLE_SEATS,
    MAX_RUN_ARGUMENT_BYTES,
    MAX_RUN_ARGUMENTS,
    FailoverPolicy,
    ID_PATTERN,
    MAX_HANDOFF_SECONDS,
    MIN_HANDOFF_SECONDS,
    InvalidField,
    LineSession,
    check_reviews,
    check_workdir,
)
from dromon import commitruns, runparams, sessionname
from dromon.runparams import RunParameter
from dromon.runregistry import RunPolicy
from dromon import settings as engine_settings
from dromon.sandbox import SandboxConfig, SandboxError, merge, parse_sandbox
from dromon.settings import SettingsConfig, SettingsError, parse_settings
from dromon.agents import OFF as AGENTS_OFF
from dromon.agents import AgentError, AgentPolicy, parse_policy
from dromon.federation import (
    NO_FEDERATION,
    FederationConfig,
    FederationError,
    parse_federation,
)
from dromon.gitssh import GitSshConfig, GitSshError, parse_git_ssh
from dromon.relay import NO_RELAYS, RelayConfig, RelayConfigError, parse_relays
from dromon.teacher import TeacherConfig, TeacherError, parse_teacher
from dromon import governor as governor_observation
from dromon.governorstatus import ExportError, StatusExport, parse_export

CONFIG_FILE_NAME: Final = "dromon.toml"
FILE_VERSION: Final = 1
MAX_WAKE_EVERY: Final = 3600
MAX_FILE_BYTES: Final = 4 * 1024 * 1024

TOP_KEYS: Final = frozenset(
    {
        "version",
        "daemon",
        "limits",
        "wake",
        "sandbox",
        "settings",
        "teacher",
        "agents",
        "federation",
        "peers",
        "git_ssh",
        "leases",
        "runs",
        "read_only_paths",
        "profiles",
        "lines",
        "roles",
        "relays",
        "operators",
        "governor_status_export",
        "governor",
    }
)
DAEMON_KEYS: Final = frozenset(
    {
        "operator",
        "tick_seconds",
        "require_sandbox",
        "default_profile",
        "disclosure_terms",
        "disclosure_accepted",
        "machine_status",
        "session_name",
    }
)
LIMIT_KEYS: Final = frozenset(
    {"max_autonomous_turns", "max_cost_usd", "cooldown_seconds"}
)
WAKE_KEYS: Final = frozenset({"every_ticks"})
LEASE_KEYS: Final = frozenset({"names", "ttl_seconds"})
RUN_KEYS: Final = frozenset(
    {
        "commands",
        "policies",
        "commit_commands",
        "commit_refs",
        "parameters",
        "slot_lease",
        "queue_max_age_seconds",
        "gate_path",
    }
)
REF_KEYS: Final = frozenset({"patterns"})
PARAMETER_KEYS: Final = frozenset({"pattern", "description"})


@dataclass(frozen=True, slots=True)
class RunTables:
    """What the ``[runs]`` table declares. Round 14, item 1."""

    commands: dict[str, tuple[str, ...]]
    commit_commands: dict[str, tuple[str, ...]]
    commit_refs: tuple[str, ...]
    parameters: dict[str, dict[str, RunParameter]] = field(
        default_factory=dict[str, dict[str, RunParameter]]
    )
    """**Task of 2026-11-05, item 3.** Each command's parameters, by command and
    name, for the commands that declare any."""
    slot_lease: str | None = None
    """**Round 17, item 1.** The lease a run waits behind, or ``None``."""
    queue_max_age_seconds: int = DEFAULT_QUEUE_MAX_AGE_SECONDS
    """**Review of 883c00f, finding 1.** The longest a queued run waits."""
    gate_path: str | None = None
    policies: dict[str, RunPolicy] = field(default_factory=dict[str, RunPolicy])


MAX_RUN_COMMANDS: Final = 64
ROLE_KEYS: Final = frozenset(
    {
        "workdir",
        "owner",
        "seats",
        "handoff_seconds",
        "failover",
        "handoff_below_percent",
        "reviews",
    }
)
MAX_SEATS: Final = MAX_ROLE_SEATS
"""The most seats one role may declare, a bound on the planning loop and the status."""
DEFAULT_LEASE_TTL: Final = 10800
MIN_LEASE_TTL: Final = 60
MAX_LEASE_TTL: Final = 86400
MAX_LEASES: Final = 256
MAX_READ_ONLY_PATHS: Final = 256
TOOL_KEYS: Final = frozenset(
    {
        "builtin_tools",
        "mcp_servers",
        "tool_policy",
        "allowed_tools",
        "inherit_account_mcp",
        "effort",
        "claude_code_prompt",
        "instructions",
        "workdir",
        "workdir_access",
        "report_directory",
        "project_settings",
        "plugins",
        "keep_session",
        "fresh_session_each_turn",
        "keep_session_idle_seconds",
        "keep_session_max_seconds",
        "keep_session_at_max",
        "keep_session_hard_seconds",
        "stop_policy",
        "context_warn_tokens",
        "allow_compact",
        "auto_compact_tokens",
        "context_handoff",
        "recipients",
        "secrets",
    }
)
LAYERED_KEYS: Final = frozenset({"sandbox", "settings"})
"""Keys whose profile and line tables merge as Claude Code's scopes do."""
LINE_KEYS: Final = (
    frozenset(
        {
            "profile",
            "model",
            "strategy",
            "limits",
            "wake",
            "session",
            "may_own",
            "git_ssh",
        }
    )
    | TOOL_KEYS
    | LAYERED_KEYS
)
PROFILE_KEYS: Final = LINE_KEYS - {"profile", "session"}
"""A profile has every line key but ``profile``, and but ``session``, since one engine
session cannot continue in several lines."""


class ConfigFileError(ValueError):
    """The project file is malformed, with where it is wrong."""

    def __init__(
        self,
        path: Path,
        message: str,
        *,
        key: str = "",
        line: int | None = None,
        column: int | None = None,
    ) -> None:
        self.path = path
        self.key = key
        self.line = line
        self.column = column
        where = str(path)
        if line is not None:
            where += f":{line}"
            if column is not None:
                where += f":{column}"
        subject = f"{key}: " if key else ""
        super().__init__(f"{where}: {subject}{message}")


@dataclass(frozen=True, slots=True)
class LineDefinition:
    line_id: str
    model: str
    strategy: Strategy
    config: LineConfig
    limits: Limits | None
    """The line's own limits, merged onto the file's ``[limits]``, or ``None``."""
    wake_every_ticks: int | None
    """The line's own wake policy, or ``None`` for the project's."""
    session: str | None = None
    """An existing engine session the line adopts when the daemon creates it."""
    may_own: bool = True
    """Whether the line, as a seat of a role, may own the role. Meaningless for a line
    that is a seat of no role."""
    secret_names: tuple[str, ...] = ()
    """Environment variable names this project grants the line to reference in its
    MCP configuration. Values are read from the daemon environment at turn time."""
    git_ssh: bool = False
    """Whether the line's shell commands get the project's ``[git_ssh]`` agent. Held
    here and not in ``LineConfig``, so it never enters the event log and no client or
    line can set it."""


@dataclass(frozen=True, slots=True)
class DefaultProfile:
    """The profile ``[daemon] default_profile`` names, as a client-created line takes
    it. **Round 18, last pass, item 6.** A line created through the client named no
    profile and took none, so a Claude Code line made that way had none of the
    ``.git`` write denials and ask rules this project's profile gives its lines.

    ``engine`` is the engine of the profile's ``model``, and only a line on that engine
    takes the profile, so a profile for Claude Code never reaches an Antigravity, Codex
    or Grok line. ``tools`` are the profile's own tool keys, as the file gives them,
    which a key the client sends replaces whole, as a line's own key replaces its
    profile's in the file. ``sandbox`` and ``settings`` merge under the client's, so the
    client cannot drop a list entry the profile adds, such as a denial or an ask rule,
    and a client sandbox that weakens one of ``HELD_SANDBOX_KEYS`` is refused, **round
    18, addendum 2, item 1, and addendum 3**. Every other scalar the client sets
    wins. The profile's ``git_ssh``, ``limits``, ``wake`` and ``may_own`` are not
    applied, since each is authority or policy the file gives the lines it names, and
    ``configwarnings`` says
    so for ``git_ssh``. A profile that grants ``secrets`` is refused, since a
    client-created line is granted none."""

    name: str
    model: str
    engine: str
    tools: dict[str, object]
    sandbox: SandboxConfig | None
    settings: SettingsConfig | None
    git_ssh: bool


HELD_SANDBOX_KEYS: Final[tuple[tuple[tuple[str, ...], bool | None], ...]] = (
    # Round 18, addendum 2, item 1. The switches that turn the sandbox off or make it
    # optional.
    (("enabled",), True),
    (("failIfUnavailable",), True),
    (("filesystem", "disabled"), False),
    # Round 18, addendum 3. Scalars that open a boundary, the first three of them
    # operator only in a project file.
    (("allowAppleEvents",), False),
    (("allowNestedUserNamespaces",), False),
    (("network", "allowAllUnixSockets"), False),
    (("enableWeakerNestedSandbox",), False),
    (("enableWeakerNetworkIsolation",), False),
    (("network", "strictAllowlist"), True),
    (("network", "allowLocalBinding"), False),
    # Neutralised when the engine's settings are built, and refused here as well, so
    # that the client sees the refusal rather than a document silently not taken.
    (("allowUnsandboxedCommands",), False),
    (("excludedCommands",), None),
    # Operator only, with no value established here as the secure one.
    (("network", "tlsTerminate"), None),
    # A door out of the sandbox, rather than a path or a domain inside it. A proxy
    # port hands the domain filtering to a proxy Dromon does not run, a Unix socket can
    # reach a service outside the sandbox, and so can a Mach service.
    (("network", "httpProxyPort"), None),
    (("network", "socksProxyPort"), None),
    (("network", "allowUnixSockets"), None),
    (("network", "allowMachLookup"), None),
)
"""The sandbox keys a client may not weaken under a default profile, the one list of
them. Each has the only value a client may give it, which is also what the line runs
with when no layer sets the key, or ``None`` for a key a client may not set at all.
A key the profile sets itself may be given the profile's own value, since that is the
operator's choice and repeating it weakens nothing.

**Round 18, addendum 2, item 1.** The sandbox layers merge with the more specific
scalar winning, and the client's layer is the more specific, so a client document
that set ``enabled`` false, ``failIfUnavailable`` false or ``filesystem.disabled``
true switched off, or made optional, the sandbox that carries the profile's denials.
An unset key counts as the secure value, since the daemon gives a Claude Code line an
enabled sandbox, fills in ``failIfUnavailable`` and ``network.strictAllowlist`` when no
layer sets them, and forces ``allowUnsandboxedCommands`` false.

**Round 18, addendum 3.** The same holds for every other key that weakens the sandbox
or that a project file may not set, so the list fails closed over them all. What a
client may still send is a key not listed here. That is a list entry that grants a
path or a domain inside the sandbox, ``allowWrite``, ``allowRead`` and
``allowedDomains``, which the credential and protected path checks still bound, a
denial, which only strengthens it, ``autoAllowBashIfSandboxed``, which concerns
permission prompts and not the sandbox's bounds, and ``ignoreViolations``.

**Residuals.** That ``ignoreViolations`` only quietens reports and opens nothing is an
inference from Claude Code's documentation, not tested. Whether an ``allowRead`` entry
lifts a profile's ``denyRead`` entry inside it is not tested either, and the profile
this project names denies writes, not reads. A key Claude Code adds later is refused by
the parser as unknown until Dromon lists it, and a test fails when the parser lists a
key this list and its test's allowed keys both leave out, so it cannot pass unseen."""


def _value_at(document: Mapping[str, object], path: tuple[str, ...]) -> object:
    """The value at ``path``, which is not empty, in ``document``, or ``None`` where a
    step is missing."""
    if not path:
        raise ValueError("an empty key path")
    current: Mapping[str, object] = document
    for step in path[:-1]:
        inner = current.get(step)
        if not isinstance(inner, dict):
            return None
        current = cast(dict[str, object], inner)
    return current.get(path[-1])


def _refuse_weakening(profile: DefaultProfile, own: SandboxConfig | None) -> None:
    """Raise ``ConfigError`` naming the first key of ``HELD_SANDBOX_KEYS`` that the
    client's sandbox sets to a value other than the one it may give, while the profile
    does not set that value itself. Fail closed, rather than letting the profile's
    value win silently, so the client learns that its document was not taken as sent.
    A client may set the secure value, or any value the profile itself sets."""
    if own is None:
        return
    given = own.document()
    held = {} if profile.sandbox is None else profile.sandbox.document()
    for path, secure in HELD_SANDBOX_KEYS:
        value = _value_at(given, path)
        if value is None or (secure is not None and value == secure):
            continue
        if _value_at(held, path) == value:
            continue
        key = ".".join(path)
        raise ConfigError(
            f"sandbox.{key} {json.dumps(value)} would weaken the sandbox of profile"
            f" {profile.name!r}, which daemon.default_profile applies to this line, so"
            f" it is refused. Leave sandbox.{key} unset, or name the line in the"
            " project file"
        )


def apply_default_profile(
    profile: DefaultProfile | None, model: str, document: Mapping[str, object]
) -> tuple[LineConfig, bool]:
    """The configuration a client-created line on ``model`` with the client's
    ``document`` runs with, and whether ``profile`` was applied, which it is only for
    a line on the profile's engine. Raises ``ConfigError`` as
    ``config_from_document`` does, and for a client sandbox that weakens one of
    ``HELD_SANDBOX_KEYS``.

    **Order.** The profile is the less specific layer and the client's the more, so a
    scalar both set takes the client's value, as a line's own key wins over its
    profile's in the file, and the lists of both are united. The held keys are the
    exception, refused rather than reordered, and a test pins the order."""
    own = config_from_document(document)
    if profile is None or ENGINE_OF.get(model) != profile.engine:
        return own, False
    _refuse_weakening(profile, own.sandbox)
    tools = {
        **profile.tools,
        **{key: value for key, value in document.items() if key not in LAYERED_KEYS},
    }
    base = config_from_document(tools)
    return (
        replace(
            base,
            sandbox=merge([profile.sandbox, own.sandbox]),
            settings=engine_settings.merge([profile.settings, own.settings]),
        ),
        True,
    )


@dataclass(frozen=True, slots=True)
class RoleDefinition:
    """A ``[roles.NAME]`` table. Its seats are lines the same file declares."""

    role_id: str
    workdir: str
    """The role's worktree, relative to the project root, as ``check_workdir``
    accepts it."""
    seats: tuple[str, ...]
    """The role's seats, in the file's order, distinct and at most ``MAX_SEATS``."""
    owner: str | None = None
    """The seat that owns the role when it is first declared, or ``None`` for a role
    that starts vacant. Used only while the role has never had an owner."""
    handoff_seconds: int = DEFAULT_HANDOFF_SECONDS
    failover: FailoverPolicy = FailoverPolicy.AUTOMATIC
    """Whether the harness passes the role on by itself when its owner cannot act,
    or leaves the change to an operator."""
    handoff_below_percent: int = DEFAULT_HANDOFF_BELOW_PERCENT
    """The stated budget below which the owner is asked to prepare a handoff, or 0
    for never."""
    reviews: tuple[str, ...] = ()
    """The roles whose work this role reviews. **Round 15, item 5.** The file is
    read without the log, so whether each names a role is checked when the file's
    roles are planned against it, by ``roles.plan_file_roles``."""


@dataclass(frozen=True, slots=True)
class ProjectConfig:
    operator: str | None = None
    tick_seconds: float | None = None
    limits: Limits = DEFAULT_LIMITS
    wake_every_ticks: int = 1
    sandbox: SandboxConfig | None = None
    """The project's sandbox, merged under every line's own."""
    settings: SettingsConfig | None = None
    """The project's engine settings, merged under every line's own."""
    teacher: TeacherConfig | None = None
    """The project's local teacher model, if it declares one."""
    agents: AgentPolicy = AGENTS_OFF
    """Which external agents may connect, and with what access. Off by default."""
    federation: FederationConfig = NO_FEDERATION
    """The project's peers, other Dromon daemons, none by default."""
    git_ssh: GitSshConfig | None = None
    """The agent socket and pinned hosts the lines with ``git_ssh`` get, or ``None``.
    Off by default."""
    require_sandbox: bool = False
    """Whether every Claude Code line must run with its merged sandbox enabled."""
    disclosure_terms: str | None = None
    """The project's disclosure list, a path relative to the project root, or
    ``None``. Only the path is held here. The daemon reads the terms."""
    machine_status: str | None = None
    """The path of the file the machine's monitor writes its status to, which Dromon
    reads before it starts a run or a turn, or ``None`` to read none. A leading ``~``
    is the home directory and a relative path is relative to the project root.
    **Round 16, item 3.** Off unless named, since a machine without the monitor would
    otherwise be treated as elevated for ever."""
    disclosure_accepted: dict[str, tuple[str, ...]] = field(
        default_factory=dict[str, tuple[str, ...]]
    )
    session_name: sessionname.Template | None = sessionname.DEFAULT
    """The template of the name each Claude Code session Dromon starts is given, or
    ``None`` to give none. **Round 19.** ``dromon.sessionname`` describes it."""
    lease_names: tuple[str, ...] = ()
    """The leases the project's lines may acquire, by name."""
    lease_ttl_seconds: int = DEFAULT_LEASE_TTL
    """How long an acquired lease lasts unless it is released first."""
    run_commands: dict[str, tuple[str, ...]] = field(
        default_factory=dict[str, tuple[str, ...]]
    )
    run_policies: dict[str, RunPolicy] = field(default_factory=dict[str, RunPolicy])
    """The commands lines may start as supervised runs, by name, each as its
    program and arguments. ``docs/architecture/RUNS.md`` is normative."""
    run_commit_commands: dict[str, tuple[str, ...]] = field(
        default_factory=dict[str, tuple[str, ...]]
    )
    """**Round 14, item 1.** The commands a line, a reading one included, may start
    on a commit it names, in a checkout the daemon makes."""
    run_commit_refs: tuple[str, ...] = ()
    """The ref patterns one of which must contain a commit run's commit."""
    run_parameters: dict[str, dict[str, RunParameter]] = field(
        default_factory=dict[str, dict[str, RunParameter]]
    )
    """**Task of 2026-11-05, item 3.** The parameters a line supplies, by command
    and name, for the commands that declare any."""
    run_gate_path: str | None = None
    run_slot_lease: str | None = None
    """**Round 17, item 1.** The declared lease that holds a line's run in the queue
    while another line has it, the project's gate slot, or ``None`` for none."""
    run_queue_max_age_seconds: int = DEFAULT_QUEUE_MAX_AGE_SECONDS
    """**Review of 883c00f, finding 1.** How long a queued run waits before it is
    dropped with an event and a note."""
    read_only_paths: tuple[str, ...] = ()
    """Project-relative-path entries denied write access under every line's workdir."""
    lines: dict[str, LineDefinition] = field(default_factory=dict[str, LineDefinition])
    roles: dict[str, RoleDefinition] = field(default_factory=dict[str, RoleDefinition])
    relays: RelayConfig = NO_RELAYS
    """The project's relays to operators and each operator's route, none by
    default, so operators' mail waits for a client as before."""
    default_profile: DefaultProfile | None = None
    """The profile a client-created line on its engine takes, or ``None``."""
    governor_status_export: StatusExport | None = None
    """Optional managed observation export, never a governor command service."""
    governor: governor_observation.Config | None = None
    """Optional deterministic phase one observation, restart only."""


def config_path(state_dir: Path) -> Path:
    return state_dir / CONFIG_FILE_NAME


def declared_operators(config: ProjectConfig) -> frozenset[str]:
    """The operators ``config`` declares, by ``[daemon] operator`` or an
    ``[operators.ID]`` table. Decided by the operator on 2026-10-31, decision 25 of
    ``docs/architecture/FEDERATION.md``. A declared operator exists for a peer's
    ``reach`` before that operator has sent anything. The command line's operator and
    the built-in default are not declarations, since neither is in the file."""
    declared = set(config.relays.routes)
    if config.operator is not None:
        declared.add(config.operator)
    return frozenset(declared)


_LOCATION = re.compile(r"\(at line (\d+), column (\d+)\)")


def load(path: Path, root: Path | None = None) -> ProjectConfig:
    """Read and validate the file at ``path``, or raise ``ConfigFileError``. With
    the project ``root``, each line's instruction files are checked as
    ``check_instructions`` says, and a refusal names the line and the file's line."""
    try:
        raw = path.read_bytes()
    except OSError as error:
        raise ConfigFileError(path, f"cannot be read: {error}") from error
    if len(raw) > MAX_FILE_BYTES:
        raise ConfigFileError(path, f"is larger than {MAX_FILE_BYTES} bytes")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ConfigFileError(path, "is not UTF-8 text") from error
    return parse(text, path, root)


def parse(
    text: str, path: Path = Path(CONFIG_FILE_NAME), root: Path | None = None
) -> ProjectConfig:
    """Validate ``text`` as a project file, for tests and tools that hold the text.
    Instruction files are checked only when ``root`` is given."""
    try:
        document = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        found = _LOCATION.search(str(error))
        raise ConfigFileError(
            path,
            _LOCATION.sub("", str(error)).strip(),
            line=int(found.group(1)) if found else None,
            column=int(found.group(2)) if found else None,
        ) from error
    return _Reader(path, text, root).project(document)


class _Reader:
    """Validation of one decoded file, which knows where each table starts."""

    def __init__(self, path: Path, text: str, root: Path | None) -> None:
        self.path = path
        self.lines = text.splitlines()
        self.root = root

    def fail(self, key: str, message: str) -> ConfigFileError:
        return ConfigFileError(self.path, message, key=key, line=self.line_of(key))

    def line_of(self, key: str) -> int | None:
        """The line of the table or key ``key`` names, if one is found."""
        parts = key.split(".")
        for size in range(len(parts), 0, -1):
            table = ".".join(parts[:size])
            pattern = re.compile(rf"^\s*\[\[?\s*{re.escape(table)}\s*\]\]?\s*(#.*)?$")
            for number, text in enumerate(self.lines, start=1):
                if pattern.match(text):
                    return number
        name = parts[-1]
        assignment = re.compile(rf"^\s*{re.escape(name)}\s*=")
        for number, text in enumerate(self.lines, start=1):
            if assignment.match(text):
                return number
        return None

    def table(
        self, value: object, key: str, allowed: frozenset[str]
    ) -> dict[str, object]:
        if not isinstance(value, dict):
            raise self.fail(key, "must be a table")
        document = cast(dict[str, object], value)
        unknown = sorted(set(document) - allowed)
        if unknown:
            raise self.fail(
                f"{key}.{unknown[0]}" if key else unknown[0],
                f"is not a known key. Known keys are {sorted(allowed)}",
            )
        return document

    def session_name(self, value: object) -> sessionname.Template | None:
        """``[daemon] session_name``, a template, or false for no name. An absent
        key, given here as ``None``, gives the default template."""
        if value is None:
            return sessionname.DEFAULT
        if value is False:
            return None
        if not isinstance(value, str):
            raise self.fail(
                "daemon.session_name", "must be a template, or false for no name"
            )
        try:
            return sessionname.parse_template(value)
        except sessionname.SessionNameError as error:
            raise self.fail("daemon.session_name", str(error)) from error

    def project(self, document: dict[str, object]) -> ProjectConfig:
        top = self.table(document, "", TOP_KEYS)
        try:
            status_export = parse_export(top.get("governor_status_export"))
        except ExportError as error:
            raise self.fail("governor_status_export", str(error)) from error
        try:
            observation = governor_observation.parse_config(top.get("governor"))
        except governor_observation.GovernorError as error:
            raise self.fail("governor", str(error)) from error
        version = top.get("version")
        if type(version) is not int or version != FILE_VERSION:
            raise self.fail("version", f"must be {FILE_VERSION}, found {version!r}")
        daemon = self.table(top.get("daemon", {}), "daemon", DAEMON_KEYS)
        operator = daemon.get("operator")
        if operator is not None and (
            not isinstance(operator, str) or ID_PATTERN.fullmatch(operator) is None
        ):
            raise self.fail("daemon.operator", "must be an operator identifier")
        raw_tick = daemon.get("tick_seconds")
        tick: float | None = None
        if raw_tick is not None:
            if not isinstance(raw_tick, int | float) or isinstance(raw_tick, bool):
                raise self.fail("daemon.tick_seconds", "must be a number in [0, 60]")
            tick = float(raw_tick)
            if not 0 <= tick <= 60:
                raise self.fail("daemon.tick_seconds", "must be a number in [0, 60]")
        require_sandbox = daemon.get("require_sandbox", False)
        if type(require_sandbox) is not bool:
            raise self.fail("daemon.require_sandbox", "must be a boolean")
        terms = daemon.get("disclosure_terms")
        if terms is not None and (
            not isinstance(terms, str) or not terms or "\x00" in terms
        ):
            raise self.fail("daemon.disclosure_terms", "must be a path to a file")
        machine_status = daemon.get("machine_status")
        if machine_status is not None and (
            not isinstance(machine_status, str)
            or not machine_status
            or "\x00" in machine_status
        ):
            raise self.fail("daemon.machine_status", "must be a path to a file")
        session_name = self.session_name(daemon.get("session_name"))
        try:
            accepted = accepted_entries(daemon.get("disclosure_accepted", {}))
        except DisclosureError as error:
            raise self.fail("daemon.disclosure_accepted", str(error)) from error
        limits = self.limits(top.get("limits", {}), "limits", DEFAULT_LIMITS)
        wake = self.wake(top.get("wake", {}), "wake", 1)
        sandbox = self.sandbox(top.get("sandbox"), "sandbox")
        settings = self.settings(top.get("settings"), "settings")
        teacher: TeacherConfig | None = None
        if "teacher" in top:
            try:
                teacher = parse_teacher(top["teacher"])
            except TeacherError as error:
                raise self.fail("teacher", str(error)) from error
        agents = AGENTS_OFF
        if "agents" in top:
            try:
                agents = parse_policy(top["agents"])
            except AgentError as error:
                raise self.fail("agents", str(error)) from error
        try:
            federation = parse_federation(top.get("federation"), top.get("peers"))
        except FederationError as error:
            # Each message begins with the key it is about, which places the line.
            raise self.fail(str(error).split(" ", 1)[0], str(error)) from error
        git_ssh: GitSshConfig | None = None
        if "git_ssh" in top:
            try:
                git_ssh = parse_git_ssh(top["git_ssh"])
            except GitSshError as error:
                raise self.fail(error.key, str(error)) from error
        lease_names, lease_ttl = self.leases(top.get("leases", {}))
        run_tables = self.runs(top.get("runs", {}))
        if (
            run_tables.slot_lease is not None
            and run_tables.slot_lease not in lease_names
        ):
            raise self.fail(
                "runs.slot_lease",
                f"names {run_tables.slot_lease!r}, which leases.names does not declare",
            )
        read_only_paths = self.read_only_paths(top.get("read_only_paths", []))
        profiles = self.profiles(top.get("profiles", {}))
        default_profile = self.default_profile(
            daemon.get("default_profile"), profiles, limits, wake
        )
        lines_table = top.get("lines", {})
        if not isinstance(lines_table, dict):
            raise self.fail("lines", "must be a table")
        lines: dict[str, LineDefinition] = {}
        for line_id, value in sorted(cast(dict[str, object], lines_table).items()):
            lines[line_id] = self.line(line_id, value, profiles, limits, wake)
            if lines[line_id].git_ssh and git_ssh is None:
                raise self.fail(
                    f"lines.{line_id}.git_ssh",
                    "is true, but the file has no [git_ssh] table to give the line",
                )
        roles = self.roles(top.get("roles", {}), lines)
        try:
            relays = parse_relays(top.get("relays"), top.get("operators"))
        except RelayConfigError as error:
            raise self.fail(error.key, error.reason) from error
        if observation is not None:
            if (
                lines
                or teacher is not None
                or agents != AGENTS_OFF
                or federation != parse_federation(None, None)
            ):
                raise self.fail(
                    "governor",
                    "phase 1 requires no lines, teacher, agents or federation",
                )
            if observation.destination not in relays.routes:
                raise self.fail(
                    "governor.destination", "must have an operator relay route"
                )
        return ProjectConfig(
            governor=observation,
            governor_status_export=status_export,
            operator=operator,
            tick_seconds=tick,
            limits=limits,
            wake_every_ticks=wake,
            sandbox=sandbox,
            settings=settings,
            teacher=teacher,
            agents=agents,
            federation=federation,
            git_ssh=git_ssh,
            require_sandbox=require_sandbox,
            disclosure_terms=terms,
            disclosure_accepted=accepted,
            machine_status=machine_status,
            session_name=session_name,
            lease_names=lease_names,
            lease_ttl_seconds=lease_ttl,
            run_commands=run_tables.commands,
            run_policies=run_tables.policies,
            run_gate_path=run_tables.gate_path,
            run_commit_commands=run_tables.commit_commands,
            run_commit_refs=run_tables.commit_refs,
            run_parameters=run_tables.parameters,
            run_slot_lease=run_tables.slot_lease,
            run_queue_max_age_seconds=run_tables.queue_max_age_seconds,
            read_only_paths=read_only_paths,
            lines=lines,
            roles=roles,
            relays=relays,
            default_profile=default_profile,
        )

    def read_only_paths(self, value: object) -> tuple[str, ...]:
        """Relative paths to protect under each line's resolved workdir."""
        if (
            not isinstance(value, list)
            or len(cast(list[object], value)) > MAX_READ_ONLY_PATHS
        ):
            raise self.fail(
                "read_only_paths",
                f"must be a list of at most {MAX_READ_ONLY_PATHS} paths",
            )
        found: set[str] = set()
        for item in cast(list[object], value):
            if (
                not isinstance(item, str)
                or not item
                or len(item) > 4096
                or "\x00" in item
            ):
                raise self.fail("read_only_paths", "entries must be non-empty paths")
            path = Path(item)
            if path.is_absolute() or ".." in path.parts:
                raise self.fail(
                    "read_only_paths",
                    f"path {item!r} must be relative and stay inside each workdir",
                )
            if item in found:
                raise self.fail("read_only_paths", f"names path {item!r} twice")
            found.add(item)
        return tuple(sorted(found))

    def limits(self, value: object, key: str, base: Limits) -> Limits:
        document = self.table(value, key, LIMIT_KEYS)
        turns = document.get("max_autonomous_turns", base.max_autonomous_turns)
        cost = document.get("max_cost_usd", base.max_cost_usd)
        cooldown = document.get("cooldown_seconds", base.cooldown_seconds)
        if type(turns) is not int:
            raise self.fail(f"{key}.max_autonomous_turns", "must be an integer")
        for name, number in (("max_cost_usd", cost), ("cooldown_seconds", cooldown)):
            if type(number) not in (int, float):
                raise self.fail(f"{key}.{name}", "must be a number")
        try:
            return Limits(turns, float(cast(float, cost)), float(cast(float, cooldown)))
        except ValueError as error:
            raise self.fail(key, str(error)) from error

    def leases(self, value: object) -> tuple[tuple[str, ...], int]:
        """The ``[leases]`` table, as its names and their time to live."""
        document = self.table(value, "leases", LEASE_KEYS)
        names = document.get("names", [])
        if not isinstance(names, list) or len(cast(list[object], names)) > MAX_LEASES:
            raise self.fail("leases.names", f"must be a list of at most {MAX_LEASES}")
        found: list[str] = []
        for name in cast(list[object], names):
            if not isinstance(name, str) or ID_PATTERN.fullmatch(name) is None:
                raise self.fail("leases.names", f"{name!r} is not an identifier")
            if name in found:
                raise self.fail("leases.names", f"names {name!r} twice")
            found.append(name)
        ttl = document.get("ttl_seconds", DEFAULT_LEASE_TTL)
        if type(ttl) is not int or not MIN_LEASE_TTL <= ttl <= MAX_LEASE_TTL:
            raise self.fail(
                "leases.ttl_seconds",
                f"must be a whole number from {MIN_LEASE_TTL} to {MAX_LEASE_TTL}",
            )
        return tuple(sorted(found)), ttl

    def runs(self, value: object) -> RunTables:
        """The ``[runs]`` table, as each declared command's program and arguments,
        the commit commands and the ref patterns a commit run's commit must be in.
        A command is an array, never a shell string, so a name runs exactly what
        the operator wrote. **Round 14, item 1.** A commit command is declared apart,
        so no ordinary command becomes one a reading line may start, and a name may
        not be in both tables, so a name always says which it is."""
        document = self.table(value, "runs", RUN_KEYS)
        commands = self.run_commands(document.get("commands", {}), "runs.commands")
        commit_commands = self.run_commands(
            document.get("commit_commands", {}), "runs.commit_commands"
        )
        both = sorted(set(commands) & set(commit_commands))
        if both:
            raise self.fail(
                "runs.commit_commands",
                f"declares {', '.join(both)}, which runs.commands declares too",
            )
        refs = self.table(document.get("commit_refs", {}), "runs.commit_refs", REF_KEYS)
        patterns = refs.get("patterns", [])
        if not isinstance(patterns, list) or not all(
            isinstance(item, str) for item in cast(list[object], patterns)
        ):
            raise self.fail("runs.commit_refs.patterns", "must be an array of strings")
        found = tuple(cast(list[str], patterns))
        if commit_commands and not found:
            raise self.fail(
                "runs.commit_refs.patterns",
                "must name the refs a commit run's commit must be in, since"
                " runs.commit_commands declares commands",
            )
        if found:
            try:
                commitruns.check_patterns(found)
            except commitruns.CommitRefused as error:
                raise self.fail("runs.commit_refs.patterns", str(error)) from error
        parameters = self.run_parameters(
            document.get("parameters", {}), {**commands, **commit_commands}
        )
        slot = document.get("slot_lease")
        if slot is not None and (
            not isinstance(slot, str) or ID_PATTERN.fullmatch(slot) is None
        ):
            raise self.fail("runs.slot_lease", "must be a lease name")
        age = document.get("queue_max_age_seconds", DEFAULT_QUEUE_MAX_AGE_SECONDS)
        if type(age) is not int or not (
            MIN_QUEUE_MAX_AGE_SECONDS <= age <= MAX_QUEUE_MAX_AGE_SECONDS
        ):
            raise self.fail(
                "runs.queue_max_age_seconds",
                f"must be a whole number from {MIN_QUEUE_MAX_AGE_SECONDS} to"
                f" {MAX_QUEUE_MAX_AGE_SECONDS}",
            )
        policies: dict[str, RunPolicy] = {}
        for name, value in self.table(
            document.get("policies", {}),
            "runs.policies",
            frozenset({**commands, **commit_commands}),
        ).items():
            policy = self.table(
                value, f"runs.policies.{name}", frozenset({"lines", "roles"})
            )
            names: dict[str, tuple[str, ...]] = {}
            for key in ("lines", "roles"):
                given = policy.get(key, [])
                if not isinstance(given, list) or len(cast(list[object], given)) > 128:
                    raise self.fail(
                        f"runs.policies.{name}.{key}",
                        "must be an array of at most 128 identifiers",
                    )
                items = cast(list[object], given)
                if any(
                    not isinstance(item, str) or ID_PATTERN.fullmatch(item) is None
                    for item in items
                ):
                    raise self.fail(
                        f"runs.policies.{name}.{key}", "must hold identifiers"
                    )
                names[key] = tuple(sorted(set(cast(list[str], items))))
            policies[name] = RunPolicy(names["lines"], names["roles"])
        gate_path = document.get("gate_path")
        if gate_path is not None and (
            not isinstance(gate_path, str)
            or len(gate_path) > 16384
            or any(ord(char) < 32 for char in gate_path)
        ):
            raise self.fail(
                "runs.gate_path", "must be a PATH string of at most 16384 characters"
            )
        return RunTables(
            commands, commit_commands, found, parameters, slot, age, gate_path, policies
        )

    def run_parameters(
        self, value: object, argvs: Mapping[str, tuple[str, ...]]
    ) -> dict[str, dict[str, RunParameter]]:
        """The ``[runs.parameters]`` table, one table per command of one table per
        parameter, each with its ``pattern`` and an optional ``description``.
        **Task of 2026-11-05, item 3.** Each command named must be declared, and
        its placeholders and parameters must be the same, as
        ``runparams.check_declared`` says, so a command holding a placeholder that no
        parameter declares is refused too."""
        if not isinstance(value, dict):
            raise self.fail("runs.parameters", "must be a table")
        found: dict[str, dict[str, RunParameter]] = {}
        for command, declared in sorted(cast(dict[str, object], value).items()):
            where = f"runs.parameters.{command}"
            if command not in argvs:
                raise self.fail(where, "names a command no run table declares")
            if not isinstance(declared, dict):
                raise self.fail(where, "must be a table")
            entries = cast(dict[str, object], declared)
            if len(entries) > runparams.MAX_PARAMETERS:
                raise self.fail(
                    where, f"declares more than {runparams.MAX_PARAMETERS} parameters"
                )
            parameters: dict[str, RunParameter] = {}
            for name, entry in sorted(entries.items()):
                key = f"{where}.{name}"
                if runparams.NAME_PATTERN.fullmatch(name) is None:
                    raise self.fail(key, f"{name!r} is not a parameter name")
                fields = self.table(entry, key, PARAMETER_KEYS)
                pattern = fields.get("pattern")
                description = fields.get("description", "")
                if not isinstance(pattern, str):
                    raise self.fail(f"{key}.pattern", "must be a string")
                if (
                    not isinstance(description, str)
                    or len(description.encode()) > runparams.MAX_DESCRIPTION_BYTES
                    or not description.isprintable()
                ):
                    raise self.fail(
                        f"{key}.description",
                        "must be printable text of at most"
                        f" {runparams.MAX_DESCRIPTION_BYTES} bytes",
                    )
                try:
                    runparams.check_pattern(pattern)
                except runparams.ParameterRefused as error:
                    raise self.fail(f"{key}.pattern", str(error)) from error
                parameters[name] = RunParameter(name, pattern, description)
            found[command] = parameters
        for command, argv in sorted(argvs.items()):
            try:
                runparams.check_declared(argv, found.get(command, {}))
            except runparams.ParameterRefused as error:
                raise self.fail(f"runs.parameters.{command}", str(error)) from error
        return {name: declared for name, declared in found.items() if declared}

    def run_commands(self, value: object, where: str) -> dict[str, tuple[str, ...]]:
        """One table of run commands, each a program and its arguments."""
        if not isinstance(value, dict):
            raise self.fail(where, "must be a table")
        table = cast(dict[str, object], value)
        if len(table) > MAX_RUN_COMMANDS:
            raise self.fail(where, f"declares more than {MAX_RUN_COMMANDS}")
        found: dict[str, tuple[str, ...]] = {}
        for name, argv in sorted(table.items()):
            key = f"{where}.{name}"
            if ID_PATTERN.fullmatch(name) is None:
                raise self.fail(key, f"{name!r} is not an identifier")
            if not isinstance(argv, list) or not argv:
                raise self.fail(key, "must be a non-empty array of strings")
            items = cast(list[object], argv)
            if len(items) > MAX_RUN_ARGUMENTS:
                raise self.fail(key, f"has more than {MAX_RUN_ARGUMENTS} arguments")
            for item in items:
                if (
                    not isinstance(item, str)
                    or "\x00" in item
                    or len(item.encode()) > MAX_RUN_ARGUMENT_BYTES
                ):
                    raise self.fail(
                        key,
                        f"holds {item!r}, which is not text of at most"
                        f" {MAX_RUN_ARGUMENT_BYTES} bytes without a null",
                    )
            if not items[0]:
                raise self.fail(key, "names no program")
            found[name] = tuple(cast(list[str], items))
        return found

    def roles(
        self, value: object, lines: dict[str, LineDefinition]
    ) -> dict[str, RoleDefinition]:
        """The ``[roles]`` tables. A seat that sets no ``workdir`` of its own takes the
        role's, which is written into ``lines`` so that the line runs there. One that
        sets its own must name the same directory, which the daemon checks once it
        can resolve both."""
        if not isinstance(value, dict):
            raise self.fail("roles", "must be a table")
        found: dict[str, RoleDefinition] = {}
        seated: dict[str, str] = {}
        for role_id, table in sorted(cast(dict[str, object], value).items()):
            role = self.role(role_id, table, lines)
            for line_id in role.seats:
                if line_id in seated:
                    raise self.fail(
                        f"roles.{role_id}.seats",
                        f"line {line_id} is already a seat of role {seated[line_id]}",
                    )
                seated[line_id] = role_id
                line = lines[line_id]
                if line.config.workdir is None:
                    config = replace(line.config, workdir=role.workdir)
                    lines[line_id] = replace(line, config=config)
            found[role_id] = role
        return found

    def role(
        self, role_id: str, value: object, lines: Mapping[str, LineDefinition]
    ) -> RoleDefinition:
        key = f"roles.{role_id}"
        if ID_PATTERN.fullmatch(role_id) is None:
            raise self.fail(key, "is not a valid role identifier")
        table = self.table(value, key, ROLE_KEYS)
        workdir = table.get("workdir")
        try:
            check_workdir(workdir)
        except InvalidField as error:
            raise self.fail(f"{key}.workdir", str(error)) from error
        seats = table.get("seats")
        if not isinstance(seats, list) or not 1 <= len(cast(list[object], seats)) <= (
            MAX_SEATS
        ):
            raise self.fail(
                f"{key}.seats", f"must be a list of 1 to {MAX_SEATS} line identifiers"
            )
        names: list[str] = []
        for seat in cast(list[object], seats):
            if not isinstance(seat, str) or seat not in lines:
                raise self.fail(
                    f"{key}.seats", f"{seat!r} is not a line this file declares"
                )
            if seat in names:
                raise self.fail(f"{key}.seats", f"names {seat!r} twice")
            names.append(seat)
        owner = table.get("owner")
        if owner is not None:
            if not isinstance(owner, str) or owner not in names:
                raise self.fail(f"{key}.owner", f"{owner!r} is not a seat of the role")
            if not lines[owner].may_own:
                raise self.fail(
                    f"{key}.owner", f"line {owner} has may_own false, so cannot own it"
                )
        seconds = table.get("handoff_seconds", DEFAULT_HANDOFF_SECONDS)
        if (
            type(seconds) is not int
            or not MIN_HANDOFF_SECONDS <= seconds <= MAX_HANDOFF_SECONDS
        ):
            raise self.fail(
                f"{key}.handoff_seconds",
                f"must be a whole number from {MIN_HANDOFF_SECONDS} to"
                f" {MAX_HANDOFF_SECONDS}",
            )
        failover = table.get("failover", FailoverPolicy.AUTOMATIC.value)
        if failover not in tuple(FailoverPolicy):
            raise self.fail(
                f"{key}.failover",
                f"must be one of {', '.join(p.value for p in FailoverPolicy)}",
            )
        below = table.get("handoff_below_percent", DEFAULT_HANDOFF_BELOW_PERCENT)
        if type(below) is not int or not 0 <= below <= 100:
            raise self.fail(
                f"{key}.handoff_below_percent", "must be a whole number from 0 to 100"
            )
        reviews = table.get("reviews", [])
        if not isinstance(reviews, list):
            raise self.fail(f"{key}.reviews", "must be a list of role identifiers")
        reviewed = tuple(cast(list[object], reviews))
        try:
            check_reviews(role_id, reviewed)
        except InvalidField as error:
            raise self.fail(f"{key}.reviews", str(error)) from error
        return RoleDefinition(
            role_id=role_id,
            workdir=cast(str, workdir),
            seats=tuple(names),
            owner=owner,
            handoff_seconds=seconds,
            failover=FailoverPolicy(cast(str, failover)),
            handoff_below_percent=below,
            reviews=cast(tuple[str, ...], reviewed),
        )

    def wake(self, value: object, key: str, base: int) -> int:
        document = self.table(value, key, WAKE_KEYS)
        every = document.get("every_ticks", base)
        if type(every) is not int or not 1 <= every <= MAX_WAKE_EVERY:
            raise self.fail(
                f"{key}.every_ticks", f"must be an integer in [1, {MAX_WAKE_EVERY}]"
            )
        return every

    def sandbox(self, value: object, key: str) -> SandboxConfig | None:
        """A sandbox table from the file, which lacks operator authority."""
        if value is None:
            return None
        try:
            return parse_sandbox(value, operator=False)
        except SandboxError as error:
            where = f"{key}.{error.key}" if error.key else key
            raise ConfigFileError(
                self.path, str(error), key=key, line=self.line_of(where)
            ) from error

    def settings(self, value: object, key: str) -> SettingsConfig | None:
        """An engine settings table from the file."""
        if value is None:
            return None
        try:
            return parse_settings(value)
        except SettingsError as error:
            where = f"{key}.{error.key}" if error.key else key
            raise ConfigFileError(
                self.path, str(error), key=key, line=self.line_of(where)
            ) from error

    def profiles(self, value: object) -> dict[str, dict[str, object]]:
        if not isinstance(value, dict):
            raise self.fail("profiles", "must be a table")
        found: dict[str, dict[str, object]] = {}
        for name, profile in cast(dict[str, object], value).items():
            if ID_PATTERN.fullmatch(name) is None:
                raise self.fail(f"profiles.{name}", "is not a valid profile name")
            found[name] = self.table(profile, f"profiles.{name}", PROFILE_KEYS)
        return found

    def default_profile(
        self,
        value: object,
        profiles: Mapping[str, dict[str, object]],
        limits: Limits,
        wake: int,
    ) -> DefaultProfile | None:
        """``[daemon] default_profile``, checked whole as a line naming it would be,
        so a profile a client-created line could not run with refuses the file and
        not the line's creation."""
        if value is None:
            return None
        key = "daemon.default_profile"
        if not isinstance(value, str) or value not in profiles:
            raise self.fail(key, f"names no profile: {value!r}")
        profile = profiles[value]
        if profile.get("model") not in MODELS:
            raise self.fail(
                key,
                f"names profile {value!r}, which names no model, so the engine of"
                " the lines it applies to is unknown",
            )
        if "secrets" in profile:
            raise self.fail(
                key,
                f"names profile {value!r}, which grants secrets, and a line created"
                " through the client is granted none",
            )
        definition = self.line(
            value, {"profile": value}, profiles, limits, wake, key=key
        )
        return DefaultProfile(
            name=value,
            model=definition.model,
            engine=ENGINE_OF[definition.model],
            tools={
                name: item
                for name, item in profile.items()
                if name in TOOL_KEYS and name != "secrets"
            },
            sandbox=definition.config.sandbox,
            settings=definition.config.settings,
            git_ssh=definition.git_ssh,
        )

    def line(
        self,
        line_id: str,
        value: object,
        profiles: Mapping[str, dict[str, object]],
        limits: Limits,
        wake: int,
        key: str | None = None,
    ) -> LineDefinition:
        key = key or f"lines.{line_id}"
        if ID_PATTERN.fullmatch(line_id) is None:
            raise self.fail(key, "is not a valid line identifier")
        own = self.table(value, key, LINE_KEYS)
        merged: dict[str, object] = {}
        profile_sandbox: SandboxConfig | None = None
        profile_settings: SettingsConfig | None = None
        profile_name = own.get("profile")
        if profile_name is not None:
            if not isinstance(profile_name, str) or profile_name not in profiles:
                raise self.fail(f"{key}.profile", f"names no profile: {profile_name!r}")
            merged.update(profiles[profile_name])
            profile_sandbox = self.sandbox(
                profiles[profile_name].get("sandbox"),
                f"profiles.{profile_name}.sandbox",
            )
            profile_settings = self.settings(
                profiles[profile_name].get("settings"),
                f"profiles.{profile_name}.settings",
            )
        merged.update({k: v for k, v in own.items() if k != "profile"})
        model = merged.get("model")
        if model not in MODELS:
            raise self.fail(
                f"{key}.model", f"must be one of {list(MODELS)}, found {model!r}"
            )
        strategy_text = merged.get("strategy", Strategy.SUBSCRIPTION.value)
        try:
            strategy = Strategy(cast(str, strategy_text))
        except ValueError as error:
            choices = [s.value for s in Strategy]
            raise self.fail(f"{key}.strategy", f"must be one of {choices}") from error
        tools = {k: v for k, v in merged.items() if k in TOOL_KEYS and k != "secrets"}
        try:
            config = config_from_document(tools)
        except ConfigError as error:
            raise self.fail(key, str(error)) from error
        if self.root is not None:
            try:
                check_instructions(config.instructions, self.root)
            except ConfigError as error:
                where = f"{key}.instructions"
                if "instructions" not in own:
                    where = f"profiles.{profile_name}.instructions"
                raise self.fail(where, f"for line {line_id}, {error}") from error
        raw_secrets = merged.get("secrets", [])
        if (
            not isinstance(raw_secrets, list)
            or len(cast(list[object], raw_secrets)) > 256
        ):
            raise self.fail(f"{key}.secrets", "must be a list of at most 256 names")
        secret_names: list[str] = []
        for name in cast(list[object], raw_secrets):
            if (
                not isinstance(name, str)
                or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", name) is None
            ):
                raise self.fail(
                    f"{key}.secrets",
                    f"{name!r} is not an environment variable name",
                )
            if name in secret_names:
                raise self.fail(f"{key}.secrets", f"names {name!r} twice")
            secret_names.append(name)
        used_secrets = {
            name
            for _, server in config.mcp_servers
            for text in (
                server.command,
                *server.args,
                *(value for _, value in server.env),
                server.url,
                *(value for _, value in server.headers),
            )
            for name in references(text)
        }
        denied_secrets = sorted(used_secrets - set(secret_names))
        if denied_secrets:
            raise self.fail(
                f"{key}.secrets",
                "does not grant MCP variable(s) " + ", ".join(denied_secrets),
            )
        # Unlike the tool keys, sandbox and settings tables merge as Claude Code's
        # scopes do, so a line cannot drop a deny entry its profile adds.
        own_sandbox = self.sandbox(own.get("sandbox"), f"{key}.sandbox")
        own_settings = self.settings(own.get("settings"), f"{key}.settings")
        config = replace(
            config,
            sandbox=merge([profile_sandbox, own_sandbox]),
            settings=engine_settings.merge([profile_settings, own_settings]),
        )
        may_own = merged.get("may_own", True)
        if type(may_own) is not bool:
            raise self.fail(f"{key}.may_own", "must be a boolean")
        git_ssh = merged.get("git_ssh", False)
        if type(git_ssh) is not bool:
            raise self.fail(f"{key}.git_ssh", "must be a boolean")
        session = own.get("session")
        if session is not None:
            if not isinstance(session, str):
                raise self.fail(f"{key}.session", "must be text")
            try:
                LineSession(line_id, session)
            except InvalidField as error:
                raise self.fail(f"{key}.session", str(error)) from error
        return LineDefinition(
            line_id=line_id,
            model=cast(str, model),
            strategy=strategy,
            config=config,
            limits=None
            if "limits" not in merged
            else self.limits(merged["limits"], f"{key}.limits", limits),
            wake_every_ticks=None
            if "wake" not in merged
            else self.wake(merged["wake"], f"{key}.wake", wake),
            session=session,
            may_own=may_own,
            secret_names=tuple(sorted(secret_names)),
            git_ssh=git_ssh,
        )
