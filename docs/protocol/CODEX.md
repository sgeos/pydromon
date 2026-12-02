# Codex Engine

> **Navigation**: [Protocol](./README.md) | [Documentation Root](../README.md)

**Status.** Draft, written on 2026-10-25. Normative for Dromon's side. The Python module
`dromon.codex` implements it against Codex 0.164.0. **Fact, observed on 2026-11-01 with Codex 0.166.0.** That version refuses a configuration that defines a permissions profile without `default_permissions`, with "config defines `[permissions]` profiles but does not set `default_permissions`", so Dromon also passes `-c default_permissions="dromon-line"`. The app-server protocol is OpenAI's,
documented as experimental, and Dromon also relies on its experimental dynamic tools.

## Purpose

**Directed by the operator on 2026-10-25.** OpenAI models run on Dromon, tested with
GPT-6-Luna. A line whose driver names the `codex` engine runs its turns through
`codex app-server`, signed in by Codex itself on the operator's ChatGPT plan or with an
API key.

## Transport

Each turn starts `codex app-server` with standard input and output as the transport.
Messages are JSON-RPC requests, responses and notifications without a `jsonrpc` field,
one JSON object per line. Dromon reads one message at a time and answers every request
from the engine before reading on. The process is stopped when the turn ends.

## A turn

1. `initialize`, with `capabilities.experimentalApi` set, then `initialized`.
2. `account/read`. The account type `chatgpt` is a subscription and `apiKey` is API
   usage. Any other type is refused. The driver accepts or refuses the credential
   before any thread exists.
3. `thread/start` for a new line, or `thread/resume` with the stored thread
   identifier, with the driver's model, the line's working directory as `cwd`, which is
   its `workdir` as [`LINE_CONFIG.md`](LINE_CONFIG.md) specifies or the project root,
   `permissions` set to
   `dromon-line`, `approvalPolicy` set to `never` and `approvalsReviewer` set to `user`.
   A new thread also receives Dromon's own tools as `dynamicTools`. A thread is resumed
   only when the tools it started with are today's, as the tools section below
   specifies, and a new thread is started otherwise.
4. The response's `modelProvider` must be `openai`, its `activePermissionProfile` must
   be `dromon-line`, and its `model` is handed to the driver, which refuses any model
   but its own.
5. `mcpServerStatus/list` for the started thread must report every server as
   `disabled` with no tools and no true `enabled` flag. Every page is checked before
   `turn/start`. A malformed inventory, repeated or invalid cursor, more than 32
   pages or a status check exceeding 30 seconds refuses the turn. `app/list` must
   list nothing.
6. `turn/start` with the wake prompt as text and the line's effort, or the driver's.
7. Notifications become driver events until `turn/completed`. A started
   `dynamicToolCall` of one of Dromon's tools, a `commandExecution` for a line given
   `Bash`, or a `fileChange` for a line given `Edit` or `Write`, is tool use. A `reasoning` item is thinking, and a completed `agentMessage`
   is text. Any other tool item, and a `model/rerouted` to a model the driver refuses,
   interrupts the turn with `turn/interrupt` and refuses it.
8. `item/tool/call` requests run Dromon's tool and answer with `success` and text
   `contentItems`. Approval requests are declined, and any other request is answered
   with an error.
9. A subscription limit with a recognized structured error code is classified
   separately. Dromon includes a reset time when Codex reports one and holds the line
   for operator release, so the next tick does not retry against the same limit.

## Plan limits

**Fact, observed by the operator on 2026-10-27** from a Codex app-server with
GPT-6-Luna and no credit left, recorded in the operator's private probe store. The
messages arrived in this order.

1. A notice `account/rateLimits/updated` with `params.rateLimits.limitId` `premium`,
   `params.rateLimits.credits` equal to `{"hasCredits": false, "unlimited": false,
   "balance": "0"}`, and `primary`, `secondary`, `planType` and `rateLimitReachedType`
   all null.
2. A notice `thread/status/changed` with `status.type` `systemError`.
3. A notice `error` with `params.error.codexErrorInfo` `usageLimitExceeded`, in camel
   case, `params.willRetry` false, and a `params.error.message` that reads, with the
   apostrophe U+2019, as follows.

   ```text
   You’ve hit your usage limit. Visit https://chatgpt.com/settings/usage to purchase more credits or try again at Nov 1st, 2026 10:08 PM.
   ```

4. A notice `turn/completed` with `turn.status` `failed` and the same `turn.error`
   object.

**Implemented.** A turn that does not complete, after an `error` notice for the line's
thread or with a `turn.error` whose `codexErrorInfo` is exactly `usageLimitExceeded`,
ends as a plan limit and holds the line. A turn that completes after such a notice is
not a limit. The reset time is read from the message where it matches the wording
`try again at MON Dth, YYYY H:MM AM`, with English month abbreviations, and is recorded
with the provider's budget. **Inference.** Reading the time from the wording is an
inference about the wording, which a change to it defeats, leaving the reset unknown.
**Assumption.** The message names no time zone, so it is read in the local zone of the
daemon's host, which is the app-server's host, on the inference that Codex formats it
in its host's zone.

**Decided by the operator on 2026-10-27.** A notice whose `credits` has `hasCredits`
and `unlimited` both false, and whose `primary` and `secondary` are both present and
null, is the provider's budget at 0. That is the observed shape. The scheduler records
it with no reset as soon as the notice arrives, in a turn or between turns, and acts on
it before any turn fails. A repeated notice records nothing while the budget is spent.
The operator narrowed the rule to require both windows null on the same day, because
only an account with no plan window reported was observed, and whether an account with
allowance left in a window also reports `hasCredits` false is unknown. A notice with a
window, or without either window key, records nothing, even when the window is used up,
and an account whose plan window is spent is left to the turn's `usageLimitExceeded`
error.

**Inference, not observed in a live app-server error.** The structured codes
`plan_limit_reached`, `plan_limit_exceeded`, `usage_limit_reached` and
`usage_limit_exceeded` identify subscription limits. When Codex supplies no recognized
structured code, Dromon uses the specific phrases `plan limit`, `usage limit`,
`reached your limit`, `reached the usage limit` and `quota exceeded`. The generic word
`quota` does not classify an error. A live app-server error is needed to confirm this
vocabulary. A reported reset time is kept in the operator question that holds the line.
**Decided by the operator on 2026-10-27.** Since this vocabulary is inferred, a limit
read from it holds the line and asks, records no budget, and never moves a role. Only
the observed `usageLimitExceeded` shape above may fail a role over.

## Tools across threads

For `workdir_access: read`, the `dromon-line` permission profile marks the working
directory read-only and grants writes only to the line's own scratch, `tmp/lines/LINE`,
by its real path, which the daemon creates before the engine starts, walking each
component without following a link. **Changed on 2026-10-31, round 10 re-review, N2.**
The profile granted the whole of `tmp` before, which is the owner's scratch in a
role's worktree, so a read-only seat could write the owner's files there.
**Assumption, not probed.** Codex grants a directory inside a read workspace root by
its absolute path, as it does for `writable_paths`. An operator probe should confirm
that a read line can write its own scratch and not `tmp/` beside it. This setting is
part of the stored thread fingerprint, so a resumed thread with different access is
replaced before a turn starts.

**Changed on 2026-10-31, review of ebedeed, R1.** The owner of a role's worktree can
replace `tmp`, `tmp/lines` or `tmp/lines/LINE` between a read seat's turns, and a
grant made by real path would then follow a link into the owner's scratch. Each turn
therefore checks every one of those components with `lstat` before it builds the
profile, and refuses the turn when one is a symbolic link, is not a directory, or
cannot be read. The grant is the real path of the working directory joined with the
checked components, so no lookup after the check follows a link inside it.
**Residual risk, not probed.** A swap after the check and before Codex applies the
profile is not seen, and whether it would redirect the grant depends on how Codex
resolves the path at its start.

**Changed on 2026-10-31, review of ebedeed, G3.** A line with `workdir_access: write`
and no `Edit` or `Write` has a read workspace too. When it has `Bash`, the one tool
that could use a grant, it is given its own scratch as a read line is, which is where
`write_scratch` writes for it. A line with neither a shell nor read access is given
none, and its build touches nothing of its working directory.

**Decided by the operator on 2026-10-26.** **Fact, observed live on 2026-10-26.** A
resumed thread saw none of the tools Dromon added after it started.

**Inference, read on 2026-10-26 in the embedded strings of the installed Codex 0.164.0
binary, not tested live.** Codex gates its experimental request fields per method, and
its list names `thread/start.dynamicTools` but no `dynamicTools` for `thread/resume`,
whose own experimental fields are `history`, `path`, `runtimeWorkspaceRoots`,
`permissions`, `initialTurnsPage`, `activePermissionProfile` and `multiAgentMode`. So a
thread keeps the tools it was started with.

Dromon therefore stores a Codex line's engine session as the thread identifier, a
colon, and the first 16 hexadecimal digits of a Secure Hash Algorithm 256 digest.
**Fact.** The digest covers the effective permission profile, built-in tool names and
Dromon tool names. It includes protected and read-only paths and scratch grants. At each turn, a stored session whose fingerprint differs from
today's configuration, or that has none, as one stored before fingerprints existed or adopted
from elsewhere, is not resumed. A new thread is started with today's tools, and the
turn's text opens with a note telling the line that its earlier thread's context is
not available and that its mailbox, files and reports are unchanged.

## Process mark

**Decided by the operator on 2026-10-26.** The app-server is started with
`-c shell_environment_policy.set.DROMON_LINE_MARK="..."`, so the commands Codex runs
carry the line's mark and Codex's own processes do not. **Fact, read on 2026-10-26** in
the installed Codex 0.164.0 binary. Its help names `-c shell_environment_policy.inherit=all`
as an example override, and its configuration errors name `shell_environment_policy.set`.
That a `set` entry reaches every shell command is an inference from that, not yet
observed live.

## Isolation

Codex loads the operator's user configuration, which cannot be skipped by the
app-server. Dromon starts it with these arguments.

- `-c 'mcp_servers.NAME={enabled=false,command="/nonexistent/dromon-disabled-server"}'` for each standard
  input and output server, or a complete disabled table with
  `url="https://disabled.invalid/"` for each HTTP server, among the servers `codex mcp list --json` names.
  A name that is not a bare key is refused, because Codex rejects a quoted one.
- `--disable` for `apps`, `browser_use`, `browser_use_external`, `computer_use`,
  `goals`, `hooks`, `image_generation`, `in_app_browser`, `memories`, `multi_agent`,
  `plugins`, `remote_plugin`, `skill_mcp_dependency_install`, `skill_search`,
  `sleep_tool` and `tool_suggest`.
- `view_image` enabled only for a line given `ViewImage`, and disabled otherwise.
  See [Viewing an image](#viewing-an-image).
- `shell_tool` and `unified_exec` enabled only for a line given `Bash`, and disabled
  otherwise.
- `-c web_search="disabled"`.

**Fact, observed on 2026-10-25.** Without these arguments a GPT-6-Luna thread on the
operator's machine connected to the operator's mail, calendar, document, chat and task
servers, one of them with 47 tools. With them every server reported `disabled`, and
`config/read` reported web search and the disabled features as off. A
`-c mcp_servers={}` override did not remove any server.

## Permission profile

Every thread runs under `dromon-line`, a Codex permission profile that Dromon defines
on the app-server's command line as one inline TOML value, because Codex's `-c` parser
takes only bare keys and the profile's own keys need quoting. Codex's built-in
read-only sandbox would let a line read the event log and its stored credentials, and
its writable sandbox would let a line write them, so neither is used.

```toml
[permissions.dromon-line]
extends = ":workspace"

[permissions.dromon-line.filesystem]
":workspace_roots" = { "." = "write", ".git" = "read" }
"/real/path/of/project/.dromon" = "deny"
"/real/path/of/runtime" = "deny"
```

- The workspace root `.` is the line's working directory. Its relative `instructions`
  paths resolve there too.
- The workspace is `write` for a line given `Edit` or `Write`, and `read` otherwise.
- `.git` is always `read`, so a Codex line never commits. Codex documents that a
  profile extending `:workspace` keeps `.git` read-only, and a reported issue says it
  does not, so Dromon states it.
- The project's `read_only_paths` entries are resolved under this line's workdir and
  added as real paths with mode `read`. A `writable_paths` grant that overlaps one is
  refused.
- Each protected directory that exists, the state directory and the runtime
  directory, is denied as its real path.
- Existing operator paths `.ssh`, `.aws`, `.codex/auth.json`,
  `.cargo/credentials.toml`, `.pi/agent/auth.json`, `.grok/auth.json`, `.claude.json`,
  `.claude/.credentials.json`, `.netrc`, `.git-credentials`, `.gnupg`, `.npmrc`,
  `.pypirc`, `.docker/config.json`, `.kube/config` and `.config/gh/hosts.yml` from the
  shared `dromon.security_paths` list are denied by real absolute path. The list is not
  complete, and a project may contain other credential stores. **Fact, operator probe
  reported on 2026-10-31.** On 2026-10-31 a probe turn on `gpt-6-luna` signed in with
  `~/.codex/auth.json` denied. **Inference.** This suggests that the app-server reads
  its sign-in file outside the line sandbox. Whether a command in a live line is
  refused access to that file remains unverified.
- Existing `secret` directories under both the project root and the line's working
  directory are denied by real absolute path. This includes a worktree whose project
  root is elsewhere.
- An operator may set `writable_paths` to existing absolute directories for a Codex
  line given `Edit` or `Write`. Dromon resolves symbolic links, then refuses a grant
  that overlaps a credential or protected path. The operator is responsible for
  trusting each granted directory and its contents.
- Network access is off, as `:workspace` leaves it, so a Codex line cannot reach a
  local teacher.
- Codex's `:workspace` also leaves `$TMPDIR` and `/tmp` writable.

**Facts, verified on 2026-10-25 with Codex 0.164.0 on macOS.** Under the profile through
`codex sandbox -P`, a write in the workspace succeeded. Reading or writing `.dromon`,
writing `.git`, writing the home directory and reaching the network failed with
`Operation not permitted` or no connection. So did renaming `.dromon` or `.git` away,
replacing `.dromon` with another directory, a symbolic or hard link into it, and
changing its mode. An absolute deny on a runtime directory outside the workspace
refused reads and writes there. Through Dromon, a GPT-6-Luna line given `Edit` wrote a
file in the workspace, Codex rejected its edits to `.dromon` and `.git` with "patch
rejected: writing outside of the project", its shell read of `.dromon` failed, and in
the epagoge project the line ran the project's full gate, which passed.

**Fact, observed the same day.** Codex emits no item for an edit it rejects or for that
shell read, so these refusals remain invisible to Dromon's tool budget. When Codex does
announce a refused item, on `item/started` or `item/completed`, Dromon counts it once by
item identifier and interrupts the turn. A refusal that Codex reports through neither
notice cannot be counted by this adapter.

**Not verified.** Whether Codex profiles prevent shell writes through a symbolic link
that points outside the working directory. Dromon does not claim that the current
profile prevents that path.

**Not verified.** Whether a symbolic link inside the workspace that points to a
denied credential path is denied by the profile. Dromon has not tested that path.

**Not verified.** How Codex matches deny entries on case-insensitive filesystems. The
profile uses real absolute paths, but Dromon has not tested a case variant of a
credential path.

**Known window.** Credential and secret paths that do not exist when a turn's profile
is built are absent from that profile. Dromon rebuilds the profile for each turn, so a
path created during one turn is denied by the next profile, but the current turn may
still access it.

**Known window.** A protected path created during a turn is absent from that turn's
profile and is guarded when the next profile is built. A protected path that appears
inside an operator-granted directory may therefore be accessible for the rest of that
turn.

**Not verified.** A writable grant resolves its path when the profile is built. If an
ancestor of the granted directory is then renamed and replaced by a symbolic link, the
grant may follow the new target. The line does not normally control the granted
directory's ancestors, and Dromon has not reproduced this case.

## Credentials

Codex keeps its own login, and Dromon never reads, stores or forwards it. For a
subscription driver, Codex is started without `OPENAI_API_KEY`, `CODEX_API_KEY` and
`CODEX_ACCESS_TOKEN`, since Dromon starts the process and so controls its environment,
and the account must still read `chatgpt`. `OPENAI_BASE_URL` is refused for every
driver. **Fact, observed on 2026-10-25.** The operator's environment sets
`OPENAI_API_KEY`, and with it removed Codex reported a ChatGPT account.

## What a Codex line may have

| Configuration | On a Codex line |
|---|---|
| `builtin_tools` | `Bash`, which enables Codex's shell, `Edit` or `Write`, which make the workspace writable for Codex's file changes and its shell, and `ViewImage`, which enables `view_image` |
| `mcp_servers`, `inherit_account_mcp` | Refused, not yet supported |
| `sandbox`, `settings` | Refused, including the project's own tables, which `dromond` checks at start |
| `tool_policy`, `allowed_tools` | Accepted, with no effect beyond Dromon's own tools |
| `effort` | Passed with each turn |
| `instructions` | Their text becomes the thread's developer instructions |
| `claude_code_prompt` | Refused, since Codex uses its own instructions |
| `project_settings` | Refused, since it loads Claude Code's settings |
| `plugins` | Refused, since they are Claude Code plugins |

A configuration a Codex line cannot run is refused when the line is created or
configured.

## Viewing an image

**Round 11.** `view_image` was disabled for every line, so no Codex line could look
at an image. A line given `ViewImage` among its `builtin_tools` now starts the
app-server with `--enable view_image`, and every other line with `--disable view_image`,
as before. `image_generation` stays disabled for every line, and nothing here permits
generating or editing an image.

- **What the line may read.** `view_image` reads through Codex's own file access, so
  it can read what the `dromon-line` permission profile lets the line read and no more,
  and the profile denies Dromon's state, the runtime directory and the credential paths.
  Dromon adds no entry for it.
- **What Dromon checks.** When an `imageView` item starts, Dromon checks its `path`
  with `imageaccess.image_refusal`. The file must be inside the line's working
  directory and outside `.dromon`, `.git` and `secret`, a regular file of at most
  `MAX_IMAGE_BYTES`, 5 MiB, a png, jpg, jpeg, gif or webp by name, and wholly one
  complete container of that type, which `dromon.imageformat` checks over the whole file.
  A failure, or an item without a text `path`, interrupts the turn and refuses it with
  the reason. The item counts as one use of `ViewImage` in the driver's budget. An item
  that arrives before the response naming the turn cannot be interrupted at once, so the
  interrupt is sent as soon as the turn is named, and the turn is refused whatever
  follows. **Review of 1045994, I3.**
- **The limit that only the engine holds.** Codex emits the item as it handles the
  call, so Dromon's check stops the turn and is not shown to prevent the read. Whether
  the image reaches the model before the interrupt is not known. Codex
  decides how the image is resized and what it costs the model. Dromon bounds the file's
  bytes and not its dimensions.
- **Facts and inferences.** **Fact**, the string `imageView` is in the Codex 0.164.0
  binary beside `imageGeneration`, read on 2026-10-31. **Inference, not observed**,
  that the item has a string field `path` and that the app-server starts it before the
  image is read. Both are checked by the steps below, and a different field name refuses
  every view, which fails closed.

### Verify first, viewing an image

The operator runs these once, with Codex signed in to the plan, before relying on the
capability. Nothing here is run by a line.

1. Make a small synthetic image in a scratch project, for example a 64 by 64 png of
   one colour, with a text drawn on it that a model could not guess, such as a made up
   word. Keep it far under 5 MiB.
2. Create a Codex line there with `builtin_tools` of `["ViewImage"]` and
   `workdir_access` `read`, and ask it to view the file and report the word.
3. Record the turn with the probe's recording and confirm four things. The
   app-server's `config/read` reports `view_image` enabled and `image_generation`
   disabled. An `imageView` item arrives with a text `path`, and its name and field are
   as `IMAGE_ITEM` assumes. The line reports the word. The report counts one
   `ViewImage` use.
4. Repeat with a line without `ViewImage` and confirm that it cannot view the file,
   and that the arguments carry `--disable view_image`.
5. Repeat with a file named `.txt` and with a png over 5 MiB and confirm that each turn
   is refused with the reason. Repeat with a path outside the working directory, and
   with a path under `.dromon`, and confirm the same.
6. Note whether the item arrives before or after the image is read. If after, the
   limit above stands as written, and if before, record it here.

**Fact, observed live on 2026-11-01** by the operator, on gpt-6.1-terra with
`builtin_tools` of `["ViewImage"]` and `workdir_access` `read`. The daemon commit was
not recorded. The line viewed a synthetic png and reported its made up word. A Codex
line without `ViewImage` answered that no image viewing tool was available. A file
named `word.txt` was refused by name, as not a png, jpg, jpeg, gif or webp image, and
the refusal held the whole turn, as the check can only stop a turn. **Not shown.** That
the turn report counts one `ViewImage` use, since no operator command shows tool counts.
The oversize file, the path outside the working directory, the path under `.dromon`,
step 6 and the `--disable view_image` argument were not run on Codex.

## Verification

**Fact, verified on 2026-10-25 with Codex 0.164.0 and GPT-6-Luna on the operator's
ChatGPT plan.** The live tests of `tests/test_codex.py` and
`tests/test_scheduler.py` showed that a line resumes its thread with its dynamic tools,
calling `record` in its second turn with a word given in its first, and that a
GPT-6-Luna line sends a message to a Claude Haiku 5.5 line, which is woken and runs its
turn. `dromon probe --model gpt-6-luna` reported the subscription credential.

## Not at parity with Claude Code lines

- No MCP servers, no sandbox or settings documents, and no way to commit, since `.git`
  is always read-only. In a linked worktree `.git` is a file, and the common git
  directory, with its hooks and configuration, lies outside the workspace. It is not
  writable either, because the profile leaves everything outside the workspace
  read-only apart from the temporary directories. That rule comes from Codex's
  `:workspace` profile, which `dromon-line` extends. Dromon's own entries grant writes
  only to the workspace root and add denies, as `permission_profile` in
  `dromon.codex` shows. **Fact, observed on 2026-10-25** under the profile, as recorded
  above. A write in the home directory failed. Two exceptions follow from the same
  rule. A common git directory under `$TMPDIR` or `/tmp` would be writable. So would one
  inside the workspace, when a line's `workdir` contains another checkout's git
  directory, since only the workspace's own `.git` is held read-only.
- **A cache by default.** **Decided by the operator on 2026-10-26.** Codex starts with
  `XDG_CACHE_HOME` set to `dromon-cache-` and the user's number under the system
  temporary directory, which the profile leaves writable, unless the operator's
  environment sets it. The daemon creates it with mode 0700, and refuses the turn when
  it is a link, not a directory, owned by another user, or writable by its group or
  others, since on a shared temporary directory another user could make it first and
  plant cache entries. **Inference, not tested live.** Tools that honour it, uv among
  them, then have a writable cache. A cold cache still needs the network to fill, and a
  Codex line has none, so a tool that must download still fails until the cache holds
  what it needs.
- No extra writable paths. **Fact, observed on 2026-10-26 in pydromon.** uv could not
  write its cache in the home directory, so a Codex line runs the gate with
  `UV_CACHE_DIR` under `$TMPDIR` and `UV_OFFLINE=1`, which works while the environment
  already matches the lock. A tool that stats the state directory, as pytest's
  collection did, fails with `Operation not permitted`, because the profile denies its
  metadata too, so pydromon's pytest configuration ignores `.dromon`.
- Refused items announced by Codex count against the driver's tool budget. A refusal
  Codex reports through neither `item/started` nor `item/completed` remains invisible.
- Codex reports no cost, so cost limits do not count a Codex line's turns, and the
  driver's `max_turns` is not enforced. The tool budget still interrupts a turn.
- The app-server and dynamic tools are experimental, so a Codex update may break the
  adapter.
- **Inference, not checked.** Codex loads its usual `AGENTS.md` instruction files,
  while a Claude Code line loads no settings sources and so no `CLAUDE.md`.
- **A kept session.** **Decided by the operator on 2026-10-26** in round 3, at the
  request of a Codex line. A Codex line with `keep_session` keeps its app-server and
  thread between turns, as [`LINE_CONFIG.md`](LINE_CONFIG.md) specifies for kept
  sessions. Every Codex line runs under the `dromon-line` permission profile, so the
  rule that a kept line with a shell needs an enabled sandbox is met by construction.
  **From 2026-10-26** the ceiling, `keep_session_at_max` and the hard bound apply to
  the background terminals Dromon last listed, as to a Claude Code line's tasks, and an
  operator's stop closes a kept app-server that still lists the line's terminals once
  the stopped turn has ended. The app-server runs under Dromon's launcher, which is
  given the line's mark in a variable of its own and removes it, so Codex itself still
  does not carry the mark.
  - **Facts, read from the installed Codex 0.164.0 binary on 2026-10-26, not run.** The
    app-server has `thread/backgroundTerminals/list`, `thread/backgroundTerminals/terminate`
    and `thread/backgroundTerminals/clean`. A listed terminal has seven fields, of which
    `itemId`, `processId`, `osPid`, `cpuPercent` and `rssKb` were read. The list takes
    three parameters, termination two and cleaning one. Termination reports an invalid
    background terminal process identifier as an error. Resuming a thread that is
    already loaded logs that its overrides are ignored. The interactive client reports
    background terminals still running between turns, with commands to view and stop
    them.
  - **Inferences, for the live probe.** The parameters are `threadId` for the list and
    `threadId` with `processId` for termination. A terminal outlives the turn that
    started it while the app-server runs. Resuming the loaded thread returns its
    model, provider and active permission profile, so the checks can be made on it.
  - **Every check at every turn.** Before a kept app-server is used, the environment,
    the configuration, the MCP server listing, the instructions and Dromon's tools are
    checked and digested as at a new start, and any difference opens a new
    app-server. On the kept connection the account is read again, the loaded thread is
    resumed and its provider, model and permission profile checked, and the MCP server
    and app listings checked, all before the turn starts. Any refusal, and any failed
    request, closes the connection.
  - **A message router.** A pump reads every message. A response to a request made
    outside the turn's own loop resolves that request, so a Dromon tool can list
    terminals during a turn without a deadlock. Writes come from the turn, the pump, a
    tool's request and an interrupt, so each message is written whole under a lock.
    Between turns a request from the engine is refused, an approval declined, and a
    turn the engine begins by itself interrupted and noted. An interrupt is never sent
    without the turn's identifier, so a turn begun without one closes the app-server
    instead.
  - **The line's own terminals.** Dromon does not rely on the app-server scoping a
    listing to the thread. It records the process and item identifiers of every
    command execution the line's own turns report on the connection, and a listed
    terminal is the line's only if one of its identifiers matches.
  - **`list_background` and `stop_background`.** Only a Codex line with `keep_session`
    has them. The first lists the line's own background terminals, at most 64, with
    `process_id`, `os_pid` and `command`, where the command field's name was not read
    and is looked for as `command`, `commandLine` or `cmd`. The second takes a
    `process_id` of 1 to 128 characters, which must be in a fresh listing of the same
    thread, and terminates it. Both refuse when no Codex session is kept.
    Listings follow `nextCursor` for at most 16 pages. A malformed cursor, a walk that
    remains unfinished, or a result over 64 terminals is an error and the terminal
    state is treated as unknown. A failed listing preserves the last known terminal
    set and cannot trigger the idle deadline. The connection stays open until its hard
    bound or a later successful listing resolves the state.
  - **Closed output.** If the app-server closes standard output while its process stays
    alive, Dromon waits at most two seconds for process exit, then marks the connection
    dead and fails pending requests.
  - **Inherited usage.** On a resumed thread the first usage notice may include totals
    from earlier turns. Dromon subtracts that notice's latest call to establish the
    inherited baseline, so the current turn reports only its own usage.
  - **One lifecycle.** **Decided by the operator on 2026-10-26** in round 4. The last
    listing of the line's own terminals is the one source of both `list_background`
    and the status's task list, which also gives how many seconds ago it was listed and
    how many terminals the engine listed in all. A listing is made at the end of each
    turn, by `list_background`, and between turns by polling. Identifiers are matched
    as text whether the engine sends text or a whole number. Commands are named from
    the line's own command execution items when a listing gives none.
  - **Exit code and output.** **Decided by the operator on 2026-10-26** in round 5. When
    the engine reports a `commandExecution` item completed, in a turn or between
    turns, its `exitCode` and `aggregatedOutput` are kept for the line's own command,
    by its process and item identifiers. A completion, in a turn or between turns,
    counts only when its item identifier is already the line's, since a process
    identifier names a process and not the item, and Dromon does not rely on the
    engine scoping items to the thread. At the cap of 1,024 identifiers the oldest are
    forgotten one at a time, with their commands and completions, but never one that
    names a terminal still listed or an end still waiting to be noted. A terminal's end found by a listing
    waits up to one polling interval for that report, and the note then gives the exit
    code and the first lines of the output, quoted as data, or says that the engine
    reported neither. **Inference, not run.** The field names are those the
    app-server's items use for a finished command.
  - **Why the two views disagreed.** **Not established.** The luna line saw a task in
    the status that `list_background` did not list. In round 3 the status showed the
    listing taken at the end of the previous turn, while the tool listed afresh, so the
    two were taken at different times. Round 3 also matched identifiers as text only,
    and the task's identifier, 59780, looks like a number. Either could explain it, and
    the raw listing was not kept to tell which. The status now gives the listing's age
    and the engine's count, which will show the difference if it happens again.
  - **A note when a terminal ends.** Codex was not found to report a terminal's end, so
    while the line has a listed terminal, a kept connection lists its terminals again
    between turns, at most once every 15 seconds, and stops after 3 failed listings
    until the next turn ends. A terminal that a listing no longer holds, other than one
    the line stopped with `stop_background` or saw end in a listing of its own turn,
    wakes the line with the same task-end note, with the status `ended`, since the
    listing gives no exit code. An end found by the listing after a turn is noted too,
    since the engine does not tell the model that a terminal ended.

## Active writer recovery

**Fact.** Round 14 operator mail records two `thread/resume` refusals reporting that
the thread already has an active writer. Dromon retries that specific error once after
0.25 seconds. A second refusal starts a new thread without resuming the contested
thread again. The first prompt explains the replacement and the loss of earlier
thread context. Mail, standing brief and worktree files belong to the line and remain.
Other remote procedure call errors and plan limits retain their existing handling.
If starting the replacement fails, the refusal explains what another resume retries.

**Fact.** Dromon calls `thread/resume` before each kept turn even when the same
app-server loaded that thread on the preceding turn.

**Implementing agent observation, not verified by review.** Read-only inspection
of the installed executable found the active writer
refusal beside diagnostics for acquiring, inspecting and removing stale thread writer
locks. The executable also names `rollout/src/writer_lock.rs` and contains a
coordination-lock diagnostic saying another Codex process may be suspended on this
or another host. No capture accompanies this observation.

**Inference.** The refusal concerns ownership of a thread writer lock rather than
account authentication. Dromon does not remove those locks or terminate an unknown
owner as part of recovery.

**Hypothesis.** The retained app-server itself, another surviving app-server or
incomplete writer cleanup may hold the thread. The recorded error does not identify the writer process. Official
OpenAI documentation could not be fetched from the implementation sandbox because
its host could not be resolved. No credential file or live engine was used to diagnose
this condition. The retry and replacement are covered by scripted exchanges.

**Fact.** A kept app-server configuration change closes its connection. The persisted
thread digest also includes its permission profile, so the new connection starts a
new thread when that profile changes rather than resuming a thread with old grants.
The digest records the exact launch profile even if a protected path appears during
the turn. It is not recomputed from changed paths when recording the result.
Existing sessions with the older digest format are replaced once on their next turn.

**Fact.** A `codex mcp list` entry without a text `name` is ignored only when it has
Boolean `enabled=false`. Named entries still receive disabling overrides regardless
of their initial state. Every other nameless entry is refused with its array entry
and field identified.
This does not repair a failure inside Codex before its listing returns.


Historical evidence. The complete transport-matched tables below supersede the
sparse workaround described in this paragraph.

**Fact, observed by the operator on 2026-11-01 with Codex 0.166.0.** A round 14
change supplied a complete disabled standard input and output transport,
`{enabled=false,command="/usr/bin/false",args=[]}`, for each named server. Merged
over a server the operator defines by `url`, it gave "url is not supported for stdio
in `mcp_servers.slack`". Codex then used its defaults, refused the permission profile
without `default_permissions`, and failed `account/read` with "failed to load
workspace requirements: invalid data", so every Codex line failed. Dromon is back to
the sparse `enabled=false` override, which a live `account/read` showed working with
every server of the operator's listing. Dromon also passes `default_permissions` now,
which is harmless with a valid configuration. A listed server absent from the local
configuration, the case another project reported, is not handled, and its sparse
override may give "invalid transport". The post-start checks still require zero
server tools.

**Fact.** The original reported account initialization failure was not reproduced
here. The operator identified Codex but supplied no error text or missing field.
Tests verify the generated configuration as parsed TOML. Official configuration
documentation could not be fetched because developers.openai.com did not resolve.
Actual Codex configuration merging and account initialization remain unverified.


**Fact.** A failed writer replacement retains the original stored session identifier
in the cached adapter, so a later turn retries resume recovery. A replacement that
returns the contested identifier is refused before prompting. Tests cover both
paths. A disallowed dynamic tool completion without a matching denied request
interrupts the turn, including when only the turn completion arrives. Notifications
alone do not establish that execution required Dromon's response.

## Round 15 transport-aware disabling

**Fact.** Dromon retains each listing entry's name and transport kind. A reported `stdio` transport requires a nonempty command, and a reported
`streamable_http` transport requires a nonempty URL. Unknown or malformed transports
are refused with the entry index and field, without echoing transport values.
Round 20 supersedes the earlier inert table fallback. A missing or null transport
now refuses startup. Existing transports receive complete disabled placeholder tables of their own kind. Conflicting duplicate names are refused. Transport addresses and
credentials are not retained by the listing parser.

Historical inference. The round 15 fallback was intended to preserve URL
transports while giving entries without transports a complete disabled configuration.
Round 20 replaces that fallback with refusal. Parsed TOML tests model table merging
and do not establish actual engine configuration merging. Post-start zero
server-tool checks remain necessary. No live launch was performed in the sandbox.
Official OpenAI documentation could not be fetched because its host did not resolve.


## No prompt startup check

Fact. `dromon check-engines` and restart preflight reuse the turn startup path,
including server listing, generated launch arguments, initialization, account
reading and fresh thread isolation checks. The connection closes before
`turn/start`. The check therefore catches launch and configuration merge failures
without a model query. It can create an unused thread record. It does not establish
that post-prompt model behavior or resumed session recovery will succeed.


## Round 20 configuration context

Fact. The server listing runs for each line before every turn and startup check,
including a kept or resumed session. It uses that line's working directory and
filtered engine environment, including the same home and executable search path as
its app-server. Launcher control variables are removed from the listing environment
as they are before the app-server executes. `CODEX_HOME` remains reserved and is
excluded from both commands under the existing environment policy. Dromon does not
read Codex configuration files directly or use a daemon-wide server inventory.
Executable lookup considers only absolute entries in the line's search path.
Relative and empty entries are ignored. A missing search path uses the operating
system default rather than the daemon's search path. The selected executable is
resolved through symbolic links and refused if its selected path or resolved target
is inside the workspace, scratch, a temporary or cache directory, or an
operator-granted writable directory. Both commands receive these write grants.
The resolver returns the absolute resolved executable path that it selected.

Fact. The listing runs outside the launcher's isolation. Tests before the review
fix confirmed that a relative or empty search entry could execute a planted
stand-in in the workspace. Tests after the fix require refusal without executing
that stand-in. Absolute writable entries and symbolic links into the workspace
are also refused. The command environment removes relative, empty and writable
search directories before either command starts, so an interpreter selected by an
`env` shebang cannot use those directories either. This restriction also applies
to the search path inherited by the app-server.

Assumption. The operator controls the installation and its interpreter and helper
dependencies in retained search directories. Dromon does not inspect arbitrary
program dependencies or detect hard links to writable executable content. It does
not lock an installation against replacement between checking and execution.
The workspace is excluded conservatively even for a read-only line. Installations
inside an excluded root must be moved to an operator-controlled installation
outside those roots. No fallback executable is invented after an unsafe selection.

Fact. Previously the listing inherited the daemon's working directory while the
app-server used the line's worktree. A deterministic test with a root project
`.codex/config.toml` and a separate worktree reproduces an override for a root-only
server. Such an override can create a table without a transport in the worktree.
Only names returned by the line's own listing now receive disabling overrides.
Every named listing entry must describe a supported transport with a nonblank
command or Uniform Resource Locator. Missing or malformed transport information
refuses startup with a listing field reason before any app-server connection.
An invalid server name is identified only by its zero-based position in the
listing, never by its text. Server names are untrusted and can contain sensitive
values or line breaks. Tests require that neither reaches the refusal.
Dromon does not invent a transport to repair an incomplete configuration.

Fact. Tests use a configuration-reading stand-in and scripted initialization,
without querying a model. They cover separate line directories, environment
filtering, executable lookup and refusals before connection. They do not verify
Codex's own project trust rules or configuration merge behavior live.

Residual. Configuration files and executable files can change between listing and
startup. Dromon does not lock them or snapshot Codex's configuration hierarchy.
After initialize, account verification and thread opening, the started app-server's
`mcpServerStatus/list` inventory is checked before any prompt, including all pages
up to the stated limit. Tests add an enabled server after the disk listing and
require refusal before `turn/start`, without echoing the server name.

Inference. This detects a server added during the window if the app-server reports
its current inventory completely and accurately. It does not prove that the server
did not already start or connect before the check, and cannot undo such effects.
The status method is already used by the adapter. Its completeness on the installed
Codex version has not been independently verified live. A dishonest or incomplete
inventory can escape detection.

Bound. The external listing has a 60 second subprocess timeout. Engine startup
checks have a 90 second asynchronous deadline and the status inventory has a 30
second asynchronous deadline and a 32 page limit. Normal fresh initialization and
account and thread responses do not have a whole-startup deadline. Therefore there
is no proven finite elapsed-time bound on the entire listing-to-status window for
normal fresh turns. These deadlines are cooperative, not hard real-time bounds.
A kept app-server
retains the configuration loaded at its launch, and each turn checks its live
isolation state. Refreshing its disk configuration requires reopening the process.

### Other engines

Fact from code inspection. Claude Code checks project settings against the line's
working directory and passes that directory to its software development kit.
Project setting sources are disabled unless explicitly enabled. Grok inspects
server state on the line's launched connection rather than using an external
server listing. Cursor and Antigravity check the line workspace and pass it to
their connection factories. None uses the Codex listing and override mechanism.

Fact from code inspection. Pi starts its session in the line's working directory,
but its separate `pi auth check` receives an environment without an explicit working
directory. Inference. This is a similar context mismatch if Pi authentication
resolution depends on project configuration. That dependency has not been reproduced
and the Pi authentication path is unchanged in this fix. These observations do not
establish equivalent behavior in installed engines or live provider sessions.


### Codex 0.171.0 metadata experiment

Fact reported by the operator on 2026-11-22. With Codex 0.171.0 and an isolated
home, a project directory listing showed a server that a separate worktree listing
did not show. The worktree app-server initialized with no override, exited with
`invalid transport` before any answer with an undefined server disable override,
and initialized with a complete disabled transport. No isolated account request
received an answer. With the signed-in home, no override allowed initialization
and account reading. An undefined server disable override again failed before
initialization. No model prompt was sent. This seat did not execute that experiment.

Inference. Using the line's own listing prevents the demonstrated undefined server
override failure. The experiment does not reproduce an `account/read` error saying
`failed to load workspace requirements` and `invalid data`. That earlier experiment did not establish its cause. The later observation below
supersedes this uncertainty.

Fact from Dromon code inspection. The disabling override is the only Codex server
table Dromon generates. Codex lines reject configured server tables and account
server inheritance. Dromon sends `account/read` with empty parameters and writes no
Codex configuration file. The command that prints external agent configuration
includes a command transport and does not install it into Codex. No alternative
Dromon writer explaining the workspace requirement error was found.


### Complete disabling overrides

Fact reported by the operator on 2026-11-22. Twenty-four no-model observations
isolated a project-defined streamable HTTP server override as the trigger on
Codex 0.171.0. A bare disabling field allowed initialization but caused
`account/read` to return error `-32603` with `failed to load workspace requirements`
and `invalid data`. Omitting that override succeeded. A home-defined server did
not show the failure. A complete disabled table using either placeholder transport
allowed account reading. Status reported null runtime state and the HTTP case
reported the placeholder origin. This seat did not run those live experiments.

Inference. The workspace requirements loader rejects a command-line server table
without a transport when the original definition lives in another layer. Earlier
success with a home-defined server did not establish project-layer compatibility.

Fact. Dromon now emits a complete table for each listed server. A streamable HTTP
transport gets `{enabled=false,url="https://disabled.invalid/"}`. A standard input
and output transport gets `{enabled=false,command="/nonexistent/dromon-disabled-server"}`. Matching the listed
kind avoids mixing a real URL with a command transport during configuration merge.
Only identity and transport kind are retained. Real commands, arguments, addresses,
headers and environment values are not copied into overrides. The reserved `.invalid`
name is reserved by RFC 6761 and prevents a placeholder origin from resolving.
The standard input and output placeholder is an absolute absent path under a
root-owned directory outside line-writable roots. It performs no search through
PATH if disabling fails. Assumption. The operator does not create that path or
grant a line write access to its root. Neither placeholder substitutes for the
post-start checks.
Disabling remains required even though the transport is inert.

Fact. The started process must report an explicit null `runtimeStatus` for every
server, with no tools and an exact JSON boolean false enabled flag. Missing or malformed
enabled flags are refused, including numeric and string values. Missing status and all
non-null statuses refuse prompting. The bounded pagination check remains active.
This observes startup state and cannot undo prior side effects or prove inventory
completeness. Scripted tests cover both configuration layers and exact arguments.
They do not establish live installed-engine compatibility.

Fact from code inspection. Other command-line overrides set feature scalars,
`default_permissions`, a complete permissions profile and individual shell
environment variables. Dromon generates no other server table. Inference. Those
other overrides have no demonstrated instance of this transport-layer defect.
Their engine-specific merge semantics remain an external compatibility assumption.

## Transcript storage and retention

Fact from installed package inspection on 2026-12-01. The installed Codex package
reports version 0.171.0. Its executable names rollout writers, rollout paths,
writer locks and archived sessions. A bounded filename-only sample of the local
user Codex directory found rollout JSON Lines files under `~/.codex/sessions`
with three date-directory levels. No transcript contents were read. The sample
does not establish the mapping of any particular line to a rollout file.

Fact from Dromon code inspection. Dromon excludes `CODEX_HOME` from the engine
environment and does not select a per-line transcript directory. It stores a
thread identifier and tools fingerprint. Kept sessions reuse their app-server
and resumed sessions use `thread/resume` with that identifier. `excludeTurns`
reduces the response Dromon receives and does not request deletion of history.
Dromon has no byte limit, transcript rotation, archival or retention policy.
Closing an app-server does not request deletion of its thread. Compaction does
not establish a bound on persisted rollout size.

Inference. A kept or repeatedly resumed thread can accumulate persisted history
without a bound enforced by Dromon. Installed binary strings alone do not prove
whether this Codex build has internal compression or pruning limits. Neither the
reported multi-gigabyte file nor a live append experiment was verified here.
The exact active rollout path and all external writers remain unknown to Dromon.

Proposal. Use a per-line ownership index of engine-reported rollout identities,
a configurable byte budget and a durable live-writer registry before retention.
At a safe turn boundary, a thread exceeding its budget would close and start a
new thread with the line's existing mailbox, brief and files. Delete old files
only after all owners release the thread and the engine confirms no writer.
A grace period or file age alone is not proof of inactivity. Rotation must also
handle resumed threads, crashed writers and another daemon sharing the same home.

Inference. Automatic deletion is not a small safe change under the current shared
home and incomplete writer inventory. No transcript was deleted, truncated,
renamed or rotated. The proposal requires engine lifecycle support and explicit
ownership before it can guarantee that live transcripts remain intact. An age
sweep of the shared sessions directory would not satisfy that guarantee.


## Failed turn diagnostics

A failed turn retains the engine error message as untrusted text. The scheduler
normalises control characters before masking credentials and home paths, then
screens the complete masked message before shortening it. Exact registered
credentials are also scrubbed before normalisation. Pattern masking permits
whitespace around a credential assignment separator. An arbitrary unknown secret
cannot be guaranteed masked. A screening
error withholds the diagnostic. Messages above 65536 characters are withheld whole.
The existing closing_reason field stores at most 240 characters. Status labels
this text as an untrusted engine diagnostic. Failure hold questions and daemon
log lines include only the fixed failure cause and class, because hold questions
reach operator relays. They never quote the diagnostic. Text is evidence
of what the provider stated and does not establish the cause independently.

Known code and type identifiers select fixed classes. The content_filter,
safety_refusal and policy_violation identifiers map to provider_safety_refusal.
Known connection failures map to transport_failure and context window errors to
context_limit. Unknown identifiers retain the generic failed class. Classification
does not infer a safety refusal from message wording. Missing identifiers therefore
cannot reliably distinguish an unclassified provider refusal from another failure.
The turn/completed error object is the source. The adapter does not read transcripts.

Fact. The adapter audit found that Claude Code retains the result subtype but its
turn report drops the result error list. Cursor retains success or error and drops
additional result diagnostics. Antigravity maps Agent Client Protocol stop reasons
to result subtypes and can collapse refusal to error. Pi retains stopReason but
does not copy errorMessage from assistant messages. Grok retains the stop reason,
including refusal. These returned-result paths are unchanged by this Codex fix.
Exceptions raised by these adapters already use the screened closing reason path.
An exception diagnostic can differ from a provider error on a returned result.

The event schema is unchanged. Existing closing_reason codec registration,
credential classification and replay behavior apply. No state change or state pin
is required because applying an event has the same meaning.
