# FOR_HUMANS.md — Setup and operation guide

[日本語版 / Japanese](docs/ja/FOR_HUMANS.md)

This guide is for the person who owns the PC. If you prefer to let a local AI agent do the setup, give it
[FOR_AI.md](FOR_AI.md); it will stop and ask you whenever a password, secret or browser step is needed.
Before you enable direct-edit mode, read [SECURITY.md](SECURITY.md) once.

## 1. The big picture

```text
You (Gemini on the web, Gemini 4 Neon recommended)
  │  OAuth 2.0 sign-in once (operator password) → refresh token valid 30 days, extended on every use
  ▼
Tailscale Funnel  https://<host>.<tailnet>.ts.net
  ▼
public_server.py  127.0.0.1:8766  (OAuth server + MCP endpoint /mcp)
  ▼
Jobs: Claude Code CLI / Codex CLI / Antigravity CLI / registered actions  →  one workspace folder (e.g. C:\workspace)
```

Setup is five things: a Python venv, a Funnel URL, an encrypted config (password + client secret), the server
running with a workspace folder, and the connector registered in Gemini. After that, daily use is just talking to
Gemini.

## 2. Prerequisites

- Windows 10 / 11, PowerShell 5.1 or 7
- Python 3.11 or newer
- [Tailscale](https://tailscale.com/) signed in, with Funnel allowed for your tailnet
- Claude Code CLI installed and signed in (run `claude` once interactively)
- Optional: Codex CLI installed and signed in (for `engine="gpt"`)
- Optional: Antigravity CLI installed and signed in (for `engine="agy"`); the bridge uses `MCP_AGY_PATH` (absolute path)
  if you set it, otherwise `agy` on `PATH`
- A Gemini account that can add custom MCP connectors
- A workspace folder that already exists, e.g. `C:\workspace` (local drive, not a drive root, not inside this repo)

## 3. Manual setup

### 3.1 Clone and create the venv

```powershell
git clone <repository-url> gemini-local-agent-orchestrator
cd gemini-local-agent-orchestrator
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-public.txt
```

### 3.2 Publish port 8766 through Tailscale Funnel

```powershell
tailscale funnel --bg 8766
tailscale funnel status
```

Note the URL `https://<host>.<tailnet>.ts.net`.

### 3.3 Create the encrypted configuration (interactive)

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\setup-public.ps1 -BaseUrl "https://<host>.<tailnet>.ts.net"
```

- Choose an **operator password** (10+ characters). Only its scrypt hash is stored.
- Save the **Client ID** (default `gemini-local-agent-orchestrator`) and the **Client Secret** (shown only once) in a
  password manager. Lost it? `setup-public.ps1 -RotateClientSecret` issues a new one.
- Everything is saved in `.private\public-config.dpapi`, encrypted with Windows DPAPI for your Windows user only.

### 3.4 Check and start the server

```powershell
# Validate only (prints no secrets)
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\start-public.ps1 -WorkspaceRoot "C:\workspace" -CheckConfig

# Start: Claude Code CLI only
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\start-public.ps1 -WorkspaceRoot "C:\workspace"

# Start: Claude Code CLI + Codex CLI (Codex CLI jobs wait for your local approval)
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\start-public.ps1 -WorkspaceRoot "C:\workspace" -EnableGpt

# Start: Claude Code CLI + Antigravity CLI (Antigravity CLI jobs wait for your local approval)
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\start-public.ps1 -WorkspaceRoot "C:\workspace" -EnableAgy
```

`-EnableGpt` and `-EnableAgy` can be combined. With them, Codex CLI jobs (`engine="gpt"`) and Antigravity CLI jobs
(`engine="agy"`) wait up to 30 minutes for you to approve them locally:

```powershell
.\.venv\Scripts\python.exe -X utf8 job_admin.py list
.\.venv\Scripts\python.exe -X utf8 job_admin.py show <job_id>
.\.venv\Scripts\python.exe -X utf8 job_admin.py approve <job_id>   # or: reject <job_id>
```

#### Optional and not recommended: `-GptAutoStart`

> [!WARNING]
> `-GptAutoStart` (requires `-EnableGpt`) makes Codex CLI jobs start **without** your local approval. Codex CLI's sandbox can
> **read files outside the workspace**, so anyone holding a token could then have GPT read other files your Windows
> user can read — credentials and the bridge's own `.private\` folder included — and return them in the report.
> Read [SECURITY.md](SECURITY.md) first, and add it only if that risk is acceptable to you:
>
> ```powershell
> powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\start-public.ps1 -WorkspaceRoot "C:\workspace" -EnableGpt -GptAutoStart
> ```

#### Optional and not recommended: `-AgyAutoStart`

> [!WARNING]
> `-AgyAutoStart` (requires `-EnableAgy`) makes Antigravity CLI jobs start **without** your local approval. This bridge
> does not confine Antigravity CLI to the workspace, and whether its sandbox stops reads outside it has not been
> verified, so anyone holding a token could then have it read other files your Windows user can read — the bridge's own
> `.private\` folder included — and return them in the report. Read [SECURITY.md](SECURITY.md) first, and add it only if
> that risk is acceptable to you:
>
> ```powershell
> powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\start-public.ps1 -WorkspaceRoot "C:\workspace" -EnableAgy -AgyAutoStart
> ```

### 3.5 Register the connector in Gemini

1. Open <https://gemini.google.com/customize/connectors> and add a custom MCP connector.
   - **MCP server URL:** `https://<host>.<tailnet>.ts.net/mcp`
   - **Client ID / Client Secret:** from step 3.3
2. Connect. The first attempt ends on an error page from this server showing the requested `redirect_uri`
   (for example `https://oauth-redirect.googleusercontent.com/r/<id>`). Register it:
   ```powershell
   powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\setup-public.ps1 -SetRedirect "https://oauth-redirect.googleusercontent.com/r/<id>"
   ```
3. Restart the server, connect again, and enter the operator password on the consent page.

From now on the refresh token (30 days, extended each time Gemini refreshes) is stored as a SHA-256 hash in
`.private\refresh-tokens.json`, so server and PC restarts do not require signing in again.

## 4. Using it from Gemini (Gemini 4 Neon)

Select **Gemini 4 Neon** in Gemini and enable the connector in the chat. You talk in plain language; Gemini calls the
tools. Examples:

| You say | What Gemini typically does |
| --- | --- |
| "List the workspace and read README.md." | `workspace_list`, `workspace_read` |
| "Ask Claude to review the design of `src/` without changing anything." | `job_submit(mode="research")` |
| "Have Claude add input validation to `app.py`, then show me the diff." | `job_submit(mode="edit")`, `job_wait`, `job_get(detail="full")` |
| "In parallel, have GPT research current best practices for retry logic and cite sources." | `job_submit(engine="gpt", mode="research")` |
| "Have agy (Antigravity CLI) write the missing docstrings in `utils.py`." | `job_submit(engine="agy", mode="edit")` |
| "Continue the last job: also add tests." | `job_submit(continue_from=<job_id>)` (resumes the same session) |
| "When that edit finishes, count the lines of `app.py`." | `action_run(name="count_lines", input_path="app.py", after=<job_id>)` |
| "Count the lines of `app.py` and tell me right away." | `action_run(name="count_lines", input_path="app.py", wait_sec=30)` |
| "Quickly ask Claude what `utils.py` does." | `job_submit(mode="research", wait_sec=45)` |
| "Use a lighter model with low effort for this rename." | `job_submit(model=..., effort="low")` |
| "Give this big refactor 45 minutes." | `job_submit(timeout_min=45)` |
| "What is running right now? Cancel the research job." | `job_list(state="active")`, `job_cancel` |

Tips:

- Ask Gemini to **wait with `job_wait`** rather than poll; it returns as soon as the jobs finish (max 45 s per call).
- For short research jobs and actions, `job_submit` / `action_run` take **`wait_sec`** (0–45 s, default 0): the call
  waits for the job and returns its result in one step. If the job is not done in time, Gemini gets the `job_id` and
  state and continues with `job_wait`. Jobs waiting for GPT / agy approval or scheduled with `continue_from` / `after`
  return immediately.
- `job_get` returns a **summary** by default to save Gemini's context; ask for "the full diff" when you need it.
- Edits are written straight into the workspace and are **not rolled back** on failure or cancel. Use git in the
  workspace if you want an undo button.

## 5. Registering your own tools (`action_admin.py`)

Actions are commands, `127.0.0.1` HTTP APIs, or one fixed tool of a local stdio MCP server, registered once; Gemini
can then run them with `action_run`.
`actions.json` is re-read on every run, so **no restart is needed**. In PowerShell, always wrap placeholders in
single quotes (`'{input}'`), otherwise the braces disappear.

Placeholders: `{input}` (absolute path of the input file), `{text}`, `{output}` (absolute output path chosen by the
bridge), `{workspace}` (absolute workspace path).

```powershell
# count_lines: count the lines of a workspace file (read-only; runs no code from the workspace)
.\.venv\Scripts\python.exe -X utf8 action_admin.py add-cli count_lines `
  --desc "Count the lines of a text file in the workspace" --timeout 60 `
  -- "C:\path\to\python.exe" -I -c 'import sys, pathlib; print(len(pathlib.Path(sys.argv[1]).read_bytes().splitlines()))' '{input}'

# convert_file: convert a workspace file with a local tool, write an .html output
.\.venv\Scripts\python.exe -X utf8 action_admin.py add-cli convert_file `
  --desc "Convert a Markdown file in the workspace to HTML" `
  --cwd "C:\path\to\mytool" --ext .html `
  -- "C:\path\to\mytool\.venv\Scripts\python.exe" convert.py --in '{input}' --out '{output}'

# local_api: POST text to a local HTTP API and save the response as JSON
.\.venv\Scripts\python.exe -X utf8 action_admin.py add-http local_api `
  --desc "Generate a result from text with the local API" `
  --url "http://127.0.0.1:8000/api/generate" `
  --field prompt='{text}' --field max_items=20 --response file --ext .json

# summarize: call the "summarize" tool of a local stdio MCP server (server command after --)
.\.venv\Scripts\python.exe -X utf8 action_admin.py add-mcp summarize `
  --desc "Summarize text with the local MCP server" `
  --tool summarize --arg 'text={text}' --timeout 120 `
  -- "C:\path\to\server.exe" --stdio

# Try, inspect, remove
.\.venv\Scripts\python.exe -X utf8 action_admin.py test count_lines --input-file "C:\workspace\README.md"
.\.venv\Scripts\python.exe -X utf8 action_admin.py test convert_file --input-file "C:\workspace\README.md"
.\.venv\Scripts\python.exe -X utf8 action_admin.py test local_api --text "hello"
.\.venv\Scripts\python.exe -X utf8 action_admin.py test summarize --text "hello"
.\.venv\Scripts\python.exe -X utf8 action_admin.py list
.\.venv\Scripts\python.exe -X utf8 action_admin.py show convert_file
.\.venv\Scripts\python.exe -X utf8 action_admin.py remove convert_file
```

About MCP actions (`add-mcp`):

- One action is **one fixed tool of one server**. Gemini cannot pick another tool or change the server command.
- Each run is **stateless**: the bridge starts the server, sends `initialize`, calls the tool once with
  `tools/call`, and closes the server again. Nothing is kept between runs.
- Requests from the server back to the client (`sampling`, `elicitation`, `roots`) are refused.
- Placeholders work only in the values of `--arg` / `--args-file` (the tool's `arguments`); never in the server
  command, `--cwd` or `--env`.
- `--response text` (default) returns the tool's text; `--response file --ext .png` saves the first image/audio
  item (or the text) to the output file.
- Use an **installed, version-pinned** server executable. Do not register `npx -y pkg@latest` or similar: it
  downloads and runs whatever is newest on every call.

Outputs go to `<workspace>\outputs\<action_name>\<job_id><ext>`; `outputs\` is excluded from edit-job snapshots and
diffs. See [actions.example.json](actions.example.json) for the file format and [ARCHITECTURE.md](ARCHITECTURE.md#6-actionsjson)
for every field. Gemini only ever sees the action name, description and accepted inputs — never the command line.
Prefer actions that only read or convert files. An action that runs code from the workspace (for example a test
runner) runs code the AI can edit, with your rights and outside any sandbox — see [SECURITY.md](SECURITY.md).

## 6. Auto-start and logs

```powershell
# Claude Code CLI only (default)
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\autostart.ps1 -Install -WorkspaceRoot "C:\workspace"
# Optional: also Codex CLI (engine="gpt"); jobs wait for approval with job_admin.py
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\autostart.ps1 -Install -WorkspaceRoot "C:\workspace" -EnableGpt
# Optional: Codex CLI jobs also start without approval (read SECURITY.md first)
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\autostart.ps1 -Install -WorkspaceRoot "C:\workspace" -EnableGpt -GptAutoStart
# Optional: also Antigravity CLI (engine="agy"); jobs wait for approval with job_admin.py
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\autostart.ps1 -Install -WorkspaceRoot "C:\workspace" -EnableAgy
# Optional: Antigravity CLI jobs also start without approval (read SECURITY.md first)
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\autostart.ps1 -Install -WorkspaceRoot "C:\workspace" -EnableAgy -AgyAutoStart

powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\autostart.ps1 -Status
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\autostart.ps1 -Uninstall
```

- `-Install` registers a Task Scheduler task `gemini-local-agent-orchestrator` that runs at your logon (30 s delay),
  only while you are logged on, with `-LogFile logs\public-server.log`. `-EnableGpt` / `-GptAutoStart` /
  `-EnableAgy` / `-AgyAutoStart` are passed to the server only if you give them to `-Install` (`-GptAutoStart` requires
  `-EnableGpt`, `-AgyAutoStart` requires `-EnableAgy`); by default only Claude Code CLI is enabled. The task finds agy
  through `MCP_AGY_PATH` (set it as a user environment variable) or `agy` on `PATH`. It restarts up to 3 times on
  failure. Run `-Install` again to change the workspace or the GPT / agy switches.
  Start it now with `Start-ScheduledTask -TaskName gemini-local-agent-orchestrator`.
- `-Status` shows the task state, who listens on port 8766, and the last 20 log lines.
- Logs: `logs\public-server.log` (rotated to `.1` at startup when over 5 MB). It contains method, path, status and
  fixed reason tags — never tokens, query strings or request bodies. Follow it live with
  `Get-Content .\logs\public-server.log -Tail 50 -Wait`.
- Job records live in `.jobs\<job_id>\` (the last 50 jobs are kept).

## 7. Troubleshooting

| Symptom | Cause / fix |
| --- | --- |
| `start-public.ps1`: "No saved config" | Run `setup-public.ps1` first (3.3). |
| "The saved config could not be decrypted" | DPAPI is per Windows user. Run as the same user who ran setup. |
| `refusing to start ... MCP_WORKSPACE_ROOT: ...` | The folder must exist, be absolute, local, not a drive root, not overlap this repo. |
| `refusing to start: edit jobs cannot be enabled: ... --version failed` | The CLI is missing or broken. Install it or set `MCP_CLAUDE_PATH` / `MCP_CODEX_PATH` / `MCP_AGY_PATH` to the absolute `.exe` path. |
| `warning: ... differs from the tested version` | Informational only; the server keeps running. Update the repo if CLI options changed. For Antigravity CLI it always appears for now, because no tested version is recorded yet (`unverified`). |
| Gemini shows an error page with a `redirect_uri` | Expected on first connect: run `setup-public.ps1 -SetRedirect "<uri>"`, restart, reconnect. |
| Consent page says too many attempts | 5 wrong passwords in 15 minutes lock sign-in; wait and retry. |
| Gemini asks to sign in again | Refresh token expired (30 days unused), was revoked, or `refresh-tokens.json` was deleted. Sign in once. |
| `job_submit` / `action_run` returns `error: busy` | 1 edit / 2 research / 1 action at a time. Wait with `job_wait`, or schedule with `continue_from` / `after`. |
| Job `failed` with `resume_failed` | The CLI could not resume the session. Submit without `continue_from`, or continue with the other engine (handoff). |
| Job `failed` with `parent_failed` | The job it was scheduled after did not succeed. |
| Job `failed` with `gateway_restarted` | The server stopped while the job ran; unfinished jobs are not resumed. |
| Edit job `failed` with `excluded_paths_modified` | Something under `.git`, `.claude`, `.codex`, `.gemini`, `.antigravity`, `.venv`, `node_modules`, `.env*`, key files, … was added, changed or deleted during the job (by the worker or by another program). The changes stay; `logs\public-server.log` names the affected paths — inspect them (e.g. `git status`, `.git\hooks\`) before trusting the workspace. |
| Edit job `failed` with `unsafe_work_tree` | A link or junction appeared in the workspace during the job. Check where it points and remove it if you did not create it. |
| `action_run` returns `invalid_input` about `allow_leading_dash` | The `text` would start with `-` or `/` and become an option of the tool. Rephrase it, or (only if the tool is safe with that) re-register the action with `--allow-leading-dash`. |
| GPT / agy job `expired` | `-GptAutoStart` / `-AgyAutoStart` is off and nobody approved it within 30 minutes. |
| GPT job fails with `gpt_usage_limit` | ChatGPT plan limit reached; retry later. |
| agy job fails with `cli_reported_error` / `cli_failed` | Antigravity CLI reported a status other than `SUCCESS`, or exited with a non-zero code. `job_get(detail="full")` shows its error in the report. |
| Action failed with `input_mismatch` / `action_invalid` | Check `action_admin.py show <name>` and `action_admin.py test <name>`. |
| Public URL returns 502 | The server is not running, or Funnel points to the wrong port (`tailscale funnel status`). |

## 8. Updating and removing

**Update:**

```powershell
git pull
.\.venv\Scripts\python.exe -m pip install -r requirements-public.txt
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\start-public.ps1 -WorkspaceRoot "C:\workspace" -CheckConfig
```

Then restart the server (or the scheduled task). `.private\`, `actions.json` and `.jobs\` are kept.

**Remove:**

1. Disconnect the connector in Gemini's connector settings.
2. `autostart.ps1 -Uninstall`, then stop any running server.
3. Stop exposing the port: `tailscale funnel reset` (this clears all Serve/Funnel settings — if you expose other
   services, turn off only the 8766 entry instead; check with `tailscale funnel status`).
4. Delete the repository folder (this removes `.private\`, `.jobs\`, `logs\` and `actions.json`). Your workspace
   folder is not touched.
