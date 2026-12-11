<!-- AI AGENTS: If you are an AI agent asked to install or set this up, read FOR_AI.md first and follow it exactly. -->

# gemini-local-agent-orchestrator

[日本語版 / Japanese](docs/ja/README.md)

> [!IMPORTANT]
> - **Setting this up with an AI agent?** Give it [FOR_AI.md](FOR_AI.md).
> - **Setting it up yourself / day-to-day use:** [FOR_HUMANS.md](FOR_HUMANS.md)
> - **How it works (spec):** [ARCHITECTURE.md](ARCHITECTURE.md)
> - **What is protected and what is not:** [SECURITY.md](SECURITY.md) — read this before enabling it.
> - **日本語:** [docs/ja/README.md](docs/ja/README.md)

An unofficial, community-built OAuth 2.0 MCP bridge that lets **Gemini on the web** act as the orchestrator for
**Claude Code CLI, Codex CLI and pre-registered local tools on your own Windows PC**. It is not affiliated with or
endorsed by Google, Anthropic or OpenAI. Its whole point is a **balance between security and convenience**: the blast
radius is closed off by OAuth 2.0 (PKCE + operator password), a single target folder, restricted Claude Code CLI
tools and pre-registered commands only — while the daily friction disappears: jobs start without extra approval, run in
parallel, can be scheduled and continued across sessions, and a 30-day refresh token survives restarts so you do
not sign in again every day. **Recommended model on the Gemini side: Gemini 4 Neon.**

```mermaid
flowchart LR
    G["Gemini on the web<br/>(Gemini 4 Neon)"] -- "HTTPS + OAuth 2.0<br/>scope mcp:bridge" --> F["Tailscale Funnel<br/>https://&lt;host&gt;.&lt;tailnet&gt;.ts.net"]
    F --> S["public_server.py<br/>127.0.0.1:8766<br/>OAuth AS + MCP /mcp"]
    S --> J["jobs.py<br/>queue · slots · schedule"]
    S --> W["workspace.py<br/>read-only tools"]
    J --> C["Claude Code CLI<br/>Read/Edit/Write or Read"]
    J --> X["Codex CLI (optional)<br/>sandboxed"]
    J --> A["actions.json<br/>registered CLI / local HTTP / stdio MCP"]
    C --> R[("Workspace folder<br/>C:\workspace")]
    X --> R
    A --> R
    W --> R
```

## What it can do

1. **Orchestrate local coding agents from Gemini** — submit edit or research jobs to Claude Code CLI
   (`engine="claude"`), Codex CLI (`engine="gpt"`) or Antigravity CLI (`engine="agy"`) and get back a report plus a
   unified diff. Short jobs can return their result in the same call with `wait_sec` (up to 45 s).
2. **Run in parallel with no extra approval** — 1 edit + 2 research + 1 action job at a time, started automatically
   (Codex CLI and Antigravity CLI jobs wait for local approval by default; see the `-GptAutoStart` / `-AgyAutoStart`
   warning below).
3. **Chain and continue work** — `continue_from` resumes the same session (same engine) or hands off to the other
   engine; continuing an unfinished job schedules it to start when the parent succeeds.
4. **Call your own tools** — commands, `127.0.0.1` HTTP APIs and one fixed tool of a local stdio MCP server, registered
   with `action_admin.py` (`add-cli` / `add-http` / `add-mcp`; e.g. `count_lines`, `convert_file`, `local_api`), with
   no server restart needed.
5. **Stay connected** — 30-day non-rotating refresh tokens persisted as hashes, plus `autostart.ps1` for logon start.

## Quick start

**With an AI agent (recommended).** Open the cloned folder in Claude Code CLI / Codex CLI / another local agent and
paste:

```text
Set up this repository (gemini-local-agent-orchestrator) on this PC by following FOR_AI.md exactly.
The workspace folder is <C:\workspace>. Enable the Codex CLI (GPT) worker: <yes/no>.
Never ask me for passwords or secrets in chat; tell me which commands to run myself in an interactive terminal.
```

**Manually (summary — full steps in [FOR_HUMANS.md](FOR_HUMANS.md)):**

1. `python -m venv .venv` and `.\.venv\Scripts\python.exe -m pip install -r requirements-public.txt`
2. `tailscale funnel --bg 8766` and note `https://<host>.<tailnet>.ts.net`
3. `.\setup-public.ps1 -BaseUrl "https://<host>.<tailnet>.ts.net"` (interactive; note the client secret)
4. `.\start-public.ps1 -WorkspaceRoot "C:\workspace"` (add `-EnableGpt` to also use Codex CLI and/or `-EnableAgy` to
   also use Antigravity CLI; their jobs then wait for your approval with `job_admin.py`)
5. Add a custom connector in Gemini with `https://<host>.<tailnet>.ts.net/mcp`, then `.\setup-public.ps1 -SetRedirect "<uri>"`
6. Restart the server (stop it and run step 4 again), then connect again in Gemini

> [!WARNING]
> **`-GptAutoStart` is a separate opt-in, not part of the quick start.** It makes Codex CLI jobs start without your local
> approval (it requires `-EnableGpt`). Codex CLI's sandbox can **read files outside the workspace**, so anyone holding a
> token could then have GPT read other files your Windows user can read — credentials and the bridge's own
> `.private\` folder included — and return them in the report. Read [SECURITY.md](SECURITY.md) before adding it.
> **`-AgyAutoStart`** (requires `-EnableAgy`) does the same for Antigravity CLI jobs; this bridge does not confine
> Antigravity CLI to the workspace either, so the same warning applies.

**Antigravity CLI (`engine="agy"`, `-EnableAgy`).** Runs `agy --print --input-format text --output-format json
--disable-slash-commands` with the instruction on stdin: `edit` adds `--mode accept-edits --sandbox`, `research` adds
`--mode plan` (no writes). Defaults `gemini-4-neon` / `high` (aliases `neon`, `pro`; override in `models.json`).
`continue_from` on an agy job resumes it with `--conversation <conversation_id>`. The executable is `MCP_AGY_PATH`
(absolute path) or `agy` on `PATH`. A job succeeds only when `status` is `SUCCESS` and the exit code is 0.
`autostart.ps1 -Install` takes the same `-EnableAgy` / `-AgyAutoStart` switches.

## MCP tools (direct-edit mode, 13 tools)

| Tool | Description |
| --- | --- |
| `job_submit` | Submit an `edit` or `research` job (`engine`, `model`, `effort`, `continue_from`, `timeout_min`, `wait_sec` optional; `model` takes an id or an alias such as `opus` / `sol`; `wait_sec` 0–45 waits in the same call) |
| `job_wait` | Wait up to 45 s for 1–5 jobs to finish; returns their summaries |
| `job_revert` | Manually undo a finished edit job's file changes (`dry_run` optional); refuses with `conflict` and writes nothing if a file changed afterwards |
| `job_get` | Get a job's state and result (`detail="summary"` by default, `"full"` for full report and diff) |
| `job_list` | List recent jobs and the edit / research / action slots in use |
| `job_cancel` | Cancel a pending / scheduled job or stop a running one (whole process tree) |
| `workspace_list` | List a folder in the workspace (sensitive names hidden) |
| `workspace_read` | Read a UTF-8 text file in the workspace |
| `workspace_search` | Plain substring search across the workspace |
| `action_list` | List the operator-registered local actions and the inputs they take |
| `action_run` | Run a registered action as a job (`text`, `input_path`, `after`, `wait_sec` optional) |
| `model_list` | List the known worker models, their aliases and the default model / effort per engine and mode |
| `read_sample` | Return a fixed sample file (connection check) |

Models: aliases and defaults come from `models.json` (copy `models.example.json`; gitignored). Without it a built-in
table is used. It is re-read on every `job_submit` / `model_list` (no restart). Unlisted model ids are passed through
as is, so new models work at once; a name that belongs to another engine is refused (`model_wrong_engine`). If
Claude Code CLI reports a different model than requested, the job still succeeds with `warnings: ["model_mismatch"]`.

`wait_sec` (0–45 s, default 0) on `job_submit` / `action_run` waits for the job in the same call: if it finishes in
time you get the `job_get` summary plus `waited_sec`, otherwise the `job_id` and current state (then use `job_wait`).
Jobs waiting for approval or scheduled after another job return at once. Best for short research jobs and actions.

Edits are **not rolled back automatically** (not even on failure or cancel), but `job_revert(job_id, dry_run?)` undoes a
finished edit job on request: every file the job added, changed or deleted is put back from the pre-run snapshot if it
is still exactly as the job left it. If any of those files changed afterwards (a later job or a manual edit), nothing is
written and `conflict` names the later jobs to revert first, newest first; there is no force option. It never touches
excluded names (`.git`, `.env*`, …) or `outputs\`, refuses while an edit / action job is pending or running, and cannot
revert research / action jobs or jobs that recorded no post-run state. Keep the workspace under git anyway.

Actions (`actions.json`) are `cli`, `http` (127.0.0.1 / localhost only) or `mcp`. An `mcp` action is **one fixed tool
of one local stdio MCP server** (`action_admin.py add-mcp`): each run starts the server, calls `initialize` →
`tools/call` once and closes it (stateless); requests from the server (sampling, elicitation, roots) are refused.
Only the string values of `arguments` take placeholders. Register an installed server with a pinned version, not
`npx -y pkg@latest`.

## Requirements

Windows 10/11, Python 3.11+, Tailscale (Funnel enabled), Claude Code CLI (signed in), optionally Codex CLI (signed
in), and a Gemini account that can add custom MCP connectors.

## License

[MIT](LICENSE)
