# ARCHITECTURE.md — 技術仕様

[English](../../ARCHITECTURE.md)

**gemini-local-agent-orchestrator** の技術仕様の正本です。この文書と他のドキュメントが食い違う場合はこの文書が優先し、
この文書とコードが食い違う場合はコードが優先します（その場合は issue で知らせてください）。脅威モデルは
[SECURITY.md](SECURITY.md) を参照してください。

## 1. 構成要素

| ファイル | 役割 |
| --- | --- |
| `public_server.py` | 公開（認証必須）モード。Flask + Authlib による OAuth 2.0 認可サーバーと Streamable HTTP MCP エンドポイント `/mcp`。waitress で `127.0.0.1:8766`（16 スレッド）に待ち受け。 |
| `jobs.py` | ジョブ管理：キュー、並行枠、予約、ワーカー起動（Windows Job Object）、スナップショット、diff、レポート、resume / handoff。 |
| `workspace.py` | 作業フォルダのルート検査と読み取り専用の `workspace_*` ツール、除外規則、スナップショット走査。 |
| `actions.py` | `actions.json` のスキーマ・検証・プレースホルダ置換、`action_list` / `action_run` の定義、`run-http` / `run-mcp` 補助。 |
| `action_admin.py` | アクションの登録・試運転・一覧・削除を行う運用者用 CLI。 |
| `job_admin.py` | ローカル承認が必要なジョブを承認・却下する運用者用 CLI。 |
| `setup-public.ps1` / `public_setup.py` | 対話式の初期設定。DPAPI で暗号化した設定 `.private\public-config.dpapi` を書き込む。 |
| `start-public.ps1` | 設定を復号してこのプロセス限定の `MCP_*` 変数に設定し、`public_server.py` を起動する。 |
| `autostart.ps1` | ログオン時に `start-public.ps1` を実行するタスクスケジューラのタスクを登録する。 |
| `server.py` | ローカル専用の検証用サーバー（`127.0.0.1:8765`、認証なし、`read_sample` のみ）。絶対に公開しないこと。 |

公開モードの依存パッケージは `Authlib>=1.9,<2`、`Flask>=3,<4`、`waitress>=3,<4` です。それ以外は Python 標準
ライブラリのみで動作します。

## 2. OAuth 2.0 と MCP の流れ

```mermaid
sequenceDiagram
    participant G as Gemini（Web）
    participant T as Tailscale Funnel
    participant S as public_server.py
    participant U as 運用者（ブラウザ）
    G->>T: GET /.well-known/oauth-protected-resource/mcp
    T->>S: （127.0.0.1:8766 へ転送）
    S-->>G: リソースメタデータ（RFC 9728）、scope mcp:bridge
    G->>S: GET /.well-known/oauth-authorization-server（RFC 8414）
    G->>U: /oauth/authorize へリダイレクト（PKCE S256、redirect_uri）
    U->>S: 運用者パスワード（scrypt で照合、ロックアウトあり）
    S-->>G: 302 redirect_uri?code=...（コードは 5 分有効・1 回限り）
    G->>S: POST /oauth/token（クライアントシークレット + code_verifier）
    S-->>G: アクセストークン（1 時間）+ リフレッシュトークン（30 日）
    G->>S: POST /mcp  Authorization: Bearer <access>
    S-->>G: JSON-RPC の結果（tools/list、tools/call など）
    G->>S: POST /oauth/token grant_type=refresh_token
    S-->>G: 新しいアクセストークン、同じリフレッシュトークン、期限を now + 30 日に更新
```

エンドポイント：

| パス | 用途 |
| --- | --- |
| `/.well-known/oauth-protected-resource` と `.../mcp` | 保護リソースのメタデータ（RFC 9728）。 |
| `/.well-known/oauth-authorization-server` | 認可サーバーのメタデータ（RFC 8414）。 |
| `/oauth/authorize` | 同意画面（GET）とパスワード照合（POST）。 |
| `/oauth/token` | `authorization_code` と `refresh_token` グラント。`resource` を送る場合は `<base>/mcp` と一致する必要がある（RFC 8707）。 |
| `/oauth/revoke` | トークン失効（RFC 7009）。アクセスとリフレッシュを組で失効させる。 |
| `/mcp` | HTTP POST による MCP JSON-RPC。Bearer トークン必須（GET / DELETE は 405）。 |

サーバーが強制する規則：

- **事前登録済みのコンフィデンシャルクライアント 1 件のみ**（動的登録なし）。シークレットは SHA-256 でのみ保持し、
  `client_secret_basic` または `client_secret_post` で認証します。
- **PKCE は S256 のみ。** `plain` やチャレンジの省略は拒否します。
- **redirect_uri** は登録値との完全一致のみ。登録できるのは Google 公式のホスト
  （`oauth-redirect[-sandbox|-test].googleusercontent.com`）上の、パス `/r/<id>` または `/a/<id>` の URI だけです。
- **スコープ:** 単一スコープ `mcp:bridge`。古いスコープで保存されたリフレッシュトークンは復元しません。
- **運用者認証:** scrypt ハッシュ。15 分以内に 5 回失敗するとサインインをロックします。
- **トークンの保存:** 認可コードとアクセストークンは SHA-256 ハッシュとしてメモリ上にのみ保持し、プロセス終了で
  消えます。リフレッシュトークンは**非回転**（Google の Persistent Linking の要件）で、**期限は使うたびに 30 日へ
  延長**されます。その SHA-256 ハッシュ（平文は保存しない）とクライアント ID・リソース・スコープ・期限を
  `.private\refresh-tokens.json` に原子的に書き込み（最大 20 件）、起動時にクライアント ID とリソースが一致すれば
  復元します。
- **リクエストの検査:** `Host` は公開ホストまたは `127.0.0.1/localhost:<port>` のみ。`Origin` がある場合は公開
  ベース URL と一致する必要があります。本文は JSON のみで、上限は 64 KB（Flask `MAX_CONTENT_LENGTH`、Waitress 側は 1 MB）です。アクセスログにはメソッド・パス・
  ステータス・固定の理由タグだけを記録します。

MCP：プロトコルバージョン `2025-11-25`、`2025-06-18`、`2025-03-26` に対応。ステートレス（セッションヘッダなし、
SSE なし）で、バッチリクエストは拒否します。ツールの結果は `content[0].text` に JSON テキストで入り、失敗時は
`isError` が設定されます。

## 3. サーバーのモード

| 設定 | モード | ツール |
| --- | --- | --- |
| （なし） | 読み取りのみ | `read_sample` |
| `MCP_JOBS_ENABLED=1` のみ | ダミープロジェクトのジョブ（検証用） | `read_sample`、`job_submit`、`job_get`、`job_cancel`、`job_list`。すべてのジョブに `job_admin.py approve` が必要 |
| `MCP_WORKSPACE_ROOT=<folder>` | **直接編集モード**（通常の利用） | 全 13 ツール：`read_sample`、`job_submit`、`job_get`、`job_cancel`、`job_list`、`job_wait`、`job_revert`、`workspace_list`、`workspace_read`、`workspace_search`、`action_list`、`action_run`、`model_list` |

`MCP_GPT_ENABLED=1` と `MCP_AGY_ENABLED=1` のどちらか（または両方）で `engine` 引数が加わります（候補は有効なエンジン
だけで、`claude`・`gpt`・`agy` の順）。直接編集モードでは、Claude Code CLI のジョブ（`engine="claude"`）とアクションの
ジョブは自動で開始します。Codex CLI のジョブ（`engine="gpt"`）は `MCP_GPT_AUTO_START=1`、Antigravity CLI のジョブ
（`engine="agy"`）は `MCP_AGY_AUTO_START=1` のときだけ自動で開始し、それ以外は最大 30 分間 `job_admin.py approve` を
待ちます。

## 4. ジョブ

### 4.1 種類と並行枠

| 種類（`mode`） | 作成元 | 同時実行の上限 | ファイルを書き込むか |
| --- | --- | --- | --- |
| `edit` | `job_submit`（既定） | **1**（待機中 + 実行中） | はい。作業フォルダへ直接 |
| `research` | `job_submit(mode="research")` | **2**。編集ジョブと並行可 | いいえ（スナップショット・diff なし） |
| `action` | `action_run` | **1** | `outputs\` 配下の出力ファイルのみ（と、登録コマンド自体が行うこと） |
| 予約（種類を問わない） | 未完了のジョブを指す `continue_from` / `after` | 全体で **5**。待っている間は上記の枠を使わない | — |

枠が埋まっている場合は、実行中のジョブ ID を添えて `error: "busy"` を返します。

### 4.2 状態遷移

```mermaid
stateDiagram-v2
    [*] --> pending: job_submit / action_run
    pending --> pending: 予約中（親ジョブを wait_for）
    pending --> running: 枠が空く（自動開始）\nまたは承認（自動開始なしの GPT）
    pending --> failed: parent_failed / handoff_unavailable
    pending --> expired: approval_timeout（30 分）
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

終端状態は `succeeded`、`failed`、`cancelled`、`expired`、`rejected` です。主な `reason` コード：

| 分類 | コード |
| --- | --- |
| ゲートウェイによる停止 | `cancelled`、`timeout`、`output_limit`（stdout + stderr で 2 MB）、`gateway_shutdown`、`gateway_restarted`、`gpt_usage_limit` |
| ワーカーの結果 | `cli_failed`、`cli_output_invalid`、`cli_reported_error`、`resume_failed`、`launch_failed`、`cli_changed` |
| 予約 | `parent_failed`、`handoff_unavailable`、`approval_timeout` |
| 実行後の安全チェック | `base_modified`、`files_written_outside_work`、`excluded_paths_modified`、`unsafe_work_tree`、`report_unavailable`、`diff_unavailable` |
| 作業フォルダ | `workspace_unavailable`、`workspace_unsafe`、`workspace_too_large`、`workspace_error` |
| アクション | `action_invalid`、`action_mismatch`、`input_mismatch`、`input_unavailable`、`action_invalid_input`、`output_unavailable` |

警告（ジョブの状態は変えず、ある場合だけ `job_get` に `warnings` を出す）：`model_mismatch` — Claude Code CLI が
報告したモデル（`modelUsage`）に指定のモデルが無い。一致とみなすのは、指定の ID そのものか、その後ろに `-YYYYMMDD` の日付や
`[1m]` のような `[変種]` が付いたものだけです（大文字小文字は区別しない）。

起動時に見つかった未完了のジョブは `failed` / `gateway_restarted` になり、自動で再開されることはありません。
`.jobs\` には新しい順に 50 件のジョブフォルダを保持し、それより古い終了済みのものは自動で削除します。

### 4.3 編集ジョブの流れ（直接編集モード）

1. 作業フォルダのスナップショットを `.jobs\<id>\base` に取ります（比較専用。除外対象の名前と `outputs\` は対象外。
   上限は 5,000 ファイル / 100 MB。リンクやジャンクションはたどりません）。あわせて除外対象の名前（`.git`、`.claude`、
   `.codex`、`.gemini`、`.antigravity`、`.venv`、`venv`、`node_modules`、`.env*`、鍵ファイルなど）の指紋を取ります。使うのは相対名・種類・
   サイズ・更新時刻だけで、ファイルの中身は読みません。指紋はメモリ上にだけ持ちます。上限は 500,000 エントリで、
   超えると開始前に `workspace_too_large` で失敗します。
2. 作業フォルダを `cwd` としてワーカーを起動し、固定の前置き文の後に指示文を **stdin** で渡します。
3. 監視：ジョブごとの制限時間（`timeout_min`、既定 20 分、最大 60 分）、出力上限、取り消し。
4. 再走査して unified diff（上限 256 KB）と変更ファイル一覧を作り、安全チェックを行ってレポートを保存します。
   除外対象の名前の下で追加・変更・削除があれば `excluded_paths_modified` で失敗にします（`job_get` に出るのは
   理由コードだけ。サーバーのログには該当する除外エントリの相対パスだけを出し、中身は出しません）。実行前に
   無かったリンクやジャンクションが増えていれば `unsafe_work_tree` で失敗にします。どちらの場合も diff は作ります。
   diff を作れた場合は、追加・変更・削除された**すべての**パスの実行後の SHA-256（削除は `null`。`changes` の 500 件の
   上限で切る前の全件）を、`job_revert`（4.8）用に `post_hashes` として `job.json` に保存します。
5. **自動ロールバックなし**：最終状態にかかわらず、変更は作業フォルダに残ります。終了した編集ジョブは、求められた
   ときだけ `job_revert`（4.8）で戻せます。

### 4.4 `job_submit` の引数

| 引数 | 値 | 既定値 |
| --- | --- | --- |
| `instruction` | 1〜8000 文字。タブ・改行以外の制御文字は不可 | 必須 |
| `mode` | `edit` / `research` | `edit`。`continue_from` 指定時は親ジョブの mode |
| `engine` | `claude` / `gpt`（`MCP_GPT_ENABLED=1` のときのみ）/ `agy`（`MCP_AGY_ENABLED=1` のときのみ） | `continue_from` 指定時は親のエンジン。GPT 有効時の `research` は `gpt`。それ以外は `claude` |
| `model` | `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`。モデル ID または短縮名（モデル表で解決。4.7） | 4.7 を参照。同じエンジンでの継続は親の値を引き継ぐ |
| `effort` | `low` / `medium` / `high` / `xhigh` / `max` | 4.7 を参照。同じエンジンでの継続は親の値を引き継ぐ |
| `continue_from` | 32 桁の 16 進ジョブ ID | — |
| `timeout_min` | 1〜60 | 20（引き継がない） |
| `wait_sec` | 整数 0〜45（直接編集モードのみ。`action_run` にもある） | 0 |
| `label` | 会話・案件のタグ（直接編集モードのみ。`action_run` にもある）。前後の空白を除いたうえで、Python の `\w[\w .-]{0,39}` に合う 1〜40 文字（Unicode の文字〈日本語可〉・数字・`_`・空白・`-`・`.`）。それ以外の記号や制御文字は `INVALID_PARAMS`。JSON Schema は `minLength` / `maxLength` のみ（ECMAScript の `\w` は日本語を拒むため pattern は付けない） | `continue_from`（または `after`）指定時は親の label。それ以外はなし（`null`） |

**`label`** は `job.json` に保存し、`job_submit` / `action_run` の応答、`job_get`、`job_list`、`busy` エラーの
`active_jobs` に含めます（未設定時は `null`）。検索用のタグにすぎず、認可や分離の境界ではありません（どの label の
ジョブも同じように見え、操作できます）。

**`wait_sec`** は、ジョブを登録した後、マネージャーのロックの外で、同じ呼び出しの中でそのジョブを待ちます（`job_wait`
と同じ仕組みで、4 件の待機枠も共有）。応答は結果によって次のとおりです。

| 状況 | 応答 |
| --- | --- |
| `wait_sec=0`、または投入が失敗した | 通常の投入の応答（変化なし） |
| 承認待ち（自動開始なしの GPT）、または予約（未完了のジョブへの `continue_from` / `after`） | 投入の応答 + `waited_sec: 0` をすぐに返す |
| 4 件の待機枠がすべて使用中 | `job_id`、`state`、`waited_sec: 0` とメッセージ（エラーではない） |
| 時間内に終端状態になった | `job_get` の要約 + `waited_sec` |
| `wait_sec` 経過後も pending / running | 現在の `state`、`waited_sec`、`job_wait` を使うよう促すメッセージを付けた投入の応答 |

投入時（およびジョブの終了時）にはランナースレッドをすぐに起こすため、空いた枠は次のポーリングを待たずに使われます。

その他のジョブ用ツール：

- `job_wait(job_ids[1..5] | label, timeout_sec 0..45、既定 30)` は、指定したジョブがすべて終端状態になるか時間切れに
  なった時点で、`done`、`waited_sec`、各ジョブの要約を返します。同時に待機できるのは 4 件までです（`wait_sec` と共有）。
  `job_ids` と `label` はどちらか一方だけが必須です（両方・どちらもなしは `INVALID_PARAMS`）。`label` を指定すると、
  呼び出した時点で pending / running（予約中を含む）の、その label（大文字小文字を区別しない `casefold()` 比較）の
  ジョブを古い順に最大 9 件待ちます。該当がなければすぐに `{"done": true, "waited_sec": 0, "jobs": []}` を返します。
- `job_get(job_id, detail="summary"|"full")`。**要約（既定）:** state、engine、mode、model、effort、label、継続情報、
  `scheduled_after`、`resumable`、4,000 文字に切り詰めたレポート、最大 100 件の変更ファイル、`diff_available`、
  `skipped_count`、`hint`。実行中の GPT ジョブは `progress`（イベント数、実行コマンド数、最新メッセージ）も返します。
  **全文:** レポート全体（32,000 文字）、全変更ファイル、diff（64,000 文字）、スキップ一覧。
- `job_list(state="all"|"active", limit 1..50、既定 20, label?)` は、ジョブ（新しい順）と枠の使用状況を返します。
  `label`（直接編集モード）を指定すると、その label（大文字小文字を区別しない）のジョブだけに絞ってから `limit` を
  適用し、`total` も絞り込み後の件数になります。`slots` は絞り込みに関係なく全体の使用状況です。
- `job_cancel(job_id)` は、待機中・予約中のジョブを取り消すか、実行中のジョブのプロセスツリー全体を終了させます。
- `job_revert(job_id, dry_run=false)` は、終了した編集ジョブを手動で戻します（4.8）。
- `model_list()`（引数なし）は、有効なエンジンごとに mode 別の既定の model / effort と、モデル ID と短縮名の一覧を
  返します（4.7）。

### 4.5 継続：resume・handoff・予約

`continue_from=<job_id>`：

| 親ジョブ | 同じエンジンでセッションが記録されている | 別エンジン / セッションなし / 親がアクション |
| --- | --- | --- |
| 終了済み | ネイティブのセッションを **resume**（`claude --resume <uuid>` / `codex exec resume <thread_id>`） | **handoff**：新しいセッションの stdin の冒頭に固定の前置き文、続けて親の指示（4,000 文字まで）・レポート（12,000 文字まで）・変更ファイル（100 件まで）、最後に新しい指示を渡す |
| 未完了 | **予約**：`wait_for` 付きで `pending` のまま待ち、親が成功したら上記の方法を選ぶ。それ以外で終わった場合は `failed` / `parent_failed`（後続の予約にも伝わる） | 同左 |

- resume に失敗したジョブは `resume_failed` で終わり、黙って新しいセッションに切り替えることはしません。そのジョブを
  さらに継続する場合は handoff になります。
- 同じセッションを 2 つのジョブが同時に使うことはありません（`session_in_use`）。
- `action_run(after=<job_id>)` も同じ予約の仕組みを使います。編集・調査ジョブはアクションのジョブを
  `continue_from` に指定して、その出力を扱えます（常に handoff。既定のエンジンは `claude`、mode は `edit`）。
- `continue_from` / `after` で投入したジョブは、`label` を省略すると親ジョブの `label` を引き継ぎます（一連の
  ジョブが同じタグを保つ）。明示した `label` があればそちらを優先します。

### 4.6 ワーカー：起動引数と既定のモデル

**Claude Code CLI**（`engine="claude"`。常にこの形）：

```text
claude --print --restricted --safe-mode --strict-mcp-config
       --tools <Read,Edit,Write | Read>
       --permission-mode acceptEdits --permission-prompts none
       --model <model> --effort <effort> --output-format json
       [--session-id <uuid> | --resume <uuid>]
```

`edit` は `--tools Read,Edit,Write`、`research` は `--tools Read`。シェルなし、MCP サーバーなし、フォールバック
モデルなしです。

**Codex CLI**（`engine="gpt"`）：

```text
codex exec [resume] --ignore-user-config --ignore-rules --skip-git-repo-check --json
      -c approval_policy="never" -c windows.sandbox="elevated"
      --model <model> -c model_reasoning_effort="<effort>"
      edit:     -c sandbox_mode="workspace-write" -c sandbox_workspace_write.network_access=false
      research: -c sandbox_mode="read-only" -c web_search="live"
      [<thread_id>] -
```

**Antigravity CLI**（`engine="agy"`、`MCP_AGY_ENABLED=1` / `-EnableAgy`）：

```text
agy --print --input-format text --output-format json --disable-slash-commands
    edit:     --mode accept-edits --sandbox
    research: --mode plan
    --model <model> --effort <effort>
    [--conversation <conversation_id>]
```

指示文は stdin で渡します。結果の 1 個の JSON（`conversation_id`、`status`、`response`、`error`、`duration_seconds`、
`num_turns`、`usage`）からレポートを作ります。`response` がレポート本文、`conversation_id`（UUID 形式のみ）をセッション
として記録し、同じエンジンでの `continue_from` で `--conversation` に渡します。`status == "SUCCESS"` かつ終了コード 0 の
ときだけ成功で、それ以外は `error` をレポートに添えて失敗にします（`cli_reported_error` / `cli_failed`）。モデル名は
報告されないので `model_mismatch` の照合はしません。

組み込みの既定値（`models.json` で変更可。4.7）：

| エンジン / mode | モデル | effort |
| --- | --- | --- |
| claude / edit | `claude-opus-5-5` | `xhigh` |
| claude / research | `claude-fable-5-2` | `high` |
| gpt / edit | `gpt-6.1-sol` | `high` |
| gpt / research | `gpt-6-luna` | `xhigh` |
| agy / edit | `gemini-4-neon` | `high` |
| agy / research | `gemini-4-neon` | `high` |

全エンジン共通の起動の詳細：

- **実行ファイルの探索順:** `MCP_CLAUDE_PATH` / `MCP_CODEX_PATH` / `MCP_AGY_PATH`（絶対パス）→ 既定のインストール先
  （`%APPDATA%\npm\node_modules\@anthropic-ai\claude-code\bin\claude.exe`、Codex CLI はスタンドアロン版の
  `%CODEX_HOME%`/`%USERPROFILE%\.codex\packages\standalone\releases\<動作確認済みの版>\bin\codex.exe`。agy には無し）
  → `PATH`（`.cmd` シムより `.exe` を優先）。
- **バージョン確認:** 起動時に `--version` を実行します。動作確認済みの版（`jobs.py` の `CLAUDE_EXPECTED_VERSION`、
  `CODEX_EXPECTED_VERSION`、`AGY_EXPECTED_VERSION`）と違っても**警告**を出すだけで、サーバーが起動を拒否するのは `--version` 自体が失敗した
  ときだけです。実行ファイルの SHA-256 を起動時に記録し、ワーカー起動のたびに照合します（`cli_changed`）。
- **プロセス:** 一時停止状態で作成し、`KILL_ON_JOB_CLOSE` 付きの Windows Job Object に入れてから再開します。シェルは
  使わず、コンソールウィンドウも出しません。取り消し・時間切れ・サーバー終了でプロセスツリーごと終了させます。
- **環境変数:** 許可リストのみ（システムのパス、プロファイルのフォルダ、`CLAUDE_CONFIG_DIR`、`CODEX_HOME` など）に
  `DISABLE_AUTOUPDATER=1` を加えます。`MCP_*` や秘密らしい名前（`API_KEY`、`TOKEN`、`SECRET`、`PASSWORD`、
  `CREDENTIAL`）は除去します。
- `model` / `effort` / セッション ID は検証したうえで、argv の固定されたオプション値の位置にだけ入れます。

### 4.7 モデル表（`models.json`）と `model_list`

ブリッジのフォルダの `models.json`（`models.example.json` をコピーして作成。git 管理外。MCP からは書き換えできない）は
`job_submit` / `model_list` のたびに読み直します（再起動不要）。無ければ組み込み表を使います（`claude`：
`claude-opus-5-5` `opus`、`claude-fable-5-2` `fable`、`claude-sonnet-5-5` `sonnet`。`gpt`：`gpt-6.1-sol` `sol`、
`gpt-6-luna` `luna`。`agy`：`gemini-4-neon` `neon`、`gemini-3.5-pro` `pro`。既定値は 4.6）。読めない・形式が正しくない場合は警告をログに出し、組み込み表を使います。

```json
{"version": 1, "engines": {"claude": {"models": {"<モデル ID>": ["<短縮名>", ...]},
                                      "defaults": {"edit": ["<ID または短縮名>", "<effort>"], "research": [...]}},
                           "gpt": {...}}}
```

書かなかったエンジン・`models`・`defaults` の項目は組み込み表の値のままです。ID と短縮名は `model` と同じ形式で、
エンジンごとに 50 モデル、1 モデルにつき短縮名 10 個まで、エンジン内で重複不可（大文字小文字は区別しない）。

`job_submit(model=...)` は大文字小文字を区別せずに解決します：ジョブのエンジンの ID・短縮名 → その正確な ID
（`job.json` に保存し、`job_get` に表示）。もう一方のエンジンの ID・短縮名 → `error: "model_wrong_engine"`（ジョブは
作らない）。それ以外で形式に合うもの → そのまま通す（新しいモデルにすぐ対応できる）。

### 4.8 手動ロールバック：`job_revert`

`job_revert(job_id, dry_run=false)`（直接編集モードのみ。`job_id` は必須、`dry_run` は boolean。それ以外の引数、特に
`force` はありません）は、終了した編集ジョブ 1 件のファイルを実行前のスナップショットの状態に戻します。

**対象:** 直接編集モードの `edit` ジョブ（エンジンは問わない）で、終端状態（`succeeded`、`failed`、`cancelled` など）、
`base_manifest` と `post_hashes` があり、`reverted_at` が無いもの。それ以外は `error: "not_revertable"` と `reason`：
`not_an_edit_job`（調査・アクション）、`not_finished`、`already_reverted`、`no_snapshot`（開始していない）、
`no_post_hashes`（ワーカーが動かなかった、実行後の走査に失敗した、`job_revert` より前のジョブ）、`base_modified`
（`.jobs\<id>\base` を走査し直した結果が `base_manifest` と違う）。不明な ID は `not_found`。

**排他:** `edit` または `action` のジョブが pending / running（予約中を含む）の間は `error: "busy"`。revert（dry run
を含む）の実行中はマネージャーが内部の印を立て、新しい `edit` / `action` の投入と別の revert を `busy` にし（調査
ジョブは受け付ける）、そのジョブのフォルダを保存数の自動削除から外します。ファイル I/O の間はマネージャーのロックを
持ちません。

**3 者比較:** `post_hashes` の各パスについて、現在のファイル（名前は 1 階層ずつ大文字小文字まで一致するものだけ）、
ジョブの結果（`post_hashes`）、スナップショット（`base_manifest`）を比べます。

| 現在の状態 | 処理 |
| --- | --- |
| ジョブの結果と同じ | 戻す：ジョブが追加したファイルは削除、変更・削除されたファイルは `base` から復元 |
| スナップショットと同じ | 何もしない（`unchanged`。例：手で戻し済み） |
| それ以外（後から変わった、リンク・ジャンクション、フォルダ、ハードリンク、読めない、不正・除外対象のパス） | **衝突** |

- **衝突が 1 件でもあれば何も書きません**：`error: "conflict"` に `conflicts`（`path` と `reason`：
  `changed_after_job`、`link`、`not_a_file`、`unreadable`、`unsafe_path`。100 件まで）と `later_jobs`（同じパスを
  `post_hashes` に含む、後から作られた未 revert の編集ジョブ。新しい順に 10 件まで。この順に先に戻す）を付けます。
- **`dry_run=true`** は `would_restore`、`would_delete`、`unchanged`、`conflicts`（それぞれ 100 件まで）、`counts`、
  `revertable`、衝突があれば `later_jobs` を返し、何も書きません。
- **書き込み:** 先に追加されたファイルを削除し、次にそれ以外を復元します。各パスは作業フォルダ内で 1 階層ずつ解決し
  （リンク・ジャンクションと除外対象の名前は拒否。無いフォルダは作る）、書き込む直前にもう一度状態を確かめます。復元は
  スナップショットのファイルを同じフォルダの一時ファイルに写して SHA-256 を `base_manifest` と照合し、`os.replace` で
  原子的に置き換えます。最初の失敗で `error: "partial"`（`failed_path`、`failed_reason`：`changed_during_revert`、
  `write_failed`、`base_modified`、`unsafe_path`。`restored`、`deleted`、`remaining`）を返して止まり、もう一度呼ぶと
  残りだけを進めます（戻し済みのファイルは `unchanged` になる）。
- **成功** — すべてのパスが成功したときだけ `job.json` に `reverted_at` を記録し（`job_get` と `job_list` に表示）、
  `{"job_id", "reverted": true, "restored": [...], "deleted": [...], "unchanged": [...], "counts", "message"}` を返します
  （一覧はそれぞれ 100 件まで）。revert できるのは 1 ジョブにつき 1 回です。
- 触れないもの：除外対象の名前（`.git`、`.env*`、`node_modules`、鍵ファイルなど）、`outputs\`、フォルダそのもの
  （ジョブが作った空のフォルダは残る）。ファイルの属性や更新時刻は戻しません。

## 5. 作業フォルダ用ツールと除外規則

ルートは運用者が決めます（`-WorkspaceRoot`）。既存・絶対パス・ローカル（ネットワークでない）ドライブ上・ドライブの
ルートではない・`.`/`..` を含まない・どの階層にもリンクやジャンクションがない・ブリッジのフォルダと重ならない、
という条件を満たす必要があります。MCP クライアントが渡せるのは相対パスだけで、1 階層ずつ実在するエントリ名と照合
します。

一覧・読み取り・検索・スナップショット・diff から除外するもの：ディレクトリ `.git .hg .svn .venv venv node_modules
__pycache__ .private .jobs .claude .codex .gemini .antigravity .ssh .aws`、ファイル `.npmrc .pypirc .netrc .git-credentials`、拡張子
`.pem .key .pfx .p12 .dpapi`、`.env.example`・`.env.sample`・`.env.template` 以外の `.env*`。リンクとジャンクション
は一覧には出ますが、たどりません。上限：一覧 1,000 件、読み取り 1 MB / 64,000 文字、検索 3,000 ファイル / 30 MB /
5 秒 / 200 件。応答にルートの絶対パスは含めません。

## 6. `actions.json`

`action_admin.py`（または手編集）で管理します。MCP からは**書き換えできず**、`action_list` / `action_run` のたびに
読み直します（再起動不要）。不正な定義はその 1 件だけを飛ばします。

```json
{"version": 1, "actions": {"<name>": { "type": "cli" | "http" | "mcp", ... }}}
```

共通フィールド：

| フィールド | 規則 |
| --- | --- |
| 名前（キー） | `^[a-z][a-z0-9_]{0,31}$`、Windows のデバイス名は不可。最大 100 件、ファイルは 1 MB まで |
| `description` | 必須、500 文字まで（Gemini に表示される） |
| `input` | `required` / `optional` / `none`。既定は `{text}`/`{input}`/stdin を使うなら `required`、使わないなら `none` |
| `output_ext` | `""` または `.ext`（小文字、1〜8 文字）。`{output}`（または HTTP / MCP の `response: "file"`。こちらは逆に `output_ext` が必須）が必要 |
| `timeout_sec` | 10〜3600、既定 600 |

`type: "cli"`：`argv`（リスト。先頭がプログラム、64 項目まで。`argv[0]` は絶対パス必須で、相対パスや裸のコマンド名は
拒否。プレースホルダも不可）、`cwd`（絶対パス、
または `{workspace}` を含む。既定は作業フォルダ）、`stdin`（真偽値。`text` を UTF-8 で標準入力へ渡す）、`env`
（`MCP_*` は不可）、`allow_leading_dash`（真偽値。既定 `false`）。シェルを使わずに起動します。`.bat`/`.cmd` では、
置換後の値に `" % ! ^ & | < >` や改行が含まれる場合は実行を拒否します。`argv` の要素で、それ自体は `-` や `/` で
始まらないのに置換後にそう始まるもの（例：`"{text}"` に `--pre=x.bat`。先頭の空白は無視し、PowerShell が `-` と同じに
扱う U+2013〜U+2015 のダッシュも `-` とみなす）は、`allow_leading_dash` が `true` でない限り拒否します（`action_run` の時点で
`invalid_input`、ジョブ開始時にも再確認）。運用者が自分でオプションの形に書いた要素（例：`--pattern={text}`）は
対象外です。子プロセス（CLI、および後述の `run-http` / `run-mcp` の子プロセス）は、サーバーの環境変数から `MCP_*`、
`API_KEY`・`SECRET`・`TOKEN`・`PASSWORD`・`CREDENTIAL`・`PRIVATE_KEY`・`AUTH` を含む名前、名前全体が `PAT` か `_PAT` で
終わる名前（大文字小文字は区別しない。`PATH` / `PATHEXT` は残る）を除いたものを継承し、そこに `env` の
項目を書いたとおりに加えます（秘密らしい名前でも `env` で明示したものは渡します）。

`type: "http"`：`method` は `POST`/`GET`/`PUT`。`url` は `http://127.0.0.1` か `http://localhost` のみ（ホスト・
ポート部分にプレースホルダは不可。他ホストへのリダイレクトは拒否）。`headers`、`body`（JSON）**または**
`body_text`、`response` は `file`/`text`。送信は子プロセス（`actions.py run-http`）が行うため、CLI アクションと同様
に監視されます。

`type: "mcp"` — **1 アクション = ローカルの stdio MCP サーバー 1 つの、決まった 1 ツール**：

```json
{"type": "mcp", "description": "...",
 "server": {"argv": ["C:\\path\\to\\server.exe", "--stdio"], "cwd": "C:\\path\\to\\server", "env": {"K": "V"}},
 "tool": "summarize", "arguments": {"text": "{text}", "max_words": 200},
 "response": "text" | "file", "output_ext": ".png", "input": "required", "timeout_sec": 120}
```

- `server.argv`（64 項目まで）、`server.cwd`（絶対パス。既定は作業フォルダ）、`server.env` は**固定**で、
  プレースホルダは使えません。`tool` は `[A-Za-z0-9_.-]{1,128}`。`arguments` は JSON オブジェクトで、置換するのは
  その**文字列値だけ**です（キーや文字列以外の値は書いたまま）。
- `response: "text"`（既定）はツールのテキスト（テキストが無ければ `structuredContent` を JSON にしたもの）と、
  それ以外の要素の短い説明を返します。`response: "file"` は `output_ext` が必須で、最初のバイナリ要素（画像・音声・
  blob リソース。base64 を復号）、無ければテキストを `{output}` に保存します。`isError: true` ならジョブは失敗し、
  ファイルは作りません。
- `build_invocation` は置換後の要求をジョブフォルダの `run.json`
  （`{version, kind: "mcp", server: {argv, cwd, env}, tool, arguments, response, output, timeout_sec}`）に書き出し、
  ほかのアクションと同じく `python -X utf8 actions.py run-mcp <run.json>` を起動します（Job Object・制限時間・
  取り消し）。ランナーには上記の絞り込んだ環境変数を渡し、`server.env` はサーバーにだけ加えます（ランナー自身には
  効かせない）。
- `run-mcp`（標準ライブラリのみ）は**ステートレス**です：サーバーを起動（シェルなし・ウィンドウなし）→ `initialize`
  （プロトコル `2025-06-18`、`capabilities: {}`）→ `notifications/initialized` → `tools/call` を 1 回 → stdin を
  閉じて 3 秒待ち、終わらなければサーバーのプロセスツリーを終了。実行間で何も残りません。メッセージは改行区切りの
  JSON-RPC（1 メッセージ 64 MB まで）で、サーバーの stderr は転送します（256 KB まで）。サーバーからの要求
  （`sampling/*`、`elicitation/*`、`roots/*` など）にはエラー `-32601` を返し、`ping` だけ空の結果を返します。
  JSON-RPC エラー、サーバーの早期終了、時間切れではジョブを失敗にし、理由を stderr に出します。
- 登録は `action_admin.py add-mcp <name> --desc ... --tool <tool> [--arg K=V]... [--args-file PATH] [--cwd DIR]
  [--env K=V]... [--response text|file] [--ext .png] -- <サーバーの exe> <引数...>`。サーバーはインストール済みで
  バージョンを固定したものを使ってください。`npx -y pkg@latest` では、時間とともに別のプログラムをダウンロードして
  実行することになります。

プレースホルダは 1 回だけ置換されます（再展開なし）：`{input}` は `input_path` の絶対パス、`{text}`、`{output}` は
出力先の絶対パス `<workspace>\outputs\<name>\<job_id><ext>`、`{workspace}`。URL 中の値はパーセントエンコードします。
`action_list` が公開するのは名前・種類・説明・受け付ける入力・出力の拡張子・制限時間だけで、argv・URL・cwd・env、
MCP サーバーやツール名は公開しません。`action_run(name, text?, input_path?, after?, wait_sec?, label?)` の
`wait_sec`（0〜45）と `label` は `job_submit` と同じ意味です（4.4。`label` は `after` のジョブから引き継ぐ）。ジョブのレポートには、終了コード、stdout の末尾 4,000 文字と stderr の末尾 2,000 文字、出力ファイル
（相対パスとサイズ）が入ります。例：[actions.example.json](../../actions.example.json)。

## 7. 設定

`start-public.ps1` は `.private\public-config.dpapi` を復号し、次の変数を**このプロセスに限って**設定します。

| 変数 | 意味 |
| --- | --- |
| `MCP_PUBLIC_BASE_URL` | `https://<host>.<tailnet>.ts.net`（パスなし） |
| `MCP_PUBLIC_PORT` | 127.0.0.1 で待ち受けるポート（8766。8765 は `server.py` 用に予約） |
| `MCP_OAUTH_CLIENT_ID` | 事前登録したクライアント ID |
| `MCP_OAUTH_CLIENT_SECRET_SHA256` | 16 進 64 文字 |
| `MCP_OAUTH_REDIRECT_URIS` | 空白またはカンマ区切りの、Google 公式の redirect URI |
| `MCP_OPERATOR_PASSWORD_SCRYPT` | `scrypt:N:r:p:salt:hash` |
| `MCP_JOBS_ENABLED` | `1` でジョブを有効化（次の 2 つを設定すると自動的に有効） |
| `MCP_WORKSPACE_ROOT` | 直接編集モードの作業フォルダ（`-WorkspaceRoot`） |
| `MCP_GPT_ENABLED` | `1` で `engine="gpt"` を許可（`-EnableGpt`） |
| `MCP_GPT_AUTO_START` | `1` で GPT ジョブを承認なしで開始（`-GptAutoStart`。上の 2 つが必要） |
| `MCP_AGY_ENABLED` | `1` で `engine="agy"` を許可（`-EnableAgy`） |
| `MCP_AGY_AUTO_START` | `1` で agy ジョブを承認なしで開始（`-AgyAutoStart`。`MCP_AGY_ENABLED=1` と `MCP_WORKSPACE_ROOT` が必要） |
| `MCP_LOG_FILE` | 標準エラーをこのファイルに追記（`-LogFile`。5 MB で退避） |
| `MCP_CLAUDE_PATH` | 任意。`claude.exe` の絶対パス（自分で設定する） |
| `MCP_CODEX_PATH` | 任意。`codex.exe` の絶対パス（自分で設定する） |
| `MCP_AGY_PATH` | 任意。`agy.exe` の絶対パス（自分で設定する。無ければ `PATH` 上の `agy`） |

値が不正または不足している場合、サーバーは起動を拒否します（fail closed）。エラーメッセージには変数名だけを出し、
値は出しません。`public_server.py --check-config` は、起動もトークン保存ファイルへのアクセスもせずに検証だけを
行います。

## 8. ディスク上のファイル

| パス | 内容 | git 管理 |
| --- | --- | --- |
| `.private\public-config.dpapi` | DPAPI で暗号化した設定（ハッシュ、URL） | しない |
| `.private\refresh-tokens.json` | リフレッシュトークンの SHA-256 ハッシュと期限 | しない |
| `.jobs\<id>\` | `job.json`、指示文、レポート、diff、`base\` スナップショット | しない |
| `logs\public-server.log` | サーバーのログ | しない |
| `actions.json` | 登録済みアクション | しない |
| `.action-test\` | `action_admin.py test` の出力 | しない |
| `<workspace>\outputs\<name>\` | アクションの出力 | （作業フォルダ側） |

## 9. テスト

```powershell
.\.venv\Scripts\python.exe -X utf8 public_selftest.py     # OAuth、メタデータ、MCP、トークン永続化（インプロセス）
.\.venv\Scripts\python.exe -X utf8 workspace_selftest.py  # ルート検査、除外規則、直接編集ジョブ
.\.venv\Scripts\python.exe -X utf8 jobs_selftest.py       # 偽の Claude Code CLI によるジョブ機構（wait_sec・label・job_revert を含む）
.\.venv\Scripts\python.exe -X utf8 gpt_selftest.py        # 偽の Codex CLI による GPT ワーカー
.\.venv\Scripts\python.exe -X utf8 actions_selftest.py    # actions.json、action_admin、action_run、run-mcp（偽の MCP サーバー）
```

セルフテストは一時フォルダと偽の CLI を使い、本番と同じ `SubprocessLauncher`（Job Object、一時停止起動、stdin、
出力上限）経由で動かします。実際の CLI の起動、実際の秘密情報の読み取り、実際の作業フォルダへのアクセスは行いません。
`smoke_test.py [port]` はローカル専用の `server.py` を確認します。エンドツーエンドで確認するには、
`start-public.ps1 -CheckConfig` を実行してからサーバーを起動し、Gemini から `read_sample` を呼び出してください。
