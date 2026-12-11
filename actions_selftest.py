#!/usr/bin/env python3
"""外部ソフト連携 (actions.py / action_admin.py / jobs.py の action_run) の自己テスト。

* actions.json・.jobs・作業フォルダ・試運転フォルダはすべて一時フォルダに作る。実際の actions.json と
  .action-test には触れない (action_admin の既定パスはテスト中だけ一時フォルダへ差し替える)。
* CLI アクションは Python の偽 CLI、HTTP アクションは 127.0.0.1 の一時 HTTP サーバー、MCP アクションは
  Python の偽 stdio MCP サーバーで試す。action_run の wait_sec もここで試す。
* Windows 専用。

usage: python actions_selftest.py
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

import action_admin
import actions
import jobs
import workspace
from jobs_selftest import BAD_LABELS, invalid_params, pid_exited, wait_pid

_results: List[bool] = []

PY = sys.executable


def check(name: str, ok: Any, detail: Any = None) -> None:
    _results.append(bool(ok))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + ("" if ok or detail is None else f" -> {detail}"), flush=True)


def section(name: str, fn: Callable[..., None], *args: Any) -> None:
    """予期しない例外もテスト失敗として数え、残りのテストは続ける。"""
    try:
        fn(*args)
    except Exception:  # noqa: BLE001
        check(f"{name}: no unexpected exception", False, traceback.format_exc(limit=4))


FAKE_ACTION = r'''
import os, sys, time
mode, args = sys.argv[1], sys.argv[2:]

def write(path, text):
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)

if mode == "write":            # write <output> <text>
    write(args[0], "generated:" + args[1])
    print("wrote " + os.path.basename(args[0]))
elif mode == "slowwrite":      # slowwrite <output> <text>
    time.sleep(1.5)
    write(args[0], "generated:" + args[1])
    print("wrote " + os.path.basename(args[0]))
elif mode == "nowrite":        # nowrite <output>  (出力を作らずに exit 0)
    print("did not write the output")
elif mode == "sleep":          # sleep <pidfile>
    with open(args[0], "w", encoding="ascii") as f:
        f.write(str(os.getpid()))
    time.sleep(600)
elif mode == "copy":           # copy <input> <output>
    with open(args[0], encoding="utf-8") as f:
        data = f.read()
    write(args[1], "copied:" + data)
    print("copied")
else:
    sys.exit(3)
'''

# 改行区切り JSON-RPC 2.0 (stdio) で話す偽の MCP サーバー。argv[1] があれば自分の PID をそこへ書く。
# tools/call の echo は、受け取った arguments に加えて、受けたメソッドの順・initialize の params・逆方向の要求
# (sampling / elicitation / roots / ping) への応答・cwd・環境変数を JSON で返す (途中で通知と JSON でない行も出す)。
FAKE_MCP_SERVER = r'''
import base64, json, os, sys
if len(sys.argv) > 1:
    with open(sys.argv[1], "w", encoding="ascii") as f:
        f.write(str(os.getpid()))
inp, out = sys.stdin.buffer, sys.stdout.buffer
trace = {"methods": [], "init": None, "rejected": {}, "ping": None}

def send(obj):
    out.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
    out.flush()

def recv():
    line = inp.readline()
    if not line:
        sys.exit(0)
    return json.loads(line)

def ask(req_id, method):
    send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": {}})
    reply = recv()
    return reply if reply.get("id") == req_id else {"unexpected": reply}

def result(req_id, content, **extra):
    send({"jsonrpc": "2.0", "id": req_id, "result": dict(content=content, **extra)})

while True:
    msg = recv()
    method = msg.get("method")
    trace["methods"].append(method)
    if method == "initialize":
        trace["init"] = msg.get("params")
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {
            "protocolVersion": msg["params"]["protocolVersion"], "capabilities": {"tools": {}},
            "serverInfo": {"name": "fake-mcp", "version": "1"}}})
    elif method == "tools/call":
        name = msg["params"]["name"]
        args = msg["params"].get("arguments")
        if name == "echo":
            for i, m in enumerate(("sampling/createMessage", "elicitation/create", "roots/list")):
                trace["rejected"][m] = (ask("srv-%d" % i, m).get("error") or {}).get("code")
            trace["ping"] = ask("srv-ping", "ping").get("result")
            send({"jsonrpc": "2.0", "method": "notifications/message", "params": {"level": "info", "data": "log"}})
            out.write(b"this line is not JSON\n")
            out.flush()
            sys.stderr.write("fake mcp server stderr line\n")
            sys.stderr.flush()
            body = {"trace": trace, "name": name, "cwd": os.getcwd(), "flag": os.environ.get("SELFTEST_MCP_FLAG"),
                    "secret": os.environ.get("SELFTEST_MCP_API_KEY"), "arguments": args}
            result(msg["id"], [{"type": "text", "text": json.dumps(body, ensure_ascii=False)}])
        elif name == "image":
            data = ("IMG:" + str((args or {}).get("label"))).encode("utf-8")
            result(msg["id"], [{"type": "text", "text": "made an image"},
                               {"type": "image", "mimeType": "image/png",
                                "data": base64.b64encode(data).decode("ascii")}])
        elif name == "plain":
            result(msg["id"], [{"type": "text", "text": "plain result"}])
        elif name == "fail":
            result(msg["id"], [{"type": "text", "text": "tool failed on purpose"}], isError=True)
        else:
            send({"jsonrpc": "2.0", "id": msg["id"],
                  "error": {"code": -32602, "message": "Unknown tool: " + str(name)}})
    elif "id" in msg:
        send({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": "Method not found"}})
'''


# ---------------------------------------------------------------------------
# 一時 HTTP サーバー (127.0.0.1)
# ---------------------------------------------------------------------------

class _Server(ThreadingHTTPServer):
    requests: List[Dict[str, Any]]


class _Handler(BaseHTTPRequestHandler):
    server: _Server

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - 標準のシグネチャ
        pass

    def _send(self, code: int, data: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _record(self, body: bytes) -> None:
        self.server.requests.append({"method": self.command, "path": self.path,
                                     "content_type": self.headers.get("Content-Type"), "body": body})

    def do_POST(self) -> None:  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self._record(body)
        if urllib.parse.urlsplit(self.path).path == "/file":
            try:
                text = json.loads(body.decode("utf-8"))["text"]
            except (ValueError, KeyError, TypeError):
                self._send(400, b"bad json", "text/plain")
                return
            self._send(200, ("FILE:" + text).encode("utf-8"), "application/octet-stream")
        else:
            self._send(404, b"not found", "text/plain")

    def do_GET(self) -> None:  # noqa: N802
        self._record(b"")
        parts = urllib.parse.urlsplit(self.path)
        if parts.path == "/echo":
            q = urllib.parse.parse_qs(parts.query).get("q", [""])[0]
            self._send(200, ("echo:" + q).encode("utf-8"), "text/plain; charset=utf-8")
        else:
            self._send(404, b"not found", "text/plain")


def start_server() -> _Server:
    server = _Server(("127.0.0.1", 0), _Handler)
    server.requests = []
    threading.Thread(target=server.serve_forever, name="selftest-http", daemon=True).start()
    return server


# ---------------------------------------------------------------------------
# 1. 定義の検証とプレースホルダ展開
# ---------------------------------------------------------------------------

CLI_DEF: Dict[str, Any] = {"type": "cli", "description": "convert",
                           "argv": [PY, "--text", "{text}", "--out", "{output}"], "output_ext": ".txt"}
HTTP_DEF: Dict[str, Any] = {"type": "http", "description": "local api", "url": "http://localhost:8000/api/generate",
                            "body": {"prompt": "{text}", "max_items": 20}, "output_ext": ".json"}
MCP_DEF: Dict[str, Any] = {"type": "mcp", "description": "mcp tool", "server": {"argv": [PY, "-I", "server.py"]},
                           "tool": "summarize", "arguments": {"text": "{text}", "max_items": 3}}


def check_definitions() -> None:
    norm, problem = actions.validate_action("convert_file", CLI_DEF)
    check("valid cli definition -> normalized (input required, defaults filled)",
          norm is not None and norm["input"] == "required" and norm["timeout_sec"] == actions.DEFAULT_TIMEOUT_SEC
          and norm["cwd"] == "" and norm["stdin"] is False and norm["env"] == {} and norm["output_ext"] == ".txt",
          problem or norm)
    norm, problem = actions.validate_action("local_api", HTTP_DEF)
    check("valid http definition (localhost) -> POST, response file, input required",
          norm is not None and norm["method"] == "POST" and norm["response"] == "file"
          and norm["input"] == "required" and norm["body"] == HTTP_DEF["body"], problem or norm)
    norm, problem = actions.validate_action("echo", {"type": "http", "description": "echo", "method": "get",
                                                     "url": "http://127.0.0.1:8000/echo?q={text}"})
    check("valid http GET definition (127.0.0.1, {text} in query) -> response text",
          norm is not None and norm["method"] == "GET" and norm["response"] == "text", problem or norm)

    example_defs, example_errors = actions.load_actions(Path(actions.__file__).resolve().parent / "actions.example.json")
    check("actions.example.json: the generic examples (count_lines / convert_file / local_api) are all valid "
          "(count_lines needs a file, writes none; convert_file needs a file; local_api needs text, saves a file)",
          not example_errors and sorted(example_defs) == ["convert_file", "count_lines", "local_api"]
          and actions.accepted_inputs(example_defs["count_lines"]) == (False, True)
          and example_defs["count_lines"]["input"] == "required"
          and not actions.produces_output(example_defs["count_lines"])
          and actions.accepted_inputs(example_defs["convert_file"]) == (False, True)
          and actions.accepted_inputs(example_defs["local_api"]) == (True, False)
          and example_defs["local_api"]["response"] == "file",
          (sorted(example_defs), example_errors))

    bad_names: List[Any] = ["", "Mytool", "1mytool", "_mytool", "my-tool", "my tool", "a" * 33, "con", "nul", "com1",
                            "lpt9", None, 5]
    accepted = [n for n in bad_names if actions.validate_action(n, CLI_DEF)[0] is not None]
    check("invalid names refused (uppercase / leading digit or _ / dash / space / >32 chars / device names / "
          "non-string)", not accepted, accepted)
    check("a 32-character lowercase name is accepted", actions.validate_action("a" * 32, CLI_DEF)[0] is not None)

    bad_urls = ["http://example.com/api", "https://127.0.0.1/api", "http://192.168.0.10:8000/api",
                "http://127.0.0.1.example.com/api", "http://user@127.0.0.1/api", "http://localhost@example.com/api",
                "ftp://127.0.0.1/api", "http://[::1]:8000/api", "http://{text}/api", "http://127.0.0.1:{text}/api",
                "http://127.0.0.1:99999/api", "http://127.0.0.1/a b"]
    refused = {u: actions.validate_action("local_api", {**HTTP_DEF, "url": u})[1] for u in bad_urls}
    check("non-localhost / non-http / userinfo / IPv6 / placeholder-in-host / bad port URLs are refused",
          all(refused.values()), [u for u, p in refused.items() if not p])

    others: Dict[str, Any] = {
        "unknown key": {**CLI_DEF, "shell": True},
        "placeholder in argv[0]": {**CLI_DEF, "argv": ["{text}", "x", "{output}"]},
        "output_ext without {output}": {**CLI_DEF, "argv": [PY, "{text}"]},
        "input none but {text} used": {**CLI_DEF, "input": "none"},
        "input required but nothing receives it": {"type": "cli", "description": "d", "argv": [PY],
                                                   "input": "required"},
        "MCP_* env": {**CLI_DEF, "env": {"MCP_X": "1"}},
        "relative cwd": {**CLI_DEF, "cwd": "tools"},
        "timeout too small": {**CLI_DEF, "timeout_sec": 1},
        "GET with a body": {**HTTP_DEF, "method": "GET"},
        "forbidden header": {**HTTP_DEF, "headers": {"Host": "example.com"}},
        "unknown type": {**CLI_DEF, "type": "shell"},
    }
    passed = [label for label, d in others.items() if actions.validate_action("bad", d)[0] is not None]
    check("other invalid definitions refused (unknown key / placeholder in argv[0] / missing receivers / MCP_ env "
          "/ relative cwd / timeout / GET body / forbidden header / type)", not passed, passed)

    not_absolute: Dict[str, Any] = {
        "cli bare name": {**CLI_DEF, "argv": ["python", *CLI_DEF["argv"][1:]]},
        "cli relative path": {**CLI_DEF, "argv": ["tools\\conv.exe", *CLI_DEF["argv"][1:]]},
        "cli dot-relative path": {**CLI_DEF, "argv": [".\\conv.exe", *CLI_DEF["argv"][1:]]},
        "cli drive-relative path": {**CLI_DEF, "argv": ["C:conv.exe", *CLI_DEF["argv"][1:]]},
        "mcp bare name": {**MCP_DEF, "server": {"argv": ["python", "-I", "server.py"]}},
        "mcp relative path": {**MCP_DEF, "server": {"argv": ["bin\\server.exe"]}},
    }
    problems = {label: actions.validate_action("bad", d)[1] for label, d in not_absolute.items()}
    check("argv[0] / server.argv[0] that is not an absolute path (bare command name, relative path) is refused "
          "with a reason naming argv[0]; an absolute path (sys.executable) is accepted",
          all(p and "argv[0]" in p and "absolute path" in p for p in problems.values())
          and actions.validate_action("ok", CLI_DEF)[0] is not None
          and actions.validate_action("ok", MCP_DEF)[0] is not None, problems)

    # --- type "mcp" ---
    norm, problem = actions.validate_action("summarize", MCP_DEF)
    check("valid mcp definition -> normalized (server cwd '' / env {}, response text, input required, no output, "
          "default timeout)",
          norm is not None and norm["type"] == "mcp" and norm["server"] == {"argv": [PY, "-I", "server.py"],
                                                                             "cwd": "", "env": {}}
          and norm["tool"] == "summarize" and norm["arguments"] == MCP_DEF["arguments"]
          and norm["response"] == "text" and norm["input"] == "required" and norm["output_ext"] == ""
          and norm["timeout_sec"] == actions.DEFAULT_TIMEOUT_SEC and not actions.produces_output(norm)
          and actions.accepted_inputs(norm) == (True, False), problem or norm)
    norm, problem = actions.validate_action("snap", {**MCP_DEF, "arguments": {"path": "{input}"}, "response": "file",
                                                     "output_ext": ".png", "timeout_sec": 120,
                                                     "server": {"argv": [PY], "cwd": "C:\\tools", "env": {"A": "1"}}})
    check("mcp response 'file' with output_ext, {input} in arguments, fixed server cwd / env -> produces a file, "
          "takes input_path",
          norm is not None and norm["response"] == "file" and actions.produces_output(norm)
          and actions.accepted_inputs(norm) == (False, True) and norm["server"]["cwd"] == "C:\\tools"
          and norm["server"]["env"] == {"A": "1"} and norm["timeout_sec"] == 120, problem or norm)
    _, argv_problem = actions.validate_action("bad", {**MCP_DEF, "server": {"argv": [PY, "--in={text}"]}})
    check("mcp: a placeholder in server.argv is refused (only the values in arguments are substituted)",
          argv_problem is not None and "server.argv" in argv_problem and "arguments" in argv_problem, argv_problem)
    bad_mcp: Dict[str, Any] = {
        "placeholder in server.argv[0]": {**MCP_DEF, "server": {"argv": ["{text}"]}},
        "{workspace} in server.argv": {**MCP_DEF, "server": {"argv": [PY, "{workspace}"]}},
        "placeholder in server.env": {**MCP_DEF, "server": {"argv": [PY], "env": {"K": "{text}"}}},
        "placeholder in server.cwd": {**MCP_DEF, "server": {"argv": [PY], "cwd": "{workspace}"}},
        "relative server.cwd": {**MCP_DEF, "server": {"argv": [PY], "cwd": "tools"}},
        "MCP_* in server.env": {**MCP_DEF, "server": {"argv": [PY], "env": {"MCP_X": "1"}}},
        "empty server.argv": {**MCP_DEF, "server": {"argv": []}},
        "server not an object": {**MCP_DEF, "server": [PY]},
        "unknown server key": {**MCP_DEF, "server": {"argv": [PY], "shell": True}},
        "unknown key": {**MCP_DEF, "url": "http://127.0.0.1/"},
        "no tool": {k: v for k, v in MCP_DEF.items() if k != "tool"},
        "bad tool name": {**MCP_DEF, "tool": "my tool"},
        "placeholder as tool": {**MCP_DEF, "tool": "{text}"},
        "arguments not an object": {**MCP_DEF, "arguments": ["{text}"]},
        "NaN in arguments": {**MCP_DEF, "arguments": {"x": float("nan"), "t": "{text}"}},
        "response file without output_ext": {**MCP_DEF, "response": "file"},
        "output_ext with response text and no {output}": {**MCP_DEF, "response": "text", "output_ext": ".txt"},
        "input none but {text} used": {**MCP_DEF, "input": "none"},
        "input required but nothing receives it": {**MCP_DEF, "arguments": {"n": 1}, "input": "required"},
        "stdin (cli only)": {**MCP_DEF, "stdin": True},
    }
    passed = [label for label, d in bad_mcp.items() if actions.validate_action("bad", d)[0] is not None]
    check("invalid mcp definitions refused (placeholders in server argv / env / cwd, relative cwd, MCP_ env, empty "
          "argv, unknown keys, bad tool, non-object / non-JSON arguments, response file without output_ext, "
          "input mismatches)", not passed, passed)


def check_expansion(tmp: Path) -> None:
    ws = tmp / "unit-ws"
    ws.mkdir()
    inp, out = ws / "in.txt", ws / "out.txt"
    defn, problem = actions.validate_action("expand", {
        "type": "cli", "description": "d",
        "argv": [PY, "{text}", '{"k": "{input}", "x": {y}}', "--out={output}", "{workspace}"],
        "cwd": "{workspace}", "env": {"EXPAND_VAR": "<{text}>"}, "output_ext": ".txt", "input": "optional"})
    if defn is None:
        check("expansion test definition is valid", False, problem)
        return
    text = "T {output} {input} {} ア"
    os.environ["MCP_SELFTEST_SECRET"] = "x"
    try:
        argv, cwd, env, stdin = actions.build_invocation(defn, text=text, input_abs=inp, output_abs=out, workspace=ws)
    finally:
        os.environ.pop("MCP_SELFTEST_SECRET", None)
    check("cli: placeholders replaced once (values are not re-expanded), other braces kept, argv[0] fixed",
          argv == [PY, text, '{"k": "' + str(inp) + '", "x": {y}}', "--out=" + str(out), str(ws)], argv)
    check("cli: cwd {workspace} and env values expanded; MCP_* removed from the child env; no stdin",
          cwd == ws and env.get("EXPAND_VAR") == f"<{text}>"
          and not any(k.upper().startswith("MCP_") for k in env) and stdin == b"", (cwd, env.get("EXPAND_VAR")))

    edef, problem = actions.validate_action("env_tool", {"type": "cli", "description": "d", "argv": [PY],
                                                          "env": {"SELFTEST_EXPLICIT_TOKEN": "explicit"}})
    secret_names = ["SELFTEST_SERVICE_API_KEY", "SELFTEST_CLIENT_SECRET", "SELFTEST_ACCESS_TOKEN",
                    "SELFTEST_DB_PASSWORD"]
    canaries = {**{n: "canary" for n in secret_names}, "SELFTEST_EXPLICIT_TOKEN": "parent",
                "SELFTEST_PLAIN_VAR": "kept"}
    os.environ.update(canaries)
    try:
        _, _, e_env, _ = actions.build_invocation(edef or {}, workspace=ws)
    finally:
        for key in canaries:
            os.environ.pop(key, None)
    upper_env = {k.upper(): v for k, v in e_env.items()}
    mixed = actions._child_env({"my_api_key": "x", "Github_Token": "x", "Db_Password": "x", "mcp_x": "x",
                                "Path": "p"}, {})
    check("cli env: parent variables named *API_KEY* / *SECRET* / *TOKEN* / *PASSWORD* (any case) are not inherited, "
          "other variables are; a secret-like name set explicitly in the action's env is kept",
          edef is not None and not any(n in upper_env for n in secret_names)
          and upper_env.get("SELFTEST_PLAIN_VAR") == "kept" and upper_env.get("SELFTEST_EXPLICIT_TOKEN") == "explicit"
          and mixed == {"Path": "p"},
          (problem, sorted(k for k in upper_env if k.startswith("SELFTEST_")), mixed))

    dropped = ["GOOGLE_APPLICATION_CREDENTIALS", "Aws_Shared_Credentials_File", "SSH_PRIVATE_KEY",
               "GH_AUTH_SETUP", "OAUTH_CLIENT_ID", "GITHUB_PAT", "azure_devops_pat", "PAT", "pat"]
    kept = ["PATH", "Path", "PATHEXT", "PSModulePath", "COMPAT", "PAT_DIR", "PATTERN", "SystemRoot"]
    filtered = actions._child_env({name: "x" for name in dropped + kept}, {})
    check("cli env: *CREDENTIAL* / *PRIVATE_KEY* / *AUTH* (any case) and names that are PAT or end with _PAT are not "
          "inherited; PATH / PATHEXT / PSModulePath and other names that merely contain PAT are kept",
          sorted(filtered) == sorted(kept), sorted(filtered))

    sdef, _ = actions.validate_action("stdin_tool", {"type": "cli", "description": "d", "argv": [PY], "stdin": True})
    s_argv, _, _, s_stdin = actions.build_invocation(sdef or {}, text="あいう {text}", workspace=ws)
    check("cli stdin: text passed as UTF-8 on stdin, argv unchanged",
          sdef is not None and s_argv == [PY] and s_stdin == "あいう {text}".encode("utf-8"))

    def refused(**kwargs: Any) -> bool:
        try:
            actions.build_invocation(kwargs.pop("defn"), **kwargs)
        except actions.ActionError:
            return True
        return False

    req_def, _ = actions.validate_action("convert_file", CLI_DEF)   # input required, produces a file
    none_def, _ = actions.validate_action("noin", {"type": "cli", "description": "d", "argv": [PY, "x"]})
    check("build_invocation refuses: missing required input / missing output path / text for a no-input action",
          req_def is not None and none_def is not None
          and refused(defn=req_def, text="", output_abs=out, workspace=ws)
          and refused(defn=req_def, text="x", workspace=ws)
          and refused(defn=none_def, text="x", workspace=ws)
          and actions.check_run_inputs(none_def or {}, text="", has_input=False) is None)

    # --- 置換した値で引数をオプションにできない (例: rg の --pre=x.bat)。allow_leading_dash: true のときだけ許可 ---
    dash_argv = [PY, "-I", "tool.py", "{text}", "{text}.txt", "--pattern={text}"]
    dash_def, problem = actions.validate_action("dash_tool", {"type": "cli", "description": "d", "argv": dash_argv})
    allow_def, allow_problem = actions.validate_action("dash_ok", {"type": "cli", "description": "d", "argv": dash_argv,
                                                                   "allow_leading_dash": True})
    if dash_def is None or allow_def is None:
        check("leading-dash test definitions are valid", False, (problem, allow_problem))
    else:
        try:
            actions.build_invocation(dash_def, text="--pre=x.bat", workspace=ws)
            message = ""
        except actions.ActionError as exc:
            message = str(exc)
        leading = ["-x", "/c calc", "  --pre=x.bat", "–Command x", "—x", "―x"]
        check("cli: text '--pre=x.bat' for an argv item that is a bare {text} -> ActionError (names "
              "allow_leading_dash); so are '-x', '/c ...', leading spaces + '--', and the dashes PowerShell accepts",
              dash_def["allow_leading_dash"] is False and "allow_leading_dash" in message and "{text}" in message
              and all(refused(defn=dash_def, text=t, workspace=ws) for t in leading), message)
        argv, _, _, _ = actions.build_invocation(dash_def, text="pre-x/y -z", workspace=ws)
        allowed, _, _, _ = actions.build_invocation(allow_def, text="--pre=x.bat", workspace=ws)
        check("cli: a value with '-' / '/' only inside is passed as is; the operator's own option form "
              "(--pattern={text}) is not checked; with \"allow_leading_dash\": true the leading '--' is passed "
              "through unchanged",
              argv == [PY, "-I", "tool.py", "pre-x/y -z", "pre-x/y -z.txt", "--pattern=pre-x/y -z"]
              and allowed == [PY, "-I", "tool.py", "--pre=x.bat", "--pre=x.bat.txt", "--pattern=--pre=x.bat"]
              and allow_def["allow_leading_dash"] is True, (argv, allowed))
    check("allow_leading_dash must be a boolean on cli actions and is unknown on http actions",
          actions.validate_action("d1", {"type": "cli", "description": "d", "argv": dash_argv,
                                         "allow_leading_dash": "yes"})[0] is None
          and actions.validate_action("d2", {**HTTP_DEF, "allow_leading_dash": True})[0] is None)

    hdef, problem = actions.validate_action("hexp", {
        "type": "http", "description": "d", "url": "http://127.0.0.1:9/x/{text}?o={output}",
        "body": {"t": "{text}", "list": ["{input}", 1, True], "raw": "{literal}"}, "headers": {"X-Mode": "fixed"},
        "output_ext": ".bin", "input": "optional"})
    if hdef is None:
        check("http expansion test definition is valid", False, problem)
        return
    run_json = tmp / "unit-run.json"
    text = "a b/&?ア{input}"
    argv, _, _, stdin = actions.build_invocation(hdef, text=text, input_abs=inp, output_abs=out, workspace=ws,
                                                 run_json_path=run_json)
    req = json.loads(run_json.read_text(encoding="utf-8"))

    def q(s: str) -> str:
        return urllib.parse.quote(s, safe="")

    check("http: URL values are URL-encoded, body string values replaced (others kept), Content-Type added",
          req["url"] == f"http://127.0.0.1:9/x/{q(text)}?o={q(str(out))}"
          and json.loads(req["body"]) == {"t": text, "list": [str(inp), 1, True], "raw": "{literal}"}
          and req["headers"] == {"X-Mode": "fixed", "Content-Type": "application/json"}
          and req["method"] == "POST" and req["response"] == "file" and req["output"] == str(out), req)
    check("http: the request is sent by a child 'python -X utf8 actions.py run-http <run.json>'",
          argv == [PY, "-X", "utf8", str(Path(actions.__file__).resolve()), "run-http", os.path.abspath(run_json)]
          and stdin == b"", argv)

    mdef, problem = actions.validate_action("mexp", {
        "type": "mcp", "description": "d", "server": {"argv": [PY, "-I", "srv.py", "--flag"], "env": {"SRV_MODE": "x"}},
        "tool": "echo", "input": "optional",
        "arguments": {"msg": "{text}", "{text}": "key kept", "nested": {"list": ["{input}", 1, True, None]},
                      "raw": "{literal}", "ws": "{workspace}"}})
    if mdef is None:
        check("mcp expansion test definition is valid", False, problem)
        return
    run_json = tmp / "unit-mcp-run.json"
    text = "T {input} {output} ア"
    os.environ["SELFTEST_MCP_API_KEY"] = "canary"
    try:
        argv, cwd, env, stdin = actions.build_invocation(mdef, text=text, input_abs=inp, workspace=ws,
                                                         run_json_path=run_json)
    finally:
        os.environ.pop("SELFTEST_MCP_API_KEY", None)
    req = json.loads(run_json.read_text(encoding="utf-8"))
    check("mcp: only the string values of arguments are replaced (once, not re-expanded; keys and non-strings kept); "
          "server argv / env are written as they are; the server cwd defaults to the workspace",
          req.get("kind") == "mcp" and req.get("tool") == "echo" and req.get("response") == "text"
          and req.get("output") is None
          and req.get("arguments") == {"msg": text, "{text}": "key kept", "nested": {"list": [str(inp), 1, True, None]},
                                       "raw": "{literal}", "ws": str(ws)}
          and req.get("server") == {"argv": [PY, "-I", "srv.py", "--flag"], "cwd": str(ws), "env": {"SRV_MODE": "x"}},
          req)
    upper_env = {k.upper() for k in env}
    check("mcp: run by a child 'python -X utf8 actions.py run-mcp <run.json>' (no stdin) whose env drops MCP_* and "
          "secret-like names (server.env is applied to the server only)",
          argv == [PY, "-X", "utf8", str(Path(actions.__file__).resolve()), "run-mcp", os.path.abspath(run_json)]
          and stdin == b"" and cwd == ws and "SELFTEST_MCP_API_KEY" not in upper_env and "SRV_MODE" not in upper_env
          and not any(k.startswith("MCP_") for k in upper_env), (argv, sorted(upper_env)[:5]))


# ---------------------------------------------------------------------------
# run-mcp (偽の stdio MCP サーバー)
# ---------------------------------------------------------------------------

def check_mcp_runner(tmp: Path, fake_mcp: Path) -> None:
    ws = tmp / "mcp-ws"
    ws.mkdir()
    pidfile = tmp / "mcp-server.pid"
    server = {"argv": [PY, "-I", str(fake_mcp), str(pidfile)], "env": {"SELFTEST_MCP_FLAG": "on"}}

    def run(name: str, defn: Dict[str, Any], **kwargs: Any) -> Tuple[Optional[int], str, str]:
        norm, problem = actions.validate_action(name, defn)
        if norm is None:
            return None, "", f"invalid definition: {problem}"
        argv, cwd, env, stdin = actions.build_invocation(norm, workspace=ws, run_json_path=tmp / f"{name}-run.json",
                                                         **kwargs)
        proc = subprocess.run(argv, cwd=str(cwd), env=env, input=stdin, capture_output=True, timeout=120)
        return proc.returncode, proc.stdout.decode("utf-8", "replace"), proc.stderr.decode("utf-8", "replace")

    text = 'mcp テスト {input} "q"'
    os.environ["SELFTEST_MCP_API_KEY"] = "canary"   # ブリッジ側にだけある秘密らしい変数 (サーバーへ渡らないこと)
    try:
        rc, out, err = run("mcp_echo", {"type": "mcp", "description": "echo", "server": server, "tool": "echo",
                                        "arguments": {"msg": "{text}", "n": 3, "{text}": "key"}}, text=text)
    finally:
        os.environ.pop("SELFTEST_MCP_API_KEY", None)
    try:
        body = json.loads(out)
    except ValueError:
        body = {}
    trace = body.get("trace") or {}
    init = trace.get("init") or {}
    check("run-mcp: initialize (client capabilities {}) -> notifications/initialized -> tools/call succeeds; the "
          "tool gets the arguments with only the string values replaced (keys and numbers kept)",
          rc == 0 and trace.get("methods") == ["initialize", "notifications/initialized", "tools/call"]
          and init.get("capabilities") == {} and init.get("protocolVersion") == actions.MCP_PROTOCOL_VERSION
          and body.get("name") == "echo" and body.get("arguments") == {"msg": text, "n": 3, "{text}": "key"},
          (rc, out[-600:], err[-1500:]))
    check("run-mcp: requests from the server (sampling/createMessage, elicitation/create, roots/list) are refused "
          "with -32601; ping gets an empty result; a notification and a non-JSON stdout line are skipped",
          trace.get("rejected") == {m: -32601 for m in ("sampling/createMessage", "elicitation/create", "roots/list")}
          and trace.get("ping") == {} and "refused a request from the MCP server" in err and "not JSON-RPC" in err,
          (trace.get("rejected"), trace.get("ping"), err[-800:]))
    same_cwd = False
    with contextlib.suppress(OSError, TypeError):
        same_cwd = os.path.samefile(str(body.get("cwd")), ws)
    check("run-mcp: the server runs in the workspace (no server.cwd), gets server.env but not the bridge's "
          "secret-like variables; its stderr is passed through",
          same_cwd and body.get("flag") == "on" and body.get("secret") is None
          and "fake mcp server stderr line" in err, (body.get("cwd"), body.get("flag"), body.get("secret")))
    pid = wait_pid(pidfile, 5)
    check("run-mcp: the server process has exited when run-mcp returns", pid is not None and pid_exited(pid, 5000), pid)

    image = ws / "image-out.png"
    rc, out, err = run("mcp_image", {"type": "mcp", "description": "image", "server": server, "tool": "image",
                                     "arguments": {"label": "{text}"}, "response": "file", "output_ext": ".png"},
                       text="cat", output_abs=image)
    check("run-mcp response 'file': the first binary item (base64 image) is saved to the output file; stdout "
          "reports the save and the tool's text",
          rc == 0 and image.is_file() and image.read_bytes() == b"IMG:cat" and "saved 7 bytes (image/png)" in out
          and "made an image" in out, (rc, out, err[-800:]))
    plain = ws / "plain-out.txt"
    rc, out, err = run("mcp_plain", {"type": "mcp", "description": "plain", "server": server, "tool": "plain",
                                     "response": "file", "output_ext": ".txt"}, output_abs=plain)
    check("run-mcp response 'file' with a text-only result: the text is saved",
          rc == 0 and plain.is_file() and plain.read_bytes() == b"plain result" and "saved 12 bytes (text)" in out,
          (rc, out, err[-800:]))

    rc, out, err = run("mcp_fail", {"type": "mcp", "description": "fail", "server": server, "tool": "fail"})
    check("run-mcp: a tool result with isError -> exit 1, its text on stdout, the reason on stderr",
          rc == 1 and "tool failed on purpose" in out and "isError" in err, (rc, out, err[-800:]))
    rc, out, err = run("mcp_unknown", {"type": "mcp", "description": "x", "server": server, "tool": "no_such_tool"})
    check("run-mcp: a JSON-RPC error from tools/call -> exit 1 with the error code on stderr",
          rc == 1 and "-32602" in err and "tools/call" in err, (rc, out, err[-800:]))
    rc, out, err = run("mcp_gone", {"type": "mcp", "description": "x", "tool": "echo",
                                    "server": {"argv": [PY, "-I", "-c", "import sys; sys.exit(0)"]}})
    check("run-mcp: a server that exits without replying -> exit 1 (it closed its output / could not be sent "
          "initialize)",
          rc == 1 and "initialize" in err and ("closed its output" in err or "could not send" in err),
          (rc, out, err[-800:]))
    rc, out, err = run("mcp_missing", {"type": "mcp", "description": "x", "tool": "echo",
                                       "server": {"argv": [str(tmp / "no-such-server.exe")]}})
    check("run-mcp: a server program that does not exist -> exit 1 (could not start)",
          rc == 1 and "could not start" in err, (rc, out, err[-800:]))


# ---------------------------------------------------------------------------
# 4. action_admin.py
# ---------------------------------------------------------------------------

@contextlib.contextmanager
def admin_paths(actions_file: Path, test_root: Path) -> Iterator[None]:
    """action_admin が使う actions.json / .action-test をテスト中だけ一時フォルダへ向ける
    (actions の関数は既定引数で ACTIONS_FILE を束縛しているので、既定値も差し替える)。"""
    saved = (actions.ACTIONS_FILE, actions.read_actions_file.__defaults__, actions.load_actions.__defaults__,
             actions.save_actions.__defaults__, action_admin.TEST_ROOT)
    actions.ACTIONS_FILE = actions_file
    actions.read_actions_file.__defaults__ = (actions_file,)
    actions.load_actions.__defaults__ = (actions_file,)
    actions.save_actions.__defaults__ = (actions_file,)
    action_admin.TEST_ROOT = test_root
    try:
        yield
    finally:
        (actions.ACTIONS_FILE, actions.read_actions_file.__defaults__, actions.load_actions.__defaults__,
         actions.save_actions.__defaults__, action_admin.TEST_ROOT) = saved


def admin(*args: str) -> Tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = action_admin.main(list(args))
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 1
    return rc, out.getvalue(), err.getvalue()


def check_admin(tmp: Path, fake: Path, fake_mcp: Path) -> None:
    real = actions.ACTIONS_FILE
    real_before = real.read_bytes() if real.exists() else None
    real_test_root = action_admin.TEST_ROOT
    test_root_existed = real_test_root.exists()
    af = tmp / "admin" / "actions.json"
    af.parent.mkdir()
    test_root = tmp / "admin" / "action-test"

    def saved() -> Dict[str, Any]:
        return actions.read_actions_file(af)

    with admin_paths(af, test_root):
        rc, out, err = admin("add-cli", "echo_tool", "--desc", "echo for selftest", "--ext", "txt", "--",
                             PY, "-I", str(fake), "write", "{output}", "{text}")
        d = saved().get("echo_tool") or {}
        check("add-cli registers the action (exe resolved to an absolute path, --ext normalized, input required)",
              rc == 0 and d.get("argv") == [os.path.abspath(PY), "-I", str(fake), "write", "{output}", "{text}"]
              and d.get("output_ext") == ".txt" and d.get("input") == "required" and d.get("type") == "cli",
              (rc, err.strip(), d))

        rc, _, err = admin("add-cli", "echo_tool", "--desc", "again", "--", PY, "{text}")
        check("add-cli refuses to overwrite an existing action without --force",
              rc == 1 and "--force" in err and (saved().get("echo_tool") or {}).get("description") == "echo for selftest",
              (rc, err.strip()))

        rc1, _, err1 = admin("add-cli", "no_receiver", "--desc", "x", "--", PY, "-I", str(fake), "write",
                             "output", "text")   # PowerShell で波かっこが消えた状態
        rc2, _, err2 = admin("add-cli", "no_output", "--desc", "x", "--ext", ".txt", "--", PY, "-I", str(fake),
                             "write", "out.txt", "{text}")
        rc3, _, err3 = admin("add-cli", "req_nothing", "--desc", "x", "--input", "required", "--", PY, "x")
        names = set(saved())
        check("add-cli refuses missing placeholders (no {input}/{text} receiver, --ext without {output}, "
              "--input required with nothing to receive) and saves nothing",
              (rc1, rc2, rc3) == (1, 1, 1) and "入力の受け口" in err1 and "{output}" in err2 and "入力の受け口" in err3
              and not {"no_receiver", "no_output", "req_nothing"} & names,
              ((rc1, err1.strip()), (rc2, err2.strip()), (rc3, err3.strip()), sorted(names)))

        rc, out, err = admin("list")
        check("list shows the registered action", rc == 0 and "echo_tool" in out and "input=required" in out,
              (rc, out, err))

        rc, out, err = admin("test", "echo_tool", "--text", "admin テスト {output}")
        outputs = sorted((test_root / "echo_tool").glob("output-*.txt"))
        content = outputs[-1].read_text(encoding="utf-8") if outputs else None
        check("test runs the action in the test folder and reports OK (output file created)",
              rc == 0 and "Result      : OK" in out and content == "generated:admin テスト {output}",
              (rc, out[-800:], err, content))

        rc, out, err = admin("test", "echo_tool")
        check("test refuses to run a required-input action without --text / --input-file",
              rc == 1 and "needs" in err, (rc, err))

        rc, out, err = admin("remove", "echo_tool")
        rc_again, _, err_again = admin("remove", "echo_tool")
        check("remove deletes the action; removing it again is an error",
              rc == 0 and "echo_tool" not in saved() and rc_again == 1, (rc, err, rc_again, err_again))

        # --- add-mcp ---
        rc, out, err = admin("add-mcp", "mcp_echo", "--desc", "mcp echo for selftest", "--tool", "echo",
                             "--arg", "msg={text}", "--arg", "n=3", "--env", "SELFTEST_MCP_FLAG=on",
                             "--timeout", "60", "--", PY, "-I", str(fake_mcp))
        d = saved().get("mcp_echo") or {}
        check("add-mcp registers a type 'mcp' action (server exe resolved to an absolute path, arguments from --arg "
              "with typed values, server env, input required, response text)",
              rc == 0 and d.get("type") == "mcp" and d.get("tool") == "echo"
              and d.get("server") == {"argv": [os.path.abspath(PY), "-I", str(fake_mcp)], "cwd": "",
                                      "env": {"SELFTEST_MCP_FLAG": "on"}}
              and d.get("arguments") == {"msg": "{text}", "n": 3} and d.get("input") == "required"
              and d.get("response") == "text" and d.get("timeout_sec") == 60, (rc, err.strip(), d))

        args_file = tmp / "admin" / "mcp-args.json"
        args_file.write_text(json.dumps({"label": "{text}", "size": {"w": 2}, "extra": "old"}), encoding="utf-8")
        rc, out, err = admin("add-mcp", "mcp_image", "--desc", "mcp image for selftest", "--tool", "image",
                             "--args-file", str(args_file), "--arg", "extra=new", "--ext", "png", "--",
                             PY, "-I", str(fake_mcp))
        d = saved().get("mcp_image") or {}
        check("add-mcp --args-file + --arg (merged, --arg wins); --ext without --response -> response file",
              rc == 0 and d.get("arguments") == {"label": "{text}", "size": {"w": 2}, "extra": "new"}
              and d.get("response") == "file" and d.get("output_ext") == ".png", (rc, err.strip(), d))

        refusals = {
            "placeholder in the server command": admin("add-mcp", "bad_mcp1", "--desc", "x", "--tool", "echo", "--arg",
                                                       "m={text}", "--", PY, "-I", str(fake_mcp), "{text}"),
            "placeholder in --env": admin("add-mcp", "bad_mcp2", "--desc", "x", "--tool", "echo", "--arg", "m={text}",
                                          "--env", "K={text}", "--", PY),
            "--response file without --ext": admin("add-mcp", "bad_mcp3", "--desc", "x", "--tool", "echo", "--arg",
                                                   "m={text}", "--response", "file", "--", PY),
            "no {text}/{input} receiver": admin("add-mcp", "bad_mcp4", "--desc", "x", "--tool", "echo", "--arg",
                                                "m=text", "--", PY),
            "placeholder in --cwd": admin("add-mcp", "bad_mcp5", "--desc", "x", "--tool", "echo", "--arg", "m={text}",
                                          "--cwd", "{workspace}", "--", PY),
            "no server command": admin("add-mcp", "bad_mcp6", "--desc", "x", "--tool", "echo", "--arg", "m={text}"),
            "no --tool": admin("add-mcp", "bad_mcp7", "--desc", "x", "--arg", "m={text}", "--", PY),
        }
        names = set(saved())
        check("add-mcp refuses placeholders in the server command / --env / --cwd, --response file without --ext, a "
              "missing receiver, a missing command or --tool, and saves nothing",
              all(rc != 0 for rc, _, _ in refusals.values())
              and not {f"bad_mcp{i}" for i in range(1, 8)} & names
              and "プレースホルダ" in refusals["placeholder in the server command"][2]
              and "--ext" in refusals["--response file without --ext"][2],
              {k: (rc, e.strip()[-200:]) for k, (rc, _, e) in refusals.items()})

        rc, out, err = admin("list")
        rc_show, show, _ = admin("show", "mcp_echo")
        check("list shows the mcp actions; show prints the server command, tool and arguments",
              rc == 0 and "mcp_echo" in out and "mcp " in out and rc_show == 0 and "Tool        : echo" in show
              and "MCP server" in show and '"msg": "{text}"' in show, (out, show))

        rc, out, err = admin("test", "mcp_echo", "--text", "admin mcp テスト")
        check("test runs the mcp action (run-mcp + the fake server) and reports OK with the tool's output",
              rc == 0 and "Result      : OK" in out and "admin mcp テスト" in out and "Tool        : echo" in out,
              (rc, out[-1500:], err))
        rc, out, err = admin("test", "mcp_image", "--text", "dog")
        outputs = sorted((test_root / "mcp_image").glob("output-*.png"))
        check("test of a response-file mcp action saves the tool's image in the test folder",
              rc == 0 and "Result      : OK" in out and bool(outputs) and outputs[-1].read_bytes() == b"IMG:dog",
              (rc, out[-1500:], err, outputs))
        for name in ("mcp_echo", "mcp_image"):
            admin("remove", name)

    after = real.read_bytes() if real.exists() else None
    check("the real actions.json / .action-test were not touched",
          after == real_before and real_test_root.exists() == test_root_existed and actions.ACTIONS_FILE == real)


# ---------------------------------------------------------------------------
# 2, 3, 5. JobManager 経由の action_run
# ---------------------------------------------------------------------------

class NeverLauncher:
    def start(self, cwd: Path, stdin_data: bytes) -> Any:
        raise RuntimeError("edit jobs must not run in this test")


def job_tool(jm: jobs.JobManager, name: str, args: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
    res = jm.call_tool(name, args)
    return json.loads(res["content"][0]["text"]), bool(res.get("isError"))


def get(jm: jobs.JobManager, job_id: str) -> Dict[str, Any]:
    return job_tool(jm, "job_get", {"job_id": job_id, "detail": "full"})[0] if job_id else {}


def wait_for(jm: jobs.JobManager, job_id: str, states: Any = jobs.TERMINAL, timeout: float = 60.0) -> Dict[str, Any]:
    deadline = time.time() + timeout
    info = get(jm, job_id)
    while job_id and info.get("state") not in states and time.time() < deadline:
        time.sleep(0.1)
        info = get(jm, job_id)
    return info


def run_action(jm: jobs.JobManager, args: Dict[str, Any]) -> Tuple[str, Dict[str, Any], bool]:
    payload, is_error = job_tool(jm, "action_run", args)
    return str(payload.get("job_id") or ""), payload, is_error


def report_text(info: Dict[str, Any]) -> str:
    return str((info.get("report") or {}).get("result") or "")


def output_file(ws: Path, info: Dict[str, Any]) -> Optional[Path]:
    rel = (info.get("output") or {}).get("path")
    return ws / rel if isinstance(rel, str) else None


def check_jobs(tmp: Path, fake: Path, fake_mcp: Path, server: _Server, managers: List[jobs.JobManager]) -> None:
    ws = tmp / "ws"
    ws.mkdir()
    pidfile = tmp / "sleeper.pid"
    port = server.server_address[1]
    base = [PY, "-I", str(fake)]
    mcp_server = {"argv": [PY, "-I", str(fake_mcp)]}
    defs: Dict[str, Any] = {
        "gen_text": {"type": "cli", "description": "write text to a file", "argv": [*base, "write", "{output}", "{text}"],
                     "output_ext": ".txt"},
        "no_output": {"type": "cli", "description": "exit 0 without output", "argv": [*base, "nowrite", "{output}"],
                      "output_ext": ".txt"},
        "sleeper": {"type": "cli", "description": "sleep", "argv": [*base, "sleep", str(pidfile)]},
        "slow_gen": {"type": "cli", "description": "slow write", "argv": [*base, "slowwrite", "{output}", "{text}"],
                     "output_ext": ".txt"},
        "copy_file": {"type": "cli", "description": "copy", "argv": [*base, "copy", "{input}", "{output}"],
                      "output_ext": ".txt"},
        "http_file": {"type": "http", "description": "http file", "url": f"http://127.0.0.1:{port}/file",
                      "body": {"text": "{text}", "n": 1}, "output_ext": ".bin"},
        "http_text": {"type": "http", "description": "http text", "method": "GET",
                      "url": f"http://127.0.0.1:{port}/echo?q={{text}}"},
        "mcp_echo": {"type": "mcp", "description": "mcp echo", "server": mcp_server, "tool": "echo",
                     "arguments": {"msg": "{text}"}},
        "mcp_image": {"type": "mcp", "description": "mcp image", "server": mcp_server, "tool": "image",
                      "arguments": {"label": "fixed"}, "response": "file", "output_ext": ".png"},
    }
    problems = {n: actions.validate_action(n, d)[1] for n, d in defs.items()}
    check("job test definitions are valid", not any(problems.values()), problems)
    actions_file = tmp / "jobs-actions.json"
    actions.save_actions(defs, actions_file)

    m = jobs.JobManager(NeverLauncher(), root=tmp / "jobs", poll_interval=0.05,
                        workspace_root=workspace.check_root(str(ws)), actions_path=actions_file)
    m.prepare()
    managers.append(m)
    m.start()

    payload, is_error = job_tool(m, "action_list", {})
    listed = payload.get("actions") or []
    dumped = json.dumps(payload, ensure_ascii=False)
    check("action_list lists the registered actions without argv / url / server / tool / arguments / local paths",
          not is_error and [a.get("name") for a in listed] == sorted(defs)
          and not any({"argv", "url", "cwd", "env", "server", "tool", "arguments"} & set(a) for a in listed)
          and "fake_action" not in dumped and "fake_mcp" not in dumped and "127.0.0.1" not in dumped
          and {a.get("name"): a.get("type") for a in listed}.get("mcp_echo") == "mcp", payload)
    run_props = actions.ACTION_TOOLS[1]["inputSchema"]["properties"]
    check(f"action_run schema: wait_sec is an integer 0-{jobs.WAIT_MAX_SEC} (== jobs.WAIT_MAX_SEC), default 0",
          run_props.get("wait_sec", {}).get("type") == "integer" and run_props["wait_sec"].get("minimum") == 0
          and run_props["wait_sec"].get("maximum") == actions.RUN_WAIT_MAX_SEC == jobs.WAIT_MAX_SEC
          and run_props["wait_sec"].get("default") == 0, run_props.get("wait_sec"))
    label_prop = run_props.get("label", {})
    check(f"action_run schema: optional label, a string of 1-{jobs.LABEL_MAX_CHARS} characters (RUN_LABEL_MAX_CHARS "
          "== jobs.LABEL_MAX_CHARS) without a JSON Schema pattern (Japanese allowed); name stays the only required "
          "argument",
          set(run_props) == {"name", "text", "input_path", "after", "wait_sec", "label"}
          and label_prop.get("type") == "string" and label_prop.get("minLength") == 1
          and label_prop.get("maxLength") == actions.RUN_LABEL_MAX_CHARS == jobs.LABEL_MAX_CHARS
          and "pattern" not in label_prop and "after" in label_prop.get("description", "")
          and actions.ACTION_TOOLS[1]["inputSchema"].get("required") == ["name"], label_prop)

    # --- 2. 偽 CLI: 成功 / output_missing / 取消 ---
    text = "こんにちは {output} テスト"
    jid, payload, is_error = run_action(m, {"name": "gen_text", "text": text})
    info = wait_for(m, jid)
    out = output_file(ws, info)
    check("cli action: succeeded, output file outputs/gen_text/<job_id>.txt has the expected content",
          not is_error and info.get("state") == "succeeded" and info.get("exit_code") == 0
          and (info.get("output") or {}).get("path") == f"outputs/gen_text/{jid}.txt" == payload.get("output_path")
          and out is not None and out.is_file() and out.read_text(encoding="utf-8") == "generated:" + text,
          (payload, info.get("state"), info.get("reason"), info.get("output")))
    check("cli action: job_get report contains the action's stdout", f"wrote {jid}.txt" in report_text(info),
          report_text(info))

    before_ids = jobs.list_job_ids(m.root)
    _, dash_payload, dash_error = run_action(m, {"name": "gen_text", "text": "--pre=x.bat"})
    check("action_run with text '--pre=x.bat' for a bare {text} argument -> invalid_input at once (mentions "
          "allow_leading_dash), no job created",
          dash_error and dash_payload.get("error") == "invalid_input"
          and "allow_leading_dash" in str(dash_payload.get("message")) and "job_id" not in dash_payload
          and jobs.list_job_ids(m.root) == before_ids, dash_payload)

    jid, _, _ = run_action(m, {"name": "no_output"})
    info = wait_for(m, jid)
    check("cli action exits 0 without creating its output -> failed (output_missing)",
          info.get("state") == "failed" and info.get("reason") == "output_missing" and info.get("exit_code") == 0
          and info.get("output") is None, (info.get("state"), info.get("reason"), info.get("output")))

    jid, _, _ = run_action(m, {"name": "sleeper", "label": "睡眠テスト"})
    pid = wait_pid(pidfile)
    busy_payload, busy = job_tool(m, "action_run", {"name": "gen_text", "text": "x"})
    cancel_payload, cancel_error = job_tool(m, "job_cancel", {"job_id": jid})
    info = wait_for(m, jid)
    check("while an action runs, another action_run (without after) is busy",
          busy and busy_payload.get("error") == "busy" and busy_payload.get("active_job_id") == jid, busy_payload)
    check("busy: active_jobs shows the running action's label",
          [(j.get("job_id"), j.get("mode"), j.get("label")) for j in busy_payload.get("active_jobs") or []]
          == [(jid, "action", "睡眠テスト")], busy_payload.get("active_jobs"))
    check("cancel a running action -> cancelled, the process is killed",
          pid is not None and not cancel_error and cancel_payload.get("cancel_requested") is True
          and info.get("state") == "cancelled" and pid_exited(pid),
          (pid, cancel_payload, info.get("state"), info.get("reason")))

    # --- 3. ローカル HTTP: response file / text ---
    text = "こんにちは a&b=c/d?"
    jid, payload, is_error = run_action(m, {"name": "http_file", "text": text})
    info = wait_for(m, jid)
    out = output_file(ws, info)
    posts = [r for r in server.requests if r["method"] == "POST" and r["path"] == "/file"]
    check("http response=file: succeeded, the response body is saved as outputs/http_file/<job_id>.bin",
          not is_error and info.get("state") == "succeeded" and out is not None and out.name == f"{jid}.bin"
          and out.is_file() and out.read_bytes() == ("FILE:" + text).encode("utf-8"),
          (info.get("state"), info.get("reason"), info.get("output"), report_text(info)))
    check("http response=file: the server got a JSON body with {text} replaced",
          len(posts) == 1 and (posts[0]["content_type"] or "").startswith("application/json")
          and json.loads(posts[0]["body"].decode("utf-8")) == {"text": text, "n": 1}, posts)

    jid, payload, is_error = run_action(m, {"name": "http_text", "text": text})
    info = wait_for(m, jid)
    gets = [r for r in server.requests if r["method"] == "GET"]
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(gets[-1]["path"]).query) if gets else {}
    check("http response=text: succeeded, no output file, the response text is in job_get's report",
          not is_error and info.get("state") == "succeeded" and info.get("output") is None
          and "output_path" not in payload and ("echo:" + text) in report_text(info),
          (info.get("state"), info.get("reason"), report_text(info)))
    check("http response=text: {text} was URL-encoded into the query (decoded back exactly)",
          query.get("q") == [text], gets)

    # --- MCP アクション: action_run(wait_sec) の 1 回の呼び出しで結果まで ---
    before_ids = jobs.list_job_ids(m.root)
    check(f"action_run wait_sec must be an integer 0-{jobs.WAIT_MAX_SEC} (-1, {jobs.WAIT_MAX_SEC + 1}, '5', 1.5, true, "
          "null -> INVALID_PARAMS); no job is created",
          all(invalid_params(lambda w=w: m.call_tool("action_run", {"name": "gen_text", "text": "x", "wait_sec": w}))
              for w in (-1, jobs.WAIT_MAX_SEC + 1, "5", 1.5, True, None))
          and jobs.list_job_ids(m.root) == before_ids)
    check("action_run with a bad label (blank, 41 characters, leading '-' / '.', symbols, emoji, control characters, "
          "null, non-strings) -> INVALID_PARAMS; no job is created",
          all(invalid_params(lambda b=b: m.call_tool("action_run", {"name": "gen_text", "text": "x", "label": b}))
              for b in BAD_LABELS)
          and jobs.list_job_ids(m.root) == before_ids)
    text = "mcp ジョブ 42"
    started = time.monotonic()
    payload, is_error = job_tool(m, "action_run", {"name": "mcp_echo", "text": text, "wait_sec": 30})
    elapsed = time.monotonic() - started
    check("action_run(mcp_echo, wait_sec=30): one call returns the finished job (job_get summary: succeeded, "
          "exit_code 0, the MCP tool's text in the report) plus waited_sec",
          not is_error and payload.get("state") == "succeeded" and payload.get("exit_code") == 0
          and payload.get("mode") == "action" and payload.get("action") == "mcp_echo"
          and isinstance(payload.get("waited_sec"), int) and elapsed < 30
          and f'"msg": "{text}"' in report_text(payload) and '"tools/call"' in report_text(payload),
          (payload.get("state"), payload.get("reason"), payload.get("waited_sec"), report_text(payload)[-800:]))
    payload, is_error = job_tool(m, "action_run", {"name": "mcp_image", "wait_sec": 30})
    out = output_file(ws, payload)
    check("action_run(mcp_image, wait_sec=30): response 'file' saves the tool's image as "
          "outputs/mcp_image/<job_id>.png in one call",
          not is_error and payload.get("state") == "succeeded" and out is not None
          and out.name == f"{payload.get('job_id')}.png" and out.is_file() and out.read_bytes() == b"IMG:fixed",
          (payload.get("state"), payload.get("reason"), payload.get("output"), report_text(payload)[-800:]))

    # --- 5. after による予約実行 ---
    chain_label = "変換 チェーン-1.v2"
    parent, ppay, perr = run_action(m, {"name": "slow_gen", "text": "chain", "label": f"  {chain_label}  "})
    child, cpay, cerr = run_action(m, {"name": "copy_file", "input_path": str(ppay.get("output_path") or ""),
                                       "after": parent})
    early = get(m, child)
    check("action_run(after=<active job>) is accepted as scheduled (pending, waiting for the parent)",
          not perr and not cerr and cpay.get("scheduled_after") == parent and early.get("state") == "pending"
          and early.get("waiting_for") == parent, (ppay, cpay, early))
    check("label: action_run stores the label without the surrounding spaces and echoes it; the action scheduled "
          "with after (no label) inherits it (reply, job_get, job.json)",
          ppay.get("label") == chain_label and cpay.get("label") == chain_label and early.get("label") == chain_label
          and (jobs.read_json(m.root / child / "job.json") or {}).get("label") == chain_label,
          (ppay.get("label"), cpay.get("label"), early.get("label")))
    payload, _ = job_tool(m, "job_wait", {"label": chain_label, "timeout_sec": 30})
    check("job_wait(label=...) waits for the parent and the scheduled action with that label",
          payload.get("done") is True and [j.get("job_id") for j in payload.get("jobs") or []] == [parent, child]
          and [j.get("state") for j in payload.get("jobs") or []] == ["succeeded", "succeeded"], payload)
    pinfo = wait_for(m, parent)
    cinfo = wait_for(m, child)
    prec = jobs.read_json(m.root / parent / "job.json") or {}
    crec = jobs.read_json(m.root / child / "job.json") or {}
    out = output_file(ws, cinfo)
    check("scheduled action starts after the parent finished and turns the parent's output into its own file",
          pinfo.get("state") == "succeeded" and cinfo.get("state") == "succeeded"
          and isinstance(crec.get("started_at"), (int, float)) and isinstance(prec.get("finished_at"), (int, float))
          and crec["started_at"] >= prec["finished_at"]
          and out is not None and out.is_file() and out.read_text(encoding="utf-8") == "copied:generated:chain",
          (pinfo.get("state"), cinfo.get("state"), cinfo.get("reason"), prec.get("finished_at"),
           crec.get("started_at")))

    # --- label: 終了済みのジョブへの after でも継承、明示した label が優先。job_list / job_wait で絞り込む ---
    inherit, ipay, ierr = run_action(m, {"name": "gen_text", "text": "inherit", "after": parent, "wait_sec": 30})
    override, opay, oerr = run_action(m, {"name": "gen_text", "text": "override", "after": parent,
                                          "label": "別ラベル", "wait_sec": 30})
    check("action_run(after=<finished job>): the label is inherited when omitted, an explicit label wins "
          "(wait_sec replies with the job_get summary, which shows the label)",
          not ierr and ipay.get("state") == "succeeded" and ipay.get("label") == chain_label
          and not oerr and opay.get("state") == "succeeded" and opay.get("label") == "別ラベル", (ipay, opay))
    listed, _ = job_tool(m, "job_list", {"label": chain_label})
    other, _ = job_tool(m, "job_list", {"label": "別ラベル"})
    check("job_list(label=...) lists only the action jobs with that label, newest first",
          [j.get("job_id") for j in listed.get("jobs") or []] == [inherit, child, parent] and listed.get("total") == 3
          and all(j.get("mode") == "action" and j.get("label") == chain_label for j in listed.get("jobs") or [])
          and [j.get("job_id") for j in other.get("jobs") or []] == [override], (listed, other))
    payload, _ = job_tool(m, "job_wait", {"label": chain_label, "timeout_sec": 30})
    check("job_wait(label=...) when every job with that label has finished -> {done: true, waited_sec: 0, jobs: []}",
          payload == {"done": True, "waited_sec": 0, "jobs": []}, payload)

    # --- wait_sec: 時間内に終わらなければ running、after の予約実行は待たずに返る ---
    started = time.monotonic()
    sid, spay, serr = run_action(m, {"name": "sleeper", "wait_sec": 1})
    elapsed = time.monotonic() - started
    check("action_run(sleeper, wait_sec=1): returns after about 1 s with job_id, state running, waited_sec and a "
          "message pointing to job_wait",
          not serr and bool(sid) and spay.get("state") == "running" and spay.get("waited_sec") in (1, 2)
          and 0.9 <= elapsed < 5 and "job_wait" in str(spay.get("message")), (spay, round(elapsed, 2)))
    started = time.monotonic()
    cid, cpay, cerr = run_action(m, {"name": "gen_text", "text": "after the sleeper", "after": sid, "wait_sec": 30})
    elapsed = time.monotonic() - started
    check("action_run(after=<running job>, wait_sec=30): scheduled, so it returns at once (state pending, "
          "scheduled_after, waited_sec 0)",
          not cerr and bool(cid) and cpay.get("state") == "pending" and cpay.get("scheduled_after") == sid
          and cpay.get("waited_sec") == 0 and elapsed < 3, (cpay, round(elapsed, 2)))
    if sid:
        job_tool(m, "job_cancel", {"job_id": sid})
    sinfo = wait_for(m, sid)
    cinfo = wait_for(m, cid)
    check("the sleeper is cancelled and the action scheduled after it ends with parent_failed",
          sinfo.get("state") == "cancelled" and cinfo.get("state") == "failed"
          and cinfo.get("reason") == "parent_failed", (sinfo.get("state"), cinfo.get("state"), cinfo.get("reason")))


# ---------------------------------------------------------------------------

def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
    if sys.platform != "win32":
        print("actions_selftest.py requires Windows.")
        return 1
    tmp = Path(tempfile.mkdtemp(prefix="actions-selftest-"))
    managers: List[jobs.JobManager] = []
    server: Optional[_Server] = None
    log = io.StringIO()
    try:
        fake = tmp / "fake_action.py"
        fake.write_text(FAKE_ACTION, encoding="utf-8")
        fake_mcp = tmp / "fake_mcp_server.py"
        fake_mcp.write_text(FAKE_MCP_SERVER, encoding="utf-8")
        with contextlib.redirect_stderr(log):
            try:
                section("definitions", check_definitions)
                section("expansion", check_expansion, tmp)
                section("mcp runner", check_mcp_runner, tmp, fake_mcp)
                section("action_admin", check_admin, tmp, fake, fake_mcp)
                server = start_server()
                section("jobs", check_jobs, tmp, fake, fake_mcp, server, managers)
            finally:
                for jm in managers:
                    with contextlib.suppress(Exception):
                        jm.shutdown(timeout=60)
                if server is not None:
                    server.shutdown()
                    server.server_close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    passed = sum(_results)
    print(f"\n{passed}/{len(_results)} passed")
    if not all(_results):
        print("\n--- log (stderr, last part) ---")
        print(log.getvalue()[-6000:])
    return 0 if all(_results) else 1


if __name__ == "__main__":
    sys.exit(main())
