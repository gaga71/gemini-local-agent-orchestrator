#!/usr/bin/env python3
"""検証用の最小 Streamable HTTP MCP サーバ (認証前段階 / ローカル専用)。

* 提供ツールは read_sample() のみ。コード内で固定したダミーファイルを返すだけ。
* 127.0.0.1 にのみ bind。Host / Origin ヘッダを検証 (DNS rebinding 対策)。
* 任意パス指定・shell 実行・外部通信は一切なし。
* 認証なし。外部公開・ポート転送・トンネル経由の公開は禁止。

Python 標準ライブラリのみで動作する。
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import socket
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

SERVER_NAME = "gemini-local-agent-orchestrator"
SERVER_VERSION = "0.1.0"

BIND_HOST = "127.0.0.1"  # 意図的に固定 (変更用オプションは提供しない)
DEFAULT_PORT = 8765
MCP_PATH = "/mcp"

# 先頭が最新。クライアント要求がこの中にあればそれを、なければ最新を返す。
SUPPORTED_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
LATEST_PROTOCOL_VERSION = SUPPORTED_PROTOCOL_VERSIONS[0]

MAX_REQUEST_BYTES = 64 * 1024
MAX_SAMPLE_BYTES = 64 * 1024
SOCKET_TIMEOUT_SEC = 15

# 読み取り対象はこの 1 ファイルのみ。外部入力からこのパスを変える経路はない。
BASE_DIR = Path(__file__).resolve().parent
SAMPLE_FILE = BASE_DIR / "sample_data" / "sample.txt"

# JSON-RPC error codes
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

READ_SAMPLE_TOOL: Dict[str, Any] = {
    "name": "read_sample",
    "title": "Read sample",
    "description": (
        "Return the contents of a fixed dummy sample file bundled with this "
        "local verification server. Takes no arguments."
    ),
    "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    "annotations": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
}


class JsonRpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class SampleUnavailable(Exception):
    pass


# ---------------------------------------------------------------------------
# Tool implementation
# ---------------------------------------------------------------------------

def read_sample_text() -> str:
    """固定ダミーファイルを読む。シンボリックリンク/ジャンクション等で
    固定位置以外を指している場合は読まずに拒否する。"""
    try:
        resolved = SAMPLE_FILE.resolve(strict=True)
    except OSError as exc:
        raise SampleUnavailable("sample file not found") from exc
    if resolved != SAMPLE_FILE or not resolved.is_file():
        raise SampleUnavailable("sample file is not a regular file at the fixed location")
    with resolved.open("rb") as f:
        data = f.read(MAX_SAMPLE_BYTES + 1)
    if len(data) > MAX_SAMPLE_BYTES:
        raise SampleUnavailable("sample file exceeds size limit")
    return data.decode("utf-8")


# ---------------------------------------------------------------------------
# MCP method handlers
# ---------------------------------------------------------------------------

def _initialize(params: Dict[str, Any]) -> Dict[str, Any]:
    requested = params.get("protocolVersion")
    version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else LATEST_PROTOCOL_VERSION
    return {
        "protocolVersion": version,
        "capabilities": {"tools": {"listChanged": False}},
        "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        "instructions": "Local verification server. Only read_sample() is available.",
    }


def _ping(params: Dict[str, Any]) -> Dict[str, Any]:
    return {}


def _tools_list(params: Dict[str, Any]) -> Dict[str, Any]:
    return {"tools": [READ_SAMPLE_TOOL]}


def _tools_call(params: Dict[str, Any]) -> Dict[str, Any]:
    if params.get("name") != "read_sample":
        raise JsonRpcError(INVALID_PARAMS, "Unknown tool")
    arguments = params.get("arguments")
    if arguments is None:
        arguments = {}
    # パス等を受け取る余地を残さないため、引数は一切受け付けない。
    if not isinstance(arguments, dict) or arguments:
        raise JsonRpcError(INVALID_PARAMS, "read_sample takes no arguments")
    try:
        text = read_sample_text()
    except (SampleUnavailable, OSError, UnicodeDecodeError) as exc:
        sys.stderr.write(f"read_sample failed: {exc!r}\n")
        return {
            "content": [{"type": "text", "text": "read_sample failed: sample file unavailable"}],
            "isError": True,
        }
    return {"content": [{"type": "text", "text": text}], "isError": False}


METHODS: Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]] = {
    "initialize": _initialize,
    "ping": _ping,
    "tools/list": _tools_list,
    "tools/call": _tools_call,
}


def _error(req_id: Any, code: int, message: str) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def handle_message(
    msg: Any,
    methods: Optional[Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]]] = None,
) -> Tuple[int, Optional[Dict[str, Any]]]:
    """JSON-RPC メッセージ 1 件を処理し (HTTP status, 応答 body or None) を返す。
    methods を省略するとこのモジュールの METHODS (read_sample のみ) を使う。"""
    if isinstance(msg, list):
        return 400, _error(None, INVALID_REQUEST, "Batch requests are not supported")
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        return 400, _error(None, INVALID_REQUEST, "Invalid JSON-RPC 2.0 message")

    if "method" not in msg:
        # クライアントからの response。本サーバはクライアントへ request を送らないので受理のみ。
        if "id" in msg and ("result" in msg or "error" in msg):
            return 202, None
        return 400, _error(None, INVALID_REQUEST, "Invalid JSON-RPC 2.0 message")

    method = msg["method"]
    if not isinstance(method, str):
        return 400, _error(None, INVALID_REQUEST, "method must be a string")

    if "id" not in msg:
        # notification (notifications/initialized 等)。処理不要なので 202 のみ返す。
        return 202, None

    req_id = msg["id"]
    if isinstance(req_id, bool) or not isinstance(req_id, (str, int)):
        return 400, _error(None, INVALID_REQUEST, "id must be a string or integer")

    params = msg.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        return 200, _error(req_id, INVALID_PARAMS, "params must be an object")

    handler = (METHODS if methods is None else methods).get(method)
    if handler is None:
        return 200, _error(req_id, METHOD_NOT_FOUND, "Method not found")

    try:
        result = handler(params)
    except JsonRpcError as exc:
        return 200, _error(req_id, exc.code, exc.message)
    except Exception as exc:  # noqa: BLE001 - 内部情報はクライアントへ返さない
        sys.stderr.write(f"internal error in {method}: {exc!r}\n")
        return 200, _error(req_id, INTERNAL_ERROR, "Internal error")
    return 200, {"jsonrpc": "2.0", "id": req_id, "result": result}


# ---------------------------------------------------------------------------
# HTTP layer
# ---------------------------------------------------------------------------

def _accepts_json(accept: str) -> bool:
    for part in accept.split(","):
        media_type = part.split(";", 1)[0].strip().lower()
        if media_type in ("application/json", "application/*", "*/*"):
            return True
    return False


class McpRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = SOCKET_TIMEOUT_SEC

    def version_string(self) -> str:
        return SERVER_NAME

    # --- response helpers -------------------------------------------------

    def _send(
        self,
        status: int,
        payload: Optional[Dict[str, Any]],
        headers: Optional[Dict[str, str]] = None,
    ) -> None:
        body = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        if payload is not None:
            self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _content_length(self) -> Optional[int]:
        values = self.headers.get_all("Content-Length") or []
        if len(values) != 1:
            return None
        value = values[0].strip()
        if not value or len(value) > 10 or any(ch not in "0123456789" for ch in value):
            return None
        return int(value)

    def _drain_body(self) -> None:
        """拒否時も小さいボディは読み捨てる (未読データ残りによる RST で応答が消えるのを防ぐ)。"""
        if self.headers.get("Transfer-Encoding") is not None:
            return
        length = self._content_length()
        if length is not None and 0 < length <= MAX_REQUEST_BYTES:
            try:
                self.rfile.read(length)
            except OSError:
                pass

    def _reject(
        self,
        status: int,
        message: str,
        headers: Optional[Dict[str, str]] = None,
        drain: bool = True,
    ) -> None:
        if drain:
            self._drain_body()
        self.close_connection = True
        self._send(status, _error(None, INVALID_REQUEST, message), headers)

    # --- security checks --------------------------------------------------

    def _guard(self) -> bool:
        try:
            peer_ok = ipaddress.ip_address(self.client_address[0]).is_loopback
        except ValueError:
            peer_ok = False
        if not peer_ok:
            self._reject(403, "Forbidden")
            return False

        hosts = self.headers.get_all("Host") or []
        if len(hosts) != 1 or hosts[0].strip().lower() not in self.server.allowed_hosts:  # type: ignore[attr-defined]
            self._reject(403, "Invalid Host header")
            return False

        # Origin なし (CLI 等の非ブラウザクライアント) は許可。ある場合は完全一致のみ許可。
        origins = self.headers.get_all("Origin") or []
        if len(origins) > 1 or (
            origins and origins[0].strip().lower() not in self.server.allowed_origins  # type: ignore[attr-defined]
        ):
            self._reject(403, "Invalid Origin header")
            return False

        if self.path != MCP_PATH:
            self._reject(404, "Not Found")
            return False
        return True

    # --- HTTP methods -----------------------------------------------------

    def do_POST(self) -> None:
        if not self._guard():
            return

        version = self.headers.get("MCP-Protocol-Version")
        if version is not None and version.strip() not in SUPPORTED_PROTOCOL_VERSIONS:
            self._reject(400, "Unsupported MCP-Protocol-Version")
            return

        content_type = self.headers.get("Content-Type", "")
        if content_type.split(";", 1)[0].strip().lower() != "application/json":
            self._reject(415, "Content-Type must be application/json")
            return

        accept = self.headers.get("Accept")
        if accept is not None and not _accepts_json(accept):
            self._reject(406, "Accept must allow application/json")
            return

        if self.headers.get("Transfer-Encoding") is not None:
            self._reject(411, "Transfer-Encoding is not supported; send Content-Length")
            return
        length = self._content_length()
        if length is None:
            self._reject(411, "A valid Content-Length is required")
            return
        if length > MAX_REQUEST_BYTES:
            self._reject(413, "Request body too large", drain=False)
            return

        raw = self.rfile.read(length)
        if len(raw) != length:
            self._reject(400, "Incomplete request body", drain=False)
            return

        try:
            message = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            self._send(400, _error(None, PARSE_ERROR, "Parse error"))
            return

        status, payload = handle_message(message)
        self._send(status, payload)

    def _method_not_allowed(self) -> None:
        if self._guard():
            self._reject(405, "Method Not Allowed", {"Allow": "POST"})

    def do_GET(self) -> None:
        # サーバ→クライアントの SSE ストリームは提供しない (仕様上 405 で可)。
        self._method_not_allowed()

    def do_DELETE(self) -> None:
        # セッションを発行しないステートレス構成のため、セッション終了も不要。
        self._method_not_allowed()


class LocalOnlyHTTPServer(ThreadingHTTPServer):
    # Windows の SO_REUSEADDR は他プロセスによる同一ポート bind を許してしまうため無効化。
    allow_reuse_address = False
    daemon_threads = True

    def __init__(self, port: int) -> None:
        super().__init__((BIND_HOST, port), McpRequestHandler)
        bound_port = self.server_address[1]
        self.allowed_hosts = frozenset({f"127.0.0.1:{bound_port}", f"localhost:{bound_port}"})
        self.allowed_origins = frozenset(
            {f"http://127.0.0.1:{bound_port}", f"http://localhost:{bound_port}"}
        )

    def server_bind(self) -> None:
        exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)  # Windows のみ
        if exclusive is not None:
            self.socket.setsockopt(socket.SOL_SOCKET, exclusive, 1)
        super().server_bind()


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Local-only Streamable HTTP MCP verification server (read_sample only)."
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"listen port on {BIND_HOST} (default: {DEFAULT_PORT})",
    )
    args = parser.parse_args(argv)
    if not 1024 <= args.port <= 65535:
        parser.error("--port must be between 1024 and 65535")

    try:
        read_sample_text()
    except (SampleUnavailable, OSError, UnicodeDecodeError) as exc:
        print(f"warning: sample file check failed: {exc}", file=sys.stderr)

    try:
        server = LocalOnlyHTTPServer(args.port)
    except OSError as exc:
        print(f"error: cannot listen on {BIND_HOST}:{args.port}: {exc}", file=sys.stderr)
        return 1

    print(f"[{SERVER_NAME}] MCP endpoint: http://{BIND_HOST}:{args.port}{MCP_PATH}", file=sys.stderr)
    print("  local verification only, NO AUTH - do not expose publicly. Ctrl+C to stop.", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("stopping...", file=sys.stderr)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
