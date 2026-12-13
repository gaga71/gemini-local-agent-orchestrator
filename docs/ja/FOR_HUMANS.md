# FOR_HUMANS.md — 導入・運用ガイド

[English](../../FOR_HUMANS.md)

このガイドは PC の持ち主（運用者）向けです。ローカルの AI エージェントにセットアップを任せたい場合は
[FOR_AI.md](FOR_AI.md) を渡してください。パスワード・秘密情報・ブラウザ操作が必要な場面では、エージェントが手を止めて
あなたに依頼します。直接編集モードを有効にする前に、[SECURITY.md](SECURITY.md) に一度目を通してください。

## 1. 全体の流れ

```text
あなた（Web版 Gemini、Gemini 4 Neon 推奨）
  │  OAuth 2.0 で一度だけサインイン（運用者パスワード）→ リフレッシュトークンは 30 日有効、使うたびに延長
  ▼
Tailscale Funnel  https://<host>.<tailnet>.ts.net
  ▼
public_server.py  127.0.0.1:8766（OAuth サーバー + MCP エンドポイント /mcp）
  ▼
ジョブ: Claude Code CLI / Codex CLI / Antigravity CLI / 登録済みアクション  →  作業フォルダ 1 つ（例：C:\workspace）
```

セットアップで行うのは 5 つです：Python の仮想環境、Funnel の URL、暗号化された設定（パスワード＋クライアント
シークレット）、作業フォルダを指定したサーバーの起動、Gemini への連携登録。その後の日常利用は、Gemini に話しかける
だけです。

## 2. 前提条件

- Windows 10 / 11、PowerShell 5.1 または 7
- Python 3.11 以上
- [Tailscale](https://tailscale.com/)（ログイン済み、tailnet で Funnel が許可されていること）
- Claude Code CLI（インストール済みでログイン済み。一度 `claude` を対話的に起動しておく）
- 任意：Codex CLI（インストール済みでログイン済み。`engine="gpt"` を使う場合）
- 任意：Antigravity CLI（インストール済みでログイン済み。`engine="agy"` を使う場合）。ブリッジは `MCP_AGY_PATH`
  （絶対パス）が設定されていればそれを、無ければ `PATH` 上の `agy` を使います
- カスタム MCP 連携を追加できる Gemini アカウント
- 既存の作業フォルダ（例：`C:\workspace`。ローカルドライブ上、ドライブのルート以外、このリポジトリの外）

## 3. 手動セットアップ

### 3.1 クローンと仮想環境の作成

```powershell
git clone <repository-url> gemini-local-agent-orchestrator
cd gemini-local-agent-orchestrator
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-public.txt
```

### 3.2 Tailscale Funnel でポート 8766 を公開

```powershell
tailscale funnel --bg 8766
tailscale funnel status
```

表示された URL `https://<host>.<tailnet>.ts.net` を控えます。

### 3.3 暗号化された設定の作成（対話入力）

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\setup-public.ps1 -BaseUrl "https://<host>.<tailnet>.ts.net"
```

- **運用者パスワード**（10 文字以上）を決めます。保存されるのは scrypt ハッシュだけです。
- **Client ID**（既定は `gemini-local-agent-orchestrator`）と **Client Secret**（一度だけ表示）をパスワード
  マネージャーに保存します。控え忘れた場合は `setup-public.ps1 -RotateClientSecret` で再発行できます。
- 設定はすべて `.private\public-config.dpapi` に、Windows DPAPI であなたの Windows ユーザー専用に暗号化して保存され
  ます。

### 3.4 構成チェックとサーバーの起動

```powershell
# チェックのみ（秘密情報は表示されません）
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\start-public.ps1 -WorkspaceRoot "C:\workspace" -CheckConfig

# 起動：Claude Code CLI のみ
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\start-public.ps1 -WorkspaceRoot "C:\workspace"

# 起動：Claude Code CLI + Codex CLI（Codex CLI のジョブはローカルでの承認待ち）
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\start-public.ps1 -WorkspaceRoot "C:\workspace" -EnableGpt

# 起動：Claude Code CLI + Antigravity CLI（Antigravity CLI のジョブはローカルでの承認待ち）
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\start-public.ps1 -WorkspaceRoot "C:\workspace" -EnableAgy
```

`-EnableGpt` と `-EnableAgy` は併用できます。付けた場合、Codex CLI のジョブ（`engine="gpt"`）と Antigravity CLI の
ジョブ（`engine="agy"`）は最大 30 分間、ローカルでの承認を待ちます。

```powershell
.\.venv\Scripts\python.exe -X utf8 job_admin.py list
.\.venv\Scripts\python.exe -X utf8 job_admin.py show <job_id>
.\.venv\Scripts\python.exe -X utf8 job_admin.py approve <job_id>   # 却下する場合: reject <job_id>
```

#### 任意・非推奨：`-GptAutoStart`

> [!WARNING]
> `-GptAutoStart`（`-EnableGpt` が必須）を付けると、Codex CLI のジョブがローカルでの承認**なしで**開始します。Codex CLI の
> サンドボックスは**作業フォルダ外のファイルも読める**ため、トークンを持つ者が、あなたの Windows ユーザーが読める
> 他のファイル（認証情報や、ブリッジ自身の `.private\` フォルダを含む）を GPT に読ませ、レポートで返させることが
> できるようになります。先に [SECURITY.md](SECURITY.md) を読み、そのリスクを受け入れられる場合だけ追加してください。
>
> ```powershell
> powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\start-public.ps1 -WorkspaceRoot "C:\workspace" -EnableGpt -GptAutoStart
> ```

#### 任意・非推奨：`-AgyAutoStart`

> [!WARNING]
> `-AgyAutoStart`（`-EnableAgy` が必須）を付けると、Antigravity CLI のジョブがローカルでの承認**なしで**開始します。
> このブリッジは Antigravity CLI を作業フォルダ内に閉じ込めておらず、そのサンドボックスが作業フォルダ外の読み取りを
> 止めるかも確認していません。そのため、トークンを持つ者が、あなたの Windows ユーザーが読める他のファイル（ブリッジ
> 自身の `.private\` フォルダを含む）を Antigravity CLI に読ませ、レポートで返させることができるようになります。先に
> [SECURITY.md](SECURITY.md) を読み、そのリスクを受け入れられる場合だけ追加してください。
>
> ```powershell
> powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\start-public.ps1 -WorkspaceRoot "C:\workspace" -EnableAgy -AgyAutoStart
> ```

### 3.5 Gemini へのカスタム連携の登録

1. <https://gemini.google.com/customize/connectors> を開き、カスタム MCP 連携を追加します。
   - **MCP サーバー URL:** `https://<host>.<tailnet>.ts.net/mcp`
   - **Client ID / Client Secret:** 手順 3.3 で控えた値
2. 接続します。初回はこのサーバーのエラー画面で終わり、要求された `redirect_uri`
   （例：`https://oauth-redirect.googleusercontent.com/r/<id>`）が表示されます。これを登録します。
   ```powershell
   powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\setup-public.ps1 -SetRedirect "https://oauth-redirect.googleusercontent.com/r/<id>"
   ```
3. サーバーを再起動して再度接続し、同意画面で運用者パスワードを入力します。

以後、リフレッシュトークン（30 日有効、Gemini が更新するたびに延長）は SHA-256 ハッシュとして
`.private\refresh-tokens.json` に保存されるため、サーバーや PC を再起動しても再サインインは不要です。

## 4. Gemini からの使い方（Gemini 4 Neon）

Gemini で **Gemini 4 Neon** を選び、チャットで連携を有効にします。普通の言葉で依頼すれば、Gemini がツールを
呼び出します。例：

| 依頼の例 | Gemini が通常行うこと |
| --- | --- |
| 「作業フォルダの一覧を出して、README.md を読んで」 | `workspace_list`、`workspace_read` |
| 「何も変更せずに、`src/` の設計を Claude にレビューさせて」 | `job_submit(mode="research")` |
| 「`app.py` に入力チェックを追加するよう Claude に頼んで、diff を見せて」 | `job_submit(mode="edit")`、`job_wait`、`job_get(detail="full")` |
| 「並行して、リトライ処理の最新のベストプラクティスを GPT に出典付きで調べさせて」 | `job_submit(engine="gpt", mode="research")` |
| 「`utils.py` の足りない docstring を agy（Antigravity CLI）に書かせて」 | `job_submit(engine="agy", mode="edit")` |
| 「さっきのジョブの続きで、テストも追加して」 | `job_submit(continue_from=<job_id>)`（同じセッションを再開） |
| 「その編集が終わったら `app.py` の行数を数えて」 | `action_run(name="count_lines", input_path="app.py", after=<job_id>)` |
| 「`app.py` の行数をすぐ教えて」 | `action_run(name="count_lines", input_path="app.py", wait_sec=30)` |
| 「`utils.py` が何をしているか Claude にさっと聞いて」 | `job_submit(mode="research", wait_sec=45)` |
| 「この名前変更は軽いモデル・low effort でいいよ」 | `job_submit(model=..., effort="low")` |
| 「この大きなリファクタリングには 45 分あげて」 | `job_submit(timeout_min=45)` |
| 「今何が動いてる？調査ジョブは取り消して」 | `job_list(state="active")`、`job_cancel` |

ヒント：

- ポーリングではなく **`job_wait` で待つ**よう Gemini に頼むと効率的です。指定したジョブがすべて終わればすぐ返ります
  （1 回あたり最大 45 秒）。
- 短い調査ジョブやアクションでは、`job_submit` / `action_run` に **`wait_sec`**（0〜45 秒、既定 0）を付けると、
  同じ呼び出しの中で完了を待って結果まで返します。時間内に終わらなければ `job_id` と状態が返るので、Gemini は
  `job_wait` で待ち続けます。GPT / agy の承認待ちのジョブや、`continue_from` / `after` で予約されたジョブはすぐに返ります。
- `job_get` は Gemini のコンテキストを節約するため、既定では**要約**を返します。必要なときは「diff 全文を見せて」と
  頼んでください。
- 編集は作業フォルダへ直接書き込まれ、失敗や取り消しの場合も**元に戻されません**。取り消せるようにしたい場合は、
  作業フォルダを git で管理してください。

## 5. 自分のツールを登録する（`action_admin.py`）

アクションとは、一度登録しておけば Gemini が `action_run` で実行できるコマンド、`127.0.0.1` の HTTP API、または
ローカルの stdio MCP サーバーの決まった 1 ツールです。
`actions.json` は実行のたびに読み直されるため、**再起動は不要**です。PowerShell では、プレースホルダを必ず単引用符で
囲んでください（`'{input}'`）。囲まないと波かっこが消えてしまいます。

プレースホルダ：`{input}`（入力ファイルの絶対パス）、`{text}`、`{output}`（ブリッジが決める出力先の絶対パス）、
`{workspace}`（作業フォルダの絶対パス）。

```powershell
# count_lines: 作業フォルダ内のファイルの行数を数える（読み取りのみ。作業フォルダのコードは実行しない）
.\.venv\Scripts\python.exe -X utf8 action_admin.py add-cli count_lines `
  --desc "Count the lines of a text file in the workspace" --timeout 60 `
  -- "C:\path\to\python.exe" -I -c 'import sys, pathlib; print(len(pathlib.Path(sys.argv[1]).read_bytes().splitlines()))' '{input}'

# convert_file: 作業フォルダ内のファイルをローカルツールで変換し、.html を出力
.\.venv\Scripts\python.exe -X utf8 action_admin.py add-cli convert_file `
  --desc "Convert a Markdown file in the workspace to HTML" `
  --cwd "C:\path\to\mytool" --ext .html `
  -- "C:\path\to\mytool\.venv\Scripts\python.exe" convert.py --in '{input}' --out '{output}'

# local_api: テキストをローカル HTTP API に POST し、応答を JSON ファイルとして保存
.\.venv\Scripts\python.exe -X utf8 action_admin.py add-http local_api `
  --desc "Generate a result from text with the local API" `
  --url "http://127.0.0.1:8000/api/generate" `
  --field prompt='{text}' --field max_items=20 --response file --ext .json

# summarize: ローカルの stdio MCP サーバーの "summarize" ツールを呼ぶ（サーバーの起動コマンドは -- の後ろ）
.\.venv\Scripts\python.exe -X utf8 action_admin.py add-mcp summarize `
  --desc "Summarize text with the local MCP server" `
  --tool summarize --arg 'text={text}' --timeout 120 `
  -- "C:\path\to\server.exe" --stdio

# 試運転・確認・削除
.\.venv\Scripts\python.exe -X utf8 action_admin.py test count_lines --input-file "C:\workspace\README.md"
.\.venv\Scripts\python.exe -X utf8 action_admin.py test convert_file --input-file "C:\workspace\README.md"
.\.venv\Scripts\python.exe -X utf8 action_admin.py test local_api --text "hello"
.\.venv\Scripts\python.exe -X utf8 action_admin.py test summarize --text "hello"
.\.venv\Scripts\python.exe -X utf8 action_admin.py list
.\.venv\Scripts\python.exe -X utf8 action_admin.py show convert_file
.\.venv\Scripts\python.exe -X utf8 action_admin.py remove convert_file
```

MCP アクション（`add-mcp`）について：

- 1 アクションは **1 サーバーの決まった 1 ツール**です。Gemini が別のツールを選んだり、サーバーの起動コマンドを
  変えたりすることはできません。
- 実行は毎回**ステートレス**です。ブリッジがサーバーを起動し、`initialize` のあと `tools/call` でツールを 1 回だけ
  呼び、サーバーを終了します。実行間で状態は保持されません。
- サーバーからクライアントへの逆方向の要求（`sampling`、`elicitation`、`roots`）は拒否します。
- プレースホルダが使えるのは `--arg` / `--args-file` の値（ツールの `arguments`）だけです。サーバーの起動コマンド、
  `--cwd`、`--env` には使えません。
- `--response text`（既定）はツールのテキストを返し、`--response file --ext .png` は最初の画像・音声（無ければ
  テキスト）を出力ファイルに保存します。
- サーバーは**インストール済みでバージョンを固定した**実行ファイルを登録してください。`npx -y pkg@latest` のような
  登録は避けてください。呼び出すたびに最新版をダウンロードして実行することになります。

`--desc` の説明文は Gemini に表示されます（日本語でも構いません）。出力は
`<workspace>\outputs\<action_name>\<job_id><ext>` に保存され、`outputs\` は編集ジョブのスナップショットと diff から
除外されます。ファイル形式は [actions.example.json](../../actions.example.json)、全フィールドの仕様は
[ARCHITECTURE.md](ARCHITECTURE.md#6-actionsjson) を参照してください。Gemini に見えるのはアクション名・説明・受け付ける
入力だけで、コマンドラインは見えません。アクションは、ファイルを読む・変換するだけのものを推奨します。作業フォルダの
コードを実行するアクション（テストランナーなど）は、AI が編集できるコードを、あなたの権限でサンドボックスの外で実行
することになります（[SECURITY.md](SECURITY.md) を参照）。

## 6. 自動起動とログ

```powershell
# Claude Code CLI のみ（既定）
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\autostart.ps1 -Install -WorkspaceRoot "C:\workspace"
# 任意：Codex CLI（engine="gpt"）も有効にする（ジョブは job_admin.py での承認待ち）
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\autostart.ps1 -Install -WorkspaceRoot "C:\workspace" -EnableGpt
# 任意：Codex CLI のジョブも承認なしで開始する（先に SECURITY.md を読んでください）
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\autostart.ps1 -Install -WorkspaceRoot "C:\workspace" -EnableGpt -GptAutoStart
# 任意：Antigravity CLI（engine="agy"）も有効にする（ジョブは job_admin.py での承認待ち）
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\autostart.ps1 -Install -WorkspaceRoot "C:\workspace" -EnableAgy
# 任意：Antigravity CLI のジョブも承認なしで開始する（先に SECURITY.md を読んでください）
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\autostart.ps1 -Install -WorkspaceRoot "C:\workspace" -EnableAgy -AgyAutoStart

powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\autostart.ps1 -Status
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\autostart.ps1 -Uninstall
```

- `-Install` は、タスクスケジューラにタスク `gemini-local-agent-orchestrator` を登録します。ログオン時（30 秒遅延）に、
  ログオン中のみ、`-LogFile logs\public-server.log` 付きで起動します。`-EnableGpt` / `-GptAutoStart` /
  `-EnableAgy` / `-AgyAutoStart` は、`-Install` に指定した場合だけサーバーに渡されます（`-GptAutoStart` には
  `-EnableGpt`、`-AgyAutoStart` には `-EnableAgy` が必須）。既定では Claude Code CLI のみが有効です。タスクは agy を
  `MCP_AGY_PATH`（ユーザー環境変数として設定する）または `PATH` 上の `agy` から探します。失敗時は最大 3 回まで再起動
  します。作業フォルダや GPT / agy の指定を変更するには `-Install` を再実行します。
  すぐに開始するには `Start-ScheduledTask -TaskName gemini-local-agent-orchestrator` を実行します。
- `-Status` は、タスクの状態、ポート 8766 で待ち受けているプロセス、ログの末尾 20 行を表示します。
- ログ：`logs\public-server.log`（起動時に 5 MB を超えていれば `.1` へ退避）。記録されるのはメソッド・パス・
  ステータス・固定の理由タグだけで、トークン・クエリ文字列・リクエスト本文は記録されません。リアルタイムで見るには
  `Get-Content .\logs\public-server.log -Tail 50 -Wait` を使います。
- ジョブの記録は `.jobs\<job_id>\` にあります（直近 50 件を保持）。

## 7. トラブルシューティング

| 症状 | 原因・対処 |
| --- | --- |
| `start-public.ps1` で "No saved config" | 先に `setup-public.ps1` を実行してください（3.3）。 |
| "The saved config could not be decrypted" | DPAPI は Windows ユーザーごとです。セットアップしたのと同じユーザーで実行してください。 |
| `refusing to start ... MCP_WORKSPACE_ROOT: ...` | フォルダは既存・絶対パス・ローカル・ドライブのルート以外・このリポジトリと重ならないことが必要です。 |
| `refusing to start: edit jobs cannot be enabled: ... --version failed` | CLI が無いか壊れています。インストールするか、`MCP_CLAUDE_PATH` / `MCP_CODEX_PATH` / `MCP_AGY_PATH` に `.exe` の絶対パスを設定してください。 |
| `warning: ... differs from the tested version` | 情報表示のみで、サーバーは動き続けます。CLI のオプションが変わった場合はリポジトリを更新してください。Antigravity CLI については、動作確認済みの版がまだ記録されていない（`unverified`）ため、現状では毎回表示されます。 |
| Gemini で `redirect_uri` 付きのエラー画面が出る | 初回接続では想定どおりです。`setup-public.ps1 -SetRedirect "<uri>"` を実行し、再起動して再接続してください。 |
| 同意画面で試行回数の上限と表示される | 15 分以内に 5 回パスワードを間違えるとロックされます。時間をおいて再試行してください。 |
| Gemini から再サインインを求められる | リフレッシュトークンの期限切れ（30 日未使用）、失効、または `refresh-tokens.json` の削除です。一度サインインしてください。 |
| `job_submit` / `action_run` が `error: busy` を返す | 同時に実行できるのは編集 1 / 調査 2 / アクション 1 件です。`job_wait` で待つか、`continue_from` / `after` で予約してください。 |
| ジョブが `resume_failed` で `failed` | CLI がセッションを再開できませんでした。`continue_from` なしで投入するか、別エンジンで継続（handoff）してください。 |
| ジョブが `parent_failed` で `failed` | 予約元のジョブが成功しませんでした。 |
| ジョブが `gateway_restarted` で `failed` | 実行中にサーバーが停止しました。未完了のジョブは再開されません。 |
| 編集ジョブが `excluded_paths_modified` で `failed` | ジョブ中に `.git`、`.claude`、`.codex`、`.gemini`、`.antigravity`、`.venv`、`node_modules`、`.env*`、鍵ファイルなどの下で追加・変更・削除がありました（ワーカーか、別のプログラムによるもの）。変更は残っています。`logs\public-server.log` に該当する相対パスが出るので、作業フォルダを信頼する前に確認してください（`git status`、`.git\hooks\` など）。 |
| 編集ジョブが `unsafe_work_tree` で `failed` | ジョブ中に作業フォルダにリンクやジャンクションが作られました。指す先を確認し、自分で作ったものでなければ削除してください。 |
| `action_run` が `allow_leading_dash` に触れた `invalid_input` を返す | `text` が `-` や `/` で始まり、ツールのオプションとして解釈されうる値です。言い換えるか、そのツールで問題ないと確認できた場合だけ `--allow-leading-dash` を付けてアクションを登録し直してください。 |
| GPT / agy ジョブが `expired` | `-GptAutoStart` / `-AgyAutoStart` が無効で、30 分以内に誰も承認しませんでした。 |
| GPT ジョブが `gpt_usage_limit` で失敗 | ChatGPT プランの使用上限です。時間をおいて再実行してください。 |
| agy ジョブが `cli_reported_error` / `cli_failed` で失敗 | Antigravity CLI が `SUCCESS` 以外の状態を返したか、0 以外の終了コードで終了しました。`job_get(detail="full")` のレポートにそのエラーが出ます。 |
| アクションが `input_mismatch` / `action_invalid` で失敗 | `action_admin.py show <name>` と `action_admin.py test <name>` で確認してください。 |
| 公開 URL が 502 を返す | サーバーが起動していないか、Funnel の転送先ポートが違います（`tailscale funnel status`）。 |

## 8. 更新と削除

**更新：**

```powershell
git pull
.\.venv\Scripts\python.exe -m pip install -r requirements-public.txt
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\start-public.ps1 -WorkspaceRoot "C:\workspace" -CheckConfig
```

その後、サーバー（またはスケジュールタスク）を再起動します。`.private\`、`actions.json`、`.jobs\` はそのまま残ります。

**削除：**

1. Gemini の連携設定から連携を解除します。
2. `autostart.ps1 -Uninstall` を実行し、動いているサーバーを停止します。
3. ポートの公開をやめます：`tailscale funnel reset`（Serve/Funnel の設定がすべて消えます。他のサービスも公開して
   いる場合は 8766 の項目だけを無効にしてください。`tailscale funnel status` で確認できます）。
4. リポジトリのフォルダを削除します（`.private\`、`.jobs\`、`logs\`、`actions.json` も消えます）。作業フォルダには
   触れません。
