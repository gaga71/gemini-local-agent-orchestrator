# SECURITY.md — What is protected, and the honest limits

[日本語版 / Japanese](docs/ja/SECURITY.md)

**gemini-local-agent-orchestrator** deliberately trades some isolation for convenience: once you have signed in,
Gemini can start AI workers that **edit files on your PC without asking you again**. The design goal is to make that
safe enough for a single owner by keeping the blast radius small and well-defined — not to make it impossible to
misuse. Read this page before enabling direct-edit mode. Technical details are in [ARCHITECTURE.md](ARCHITECTURE.md).

## 1. The balance in one table

| Closed off (security) | Kept easy (convenience) |
| --- | --- |
| OAuth 2.0 with PKCE S256, one pre-registered client, operator password with lockout | Sign in once; 30-day sliding refresh token survives server / PC restarts |
| Single scope `mcp:bridge`, exact-match redirect URIs on Google's official hosts only | No per-job approval for Claude Code and actions (optionally for Codex too) |
| One operator-chosen workspace folder; secrets-like names hidden | Parallel jobs: 1 edit + 2 research + 1 action |
| Claude Code limited to `Read,Edit,Write` (edit) or `Read` (research); no shell, no MCP | Scheduling (`continue_from` / `after`), session resume and cross-engine handoff |
| Only commands / local URLs the operator registered in `actions.json` | Register a tool once, use it from Gemini with no restart |
| Server bound to `127.0.0.1`; secrets DPAPI-encrypted; tokens stored as hashes only | `autostart.ps1` starts the server at logon (Claude Code only unless you add `-EnableGpt`) |

## 2. What is reachable from the Internet

Through Tailscale Funnel, `https://<host>.<tailnet>.ts.net` forwards to `127.0.0.1:8766`. Anyone on the Internet can
reach:

- **Metadata** (`/.well-known/...`): public by design; contains URLs and the scope name only.
- **The consent page** (`/oauth/authorize`): only works with the registered client ID, an exact registered
  `redirect_uri` and PKCE; requires the operator password; 5 failures in 15 minutes lock it.
- **The token endpoint** (`/oauth/token`, `/oauth/revoke`): requires the client secret.
- **`/mcp`**: returns `401` without a valid Bearer token.

Nothing else is exposed: no file paths, no job data, no logs. The local-only `server.py` (port 8765, no auth) must
never be exposed. Your Tailscale account itself is part of the trust boundary.

## 3. What a token holder can do

"Token holder" means Gemini acting for you — or anyone who obtains a valid access / refresh token, or the client
secret **and** your password. Such a party can, without further confirmation on the PC:

- List, read and search files in the workspace (except the hidden names below).
- Have Claude Code **create, modify or delete any file in the workspace**.
- Have Claude Code read files in the workspace and report their contents back.
- Run every action registered in `actions.json`, with any `text` / `input_path` the action accepts.
- With `-EnableGpt -GptAutoStart`: have Codex edit the workspace, **run commands inside its sandbox**, and — because
  its sandbox can read outside the workspace — **read files elsewhere on the PC that your Windows user can read**.
- In research mode with GPT: search the web (so data it has read could be included in search queries).
- Cancel jobs, and consume your Claude / ChatGPT plan quota.

A token holder **cannot**: change the workspace root, register or change actions, change worker flags, tools,
sandbox or bind address, or obtain the client secret or password from the server. `.private\` lies outside the
workspace, so the MCP file tools (`workspace_*`) cannot reach it. Claude Code workers are kept away from it only by
Claude Code's own tool restrictions (`--restricted --safe-mode`, tools fixed to `Read,Edit,Write` / `Read`, the
workspace as `cwd`) and the fixed preamble — **not by an OS sandbox**: Claude Code runs as your Windows user, so if
those restrictions were bypassed (a Claude Code bug, or an instruction that gets past them) it could read `.private\`
like any other file your user can read. Codex workers are different: their sandbox can read outside the workspace by
design, so with `-GptAutoStart` files such as those in `.private\` can also be read (see section 5).

## 4. Protections in place

- **Authentication:** see section 1. Access tokens live 1 hour and only in memory; a server restart invalidates them.
  Refresh tokens are stored as SHA-256 hashes only, scoped to the client ID and resource.
- **Secrets at rest:** the config is encrypted with Windows DPAPI (current user); the password is a scrypt hash; the
  client secret a SHA-256. The bridge never puts these secrets in argv, in the environment of workers or actions,
  or in logs.
- **Workspace boundary:** local absolute folder only; relative paths checked component by component; links and
  junctions never followed; `.git`, `.env*`, `.ssh`, `.aws`, key files (`.pem`, `.key`, `.pfx`, `.p12`), credential
  files and the bridge's own folders hidden from the tools and from snapshots / diffs (changes to them during an edit
  job are still detected — see post-run checks).
- **Claude Code:** `--restricted --safe-mode --strict-mcp-config`, tools fixed to `Read,Edit,Write` (edit) or `Read`
  (research), no permission prompts, workspace as `cwd`, instruction passed on stdin behind a fixed preamble.
- **Codex:** user config and rules ignored; `workspace-write` sandbox without network for edits; `read-only` sandbox
  for research; approval required unless you choose `-GptAutoStart`.
- **Actions:** only operator-registered entries; MCP sees name / description / inputs only; no shell; HTTP limited to
  `127.0.0.1` / `localhost` (redirects elsewhere refused); `.bat`/`.cmd` reject cmd.exe metacharacters in inputs; a
  `text` / input value that would turn a command-line argument into an option (it starts with `-` or `/`, e.g.
  `--pre=x.bat`) is refused unless the operator set `"allow_leading_dash": true` on that action.
- **Process control:** every worker and action runs in a Windows Job Object (killed with its children on cancel,
  timeout, output overflow or server exit); the worker executable's hash is re-checked before each launch.
- **Environment variables:** Claude Code / Codex workers get only a minimal allow-list (system paths, profile
  folders, the CLIs' config folders, …); `MCP_*` and secret-looking names are never passed. Registered actions
  inherit your user environment **except** `MCP_*` and secret-looking names (any name containing `API_KEY`,
  `SECRET`, `TOKEN` or `PASSWORD`, e.g. `*_API_KEY` / `*_SECRET` / `*_TOKEN` / `*_PASSWORD`, case-insensitive);
  variables you set explicitly in the action's `env` are passed as written.
- **Post-run checks:** an edit job fails if its snapshot was modified, unexpected files appeared in its own job
  folder under `.jobs\`, anything under the excluded names (`.git`, `.claude`, `.codex`, `.venv`, `venv`,
  `node_modules`, `.env*`, key files, …) was added, changed or deleted (`excluded_paths_modified` — compared by name,
  size and modification time; contents are never read and `job_get` shows only the code), or a link / junction
  appeared in the workspace that was not there before the run (`unsafe_work_tree`). A diff against the pre-run
  snapshot is always produced for edits. These checks look only at the workspace and the job folder — see section 5.

## 5. Honest limits

- **This is not an OS sandbox.** Claude Code's confinement to the workspace relies on Claude Code's own tool
  restrictions (`--restricted --safe-mode` and the fixed tool list) and on the post-run checks. The bridge detects
  some problems after the fact; it does not prevent them at the kernel level. Workers run as your Windows user with
  your permissions.
- **Direct-edit mode does not detect writes outside the workspace folder.** The post-run checks compare the workspace
  (and the job's own folder) only. If a worker wrote to another folder your user can write to — your profile,
  another project, a startup folder — the bridge would not notice; only the worker's own restrictions (Claude Code's
  tool limits, Codex's `workspace-write` sandbox) stand in the way.
- **The excluded-name check is detection, not prevention, and is metadata-based.** It compares names, sizes and
  modification times, so a worker that can run commands (Codex) could hide a rewrite by restoring the timestamp. It
  also cannot tell who made a change: another program touching those folders during the run (for example an editor's
  background `git fetch`, or a build tool writing into `node_modules`) fails the job too. The changes stay in place
  either way — check them with git.
- **Codex can read outside the workspace.** Its `workspace-write` / `read-only` sandboxes restrict writes and network,
  not reads. With `-GptAutoStart`, a token holder can make GPT read other files your user can read (including
  credentials and the bridge's own `.private\` folder) and return them in the report. Leave `-GptAutoStart` off if
  that is not acceptable. `autostart.ps1 -Install` enables GPT only when you pass `-EnableGpt`, and auto-start only
  when you also pass `-GptAutoStart`.
- **No rollback.** Edits are applied directly. Failed, cancelled or timed-out jobs keep their partial changes.
  Use git (or backups) in the workspace.
- **Prompt injection.** Files in the workspace, web pages (GPT research) and previous reports (handoff) are input to
  the AI. Malicious content there can steer a worker within its permissions. The fixed preambles reduce, but do not
  eliminate, this risk.
- **Registered actions run with your rights.** Whatever a registered command can do, a token holder can trigger. Do
  not register general-purpose interpreters or shells that take `{text}` as code.
- **Funnel is public.** Availability is not protected (no rate limiting beyond the password lockout); anyone can
  reach the consent page.
- **Gemini and the model providers see your data.** Instructions, file contents read by tools, reports and diffs are
  sent to Google, and workers send data to Anthropic / OpenAI under your accounts.
- **Not audited.** This is an unofficial hobby-grade project without a formal security review. Use at your own risk.

## 6. Recommended operation

1. Use a **dedicated workspace** containing only what the AI should touch — not your home folder or a folder with
   credentials. Keep it under git.
2. Use a **strong, unique operator password** and keep the client secret in a password manager.
3. Keep **`-GptAutoStart` off** unless you need it; approve Codex jobs with `job_admin.py`.
4. Register **narrow actions** (fixed program, fixed options, explicit inputs); test with `action_admin.py test`.
5. Review **diffs** (`job_get(detail="full")`) before relying on edits; check `logs\public-server.log` from time to time.
6. Keep Windows, Tailscale, Python packages and the CLIs **up to date**; re-run `-CheckConfig` after updates.
7. Stop the server (or `autostart.ps1 -Uninstall`) when you will not use it for a long time.

## 7. Revocation and incident response

| Situation | Action |
| --- | --- |
| Disconnect Gemini normally | Remove the connector in Gemini's connector settings. |
| Invalidate all sessions now | Stop the server, delete `.private\refresh-tokens.json`, start it again (access tokens die with the process). |
| Client secret leaked | `setup-public.ps1 -RotateClientSecret`, restart, update the secret in Gemini. |
| Password leaked | Re-run `setup-public.ps1` (full re-initialization: type `overwrite`), delete `refresh-tokens.json`, restart, register the connector again. |
| Suspicious activity | Stop the server (`Stop-ScheduledTask -TaskName gemini-local-agent-orchestrator` and close the process), `tailscale funnel reset`, inspect `logs\` and `.jobs\`, check the workspace with git, then rotate as above. |
| Stop exposure entirely | `tailscale funnel reset` (or turn off only the 8766 entry). |

## 8. Reporting a vulnerability

Please do not open a public issue for security problems. Use GitHub's **private vulnerability reporting**
("Security" tab → "Report a vulnerability") on this repository, with steps to reproduce and the affected version.
