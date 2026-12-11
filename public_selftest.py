#!/usr/bin/env python3
"""公開モード (public_server.py) のインプロセス自己テスト。

* ネットワーク通信なし。実際の環境変数・実シークレットは読まない。
* テスト専用の使い捨てダミー値をメモリ上でのみ生成し、表示・保存はしない。
* Flask のテストクライアントで OAuth フロー全体と /mcp を検証する。

usage: python public_selftest.py
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
import secrets
import shutil
import sys
import tempfile
import time
import warnings
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple
from urllib.parse import parse_qs, urlsplit

import public_server as ps
from authlib.deprecate import AuthlibDeprecationWarning
from public_setup import make_scrypt_hash

BASE = "https://bridge.selftest.invalid"
RESOURCE = BASE + "/mcp"
CLIENT_ID = "selftest-client"

# Google 公式 (https://developers.google.com/connected-apps/mcp/oauth) の redirect ホスト。
# サーバ側の定数とは独立にここで列挙し、3 ホスト x (/r, /a) の 6 パターンを検証する。
# ID はテスト用ダミー。インプロセスで文字列として使うだけで、実際にはアクセスしない。
OFFICIAL_HOSTS = (
    "oauth-redirect.googleusercontent.com",
    "oauth-redirect-sandbox.googleusercontent.com",
    "oauth-redirect-test.googleusercontent.com",
)
DUMMY_ID = "selftest-dummy-id"
OFFICIAL_REDIRECTS = [f"https://{host}/{kind}/{DUMMY_ID}" for host in OFFICIAL_HOSTS for kind in ("r", "a")]
REDIRECT = OFFICIAL_REDIRECTS[0]

# なりすまし・逸脱パターン (すべて起動時の設定検査で拒否されるべきもの)
SPOOFED_REDIRECTS = [
    ("look-alike suffix host", f"https://oauth-redirect.googleusercontent.com.evil.example/r/{DUMMY_ID}"),
    ("subdomain of official host", f"https://evil.oauth-redirect.googleusercontent.com/r/{DUMMY_ID}"),
    ("other googleusercontent host", f"https://oauth-redirect-evil.googleusercontent.com/r/{DUMMY_ID}"),
    ("userinfo trick", f"https://oauth-redirect.googleusercontent.com@evil.example/r/{DUMMY_ID}"),
    ("previously allowed *.google.com", f"https://www.google.com/r/{DUMMY_ID}"),
    ("http scheme", f"http://oauth-redirect.googleusercontent.com/r/{DUMMY_ID}"),
    ("explicit port", f"https://oauth-redirect.googleusercontent.com:443/r/{DUMMY_ID}"),
    ("empty id", "https://oauth-redirect.googleusercontent.com/r/"),
    ("other path prefix", f"https://oauth-redirect.googleusercontent.com/x/{DUMMY_ID}"),
    ("extra path segment", f"https://oauth-redirect.googleusercontent.com/r/{DUMMY_ID}/evil"),
    ("query string", f"https://oauth-redirect.googleusercontent.com/r/{DUMMY_ID}?next=https://evil.example"),
    ("fragment", f"https://oauth-redirect.googleusercontent.com/r/{DUMMY_ID}#evil"),
    ("dot-segment id", "https://oauth-redirect.googleusercontent.com/r/.."),
    ("percent-encoded id", "https://oauth-redirect.googleusercontent.com/r/%2e%2e"),
]

_results: List[bool] = []


def check(name: str, ok: Any, detail: Any = None) -> None:
    _results.append(bool(ok))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + ("" if ok or detail is None else f" -> {detail}"))


def brief(resp: Any) -> Tuple[int, Optional[str]]:
    """失敗時の表示用。ステータスと error コードのみ (トークン等は出さない)。"""
    data = resp.get_json(silent=True)
    return resp.status_code, (data.get("error") if isinstance(data, dict) else None)


def pkce_pair() -> Tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def basic(client_id: str, secret: str) -> Dict[str, str]:
    return {"Authorization": "Basic " + base64.b64encode(f"{client_id}:{secret}".encode()).decode()}


def auth_params(challenge: str, state: str, **override: Optional[str]) -> Dict[str, str]:
    params: Dict[str, Optional[str]] = {
        "response_type": "code",
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT,
        "scope": ps.SCOPE,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "resource": RESOURCE,
    }
    params.update(override)
    return {k: v for k, v in params.items() if v is not None}


def redirect_parts(resp: Any) -> Tuple[str, Dict[str, str]]:
    location = resp.headers.get("Location", "")
    query = {k: v[0] for k, v in parse_qs(urlsplit(location).query).items()}
    return location, query


def check_config_validation(env: Mapping[str, str], client_secret: str) -> None:
    _, errs = ps.load_config({})
    check("empty environment is refused", len(errs) >= 5, len(errs))

    for uri in OFFICIAL_REDIRECTS:
        cfg, errs = ps.load_config({**env, ps.ENV_REDIRECT_URIS: uri})
        check(f"official redirect accepted: {uri}", cfg is not None and cfg.redirect_uris == (uri,), errs)

    for label, uri in SPOOFED_REDIRECTS:
        _, errs = ps.load_config({**env, ps.ENV_REDIRECT_URIS: uri})
        check(f"spoofed redirect refused: {label}", any(e.startswith(ps.ENV_REDIRECT_URIS) for e in errs), errs)

    for label, key, value in [
        ("non-https base URL refused", ps.ENV_BASE_URL, "http://bridge.selftest.invalid"),
        ("local-mode port 8765 refused", ps.ENV_PORT, "8765"),
    ]:
        _, errs = ps.load_config({**env, key: value})
        check(label, any(e.startswith(key) for e in errs), errs)

    _, errs = ps.load_config({**env, ps.ENV_CLIENT_SECRET_SHA256: "not-a-hash-" + client_secret})
    check("config errors do not echo values", bool(errs) and all(client_secret not in e for e in errs))


def check_access_log(log: str, sensitive: List[str]) -> None:
    """stderr に出たアクセスログを検査する。失敗時も値そのものは表示しない。"""
    lines = log.splitlines()
    check("access log captured from stderr", len(lines) >= 20, len(lines))
    for tag in ("not_loopback", "bad_host", "bad_origin"):
        check(f"access log has fixed tag reason={tag}", any(line.endswith(f" 403 reason={tag}") for line in lines))
    for path, status, code in [
        ("/oauth/token", 400, "invalid_grant"),
        ("/oauth/token", 401, "invalid_client"),
        ("/oauth/token", 400, "invalid_target"),
        ("/oauth/revoke", 401, "invalid_client"),
    ]:
        check(f"access log has {path} {status} error={code}",
              any(line.endswith(f'POST "{path}" {status} error={code}') for line in lines))
    check("access log escapes control characters in path (no line injection)",
          not any(line.startswith("INJECTED") for line in lines) and "\\r\\nINJECTED-LINE" in log)
    leaked = [s for s in sensitive if s and s in log]
    check("access log contains no secrets / tokens / codes / state", not leaked, f"{len(leaked)} value(s) leaked")
    check("access log has no query string or error_description", "?" not in log and "error_description" not in log)


def run_flow(config: Any, password: str, client_secret: str) -> List[str]:
    """フローを実行し、ログに出てはならない値 (トークン・コード・PKCE・state) を返す。"""
    app = ps.create_app(config, access_log=True)
    c = app.test_client()
    sensitive: List[str] = []

    # --- メタデータ -----------------------------------------------------------
    r = c.get("/.well-known/oauth-authorization-server", base_url=BASE)
    md = r.get_json(silent=True) or {}
    check("AS metadata (RFC 8414), scopes_supported == [mcp:bridge]",
          r.status_code == 200 and md.get("issuer") == BASE
          and md.get("code_challenge_methods_supported") == ["S256"]
          and md.get("scopes_supported") == ["mcp:bridge"] == [ps.SCOPE]
          and "registration_endpoint" not in md, brief(r))

    r = c.get("/.well-known/oauth-protected-resource/mcp", base_url=BASE)
    md = r.get_json(silent=True) or {}
    check("protected resource metadata (RFC 9728), scope mcp:bridge, resource_name gemini-local-agent-orchestrator",
          r.status_code == 200 and md.get("resource") == RESOURCE
          and md.get("authorization_servers") == [BASE] and md.get("scopes_supported") == ["mcp:bridge"]
          and str(md.get("resource_name", "")).startswith("gemini-local-agent-orchestrator ("), brief(r))

    # --- /mcp は認証必須 ------------------------------------------------------
    rpc_headers = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18"}

    def mcp(token: Optional[str], msg: Any = None, method: str = "POST", **kw: Any) -> Any:
        headers = dict(rpc_headers)
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if method == "GET":
            return c.get("/mcp", base_url=kw.get("base_url", BASE), headers=headers)
        headers.update(kw.get("extra_headers", {}))
        return c.post("/mcp", base_url=kw.get("base_url", BASE), json=msg, headers=headers)

    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    r = mcp(None, ping)
    www = r.headers.get("WWW-Authenticate", "")
    check("/mcp without token -> 401 + resource_metadata + scope=\"mcp:bridge\"",
          r.status_code == 401 and f'resource_metadata="{BASE}/.well-known/oauth-protected-resource/mcp"' in www
          and 'scope="mcp:bridge"' in www, brief(r))
    r = mcp("not-a-real-token", ping)
    check("/mcp with unknown token -> 401 invalid_token",
          r.status_code == 401 and 'error="invalid_token"' in r.headers.get("WWW-Authenticate", ""), brief(r))
    r = mcp(None, ping, base_url="https://evil.example")
    check("bad Host -> 403", r.status_code == 403, brief(r))
    r = mcp(None, ping, extra_headers={"Origin": "https://evil.example"})
    check("bad Origin -> 403", r.status_code == 403, brief(r))
    r = c.get("/.well-known/oauth-authorization-server", base_url=BASE,
              environ_overrides={"REMOTE_ADDR": "192.0.2.10"})
    check("non-loopback peer -> 403", r.status_code == 403, brief(r))
    c.get("/inject%0D%0AINJECTED-LINE", base_url=BASE)  # ログ改行注入の試行 (検査は check_access_log)

    # --- 認可エンドポイントの事前チェック (リダイレクトしないこと) ----------------
    verifier, challenge = pkce_pair()
    state = secrets.token_urlsafe(8)
    for label, override in [
        ("unregistered redirect_uri path", {"redirect_uri": REDIRECT + "/x"}),
        ("official host but unregistered id",
         {"redirect_uri": "https://oauth-redirect.googleusercontent.com/r/other-id"}),
        ("spoofed redirect host", {"redirect_uri": SPOOFED_REDIRECTS[0][1]}),
        ("missing PKCE", {"code_challenge": None, "code_challenge_method": None}),
        ("PKCE plain", {"code_challenge_method": "plain"}),
        ("unknown client_id", {"client_id": "someone-else"}),
        ("wrong resource", {"resource": "https://other.example/mcp"}),
    ]:
        r = c.get("/oauth/authorize", base_url=BASE, query_string=auth_params(challenge, state, **override))
        check(f"authorize rejects {label} without redirect",
              r.status_code == 400 and "Location" not in r.headers, r.status_code)

    statuses = []
    for uri in OFFICIAL_REDIRECTS:
        r = c.get("/oauth/authorize", base_url=BASE, query_string=auth_params(challenge, state, redirect_uri=uri))
        statuses.append(r.status_code)
    check("authorize accepts all 6 registered official redirects (exact match)",
          statuses == [200] * len(OFFICIAL_REDIRECTS), statuses)

    # precheck 失敗画面: 公式形式なら受信ホスト + パスを表示 (登録の bootstrap 用)、それ以外は出さない
    unregistered_official = "https://oauth-redirect.googleusercontent.com/r/other-id"
    r = c.get("/oauth/authorize", base_url=BASE,
              query_string=auth_params(challenge, state, redirect_uri=unregistered_official))
    check("error page shows requested official redirect (host + path)",
          r.status_code == 400 and f"<code>{unregistered_official}</code>".encode() in r.data, r.status_code)
    hidden_statuses, hidden_ok = [], True
    for uri in (unregistered_official + "?leak=canary-q", unregistered_official + "#canary-f",
                SPOOFED_REDIRECTS[0][1]):
        r = c.get("/oauth/authorize", base_url=BASE, query_string=auth_params(challenge, state, redirect_uri=uri))
        hidden_statuses.append(r.status_code)
        hidden_ok = hidden_ok and r.status_code == 400 and b"googleusercontent" not in r.data \
            and b"canary" not in r.data and b"<code>" not in r.data
    check("error page hides non-official / query / fragment redirects", hidden_ok, hidden_statuses)

    r = c.get("/oauth/authorize", base_url=BASE, query_string=auth_params(challenge, state))
    csp = r.headers.get("Content-Security-Policy", "")
    check("authorize GET shows login form",
          r.status_code == 200 and b'name="password"' in r.data and b'name="totp"' not in r.data
          and "form-action" not in csp
          and all(d in csp for d in ("default-src 'none'", "style-src 'unsafe-inline'",
                                     "frame-ancestors 'none'", "base-uri 'none'")),
          r.status_code)

    def login(params: Dict[str, str], pw: str) -> Any:
        return c.post("/oauth/authorize", base_url=BASE, query_string=params,
                      data={"password": pw, "action": "allow"})

    r = c.post("/oauth/authorize", base_url=BASE, query_string=auth_params(challenge, state),
               data={"password": password, "action": "allow"},
               headers={"Origin": "https://evil.example"})
    check("authorize cross-Origin POST -> 403 even with valid credentials",
          r.status_code == 403 and "Location" not in r.headers, r.status_code)

    r = login(auth_params(challenge, state), "wrong-" + password)
    check("wrong password -> no redirect", r.status_code == 401 and "Location" not in r.headers, r.status_code)

    r = c.post("/oauth/authorize", base_url=BASE, query_string=auth_params(challenge, state),
               data={"action": "deny"})
    loc, q = redirect_parts(r)
    check("deny -> access_denied to registered redirect",
          r.status_code == 302 and loc.startswith(REDIRECT + "?") and q.get("error") == "access_denied"
          and q.get("state") == state, r.status_code)

    r = login(auth_params(challenge, state), password)
    loc, q = redirect_parts(r)
    code1 = q.get("code")
    check("correct password (password only) -> code to registered redirect",
          r.status_code == 302 and loc.startswith(REDIRECT + "?") and bool(code1) and q.get("state") == state,
          r.status_code)

    def exchange(code: Optional[str], code_verifier: str, auth: Dict[str, str], **extra: str) -> Any:
        data = {"grant_type": "authorization_code", "code": code or "", "redirect_uri": REDIRECT,
                "code_verifier": code_verifier, "resource": RESOURCE}
        data.update(extra)
        return c.post("/oauth/token", base_url=BASE, data=data, headers=auth)

    r = exchange(code1, pkce_pair()[0], basic(CLIENT_ID, client_secret))
    check("token: wrong code_verifier -> 400", r.status_code == 400, brief(r))
    r = exchange(code1, verifier, basic(CLIENT_ID, client_secret))
    check("token: code is single-use (consumed)", r.status_code == 400, brief(r))

    verifier2, challenge2 = pkce_pair()
    state2 = secrets.token_urlsafe(8)
    r = login(auth_params(challenge2, state2, scope=None, resource=None), password)
    _, q = redirect_parts(r)
    code2 = q.get("code")
    check("consecutive login (no wait, scope/resource omitted) -> code",
          r.status_code == 302 and bool(code2), r.status_code)

    r = exchange(code2, verifier2, basic(CLIENT_ID, "wrong-" + client_secret))
    check("token: wrong client secret -> 401", r.status_code == 401, brief(r))
    r = exchange(code2, verifier2, basic(CLIENT_ID, client_secret), resource="https://other.example/mcp")
    check("token: wrong resource -> invalid_target", brief(r) == (400, "invalid_target"), brief(r))

    # client_secret_post で交換。scope / resource は認可・トークン要求の両方で省略する。
    r = c.post("/oauth/token", base_url=BASE, data={
        "grant_type": "authorization_code", "code": code2 or "", "redirect_uri": REDIRECT,
        "code_verifier": verifier2, "client_id": CLIENT_ID, "client_secret": client_secret})
    tok = r.get_json(silent=True) or {}
    access1, refresh1 = tok.get("access_token"), tok.get("refresh_token")
    check("token: client_secret_post, scope/resource omitted -> success (access + refresh)",
          r.status_code == 200 and bool(access1) and bool(refresh1)
          and str(tok.get("token_type", "")).lower() == "bearer"
          and tok.get("expires_in") == ps.ACCESS_TOKEN_TTL and tok.get("scope") == ps.SCOPE, brief(r))

    # --- 認証済み MCP ---------------------------------------------------------
    r = mcp(access1, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                      "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                 "clientInfo": {"name": "selftest", "version": "0"}}})
    init = (r.get_json(silent=True) or {}).get("result", {})
    check("/mcp initialize with token (serverInfo.name == gemini-local-agent-orchestrator)", r.status_code == 200
          and init.get("protocolVersion") == "2025-06-18"
          and (init.get("serverInfo") or {}).get("name") == "gemini-local-agent-orchestrator" == ps.SERVER_NAME,
          brief(r))
    r = mcp(access1, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    tools = [t.get("name") for t in ((r.get_json(silent=True) or {}).get("result", {}).get("tools") or [])]
    check("/mcp tools/list == [read_sample]", r.status_code == 200 and tools == ["read_sample"], brief(r))
    r = mcp(access1, {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                      "params": {"name": "read_sample", "arguments": {}}})
    result = (r.get_json(silent=True) or {}).get("result", {})
    text = ((result.get("content") or [{}])[0]).get("text", "")
    check("/mcp tools/call read_sample", r.status_code == 200 and result.get("isError") is False
          and "DUMMY SAMPLE FILE" in text, brief(r))
    r = mcp(access1, {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                      "params": {"name": "read_sample", "arguments": {"path": "../x"}}})
    check("/mcp arguments still rejected", (r.get_json(silent=True) or {}).get("error", {}).get("code") == -32602,
          brief(r))
    r = mcp(access1, method="GET")
    check("/mcp GET with token -> 405", r.status_code == 405, brief(r))

    # --- リフレッシュ (非回転: Google Persistent Linking) ------------------------
    # コード交換を client_secret_post にしたため、こちらは client_secret_basic の成功経路を確認する。
    def refresh_with(token_value: Optional[str]) -> Any:
        return c.post("/oauth/token", base_url=BASE, data={
            "grant_type": "refresh_token", "refresh_token": token_value or "", "resource": RESOURCE},
            headers=basic(CLIENT_ID, client_secret))

    store = ps._rt().store
    aged = store.get_refresh(refresh1 or "")
    if aged is not None:
        aged.refresh_expires_at = time.time() + 60  # 期限が近づいた状態を模擬 (延長の確認用)

    r = refresh_with(refresh1)
    tok = r.get_json(silent=True) or {}
    access2 = tok.get("access_token")
    check("refresh (client_secret_basic) -> new access, same refresh_token returned",
          r.status_code == 200 and bool(access2) and access2 != access1
          and tok.get("refresh_token") == refresh1, brief(r))
    renewed = store.get_refresh(refresh1 or "")
    check("refresh token expiry extended to now + 7 days",
          renewed is not None and renewed.refresh_expires_at >= time.time() + ps.REFRESH_TOKEN_TTL - 60)
    r = mcp(access1, ping)
    check("old access token invalid after refresh", r.status_code == 401, brief(r))
    r = mcp(access2, ping)
    check("new access token works", r.status_code == 200, brief(r))

    r = refresh_with(refresh1)
    tok = r.get_json(silent=True) or {}
    access3 = tok.get("access_token")
    check("refresh token reuse succeeds (same value returned, new access)",
          r.status_code == 200 and bool(access3) and access3 not in (access1, access2)
          and tok.get("refresh_token") == refresh1, brief(r))

    # --- 失効 (RFC 7009。明示 revoke は組ごと失効) --------------------------------
    r = c.post("/oauth/revoke", base_url=BASE, data={"token": access3 or ""})
    check("revoke without client auth -> 401", r.status_code == 401, brief(r))
    r = c.post("/oauth/revoke", base_url=BASE, data={"token": access3 or "", "token_type_hint": "access_token"},
               headers=basic(CLIENT_ID, client_secret))
    check("revoke with client auth -> 200", r.status_code == 200, brief(r))
    r = mcp(access3, ping)
    check("revoked access token -> 401", r.status_code == 401, brief(r))
    r = refresh_with(refresh1)
    check("refresh token of revoked pair -> 400", r.status_code == 400, brief(r))

    # --- ロックアウト ----------------------------------------------------------
    # 本人確認の成功で失敗回数はクリア済み (最初のパスワード誤りは数えない)。
    # 誤パスワード 5 回で上限 (5) に達し、正しいパスワードでも 429 になる。
    wrong_statuses = [login(auth_params(challenge2, state2), "wrong-" + password).status_code
                      for _ in range(5)]
    check("5 wrong passwords after success reset -> each 401", wrong_statuses == [401] * 5, wrong_statuses)
    r = login(auth_params(challenge2, state2), password)
    check("lockout after 5 wrong passwords -> 429 even with correct password",
          r.status_code == 429 and "Location" not in r.headers, r.status_code)

    sensitive.extend(v for v in (verifier, challenge, state, verifier2, challenge2, state2,
                                 code1, code2, access1, refresh1, access2, access3) if v)
    return sensitive


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _persistence_cases(tmp: Path, log: io.StringIO, config: Any, password: str, client_secret: str,
                       sensitive: List[str]) -> None:
    path = tmp / ".private" / "refresh-tokens.json"  # 親フォルダも無い状態から始める

    def start(token_path: Optional[Path]) -> Any:
        return ps.create_app(config, access_log=False, token_path=token_path).test_client()

    def saved_tokens() -> List[Any]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        return list(data.get("tokens") or []) if isinstance(data, dict) else []

    def refresh(c: Any, token: Optional[str]) -> Any:
        return c.post("/oauth/token", base_url=BASE, headers=basic(CLIENT_ID, client_secret), data={
            "grant_type": "refresh_token", "refresh_token": token or "", "resource": RESOURCE})

    def ping(c: Any, token: Optional[str]) -> Any:
        return c.post("/mcp", base_url=BASE, json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                      headers={"Authorization": f"Bearer {token or 'none'}", "Accept": "application/json",
                               "MCP-Protocol-Version": "2025-06-18"})

    def issue(store: Any, refresh_token: Optional[str] = None) -> str:
        token = refresh_token or secrets.token_urlsafe(32)
        store.put_token({"access_token": secrets.token_urlsafe(32), "refresh_token": token, "expires_in": 3600},
                        client_id=CLIENT_ID, user_id=ps.OPERATOR.id, scope=ps.SCOPE, resource=RESOURCE)
        return token

    # --- 既定はメモリのみ -------------------------------------------------------------
    ps.create_app(config, access_log=False)
    default_store = ps._rt().store
    mem = ps.TokenStore()
    mem_token = issue(mem)
    mem_record = mem.get_refresh(mem_token)
    if mem_record is not None:
        mem.revoke(mem_record)
    check("create_app without token_path / TokenStore() without a path: memory only (no file), put_token and "
          "revoke still work",
          default_store._path is None and default_store.restored == 0 and mem._path is None
          and mem_record is not None and mem.get_refresh(mem_token) is None and not any(tmp.iterdir()))
    check("main() uses .private\\refresh-tokens.json next to public_server.py",
          ps.REFRESH_TOKENS_FILE == ps.core.BASE_DIR / ".private" / "refresh-tokens.json")

    # --- 保存: 認可コード交換で発行されたリフレッシュトークン ---------------------------------------
    c = start(path)
    check("token_path without a saved file: nothing restored, no file until a refresh token is issued",
          ps._rt().store.restored == 0 and not path.exists())
    verifier, challenge = pkce_pair()
    state = secrets.token_urlsafe(8)
    r = c.post("/oauth/authorize", base_url=BASE, query_string=auth_params(challenge, state),
               data={"password": password, "action": "allow"})
    code = redirect_parts(r)[1].get("code")
    r = c.post("/oauth/token", base_url=BASE, headers=basic(CLIENT_ID, client_secret), data={
        "grant_type": "authorization_code", "code": code or "", "redirect_uri": REDIRECT,
        "code_verifier": verifier, "resource": RESOURCE})
    tok = r.get_json(silent=True) or {}
    access1, refresh1 = tok.get("access_token"), tok.get("refresh_token")
    sensitive.extend(v for v in (verifier, challenge, state, code, access1, refresh1) if v)
    raw = path.read_text(encoding="utf-8") if path.is_file() else ""
    entries = saved_tokens()
    entry = entries[0] if entries and isinstance(entries[0], dict) else {}
    check("after the code exchange the refresh token is saved as a SHA-256 hash with client_id / resource / "
          "expiry only (no plain refresh token, access token or code in the file)",
          r.status_code == 200 and bool(refresh1) and len(entries) == 1
          and entry.get("refresh_hash") == _sha(str(refresh1)) and entry.get("client_id") == CLIENT_ID
          and entry.get("resource") == RESOURCE and entry.get("user_id") == ps.OPERATOR.id
          and set(entry) == {"refresh_hash", "client_id", "user_id", "scope", "resource", "issued_at",
                             "refresh_expires_at"}
          and float(entry.get("refresh_expires_at") or 0) >= time.time() + ps.REFRESH_TOKEN_TTL - 60
          and all(v not in raw for v in (refresh1, access1, code) if v), (brief(r), len(entries), sorted(entry)))

    # --- 復元: 新しいインスタンス (再起動) でリフレッシュできる --------------------------------------
    c = start(path)
    restored = ps._rt().store.restored
    old_access = ping(c, access1).status_code
    r = refresh(c, refresh1)
    tok = r.get_json(silent=True) or {}
    access2 = tok.get("access_token")
    sensitive.extend(v for v in (access2,) if v)
    check("restart (new TokenStore on the same file): the refresh token is restored, the old access token is not; "
          "refresh succeeds (same refresh_token, new working access token); still 1 saved entry",
          restored == 1 and old_access == 401 and r.status_code == 200 and bool(access2) and access2 != access1
          and tok.get("refresh_token") == refresh1 and ping(c, access2).status_code == 200
          and len(saved_tokens()) == 1, (restored, old_access, brief(r)))

    # --- revoke で削除 -------------------------------------------------------------------
    r = c.post("/oauth/revoke", base_url=BASE, data={"token": refresh1 or "", "token_type_hint": "refresh_token"},
               headers=basic(CLIENT_ID, client_secret))
    after_revoke = saved_tokens()
    revoked_access = ping(c, access2).status_code
    c = start(path)
    restored = ps._rt().store.restored
    r2 = refresh(c, refresh1)
    check("revoke deletes the saved refresh token: 0 entries in the file, the pair's access token is invalid, a "
          "restart restores nothing and refresh -> 400",
          r.status_code == 200 and path.is_file() and after_revoke == [] and revoked_access == 401
          and restored == 0 and r2.status_code == 400, (r.status_code, len(after_revoke), restored, brief(r2)))

    # --- 復元しないもの: 期限切れ・別 client_id・別 resource・別ユーザー・旧スコープ・不正な形 -------------------
    now = time.time()
    names = ("valid", "expired", "client", "resource", "user", "oldscope")
    plain = {name: secrets.token_urlsafe(32) for name in names}
    sensitive.extend(plain.values())

    def entry_for(token: str, **override: Any) -> Dict[str, Any]:
        item: Dict[str, Any] = {"refresh_hash": _sha(token), "client_id": CLIENT_ID, "user_id": ps.OPERATOR.id,
                                "scope": ps.SCOPE, "resource": RESOURCE, "issued_at": now - 10,
                                "refresh_expires_at": now + 3600}
        item.update(override)
        return item

    path.write_text(json.dumps({"version": 1, "tokens": [
        entry_for(plain["valid"]),
        entry_for(plain["expired"], refresh_expires_at=now - 1),
        entry_for(plain["client"], client_id="someone-else"),
        entry_for(plain["resource"], resource="https://other.example/mcp"),
        entry_for(plain["user"], user_id="intruder"),
        entry_for(plain["oldscope"], scope="mcp:read_sample"),   # 改名前のスコープで発行されたもの
        entry_for(secrets.token_urlsafe(8), refresh_hash="not-a-sha256"),
        entry_for(secrets.token_urlsafe(8), refresh_expires_at="tomorrow"),
        "not-an-object",
    ]}), encoding="utf-8")
    other_client = ps.TokenStore(path, client_id="someone-else-entirely", resource=RESOURCE)
    store = ps.TokenStore(path, client_id=CLIENT_ID, resource=RESOURCE)
    valid = store.get_refresh(plain["valid"])
    check("restore keeps only unexpired entries for the same client_id / resource / operator / scope (expired, "
          "other client_id, other resource, other user, old scope mcp:read_sample, malformed -> ignored); restored "
          "records have no access token",
          store.restored == 1 and other_client.restored == 0 and valid is not None and valid.access_hash == ""
          and valid.access_expires_at == 0
          and all(store.get_refresh(plain[n]) is None for n in names[1:]), store.restored)
    new_token = issue(store)
    hashes = {e.get("refresh_hash") for e in saved_tokens() if isinstance(e, dict)}
    check("the next save writes only the restored + newly issued tokens (ignored entries are dropped)",
          hashes == {_sha(plain["valid"]), _sha(new_token)}, len(hashes))

    # --- 壊れたファイルは無視 -------------------------------------------------------------------
    broken_cases = [b"{not json", b"[]", b"null", json.dumps({"version": 2, "tokens": []}).encode(),
                    json.dumps({"version": 1, "tokens": "x"}).encode(), b"\xff\xfe\x00\x01",
                    b" " * (ps.REFRESH_STORE_MAX_BYTES + 1)]
    outcomes: List[Any] = []
    last: Any = None
    for data in broken_cases:
        path.write_bytes(data)
        try:
            last = ps.TokenStore(path, client_id=CLIENT_ID, resource=RESOURCE)
            outcomes.append(last.restored == 0)
        except Exception as exc:  # noqa: BLE001 - 例外が出たら失敗として報告する
            outcomes.append(type(exc).__name__)
    check("broken / unsupported / oversized token files are ignored (no exception, nothing restored)",
          all(o is True for o in outcomes), outcomes)
    if last is not None:
        issue(last)
    check("after a broken file the next save writes a valid file again",
          len(saved_tokens()) == 1 and json.loads(path.read_text(encoding="utf-8")).get("version") == 1)

    # --- 件数の上限 -----------------------------------------------------------------------
    path.unlink()
    capped = ps.TokenStore(path, client_id=CLIENT_ID, resource=RESOURCE)
    for _ in range(ps.REFRESH_STORE_MAX + 5):
        issue(capped)
    check(f"at most {ps.REFRESH_STORE_MAX} refresh tokens are saved", len(saved_tokens()) == ps.REFRESH_STORE_MAX,
          len(saved_tokens()))

    # --- 保存に失敗してもログだけ (メモリ上では使える) --------------------------------------------------
    blocker = tmp / "blocker"
    blocker.write_text("not a folder\n", encoding="utf-8")
    bad_path = blocker / "refresh-tokens.json"
    failing = ps.TokenStore(bad_path, client_id=CLIENT_ID, resource=RESOURCE)
    mark = len(log.getvalue())
    kept = issue(failing)
    check("a save failure is only logged; the refresh token still works in memory",
          failing.get_refresh(kept) is not None and "could not be saved" in log.getvalue()[mark:]
          and not bad_path.exists())


def check_refresh_persistence(config: Any, password: str, client_secret: str) -> None:
    """TokenStore(path) / create_app(token_path=...) によるリフレッシュトークンの保存・復元。
    一時フォルダだけを使い、実際の .private\\refresh-tokens.json には触れない。"""
    tmp = Path(tempfile.mkdtemp(prefix="public-selftest-tokens-"))
    log = io.StringIO()
    sensitive: List[str] = []
    try:
        with contextlib.redirect_stderr(log):
            _persistence_cases(tmp, log, config, password, client_secret, sensitive)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    leaked = [s for s in sensitive if s and s in log.getvalue()]
    check("token persistence: logs contain no tokens / codes", not leaked, f"{len(leaked)} value(s) leaked")


def main() -> int:
    password = secrets.token_urlsafe(24)
    client_secret = secrets.token_urlsafe(32)
    env = {
        ps.ENV_BASE_URL: BASE,
        ps.ENV_CLIENT_ID: CLIENT_ID,
        ps.ENV_CLIENT_SECRET_SHA256: hashlib.sha256(client_secret.encode()).hexdigest(),
        ps.ENV_REDIRECT_URIS: " ".join(OFFICIAL_REDIRECTS),
        ps.ENV_PASSWORD: make_scrypt_hash(password, n=2**14),
    }

    config, errors = ps.load_config(env)
    check("load_config accepts valid dummy config (6 official redirects)",
          config is not None and not errors and len(config.redirect_uris) == len(OFFICIAL_REDIRECTS), errors)
    if config is None:
        return 1

    check_config_validation(env, client_secret)

    log_buffer = io.StringIO()
    with warnings.catch_warnings(record=True) as caught, contextlib.redirect_stderr(log_buffer):
        warnings.simplefilter("always")
        sensitive = run_flow(config, password, client_secret)
    deprecations = sorted({str(w.message).splitlines()[0] for w in caught
                           if issubclass(w.category, AuthlibDeprecationWarning)})
    check("no Authlib deprecation warnings during the flow", not deprecations, deprecations)

    sensitive += [password, client_secret, env[ps.ENV_CLIENT_SECRET_SHA256], env[ps.ENV_PASSWORD]]
    check_access_log(log_buffer.getvalue(), sensitive)
    # ログインの失敗回数 (run_flow のロックアウト) は create_app ごとに新しい LoginGuard になるので影響しない
    check_refresh_persistence(config, password, client_secret)

    passed = sum(_results)
    print(f"\n{passed}/{len(_results)} passed")
    return 0 if all(_results) else 1


if __name__ == "__main__":
    sys.exit(main())
