#!/usr/bin/env python3
"""公開用 (認証必須) モード — Web 版 Gemini などリモート MCP クライアント向け。

ローカル専用モード (server.py) とは別ファイル・別ポート・別設定で、相互に切り替える
オプションはない。/mcp は常に OAuth 2.1 Bearer トークン必須 (無効化手段なし)。

* 認可サーバ: Authlib (Flask 統合)。事前登録クライアント 1 件のみ (動的登録なし)。
  PKCE は S256 のみ。redirect_uri は Google 公式の 3 ホスト + /r/<id> or /a/<id> 形式、
  かつ登録値と完全一致のみ。
* 本人認証: 運用者パスワード (scrypt)。失敗が続くとロックアウト。
* メタデータ: RFC 8414 (authorization server) / RFC 9728 (protected resource)。
* トークン・認可コードはメモリ上にハッシュで保持。アクセストークン・認可コードはプロセス停止で全失効。
  リフレッシュトークンは main() から起動したときだけ SHA-256 ハッシュを .private\\refresh-tokens.json にも
  保存し、再起動後も (client_id と resource が一致し期限内なら) 使える (再起動のたびの再認証を不要にするため)。
* 設定は環境変数のみ (運用者がホスト上で設定)。不足・不正なら起動しない (fail closed)。
* 127.0.0.1 にのみ bind。外部公開 (TLS 終端) は運用者が別途行う。本プログラムは行わない。
* トークン・シークレット・パスワードはログや標準出力に出さない。
* MCP_JOBS_ENABLED=1 のときだけジョブ用ツール (job_submit / job_get / job_cancel / job_list) を追加する
  (jobs.py)。ジョブの実行には運用者のローカル承認 (job_admin.py) が必要。未設定なら従来どおり。
* MCP_WORKSPACE_ROOT を設定すると直接編集モード (ジョブも有効になる): workspace_list / workspace_read /
  workspace_search を追加し、ジョブは PC 側の追加承認なしに自動開始して、その作業フォルダで動く。
  job_submit の mode="edit" (既定) は直接編集、mode="research" はファイルを変更しない相談・調査
  (編集は同時 1 件、調査は編集と並行して同時 2 件まで)。continue_from で終了済みジョブを継続
  (同じエンジンならセッション再開、別エンジンなら引き継ぎ) し、model / effort でモデルと effort を選べる。
  未終了のジョブへの continue_from は予約実行になる。job_wait で終了を待て、job_get は既定で要約を返す。
  変更は自動では戻さないが、job_revert で終了済みの編集ジョブの変更を手動で戻せる (後から変わったファイルがあれば
  何も書かずに conflict。dry_run で予定だけを確認できる)。
  action_list / action_run で、運用者が actions.json に登録した外部ソフト (CLI / ローカル HTTP) を実行できる。
  model_list はモデル表 (models.json。無ければ組み込み表) のモデル ID・短縮名・既定値を返す。
* MCP_GPT_ENABLED=1 (ジョブ有効時のみ) で job_submit に engine を加え、"gpt" なら Codex CLI (GPT) が動く
  (編集は workspace-write サンドボックス、調査は読み取り専用サンドボックス + Web 検索)。
* MCP_AGY_ENABLED=1 (ジョブ有効時のみ) で job_submit の engine に "agy" を加え、Antigravity CLI (Gemini) が動く
  (編集は --mode accept-edits --sandbox、調査は --mode plan で書き込みなし)。実行ファイルは MCP_AGY_PATH (絶対パス)
  → PATH 上の agy。直接編集モードでも agy のジョブは運用者の承認が必要 (MCP_AGY_AUTO_START=1 で承認なし)。
* MCP_LOG_FILE を設定すると、標準エラー (アクセスログ・ジョブのログ) をそのファイルへ UTF-8 で追記する
  (起動時に 5 MB を超えていれば .1 へ退避)。
* MCP_NOTIFY_ENABLED=1 (ジョブ有効時のみ。既定は無効) で、承認待ちになったジョブと、30 秒以上かかって
  succeeded / failed / expired になったジョブを Windows のトースト (notify.ps1) で知らせる (jobs.make_toast_notifier)。
  通知には状態・engine / mode・label・job_id の先頭 8 桁・reason・所要時間だけを入れる (指示文・レポート・パスは入れない)。
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import hmac
import html
import ipaddress
import json
import logging
import os
import re
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Deque, Dict, FrozenSet, List, Mapping, Optional, Tuple
from urllib.parse import urlsplit

try:
    from authlib.integrations.flask_oauth2 import AuthorizationServer
    from authlib.oauth2 import OAuth2Error
    from authlib.oauth2.rfc6749 import AuthorizationCodeMixin, ClientMixin, TokenMixin, grants
    from authlib.oauth2.rfc6749.errors import InvalidRequestError
    from authlib.oauth2.rfc7009 import RevocationEndpoint
    from authlib.oauth2.rfc7636 import CodeChallenge
    from authlib.oauth2.rfc8414 import AuthorizationServerMetadata
    from flask import Flask, Response, g, request
    from waitress import serve
except ImportError as exc:  # pragma: no cover
    sys.exit(f"missing dependency: {exc}. Install with: python -X utf8 -m pip install -r requirements-public.txt")

import actions
import jobs
import server as core  # 固定サンプル read_sample と MCP JSON-RPC 処理はローカル版と同一のものを使う
import workspace

# Authlib は DEBUG レベルで発行トークンをログに出すため、明示的に抑止する。
logging.getLogger("authlib").setLevel(logging.WARNING)

SERVER_NAME = core.SERVER_NAME
BIND_HOST = "127.0.0.1"  # 意図的に固定 (変更用オプションは提供しない)
DEFAULT_PORT = 8766       # ローカル専用モード (8765) とは別ポート
MCP_PATH = core.MCP_PATH

SCOPE = "mcp:bridge"
TOKEN_AUTH_METHODS = ("client_secret_basic", "client_secret_post")
ACCESS_TOKEN_TTL = 3600
REFRESH_TOKEN_TTL = 30 * 24 * 3600
AUTH_CODE_TTL = 300

LOGIN_MAX_FAILURES = 5
LOGIN_WINDOW_SEC = 15 * 60
SCRYPT_MAXMEM = 256 * 1024 * 1024
MAX_PASSWORD_CHARS = 1024

# redirect_uri として許すのは Google 公式ドキュメント
# (https://developers.google.com/connected-apps/mcp/oauth) が指定する 3 ホストのみ (サブドメイン不可)。
# パスは /r/<id> または /a/<id>。<id> は空でない 1 セグメント (URL 非予約文字のみ、"." ".." 不可)。
# 認可時の照合はこれとは別に、登録値との文字列完全一致で行う。
GOOGLE_REDIRECT_HOSTS = (
    "oauth-redirect.googleusercontent.com",
    "oauth-redirect-sandbox.googleusercontent.com",
    "oauth-redirect-test.googleusercontent.com",
)
_REDIRECT_URI_RE = re.compile(r"https://(?P<host>[^/?#]*)(?P<path>[^?#]*)")
_REDIRECT_PATH_RE = re.compile(r"/[ra]/(?!\.{1,2}\Z)[A-Za-z0-9._~-]+")

PKCE_CHALLENGE_RE = re.compile(r"[A-Za-z0-9\-._~]{43,128}")
CLIENT_ID_RE = re.compile(r"[A-Za-z0-9._~\-]{1,200}")

ENV_BASE_URL = "MCP_PUBLIC_BASE_URL"
ENV_PORT = "MCP_PUBLIC_PORT"
ENV_CLIENT_ID = "MCP_OAUTH_CLIENT_ID"
ENV_CLIENT_SECRET_SHA256 = "MCP_OAUTH_CLIENT_SECRET_SHA256"
ENV_REDIRECT_URIS = "MCP_OAUTH_REDIRECT_URIS"
ENV_PASSWORD = "MCP_OPERATOR_PASSWORD_SCRYPT"
ENV_JOBS = "MCP_JOBS_ENABLED"
ENV_WORKSPACE = "MCP_WORKSPACE_ROOT"
ENV_GPT = "MCP_GPT_ENABLED"
ENV_GPT_AUTO = "MCP_GPT_AUTO_START"
ENV_AGY = "MCP_AGY_ENABLED"
ENV_AGY_AUTO = "MCP_AGY_AUTO_START"
ENV_AGY_PATH = jobs.ENV_AGY_PATH  # MCP_AGY_PATH (任意。agy の実行ファイルの絶対パス。jobs.agy_executable が読む)
ENV_NOTIFY = "MCP_NOTIFY_ENABLED"
ENV_LOG_FILE = "MCP_LOG_FILE"

# リフレッシュトークンの永続化 (main() から起動したときだけ。ハッシュのみ保存)
REFRESH_TOKENS_FILE = core.BASE_DIR / ".private" / "refresh-tokens.json"
REFRESH_STORE_VERSION = 1
REFRESH_STORE_MAX = 20                 # 保存する件数の上限 (期限の遅いものから)
REFRESH_STORE_MAX_BYTES = 1024 * 1024  # これより大きい保存ファイルは読まない
LOG_ROTATE_BYTES = 5 * 1024 * 1024     # 起動時にこれを超えていればログを .1 へ退避
WAITRESS_THREADS = 16                  # job_wait (最大 45 秒待つ) が他の要求を塞がないよう多めにする

# 直接編集モードの tools/list の並び (固定)
DIRECT_TOOL_ORDER: Tuple[str, ...] = (
    "read_sample", "job_submit", "job_get", "job_cancel", "job_list", "job_wait", "job_revert",
    "workspace_list", "workspace_read", "workspace_search", "action_list", "action_run", "model_list",
)


# ---------------------------------------------------------------------------
# 本人認証 (パスワード)
# ---------------------------------------------------------------------------

def _b64decode_any(text: str) -> bytes:
    padded = text + "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


@dataclass(frozen=True)
class ScryptHash:
    n: int
    r: int
    p: int
    salt: bytes = field(repr=False)
    digest: bytes = field(repr=False)

    @classmethod
    def parse(cls, text: str) -> "ScryptHash":
        parts = text.strip().split(":")
        if len(parts) != 6 or parts[0] != "scrypt":
            raise ValueError("expected format scrypt:N:r:p:salt:hash (create it with public_setup.py password)")
        try:
            n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
            salt = _b64decode_any(parts[4])
            digest = _b64decode_any(parts[5])
        except ValueError:
            raise ValueError("malformed value (create it with public_setup.py password)") from None
        if n < 2**14 or n > 2**17 or n & (n - 1):
            raise ValueError("N must be a power of two between 2^14 and 2^17")
        if not 1 <= r <= 8 or not 1 <= p <= 4:
            raise ValueError("r/p out of supported range")
        if len(salt) < 16 or len(digest) < 32:
            raise ValueError("salt or hash too short")
        return cls(n, r, p, salt, digest)

    def verify(self, password: str) -> bool:
        try:
            derived = hashlib.scrypt(
                password.encode("utf-8"), salt=self.salt, n=self.n, r=self.r, p=self.p,
                maxmem=SCRYPT_MAXMEM, dklen=len(self.digest),
            )
        except (ValueError, MemoryError):
            return False
        return hmac.compare_digest(derived, self.digest)


class LoginGuard:
    """パスワードの検証と、失敗回数によるロックアウト (成功時にリセット)。"""

    def __init__(self, password_hash: ScryptHash) -> None:
        self._password = password_hash
        self._lock = threading.Lock()
        self._failures: Deque[float] = deque()

    def _prune(self, now: float) -> None:
        while self._failures and now - self._failures[0] > LOGIN_WINDOW_SEC:
            self._failures.popleft()

    def is_locked(self) -> bool:
        with self._lock:
            self._prune(time.time())
            return len(self._failures) >= LOGIN_MAX_FAILURES

    def verify(self, password: str) -> bool:
        with self._lock:
            now = time.time()
            self._prune(now)
            if len(self._failures) >= LOGIN_MAX_FAILURES:
                return False
            if self._password.verify(password[:MAX_PASSWORD_CHARS]):
                self._failures.clear()  # 本人確認に成功したら失敗回数をリセット
                return True
            self._failures.append(now)
            return False


class OperatorUser:
    """本サーバの利用者は運用者 1 名のみ。"""

    id = "operator"

    def get_user_id(self) -> str:
        return self.id


OPERATOR = OperatorUser()


# ---------------------------------------------------------------------------
# 設定 (環境変数のみ)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Config:
    base_url: str
    port: int
    client_id: str
    redirect_uris: Tuple[str, ...]
    client_secret_sha256: bytes = field(repr=False)
    password_hash: ScryptHash = field(repr=False)
    jobs_enabled: bool = False
    workspace_root: Optional[str] = None  # 設定時は直接編集モード (検査済みの実パス)
    gpt_enabled: bool = False  # ジョブで engine="gpt" (Codex CLI) を使えるようにする
    gpt_auto_start: bool = False  # 直接編集モードで GPT のジョブも承認なしで自動開始する (既定は承認制)
    notify_enabled: bool = False  # ジョブの承認待ち・長いジョブの終了を Windows のトーストで知らせる (既定は無効)
    agy_enabled: bool = False  # ジョブで engine="agy" (Antigravity CLI) を使えるようにする
    agy_auto_start: bool = False  # 直接編集モードで agy のジョブも承認なしで自動開始する (既定は承認制)


def _parse_base_url(raw: str) -> Tuple[Optional[str], Optional[str]]:
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:
        return None, "is not a valid URL"
    host = (parts.hostname or "").lower()
    if parts.scheme != "https":
        return None, "must start with https://"
    if not host or ":" in host:
        return None, "must contain a DNS host name"
    if parts.username is not None or parts.password is not None:
        return None, "must not contain userinfo"
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        return None, "must not contain a path, query or fragment"
    netloc = host if port in (None, 443) else f"{host}:{port}"
    return f"https://{netloc}", None


def _redirect_uri_problem(uri: str) -> Optional[str]:
    """生の文字列で判定する (URL パーサの正規化に依存しない)。
    userinfo・ポート・大文字ホスト等はホスト部が公式ホストと一致しないため拒否される。"""
    match = _REDIRECT_URI_RE.fullmatch(uri)
    if match is None:
        return "must be an https:// URL without query or fragment"
    if match.group("host") not in GOOGLE_REDIRECT_HOSTS:
        return ("host must be exactly one of the official Google redirect hosts "
                "(oauth-redirect[-sandbox|-test].googleusercontent.com)")
    if not _REDIRECT_PATH_RE.fullmatch(match.group("path")):
        return "path must be /r/<id> or /a/<id> with a non-empty id"
    return None


def load_config(environ: Mapping[str, str]) -> Tuple[Optional[Config], List[str]]:
    """環境変数から設定を読む。エラーメッセージには変数名のみを含め、値は含めない。"""
    errors: List[str] = []

    def required(name: str) -> str:
        value = (environ.get(name) or "").strip()
        if not value:
            errors.append(f"{name}: not set")
        return value

    base_url: Optional[str] = None
    base_raw = required(ENV_BASE_URL)
    if base_raw:
        base_url, problem = _parse_base_url(base_raw)
        if problem:
            errors.append(f"{ENV_BASE_URL}: {problem}")

    port = DEFAULT_PORT
    port_raw = (environ.get(ENV_PORT) or "").strip()
    if port_raw:
        if not re.fullmatch(r"[0-9]{1,5}", port_raw) or not 1024 <= int(port_raw) <= 65535:
            errors.append(f"{ENV_PORT}: must be an integer between 1024 and 65535")
        elif int(port_raw) == core.DEFAULT_PORT:
            errors.append(f"{ENV_PORT}: {core.DEFAULT_PORT} is reserved for the local-only mode")
        else:
            port = int(port_raw)

    client_id = required(ENV_CLIENT_ID)
    if client_id and not CLIENT_ID_RE.fullmatch(client_id):
        errors.append(f"{ENV_CLIENT_ID}: use 1-200 characters of A-Z a-z 0-9 . _ ~ -")

    secret_sha256 = b""
    secret_hex = required(ENV_CLIENT_SECRET_SHA256)
    if secret_hex:
        if re.fullmatch(r"[0-9a-fA-F]{64}", secret_hex):
            secret_sha256 = bytes.fromhex(secret_hex)
        else:
            errors.append(f"{ENV_CLIENT_SECRET_SHA256}: must be 64 hex characters (public_setup.py client-secret)")

    redirect_uris: List[str] = []
    redirect_raw = required(ENV_REDIRECT_URIS)
    for index, uri in enumerate((u for u in re.split(r"[\s,]+", redirect_raw) if u), start=1):
        problem = _redirect_uri_problem(uri)
        if problem:
            errors.append(f"{ENV_REDIRECT_URIS} entry #{index}: {problem}")
        elif uri not in redirect_uris:
            redirect_uris.append(uri)
    if redirect_raw and not redirect_uris and not any(e.startswith(ENV_REDIRECT_URIS) for e in errors):
        errors.append(f"{ENV_REDIRECT_URIS}: no URI found")

    password_hash: Optional[ScryptHash] = None
    password_raw = required(ENV_PASSWORD)
    if password_raw:
        try:
            password_hash = ScryptHash.parse(password_raw)
        except ValueError as exc:
            errors.append(f"{ENV_PASSWORD}: {exc}")

    jobs_raw = (environ.get(ENV_JOBS) or "").strip()
    if jobs_raw not in ("", "0", "1"):
        errors.append(f"{ENV_JOBS}: must be 1 (enable edit jobs) or 0 / unset")

    workspace_root: Optional[str] = None
    workspace_raw = (environ.get(ENV_WORKSPACE) or "").strip()
    if workspace_raw:
        try:
            workspace_root = str(workspace.check_root(workspace_raw, core.BASE_DIR))
        except workspace.WorkspaceError as exc:
            errors.append(f"{ENV_WORKSPACE}: {exc}")  # 理由のみ (パスは表示しない)

    gpt_raw = (environ.get(ENV_GPT) or "").strip()
    if gpt_raw not in ("", "0", "1"):
        errors.append(f"{ENV_GPT}: must be 1 (allow the GPT worker) or 0 / unset")
    elif gpt_raw == "1" and jobs_raw != "1" and not workspace_raw:
        errors.append(f"{ENV_GPT}: needs edit jobs ({ENV_JOBS}=1 or {ENV_WORKSPACE})")
    gpt_auto_raw = (environ.get(ENV_GPT_AUTO) or "").strip()
    if gpt_auto_raw not in ("", "0", "1"):
        errors.append(f"{ENV_GPT_AUTO}: must be 1 (GPT jobs start without approval) or 0 / unset")
    elif gpt_auto_raw == "1" and (gpt_raw != "1" or not workspace_raw):
        errors.append(f"{ENV_GPT_AUTO}: needs {ENV_GPT}=1 and {ENV_WORKSPACE}")
    agy_raw = (environ.get(ENV_AGY) or "").strip()
    if agy_raw not in ("", "0", "1"):
        errors.append(f"{ENV_AGY}: must be 1 (allow the Antigravity worker) or 0 / unset")
    elif agy_raw == "1" and jobs_raw != "1" and not workspace_raw:
        errors.append(f"{ENV_AGY}: needs edit jobs ({ENV_JOBS}=1 or {ENV_WORKSPACE})")
    agy_auto_raw = (environ.get(ENV_AGY_AUTO) or "").strip()
    if agy_auto_raw not in ("", "0", "1"):
        errors.append(f"{ENV_AGY_AUTO}: must be 1 (agy jobs start without approval) or 0 / unset")
    elif agy_auto_raw == "1" and (agy_raw != "1" or not workspace_raw):
        errors.append(f"{ENV_AGY_AUTO}: needs {ENV_AGY}=1 and {ENV_WORKSPACE}")
    agy_path_raw = (environ.get(ENV_AGY_PATH) or "").strip().strip('"').strip()
    if agy_raw == "1" and agy_path_raw and not os.path.isabs(agy_path_raw):
        errors.append(f"{ENV_AGY_PATH}: must be an absolute path to the Antigravity CLI executable (or unset to "
                      "use agy on PATH)")
    notify_raw = (environ.get(ENV_NOTIFY) or "").strip()
    if notify_raw not in ("", "0", "1"):
        errors.append(f"{ENV_NOTIFY}: must be 1 (Windows toast notifications for jobs) or 0 / unset")
    elif notify_raw == "1" and jobs_raw != "1" and not workspace_raw:
        errors.append(f"{ENV_NOTIFY}: needs edit jobs ({ENV_JOBS}=1 or {ENV_WORKSPACE})")

    if errors or base_url is None or password_hash is None:
        return None, errors
    return Config(
        base_url=base_url,
        port=port,
        client_id=client_id,
        redirect_uris=tuple(redirect_uris),
        client_secret_sha256=secret_sha256,
        password_hash=password_hash,
        jobs_enabled=jobs_raw == "1" or workspace_root is not None,
        workspace_root=workspace_root,
        gpt_enabled=gpt_raw == "1",
        gpt_auto_start=gpt_auto_raw == "1",
        notify_enabled=notify_raw == "1",
        agy_enabled=agy_raw == "1",
        agy_auto_start=agy_auto_raw == "1",
    ), []


# ---------------------------------------------------------------------------
# OAuth モデル (Authlib のミックスインを実装)
# ---------------------------------------------------------------------------

def _hash_token(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class PreRegisteredClient(ClientMixin):
    """環境変数で事前登録された唯一のクライアント。シークレットは SHA-256 でのみ保持。"""

    def __init__(self, client_id: str, secret_sha256: bytes, redirect_uris: Tuple[str, ...]) -> None:
        self.client_id = client_id
        self._secret_sha256 = secret_sha256
        self.redirect_uris = redirect_uris

    def __repr__(self) -> str:
        return f"<PreRegisteredClient {self.client_id!r}>"

    def get_client_id(self) -> str:
        return self.client_id

    def get_default_redirect_uri(self) -> Optional[str]:
        return None  # redirect_uri の省略は認めない

    def get_allowed_scope(self, scope: str) -> str:
        if not scope:
            return ""
        return " ".join(s for s in scope.split() if s == SCOPE)

    def check_redirect_uri(self, redirect_uri: str) -> bool:
        return redirect_uri in self.redirect_uris  # 文字列の完全一致のみ

    def has_client_secret(self) -> bool:
        return True

    def check_client_secret(self, client_secret: str) -> bool:
        if not isinstance(client_secret, str) or not client_secret:
            return False
        digest = hashlib.sha256(client_secret.encode("utf-8")).digest()
        return hmac.compare_digest(digest, self._secret_sha256)

    def check_endpoint_auth_method(self, method: str, endpoint: str) -> bool:
        return method in TOKEN_AUTH_METHODS

    def check_token_endpoint_auth_method(self, method: str) -> bool:  # 旧 Authlib API 互換
        return method in TOKEN_AUTH_METHODS

    def check_grant_type(self, grant_type: str) -> bool:
        return grant_type in ("authorization_code", "refresh_token")

    def check_response_type(self, response_type: str) -> bool:
        return response_type == "code"


class AuthCode(AuthorizationCodeMixin):
    def __init__(self, client_id: str, redirect_uri: str, scope: str, user_id: Optional[str],
                 code_challenge: str, code_challenge_method: str, expires_at: float) -> None:
        self.client_id = client_id
        self.redirect_uri = redirect_uri
        self.scope = scope
        self.user_id = user_id
        self.code_challenge = code_challenge
        self.code_challenge_method = code_challenge_method
        self.expires_at = expires_at

    def __repr__(self) -> str:
        return "<AuthCode>"

    def get_redirect_uri(self) -> str:
        return self.redirect_uri

    def get_scope(self) -> str:
        return self.scope

    def get_nonce(self) -> None:
        return None

    def get_auth_time(self) -> None:
        return None

    def is_expired(self) -> bool:
        return time.time() >= self.expires_at


class TokenRecord(TokenMixin):
    """アクセストークン + リフレッシュトークンの組。平文は保持せずハッシュのみ。"""

    def __init__(self, client_id: str, user_id: str, scope: str, resource: str,
                 access_hash: str, refresh_hash: Optional[str], issued_at: float,
                 access_expires_at: float, refresh_expires_at: float) -> None:
        self.client_id = client_id
        self.user_id = user_id
        self.scope = scope
        self.resource = resource
        self.access_hash = access_hash
        self.refresh_hash = refresh_hash
        self.issued_at = issued_at
        self.access_expires_at = access_expires_at
        self.refresh_expires_at = refresh_expires_at
        self.revoked = False

    def __repr__(self) -> str:
        return f"<TokenRecord client={self.client_id!r}>"

    def check_client(self, client: Any) -> bool:
        return client is not None and client.get_client_id() == self.client_id

    def get_scope(self) -> str:
        return self.scope

    def get_expires_in(self) -> int:
        return int(self.access_expires_at - self.issued_at)

    def get_expires_at(self) -> int:
        return int(self.access_expires_at)

    def is_expired(self) -> bool:
        return time.time() >= self.access_expires_at

    def is_revoked(self) -> bool:
        return self.revoked


class RefreshCredential(TokenMixin):
    """リフレッシュトークン利用時のビュー (有効期限はリフレッシュ側で判定)。"""

    def __init__(self, record: TokenRecord) -> None:
        self.record = record

    def __repr__(self) -> str:
        return "<RefreshCredential>"

    @property
    def user_id(self) -> str:
        return self.record.user_id

    def check_client(self, client: Any) -> bool:
        return self.record.check_client(client)

    def get_scope(self) -> str:
        return self.record.scope

    def get_expires_in(self) -> int:
        return int(self.record.refresh_expires_at - self.record.issued_at)

    def get_expires_at(self) -> int:
        return int(self.record.refresh_expires_at)

    def is_expired(self) -> bool:
        return time.time() >= self.record.refresh_expires_at

    def is_revoked(self) -> bool:
        return self.record.revoked


_SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}")


def _number(value: Any) -> Optional[float]:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


class TokenStore:
    """認可コード・トークンをメモリ上で管理する。キーは SHA-256 ハッシュのみ。

    path を渡したときだけ、リフレッシュトークンのレコード (ハッシュ・期限など。平文は持たない) を
    そのファイルに原子的に保存し、起動時に復元する。復元するのは client_id と resource が一致し、
    期限内のものだけ (アクセストークンは復元しない: access_hash="", access_expires_at=0)。
    ファイルが壊れていれば無視し、保存に失敗してもログに出すだけで処理は続ける。
    path を渡さなければ従来どおりメモリのみ。"""

    def __init__(self, path: Optional[Path] = None, *, client_id: Optional[str] = None,
                 resource: Optional[str] = None) -> None:
        self._lock = threading.Lock()
        self._codes: Dict[str, AuthCode] = {}
        self._access: Dict[str, TokenRecord] = {}
        self._refresh: Dict[str, TokenRecord] = {}
        self._path = Path(path) if path is not None else None
        self._client_id = client_id
        self._resource = resource
        self.restored = 0  # 起動時に復元したリフレッシュトークンの数
        if self._path is not None:
            self._load()

    @staticmethod
    def _log(message: str) -> None:
        # トークンの値は出さない (ハッシュも出さない)
        with contextlib.suppress(OSError, ValueError, AttributeError):
            sys.stderr.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [public] {message}\n")
            sys.stderr.flush()

    def _load(self) -> None:
        assert self._path is not None
        try:
            with open(self._path, "rb") as f:
                raw = f.read(REFRESH_STORE_MAX_BYTES + 1)
        except FileNotFoundError:
            return
        except OSError as exc:
            self._log(f"saved refresh tokens could not be read ({type(exc).__name__}); ignoring them")
            return
        try:
            if len(raw) > REFRESH_STORE_MAX_BYTES:
                raise ValueError("too large")
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict) or data.get("version") != REFRESH_STORE_VERSION \
                    or not isinstance(data.get("tokens"), list):
                raise ValueError("unsupported format")
        except (UnicodeDecodeError, ValueError, RecursionError):
            self._log("saved refresh tokens are broken; ignoring them (clients may need to sign in again)")
            return
        now = time.time()
        for item in data["tokens"][:REFRESH_STORE_MAX]:
            if not isinstance(item, dict):
                continue
            refresh_hash = item.get("refresh_hash")
            expires_at = _number(item.get("refresh_expires_at"))
            issued_at = _number(item.get("issued_at"))
            scope = item.get("scope")
            if (not isinstance(refresh_hash, str) or not _SHA256_HEX_RE.fullmatch(refresh_hash)
                    or item.get("client_id") != self._client_id or item.get("resource") != self._resource
                    or self._client_id is None or self._resource is None
                    or item.get("user_id") != OPERATOR.id or not isinstance(scope, str)
                    or SCOPE not in scope.split()  # 旧スコープで発行されたものは復元しない (再認証させる)
                    or expires_at is None or expires_at <= now):
                continue
            self._refresh[refresh_hash] = TokenRecord(
                client_id=self._client_id, user_id=OPERATOR.id, scope=scope, resource=self._resource,
                access_hash="", refresh_hash=refresh_hash,
                issued_at=issued_at if issued_at is not None else now,
                access_expires_at=0.0, refresh_expires_at=expires_at,
            )
        self.restored = len(self._refresh)

    def _persist_locked(self, now: float) -> None:
        """リフレッシュトークンのレコードを原子的に保存する。呼び出し側で self._lock を保持すること。
        期限切れ・失効済みは除き、期限の遅いものから REFRESH_STORE_MAX 件まで。失敗はログのみ。"""
        if self._path is None:
            return
        records = sorted((r for r in self._refresh.values()
                          if r.refresh_hash and not r.revoked and r.refresh_expires_at > now),
                         key=lambda r: r.refresh_expires_at, reverse=True)[:REFRESH_STORE_MAX]
        data = {
            "version": REFRESH_STORE_VERSION,
            "note": "SHA-256 hashes of OAuth refresh tokens issued by public_server.py (no plain tokens).",
            "tokens": [{
                "refresh_hash": r.refresh_hash, "client_id": r.client_id, "user_id": r.user_id, "scope": r.scope,
                "resource": r.resource, "issued_at": r.issued_at, "refresh_expires_at": r.refresh_expires_at,
            } for r in records],
        }
        tmp = self._path.with_name(f".{self._path.name}.{os.getpid()}-{threading.get_ident()}.tmp")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp, "wb") as f:
                f.write(json.dumps(data, ensure_ascii=True, indent=2).encode("ascii"))
                f.flush()
                os.fsync(f.fileno())
            for attempt in range(20):
                try:
                    os.replace(tmp, self._path)
                    break
                except PermissionError:
                    if attempt == 19:
                        raise
                    time.sleep(0.05)
        except OSError as exc:
            self._log(f"refresh tokens could not be saved ({type(exc).__name__}); they still work until "
                      "this process stops")
        finally:
            with contextlib.suppress(OSError):
                os.unlink(tmp)

    def _purge(self, now: float) -> None:
        for key in [k for k, c in self._codes.items() if c.expires_at <= now]:
            del self._codes[key]
        for key in [k for k, r in self._access.items() if r.revoked or r.access_expires_at <= now]:
            del self._access[key]
        for key in [k for k, r in self._refresh.items() if r.revoked or r.refresh_expires_at <= now]:
            del self._refresh[key]

    def put_code(self, code: str, auth_code: AuthCode) -> None:
        with self._lock:
            self._purge(time.time())
            self._codes[_hash_token(code)] = auth_code

    def take_code(self, code: Any) -> Optional[AuthCode]:
        """認可コードを取り出す (1 回限り。成否にかかわらず以後は使えない)。"""
        if not isinstance(code, str) or not code:
            return None
        with self._lock:
            auth_code = self._codes.pop(_hash_token(code), None)
        if auth_code is None or auth_code.is_expired():
            return None
        return auth_code

    def put_token(self, token: Mapping[str, Any], client_id: str, user_id: str, scope: str, resource: str) -> None:
        """新しいレコードを保存する。refresh 時は同じ refresh_token (同じハッシュ) が渡されるので、
        _refresh の同じキーを新レコードで置き換え、期限を now + REFRESH_TOKEN_TTL に延長する (非回転)。"""
        now = time.time()
        access = token.get("access_token")
        refresh = token.get("refresh_token")
        if not isinstance(access, str) or not access:
            raise ValueError("token generator returned no access_token")
        expires_in = int(token.get("expires_in") or ACCESS_TOKEN_TTL)
        record = TokenRecord(
            client_id=client_id,
            user_id=user_id,
            scope=scope,
            resource=resource,
            access_hash=_hash_token(access),
            refresh_hash=_hash_token(refresh) if isinstance(refresh, str) and refresh else None,
            issued_at=now,
            access_expires_at=now + expires_in,
            refresh_expires_at=now + REFRESH_TOKEN_TTL if refresh else 0.0,
        )
        with self._lock:
            self._purge(now)
            self._access[record.access_hash] = record
            if record.refresh_hash:
                self._refresh[record.refresh_hash] = record
                self._persist_locked(now)

    def get_access(self, token: str) -> Optional[TokenRecord]:
        with self._lock:
            record = self._access.get(_hash_token(token))
        if record is None or record.revoked or record.is_expired():
            return None
        return record

    def get_refresh(self, token: Any) -> Optional[TokenRecord]:
        if not isinstance(token, str) or not token:
            return None
        with self._lock:
            record = self._refresh.get(_hash_token(token))
        if record is None or record.revoked or time.time() >= record.refresh_expires_at:
            return None
        return record

    def get_any(self, token: Any) -> Optional[TokenRecord]:
        if not isinstance(token, str) or not token:
            return None
        key = _hash_token(token)
        with self._lock:
            return self._access.get(key) or self._refresh.get(key)

    def revoke(self, credential: Any) -> None:
        """アクセス + リフレッシュを組ごと失効させる (/oauth/revoke 用)。"""
        record = credential.record if isinstance(credential, RefreshCredential) else credential
        if not isinstance(record, TokenRecord):
            return
        with self._lock:
            record.revoked = True
            self._access.pop(record.access_hash, None)
            if record.refresh_hash:
                self._refresh.pop(record.refresh_hash, None)
            self._persist_locked(time.time())

    def revoke_access(self, credential: Any) -> None:
        """旧アクセストークンだけを失効させる (refresh 時用)。_refresh は put_token が
        同じキーを新レコードへ置き換え済みのため触れない。"""
        record = credential.record if isinstance(credential, RefreshCredential) else credential
        if not isinstance(record, TokenRecord):
            return
        with self._lock:
            self._access.pop(record.access_hash, None)


# ---------------------------------------------------------------------------
# 実行時状態
# ---------------------------------------------------------------------------

@dataclass
class Runtime:
    config: Config
    client: PreRegisteredClient
    store: TokenStore
    guard: LoginGuard
    resource: str
    pr_metadata_url: str
    allowed_hosts: FrozenSet[str]
    allowed_origins: FrozenSet[str]
    as_metadata: Dict[str, Any]
    pr_metadata: Dict[str, Any]
    login_csp: str
    jobs_enabled: bool
    methods: Dict[str, Any]
    direct_edit: bool = False
    gpt_enabled: bool = False
    gpt_auto_start: bool = False
    agy_enabled: bool = False
    agy_auto_start: bool = False


_RT: Optional[Runtime] = None


def _rt() -> Runtime:
    if _RT is None:
        raise RuntimeError("create_app() has not been called")
    return _RT


_JOBS_INSTRUCTIONS = (
    "Authenticated bridge. read_sample returns a fixed dummy file. job_submit sends an editing instruction "
    "for a fixed dummy project; nothing runs until the operator approves it on the bridge host (approval "
    "expires after 30 minutes). After approval, Claude Code edits a fresh copy of the dummy project using only "
    "Read/Edit/Write, and job_get returns the report and a unified diff. One job at a time; job_cancel stops it; "
    "job_list lists recent jobs."
)
_DIRECT_INSTRUCTIONS = (
    "Authenticated bridge for one workspace folder on the operator's PC. workspace_list / workspace_read / "
    "workspace_search read files in it (paths are relative to the workspace; sensitive names such as .git, .env "
    "and key files are hidden). job_submit sends an instruction; it starts automatically with no additional "
    "approval on the PC. mode 'edit' (default): Claude Code (Read/Edit/Write only) edits files inside the "
    "workspace directly; changes are kept even if a job fails or is cancelled (no automatic rollback), and job_get "
    "returns the report and a unified diff against a snapshot taken just before the run (job_revert can undo it, "
    "see below). mode 'research': consultation, "
    "design review or investigation without changing any file (Claude Code with the Read tool only; report, no "
    f"diff). At most {jobs.MAX_EDIT_JOBS} edit job and {jobs.MAX_RESEARCH_JOBS} research jobs can be pending or "
    "running at a time (research jobs run alongside an edit job). continue_from=<job_id> continues a job: the "
    "same engine resumes that job's session; another engine starts a new session with a handoff of the previous "
    "instruction, report and changed files. If that job has not finished yet, the new job is scheduled and starts "
    f"automatically when it finishes (at most {jobs.MAX_SCHEDULED_JOBS} scheduled jobs; if the previous job fails "
    "or is cancelled, the scheduled job ends as parent_failed without running). model and effort ("
    f"{' / '.join(jobs.EFFORTS)}) are optional; defaults: " "{model_defaults}" "; a continuation on the "
    "same engine keeps the previous job's model / effort. Switch model / effort flexibly: use the model the user "
    "names, and otherwise match them to the task (lighter / lower for simple tasks, stronger / higher for hard "
    "ones). model takes a model id or a short alias such as 'opus'; model_list lists the known models, their "
    "aliases and the current defaults, and an unlisted new model id is passed through as is. timeout_min (1-"
    f"{jobs.TIMEOUT_MIN_MAX}, default {jobs.RUN_TIMEOUT_SEC // 60}) sets a job's time limit in minutes. "
    f"job_wait waits up to {jobs.WAIT_MAX_SEC} seconds for up to {jobs.WAIT_MAX_IDS} jobs and returns as soon as "
    "all of them finish; call it again to keep waiting. job_submit and action_run take an optional label "
    f"(1-{jobs.LABEL_MAX_CHARS} characters: letters including Japanese, digits, spaces, '-', '_', '.'; inherited "
    "through continue_from / after): use the same label for every job of one conversation or project, so that "
    "job_list(label=...) lists only those jobs and job_wait(label=...) waits for their unfinished ones (a label is "
    "only a tag, not access control). job_submit and action_run also take wait_sec (0-"
    f"{jobs.WAIT_MAX_SEC}) to wait in the same call; use it for short research jobs and actions (if the job is not "
    "done in time, you get its job_id and state; then use job_wait). job_get returns a summary by default (state, report "
    "excerpt, changed files); pass detail='full' for the full report and diff. job_list lists recent jobs and the "
    "slots in use, job_cancel stops a job (including a scheduled one). job_revert undoes a finished edit job by "
    "hand: each file still as the job left it is put back from that job's snapshot (files it added are deleted); if "
    "any of them changed afterwards (by a later job or by hand) nothing is written and it returns 'conflict' "
    "(revert the later jobs first, newest first); dry_run=true only previews. It never touches excluded names such "
    "as .git / .env*, cannot revert research / action jobs or jobs that recorded no result state, and refuses "
    "(busy) while an edit or action job is pending or running. action_list shows the external tools the "
    "operator registered on the PC (command-line programs, local HTTP services, or one fixed tool of a local stdio "
    "MCP server) and the inputs each takes; "
    "action_run runs one as a job with text and/or input_path (a file in the workspace) and saves the result to "
    f"the returned output_path under {jobs.OUTPUTS_DIR}/<name>/ in the workspace ({jobs.OUTPUTS_DIR}/ is left out "
    "of edit-job diffs). after=<job_id> schedules it to run when that job finishes, and an edit or research job "
    "can take an action job in continue_from to work on its output. "
    f"{jobs.MAX_ACTION_JOBS} action runs at a time. read_sample returns a fixed dummy file."
)
_GPT_INSTRUCTIONS = (
    " job_submit also takes engine: 'claude' (default; Claude Code) or 'gpt' (GPT via the Codex CLI; when editing "
    "it can also run commands such as tests, inside a sandbox that writes only to the target folder and has no "
    "network). Both use the same job flow, limits and checks; job_get shows which engine ran."
)
_GPT_DIRECT_INSTRUCTIONS = (
    " With engine 'gpt', mode 'research' runs GPT in a read-only sandbox that can search the web (its report cites "
    "source URLs); mode 'research' without an engine uses 'gpt'. While a GPT job runs, job_get also shows its "
    "progress."
)
_AGY_INSTRUCTIONS = (
    " job_submit also takes engine 'agy': Gemini through the Antigravity CLI (edit jobs run in its accept-edits mode "
    "inside its sandbox). It uses the same job flow, limits and checks as 'claude'; job_get shows which engine ran."
)
_AGY_DIRECT_INSTRUCTIONS = (
    " With engine 'agy', mode 'research' runs the Antigravity CLI in its plan mode (no file writes); continue_from "
    "on an 'agy' job resumes its conversation."
)
# _DIRECT_INSTRUCTIONS の既定値の位置 (起動時に読んだモデル表の既定値で置き換える)
_MODEL_DEFAULTS_MARK = "{model_defaults}"


def _mcp_methods(job_manager: Optional[jobs.JobManager]) -> Dict[str, Any]:
    """/mcp の JSON-RPC メソッド表。ジョブ無効時はローカル版と同じ表 (read_sample のみ)。"""
    if job_manager is None:
        return core.METHODS
    root = job_manager.workspace_root  # 直接編集モードのときだけ設定されている
    gpt = job_manager.gpt_enabled
    agy = job_manager.agy_enabled
    # 説明文の既定値は起動時のモデル表 (models.json) から作る (以後の変更は model_list と job_submit に即時反映)
    model_table = jobs.load_models(job_manager.models_path)
    job_tool_list = jobs.job_tools(root is not None, gpt=gpt, gpt_auto_start=job_manager.gpt_auto_start,
                                   table=model_table, agy=agy, agy_auto_start=job_manager.agy_auto_start)
    if root is not None:
        # 直接編集モードは DIRECT_TOOL_ORDER の固定順 (足りない・余るツールがあれば起動時に失敗させる)
        by_name = {tool["name"]: tool for tool in
                   [core.READ_SAMPLE_TOOL, *job_tool_list, *workspace.WORKSPACE_TOOLS, *actions.ACTION_TOOLS]}
        if set(by_name) != set(DIRECT_TOOL_ORDER):
            raise RuntimeError("direct-mode tool set does not match DIRECT_TOOL_ORDER")
        tool_list = [by_name[name] for name in DIRECT_TOOL_ORDER]
    else:
        tool_list = [core.READ_SAMPLE_TOOL, *job_tool_list]
    instructions = _DIRECT_INSTRUCTIONS.replace(_MODEL_DEFAULTS_MARK,
                                                jobs.describe_defaults(gpt, model_table, agy=agy)) \
        if root is not None else _JOBS_INSTRUCTIONS
    if gpt:
        instructions += _GPT_INSTRUCTIONS
        if root is not None:
            instructions += _GPT_DIRECT_INSTRUCTIONS
        if root is not None and not job_manager.gpt_auto_start:
            instructions += (" In this workspace, 'gpt' jobs (edit and research) wait for the operator's approval "
                             "on the bridge host (up to 30 minutes) before they start; 'claude' jobs start "
                             "automatically.")
    if agy:
        instructions += _AGY_INSTRUCTIONS
        if root is not None:
            instructions += _AGY_DIRECT_INSTRUCTIONS
        if root is not None and not job_manager.agy_auto_start:
            instructions += (" In this workspace, 'agy' jobs (edit and research) wait for the operator's approval "
                             "on the bridge host (up to 30 minutes) before they start; 'claude' jobs start "
                             "automatically.")

    def initialize(params: Dict[str, Any]) -> Dict[str, Any]:
        result = core._initialize(params)
        result["instructions"] = instructions
        return result

    def tools_list(params: Dict[str, Any]) -> Dict[str, Any]:
        return {"tools": tool_list}

    def tools_call(params: Dict[str, Any]) -> Dict[str, Any]:
        name = params.get("name")
        if isinstance(name, str) and name in jobs.ALL_JOB_TOOL_NAMES:
            # job_wait はダミーモードでは JobManager.tool_arguments が未知のツールとして弾く
            return job_manager.call_tool(name, params.get("arguments"))
        if root is not None and isinstance(name, str) and name in workspace.WORKSPACE_TOOL_NAMES:
            return workspace.call_tool(root, name, params.get("arguments"))
        if root is not None and isinstance(name, str) and name in actions.ACTION_TOOL_NAMES:
            return job_manager.call_action_tool(name, params.get("arguments"))
        return core._tools_call(params)

    return {**core.METHODS, "initialize": initialize, "tools/list": tools_list, "tools/call": tools_call}


def build_runtime(config: Config, job_manager: Optional[jobs.JobManager] = None,
                  token_path: Optional[Path] = None) -> Runtime:
    """token_path を渡したときだけリフレッシュトークンを (ハッシュで) そのファイルに保存・復元する。"""
    base = config.base_url
    netloc = urlsplit(base).netloc
    resource = base + MCP_PATH

    hosts = {netloc, f"127.0.0.1:{config.port}", f"localhost:{config.port}"}
    if ":" not in netloc:
        hosts.add(f"{netloc}:443")

    as_metadata = AuthorizationServerMetadata({
        "issuer": base,
        "authorization_endpoint": base + "/oauth/authorize",
        "token_endpoint": base + "/oauth/token",
        "revocation_endpoint": base + "/oauth/revoke",
        "response_types_supported": ["code"],
        "response_modes_supported": ["query"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": list(TOKEN_AUTH_METHODS),
        "revocation_endpoint_auth_methods_supported": list(TOKEN_AUTH_METHODS),
        "scopes_supported": [SCOPE],
    })
    as_metadata.validate()  # Authlib による RFC 8414 形式チェック (不正なら起動しない)

    direct = job_manager is not None and job_manager.workspace_root is not None
    if direct:
        resource_name = (f"{SERVER_NAME} (read_sample + workspace read + edit jobs that directly edit the "
                         "workspace without additional PC-side approval + operator-registered local actions)")
    elif job_manager is not None:
        resource_name = f"{SERVER_NAME} (read_sample + operator-approved edit jobs on a dummy project)"
    else:
        resource_name = f"{SERVER_NAME} (read_sample only)"
    pr_metadata = {
        "resource": resource,
        "authorization_servers": [base],
        "scopes_supported": [SCOPE],
        "bearer_methods_supported": ["header"],
        "resource_name": resource_name,
    }

    # form-action は指定しない (許可後の 302 から Google 側へ続く転送をブラウザが止める可能性があるため)。
    # 戻り先はサーバ側で登録済み redirect URI との完全一致に限定している。
    login_csp = "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'"

    return Runtime(
        config=config,
        client=PreRegisteredClient(config.client_id, config.client_secret_sha256, config.redirect_uris),
        store=(TokenStore(token_path, client_id=config.client_id, resource=resource)
               if token_path is not None else TokenStore()),
        guard=LoginGuard(config.password_hash),
        resource=resource,
        pr_metadata_url=base + "/.well-known/oauth-protected-resource" + MCP_PATH,
        allowed_hosts=frozenset(hosts),
        allowed_origins=frozenset({base}),
        as_metadata=dict(as_metadata),
        pr_metadata=pr_metadata,
        login_csp=login_csp,
        jobs_enabled=job_manager is not None,
        methods=_mcp_methods(job_manager),
        direct_edit=direct,
        gpt_enabled=job_manager is not None and job_manager.gpt_enabled,
        gpt_auto_start=job_manager is not None and job_manager.gpt_auto_start,
        agy_enabled=job_manager is not None and job_manager.agy_enabled,
        agy_auto_start=job_manager is not None and job_manager.agy_auto_start,
    )


# ---------------------------------------------------------------------------
# Authlib への接続 (grant / endpoint)
# ---------------------------------------------------------------------------

def _payload(oauth_request: Any) -> Any:
    """Authlib の新旧 API 差 (request.payload の有無) を吸収する。"""
    payload = getattr(oauth_request, "payload", None)
    return payload if payload is not None else oauth_request


class S256CodeChallenge(CodeChallenge):
    """PKCE は S256 のみ (plain 不可。省略時も S256 として扱う)。"""

    DEFAULT_CODE_CHALLENGE_METHOD = "S256"
    SUPPORTED_CODE_CHALLENGE_METHOD = ["S256"]

    def get_authorization_code_challenge(self, authorization_code: AuthCode) -> str:
        return authorization_code.code_challenge

    def get_authorization_code_challenge_method(self, authorization_code: AuthCode) -> str:
        return authorization_code.code_challenge_method


class CodeGrant(grants.AuthorizationCodeGrant):
    TOKEN_ENDPOINT_AUTH_METHODS = list(TOKEN_AUTH_METHODS)

    def save_authorization_code(self, code: str, request: Any) -> None:
        payload = _payload(request)
        challenge = payload.data.get("code_challenge")
        method = payload.data.get("code_challenge_method")
        if method != "S256" or not challenge:
            raise InvalidRequestError("PKCE with S256 is required")
        _rt().store.put_code(code, AuthCode(
            client_id=request.client.get_client_id(),
            redirect_uri=payload.redirect_uri,
            scope=SCOPE,
            user_id=getattr(request.user, "id", None),
            code_challenge=challenge,
            code_challenge_method=method,
            expires_at=time.time() + AUTH_CODE_TTL,
        ))

    def query_authorization_code(self, code: str, client: Any) -> Optional[AuthCode]:
        auth_code = _rt().store.take_code(code)
        if auth_code is not None and auth_code.client_id == client.get_client_id():
            return auth_code
        return None

    def delete_authorization_code(self, authorization_code: AuthCode) -> None:
        """query_authorization_code の時点でストアから取り出し済み (1 回限り)。"""

    def authenticate_user(self, authorization_code: AuthCode) -> Optional[OperatorUser]:
        return OPERATOR if authorization_code.user_id == OPERATOR.id else None


class RefreshGrant(grants.RefreshTokenGrant):
    """リフレッシュトークンは回転しない (Google Persistent Linking の要件)。
    提出された refresh_token を同じ値のまま応答に返し、期限は put_token で now + 30 日
    (REFRESH_TOKEN_TTL) に延長する。
    新しい access を発行し、旧 access だけを失効させる。"""

    TOKEN_ENDPOINT_AUTH_METHODS = list(TOKEN_AUTH_METHODS)
    INCLUDE_NEW_REFRESH_TOKEN = False

    def issue_token(self, user: Any, refresh_token: Any) -> Dict[str, Any]:
        token = super().issue_token(user, refresh_token)
        token["refresh_token"] = self.request.form.get("refresh_token")  # 提出値を同値で再設定
        return token

    def authenticate_refresh_token(self, refresh_token: str) -> Optional[RefreshCredential]:
        record = _rt().store.get_refresh(refresh_token)
        return RefreshCredential(record) if record is not None else None

    def authenticate_user(self, credential: Any) -> Optional[OperatorUser]:
        return OPERATOR if getattr(credential, "user_id", None) == OPERATOR.id else None

    def revoke_old_credential(self, credential: Any) -> None:
        _rt().store.revoke_access(credential)


class Revocation(RevocationEndpoint):
    """RFC 7009 トークン失効エンドポイント (クライアント認証必須)。"""

    CLIENT_AUTH_METHODS = list(TOKEN_AUTH_METHODS)

    def query_token(self, token_string: str, token_type_hint: Optional[str] = None, *args: Any) -> Optional[TokenRecord]:
        return _rt().store.get_any(token_string)

    def revoke_token(self, token: Any, request: Any) -> None:
        _rt().store.revoke(token)


def _query_client(client_id: str) -> Optional[PreRegisteredClient]:
    client = _rt().client
    return client if client_id == client.client_id else None


def _save_token(token: Mapping[str, Any], request: Any) -> None:
    rt = _rt()
    rt.store.put_token(
        token,
        client_id=request.client.get_client_id(),
        user_id=OPERATOR.id,
        scope=token.get("scope") or SCOPE,
        resource=rt.resource,
    )


# ---------------------------------------------------------------------------
# HTTP 応答ヘルパ
# ---------------------------------------------------------------------------

_PAGE_STYLE = (
    "body{font-family:system-ui,sans-serif;max-width:32rem;margin:3rem auto;padding:0 1rem}"
    "label{display:block;margin:1rem 0}"
    "input{display:block;width:100%;padding:.5rem;margin-top:.25rem;box-sizing:border-box}"
    "button{padding:.5rem 1.5rem;margin:.5rem .5rem 0 0}.err{color:#b00020}.meta{color:#555}"
)
_ERROR_CSP = "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"


def _json(payload: Any, status: int = 200, headers: Optional[Dict[str, str]] = None) -> Response:
    resp = Response(json.dumps(payload, ensure_ascii=False), status=status,
                    content_type="application/json; charset=utf-8")
    for key, value in (headers or {}).items():
        resp.headers[key] = value
    return resp


def _rpc_reject(status: int, message: str, headers: Optional[Dict[str, str]] = None) -> Response:
    return _json(core._error(None, core.INVALID_REQUEST, message), status, headers)


def _html(status: int, body_html: str, csp: str) -> Response:
    doc = (
        '<!doctype html><html lang="ja"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{html.escape(SERVER_NAME)}</title><style>{_PAGE_STYLE}</style></head>"
        f"<body><main>{body_html}</main></body></html>"
    )
    resp = Response(doc, status=status, content_type="text/html; charset=utf-8")
    resp.headers["Content-Security-Policy"] = csp
    return resp


def _error_page(status: int, message: str, requested_redirect: Optional[str] = None) -> Response:
    redirect_html = ""
    if requested_redirect:
        # 公式形式 (https + 公式ホスト + /r|/a/<id>) のみ。リンクにはせず文字列として表示する。
        redirect_html = (
            "<p>要求された redirect_uri（公式形式。受信ホスト + パスのみ表示）:<br>"
            f"<code>{html.escape(requested_redirect)}</code></p>"
        )
    body = (
        "<h1>リクエストを処理できません</h1>"
        f"<p>{html.escape(message)}</p>"
        f"{redirect_html}"
        '<p class="meta">この画面からクライアントへは戻りません。</p>'
    )
    return _html(status, body, _ERROR_CSP)


def _requested_official_redirect() -> Optional[str]:
    """precheck 失敗時の表示用 (初回登録の bootstrap 用)。redirect_uri が 1 つだけで、かつ
    公式形式 (query / fragment / userinfo / port なし) のときだけ返す。それ以外は None。"""
    values = request.args.getlist("redirect_uri")
    if len(values) != 1 or _redirect_uri_problem(values[0]) is not None:
        return None
    match = _REDIRECT_URI_RE.fullmatch(values[0])
    return f"https://{match.group('host')}{match.group('path')}" if match else None


# アクセスログに記録してよい OAuth エラーコード (RFC 6749 / 7009 / 8707 の固定値)。それ以外は "other"。
_LOGGABLE_OAUTH_ERRORS = frozenset({
    "invalid_request", "invalid_client", "invalid_grant", "unauthorized_client",
    "unsupported_grant_type", "invalid_scope", "invalid_target", "unsupported_token_type",
    "access_denied", "server_error", "temporarily_unavailable",
})
_OAUTH_LOG_PATHS = ("/oauth/token", "/oauth/revoke")


def _oauth_error_tag(resp: Response) -> Optional[str]:
    """token / revoke のエラー応答から error コードだけを取り出す (値・error_description は使わない)。"""
    if request.path not in _OAUTH_LOG_PATHS or resp.status_code < 400:
        return None
    code: Any = None
    if not resp.is_streamed:
        try:
            data = json.loads(resp.get_data(as_text=True))
        except ValueError:
            data = None
        if isinstance(data, dict):
            code = data.get("error")
    return "error=" + (code if isinstance(code, str) and code in _LOGGABLE_OAUTH_ERRORS else "other")


def _login_page(error: Optional[str] = None, status: int = 200) -> Response:
    redirect_host = urlsplit(request.args.get("redirect_uri", "")).hostname or ""
    error_html = f'<p class="err" role="alert">{html.escape(error)}</p>' if error else ""
    if _rt().direct_edit:
        operations = (
            "read_sample、作業フォルダ内のファイルの一覧・読み取り・検索、ジョブの提出・状態確認・一覧・取消"
            "（ジョブはPC側での追加承認なしに自動で開始します。編集モード（edit）は作業フォルダ内のファイルを"
            "直接変更し、取消・失敗しても変更は自動では元に戻りません（終了した編集ジョブの変更は job_revert で"
            "手動で戻せます。後から変わったファイルがあれば何も書きません）。調査モード（research）は相談・設計・調査用で、"
            f"ファイルを変更しません。編集は同時{jobs.MAX_EDIT_JOBS}件、調査は編集と並行して同時"
            f"{jobs.MAX_RESEARCH_JOBS}件まで。ジョブの続き（continue_from）や、モデル・effort・制限時間"
            f"（timeout_min、最大{jobs.TIMEOUT_MIN_MAX}分）の指定もできます。終了していないジョブの続きは予約実行"
            f"（最大{jobs.MAX_SCHEDULED_JOBS}件）になり、前のジョブの終了後に自動で開始します。ジョブの終了待ち"
            f"（job_wait、1回最大{jobs.WAIT_MAX_SEC}秒）もできます。job_get は既定で要約（detail=\"summary\"）を"
            "返し、detail=\"full\" で全文と差分を返します）、外部ソフトの一覧・実行（action_list / action_run。"
            "運用者がこのPCに登録したコマンドやローカルのHTTPサービスを実行し、結果を作業フォルダの"
            f"{jobs.OUTPUTS_DIR} フォルダに保存します。同時{jobs.MAX_ACTION_JOBS}件まで）、"
            "ワーカーのモデルの一覧（model_list。モデル ID・短縮名・既定値）"
        )
    elif _rt().jobs_enabled:
        operations = (
            "read_sample（固定ダミーファイルの読み取り）と、固定ダミープロジェクトのコピーに対する"
            "編集ジョブの提出・状態確認・一覧・取消（ジョブの実行には、このホストでの運用者の承認が別途必要）"
        )
    else:
        operations = "read_sample（固定ダミーファイルの読み取りのみ）"
    if _rt().gpt_enabled:
        operations += ("。AI は Claude と GPT から選べます（GPT は作業フォルダの中だけ書き込める"
                       "サンドボックスでコマンドも実行します")
        if _rt().direct_edit:
            operations += "。調査モードの GPT は読み取り専用のサンドボックスで Web 検索も使います"
        operations += "。GPT は作業フォルダ外のファイルも読めます"
        if _rt().direct_edit and not _rt().gpt_auto_start:
            operations += "。GPT のジョブは、このホストでの運用者の承認後に開始します"
        elif _rt().direct_edit:
            operations += "。GPT のジョブも承認なしで自動開始します"
        operations += "）"
    if _rt().agy_enabled:
        operations += ("。AI として Antigravity CLI（engine=agy、Gemini）も選べます" if _rt().gpt_enabled
                       else "。AI は Claude と Antigravity CLI（engine=agy、Gemini）から選べます")
        operations += "（agy の編集は accept-edits モードでサンドボックス内で動きます"
        if _rt().direct_edit:
            operations += "。調査モードの agy は plan モードでファイルを変更しません"
        operations += "。agy は作業フォルダ外のファイルを読む可能性があります"
        if _rt().direct_edit and not _rt().agy_auto_start:
            operations += "。agy のジョブは、このホストでの運用者の承認後に開始します"
        elif _rt().direct_edit:
            operations += "。agy のジョブも承認なしで自動開始します"
        operations += "）"
    body = (
        "<h1>アクセス許可の本人確認</h1>"
        '<p class="meta">クライアント: 事前登録済みクライアント（Gemini）<br>'
        f"戻り先: {html.escape(redirect_host)}<br>"
        f"許可される操作: {html.escape(operations)}</p>"
        f"{error_html}"
        '<form method="post">'
        '<label>運用者パスワード<input type="password" name="password" '
        'autocomplete="current-password" required></label>'
        '<button type="submit" name="action" value="allow">許可</button>'
        "</form>"
        '<form method="post"><button type="submit" name="action" value="deny">拒否</button></form>'
    )
    return _html(status, body, _rt().login_csp)


def _is_loopback(addr: Optional[str]) -> bool:
    try:
        return ipaddress.ip_address(addr or "").is_loopback
    except ValueError:
        return False


def _authorize_precheck() -> Optional[str]:
    """Authlib に渡す前の厳格チェック。ここで弾いたものはクライアントへリダイレクトしない。"""
    rt = _rt()
    args = request.args
    for key in ("client_id", "redirect_uri", "response_type", "code_challenge",
                "code_challenge_method", "state", "scope", "resource"):
        if len(args.getlist(key)) > 1:
            return f"duplicate parameter: {key}"
    if args.get("client_id") != rt.client.client_id:
        return "unknown client_id"
    if args.get("redirect_uri") not in rt.client.redirect_uris:
        return "redirect_uri is missing or not registered (exact match required)"
    if args.get("response_type") != "code":
        return "response_type must be code"
    if args.get("code_challenge_method") != "S256":
        return "PKCE with code_challenge_method=S256 is required"
    if not PKCE_CHALLENGE_RE.fullmatch(args.get("code_challenge") or ""):
        return "invalid code_challenge"
    resource = args.get("resource")
    if resource is not None and resource != rt.resource:
        return "resource does not match this server"
    return None


def _authenticate_bearer() -> Tuple[Optional[TokenRecord], Optional[str]]:
    header = request.headers.get("Authorization")
    if header is None:
        return None, None
    scheme, _, value = header.strip().partition(" ")
    value = value.strip()
    if scheme.lower() != "bearer" or not value or " " in value:
        return None, "invalid_request"
    rt = _rt()
    record = rt.store.get_access(value)
    if record is None or record.resource != rt.resource or SCOPE not in record.scope.split():
        return None, "invalid_token"
    return record, None


def _unauthorized(error: Optional[str]) -> Response:
    rt = _rt()
    params = []
    if error:
        params.append(f'error="{error}"')
    params.append(f'resource_metadata="{rt.pr_metadata_url}"')
    params.append(f'scope="{SCOPE}"')
    return _json(
        {"error": error or "unauthorized", "error_description": "A valid Bearer token is required"},
        401,
        {"WWW-Authenticate": "Bearer " + ", ".join(params)},
    )


class _ForceHttpsScheme:
    """TLS は運用者のリバースプロキシで終端される前提。公開 URL は常に https なので
    WSGI の url_scheme を https に固定する (Authlib の https 必須チェックを満たすため)。"""

    def __init__(self, wsgi_app: Any) -> None:
        self.wsgi_app = wsgi_app

    def __call__(self, environ: Dict[str, Any], start_response: Any) -> Any:
        environ["wsgi.url_scheme"] = "https"
        return self.wsgi_app(environ, start_response)


# ---------------------------------------------------------------------------
# アプリケーション
# ---------------------------------------------------------------------------

def create_app(config: Config, access_log: bool = True,
               job_manager: Optional[jobs.JobManager] = None, token_path: Optional[Path] = None) -> Flask:
    """job_manager を渡したときだけジョブ用ツールを公開する。ランナーの起動 (start) はここでは行わない。
    token_path を渡したときだけリフレッシュトークンを (ハッシュで) 保存・復元する (main() のみが渡す)。"""
    global _RT
    _RT = build_runtime(config, job_manager, token_path)

    app = Flask(__name__)
    app.config.update(
        MAX_CONTENT_LENGTH=core.MAX_REQUEST_BYTES,
        OAUTH2_TOKEN_EXPIRES_IN={"authorization_code": ACCESS_TOKEN_TTL, "refresh_token": ACCESS_TOKEN_TTL},
        OAUTH2_REFRESH_TOKEN_GENERATOR=True,
    )
    app.wsgi_app = _ForceHttpsScheme(app.wsgi_app)  # type: ignore[method-assign]

    authorization = AuthorizationServer(app, query_client=_query_client, save_token=_save_token)
    authorization.register_grant(CodeGrant, [S256CodeChallenge(required=True)])
    authorization.register_grant(RefreshGrant)
    authorization.register_endpoint(Revocation)

    # token / revoke は共通ロックで直列化する (refresh の期限延長・旧 access 失効と revoke の競合防止)。
    token_lock = threading.Lock()

    @app.before_request
    def _guard() -> Optional[Response]:
        rt = _rt()
        if not _is_loopback(request.remote_addr):
            g.log_reason = "not_loopback"
            return _json({"error": "forbidden"}, 403)
        host = (request.headers.get("Host") or "").strip().lower()
        if host not in rt.allowed_hosts:
            g.log_reason = "bad_host"
            return _json({"error": "invalid host"}, 403)
        origin = request.headers.get("Origin")
        if origin is not None and origin.strip().lower() not in rt.allowed_origins:
            g.log_reason = "bad_origin"
            return _json({"error": "invalid origin"}, 403)
        return None

    @app.after_request
    def _finish(resp: Response) -> Response:
        headers = resp.headers
        headers.setdefault("Cache-Control", "no-store")
        headers.setdefault("X-Content-Type-Options", "nosniff")
        headers.setdefault("X-Frame-Options", "DENY")
        headers.setdefault("Referrer-Policy", "same-origin")
        headers.setdefault("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
        if access_log:
            # メソッド・パス・ステータスと固定タグのみ。クエリ・ヘッダ・ボディ (トークン等)・
            # error_description は記録しない。
            reason = g.get("log_reason")
            tags = [t for t in (f"reason={reason}" if reason else None, _oauth_error_tag(resp)) if t]
            # パスは URL デコード済みで制御文字を含み得るため、JSON 文字列としてエスケープする (改行注入防止)。
            path = json.dumps(request.path, ensure_ascii=True)
            sys.stderr.write(
                f"{time.strftime('%Y-%m-%d %H:%M:%S')} {request.method} {path} {resp.status_code}"
                + "".join(f" {t}" for t in tags) + "\n"
            )
        return resp

    @app.get("/.well-known/oauth-authorization-server")
    def as_metadata() -> Response:
        return _json(_rt().as_metadata)

    @app.get("/.well-known/oauth-protected-resource")
    @app.get("/.well-known/oauth-protected-resource" + MCP_PATH)
    def pr_metadata() -> Response:
        return _json(_rt().pr_metadata)

    @app.route("/oauth/authorize", methods=["GET", "POST"])
    def authorize() -> Response:
        problem = _authorize_precheck()
        if problem:
            return _error_page(400, problem, _requested_official_redirect())
        try:
            grant = authorization.get_consent_grant(end_user=None)
        except OAuth2Error as err:
            return _error_page(400, f"authorization request rejected ({err.error})")

        if request.method == "GET":
            return _login_page()
        if request.form.get("action") == "deny":
            return authorization.create_authorization_response(grant=grant, grant_user=None)

        guard = _rt().guard
        if guard.is_locked():
            return _login_page("試行回数の上限に達しました。時間をおいて再試行してください。", 429)
        if not guard.verify(request.form.get("password", "")):
            return _login_page("パスワードが正しくありません。", 401)
        return authorization.create_authorization_response(grant=grant, grant_user=OPERATOR)

    @app.post("/oauth/token")
    def token() -> Response:
        resources = request.form.getlist("resource")
        if len(resources) > 1 or (resources and resources[0] != _rt().resource):
            return _json({"error": "invalid_target"}, 400)
        with token_lock:
            return authorization.create_token_response()

    @app.post("/oauth/revoke")
    def revoke() -> Response:
        with token_lock:
            return authorization.create_endpoint_response(Revocation.ENDPOINT_NAME)

    @app.route(MCP_PATH, methods=["GET", "POST", "DELETE"])
    def mcp_endpoint() -> Response:
        record, error = _authenticate_bearer()
        if record is None:
            return _unauthorized(error)
        if request.method != "POST":
            return _rpc_reject(405, "Method Not Allowed", {"Allow": "POST"})

        version = request.headers.get("MCP-Protocol-Version")
        if version is not None and version.strip() not in core.SUPPORTED_PROTOCOL_VERSIONS:
            return _rpc_reject(400, "Unsupported MCP-Protocol-Version")
        if (request.mimetype or "") != "application/json":
            return _rpc_reject(415, "Content-Type must be application/json")
        accept = request.headers.get("Accept")
        if accept is not None and not core._accepts_json(accept):
            return _rpc_reject(406, "Accept must allow application/json")

        raw = request.get_data(cache=False)
        try:
            message = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            return _json(core._error(None, core.PARSE_ERROR, "Parse error"), 400)

        status, payload = core.handle_message(message, _rt().methods)
        if payload is None:
            return Response(status=status)
        return _json(payload, status)

    return app


def _redirect_stderr(path_text: str) -> None:
    """標準エラーを path_text へ UTF-8・行バッファで追記するよう置き換える (起動時に 5 MB 超なら .1 へ退避)。
    開けなければ警告を出してコンソールのまま続ける。"""
    path = Path(path_text)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if path.stat().st_size > LOG_ROTATE_BYTES:
                os.replace(path, path.with_name(path.name + ".1"))
        except FileNotFoundError:
            pass
        except OSError as exc:  # 別プロセスが開いている等。退避せずにそのまま追記する
            print(f"[public] log file was not rotated ({type(exc).__name__}); appending to it", file=sys.stderr)
        stream = open(path, "a", encoding="utf-8", errors="backslashreplace", buffering=1)
    except OSError as exc:
        print(f"[public] cannot open log file {path} ({type(exc).__name__}); logging to the console instead",
              file=sys.stderr)
        return
    print(f"[public] logging to {path}", file=sys.stderr)
    sys.stderr = stream
    stream.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [public] ---- starting (pid {os.getpid()}) ----\n")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Authenticated (public) mode of gemini-local-agent-orchestrator. "
                    "Configured only via operator-set environment variables."
    )
    parser.add_argument("--check-config", action="store_true",
                        help="validate environment variables and exit (values are never printed)")
    args = parser.parse_args(argv)

    log_file = (os.environ.get(ENV_LOG_FILE) or "").strip()
    if log_file and not args.check_config:
        _redirect_stderr(log_file)  # 設定エラーも含め、以降の標準エラーはログファイルへ

    config, errors = load_config(os.environ)
    if config is None:
        print("[public] refusing to start. Fix these environment variables (values are not shown):",
              file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 2

    job_manager: Optional[jobs.JobManager] = None
    launcher: Optional[jobs.SubprocessLauncher] = None
    gpt_launcher: Optional[jobs.SubprocessLauncher] = None
    agy_launcher: Optional[jobs.SubprocessLauncher] = None
    if config.jobs_enabled:
        try:
            # Windows / Job Object / seed / Claude Code の実体と --version (版が確認済みの版と違えば警告のみ)
            launcher = jobs.check_environment()
            # GPT 有効時は Codex CLI の実体と --version も確認する (--version が失敗すれば起動しない)
            gpt_launcher = jobs.check_gpt_environment() if config.gpt_enabled else None
            # agy 有効時は Antigravity CLI (MCP_AGY_PATH → PATH 上の agy) の実体と --version も確認する
            agy_launcher = jobs.check_agy_environment() if config.agy_enabled else None
            # 通知 (MCP_NOTIFY_ENABLED=1): powershell.exe と notify.ps1 があることだけを確かめる (ここでは表示しない)
            notifier = jobs.make_toast_notifier() if config.notify_enabled else None
            if not args.check_config:
                job_manager = jobs.JobManager(launcher, workspace_root=config.workspace_root,
                                              gpt_launcher=gpt_launcher, gpt_auto_start=config.gpt_auto_start,
                                              launchers={jobs.ENGINE_AGY: agy_launcher},
                                              agy_auto_start=config.agy_auto_start, notifier=notifier)
                recovered = job_manager.prepare()  # 前回の未完了ジョブは failed (gateway_restarted)。再開しない
                if recovered:
                    print(f"[public] {recovered} unfinished job(s) from the previous run were marked failed "
                          "(gateway_restarted); they are not resumed.", file=sys.stderr)
        except (jobs.JobSetupError, jobs.UnsafeTree, OSError) as exc:
            print(f"[public] refusing to start: edit jobs cannot be enabled: {exc}", file=sys.stderr)
            return 2

    try:
        # リフレッシュトークンの保存・復元は通常起動のときだけ (--check-config ではファイルに触れない)
        app = create_app(config, job_manager=job_manager,
                         token_path=None if args.check_config else REFRESH_TOKENS_FILE)
    except ValueError as exc:
        print(f"[public] invalid configuration: {exc}", file=sys.stderr)
        return 2

    rt = _rt()
    claude_version = (launcher.version if launcher is not None else None) or "version unknown"
    codex_version = (gpt_launcher.version if gpt_launcher is not None else None) or "version unknown"
    agy_version = (agy_launcher.version if agy_launcher is not None else None) or "version unknown"
    models_path = job_manager.models_path if job_manager is not None else jobs.MODELS_FILE
    model_table, models_problem = jobs.read_models(models_path)
    claude_edit_default = jobs.table_defaults(model_table, jobs.ENGINE_CLAUDE, jobs.TASK_EDIT)
    gpt_edit_default = jobs.table_defaults(model_table, jobs.ENGINE_GPT, jobs.TASK_EDIT)
    agy_edit_default = jobs.table_defaults(model_table, jobs.ENGINE_AGY, jobs.TASK_EDIT)
    job_details: List[str] = []
    if config.workspace_root is not None:
        jobs_line = (f"ENABLED, DIRECT EDIT of {config.workspace_root} (Claude Code {claude_version}; "
                     "starts without PC-side approval; changes are not rolled back automatically - "
                     "job_revert undoes a finished edit job on request)")
        if models_problem:
            models_line = (f"  models   : built-in table ({models_path.name} {models_problem}; fix it - it is "
                           "re-read on every job_submit / model_list)")
        elif os.path.isfile(models_path):
            models_line = (f"  models   : {models_path.name} ("
                           + ", ".join(f"{len(model_table[e]['models'])} {e}" for e in jobs.ENGINES)
                           + " models; re-read on every job_submit / model_list)")
        else:
            models_line = (f"  models   : built-in table (create {models_path.name} from models.example.json "
                           "to change it)")
        job_details += [
            f"  job modes: edit (max {jobs.MAX_EDIT_JOBS} at a time) / research (no file changes; max "
            f"{jobs.MAX_RESEARCH_JOBS}, alongside edit); continue_from resumes / hands off; job_list lists jobs",
            "  job models: clients may choose model / effort (ids or aliases; model_list); defaults "
            + jobs.describe_defaults(config.gpt_enabled, model_table, agy=config.agy_enabled),
            models_line,
            f"  scheduling: continue_from an unfinished job / action_run after= (max {jobs.MAX_SCHEDULED_JOBS}); "
            f"job_wait up to {jobs.WAIT_MAX_SEC} s; timeout_min up to {jobs.TIMEOUT_MIN_MAX} min",
        ]
        action_defs, action_errors = actions.load_actions(
            job_manager.actions_path if job_manager is not None else actions.ACTIONS_FILE)
        actions_line = (f"  actions  : {len(action_defs)} registered in {actions.ACTIONS_FILE.name} "
                        f"(max {jobs.MAX_ACTION_JOBS} at a time; output to {jobs.OUTPUTS_DIR}\\<name>\\)")
        if action_errors:
            actions_line += f"; {len(action_errors)} problem(s) - check with action_admin.py list"
        job_details.append(actions_line)
    elif config.jobs_enabled:
        jobs_line = (f"ENABLED (Claude Code {claude_version}, {' / '.join(claude_edit_default)}; "
                     "approve locally with job_admin.py)")
    else:
        jobs_line = "disabled"
    if config.jobs_enabled:
        if not config.gpt_enabled:
            jobs_line += "; GPT worker disabled"
        else:
            jobs_line += (f"; GPT worker ENABLED (engine=gpt: Codex CLI {codex_version}, default "
                          f"{' / '.join(gpt_edit_default)}, edit: workspace-write sandbox, no network")
            if config.workspace_root is not None:
                jobs_line += ", research: read-only sandbox + web search"
            jobs_line += "; its sandbox CAN READ files outside the workspace"
            if config.workspace_root is None:
                jobs_line += ")"
            elif config.gpt_auto_start:
                jobs_line += "; GPT jobs START WITHOUT APPROVAL)"
            else:
                jobs_line += "; GPT jobs need approval with job_admin.py)"
        if not config.agy_enabled:
            jobs_line += "; Antigravity worker disabled"
        else:
            agy_where = ENV_AGY_PATH if (os.environ.get(ENV_AGY_PATH) or "").strip() else "agy on PATH"
            jobs_line += (f"; Antigravity worker ENABLED (engine=agy: Antigravity CLI {agy_version} from {agy_where}, "
                          f"default {' / '.join(agy_edit_default)}, edit: --mode accept-edits --sandbox")
            if config.workspace_root is not None:
                jobs_line += ", research: --mode plan (no writes)"
            jobs_line += "; it MAY READ files outside the workspace"
            if config.workspace_root is None:
                jobs_line += ")"
            elif config.agy_auto_start:
                jobs_line += "; agy jobs START WITHOUT APPROVAL)"
            else:
                jobs_line += "; agy jobs need approval with job_admin.py)"
    if config.jobs_enabled:
        if config.notify_enabled:
            job_details.append(f"  notify   : Windows toast ON (a job waits for approval; a job that took >= "
                               f"{int(jobs.NOTIFY_MIN_SEC)} s succeeded / failed / expired; no instructions, "
                               "reports or paths)")
        else:
            job_details.append("  notify   : off (start-public.ps1 -Notify to enable)")
    summary = [
        f"  issuer   : {config.base_url}",
        f"  resource : {rt.resource}",
        f"  listen   : http://{BIND_HOST}:{config.port}  (expose only through your TLS reverse proxy)",
        f"  redirect URIs registered: {len(config.redirect_uris)}",
        "  edit jobs: " + jobs_line,
        *job_details,
    ]
    if args.check_config:
        print("[public] configuration OK", file=sys.stderr)
        print("\n".join(summary), file=sys.stderr)
        return 0

    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    print(f"[{SERVER_NAME}] public (auth required) mode", file=sys.stderr)
    print("\n".join(summary), file=sys.stderr)
    print("  access tokens and authorization codes are kept in memory only (stopping this process revokes them);",
          file=sys.stderr)
    print(f"  refresh tokens are saved as SHA-256 hashes in .private\\{REFRESH_TOKENS_FILE.name} and stay valid "
          "across restarts until they expire or are revoked", file=sys.stderr)
    print(f"  refresh tokens restored from the previous run: {rt.store.restored}. Ctrl+C to stop.", file=sys.stderr)
    if job_manager is not None:
        job_manager.start()  # ランナーの起動はここだけ (create_app では起動しない)
    try:
        serve(app, host=BIND_HOST, port=config.port, threads=WAITRESS_THREADS, ident=SERVER_NAME,
              max_request_body_size=1024 * 1024)
    except KeyboardInterrupt:
        pass
    except OSError as exc:
        print(f"[public] cannot listen on {BIND_HOST}:{config.port}: {exc}", file=sys.stderr)
        return 1
    finally:
        if job_manager is not None:
            print("[public] stopping jobs (running workers are terminated)...", file=sys.stderr)
            job_manager.shutdown()
    print("[public] stopped. Access tokens are now invalid; saved refresh tokens stay valid until they expire "
          "or are revoked (delete .private\\" + REFRESH_TOKENS_FILE.name + " while stopped to invalidate them).",
          file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
