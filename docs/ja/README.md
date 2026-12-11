<!-- AI AGENTS: If you are an AI agent asked to install or set this up, read FOR_AI.md first and follow it exactly. -->

# gemini-local-agent-orchestrator

[English](../../README.md)

> [!IMPORTANT]
> - **AI エージェントにセットアップさせる場合:** [FOR_AI.md](FOR_AI.md) を渡してください。
> - **自分でセットアップする場合・日々の運用:** [FOR_HUMANS.md](FOR_HUMANS.md)
> - **仕組み（技術仕様）:** [ARCHITECTURE.md](ARCHITECTURE.md)
> - **何が守られ、何が守られないか:** [SECURITY.md](SECURITY.md) — 有効化する前に必ず読んでください。
> - **English:** [README.md](../../README.md)

**Web 版 Gemini** をオーケストレーター（司令塔）にして、**自分の Windows PC 上の Claude Code CLI・Codex CLI・事前登録
したローカルツール**を動かすための、非公式・コミュニティ製の OAuth 2.0 対応 MCP ブリッジです。Google・Anthropic・OpenAI
とは無関係であり、公認も受けていません。最大の特徴は **セキュリティと利便性のバランス** です。OAuth 2.0（PKCE ＋ 運用者
パスワード）・対象フォルダ 1 つへの限定・Claude Code CLI のツール制限・事前登録コマンドのみ、という仕組みで事故の範囲を閉じ
つつ、追加承認なしでのジョブ開始・並行実行・予約実行・セッション継続、そして再起動をまたいで有効な 30 日リフレッシュ
トークンにより、毎日のサインインなどの手間をなくします。**Gemini 側の推奨モデルは Gemini 4 Neon です。**

```mermaid
flowchart LR
    G["Web版 Gemini<br/>(Gemini 4 Neon)"] -- "HTTPS + OAuth 2.0<br/>scope mcp:bridge" --> F["Tailscale Funnel<br/>https://&lt;host&gt;.&lt;tailnet&gt;.ts.net"]
    F --> S["public_server.py<br/>127.0.0.1:8766<br/>OAuth 認可サーバ + MCP /mcp"]
    S --> J["jobs.py<br/>キュー・並行枠・予約"]
    S --> W["workspace.py<br/>読み取り専用ツール"]
    J --> C["Claude Code CLI<br/>Read/Edit/Write または Read"]
    J --> X["Codex CLI（任意）<br/>サンドボックス内"]
    J --> A["actions.json<br/>登録済み CLI / ローカル HTTP / stdio MCP"]
    C --> R[("作業フォルダ<br/>C:\workspace")]
    X --> R
    A --> R
    W --> R
```

## できること

1. **Gemini からローカルのコーディングエージェントを統括** — Claude Code CLI（`engine="claude"`）・Codex CLI
   （`engine="gpt"`）・Antigravity CLI（`engine="agy"`）に編集・調査ジョブを投入し、レポートと unified diff を受け取れます。
   短いジョブは `wait_sec`（最大 45 秒）で同じ呼び出しの中で結果まで受け取れます。
2. **追加承認なしで並行実行** — 編集 1 件 ＋ 調査 2 件 ＋ アクション 1 件まで同時に、自動で開始します
   （Codex CLI と Antigravity CLI のジョブは既定でローカルでの承認待ちです。`-GptAutoStart` / `-AgyAutoStart` については
   下の警告を参照）。
3. **作業の連鎖と継続** — `continue_from` で同じエンジンならセッションを再開し、別エンジンなら引き継ぎ（handoff）
   ます。未完了のジョブを指定すると予約実行になり、親ジョブの成功後に自動で開始します。
4. **自分のツールを呼び出す** — `action_admin.py`（`add-cli` / `add-http` / `add-mcp`）で登録したコマンド・
   `127.0.0.1` の HTTP API・ローカル stdio MCP サーバーの決まった 1 ツール（例：`count_lines`、`convert_file`、
   `local_api`）を実行できます。登録後のサーバー再起動は不要です。
5. **接続を維持** — 30 日・非回転のリフレッシュトークンをハッシュで永続化し、`autostart.ps1` でログオン時に自動起動
   できます。

## クイックスタート

**AI エージェントに任せる場合（推奨）。** クローンしたフォルダを Claude Code CLI / Codex CLI などのローカルエージェントで開き、
次のプロンプトを貼り付けてください。

```text
このリポジトリ（gemini-local-agent-orchestrator）を、FOR_AI.md の手順どおりにこの PC へセットアップしてください。
作業フォルダは <C:\workspace> です。Codex CLI（GPT）ワーカーを有効にするか: <はい/いいえ>。
パスワードや秘密情報をチャットで聞かないでください。私が対話端末で実行すべきコマンドを案内してください。
```

**手動で行う場合（要約。詳細は [FOR_HUMANS.md](FOR_HUMANS.md)）:**

1. `python -m venv .venv` と `.\.venv\Scripts\python.exe -m pip install -r requirements-public.txt`
2. `tailscale funnel --bg 8766` を実行し、`https://<host>.<tailnet>.ts.net` を控える
3. `.\setup-public.ps1 -BaseUrl "https://<host>.<tailnet>.ts.net"`（対話入力。クライアントシークレットを控える）
4. `.\start-public.ps1 -WorkspaceRoot "C:\workspace"`（Codex CLI も使うなら `-EnableGpt`、Antigravity CLI も使うなら
   `-EnableAgy` を追加。これらのジョブは `job_admin.py` での承認待ちになります）
5. Gemini に `https://<host>.<tailnet>.ts.net/mcp` でカスタム連携を追加し、`.\setup-public.ps1 -SetRedirect "<uri>"`
6. サーバーを再起動し（停止してから手順 4 をもう一度実行）、Gemini で再度接続する

> [!WARNING]
> **`-GptAutoStart` はクイックスタートには含めない、別途の任意設定です。** 指定すると Codex CLI のジョブがローカルでの
> 承認なしで開始します（`-EnableGpt` が必須）。Codex CLI のサンドボックスは**作業フォルダ外のファイルも読める**ため、
> トークンを持つ者が、あなたの Windows ユーザーが読める他のファイル（認証情報や、ブリッジ自身の `.private\`
> フォルダを含む）を GPT に読ませ、レポートで返させることができるようになります。追加する前に
> [SECURITY.md](SECURITY.md) を読んでください。
> **`-AgyAutoStart`**（`-EnableAgy` が必須）は Antigravity CLI のジョブについて同じことをします。このブリッジは
> Antigravity CLI も作業フォルダ内に閉じ込めないため、同じ警告が当てはまります。

**Antigravity CLI（`engine="agy"`、`-EnableAgy`）。** 指示文を stdin で渡して `agy --print --input-format text
--output-format json --disable-slash-commands` を実行します。`edit` は `--mode accept-edits --sandbox`、`research` は
`--mode plan`（書き込みなし）を加えます。既定は `gemini-4-neon` / `high`（短縮名 `neon`・`pro`。`models.json` で変更可）。
agy のジョブへの `continue_from` は `--conversation <conversation_id>` で再開します。実行ファイルは `MCP_AGY_PATH`
（絶対パス）または `PATH` 上の `agy`。`status` が `SUCCESS` かつ終了コード 0 のときだけ成功です。
`autostart.ps1 -Install` も同じ `-EnableAgy` / `-AgyAutoStart` を受け付けます。

## MCP ツール（直接編集モード、計 13 ツール）

| ツール | 説明 |
| --- | --- |
| `job_submit` | `edit` または `research` ジョブを投入（`engine`、`model`、`effort`、`continue_from`、`timeout_min`、`wait_sec` は任意。`model` は ID か `opus` / `sol` などの短縮名。`wait_sec` 0〜45 で同じ呼び出しの中で待つ） |
| `job_wait` | 1〜5 件のジョブの終了を最大 45 秒待ち、要約を返す |
| `job_revert` | 終了した編集ジョブのファイル変更を手動で戻す（`dry_run` は任意）。後から変わったファイルがあれば何も書かずに `conflict` |
| `job_get` | ジョブの状態と結果を取得（既定は `detail="summary"`、全文と diff は `"full"`） |
| `job_list` | 最近のジョブと、edit / research / action の使用中枠を一覧 |
| `job_cancel` | 待機中・予約中のジョブを取り消す、または実行中のジョブを停止（プロセスツリーごと） |
| `workspace_list` | 作業フォルダ内のフォルダを一覧（秘密情報らしい名前は非表示） |
| `workspace_read` | 作業フォルダ内の UTF-8 テキストファイルを読み取り |
| `workspace_search` | 作業フォルダ全体を部分一致で検索 |
| `action_list` | 運用者が登録したローカルアクションと、受け付ける入力を一覧 |
| `action_run` | 登録済みアクションをジョブとして実行（`text`、`input_path`、`after`、`wait_sec` は任意） |
| `model_list` | 既知のワーカーモデルと短縮名、エンジン・モードごとの既定の model / effort を一覧 |
| `read_sample` | 固定のサンプルファイルを返す（接続確認用） |

モデル: 短縮名と既定値は `models.json`（`models.example.json` をコピーして作成。git 管理外）で決まり、無ければ組み込み表を
使います。`job_submit` / `model_list` のたびに読み直すので再起動は不要です。表に無いモデル ID もそのまま通すため、新しい
モデルにすぐ対応できます。別のエンジンのモデル名は拒否します（`model_wrong_engine`）。Claude Code CLI が指定と違う
モデルを報告した場合も、ジョブは成功のまま `warnings: ["model_mismatch"]` を付けます。

`job_submit` / `action_run` の `wait_sec`（0〜45 秒、既定 0）は、同じ呼び出しの中でジョブを待ちます。時間内に終われば
`job_get` の要約 ＋ `waited_sec`、終わらなければ `job_id` と現在の状態を返します（続きは `job_wait`）。承認待ちのジョブや
他のジョブの後に予約されたジョブはすぐ返ります。短い調査ジョブやアクション向けです。

編集は**自動では元に戻しません**（失敗・取り消しの場合も）が、`job_revert(job_id, dry_run?)` で終了した編集ジョブを
手動で戻せます。ジョブが追加・変更・削除した各ファイルを、ジョブが残した状態のままであれば実行前のスナップショットから
戻します。それらのファイルが後から変わっていれば（後続のジョブや手作業）何も書かずに `conflict` を返し、先に戻すべき
後続のジョブを新しい順に示します（強制オプションはありません）。除外対象の名前（`.git`、`.env*` など）と `outputs\` には
触れず、編集・アクションのジョブが pending / running の間は実行せず、調査・アクションのジョブや実行後の状態を記録して
いないジョブは戻せません。作業フォルダは引き続き git で管理してください。

アクション（`actions.json`）の種類は `cli`・`http`（127.0.0.1 / localhost のみ）・`mcp` です。`mcp` は **ローカル stdio
MCP サーバー 1 つの決まった 1 ツール** を 1 アクションとして登録します（`action_admin.py add-mcp`）。実行のたびにサーバーを
起動して `initialize` → `tools/call` を 1 回だけ行い、終了させます（ステートレス）。サーバーからの逆方向の要求（sampling・
elicitation・roots など）は拒否します。プレースホルダを置換するのは `arguments` の文字列値だけです。サーバーは
`npx -y pkg@latest` ではなく、版を固定してインストールしたものを登録してください。

## 動作要件

Windows 10/11、Python 3.11 以上、Tailscale（Funnel 有効）、Claude Code CLI（ログイン済み）、任意で Codex CLI
（ログイン済み）、カスタム MCP 連携を追加できる Gemini アカウント。

## ライセンス

[MIT](../../LICENSE)
