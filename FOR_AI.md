# FOR_AI.md — Setup procedure for AI agents

[日本語版 / Japanese](docs/ja/FOR_AI.md)

You are an AI agent (Claude Code CLI, Codex CLI, or similar) asked to install **gemini-local-agent-orchestrator** on the
user's Windows PC. Follow this document step by step. Do not skip the success checks. Background is in
[ARCHITECTURE.md](ARCHITECTURE.md) and [SECURITY.md](SECURITY.md); you do not need to read them to complete setup.

## 0. Hard rules (read first)

1. **Never ask for secrets in chat.** Do not ask for, accept, echo, log or store the operator password, the OAuth
   client secret, tokens, or the redirect ID beyond what the user pastes into a command themselves. If the user pastes
   a secret into the chat anyway, do not reuse it, and tell them to follow the steps in
   [SECURITY.md §7](SECURITY.md#7-revocation-and-incident-response) for what leaked (client secret, operator
   password, or token).
2. **Never read `.private\`.** Do not open, list, copy, decrypt, print or `git add` anything under `.private\`
   (`public-config.dpapi`, `refresh-tokens.json`). Checking whether `.private\public-config.dpapi` *exists* with
   `Test-Path` is the only allowed access.
3. **Hand interactive / screen steps to the human.** You must not run `setup-public.ps1` yourself (it prompts for a
   password and prints the client secret once). You must not operate the browser or the Gemini settings screen.
   Print the exact command or click path, then wait for the user to confirm.
4. **Do not widen the scope.** Do not edit `jobs.py`, `public_server.py`, `workspace.py` or `actions.py`; do not
   change sandbox flags, tool lists, or bind address; do not open firewall ports; do not use anything other than
   Tailscale Funnel on port 8766 for exposure. Do not register actions unless the user asks. If the user asks for an
   MCP action (`type: "mcp"`, one fixed tool of one local stdio MCP server), register it with
   `action_admin.py add-mcp` pointing at an installed, version-pinned server executable — not `npx -y pkg@latest` —
   and put placeholders only in `--arg` / `--args-file` values.
5. **Use generic placeholders** in everything you print: `<workspace>`, `<host>.<tailnet>.ts.net`. Never commit
   `.private/`, `.jobs/`, `logs/` or `actions.json` (they are in `.gitignore`).
6. All commands below run in **PowerShell** from the repository root. Use
   `powershell.exe -NoProfile -ExecutionPolicy Bypass -File <script>` for `.ps1` files.

## 1. Collect inputs from the user (non-secret only)

Ask for, or confirm from the user's prompt:

- `<workspace>`: absolute path of the single folder the workers may edit (e.g. `C:\workspace`). It must already exist,
  be on a local drive, not be a drive root, and not overlap this repository.
- Whether to enable the Codex CLI (GPT) worker (`-EnableGpt`), and if so whether GPT jobs should start without approval
  (`-GptAutoStart`). Explain the trade-off in one sentence: Codex CLI's sandbox can **read** files outside the workspace.
- Whether to enable the Antigravity CLI worker (`-EnableAgy`), and if so whether agy jobs should start without approval
  (`-AgyAutoStart`). Explain the trade-off in one sentence: this bridge does not confine Antigravity CLI to the
  workspace, so it **may read** files outside it.

## 2. Check prerequisites

```powershell
python --version              # must be 3.11 or newer
tailscale status              # must show this PC as logged in
claude --version              # Claude Code CLI installed
codex --version               # Codex CLI; only if GPT is enabled
agy --version                 # Antigravity CLI; only if agy is enabled
Test-Path "<workspace>" -PathType Container
```

**Success:** Python ≥ 3.11, `tailscale status` lists this machine, `claude --version` prints a version, the workspace
test prints `True`. A version different from the tested one is fine (the server only warns). If Claude Code CLI or
Codex CLI is not signed in, ask the user to run `claude` / `codex` once interactively and sign in themselves; do the
same for Antigravity CLI if agy is enabled. If `agy` is not on `PATH`, ask the user to set `MCP_AGY_PATH` (the
absolute path of the executable) as a user environment variable.

## 3. Create the virtual environment

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-public.txt
```

**Success:** pip exits with code 0 and `.\.venv\Scripts\python.exe -c "import authlib, flask, waitress"` prints nothing.

## 4. Expose port 8766 with Tailscale Funnel

```powershell
tailscale funnel status
tailscale funnel --bg 8766    # only if 8766 is not already exposed
tailscale funnel status
```

**Success:** the status shows `https://<host>.<tailnet>.ts.net` proxying to `http://127.0.0.1:8766`. Record that
base URL (it is not a secret). If Funnel is not enabled for the tailnet, ask the user to enable it in the Tailscale
admin console.

## 5. Initial configuration — HUMAN step

Check only for existence:

```powershell
Test-Path .\.private\public-config.dpapi
```

If `False`, ask the user to run this **in their own interactive terminal** and tell you when done:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\setup-public.ps1 -BaseUrl "https://<host>.<tailnet>.ts.net"
```

Tell them: choose an operator password (10+ characters), and store the **Client ID** (default
`gemini-local-agent-orchestrator`) and the **Client Secret** (shown once) in their password manager. Do not ask them
to tell you either.

**Success:** `Test-Path .\.private\public-config.dpapi` returns `True`.

## 6. Validate and start the server

Build the flags: always `-WorkspaceRoot "<workspace>"`; add `-EnableGpt` / `-GptAutoStart` and `-EnableAgy` /
`-AgyAutoStart` as the user chose.

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\start-public.ps1 -WorkspaceRoot "<workspace>" -CheckConfig
```

**Success:** output contains `[public] configuration OK` and an `edit jobs: ENABLED, DIRECT EDIT` line (with agy
enabled, that line also says `Antigravity worker ENABLED`). A line `warning: ... differs from the tested version` is
acceptable; for Antigravity CLI it always appears for now, because no tested version is recorded yet.

Then start the server in a separate (background) terminal without `-CheckConfig`, and verify:

```powershell
(Invoke-WebRequest -UseBasicParsing http://127.0.0.1:8766/.well-known/oauth-protected-resource).StatusCode
(Invoke-WebRequest -UseBasicParsing https://<host>.<tailnet>.ts.net/.well-known/oauth-protected-resource).StatusCode
```

**Success:** both print `200`. The server log shows `public (auth required) mode`.

## 7. Register the connector in Gemini — HUMAN step

Give the user these instructions verbatim and wait:

1. Open <https://gemini.google.com/customize/connectors> and add a custom MCP connector.
   - MCP server URL: `https://<host>.<tailnet>.ts.net/mcp`
   - Client ID / Client Secret: the values saved in step 5.
2. Start the connection. The first attempt shows an error page from this server that displays the requested
   `redirect_uri` (`https://oauth-redirect.googleusercontent.com/r/<id>` or similar). Copy it.
3. In an interactive terminal run:
   ```powershell
   powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\setup-public.ps1 -SetRedirect "<copied redirect_uri>"
   ```
4. Tell the agent "redirect set".

Then **restart the server** (stop it, start it again as in step 6), and ask the user to connect again in Gemini and
sign in with the operator password on the consent page.

**Success:** the server log shows `POST "/oauth/token" 200` followed by `POST "/mcp" 200`. Ask the user to type in
Gemini (recommended model: **Gemini 4 Neon**): "Call read_sample." — it should return the sample text.

Usage hint to pass on: `job_submit` / `action_run` accept `wait_sec` (0–45 s) to get the result of a short research
job or action in the same call; longer jobs are followed with `job_wait`.

## 8. Optional: start at logon

Only if the user wants it. Use the same GPT and agy choices as in step 1: add `-EnableGpt` only if the user enabled the
Codex CLI (GPT) worker, and `-GptAutoStart` only if they also chose auto-start (`-GptAutoStart` requires `-EnableGpt`);
likewise `-EnableAgy` / `-AgyAutoStart` for the Antigravity CLI worker (`-AgyAutoStart` requires `-EnableAgy`). Without
them, the task starts the Claude Code CLI worker only.

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\autostart.ps1 -Install -WorkspaceRoot "<workspace>"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\autostart.ps1 -Status
```

For example `... -Install -WorkspaceRoot "<workspace>" -EnableGpt` (GPT jobs wait for local approval),
`... -Install -WorkspaceRoot "<workspace>" -EnableGpt -GptAutoStart`, or
`... -Install -WorkspaceRoot "<workspace>" -EnableAgy` (agy jobs wait for local approval).

**Success:** `-Status` shows the task `gemini-local-agent-orchestrator` as `Ready` or `Running`, and its
`arguments` line contains `-EnableGpt` / `-GptAutoStart` / `-EnableAgy` / `-AgyAutoStart` only as the user chose.

## 9. Optional: self-tests

```powershell
.\.venv\Scripts\python.exe -X utf8 public_selftest.py
.\.venv\Scripts\python.exe -X utf8 workspace_selftest.py
.\.venv\Scripts\python.exe -X utf8 jobs_selftest.py
.\.venv\Scripts\python.exe -X utf8 gpt_selftest.py
.\.venv\Scripts\python.exe -X utf8 actions_selftest.py
```

These do not start the real CLIs or touch the real workspace. **Success:** each exits with code 0.

## 10. Completion report (use this format)

```text
Setup result: SUCCESS | PARTIAL | FAILED
- Python venv:        OK (Python x.y.z)
- Tailscale Funnel:   OK (https://<host>.<tailnet>.ts.net -> 127.0.0.1:8766)
- Config (.private):  present (created by the user)
- CheckConfig:        OK (Claude Code CLI vX, Codex CLI vY or "disabled", Antigravity CLI vZ or "disabled"; version warnings: none | <list>)
- Server:             running; local 200, public 200
- Gemini connector:   connected | waiting for user (<which step>)
- Workspace:          <workspace>
- GPT worker:         disabled | enabled (approval required) | enabled (auto-start)
- agy worker:         disabled | enabled (approval required) | enabled (auto-start)
- Autostart:          installed | not installed
- Self-tests:         passed | skipped | failed (<names>)
Next steps for the user: <short list, or "none">
```

Never include secrets, the redirect ID, or the contents of `.private\` in the report.
