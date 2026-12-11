#!/usr/bin/env python3
r"""運用者がローカルに登録したアクション (CLI ツール / ローカル HTTP サービス / ローカル MCP サーバーの 1 ツール) の
定義・検証と起動情報の組み立て。

定義ファイルは actions.json。登録・変更は action_admin.py (または手編集) だけで行い、MCP からは変更できない。

    {"version": 1, "actions": {"<name>": {...}}}

* cli  : argv をそのまま起動する (shell は使わない。argv[0] は絶対パス必須で、相対パスや裸のコマンド名は拒否)。
         cwd を省略すると作業フォルダ。env は os.environ から MCP_* と秘密らしい名前 (大文字にして API_KEY / SECRET /
         TOKEN / PASSWORD / CREDENTIAL / PRIVATE_KEY / AUTH を含むもの、および名前全体が PAT か _PAT で終わるもの。
         PATH / PATHEXT は残る) を除いたものに定義の env を上書きする (定義の env で明示したキーは除外しない)。
         stdin: true なら text を UTF-8 で標準入力へ渡す。http の子プロセスも同じ規則の env で起動する。
* http : http://127.0.0.1 / http://localhost のサービスへ 1 回リクエストする。送信は子プロセス
         (python -X utf8 actions.py run-http <run.json>) が行うので、ジョブ側からは CLI と同じに扱える。
         response "file" なら応答本文を出力ファイルへ保存し、"text" なら標準出力へ出す。
* mcp  : stdio の MCP サーバー (server.argv を shell なしで起動。server.argv[0] は絶対パス必須。cwd を省略すると作業フォルダ、env は cli と同じ
         規則) の決まった 1 ツール (tool) を、arguments を引数にして 1 回呼ぶ。呼び出しは子プロセス
         (python -X utf8 actions.py run-mcp <run.json>) が行う: initialize (クライアントの capabilities は {}) →
         notifications/initialized → tools/call。サーバーからの要求 (sampling/*・elicitation/*・roots/* など) は
         -32601 で断る (ping にだけ空の結果を返す)。response "text" ならツールの結果のテキストを標準出力へ出し、
         "file" (output_ext 必須) なら結果 (最初の画像・音声などのバイナリ、無ければテキスト) を出力ファイルへ保存する。
         server.argv・server.cwd・server.env にはプレースホルダを使えない (置換するのは arguments の文字列値だけ)。

プレースホルダ {input} (入力ファイルの絶対パス) {text} {output} (出力ファイルの絶対パス) {workspace} は、
argv (先頭の実行ファイルを除く)・env の値・cwd ({workspace} のみ)・URL のパス/クエリ (値は URL エンコード)・
body の文字列値・body_text・ヘッダ値・mcp の arguments の文字列値 (キーは置換しない) で置換する。置換は 1 回だけで、
置換後の値の中の {...} は再展開しない。それ以外の波かっこ (JSON 文字列など) はそのまま残る。

cli の argv では、置換した値でオプションを作れないようにする: 定義の argv 要素 (先頭の実行ファイルを除く) が
- や / で始まっていないのに、置換後に - や / (PowerShell が - と同じに扱う U+2013〜U+2015 のダッシュを含む。
先頭の空白は無視) で始まる場合 (例: "{text}" に "--pre=x.bat") は ActionError で拒否する。定義に
"allow_leading_dash": true があるときだけ許可する (運用者が、そのツールでは問題ないと確認した場合に限って付ける)。

MCP の action_list / action_run のツール定義もここに置く (実行はジョブ機構側が行う)。
標準ライブラリのみ。jobs を import しない。
"""

from __future__ import annotations

import base64
import binascii
import http.client
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import suppress
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent
ACTIONS_FILE = BASE_DIR / "actions.json"
ACTIONS_VERSION = 1

ACTION_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
EXT_RE = re.compile(r"^\.[a-z0-9]{1,8}$")
INPUT_MODES: Tuple[str, ...] = ("required", "optional", "none")
ACTION_TYPES: Tuple[str, ...] = ("cli", "http", "mcp")
HTTP_METHODS: Tuple[str, ...] = ("POST", "GET", "PUT")
RESPONSE_MODES: Tuple[str, ...] = ("file", "text")
LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost"})
PLACEHOLDERS: Tuple[str, ...] = ("input", "text", "output", "workspace")

MIN_TIMEOUT_SEC = 10
MAX_TIMEOUT_SEC = 3600
DEFAULT_TIMEOUT_SEC = 600

MAX_ACTIONS = 100
MAX_FILE_BYTES = 1024 * 1024
DESCRIPTION_MAX_CHARS = 500
MAX_ARGV_ITEMS = 64
MAX_ARG_CHARS = 4096
MAX_PATH_CHARS = 1000
MAX_ENV_ITEMS = 64
MAX_HEADERS = 32
MAX_HEADER_VALUE_CHARS = 4096
MAX_URL_CHARS = 2048
MAX_BODY_CHARS = 64 * 1024
MAX_TEXT_CHARS = 8000            # action_run の text
MAX_INPUT_PATH_CHARS = 500       # action_run の input_path
WIN_CMDLINE_LIMIT = 32000        # CreateProcess の上限 (32767 文字) に余裕を持たせた値
HTTP_FILE_LIMIT_BYTES = 1024 * 1024 * 1024
HTTP_TEXT_LIMIT_BYTES = 1024 * 1024
HTTP_ERROR_BODY_CHARS = 2000
RUN_SPEC_MAX_BYTES = 16 * 1024 * 1024
RUN_WAIT_MAX_SEC = 45            # action_run の wait_sec の上限 (jobs.WAIT_MAX_SEC と同じ値。jobs は import しない)
RUN_LABEL_MAX_CHARS = 40         # action_run の label の上限 (jobs.LABEL_MAX_CHARS と同じ値。検査は jobs が行う)

MCP_PROTOCOL_VERSION = "2025-06-18"                       # initialize で提示する版 (tools/call は各版で共通)
MCP_CLIENT_INFO = {"name": "local-action-runner", "version": "1"}
MCP_TOOL_MAX_CHARS = 128
MCP_MESSAGE_LIMIT_BYTES = 64 * 1024 * 1024                # サーバーからの 1 メッセージ (1 行) の上限
MCP_TEXT_LIMIT_BYTES = HTTP_TEXT_LIMIT_BYTES              # response "text" で標準出力へ出す上限
MCP_STDERR_LIMIT_BYTES = 256 * 1024                       # 転送するサーバーの stderr の上限
MCP_SHUTDOWN_WAIT_SEC = 3                                 # stdin を閉じてからサーバーの終了を待つ秒数
MCP_METHOD_NOT_FOUND = -32601

JOB_ID_PATTERN = "^[0-9a-f]{32}$"

_PLACEHOLDER_RE = re.compile(r"\{(input|text|output|workspace)\}")
_RESERVED_NAME_RE = re.compile(r"con|prn|aux|nul|com[0-9]|lpt[0-9]")   # Windows のデバイス名 (フォルダ名に使えない)
_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
_HEADER_NAME_RE = re.compile(r"[A-Za-z0-9!#$%&'*+.^_`|~-]{1,64}")
_FORBIDDEN_HEADERS = frozenset({"host", "content-length", "transfer-encoding", "connection"})
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
# 親から継承しない名前 (大文字にして、どこかに含むもの)。PAT (personal access token) は PATH / PATHEXT を
# 除外しないよう部分一致にせず、_inherited_env_ok で名前全体が PAT か _PAT で終わるものだけ除外する
_SECRET_ENV_PARTS: Tuple[str, ...] = ("API_KEY", "SECRET", "TOKEN", "PASSWORD", "CREDENTIAL", "PRIVATE_KEY", "AUTH")
_BATCH_SUFFIXES = (".bat", ".cmd")
_CMD_SPECIAL_RE = re.compile(r'["%!^&|<>\r\n]')   # .bat/.cmd の引数で cmd.exe が解釈しうる文字
# argv の要素がこれで始まるとオプションとして解釈されうる (- と Windows の /、PowerShell が - と同じに扱う
# en dash / em dash / horizontal bar)。置換した値でこの形になる要素は既定で拒否する (allow_leading_dash)
OPTION_PREFIXES: Tuple[str, ...] = ("-", "/", "–", "—", "―")

_CLI_KEYS = frozenset({"type", "description", "argv", "cwd", "input", "output_ext", "timeout_sec", "stdin", "env",
                       "allow_leading_dash"})
_HTTP_KEYS = frozenset({"type", "description", "method", "url", "body", "body_text", "headers", "response", "input",
                        "output_ext", "timeout_sec"})
_MCP_KEYS = frozenset({"type", "description", "server", "tool", "arguments", "response", "input", "output_ext",
                       "timeout_sec"})
_MCP_SERVER_KEYS = frozenset({"argv", "cwd", "env"})
_KEYS_BY_TYPE = {"cli": _CLI_KEYS, "http": _HTTP_KEYS, "mcp": _MCP_KEYS}
# MCP のツール名 (仕様の推奨: 英数字・_ - . の 1〜128 文字)
_MCP_TOOL_RE = re.compile(r"[A-Za-z0-9_.-]{1,%d}" % MCP_TOOL_MAX_CHARS)


class ActionError(ValueError):
    """利用者向けの理由 (定義の不備・実行時の入力不足など)。"""


# ---------------------------------------------------------------------------
# 検証
# ---------------------------------------------------------------------------

def _text(value: Any, label: str, max_chars: int, *, empty_ok: bool = False, controls_ok: bool = False) -> str:
    if not isinstance(value, str):
        raise ActionError(f"{label} must be a string")
    if not empty_ok and not value.strip():
        raise ActionError(f"{label} must not be empty")
    if len(value) > max_chars:
        raise ActionError(f"{label} must be at most {max_chars} characters")
    if "\x00" in value or (not controls_ok and _CONTROL_RE.search(value)):
        raise ActionError(f"{label} must not contain control characters")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ActionError(f"{label} must be valid Unicode text") from None
    return value


def _ext(value: Any) -> str:
    if value is None or value == "":
        return ""
    if not isinstance(value, str) or not EXT_RE.fullmatch(value):
        raise ActionError("output_ext must be '' or a lowercase extension such as '.txt' (a dot and 1-8 letters/digits)")
    return value


def _timeout(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not MIN_TIMEOUT_SEC <= value <= MAX_TIMEOUT_SEC:
        raise ActionError(f"timeout_sec must be an integer from {MIN_TIMEOUT_SEC} to {MAX_TIMEOUT_SEC}")
    return value


def _json_strings(obj: Any) -> Iterator[str]:
    """JSON 値の中の文字列値 (キーは除く)。"""
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, list):
        for item in obj:
            yield from _json_strings(item)
    elif isinstance(obj, dict):
        for item in obj.values():
            yield from _json_strings(item)


def _check_local_url(url: str) -> None:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "http":
        raise ActionError("url must start with http:// (only http://127.0.0.1 or http://localhost)")
    if "@" in parts.netloc:
        raise ActionError("url must not contain user info (@)")
    if (parts.hostname or "") not in LOCAL_HOSTS:
        raise ActionError("url host must be 127.0.0.1 or localhost")
    try:
        parts.port
    except ValueError:
        raise ActionError("url port is not valid") from None


def _check_url_template(url: str) -> None:
    if any(ch.isspace() for ch in url):
        raise ActionError("url must not contain spaces")
    netloc = urllib.parse.urlsplit(url).netloc
    if "{" in netloc or "}" in netloc:
        raise ActionError("placeholders are not allowed in the host / port part of url")
    _check_local_url(url)


def template_strings(defn: Mapping[str, Any]) -> List[str]:
    """プレースホルダを置換する文字列 (cwd を除く)。mcp は arguments の文字列値だけ (キー・server は置換しない)。"""
    if defn.get("type") == "cli":
        return [*list(defn.get("argv") or [])[1:], *(defn.get("env") or {}).values()]
    if defn.get("type") == "mcp":
        return [s for s in _json_strings(defn.get("arguments") or {}) if isinstance(s, str)]
    strings: List[str] = [defn.get("url") or "", *(defn.get("headers") or {}).values()]
    if defn.get("body_text") is not None:
        strings.append(defn["body_text"])
    if defn.get("body") is not None:
        strings.extend(_json_strings(defn["body"]))
    return [s for s in strings if isinstance(s, str)]


def uses_placeholder(defn: Mapping[str, Any], placeholder: str) -> bool:
    token = "{" + placeholder + "}"
    return any(token in s for s in template_strings(defn))


def has_placeholder(value: str) -> bool:
    return bool(_PLACEHOLDER_RE.search(value))


def accepted_inputs(defn: Mapping[str, Any]) -> Tuple[bool, bool]:
    """(text を受け取るか, input_path を受け取るか)。input が "none" なら両方 False。"""
    if defn.get("input") == "none":
        return False, False
    takes_text = uses_placeholder(defn, "text") or (defn.get("type") == "cli" and bool(defn.get("stdin")))
    return takes_text, uses_placeholder(defn, "input")


def produces_output(defn: Mapping[str, Any]) -> bool:
    """出力ファイルを作るか (= 実行時に output_abs が要るか)。"""
    return (bool(defn.get("output_ext")) or uses_placeholder(defn, "output")
            or (defn.get("type") in ("http", "mcp") and defn.get("response") == "file"))


def _normalize_cli(defn: Mapping[str, Any]) -> Dict[str, Any]:
    argv = defn.get("argv")
    if not isinstance(argv, list) or not argv:
        raise ActionError("argv must be a non-empty list of strings (the program first)")
    if len(argv) > MAX_ARGV_ITEMS:
        raise ActionError(f"argv must have at most {MAX_ARGV_ITEMS} items")
    items = [_text(arg, f"argv[{i}]", MAX_ARG_CHARS, empty_ok=i > 0, controls_ok=i > 0) for i, arg in enumerate(argv)]
    if "{" in items[0] and has_placeholder(items[0]):
        raise ActionError("argv[0] (the program) must be fixed; placeholders are not allowed there")
    if not os.path.isabs(items[0]):
        raise ActionError("argv[0] (the program) must be an absolute path such as C:\\path\\to\\tool.exe "
                          "(relative paths and bare command names are not allowed)")
    cwd = defn.get("cwd")
    cwd = _text("" if cwd is None else cwd, "cwd", MAX_PATH_CHARS, empty_ok=True)
    if cwd:
        if set(_PLACEHOLDER_RE.findall(cwd)) - {"workspace"}:
            raise ActionError("cwd may use only the {workspace} placeholder")
        if "{workspace}" not in cwd and not Path(cwd).is_absolute():
            raise ActionError("cwd must be an absolute path such as C:\\path\\to\\mytool (or contain {workspace})")
    stdin = defn.get("stdin", False)
    if not isinstance(stdin, bool):
        raise ActionError("stdin must be true or false")
    env = _normalize_env(defn.get("env"), "env")
    allow_leading_dash = defn.get("allow_leading_dash", False)
    if not isinstance(allow_leading_dash, bool):
        raise ActionError("allow_leading_dash must be true or false")
    return {"argv": items, "cwd": cwd, "stdin": stdin, "env": env, "allow_leading_dash": allow_leading_dash}


def _normalize_env(env_in: Any, label: str) -> Dict[str, str]:
    """定義の env (NAME: 値の文字列)。MCP_* は設定できず、同じ名前 (大文字小文字を区別しない) の重複も不可。"""
    env_in = {} if env_in is None else env_in
    if not isinstance(env_in, dict):
        raise ActionError(f"{label} must be an object of NAME: value strings")
    if len(env_in) > MAX_ENV_ITEMS:
        raise ActionError(f"{label} must have at most {MAX_ENV_ITEMS} entries")
    env: Dict[str, str] = {}
    for key, value in env_in.items():
        if not isinstance(key, str) or not _ENV_NAME_RE.fullmatch(key):
            raise ActionError(f"{label} name {key!r} is not valid (letters, digits and _; not starting with a digit)")
        if key.upper().startswith("MCP_"):
            raise ActionError(f"{label} must not set MCP_* variables")
        if any(k.upper() == key.upper() for k in env):
            raise ActionError(f"{label} name {key} appears twice")
        env[key] = _text(value, f"{label} {key}", MAX_ARG_CHARS, empty_ok=True)
    return env


def _plain_json(value: Any, label: str) -> Any:
    """JSON として素直に書ける値 (NaN / Infinity なし・有効な Unicode・MAX_BODY_CHARS 文字以内) の複製。"""
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
        encoded.encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        raise ActionError(f"{label} must be plain JSON (no NaN / Infinity, valid Unicode text)") from None
    if len(encoded) > MAX_BODY_CHARS:
        raise ActionError(f"{label} must be at most {MAX_BODY_CHARS} characters as JSON")
    return json.loads(encoded)   # 呼び出し側の値と共有しない複製


def _normalize_mcp(defn: Mapping[str, Any]) -> Dict[str, Any]:
    """mcp の server / tool / arguments。server (argv・cwd・env) は固定で、プレースホルダを使えない。"""
    server = defn.get("server")
    if not isinstance(server, dict):
        raise ActionError('server must be an object such as {"argv": ["C:\\\\path\\\\to\\\\server.exe"]}')
    unknown = sorted(str(k) for k in server if k not in _MCP_SERVER_KEYS)
    if unknown:
        raise ActionError(f"unknown key(s) in server: {', '.join(unknown)} (use argv, cwd, env)")
    argv = server.get("argv")
    if not isinstance(argv, list) or not argv:
        raise ActionError("server.argv must be a non-empty list of strings (the server program first)")
    if len(argv) > MAX_ARGV_ITEMS:
        raise ActionError(f"server.argv must have at most {MAX_ARGV_ITEMS} items")
    items = [_text(arg, f"server.argv[{i}]", MAX_ARG_CHARS, empty_ok=i > 0, controls_ok=i > 0)
             for i, arg in enumerate(argv)]
    if any(has_placeholder(arg) for arg in items):
        raise ActionError("server.argv must be fixed; placeholders are not allowed there (only the string values "
                          "in arguments are substituted)")
    if not os.path.isabs(items[0]):
        raise ActionError("server.argv[0] (the server program) must be an absolute path such as "
                          "C:\\path\\to\\server.exe (relative paths and bare command names are not allowed)")
    cwd = server.get("cwd")
    cwd = _text("" if cwd is None else cwd, "server.cwd", MAX_PATH_CHARS, empty_ok=True)
    if cwd:
        if has_placeholder(cwd):
            raise ActionError("server.cwd must be fixed; placeholders are not allowed there (omit it to use the "
                              "workspace)")
        if not Path(cwd).is_absolute():
            raise ActionError("server.cwd must be an absolute path such as C:\\path\\to\\server (or be omitted to "
                              "use the workspace)")
    env = _normalize_env(server.get("env"), "server.env")
    if any(has_placeholder(value) for value in env.values()):
        raise ActionError("server.env values must be fixed; placeholders are not allowed there (only the string "
                          "values in arguments are substituted)")
    tool = defn.get("tool")
    if not isinstance(tool, str) or not _MCP_TOOL_RE.fullmatch(tool):
        raise ActionError(f"tool must be the MCP tool name (1-{MCP_TOOL_MAX_CHARS} letters, digits, '_', '-' or '.')")
    arguments = defn.get("arguments")
    arguments = {} if arguments is None else arguments
    if not isinstance(arguments, dict):
        raise ActionError("arguments must be a JSON object (the tool's arguments)")
    return {"server": {"argv": items, "cwd": cwd, "env": env}, "tool": tool,
            "arguments": _plain_json(arguments, "arguments")}


def _normalize_http(defn: Mapping[str, Any]) -> Dict[str, Any]:
    method = defn.get("method", "POST")
    if not isinstance(method, str) or method.upper() not in HTTP_METHODS:
        raise ActionError("method must be POST, GET or PUT")
    method = method.upper()
    url = _text(defn.get("url"), "url", MAX_URL_CHARS)
    _check_url_template(url)
    headers_in = defn.get("headers")
    headers_in = {} if headers_in is None else headers_in
    if not isinstance(headers_in, dict):
        raise ActionError("headers must be an object of Name: value strings")
    if len(headers_in) > MAX_HEADERS:
        raise ActionError(f"headers must have at most {MAX_HEADERS} entries")
    headers: Dict[str, str] = {}
    for key, value in headers_in.items():
        if not isinstance(key, str) or not _HEADER_NAME_RE.fullmatch(key):
            raise ActionError(f"header name {key!r} is not valid")
        if key.lower() in _FORBIDDEN_HEADERS:
            raise ActionError(f"header {key} is set automatically and cannot be configured")
        if any(k.lower() == key.lower() for k in headers):
            raise ActionError(f"header {key} appears twice")
        headers[key] = _text(value, f"header {key}", MAX_HEADER_VALUE_CHARS, empty_ok=True)
    out: Dict[str, Any] = {"method": method, "url": url, "headers": headers}
    body, body_text = defn.get("body"), defn.get("body_text")
    if body is not None and body_text is not None:
        raise ActionError("use either body (JSON) or body_text, not both")
    if body is not None:
        if not isinstance(body, (dict, list)):
            raise ActionError("body must be a JSON object or array")
        try:
            encoded = json.dumps(body, ensure_ascii=False, allow_nan=False)
            encoded.encode("utf-8")
        except (TypeError, ValueError, RecursionError):
            raise ActionError("body must be plain JSON (no NaN / Infinity, valid Unicode text)") from None
        if len(encoded) > MAX_BODY_CHARS:
            raise ActionError(f"body must be at most {MAX_BODY_CHARS} characters as JSON")
        out["body"] = json.loads(encoded)   # 呼び出し側の値と共有しない複製
    if body_text is not None:
        out["body_text"] = _text(body_text, "body_text", MAX_BODY_CHARS, empty_ok=True, controls_ok=True)
    if method == "GET" and ("body" in out or "body_text" in out):
        raise ActionError("GET requests cannot have a body (put {text} etc. in the url query instead)")
    return out


def name_problem(name: Any) -> Optional[str]:
    """アクション名として使えなければ理由。"""
    if not isinstance(name, str) or not ACTION_NAME_RE.fullmatch(name):
        return "name must be a lowercase letter followed by up to 31 lowercase letters, digits or _"
    if _RESERVED_NAME_RE.fullmatch(name):
        return "name must not be a Windows device name (con, nul, com1, ...)"
    return None


def _normalize(name: Any, defn: Any) -> Dict[str, Any]:
    problem = name_problem(name)
    if problem:
        raise ActionError(problem)
    if not isinstance(defn, dict):
        raise ActionError("the definition must be a JSON object")
    kind = defn.get("type")
    if kind not in ACTION_TYPES:
        raise ActionError("type must be 'cli', 'http' or 'mcp'")
    unknown = sorted(str(k) for k in defn if k not in _KEYS_BY_TYPE[kind])
    if unknown:
        raise ActionError(f"unknown key(s) for a {kind} action: {', '.join(unknown)}")
    out: Dict[str, Any] = {"type": kind,
                           "description": _text(defn.get("description"), "description", DESCRIPTION_MAX_CHARS)}
    out.update(_normalize_cli(defn) if kind == "cli" else _normalize_http(defn) if kind == "http"
               else _normalize_mcp(defn))
    ext = _ext(defn.get("output_ext", ""))
    if kind in ("http", "mcp"):
        response = defn.get("response")
        response = ("file" if ext else "text") if response is None else response
        if response not in RESPONSE_MODES:
            raise ActionError("response must be 'file' or 'text'")
        if kind == "mcp" and response == "file" and not ext:
            raise ActionError("response 'file' needs output_ext (the extension of the saved file, such as '.txt')")
        out["response"] = response

    takes_text, takes_input = accepted_inputs(out)   # out にはまだ input が無いので定義の参照だけで決まる
    takes_any = takes_text or takes_input
    mode = defn.get("input")
    mode = ("required" if takes_any else "none") if mode is None else mode
    if mode not in INPUT_MODES:
        raise ActionError("input must be 'required', 'optional' or 'none'")
    where = {"cli": "argv or env", "http": "url, headers, body or body_text",
             "mcp": "the string values of arguments"}[kind]
    if mode != "none" and not takes_any:
        raise ActionError(f"input is '{mode}' but nothing receives it: use {{input}} or {{text}} in {where}"
                          + (", or stdin: true" if kind == "cli" else ""))
    if mode == "none" and takes_any:
        raise ActionError("input is 'none' but {input} / {text}" + (" / stdin" if kind == "cli" else "")
                          + " is used")
    out["input"] = mode
    file_response = kind in ("http", "mcp") and out["response"] == "file"
    if ext and not file_response and not uses_placeholder(out, "output"):
        raise ActionError(f"output_ext is set but {{output}} is not used in {where}")
    out["output_ext"] = ext
    out["timeout_sec"] = _timeout(defn.get("timeout_sec", DEFAULT_TIMEOUT_SEC))
    return out


def validate_action(name: Any, defn: Any) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """(正規化した定義, None) または (None, 理由)。正規化した定義は省略可能なキーも既定値で埋める。"""
    try:
        return _normalize(name, defn), None
    except ActionError as exc:
        return None, str(exc)


# ---------------------------------------------------------------------------
# 読み込み・保存
# ---------------------------------------------------------------------------

def read_actions_file(path: Path = ACTIONS_FILE) -> Dict[str, Any]:
    """actions.json の "actions" を検証せずにそのまま返す (ファイルが無ければ空)。壊れていれば ActionError。"""
    path = Path(path)
    try:
        with open(path, "rb") as f:
            data = f.read(MAX_FILE_BYTES + 1)
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise ActionError(f"{path.name} could not be read ({type(exc).__name__})") from None
    if len(data) > MAX_FILE_BYTES:
        raise ActionError(f"{path.name} is larger than {MAX_FILE_BYTES // 1024} KB")
    try:
        doc = json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ActionError(f"{path.name} is not valid UTF-8 JSON ({exc})") from None
    if not isinstance(doc, dict) or doc.get("version") != ACTIONS_VERSION or not isinstance(doc.get("actions"), dict):
        raise ActionError(f'{path.name} must look like {{"version": {ACTIONS_VERSION}, "actions": {{...}}}}')
    return doc["actions"]


def load_actions(path: Path = ACTIONS_FILE) -> Tuple[Dict[str, Dict[str, Any]], List[str]]:
    """({名前: 正規化した定義}, エラー一覧)。不正な定義はその 1 件だけ飛ばしてエラー一覧へ入れる。"""
    try:
        raw = read_actions_file(path)
    except ActionError as exc:
        return {}, [str(exc)]
    actions: Dict[str, Dict[str, Any]] = {}
    errors: List[str] = []
    for index, (name, defn) in enumerate(raw.items()):
        if index >= MAX_ACTIONS:
            errors.append(f"{name!r}: skipped (more than {MAX_ACTIONS} actions)")
            continue
        norm, problem = validate_action(name, defn)
        if norm is None:
            errors.append(f"{name!r}: {problem}")
        else:
            actions[name] = norm
    return actions, errors


def _write_json_atomic(path: Path, data: Any, *, ensure_ascii: bool = True) -> None:
    try:
        text = json.dumps(data, ensure_ascii=ensure_ascii, indent=2)
        payload = (text + "\n").encode("utf-8")
    except UnicodeEncodeError:   # 孤立サロゲートなどを含む (手編集の不正な定義) → ASCII エスケープで保存
        payload = (json.dumps(data, ensure_ascii=True, indent=2) + "\n").encode("ascii")
    tmp = path.with_name(f".{path.name}.{os.getpid()}-{threading.get_ident()}.tmp")
    try:
        with open(tmp, "wb") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(40):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                # Windows では他プロセスが開いている間は置き換えられないことがあるため短く再試行する
                if attempt == 39:
                    raise
                time.sleep(0.05)
    finally:
        with suppress(OSError):
            os.unlink(tmp)


def save_actions(actions: Mapping[str, Any], path: Path = ACTIONS_FILE) -> None:
    """{"version": 1, "actions": {...}} を原子的に書き込む (名前順)。
    個々の定義の検証は呼び出し側で行う (手編集された不正な既存定義を消さずに残せるように)。"""
    if not isinstance(actions, Mapping) or not all(isinstance(k, str) for k in actions):
        raise ActionError("actions must be a mapping of name -> definition")
    data = {"version": ACTIONS_VERSION, "actions": {name: actions[name] for name in sorted(actions)}}
    _write_json_atomic(Path(path), data, ensure_ascii=False)


# ---------------------------------------------------------------------------
# 起動情報の組み立て
# ---------------------------------------------------------------------------

def check_run_inputs(defn: Mapping[str, Any], *, text: Optional[str] = "", has_input: bool = False) -> Optional[str]:
    """実行時の text / input_path がアクションの input 設定に合うか。合わなければ理由 (英語)。"""
    takes_text, takes_input = accepted_inputs(defn)
    if text and not takes_text:
        return "this action does not take text" + _accepts_hint(takes_text, takes_input)
    if has_input and not takes_input:
        return "this action does not take input_path" + _accepts_hint(takes_text, takes_input)
    if defn.get("input") == "required" and not (text or has_input):
        need = " or ".join(n for n, ok in (("text", takes_text), ("input_path", takes_input)) if ok)
        return f"this action needs {need}"
    return None


def _option_like(value: str) -> bool:
    return value.lstrip().startswith(OPTION_PREFIXES)


def leading_option_problem(defn: Mapping[str, Any], values: Mapping[str, str]) -> Optional[str]:
    """cli の argv 要素 (先頭の実行ファイルを除く) のうち、定義では - や / で始まらないのに置換後にそう始まるもの
    (例: "{text}" に text "--pre=x.bat") があれば理由 (英語)。置換した値がツールのオプションとして解釈され、
    運用者の想定しない動作 (別のプログラムの実行など) をさせられるのを防ぐ。
    定義が "allow_leading_dash": true なら検査しない。values に無いプレースホルダは、- や / で始まらない値
    (実行時の {input} / {output} / {workspace} と同じくドライブ名から始まる絶対パス) とみなす
    (提出時に text だけで先に確かめるため。実行時の build_invocation はすべての値で確かめる)。"""
    if defn.get("type") != "cli" or defn.get("allow_leading_dash") is True:
        return None
    filled = {name: values.get(name, "C:") for name in PLACEHOLDERS}
    for template in list(defn.get("argv") or [])[1:]:
        if _option_like(template) or not has_placeholder(template):
            continue  # 運用者が書いたオプション (例: --text={text}) と固定の値はそのまま
        if _option_like(_substitute(template, filled)):
            names = ", ".join("{" + n + "}" for n in sorted(set(_PLACEHOLDER_RE.findall(template))))
            return (f"the value for {names} would start with '-' or '/' and could be read as an option by the "
                    "program; pass a value that does not start with - or / (the operator can allow it by setting "
                    '"allow_leading_dash": true on this action)')
    return None


def _accepts_hint(takes_text: bool, takes_input: bool) -> str:
    accepted = [n for n, ok in (("text", takes_text), ("input_path", takes_input)) if ok]
    return f" (it takes: {', '.join(accepted)})" if accepted else " (it takes no input)"


def _substitute(template: str, values: Mapping[str, str], *, quote: bool = False) -> str:
    def repl(match: "re.Match[str]") -> str:
        value = values[match.group(1)]
        return urllib.parse.quote(value, safe="") if quote else value
    return _PLACEHOLDER_RE.sub(repl, template)


def _substitute_json(obj: Any, values: Mapping[str, str]) -> Any:
    if isinstance(obj, str):
        return _substitute(obj, values)
    if isinstance(obj, list):
        return [_substitute_json(item, values) for item in obj]
    if isinstance(obj, dict):
        return {key: _substitute_json(item, values) for key, item in obj.items()}
    return obj


def _inherited_env_ok(name: str) -> bool:
    """親プロセスの環境変数をアクションへ引き継いでよいか (MCP_* と秘密らしい名前は引き継がない)。"""
    upper = name.upper()
    if upper.startswith("MCP_") or any(part in upper for part in _SECRET_ENV_PARTS):
        return False
    return not (upper == "PAT" or upper.endswith("_PAT"))   # GITHUB_PAT など。PATH / PATHEXT は残す


def _child_env(source: Mapping[str, str], overrides: Mapping[str, str]) -> Dict[str, str]:
    """source から引き継いでよいものだけを残し、overrides (定義の env で明示したもの) はそのまま上書きする。"""
    env = {k: v for k, v in source.items() if _inherited_env_ok(k)}
    for key, value in overrides.items():
        for existing in [k for k in env if k.upper() == key.upper()]:   # Windows の環境変数名は大文字小文字を区別しない
            del env[existing]
        env[key] = value
    return env


def _abs_path(value: Any, label: str) -> str:
    path = Path(value)
    if not path.is_absolute():
        raise ActionError(f"{label} must be an absolute path")
    return str(path)


def build_invocation(defn: Mapping[str, Any], *, text: Optional[str] = "", input_abs: Optional[Path] = None,
                     output_abs: Optional[Path] = None, workspace: Optional[Path] = None,
                     run_json_path: Optional[Path] = None) -> Tuple[List[str], Path, Dict[str, str], bytes]:
    """(argv, cwd, env, stdin のバイト列) を返す。defn は validate_action / load_actions で正規化済みのもの。
    http では置換済みのリクエストを run_json_path へ書き出し、それを送る子プロセス (run-http) の argv を返す。
    入力が設定に合わない・出力先が要るのに無い等は ActionError。"""
    text = "" if text is None else text
    if not isinstance(text, str):
        raise ActionError("text must be a string")
    if "\x00" in text:
        raise ActionError("text must not contain NUL characters")
    try:
        stdin_text = text.encode("utf-8")
    except UnicodeEncodeError:
        raise ActionError("text must be valid Unicode text") from None
    problem = check_run_inputs(defn, text=text, has_input=input_abs is not None)
    if problem:
        raise ActionError(problem)
    if produces_output(defn) and output_abs is None:
        raise ActionError("this action produces a file, so an output path is required")
    values = {
        "input": _abs_path(input_abs, "input path") if input_abs is not None else "",
        "text": text,
        "output": _abs_path(output_abs, "output path") if output_abs is not None else "",
        "workspace": str(workspace) if workspace is not None else "",
    }

    if defn["type"] == "cli":
        problem = leading_option_problem(defn, values)
        if problem:
            raise ActionError(problem)
        argv = [defn["argv"][0], *(_substitute(arg, values) for arg in defn["argv"][1:])]
        if defn.get("cwd"):
            cwd = Path(_substitute(defn["cwd"], values))
            if not cwd.is_absolute():
                raise ActionError("the action's cwd is not an absolute path (is the workspace set?)")
        elif workspace is not None:
            cwd = Path(workspace)
        else:
            raise ActionError("the action has no cwd and no workspace was given")
        if Path(argv[0]).suffix.lower() in _BATCH_SUFFIXES:
            # cmd.exe は引数の " % ! ^ & | < > を解釈するため、置換値に含まれる場合は渡さない
            for name, value in values.items():
                if value and _CMD_SPECIAL_RE.search(value) and any("{" + name + "}" in a for a in defn["argv"][1:]):
                    raise ActionError(f"this action runs a .bat/.cmd file and the {name} value contains characters "
                                      "that cmd.exe would interpret (\" % ! ^ & | < > or line breaks); "
                                      "register the action with stdin to pass such text")
        if sys.platform == "win32" and len(subprocess.list2cmdline(argv)) > WIN_CMDLINE_LIMIT:
            raise ActionError("the command line would be too long; register the action with stdin for long text")
        env = _child_env(os.environ, {k: _substitute(v, values) for k, v in (defn.get("env") or {}).items()})
        return argv, cwd, env, (stdin_text if defn.get("stdin") else b"")

    if defn["type"] == "mcp":
        return _build_mcp_invocation(defn, values, workspace, run_json_path)

    # http
    if run_json_path is None:
        raise ActionError("run_json_path is required for http actions")
    run_json = Path(os.path.abspath(run_json_path))
    url = _substitute(defn["url"], values, quote=True)
    _check_local_url(url)
    headers: Dict[str, str] = {}
    for key, value in (defn.get("headers") or {}).items():
        value = _substitute(value, values)
        if _CONTROL_RE.search(value):
            raise ActionError(f"header {key} would contain control characters (line breaks etc.) after substitution")
        try:
            value.encode("latin-1")
        except UnicodeEncodeError:
            raise ActionError(f"header {key} must be Latin-1 text after substitution") from None
        headers[key] = value
    has_type = any(k.lower() == "content-type" for k in headers)
    body: Optional[str] = None
    if defn.get("body") is not None:
        body = json.dumps(_substitute_json(defn["body"], values), ensure_ascii=False)
        if not has_type:
            headers["Content-Type"] = "application/json"
    elif defn.get("body_text") is not None:
        body = _substitute(defn["body_text"], values)
        if not has_type:
            headers["Content-Type"] = "text/plain; charset=utf-8"
    response = defn.get("response", "text")
    request = {
        "version": 1, "method": defn["method"], "url": url, "headers": headers, "body": body,
        "response": response, "output": values["output"] if response == "file" else None,
        "timeout_sec": defn["timeout_sec"],
    }
    _write_json_atomic(run_json, request)
    argv = [sys.executable, "-X", "utf8", str(Path(__file__).resolve()), "run-http", str(run_json)]
    cwd = Path(workspace) if workspace is not None else BASE_DIR
    return argv, cwd, _child_env(os.environ, {}), b""


def _build_mcp_invocation(defn: Mapping[str, Any], values: Mapping[str, str], workspace: Optional[Path],
                          run_json_path: Optional[Path]) -> Tuple[List[str], Path, Dict[str, str], bytes]:
    """mcp: arguments の文字列値だけを置換した呼び出しを run_json_path へ書き出し、それを実行する子プロセス
    (run-mcp) の argv を返す。子プロセス (と、それが起動するサーバー) の env は cli と同じ規則 (_child_env) で、
    定義の server.env はサーバーにだけ上書きする (run-mcp の Python 自身には効かせない)。"""
    if run_json_path is None:
        raise ActionError("run_json_path is required for mcp actions")
    run_json = Path(os.path.abspath(run_json_path))
    server = defn["server"]
    if server.get("cwd"):
        server_cwd = Path(server["cwd"])
    elif workspace is not None:
        server_cwd = Path(workspace)
    else:
        raise ActionError("the MCP server has no cwd and no workspace was given")
    if not server_cwd.is_absolute():
        raise ActionError("the MCP server's cwd is not an absolute path")
    response = defn.get("response", "text")
    request = {
        "version": 1, "kind": "mcp",
        "server": {"argv": list(server["argv"]), "cwd": str(server_cwd), "env": dict(server.get("env") or {})},
        "tool": defn["tool"], "arguments": _substitute_json(defn.get("arguments") or {}, values),
        "response": response, "output": values["output"] if response == "file" else None,
        "timeout_sec": defn["timeout_sec"],
    }
    _write_json_atomic(run_json, request)
    argv = [sys.executable, "-X", "utf8", str(Path(__file__).resolve()), "run-mcp", str(run_json)]
    cwd = Path(workspace) if workspace is not None else BASE_DIR
    return argv, cwd, _child_env(os.environ, {}), b""


# ---------------------------------------------------------------------------
# MCP 向けの一覧
# ---------------------------------------------------------------------------

def action_summary(name: str, defn: Mapping[str, Any]) -> Dict[str, Any]:
    """action_list 用。argv / URL / cwd / env など PC 側の詳細は含めない。"""
    takes_text, takes_input = accepted_inputs(defn)
    return {
        "name": name,
        "type": defn["type"],
        "description": defn["description"],
        "input": defn["input"],
        "accepts_text": takes_text,
        "accepts_input_path": takes_input,
        "produces_file": produces_output(defn),
        "output_ext": defn.get("output_ext") or None,
        "timeout_sec": defn["timeout_sec"],
    }


def list_payload(actions: Mapping[str, Mapping[str, Any]]) -> Dict[str, Any]:
    items = [action_summary(name, actions[name]) for name in sorted(actions)]
    return {"actions": items, "count": len(items)}


# ---------------------------------------------------------------------------
# MCP ツール定義
# ---------------------------------------------------------------------------

ACTION_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "action_list",
        "title": "List local actions",
        "description": (
            "List the actions the operator registered on the bridge host: local command-line tools, local HTTP "
            "services or a fixed tool of a local MCP server (for example running tests, converting files, or calling "
            "a local API). For each action: "
            "name, description, whether it accepts text and/or an input file (input_path), whether input is "
            "required, whether it produces a file and its extension, and its time limit. Run one with action_run."
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True,
                        "openWorldHint": False},
    },
    {
        "name": "action_run",
        "title": "Run local action",
        "description": (
            "Run an action registered on the bridge host (see action_list) as a background job and return its "
            "job_id. Check the result with job_get: state, the action's text output, and the workspace-relative "
            "path of the file it produced. text: text passed to the action. input_path: a file in the workspace "
            "(relative to the workspace root), for example a file produced by an earlier job. Which of them an "
            "action accepts or requires is shown by action_list. after: job_id of an earlier job; this action "
            "starts only after that job has finished (use it to chain steps). wait_sec: wait for the action in "
            f"the same call (0-{RUN_WAIT_MAX_SEC} s) and get its result directly if it finishes in time. label: "
            "a tag for the conversation or project (same as job_submit's label; inherited from the job named in "
            "after when omitted)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "pattern": ACTION_NAME_RE.pattern,
                         "description": "Action name from action_list."},
                "text": {"type": "string", "minLength": 1, "maxLength": MAX_TEXT_CHARS,
                         "description": f"Text for the action (1-{MAX_TEXT_CHARS} characters)."},
                "input_path": {"type": "string", "minLength": 1, "maxLength": MAX_INPUT_PATH_CHARS,
                               "description": "Input file path relative to the workspace root."},
                "after": {"type": "string", "pattern": JOB_ID_PATTERN,
                          "description": "job_id of a job that must finish before this action starts."},
                "wait_sec": {
                    "type": "integer", "minimum": 0, "maximum": RUN_WAIT_MAX_SEC, "default": 0,
                    "description": (
                        f"Seconds to wait for the action to finish before replying (0-{RUN_WAIT_MAX_SEC}; default 0 = "
                        "reply at once). If it finishes in time, the reply is its job_get summary (output text, "
                        "exit_code, produced file) plus waited_sec; otherwise job_id, the current state and "
                        "waited_sec (then call job_wait). With after (a scheduled run), or while too many waits are "
                        "already in progress, it replies at once."
                    ),
                },
                "label": {
                    "type": "string", "minLength": 1, "maxLength": RUN_LABEL_MAX_CHARS,
                    "description": (
                        f"Optional tag naming the conversation or project (1-{RUN_LABEL_MAX_CHARS} characters: "
                        "letters in any language such as Japanese, digits, spaces, '-', '_' and '.'; no other "
                        "symbols). Use the same label for all jobs of one conversation or project, then filter them "
                        "with job_list(label=...) or wait for them with job_wait(label=...). If omitted with after, "
                        "the label of that job is kept. It is only a tag for finding jobs, not an access boundary."
                    ),
                },
            },
            "required": ["name"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False,
                        "openWorldHint": False},
    },
]
ACTION_TOOL_NAMES = frozenset({"action_list", "action_run"})


# ---------------------------------------------------------------------------
# run-http (子プロセスとして実行される)
# ---------------------------------------------------------------------------

class _HttpFailure(Exception):
    pass


class _LocalRedirectHandler(urllib.request.HTTPRedirectHandler):
    """127.0.0.1 / localhost 以外へのリダイレクトはたどらない。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        try:
            _check_local_url(newurl)
        except ActionError:
            raise urllib.error.HTTPError(newurl, code, "redirect to a non-local URL was refused", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_STDERR_LOCK = threading.Lock()   # run-mcp ではサーバーの stderr の転送スレッドと書き込みが重なるため


def _err(message: str) -> None:
    with _STDERR_LOCK:
        sys.stderr.write(message.rstrip("\n") + "\n")
        sys.stderr.flush()


def _short(text: str, limit: int = 200) -> str:
    return text if len(text) <= limit else text[:limit] + "..."


def _load_run_spec(path: Path) -> Dict[str, Any]:
    with open(path, "rb") as f:
        data = f.read(RUN_SPEC_MAX_BYTES + 1)
    if len(data) > RUN_SPEC_MAX_BYTES:
        raise ActionError("the request file is too large")
    spec = json.loads(data.decode("utf-8"))
    if not isinstance(spec, dict) or spec.get("version") != 1:
        raise ActionError("unsupported request file")
    if spec.get("method") not in HTTP_METHODS:
        raise ActionError("method must be POST, GET or PUT")
    if not isinstance(spec.get("url"), str):
        raise ActionError("url is missing")
    _check_local_url(spec["url"])
    headers = spec.get("headers")
    if not isinstance(headers, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in headers.items()):
        raise ActionError("headers must be an object of strings")
    if spec.get("body") is not None and not isinstance(spec["body"], str):
        raise ActionError("body must be a string or null")
    if spec.get("response") not in RESPONSE_MODES:
        raise ActionError("response must be 'file' or 'text'")
    if spec["response"] == "file" and not (isinstance(spec.get("output"), str) and Path(spec["output"]).is_absolute()):
        raise ActionError("an absolute output path is required for response 'file'")
    _timeout(spec.get("timeout_sec"))
    return spec


def _save_response(resp: Any, out: Path) -> int:
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".part")
    size = 0
    try:
        with open(tmp, "wb") as f:
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > HTTP_FILE_LIMIT_BYTES:
                    raise _HttpFailure(f"the response is larger than {HTTP_FILE_LIMIT_BYTES // (1024 * 1024)} MB")
                f.write(chunk)
        if size == 0:
            raise _HttpFailure("the response body was empty")
        os.replace(tmp, out)
    finally:
        with suppress(OSError):
            os.unlink(tmp)
    return size


def _error_body(exc: urllib.error.HTTPError) -> str:
    try:
        data = exc.read(HTTP_ERROR_BODY_CHARS * 4)
    except Exception:  # noqa: BLE001 - 本文が読めなくてもステータスは報告する
        return ""
    text = data.decode("utf-8", "replace").strip()
    return _short(text, HTTP_ERROR_BODY_CHARS)


def run_http(run_json: Path) -> int:
    """run.json のリクエストを送る。成功 0、失敗 1 (理由は stderr)。"""
    try:
        spec = _load_run_spec(Path(run_json))
    except (OSError, ValueError) as exc:   # ActionError / JSON の誤りを含む
        _err(f"run-http: the request file could not be used: {exc}")
        return 1
    method, url = spec["method"], spec["url"]
    data = spec["body"].encode("utf-8") if spec.get("body") is not None else None
    request = urllib.request.Request(url, data=data, headers=spec["headers"], method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _LocalRedirectHandler())
    started = time.monotonic()
    try:
        with opener.open(request, timeout=spec["timeout_sec"]) as resp:
            content_type = resp.headers.get("Content-Type") or "no content type"
            if spec["response"] == "file":
                out = Path(spec["output"])
                size = _save_response(resp, out)
                print(f"HTTP {resp.status}: saved {size} bytes ({content_type}) to {out.name} "
                      f"in {time.monotonic() - started:.1f}s", flush=True)
            else:
                raw = resp.read(HTTP_TEXT_LIMIT_BYTES + 1)
                truncated = len(raw) > HTTP_TEXT_LIMIT_BYTES
                charset = resp.headers.get_content_charset() or "utf-8"
                try:
                    text = raw[:HTTP_TEXT_LIMIT_BYTES].decode(charset, "replace")
                except LookupError:
                    text = raw[:HTTP_TEXT_LIMIT_BYTES].decode("utf-8", "replace")
                sys.stdout.buffer.write(text.encode("utf-8", "replace"))
                sys.stdout.flush()
                if truncated:
                    _err(f"(the response was truncated to {HTTP_TEXT_LIMIT_BYTES // 1024} KB)")
    except urllib.error.HTTPError as exc:
        detail = _error_body(exc)
        _err(f"HTTP {exc.code} {exc.reason} from {method} {_short(url)}" + (f"\n{detail}" if detail else ""))
        return 1
    except urllib.error.URLError as exc:
        _err(f"could not connect to {_short(url)}: {exc.reason} (is the local service running?)")
        return 1
    except (OSError, http.client.HTTPException, ValueError, _HttpFailure) as exc:
        _err(f"request to {_short(url)} failed: {type(exc).__name__}: {exc}")
        return 1
    return 0


# ---------------------------------------------------------------------------
# run-mcp (子プロセスとして実行される)
# ---------------------------------------------------------------------------

_CREATE_NO_WINDOW = 0x08000000


class _McpFailure(Exception):
    pass


def _load_mcp_spec(path: Path) -> Dict[str, Any]:
    with open(path, "rb") as f:
        data = f.read(RUN_SPEC_MAX_BYTES + 1)
    if len(data) > RUN_SPEC_MAX_BYTES:
        raise ActionError("the request file is too large")
    spec = json.loads(data.decode("utf-8"))
    if not isinstance(spec, dict) or spec.get("version") != 1 or spec.get("kind") != "mcp":
        raise ActionError("unsupported request file")
    server = spec.get("server")
    if not isinstance(server, dict):
        raise ActionError("server is missing")
    argv = server.get("argv")
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv) or not argv[0]:
        raise ActionError("server.argv must be a non-empty list of strings")
    if not isinstance(server.get("cwd"), str) or not Path(server["cwd"]).is_absolute():
        raise ActionError("server.cwd must be an absolute path")
    env = server.get("env")
    if not isinstance(env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items()):
        raise ActionError("server.env must be an object of strings")
    if not isinstance(spec.get("tool"), str) or not _MCP_TOOL_RE.fullmatch(spec["tool"]):
        raise ActionError("tool is not a valid MCP tool name")
    if not isinstance(spec.get("arguments"), dict):
        raise ActionError("arguments must be an object")
    if spec.get("response") not in RESPONSE_MODES:
        raise ActionError("response must be 'file' or 'text'")
    if spec["response"] == "file" and not (isinstance(spec.get("output"), str) and Path(spec["output"]).is_absolute()):
        raise ActionError("an absolute output path is required for response 'file'")
    _timeout(spec.get("timeout_sec"))
    return spec


class _McpSession:
    """stdio で動く MCP サーバー 1 つとの接続 (改行区切りの JSON-RPC 2.0)。サーバーの stdout は読み取りスレッドが
    1 行ずつ解釈してキューへ入れ、stderr は MCP_STDERR_LIMIT_BYTES まで自分の stderr へ転送する。
    deadline (time.monotonic の値) を過ぎたらサーバーを子孫ごと止める。"""

    def __init__(self, argv: List[str], cwd: str, env: Mapping[str, str], deadline: float) -> None:
        self.deadline = deadline
        self.messages: "queue.Queue[Any]" = queue.Queue()
        self.timed_out = threading.Event()
        self._junk_lines = 0
        self._threads: List[threading.Thread] = []
        self._watchdog: Optional[threading.Timer] = None
        self.proc = subprocess.Popen(
            argv, cwd=cwd, env=dict(env), shell=False,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=_CREATE_NO_WINDOW if sys.platform == "win32" else 0)
        try:
            self._threads = [threading.Thread(target=self._read_stdout, name="mcp-stdout", daemon=True),
                             threading.Thread(target=self._forward_stderr, name="mcp-stderr", daemon=True)]
            for thread in self._threads:
                thread.start()
            self._watchdog = threading.Timer(max(0.0, deadline - time.monotonic()), self._on_timeout)
            self._watchdog.daemon = True
            self._watchdog.start()
        except BaseException:
            self._kill()
            raise

    # --- 読み取り (別スレッド) ---------------------------------------------------

    def _read_stdout(self) -> None:
        pipe = self.proc.stdout
        try:
            while True:
                line = pipe.readline(MCP_MESSAGE_LIMIT_BYTES + 1)
                if not line:
                    break
                if len(line) > MCP_MESSAGE_LIMIT_BYTES and not line.endswith(b"\n"):
                    self.messages.put(_McpFailure("the MCP server sent a message larger than "
                                                  f"{MCP_MESSAGE_LIMIT_BYTES // (1024 * 1024)} MB"))
                    return
                text = line.strip()
                if not text:
                    continue
                try:
                    message = json.loads(text.decode("utf-8"))
                except (UnicodeDecodeError, ValueError, RecursionError):
                    self._junk_lines += 1
                    if self._junk_lines <= 5:   # 仕様では stdout には JSON-RPC だけを書く。数行だけ報告して読み飛ばす
                        _err("ignored a line on the MCP server's stdout that is not JSON-RPC: "
                             + json.dumps(_short(text.decode("utf-8", "replace"), 200)))
                    continue
                for item in (message if isinstance(message, list) else [message]):   # 旧版のバッチも受ける
                    self.messages.put(item)
        except (OSError, ValueError):
            pass
        self.messages.put(None)   # サーバーの stdout が閉じた

    def _forward_stderr(self) -> None:
        pipe = self.proc.stderr
        room = MCP_STDERR_LIMIT_BYTES
        try:
            while True:
                chunk = pipe.read1(65536)
                if not chunk:
                    break
                if room <= 0:
                    continue   # 上限を超えた分は読み捨てる (サーバーが書き込みで止まらないように読み続ける)
                part = chunk[:room]
                room -= len(part)
                with _STDERR_LOCK:
                    sys.stderr.flush()
                    target = getattr(sys.stderr, "buffer", None)
                    if target is not None:
                        target.write(part)
                        target.flush()
                    else:
                        sys.stderr.write(part.decode("utf-8", "replace"))
                        sys.stderr.flush()
                if room <= 0:
                    _err(f"(the MCP server's stderr was cut at {MCP_STDERR_LIMIT_BYTES // 1024} KB)")
        except (OSError, ValueError):
            pass

    # --- 送受信 (メインスレッド) -----------------------------------------------------

    def _stopped(self, what: str) -> str:
        if self.timed_out.is_set():
            return f"{what}: the time limit was reached"
        with suppress(subprocess.TimeoutExpired):
            self.proc.wait(timeout=1)
        code = self.proc.poll()
        return what + (f" (the server exited with code {code})" if code is not None else "")

    def send(self, message: Mapping[str, Any]) -> None:
        data = json.dumps(message, ensure_ascii=True, allow_nan=False).encode("ascii") + b"\n"
        what = message.get("method") or "a reply"
        try:
            self.proc.stdin.write(data)
            self.proc.stdin.flush()
        except (OSError, ValueError):
            raise _McpFailure(self._stopped(f"could not send {what} to the MCP server")) from None

    def request(self, req_id: int, method: str, params: Mapping[str, Any]) -> Dict[str, Any]:
        """要求を送り、同じ id の応答の result を返す。待つ間に届いたサーバーからの要求・通知は _answer_server で扱う。"""
        self.send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        while True:
            if self.timed_out.is_set() or time.monotonic() >= self.deadline:
                raise _McpFailure(f"no reply to {method}: the time limit was reached")
            try:
                message = self.messages.get(timeout=0.5)
            except queue.Empty:
                continue
            if message is None:
                self.messages.put(None)
                raise _McpFailure(self._stopped(f"the MCP server closed its output before replying to {method}"))
            if isinstance(message, _McpFailure):
                raise message
            if not isinstance(message, dict):
                continue
            if "method" in message:
                self._answer_server(message)
                continue
            reply_id = message.get("id")
            if isinstance(reply_id, bool) or reply_id != req_id:
                continue   # 別の id の応答は読み捨てる
            error = message.get("error")
            if error is not None:
                code = error.get("code") if isinstance(error, dict) else None
                text = error.get("message") if isinstance(error, dict) else error
                raise _McpFailure(f"{method} failed: JSON-RPC error {code}: {_short(str(text), 500)}")
            result = message.get("result")
            if not isinstance(result, dict):
                raise _McpFailure(f"the MCP server's reply to {method} has no result object")
            return result

    def _answer_server(self, message: Mapping[str, Any]) -> None:
        """サーバーからの通知 (id なし) は無視する。要求は ping にだけ空の結果を返し、それ以外 (sampling/*・
        elicitation/*・roots/* など。このクライアントはどれも提供しない) は Method not found で断る。"""
        if message.get("id") is None:
            return
        method = message.get("method")
        if method == "ping":
            self.send({"jsonrpc": "2.0", "id": message["id"], "result": {}})
            return
        _err("refused a request from the MCP server: " + json.dumps(_short(str(method), 100)))
        self.send({"jsonrpc": "2.0", "id": message["id"],
                   "error": {"code": MCP_METHOD_NOT_FOUND, "message": "Method not found"}})

    # --- 終了 -------------------------------------------------------------------

    def _on_timeout(self) -> None:
        self.timed_out.set()
        self._kill()

    def _kill(self) -> None:
        """サーバーを子孫ごと止める (Windows は taskkill /T)。"""
        if self.proc.poll() is None and sys.platform == "win32":
            taskkill = os.path.join(os.environ.get("SystemRoot") or r"C:\Windows", "System32", "taskkill.exe")
            with suppress(OSError, subprocess.SubprocessError):
                subprocess.run([taskkill, "/F", "/T", "/PID", str(self.proc.pid)], stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15,
                               creationflags=_CREATE_NO_WINDOW)
        with suppress(OSError):
            self.proc.kill()

    def close(self) -> None:
        """stdin を閉じてサーバーの終了を MCP_SHUTDOWN_WAIT_SEC 秒待ち、終わらなければ止める。"""
        if self._watchdog is not None:
            self._watchdog.cancel()
        with suppress(OSError, ValueError):
            self.proc.stdin.close()
        try:
            self.proc.wait(timeout=MCP_SHUTDOWN_WAIT_SEC)
        except subprocess.TimeoutExpired:
            self._kill()
            with suppress(subprocess.TimeoutExpired):
                self.proc.wait(timeout=10)
        # パイプを握ったままの孫がいると読み取りが終わらないので、待つのは少しだけ (どちらも daemon スレッド)
        for thread in self._threads:
            thread.join(timeout=5)


def _decode_b64(value: Any) -> Optional[bytes]:
    if not isinstance(value, str):
        return None
    try:
        return base64.b64decode("".join(value.split()), validate=True)
    except (binascii.Error, ValueError):
        return None


def _tool_content(result: Mapping[str, Any]) -> Tuple[List[str], List[Tuple[bytes, str]], List[str]]:
    """tools/call の結果の content を (テキスト, バイナリ (中身, 種類), それ以外の要素の説明) に分ける。"""
    texts: List[str] = []
    blobs: List[Tuple[bytes, str]] = []
    notes: List[str] = []
    content = result.get("content")
    for item in content if isinstance(content, list) else []:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "text" and isinstance(item.get("text"), str):
            texts.append(item["text"])
        elif kind in ("image", "audio"):
            data = _decode_b64(item.get("data"))
            mime = _short(str(item.get("mimeType") or kind), 100)
            if data is None:
                notes.append(f"[{kind} content without valid base64 data]")
            else:
                blobs.append((data, mime))
                notes.append(f"[{kind} content: {mime}, {len(data)} bytes]")
        elif kind == "resource" and isinstance(item.get("resource"), dict):
            resource = item["resource"]
            uri = _short(str(resource.get("uri") or ""), 200)
            if isinstance(resource.get("text"), str):
                texts.append(resource["text"])
                continue
            data = _decode_b64(resource.get("blob"))
            mime = _short(str(resource.get("mimeType") or "application/octet-stream"), 100)
            if data is None:
                notes.append(f"[resource {uri} without contents]")
            else:
                blobs.append((data, mime))
                notes.append(f"[resource {uri}: {mime}, {len(data)} bytes]")
        elif kind == "resource_link":
            notes.append(f"[resource link: {_short(str(item.get('uri') or ''), 200)}]")
        else:
            notes.append(f"[{_short(str(kind), 40)} content omitted]")
    return texts, blobs, notes


def _write_stdout(text: str) -> None:
    """標準出力へ UTF-8 で書く (MCP_TEXT_LIMIT_BYTES まで。文字の途中では切らない)。"""
    data = text.encode("utf-8", "replace")
    if len(data) > MCP_TEXT_LIMIT_BYTES:
        data = data[:MCP_TEXT_LIMIT_BYTES].decode("utf-8", "ignore").encode("utf-8")
        _err(f"(the tool's text was truncated to {MCP_TEXT_LIMIT_BYTES // 1024} KB)")
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()


def _save_bytes(out: Path, data: bytes) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".part")
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, out)
    finally:
        with suppress(OSError):
            os.unlink(tmp)


def _emit_tool_result(spec: Mapping[str, Any], result: Mapping[str, Any], started: float) -> int:
    """tools/call の結果を出す。response "text": テキスト (無ければ structuredContent の JSON) と、それ以外の要素の
    説明を標準出力へ。"file": 最初のバイナリ (画像・音声・blob)、無ければテキストを出力ファイルへ保存する。
    isError のときはファイルを作らず、テキストを標準出力へ出して 1 を返す。"""
    texts, blobs, notes = _tool_content(result)
    text = "\n".join(texts)
    structured = result.get("structuredContent")
    if not texts and structured is not None:
        text = json.dumps(structured, ensure_ascii=False, indent=2)
    tool = spec["tool"]
    is_error = result.get("isError") is True
    if spec["response"] == "text" or is_error:
        shown = "\n".join(part for part in (text, *notes) if part)
        if shown:
            _write_stdout(shown if shown.endswith("\n") else shown + "\n")
        if is_error:
            _err(f"MCP tool {tool} reported an error (isError)")
            return 1
        return 0
    if blobs:
        data, kind = blobs[0]
        if len(blobs) > 1:
            notes.append(f"(saved the first of {len(blobs)} binary items)")
    else:
        data, kind = text.encode("utf-8", "replace"), "text"
    if not data:
        if notes:
            _write_stdout("\n".join(notes) + "\n")
        _err(f"MCP tool {tool} returned nothing to save")
        return 1
    out = Path(spec["output"])
    try:
        _save_bytes(out, data)
    except OSError as exc:
        _err(f"could not save the result to {out.name}: {type(exc).__name__}: {exc}")
        return 1
    lines = [f"MCP tool {tool}: saved {len(data)} bytes ({kind}) to {out.name} "
             f"in {time.monotonic() - started:.1f}s"]
    if blobs and text:
        lines.append(text)
    lines.extend(notes)
    _write_stdout("\n".join(lines) + "\n")
    return 0


def run_mcp(run_json: Path) -> int:
    """run.json の MCP サーバーを起動し、initialize (capabilities {}) → notifications/initialized → tools/call を
    1 回だけ行う。成功 0、失敗 1 (理由は stderr)。最後にサーバーを必ず閉じる。"""
    try:
        spec = _load_mcp_spec(Path(run_json))
    except (OSError, ValueError) as exc:   # ActionError / JSON の誤りを含む
        _err(f"run-mcp: the request file could not be used: {exc}")
        return 1
    started = time.monotonic()
    server = spec["server"]
    program = Path(server["argv"][0]).name
    try:
        # サーバーの env: 自分の env (ブリッジが秘密を除いたもの) に定義の server.env を上書き (cli と同じ規則)
        session = _McpSession(server["argv"], server["cwd"], _child_env(os.environ, server["env"]),
                              started + spec["timeout_sec"])
    except (OSError, ValueError) as exc:
        _err(f"could not start the MCP server {program}: {type(exc).__name__}: {exc}")
        return 1
    try:
        session.request(1, "initialize", {"protocolVersion": MCP_PROTOCOL_VERSION, "capabilities": {},
                                          "clientInfo": dict(MCP_CLIENT_INFO)})
        session.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        result = session.request(2, "tools/call", {"name": spec["tool"], "arguments": spec["arguments"]})
        return _emit_tool_result(spec, result, started)
    except _McpFailure as exc:
        _err(f"MCP tool {spec['tool']} ({program}): {exc}")
        return 1
    finally:
        session.close()


def main(argv: Optional[List[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) == 2 and args[0] == "run-http":
        return run_http(Path(args[1]))
    if len(args) == 2 and args[0] == "run-mcp":
        return run_mcp(Path(args[1]))
    _err("usage: python -X utf8 actions.py run-http <run.json>\n"
         "       python -X utf8 actions.py run-mcp <run.json>")
    return 2


if __name__ == "__main__":
    sys.exit(main())
