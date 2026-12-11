# ARCHITECTURE.md — Technical specification

[日本語版 / Japanese](docs/ja/ARCHITECTURE.md)

This is the authoritative technical description of **gemini-local-agent-orchestrator**. When this document and other
docs disagree, this one wins; when this document and the code disagree, the code wins (please open an issue).
For the threat model see [SECURITY.md](SECURITY.md).

## 1. Components

| File | Role |
| --- | --- |
| `public_server.py` | Public (auth-required) mode. Flask + Authlib OAuth 2.0 authorization server and the Streamable HTTP MCP endpoint `/mcp`, served by waitress on `127.0.0.1:8766` (16 threads). |
| `jobs.py` | Job manager: queue, slots, scheduling, worker launch (Windows Job Object), snapshots, diffs, reports, resume / handoff. |
| `workspace.py` | Workspace root validation and the read-only `workspace_*` tools; exclusion rules; snapshot scanning. |
| `actions.py` | `actions.json` schema, validation, placeholder substitution, `action_list` / `action_run` definitions, `run-http` / `run-mcp` helpers. |
| `action_admin.py` | Operator CLI to add / test / list / remove actions. |
| `job_admin.py` | Operator CLI to approve / reject jobs that require local approval. |
| `setup-public.ps1` / `public_setup.py` | Interactive initial setup; writes the DPAPI-encrypted config `.private\public-config.dpapi`. |
| `start-public.ps1` | Decrypts the config into process-only `MCP_*` variables and starts `public_server.py`. |
| `autostart.ps1` | Registers a Task Scheduler task that runs `start-public.ps1` at logon. |
| `server.py` | Local-only verification server (`127.0.0.1:8765`, no auth, `read_sample` only). Never expose it. |

Dependencies of the public mode: `Authlib>=1.9,<2`, `Flask>=3,<4`, `waitress>=3,<4`. Everything else is the Python
standard library.

## 2. OAuth 2.0 and MCP flow

```mermaid
sequenceDiagram
    participant G as Gemini (web)
    participant T as Tailscale Funnel
    participant S as public_server.py
    participant U as Operator (browser)
    G->>T: GET /.well-known/oauth-protected-resource/mcp
    T->>S: (proxied to 127.0.0.1:8766)
    S-->>G: resource metadata (RFC 9728), scope mcp:bridge
    G->>S: GET /.well-known/oauth-authorization-server (RFC 8414)
    G->>U: redirect to /oauth/authorize (PKCE S256, redirect_uri)
    U->>S: operator password (scrypt check, lockout)
    S-->>G: 302 redirect_uri?code=... (code valid 5 min, single use)
    G->>S: POST /oauth/token (client secret + code_verifier)
    S-->>G: access token (1 h) + refresh token (30 days)
    G->>S: POST /mcp  Authorization: Bearer <access>
    S-->>G: JSON-RPC result (tools/list, tools/call, ...)
    G->>S: POST /oauth/token grant_type=refresh_token
    S-->>G: new access token, SAME refresh token, expiry reset to now + 30 days
```

Endpoints:

| Path | Purpose |
| --- | --- |
| `/.well-known/oauth-protected-resource` and `.../mcp` | Protected resource metadata (RFC 9728). |
| `/.well-known/oauth-authorization-server` | Authorization server metadata (RFC 8414). |
| `/oauth/authorize` | Consent page (GET) and password check (POST). |
| `/oauth/token` | `authorization_code` and `refresh_token` grants. `resource`, if sent, must equal `<base>/mcp` (RFC 8707). |
| `/oauth/revoke` | Token revocation (RFC 7009); revokes the access + refresh pair. |
| `/mcp` | MCP JSON-RPC over HTTP POST, Bearer token required (GET / DELETE → 405). |

Rules enforced by the server:

- **One pre-registered confidential client** (no dynamic registration). Secret stored as SHA-256 only;
  `client_secret_basic` or `client_secret_post`.
- **PKCE S256 only.** `plain` and missing challenges are rejected.
- **redirect_uri** must exactly equal a registered value, and registered values must be on one of Google's official
  hosts (`oauth-redirect[-sandbox|-test].googleusercontent.com`) with path `/r/<id>` or `/a/<id>`.
- **Scope:** a single scope, `mcp:bridge`. Refresh tokens saved under an older scope are not restored.
- **Operator authentication:** scrypt hash; 5 failures within 15 minutes lock sign-in.
- **Token storage:** authorization codes and access tokens are kept in memory as SHA-256 hashes and die with the
  process. Refresh tokens are **non-rotating** (required by Google persistent linking) with a **sliding 30-day expiry**;
  their SHA-256 hashes (never the plain values) plus client ID, resource, scope and expiry are written atomically to
  `.private\refresh-tokens.json` (max 20 entries) and restored at startup if client ID and resource still match.
- **Request hygiene:** `Host` must be the public host or `127.0.0.1/localhost:<port>`; `Origin`, if present, must be
  the public base URL; JSON bodies only; 64 KB request limit (Flask `MAX_CONTENT_LENGTH`; 1 MB on Waitress). The access log records method, path, status and fixed
  reason tags only.

MCP: protocol versions `2025-11-25`, `2025-06-18`, `2025-03-26`; stateless (no session header, no SSE). Batch requests
are rejected. Tool results are JSON text in `content[0].text` with `isError` set on failure.

## 3. Server modes

| Settings | Mode | Tools |
| --- | --- | --- |
| (none) | read-only | `read_sample` |
| `MCP_JOBS_ENABLED=1` only | dummy-project jobs (verification) | `read_sample`, `job_submit`, `job_get`, `job_cancel`, `job_list`; every job needs `job_admin.py approve` |
| `MCP_WORKSPACE_ROOT=<folder>` | **direct-edit mode** (normal use) | all 13 tools: `read_sample`, `job_submit`, `job_get`, `job_cancel`, `job_list`, `job_wait`, `job_revert`, `workspace_list`, `workspace_read`, `workspace_search`, `action_list`, `action_run`, `model_list` |

`MCP_GPT_ENABLED=1` and/or `MCP_AGY_ENABLED=1` add the `engine` argument (its enum lists only the enabled engines:
`claude`, then `gpt`, then `agy`). In direct-edit mode, Claude Code CLI jobs (`engine="claude"`) and action jobs start
automatically; Codex CLI jobs (`engine="gpt"`) start automatically only with `MCP_GPT_AUTO_START=1` and Antigravity
CLI jobs (`engine="agy"`) only with `MCP_AGY_AUTO_START=1`, otherwise they wait up to 30 minutes for
`job_admin.py approve`.

## 4. Jobs

### 4.1 Kinds and slots

| Kind (`mode`) | Created by | Concurrent limit | Writes files? |
| --- | --- | --- | --- |
| `edit` | `job_submit` (default) | **1** (pending + running) | yes, directly in the workspace |
| `research` | `job_submit(mode="research")` | **2**, alongside the edit job | no (no snapshot, no diff) |
| `action` | `action_run` | **1** | only its output file under `outputs\` (plus whatever the registered command does) |
| scheduled (any kind) | `continue_from` / `after` pointing at an unfinished job | **5** in total; do not use the slots above while waiting | — |

When a slot is full the call returns `error: "busy"` with the active job IDs.

### 4.2 State machine

```mermaid
stateDiagram-v2
    [*] --> pending: job_submit / action_run
    pending --> pending: scheduled (wait_for parent)
    pending --> running: slot free (auto start)\nor approved (GPT without auto-start)
    pending --> failed: parent_failed / handoff_unavailable
    pending --> expired: approval_timeout (30 min)
    pending --> rejected: rejected_by_operator
    pending --> cancelled: job_cancel
    running --> succeeded
    running --> failed: timeout / cli_failed / resume_failed / ...
    running --> cancelled: job_cancel
    succeeded --> [*]
    failed --> [*]
    cancelled --> [*]
    expired --> [*]
    rejected --> [*]
```

Terminal states: `succeeded`, `failed`, `cancelled`, `expired`, `rejected`. Common `reason` codes:

| Group | Codes |
| --- | --- |
| Stopped by the gateway | `cancelled`, `timeout`, `output_limit` (2 MB stdout+stderr), `gateway_shutdown`, `gateway_restarted`, `gpt_usage_limit` |
| Worker result | `cli_failed`, `cli_output_invalid`, `cli_reported_error`, `resume_failed`, `launch_failed`, `cli_changed` |
| Scheduling | `parent_failed`, `handoff_unavailable`, `approval_timeout` |
| Post-run safety checks | `base_modified`, `files_written_outside_work`, `excluded_paths_modified`, `unsafe_work_tree`, `report_unavailable`, `diff_unavailable` |
| Workspace | `workspace_unavailable`, `workspace_unsafe`, `workspace_too_large`, `workspace_error` |
| Actions | `action_invalid`, `action_mismatch`, `input_mismatch`, `input_unavailable`, `action_invalid_input`, `output_unavailable` |

Warnings (the job keeps its state; `job_get` shows `warnings` only when there are any): `model_mismatch` — none of the
models Claude Code CLI reported (`modelUsage`) is the requested one. A report counts as a match only if it equals the requested
id, optionally followed by a `-YYYYMMDD` date and / or a `[variant]` suffix such as `[1m]` (case-insensitive).

Unfinished jobs found at startup are marked `failed` / `gateway_restarted` and are never resumed automatically.
The newest 50 job folders are kept in `.jobs\`; older finished ones are deleted automatically.

### 4.3 Edit job lifecycle (direct-edit mode)

1. Snapshot the workspace into `.jobs\<id>\base` (comparison only; excluded names and `outputs\` are skipped;
   limits 5,000 files / 100 MB; links and junctions are never followed). Also fingerprint the excluded names
   (`.git`, `.claude`, `.codex`, `.gemini`, `.antigravity`, `.venv`, `venv`, `node_modules`, `.env*`, key files, …):
   relative name, type, size and
   modification time only — file contents are never read; kept in memory only; up to 500,000 entries, otherwise the
   job fails with `workspace_too_large` before it starts.
2. Launch the worker with the workspace as `cwd`, the instruction on **stdin** after a fixed preamble.
3. Supervise: per-job timeout (`timeout_min`, default 20, max 60), output limit, cancellation.
4. Rescan, build a unified diff (256 KB cap) and the changed-file list, run the safety checks, save the report.
   Anything added, changed or deleted under the excluded names fails the job with `excluded_paths_modified`
   (`job_get` shows only the code; the server log lists the affected excluded paths, never their contents). A link
   or junction that was not there before the run fails it with `unsafe_work_tree`. The diff is still produced.
   If the diff could be built, the SHA-256 after the run of **every** added / changed / deleted path (deleted →
   `null`; not cut at the 500-entry `changes` limit) is stored in `job.json` as `post_hashes` for `job_revert` (4.8).
5. **No automatic rollback**: changes stay in the workspace whatever the final state. `job_revert` (4.8) undoes a
   finished edit job only when asked.

### 4.4 `job_submit` arguments

| Argument | Values | Default |
| --- | --- | --- |
| `instruction` | 1–8000 characters, no control characters except tab / newline | required |
| `mode` | `edit` / `research` | `edit`; with `continue_from`, the parent's mode |
| `engine` | `claude` / `gpt` (only with `MCP_GPT_ENABLED=1`) / `agy` (only with `MCP_AGY_ENABLED=1`) | parent's engine with `continue_from`; `gpt` for `research` when GPT is enabled; otherwise `claude` |
| `model` | `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`; a model id or an alias, resolved with the model table (4.7) | see 4.7; same engine continuation keeps the parent's |
| `effort` | `low` / `medium` / `high` / `xhigh` / `max` | see 4.7; same engine continuation keeps the parent's |
| `continue_from` | 32-hex job ID | — |
| `timeout_min` | 1–60 | 20 (never inherited) |
| `wait_sec` | integer 0–45 (direct-edit mode only; also on `action_run`) | 0 |
| `label` | tag for a conversation / project (direct-edit mode only; also on `action_run`): trimmed, then 1–40 characters matching Python's `\w[\w .-]{0,39}` — Unicode letters (Japanese included), digits, `_`, space, `-`, `.`; other symbols and control characters → `INVALID_PARAMS`. The JSON Schema has only `minLength` / `maxLength` (an ECMAScript `\w` pattern would reject Japanese) | the parent's label with `continue_from` (or `after`); otherwise none (`null`) |

**`label`** is stored in `job.json` and echoed by `job_submit` / `action_run`, `job_get`, `job_list` and the
`active_jobs` of a `busy` error (`null` when unset). It is a search tag only — not an authorization or isolation
boundary: every job stays visible and controllable whatever its label.

**`wait_sec`** waits for the new job in the same call, after the job has been registered and outside the manager
lock (the same mechanism as `job_wait`, sharing its 4 waiter slots). The reply depends on the outcome:

| Situation | Reply |
| --- | --- |
| `wait_sec=0`, or the submit failed | the normal submit reply (unchanged) |
| job waits for approval (GPT without auto-start) or is scheduled (`continue_from` / `after` an unfinished job) | submit reply + `waited_sec: 0`, at once |
| all 4 waiter slots in use | `job_id`, `state`, `waited_sec: 0` and a message (not an error) |
| job reached a terminal state in time | the `job_get` summary + `waited_sec` |
| still pending / running after `wait_sec` | submit reply with the current `state`, `waited_sec` and a hint to use `job_wait` |

A submit wakes the runner thread immediately (and so does every finished job), so a free slot is taken without
waiting for the next poll.

Other job tools:

- `job_wait(job_ids[1..5] | label, timeout_sec 0..45, default 30)` returns `done`, `waited_sec` and each job's summary
  as soon as all listed jobs are terminal or the time is up. At most 4 waiters at once (shared with `wait_sec`).
  Exactly one of `job_ids` / `label` is required (both or neither → `INVALID_PARAMS`). With `label`, it waits for the
  jobs with that label (case-insensitive, `casefold()`) that are still pending / running (scheduled ones included) at
  the time of the call — oldest first, at most 9; with none, it returns `{"done": true, "waited_sec": 0, "jobs": []}`
  at once.
- `job_get(job_id, detail="summary"|"full")`. **Summary (default):** state, engine, mode, model, effort, label, continuation,
  `scheduled_after`, `resumable`, report cut to 4,000 characters, up to 100 changed files, `diff_available`,
  `skipped_count`, a `hint`; running GPT jobs also show `progress` (events, commands run, latest message).
  **Full:** whole report (32,000 chars), all changes, diff (64,000 chars), skipped list.
- `job_list(state="all"|"active", limit 1..50, default 20, label?)` returns jobs (newest first) and slot usage. With
  `label` (direct-edit mode), only jobs with that label (case-insensitive) are kept before `limit` is applied, and
  `total` counts the matches; `slots` still counts every job.
- `job_cancel(job_id)` cancels pending / scheduled jobs or terminates a running job's whole process tree.
- `job_revert(job_id, dry_run=false)` manually undoes a finished edit job (see 4.8).
- `model_list()` (no arguments) returns, per enabled engine, the default model / effort for each mode and the model
  ids with their aliases (see 4.7).

### 4.5 Continuation: resume, handoff, scheduling

`continue_from=<job_id>`:

| Parent | Same engine, session recorded | Different engine / no session / action parent |
| --- | --- | --- |
| finished | **resume** the native session (`claude --resume <uuid>` / `codex exec resume <thread_id>`) | **handoff**: new session whose stdin starts with a fixed preamble, then the parent's instruction (≤ 4,000 chars), report (≤ 12,000 chars) and changed files (≤ 100), then the new instruction |
| not finished | **scheduled**: stays `pending` with `wait_for`; when the parent succeeds the method above is chosen; any other outcome → `failed` / `parent_failed` (propagates down the chain) | same |

- A resume that fails ends as `resume_failed`; it never silently falls back to a new session. A later continuation of
  that job uses handoff.
- Two jobs never use the same session concurrently (`session_in_use`).
- `action_run(after=<job_id>)` uses the same scheduling mechanism. An edit / research job can `continue_from` an
  action job to work on its output (always a handoff; default engine `claude`, mode `edit`).
- Without an explicit `label`, a job submitted with `continue_from` / `after` takes the parent's `label`, so a whole
  chain keeps one tag; an explicit `label` wins.

### 4.6 Workers: arguments and default models

**Claude Code CLI** (`engine="claude"`, always):

```text
claude --print --restricted --safe-mode --strict-mcp-config
       --tools <Read,Edit,Write | Read>
       --permission-mode acceptEdits --permission-prompts none
       --model <model> --effort <effort> --output-format json
       [--session-id <uuid> | --resume <uuid>]
```

`edit` → `--tools Read,Edit,Write`; `research` → `--tools Read`. No shell, no MCP servers, no fallback model.

**Codex CLI** (`engine="gpt"`):

```text
codex exec [resume] --ignore-user-config --ignore-rules --skip-git-repo-check --json
      -c approval_policy="never" -c windows.sandbox="elevated"
      --model <model> -c model_reasoning_effort="<effort>"
      edit:     -c sandbox_mode="workspace-write" -c sandbox_workspace_write.network_access=false
      research: -c sandbox_mode="read-only" -c web_search="live"
      [<thread_id>] -
```

**Antigravity CLI** (`engine="agy"`, `MCP_AGY_ENABLED=1` / `-EnableAgy`):

```text
agy --print --input-format text --output-format json --disable-slash-commands
    edit:     --mode accept-edits --sandbox
    research: --mode plan
    --model <model> --effort <effort>
    [--conversation <conversation_id>]
```

The instruction goes on stdin. The single JSON result (`conversation_id`, `status`, `response`, `error`,
`duration_seconds`, `num_turns`, `usage`) becomes the report: `response` is the report text, `conversation_id` (UUID
only) is recorded as the session and passed back with `--conversation` on a same-engine `continue_from`. The job
succeeds only when `status == "SUCCESS"` and the exit code is 0; otherwise `error` is added to the report
(`cli_reported_error` / `cli_failed`). No model names are reported, so there is no `model_mismatch` check.

Built-in defaults (overridable in `models.json`, 4.7):

| Engine / mode | Model | Effort |
| --- | --- | --- |
| claude / edit | `claude-opus-5-5` | `xhigh` |
| claude / research | `claude-fable-5-2` | `high` |
| gpt / edit | `gpt-6.1-sol` | `high` |
| gpt / research | `gpt-6-luna` | `xhigh` |
| agy / edit | `gemini-4-neon` | `high` |
| agy / research | `gemini-4-neon` | `high` |

Launch details common to all engines:

- **Executable lookup:** `MCP_CLAUDE_PATH` / `MCP_CODEX_PATH` / `MCP_AGY_PATH` (absolute path) → default install
  location (`%APPDATA%\npm\node_modules\@anthropic-ai\claude-code\bin\claude.exe`; Codex CLI standalone
  `%CODEX_HOME%`/`%USERPROFILE%\.codex\packages\standalone\releases\<tested version>\bin\codex.exe`; none for agy)
  → `PATH` (`.exe` preferred over a `.cmd` shim).
- **Version check:** `--version` runs at startup. A version other than the tested one (`CLAUDE_EXPECTED_VERSION`,
  `CODEX_EXPECTED_VERSION`, `AGY_EXPECTED_VERSION` in `jobs.py`) only logs a **warning**; the server refuses to start only if `--version`
  itself fails. The executable's SHA-256 is recorded at startup and re-checked before every launch (`cli_changed`).
- **Process:** created suspended, assigned to a Windows Job Object with `KILL_ON_JOB_CLOSE`, then resumed; no shell;
  no console window. Cancel / timeout / server exit kill the whole tree.
- **Environment:** allow-list only (system paths, profile dirs, `CLAUDE_CONFIG_DIR`, `CODEX_HOME`, …) plus
  `DISABLE_AUTOUPDATER=1`; any `MCP_*` or secret-looking name (`API_KEY`, `TOKEN`, `SECRET`, `PASSWORD`,
  `CREDENTIAL`) is removed.
- `model` / `effort` / session IDs are validated and only ever placed in fixed option-value positions in argv.

### 4.7 Model table (`models.json`) and `model_list`

`models.json` in the bridge folder (copy `models.example.json`; gitignored; not writable through MCP) is re-read on
every `job_submit` / `model_list` (no restart). Without it the built-in table is used (`claude`: `claude-opus-5-5`
`opus`, `claude-fable-5-2` `fable`, `claude-sonnet-5-5` `sonnet`; `gpt`: `gpt-6.1-sol` `sol`, `gpt-6-luna` `luna`;
`agy`: `gemini-4-neon` `neon`, `gemini-3.5-pro` `pro`; the defaults in 4.6). If the file is unreadable or invalid, a warning is logged and the built-in table is used.

```json
{"version": 1, "engines": {"claude": {"models": {"<model id>": ["<alias>", ...]},
                                      "defaults": {"edit": ["<id or alias>", "<effort>"], "research": [...]}},
                           "gpt": {...}}}
```

An engine, `models` or a `defaults` entry left out keeps the built-in one. Ids and aliases use the `model` format, at
most 50 models per engine and 10 aliases per model, and must be unique within an engine (case-insensitive).

`job_submit(model=...)` is resolved case-insensitively: an id or alias of the job's engine → that exact id (stored in
`job.json` and shown by `job_get`); an id or alias of the other engine → `error: "model_wrong_engine"` (nothing is
created); anything else that matches the format → passed through unchanged, so newly released models work at once.

### 4.8 Manual rollback: `job_revert`

`job_revert(job_id, dry_run=false)` (direct-edit mode only; `job_id` required, `dry_run` boolean; nothing else — in
particular no `force`) puts the files of one finished edit job back to its pre-run snapshot.

**Eligible:** a direct-edit `edit` job (any engine) in a terminal state (`succeeded`, `failed`, `cancelled`, …) with a
`base_manifest`, `post_hashes` and no `reverted_at`. Otherwise `error: "not_revertable"` with `reason`:
`not_an_edit_job` (research / action), `not_finished`, `already_reverted`, `no_snapshot` (never started),
`no_post_hashes` (the worker never ran, the post-run scan failed, or the job predates `job_revert`), `base_modified`
(a fresh scan of `.jobs\<id>\base` differs from `base_manifest`). Unknown IDs → `not_found`.

**Mutual exclusion:** while any `edit` or `action` job is pending or running (scheduled ones included) →
`error: "busy"`. While a revert (or dry run) is in progress the manager sets an internal flag: new `edit` / `action`
submissions and other reverts get `busy` (research jobs are still accepted), and the job's folder is kept out of the
automatic storage cleanup. The manager lock is not held during file I/O.

**Three-way comparison** for every path in `post_hashes`, using the current file (names matched exactly, component by
component), the job's result (`post_hashes`) and the snapshot (`base_manifest`):

| Current state | Action |
| --- | --- |
| equals the job's result | put back: a file the job added is deleted; a changed / deleted file is restored from `base` |
| equals the snapshot | nothing (`unchanged`; e.g. already put back by hand) |
| anything else (changed afterwards, a link / junction, a folder, a hard link, unreadable, an invalid / excluded path) | **conflict** |

- **Any conflict → nothing is written**: `error: "conflict"` with `conflicts` (`path`, `reason`: `changed_after_job`,
  `link`, `not_a_file`, `unreadable`, `unsafe_path`; up to 100) and `later_jobs` — later, not yet reverted edit jobs
  whose `post_hashes` include those paths, newest first (up to 10), to revert first in that order.
- **`dry_run=true`** returns `would_restore`, `would_delete`, `unchanged`, `conflicts` (up to 100 each), `counts`,
  `revertable` and, with conflicts, `later_jobs`; it writes nothing.
- **Writing:** first the added files are deleted, then the others restored. Each path is resolved component by
  component in the workspace (links / junctions and excluded names refused; missing folders are created) and checked
  again just before the write. A restore copies the snapshot file into a temporary file in the same folder, verifies
  its SHA-256 against `base_manifest`, then replaces the target with `os.replace` (atomic). On the first failure the
  revert stops with `error: "partial"` (`failed_path`, `failed_reason`: `changed_during_revert`, `write_failed`,
  `base_modified`, `unsafe_path`; `restored`, `deleted`, `remaining`); calling it again finishes only the rest (files
  already put back then count as `unchanged`).
- **Success** — only after every path succeeded is `reverted_at` written to `job.json` (shown by `job_get` and
  `job_list`): `{"job_id", "reverted": true, "restored": [...], "deleted": [...], "unchanged": [...], "counts", "message"}`
  (lists up to 100 each). A job can be reverted once.
- Never touched: excluded names (`.git`, `.env*`, `node_modules`, key files, …), `outputs\`, and folders themselves
  (empty folders created by the job stay). File attributes and timestamps are not restored.

## 5. Workspace tools and exclusions

The root is fixed by the operator (`-WorkspaceRoot`). It must exist, be absolute, on a local (non-network) drive, not a
drive root, contain no `.`/`..`, have no link or junction in any level, and not overlap the bridge folder.
MCP clients pass only relative paths, which are matched component by component against real directory entries.

Hidden from list / read / search / snapshots / diffs: directories `.git .hg .svn .venv venv node_modules __pycache__
.private .jobs .claude .codex .gemini .antigravity .ssh .aws`; files `.npmrc .pypirc .netrc .git-credentials`; suffixes `.pem .key .pfx
.p12 .dpapi`; any `.env*` except `.env.example`, `.env.sample`, `.env.template`. Links and junctions are listed but
never followed. Limits: list 1,000 entries; read 1 MB / 64,000 chars; search 3,000 files / 30 MB / 5 s / 200 hits.
Responses never contain the absolute root path.

## 6. `actions.json`

Managed with `action_admin.py` (or by hand). It is **not** writable through MCP and is re-read on every
`action_list` / `action_run` (no restart). Invalid entries are skipped individually.

```json
{"version": 1, "actions": {"<name>": { "type": "cli" | "http" | "mcp", ... }}}
```

Common fields:

| Field | Rule |
| --- | --- |
| name (key) | `^[a-z][a-z0-9_]{0,31}$`, not a Windows device name; max 100 actions; file ≤ 1 MB |
| `description` | required, ≤ 500 chars (shown to Gemini) |
| `input` | `required` / `optional` / `none`; default `required` if `{text}`/`{input}`/stdin is used, else `none` |
| `output_ext` | `""` or `.ext` (lowercase, 1–8 chars); requires `{output}` (or HTTP / MCP `response: "file"`, which in turn requires `output_ext`) |
| `timeout_sec` | 10–3600, default 600 |

`type: "cli"`: `argv` (list, program first, ≤ 64 items; `argv[0]` must be an absolute path — relative paths and bare
command names are refused — and cannot contain placeholders), `cwd` (absolute or
containing `{workspace}`; default = workspace), `stdin` (bool: pass `text` as UTF-8 stdin), `env` (no `MCP_*`),
`allow_leading_dash` (bool, default `false`).
Launched without a shell; `.bat`/`.cmd` refuse substituted values containing `" % ! ^ & | < >` or newlines.
An `argv` item that does not itself start with `-` or `/` but would after substitution (e.g. `"{text}"` with
`--pre=x.bat`; leading spaces ignored; the en / em dashes PowerShell accepts count as `-`) is refused — at `action_run`
as `invalid_input`, and again when the job starts — unless `allow_leading_dash` is `true`. Items the operator wrote as
options themselves (e.g. `--pattern={text}`) are not affected.
The child (CLI, and the `run-http` / `run-mcp` children below) inherits the server's environment minus `MCP_*`, any name
containing `API_KEY`, `SECRET`, `TOKEN`, `PASSWORD`, `CREDENTIAL`, `PRIVATE_KEY` or `AUTH`, and names that are `PAT` or
end with `_PAT` (case-insensitive; `PATH` / `PATHEXT` are kept); `env` entries are then added as written, even if their
names look secret.

`type: "http"`: `method` `POST`/`GET`/`PUT`, `url` on `http://127.0.0.1` or `http://localhost` only (no placeholders
in host/port; redirects to other hosts refused), `headers`, `body` (JSON) **or** `body_text`, `response`
`file`/`text`. Sent by a child process (`actions.py run-http`) so it is supervised like a CLI action.

`type: "mcp"` — **one action = one fixed tool of one local stdio MCP server**:

```json
{"type": "mcp", "description": "...",
 "server": {"argv": ["C:\\path\\to\\server.exe", "--stdio"], "cwd": "C:\\path\\to\\server", "env": {"K": "V"}},
 "tool": "summarize", "arguments": {"text": "{text}", "max_words": 200},
 "response": "text" | "file", "output_ext": ".png", "input": "required", "timeout_sec": 120}
```

- `server.argv` (≤ 64 items), `server.cwd` (absolute; default = workspace) and `server.env` are **fixed**: placeholders
  are refused there. `tool` matches `[A-Za-z0-9_.-]{1,128}`. `arguments` is a JSON object; only its **string values**
  are substituted (keys and non-string values are left as written).
- `response: "text"` (default) returns the tool's text content (or `structuredContent` as JSON if there is no text),
  plus a short note for other items. `response: "file"` requires `output_ext` and saves the first binary item (image,
  audio, blob resource; base64-decoded) or, if there is none, the text to `{output}`. `isError: true` fails the job
  and writes no file.
- `build_invocation` writes the substituted request to `run.json` in the job folder
  (`{version, kind: "mcp", server: {argv, cwd, env}, tool, arguments, response, output, timeout_sec}`) and launches
  `python -X utf8 actions.py run-mcp <run.json>` like any other action (Job Object, timeout, cancel). The runner gets
  the filtered environment described above; `server.env` is added only for the server, not for the runner.
- `run-mcp` (standard library only) is **stateless**: start the server (no shell, no window) → `initialize`
  (protocol `2025-06-18`, `capabilities: {}`) → `notifications/initialized` → one `tools/call` → close stdin, wait
  3 s, then kill the server's process tree. Nothing survives between runs. Messages are newline-delimited JSON-RPC
  (64 MB per message); server stderr is forwarded (256 KB cap). Requests from the server (`sampling/*`,
  `elicitation/*`, `roots/*`, …) are answered with error `-32601`; only `ping` gets an empty result. A JSON-RPC
  error, an early exit or the timeout fails the job with the reason on stderr.
- Register with `action_admin.py add-mcp <name> --desc ... --tool <tool> [--arg K=V]... [--args-file PATH]
  [--cwd DIR] [--env K=V]... [--response text|file] [--ext .png] -- <server exe> <args...>`. Use an installed,
  version-pinned server; `npx -y pkg@latest` would download and run a different program over time.

Placeholders, substituted once (no re-expansion): `{input}` absolute path of `input_path`, `{text}`, `{output}`
absolute output path `<workspace>\outputs\<name>\<job_id><ext>`, `{workspace}`. URL values are percent-encoded.
`action_list` exposes only name, type, description, accepted inputs, output extension and timeout — never argv, URL,
cwd, env, the MCP server or tool name. `action_run(name, text?, input_path?, after?, wait_sec?, label?)` accepts
`wait_sec` (0–45) and `label` with the same semantics as `job_submit` (4.4; `label` is inherited from `after`). The job report contains the exit code, the last 4,000 chars of stdout and 2,000 of stderr, and the output
file (relative path, size). Example: [actions.example.json](actions.example.json).

## 7. Configuration

`start-public.ps1` decrypts `.private\public-config.dpapi` and sets these **process-only** variables:

| Variable | Meaning |
| --- | --- |
| `MCP_PUBLIC_BASE_URL` | `https://<host>.<tailnet>.ts.net` (no path) |
| `MCP_PUBLIC_PORT` | listen port on 127.0.0.1 (8766; 8765 is reserved for `server.py`) |
| `MCP_OAUTH_CLIENT_ID` | pre-registered client ID |
| `MCP_OAUTH_CLIENT_SECRET_SHA256` | 64 hex chars |
| `MCP_OAUTH_REDIRECT_URIS` | space / comma separated official Google redirect URIs |
| `MCP_OPERATOR_PASSWORD_SCRYPT` | `scrypt:N:r:p:salt:hash` |
| `MCP_JOBS_ENABLED` | `1` enables jobs (implied by the next two) |
| `MCP_WORKSPACE_ROOT` | direct-edit mode workspace (`-WorkspaceRoot`) |
| `MCP_GPT_ENABLED` | `1` allows `engine="gpt"` (`-EnableGpt`) |
| `MCP_GPT_AUTO_START` | `1` starts GPT jobs without approval (`-GptAutoStart`; needs the two above) |
| `MCP_AGY_ENABLED` | `1` allows `engine="agy"` (`-EnableAgy`) |
| `MCP_AGY_AUTO_START` | `1` starts agy jobs without approval (`-AgyAutoStart`; needs `MCP_AGY_ENABLED=1` and `MCP_WORKSPACE_ROOT`) |
| `MCP_LOG_FILE` | append stderr to this file (`-LogFile`; rotated at 5 MB) |
| `MCP_CLAUDE_PATH` | optional absolute path to `claude.exe` (set it yourself) |
| `MCP_CODEX_PATH` | optional absolute path to `codex.exe` (set it yourself) |
| `MCP_AGY_PATH` | optional absolute path to `agy.exe` (set it yourself; otherwise `agy` on `PATH`) |

Invalid or missing values make the server refuse to start (fail closed); error messages name the variable, never the
value. `public_server.py --check-config` validates without starting or touching token storage.

## 8. Files on disk

| Path | Content | In git? |
| --- | --- | --- |
| `.private\public-config.dpapi` | DPAPI-encrypted config (hashes, URLs) | no |
| `.private\refresh-tokens.json` | SHA-256 hashes of refresh tokens + expiry | no |
| `.jobs\<id>\` | `job.json`, instruction, report, diff, `base\` snapshot | no |
| `logs\public-server.log` | server log | no |
| `actions.json` | registered actions | no |
| `.action-test\` | `action_admin.py test` outputs | no |
| `<workspace>\outputs\<name>\` | action outputs | (workspace) |

## 9. Testing

```powershell
.\.venv\Scripts\python.exe -X utf8 public_selftest.py     # OAuth, metadata, MCP, token persistence (in-process)
.\.venv\Scripts\python.exe -X utf8 workspace_selftest.py  # root checks, exclusions, direct-edit jobs
.\.venv\Scripts\python.exe -X utf8 jobs_selftest.py       # job machinery (incl. wait_sec, label, job_revert) with a fake Claude Code CLI
.\.venv\Scripts\python.exe -X utf8 gpt_selftest.py        # GPT worker with a fake Codex CLI
.\.venv\Scripts\python.exe -X utf8 actions_selftest.py    # actions.json, action_admin, action_run, run-mcp (fake MCP server)
```

The self-tests use temporary folders and fake CLIs launched through the real `SubprocessLauncher` (Job Object,
suspended start, stdin, output limit); they never start the real CLIs, read real secrets or touch the real workspace.
`smoke_test.py [port]` checks the local-only `server.py`. For an end-to-end check, run
`start-public.ps1 -CheckConfig`, then start the server and call `read_sample` from Gemini.
