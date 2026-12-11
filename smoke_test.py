#!/usr/bin/env python3
"""server.py の簡易動作確認。先に別ターミナルで `python server.py` を起動しておくこと。

usage: python smoke_test.py [port]
"""

from __future__ import annotations

import http.client
import json
import sys
from typing import Any, Dict, List, Optional, Tuple

HOST = "127.0.0.1"
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
BASE_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}

_results: List[bool] = []


def request(
    method: str, payload: Any = None, headers: Optional[Dict[str, str]] = None
) -> Tuple[int, Any]:
    hdrs = dict(BASE_HEADERS)
    hdrs.update(headers or {})
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    conn = http.client.HTTPConnection(HOST, PORT, timeout=5)
    try:
        conn.request(method, "/mcp", body=body, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
    finally:
        conn.close()
    return resp.status, (json.loads(data) if data else None)


def rpc(req_id: int, method: str, params: Any = None, headers: Optional[Dict[str, str]] = None):
    msg: Dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        msg["params"] = params
    return request("POST", msg, headers)


def dig(obj: Any, *keys: Any) -> Any:
    for key in keys:
        if isinstance(obj, dict) and key in obj:
            obj = obj[key]
        elif isinstance(obj, list) and isinstance(key, int) and 0 <= key < len(obj):
            obj = obj[key]
        else:
            return None
    return obj


def check(name: str, ok: bool, detail: Any = None) -> None:
    _results.append(ok)
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + ("" if ok or detail is None else f" -> {detail}"))


def main() -> int:
    try:
        status, body = rpc(1, "initialize", {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "smoke-test", "version": "0"},
        })
    except ConnectionError as exc:
        print(f"cannot connect to {HOST}:{PORT} ({exc}). Is server.py running?")
        return 2
    version = dig(body, "result", "protocolVersion")
    check("initialize", status == 200 and version == "2025-06-18"
          and dig(body, "result", "serverInfo", "name") == "gemini-local-agent-orchestrator", (status, body))
    pv = {"MCP-Protocol-Version": version or "2025-06-18"}

    status, body = request("POST", {"jsonrpc": "2.0", "method": "notifications/initialized"}, pv)
    check("notifications/initialized -> 202", status == 202 and body is None, (status, body))

    status, body = rpc(2, "tools/list", {}, pv)
    names = [t.get("name") for t in (dig(body, "result", "tools") or [])]
    check("tools/list == [read_sample]", status == 200 and names == ["read_sample"], (status, body))

    status, body = rpc(3, "tools/call", {"name": "read_sample", "arguments": {}}, pv)
    text = dig(body, "result", "content", 0, "text") or ""
    check("tools/call read_sample", status == 200 and dig(body, "result", "isError") is False
          and "DUMMY SAMPLE FILE" in text, (status, body))
    if text:
        print("    --- read_sample output ---")
        for line in text.splitlines():
            print("    " + line)

    status, body = rpc(4, "tools/call", {"name": "read_sample", "arguments": {"path": "../x"}}, pv)
    check("arguments rejected (-32602)", dig(body, "error", "code") == -32602, (status, body))

    status, body = rpc(5, "tools/call", {"name": "shell", "arguments": {}}, pv)
    check("unknown tool rejected (-32602)", dig(body, "error", "code") == -32602, (status, body))

    status, body = rpc(6, "ping", {}, {**pv, "Origin": "http://evil.example"})
    check("bad Origin -> 403", status == 403, (status, body))

    status, body = rpc(7, "ping", {}, {**pv, "Host": f"evil.example:{PORT}"})
    check("bad Host -> 403", status == 403, (status, body))

    status, body = rpc(8, "ping", {}, {"MCP-Protocol-Version": "1999-01-01"})
    check("unsupported MCP-Protocol-Version -> 400", status == 400, (status, body))

    status, body = request("POST", [{"jsonrpc": "2.0", "id": 9, "method": "ping"}], pv)
    check("batch -> 400", status == 400, (status, body))

    status, body = request("GET", None, pv)
    check("GET -> 405", status == 405, (status, body))

    passed = sum(_results)
    print(f"\n{passed}/{len(_results)} passed")
    return 0 if all(_results) else 1


if __name__ == "__main__":
    sys.exit(main())
