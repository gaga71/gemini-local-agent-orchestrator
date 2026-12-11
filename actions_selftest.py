#!/usr/bin/env python3
"""外部ソフト連携 (actions.py / action_admin.py / jobs.py の action_run) の自己テスト。

* actions.json・.jobs・作業フォルダ・試運転フォルダはすべて一時フォルダに作る。実際の actions.json と
  .action-test には触れない (action_admin の既定パスはテスト中だけ一時フォルダへ差し替える)。
* CLI アクションは Python の偽 CLI、HTTP アクションは 127.0.0.1 の一時 HTTP サーバーで試す。
* Windows 専用。

usage: python actions_selftest.py
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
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
from jobs_selftest import pid_exited, wait_pid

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


def check_admin(tmp: Path, fake: Path) -> None:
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


def check_jobs(tmp: Path, fake: Path, server: _Server, managers: List[jobs.JobManager]) -> None:
    ws = tmp / "ws"
    ws.mkdir()
    pidfile = tmp / "sleeper.pid"
    port = server.server_address[1]
    base = [PY, "-I", str(fake)]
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
    check("action_list lists the registered actions without argv / url / local paths",
          not is_error and [a.get("name") for a in listed] == sorted(defs)
          and not any({"argv", "url", "cwd", "env"} & set(a) for a in listed)
          and "fake_action" not in dumped and "127.0.0.1" not in dumped, payload)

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

    jid, _, _ = run_action(m, {"name": "sleeper"})
    pid = wait_pid(pidfile)
    busy_payload, busy = job_tool(m, "action_run", {"name": "gen_text", "text": "x"})
    cancel_payload, cancel_error = job_tool(m, "job_cancel", {"job_id": jid})
    info = wait_for(m, jid)
    check("while an action runs, another action_run (without after) is busy",
          busy and busy_payload.get("error") == "busy" and busy_payload.get("active_job_id") == jid, busy_payload)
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

    # --- 5. after による予約実行 ---
    parent, ppay, perr = run_action(m, {"name": "slow_gen", "text": "chain"})
    child, cpay, cerr = run_action(m, {"name": "copy_file", "input_path": str(ppay.get("output_path") or ""),
                                       "after": parent})
    early = get(m, child)
    check("action_run(after=<active job>) is accepted as scheduled (pending, waiting for the parent)",
          not perr and not cerr and cpay.get("scheduled_after") == parent and early.get("state") == "pending"
          and early.get("waiting_for") == parent, (ppay, cpay, early))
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
        with contextlib.redirect_stderr(log):
            try:
                section("definitions", check_definitions)
                section("expansion", check_expansion, tmp)
                section("action_admin", check_admin, tmp, fake)
                server = start_server()
                section("jobs", check_jobs, tmp, fake, server, managers)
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
