# FOR_AI.md — AI エージェント向けセットアップ手順書

[English](../../FOR_AI.md)

あなたは、ユーザーの Windows PC に **gemini-local-agent-orchestrator** を導入するよう依頼された AI エージェント
（Claude Code CLI、Codex CLI など）です。この文書の手順を順番に実行してください。成功条件の確認は省略しないでください。
背景は [ARCHITECTURE.md](ARCHITECTURE.md) と [SECURITY.md](SECURITY.md) にありますが、セットアップを完了するために
読む必要はありません。

## 0. 厳守ルール（最初に読むこと）

1. **チャットで秘密情報を聞かない。** 運用者パスワード、OAuth クライアントシークレット、トークン、redirect の ID を
   尋ねたり、受け取ったり、表示・記録・保存したりしてはいけません（ユーザー自身がコマンドに貼り付ける場合を除く）。
   ユーザーが誤ってチャットに秘密を貼った場合は、その値を使わず、漏れた種類（クライアントシークレット・運用者
   パスワード・トークン）に応じて [SECURITY.md](SECURITY.md) の 7 章「失効手順と緊急時の対応」の手順を実行するよう
   案内してください。
2. **`.private\` を見ない。** `.private\` 配下（`public-config.dpapi`、`refresh-tokens.json`）を開く・一覧する・
   コピーする・復号する・表示する・`git add` することは禁止です。許されるのは、`Test-Path` で
   `.private\public-config.dpapi` の**存在**を確認することだけです。
3. **対話入力・画面操作は人間に依頼する。** `setup-public.ps1` を自分で実行してはいけません（パスワードを入力させ、
   クライアントシークレットを一度だけ表示するため）。ブラウザや Gemini の設定画面を操作してもいけません。正確な
   コマンドや操作手順を示し、ユーザーの完了報告を待ってください。
4. **権限の範囲を広げない。** `jobs.py`、`public_server.py`、`workspace.py`、`actions.py` を編集しない。
   サンドボックスの指定・ツール一覧・待ち受けアドレスを変えない。ファイアウォールのポートを開けない。公開には
   ポート 8766 の Tailscale Funnel 以外を使わない。ユーザーに頼まれない限りアクションを登録しない。MCP アクション
   （`type: "mcp"`。ローカル stdio MCP サーバー 1 つの決まった 1 ツール）を頼まれた場合は、`action_admin.py add-mcp` で、
   インストール済みで版を固定したサーバーの実行ファイルを登録する（`npx -y pkg@latest` は使わない）。プレースホルダは
   `--arg` / `--args-file` の値にだけ置く。
5. **表示する内容では汎用プレースホルダを使う**（`<workspace>`、`<host>.<tailnet>.ts.net`）。`.private/`、
   `.jobs/`、`logs/`、`actions.json` は決してコミットしない（`.gitignore` 済み）。
6. 以下のコマンドはすべて **PowerShell** で、**リポジトリのルート**（この `docs/ja/` ではない）から実行します。
   `.ps1` は `powershell.exe -NoProfile -ExecutionPolicy Bypass -File <script>` で実行してください。

## 1. ユーザーから情報を集める（秘密でないものだけ）

ユーザーに尋ねるか、プロンプトの内容から確認します。

- `<workspace>`: ワーカーが編集してよい唯一のフォルダの絶対パス（例：`C:\workspace`）。すでに存在し、ローカル
  ドライブ上にあり、ドライブのルートではなく、このリポジトリと重ならないこと。
- Codex CLI（GPT）ワーカーを有効にするか（`-EnableGpt`）。有効にする場合、GPT ジョブを承認なしで開始するか
  （`-GptAutoStart`）。トレードオフを一文で説明すること：Codex CLI のサンドボックスは作業フォルダ外のファイルを
  **読み取れる**。
- Antigravity CLI ワーカーを有効にするか（`-EnableAgy`）。有効にする場合、agy ジョブを承認なしで開始するか
  （`-AgyAutoStart`）。トレードオフを一文で説明すること：このブリッジは Antigravity CLI を作業フォルダ内に閉じ込めない
  ため、作業フォルダ外のファイルを**読む可能性がある**。

## 2. 前提条件の確認

```powershell
python --version              # 3.11 以上であること
tailscale status              # この PC がログイン済みで表示されること
claude --version              # Claude Code CLI がインストール済み
codex --version               # Codex CLI。GPT を有効にする場合のみ
agy --version                 # Antigravity CLI。agy を有効にする場合のみ
Test-Path "<workspace>" -PathType Container
```

**成功条件:** Python が 3.11 以上、`tailscale status` にこのマシンが表示される、`claude --version` がバージョンを
表示する、作業フォルダの確認が `True` を返す。動作確認済みの版と異なるバージョンでも問題ありません（サーバーは警告
するだけです）。Claude Code CLI や Codex CLI が未ログインなら、ユーザー自身に `claude` / `codex` を一度対話的に起動して
ログインしてもらってください。agy を有効にする場合は Antigravity CLI についても同様です。`agy` が `PATH` に無ければ、
実行ファイルの絶対パスを `MCP_AGY_PATH` としてユーザー環境変数に設定するようユーザーに依頼してください。

## 3. 仮想環境の作成

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-public.txt
```

**成功条件:** pip が終了コード 0 で終わり、`.\.venv\Scripts\python.exe -c "import authlib, flask, waitress"` が
何も出力しない。

## 4. Tailscale Funnel でポート 8766 を公開

```powershell
tailscale funnel status
tailscale funnel --bg 8766    # 8766 がまだ公開されていない場合のみ
tailscale funnel status
```

**成功条件:** `https://<host>.<tailnet>.ts.net` が `http://127.0.0.1:8766` へ転送されていると表示される。その
ベース URL を記録します（秘密情報ではありません）。tailnet で Funnel が許可されていない場合は、Tailscale の管理
コンソールで有効にするようユーザーに依頼してください。

## 5. 初期設定 — 人間が行うステップ

存在だけを確認します。

```powershell
Test-Path .\.private\public-config.dpapi
```

`False` なら、ユーザーに**自分の対話端末で**次を実行し、終わったら知らせてもらうよう依頼します。

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\setup-public.ps1 -BaseUrl "https://<host>.<tailnet>.ts.net"
```

ユーザーへの案内：運用者パスワード（10 文字以上）を決めること。**Client ID**（既定は
`gemini-local-agent-orchestrator`）と **Client Secret**（一度だけ表示）をパスワードマネージャーに保存すること。
どちらもあなたに伝える必要はないことも伝えてください。

**成功条件:** `Test-Path .\.private\public-config.dpapi` が `True` を返す。

## 6. 構成チェックとサーバーの起動

フラグを組み立てます。常に `-WorkspaceRoot "<workspace>"` を付け、ユーザーの選択に応じて `-EnableGpt` /
`-GptAutoStart` や `-EnableAgy` / `-AgyAutoStart` を加えます。

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\start-public.ps1 -WorkspaceRoot "<workspace>" -CheckConfig
```

**成功条件:** 出力に `[public] configuration OK` と `edit jobs: ENABLED, DIRECT EDIT` の行がある（agy を有効に
した場合は、その行に `Antigravity worker ENABLED` も含まれる）。`warning: ... differs from the tested version` の行は
許容されます。Antigravity CLI については、動作確認済みの版がまだ記録されていないため、現状では毎回表示されます。

続いて、別の（バックグラウンドの）端末で `-CheckConfig` を外してサーバーを起動し、次で確認します。

```powershell
(Invoke-WebRequest -UseBasicParsing http://127.0.0.1:8766/.well-known/oauth-protected-resource).StatusCode
(Invoke-WebRequest -UseBasicParsing https://<host>.<tailnet>.ts.net/.well-known/oauth-protected-resource).StatusCode
```

**成功条件:** どちらも `200` を表示する。サーバーのログに `public (auth required) mode` と出ている。

## 7. Gemini へのカスタム連携の登録 — 人間が行うステップ

次の案内をそのままユーザーに伝え、完了を待ちます。

1. <https://gemini.google.com/customize/connectors> を開き、カスタム MCP 連携を追加する。
   - MCP サーバー URL: `https://<host>.<tailnet>.ts.net/mcp`
   - Client ID / Client Secret: ステップ 5 で保存した値
2. 接続を開始する。初回はこのサーバーのエラー画面が表示され、要求された `redirect_uri`
   （`https://oauth-redirect.googleusercontent.com/r/<id>` など）が示されるので、それをコピーする。
3. 対話端末で次を実行する。
   ```powershell
   powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\setup-public.ps1 -SetRedirect "<コピーした redirect_uri>"
   ```
4. エージェントに「redirect を設定した」と伝える。

その後、**サーバーを再起動**し（停止してから、ステップ 6 と同じ方法で起動）、ユーザーに Gemini で再度接続して、
同意画面で運用者パスワードを入力してもらいます。

**成功条件:** サーバーのログに `POST "/oauth/token" 200` に続いて `POST "/mcp" 200` が出る。ユーザーに Gemini
（推奨モデル：**Gemini 4 Neon**）で「read_sample を呼んで」と入力してもらい、サンプルの文章が返ることを確認します。

ユーザーに伝える使い方のヒント：`job_submit` / `action_run` は `wait_sec`（0〜45 秒）を受け付け、短い調査ジョブや
アクションの結果を同じ呼び出しの中で受け取れます。長いジョブは `job_wait` で追います。

## 8. 任意：ログオン時の自動起動

ユーザーが希望した場合のみ行います。GPT と agy についてはステップ 1 と同じ選択を使います。Codex CLI（GPT）ワーカーを
有効にした場合だけ `-EnableGpt` を、さらに自動開始を選んだ場合だけ `-GptAutoStart` を加えます（`-GptAutoStart` には
`-EnableGpt` が必須）。Antigravity CLI ワーカーの `-EnableAgy` / `-AgyAutoStart` も同様です（`-AgyAutoStart` には
`-EnableAgy` が必須）。どれも付けなければ、タスクは Claude Code CLI のワーカーのみで起動します。

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\autostart.ps1 -Install -WorkspaceRoot "<workspace>"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\autostart.ps1 -Status
```

例：`... -Install -WorkspaceRoot "<workspace>" -EnableGpt`（GPT ジョブはローカルでの承認待ち）、
`... -Install -WorkspaceRoot "<workspace>" -EnableGpt -GptAutoStart`、または
`... -Install -WorkspaceRoot "<workspace>" -EnableAgy`（agy ジョブはローカルでの承認待ち）。

**成功条件:** `-Status` でタスク `gemini-local-agent-orchestrator` が `Ready` または `Running` と表示され、
`arguments` の行に `-EnableGpt` / `-GptAutoStart` / `-EnableAgy` / `-AgyAutoStart` がユーザーの選択どおりにだけ
含まれている。

## 9. 任意：セルフテスト

```powershell
.\.venv\Scripts\python.exe -X utf8 public_selftest.py
.\.venv\Scripts\python.exe -X utf8 workspace_selftest.py
.\.venv\Scripts\python.exe -X utf8 jobs_selftest.py
.\.venv\Scripts\python.exe -X utf8 gpt_selftest.py
.\.venv\Scripts\python.exe -X utf8 actions_selftest.py
```

これらは実際の CLI を起動せず、実際の作業フォルダにも触れません。**成功条件:** いずれも終了コード 0 で終わる。

## 10. 完了報告（この形式で報告すること）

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

報告には、秘密情報、redirect の ID、`.private\` の内容を決して含めないでください。
