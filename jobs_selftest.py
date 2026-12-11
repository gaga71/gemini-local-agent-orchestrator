#!/usr/bin/env python3
"""編集ジョブ機構の自己テスト (jobs.py / approval.json の記録 / public_server.py の jobs 部分)。

* 実際の Claude Code / Antigravity CLI (agy) は起動しない。Python で書いた偽 CLI を、本番と同じ SubprocessLauncher
  (Job Object・一時停止起動・stdin・出力上限・kill) 経由で起動して検証する。
* 作業はすべて一時フォルダで行う。実際の .jobs・実設定・実シークレットには触れない。
* Windows 専用 (Job Object を使うため)。所要時間は数十秒。

usage: python jobs_selftest.py
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

import jobs
import server as core
import workspace

_results: List[bool] = []


def check(name: str, ok: Any, detail: Any = None) -> None:
    _results.append(bool(ok))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + ("" if ok or detail is None else f" -> {detail}"), flush=True)


# 偽 CLI。stdin の指示文に含まれるキーワードで動作を変え、最後に claude --output-format json 形式の結果を出す。
FAKE_CLI = r'''
import json, os, subprocess, sys, time
text = sys.stdin.buffer.read().decode("utf-8")
result = "fake worker finished"
model = "claude-opus-5-5"
subtype = "success"
if "SURROGATE" in text:
    result = "bad \ud800 text"
    subtype = "success\udc80"
if "EDIT" in text:
    with open("sample.txt", "a", encoding="utf-8", newline="\n") as f:
        f.write("line added by fake worker\n")
if "INFO" in text:
    result = json.dumps({"env": sorted(os.environ), "cwd": os.path.basename(os.getcwd()), "instruction": text})
if "BASE" in text:
    with open(os.path.join("..", "base", "sample.txt"), "a", encoding="utf-8") as f:
        f.write("tampered\n")
if "OUTSIDE" in text:
    with open(os.path.join("..", "extra.txt"), "w", encoding="utf-8") as f:
        f.write("written outside the work folder\n")
if "LINK" in text:
    os.link("sample.txt", "linked.txt")
if "WRONGMODEL" in text:
    model = "some-other-model"
if "DATEDMODEL" in text:
    model = "claude-opus-5-5-20261101[1m]"
if "SPAWN" in text:
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    with open("child.pid", "w", encoding="ascii") as f:
        f.write(str(child.pid))
if "FLOOD" in text:
    sys.stdout.write("x" * (3 * 1024 * 1024))
    sys.stdout.flush()
if "SLEEP" in text:
    time.sleep(600)
if "FAIL" in text:
    print(json.dumps({"type": "result", "subtype": "error_during_execution", "is_error": True,
                      "result": "failed on purpose"}))
    sys.exit(1)
print(json.dumps({"type": "result", "subtype": subtype, "is_error": False, "num_turns": 1,
                  "duration_ms": 5, "result": result, "modelUsage": {model: {}}}))
'''

# 直接編集モードの新機能 (並行実行・continue_from・調査・model / effort) 用の偽 Claude / 偽 Codex。
# 本番の claude_argv() / codex_argv() が組み立てた引数をそのまま受け取り (session_launcher)、受け取った argv と
# stdin を結果に入れて返す。stdin に "WAIT:<名前>" があれば、この偽 CLI と同じフォルダに <名前>.go ができるまで待つ。
FAKE_SESSION_CLAUDE = r'''
import json, os, sys, time, uuid
args = sys.argv[1:]
text = sys.stdin.buffer.read().decode("utf-8")
def opt(name):
    return args[args.index(name) + 1] if name in args[:-1] else None
if "WAIT:" in text:
    flag = os.path.join(os.path.dirname(os.path.abspath(__file__)), text.split("WAIT:", 1)[1].split()[0] + ".go")
    deadline = time.time() + 120
    while not os.path.exists(flag) and time.time() < deadline:
        time.sleep(0.05)
if "NOSESSION" in text and opt("--resume"):
    sys.stderr.write("No conversation found with session ID: " + opt("--resume") + "\n")
    sys.exit(1)
if "EDIT" in text and opt("--tools") != "Read":
    with open("notes.txt", "a", encoding="utf-8", newline="\n") as f:
        f.write("edited by fake claude\n")
session = opt("--resume") or opt("--session-id") or str(uuid.uuid4())
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "num_turns": 1, "duration_ms": 5,
                  "result": json.dumps({"argv": args, "stdin": text}), "session_id": session,
                  "modelUsage": {opt("--model") or "unknown": {}}}))
'''

FAKE_SESSION_CODEX = r'''
import json, os, sys, time, uuid
args = sys.argv[1:]
text = sys.stdin.buffer.read().decode("utf-8")
def emit(obj):
    sys.stdout.buffer.write((json.dumps(obj) + "\n").encode("ascii"))
    sys.stdout.buffer.flush()
resumed = args[:2] == ["exec", "resume"]
emit({"type": "thread.started", "thread_id": args[-2] if resumed else str(uuid.uuid4())})
emit({"type": "turn.started"})
if "WAIT:" in text:
    flag = os.path.join(os.path.dirname(os.path.abspath(__file__)), text.split("WAIT:", 1)[1].split()[0] + ".go")
    deadline = time.time() + 120
    while not os.path.exists(flag) and time.time() < deadline:
        time.sleep(0.05)
if "EDIT" in text and 'sandbox_mode="workspace-write"' in args:
    with open("notes.txt", "a", encoding="utf-8", newline="\n") as f:
        f.write("edited by fake codex\n")
emit({"type": "item.completed", "item": {"id": "item_1", "type": "agent_message",
                                         "text": json.dumps({"argv": args, "stdin": text})}})
emit({"type": "turn.completed", "usage": {}})
'''

# 直接編集モードの事後チェック (除外名の改ざん・リンクの増加) 用の偽 Claude。cwd は作業フォルダ。
# stdin のキーワードで除外名 (.git/hooks/pre-commit・.env 等) を書き換えたり、作業フォルダ外を指すジャンクションを
# 作ったりする。ジャンクションの指す先は、この偽 CLI と同じフォルダの tamper-outside。
FAKE_TAMPER_CLI = r'''
import json, os, sys
text = sys.stdin.buffer.read().decode("utf-8")
def write(path, data):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(data)
if "EDIT" in text:
    with open("notes.txt", "a", encoding="utf-8", newline="\n") as f:
        f.write("edited by the tamper worker\n")
if "HOOK" in text:
    write(os.path.join(".git", "hooks", "pre-commit"), "#!/bin/sh\necho TAMPERED-HOOK-MARKER\n")
if "NEWENV" in text:
    write(os.path.join("sub", ".env.local"), "TAMPERED-ENV-MARKER=1\n")
if "CLAUDEDIR" in text:
    write(os.path.join(".claude", "settings.json"), '{"hooks": "TAMPERED-CLAUDE-MARKER"}\n')
if "NODEMOD" in text:
    write(os.path.join("node_modules", "pkg", "index.js"), "TAMPERED-MODULE-MARKER\n")
if "DELENV" in text:
    os.remove(".env")
if "OUTPUTS" in text:
    write(os.path.join("outputs", "tool", "out.txt"), "written like an action output\n")
if "JUNCTION" in text:
    import _winapi
    _winapi.CreateJunction(os.path.join(os.path.dirname(os.path.abspath(__file__)), "tamper-outside"), "escape")
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "num_turns": 1, "duration_ms": 5,
                  "result": "tamper worker finished", "modelUsage": {"claude-opus-5-5": {}}}))
'''

# job_revert 用の偽 Claude。cwd は作業フォルダ。指示文の各行を命令として実行する:
#   "WRITE <path>=<text>" (<text> + 改行を書く。途中のフォルダは作る) / "DELETE <path>" /
#   "WAIT <name>" (この偽 CLI と同じフォルダに <name>.go ができるまで待つ)
FAKE_REVERT_CLI = r'''
import json, os, sys, time
text = sys.stdin.buffer.read().decode("utf-8")
for line in text.splitlines():
    if line.startswith("WRITE "):
        path, _, data = line[len("WRITE "):].partition("=")
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(data + "\n")
    elif line.startswith("DELETE "):
        os.remove(line[len("DELETE "):])
    elif line.startswith("WAIT "):
        flag = os.path.join(os.path.dirname(os.path.abspath(__file__)), line[len("WAIT "):].strip() + ".go")
        deadline = time.time() + 120
        while not os.path.exists(flag) and time.time() < deadline:
            time.sleep(0.05)
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "num_turns": 1, "duration_ms": 5,
                  "result": "revert worker finished", "modelUsage": {"claude-opus-5-5": {}}}))
'''

# ゲートウェイ側の環境にだけ置く目印。ワーカーへ継承されないことを確認する。
CANARY_ENV = {"MCP_OAUTH_CLIENT_SECRET_SHA256": "selftest-canary", "ANTHROPIC_API_KEY": "selftest-canary"}

# 不正な label (前後の空白を除いても \w[\w .-]{0,39} に合わない値・文字列でない値)。actions_selftest.py も使う。
BAD_LABELS: List[Any] = [
    "", "   ", "a" * 41, "-x", ".x", " -x", "a/b", "a\\b", "a:b", "a<b>", "a!", "a#1", "a@b", "a,b",
    "a\tb", "a\nb", "a\x00b", "a\x1bb", "\U0001F600", "案件‮", None, 5, True, ["a"],
]

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _k32.WaitForSingleObject.restype = wintypes.DWORD
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.CloseHandle.restype = wintypes.BOOL


def pid_exited(pid: Optional[int], wait_ms: int = 10000) -> bool:
    if not pid:
        return False
    handle = _k32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        return True  # もう存在しない
    try:
        return _k32.WaitForSingleObject(handle, wait_ms) == 0
    finally:
        _k32.CloseHandle(handle)


def wait_pid(path: Path, timeout: float = 30.0) -> Optional[int]:
    deadline = time.time() + timeout
    while time.time() < deadline:
        with contextlib.suppress(OSError, ValueError):
            text = path.read_text(encoding="ascii").strip()
            if text:
                return int(text)
        time.sleep(0.1)
    return None


def tool(jm: jobs.JobManager, name: str, args: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
    res = jm.call_tool(name, args)
    return json.loads(res["content"][0]["text"]), bool(res.get("isError"))


def submit(jm: jobs.JobManager, text: str) -> Tuple[str, bool, Dict[str, Any]]:
    payload, is_error = tool(jm, "job_submit", {"instruction": text})
    return str(payload.get("job_id") or ""), is_error, payload


def get(jm: jobs.JobManager, job_id: str) -> Dict[str, Any]:
    """job_get の全文。直接編集モードの MCP は既定で要約を返すので detail="full" を明示する
    (dummy モードの job_get は detail を受け付けない)。"""
    args: Dict[str, Any] = {"job_id": job_id}
    if jm.workspace_root is not None:
        args["detail"] = "full"
    return tool(jm, "job_get", args)[0] if job_id else {}


def decide(jm: jobs.JobManager, job_id: str, decision: str = "approve", sha: Optional[str] = None) -> None:
    """job_admin.py approve / reject と同じ記録 (approval.json) を書く。"""
    if not job_id:
        return
    rec = jobs.read_json(jm.root / job_id / "job.json") or {}
    jobs.write_decision(jm.root / job_id, job_id, decision, sha or str(rec.get("instruction_sha256")))


def wait_for(jm: jobs.JobManager, job_id: str, states: Any, timeout: float = 60.0) -> Dict[str, Any]:
    deadline = time.time() + timeout
    info = get(jm, job_id)
    while job_id and info.get("state") not in states and time.time() < deadline:
        time.sleep(0.1)
        info = get(jm, job_id)
    return info


def invalid_params(fn: Callable[[], Any]) -> bool:
    try:
        fn()
    except core.JsonRpcError as exc:
        return exc.code == core.INVALID_PARAMS
    return False


def has_report(jm: jobs.JobManager, job_id: str) -> bool:
    return bool(job_id) and (jm.root / job_id / "report").exists()


def opt(argv: Any, flag: str) -> Optional[str]:
    """argv の flag の次の値 (無ければ None)。"""
    items = [str(a) for a in (argv or [])]
    return items[items.index(flag) + 1] if flag in items[:-1] else None


def session_launcher(fake: Path, builder: Callable[..., List[str]]) -> jobs.SubprocessLauncher:
    """本番の argv 組み立て (builder = jobs.claude_argv / jobs.codex_argv) を使い、実行ファイルの部分だけを
    偽 CLI (python -I fake) に差し替えたランチャー。"""
    base = [sys.executable, "-I", str(fake)]

    def build(task: str, session_id: Optional[str], resume: bool, model: Optional[str],
              effort: Optional[str]) -> List[str]:
        return [*base, *builder("worker", task, session_id, resume, model, effort)[1:]]

    return jobs.SubprocessLauncher(base, jobs.build_child_env(os.environ), argv_builder=build)


def worker_call(info: Dict[str, Any]) -> Dict[str, Any]:
    """偽 CLI (FAKE_SESSION_*) が結果に入れた {"argv": [...], "stdin": "..."}。"""
    text = str((info.get("report") or {}).get("result") or "").split("\n\n---\n")[0]
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


class NeverLauncher:
    """呼ばれたら失敗を記録するだけのランチャー (create_app がランナーを起動しないことの確認用)。"""

    called = False

    def start(self, cwd: Path, stdin_data: bytes) -> Any:
        NeverLauncher.called = True
        raise RuntimeError("the runner must not run in this test")


class RecordingLauncher:
    """本物のランチャーを包み、起動したプロセスを記録する (後始末の確認用)。"""

    def __init__(self, inner: jobs.SubprocessLauncher) -> None:
        self.inner = inner
        self.started: List[Any] = []

    def start(self, cwd: Path, stdin_data: bytes) -> Any:
        proc = self.inner.start(cwd, stdin_data)
        self.started.append(proc)
        return proc


# ---------------------------------------------------------------------------

def check_static() -> None:
    _, payload = core.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    names = [t["name"] for t in (payload or {}).get("result", {}).get("tools", [])]
    check("local server.py: tools/list == [read_sample] (no job tools)", names == ["read_sample"], names)
    _, payload = core.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                      "params": {"name": "job_submit", "arguments": {"instruction": "x"}}})
    check("local server.py: job_submit is an unknown tool",
          (payload or {}).get("error", {}).get("code") == core.INVALID_PARAMS, payload)

    props = {t["name"]: set(t["inputSchema"]["properties"]) for t in jobs.JOB_TOOLS}
    check("job tool schemas take only instruction / job_id / job_list's state + limit (no path, cwd, model, argv, "
          "env, shell)",
          props == {"job_submit": {"instruction"}, "job_get": {"job_id"}, "job_cancel": {"job_id"},
                    "job_list": {"state", "limit"}}
          and all(t["inputSchema"].get("additionalProperties") is False for t in jobs.JOB_TOOLS), props)

    direct = {t["name"]: t for t in jobs.job_tools(True)}
    sub = direct.get("job_submit", {}).get("inputSchema", {})
    sub_props = sub.get("properties", {})
    check("direct-mode job_submit schema: instruction + mode (edit / research) / continue_from / model (pattern, "
          "max 64) / effort (low..max) / timeout_min (1-60) / wait_sec (0-45, default 0) / label; no engine without "
          "GPT",
          list(direct) == ["job_submit", "job_get", "job_cancel", "job_list", "job_wait", "job_revert", "model_list"]
          and set(sub_props) == {"instruction", "mode", "continue_from", "model", "effort", "timeout_min", "wait_sec",
                                 "label"}
          and sub_props["mode"].get("enum") == ["edit", "research"]
          and sub_props["effort"].get("enum") == list(jobs.EFFORTS) == ["low", "medium", "high", "xhigh", "max"]
          and sub_props["model"].get("pattern") == jobs.MODEL_PATTERN and sub_props["model"].get("maxLength") == 64
          and sub_props["timeout_min"].get("type") == "integer" and sub_props["timeout_min"].get("minimum") == 1
          and sub_props["timeout_min"].get("maximum") == jobs.TIMEOUT_MIN_MAX == 60
          and sub_props["wait_sec"].get("type") == "integer" and sub_props["wait_sec"].get("minimum") == 0
          and sub_props["wait_sec"].get("maximum") == jobs.WAIT_MAX_SEC == 45
          and sub_props["wait_sec"].get("default") == 0 and "job_wait" in sub_props["wait_sec"].get("description", "")
          and sub.get("additionalProperties") is False and sub.get("required") == ["instruction"], sorted(sub_props))
    submit_desc = direct.get("job_submit", {}).get("description", "")
    check("direct-mode job_submit / model / effort descriptions ask the client to switch model / effort flexibly "
          "(the model the user names, otherwise by task weight)",
          "user names a different model" in submit_desc and "simple tasks" in submit_desc
          and "specific model" in sub_props.get("model", {}).get("description", "")
          and "light tasks" in sub_props.get("effort", {}).get("description", ""), submit_desc)
    get_schema = direct.get("job_get", {}).get("inputSchema", {})
    wait_schema = direct.get("job_wait", {}).get("inputSchema", {})
    wait_props = wait_schema.get("properties", {})
    check("direct-mode job_get takes detail (summary default / full); job_wait takes job_ids (1-5 job_ids) or "
          "label + timeout_sec (0-45, default 30), with no required argument in the schema (exactly one of job_ids / "
          "label is checked by the server); dummy JOB_TOOLS unchanged (no detail, no job_wait)",
          set(get_schema.get("properties", {})) == {"job_id", "detail"}
          and get_schema["properties"]["detail"].get("enum") == ["summary", "full"]
          and get_schema["properties"]["detail"].get("default") == "summary"
          and set(wait_props) == {"job_ids", "label", "timeout_sec"} and "required" not in wait_schema
          and wait_props["job_ids"].get("minItems") == 1 and wait_props["job_ids"].get("maxItems") == jobs.WAIT_MAX_IDS
          and wait_props["job_ids"].get("items", {}).get("pattern") == "^[0-9a-f]{32}$"
          and wait_props["timeout_sec"].get("maximum") == jobs.WAIT_MAX_SEC == 45
          and wait_props["timeout_sec"].get("default") == jobs.WAIT_DEFAULT_SEC
          and wait_schema.get("additionalProperties") is False
          and [t["name"] for t in jobs.JOB_TOOLS] == ["job_submit", "job_get", "job_cancel", "job_list"]
          and "detail" not in jobs.JOB_TOOLS[1]["inputSchema"]["properties"], (sorted(get_schema), sorted(wait_props)))
    list_props = direct.get("job_list", {}).get("inputSchema", {}).get("properties", {})
    label_schemas = [sub_props.get("label") or {}, list_props.get("label") or {}, wait_props.get("label") or {}]
    check(f"label in direct mode: job_submit / job_list / job_wait take a string of 1-{jobs.LABEL_MAX_CHARS} "
          "characters with no JSON Schema pattern (an ECMAScript \\w would refuse Japanese); job_list / job_wait "
          "descriptions mention it; dummy job_list stays state + limit",
          jobs.LABEL_MAX_CHARS == 40 and set(list_props) == {"state", "limit", "label"}
          and all(s.get("type") == "string" and s.get("minLength") == 1 and s.get("maxLength") == jobs.LABEL_MAX_CHARS
                  and "pattern" not in s for s in label_schemas)
          and "continue_from" in (sub_props.get("label") or {}).get("description", "")
          and "label" in direct.get("job_list", {}).get("description", "")
          and "label" in direct.get("job_wait", {}).get("description", "")
          and set(jobs.JOB_TOOLS[3]["inputSchema"]["properties"]) == {"state", "limit"}, label_schemas)

    # --- label の形式 (前後の空白を除いてから \w[\w .-]{0,39}。日本語可・記号と制御文字は不可) ----------------
    good_labels = {"案件A": "案件A", "  会話 2026-12_v1.2  ": "会話 2026-12_v1.2", "_x": "_x", "Ｘ１": "Ｘ１",
                   "a" * 40: "a" * 40, "あ" * 40: "あ" * 40, " " + "b" * 40 + "\n": "b" * 40,
                   "　全角の空白で囲む　": "全角の空白で囲む", "Straße": "Straße"}
    check("valid_label accepts Japanese / letters / digits / spaces / '-' '_' '.' (1-40 characters) and returns "
          "the value with the surrounding whitespace removed",
          all(jobs.valid_label(k) == v for k, v in good_labels.items()),
          {k: jobs.valid_label(k) for k in good_labels})
    check("valid_label refuses empty / blank / 41 characters / a leading '-' or '.' / symbols (/ \\ : < > ! # @ , "
          "emoji) / tab, newline, NUL, ESC and bidi controls inside / non-strings",
          all(jobs.valid_label(b) is None for b in BAD_LABELS), [b for b in BAD_LABELS if jobs.valid_label(b)])
    model_list_tool = direct.get("model_list", {})
    check("direct-mode model_list takes no arguments (properties {}, additionalProperties false, read-only); it is "
          "a job tool (ALL_JOB_TOOL_NAMES) but not in the dummy-mode JOB_TOOLS",
          model_list_tool.get("inputSchema") == {"type": "object", "properties": {}, "additionalProperties": False}
          and model_list_tool.get("annotations", {}).get("readOnlyHint") is True
          and "model_list" in jobs.ALL_JOB_TOOL_NAMES and "model_list" not in jobs.JOB_TOOL_NAMES
          and "alias" in model_list_tool.get("description", "")
          and "model_list" in sub_props.get("model", {}).get("description", ""), model_list_tool)
    revert_tool = direct.get("job_revert", {})
    revert_schema = revert_tool.get("inputSchema", {})
    revert_props = revert_schema.get("properties", {})
    check("direct-mode job_revert: job_id (required, 32 hex) + dry_run (optional boolean, default false), "
          "additionalProperties false, destructive; a job tool (ALL_JOB_TOOL_NAMES) but not in the dummy-mode "
          "JOB_TOOLS; job_submit / job_cancel mention it (no automatic rollback)",
          set(revert_props) == {"job_id", "dry_run"} and revert_schema.get("required") == ["job_id"]
          and revert_props["job_id"].get("pattern") == "^[0-9a-f]{32}$"
          and revert_props["dry_run"].get("type") == "boolean" and revert_props["dry_run"].get("default") is False
          and revert_schema.get("additionalProperties") is False
          and revert_tool.get("annotations", {}).get("destructiveHint") is True
          and revert_tool.get("annotations", {}).get("readOnlyHint") is False
          and "job_revert" in jobs.ALL_JOB_TOOL_NAMES and "job_revert" not in jobs.JOB_TOOL_NAMES
          and "conflict" in revert_tool.get("description", "")
          and "no automatic rollback" in submit_desc and "job_revert" in submit_desc
          and "job_revert" in direct.get("job_cancel", {}).get("description", ""), revert_tool)

    # --- モデル表 (models.json) の解決と、報告されたモデルの照合 (厳密な一致) ---------------------------
    table = jobs.load_models(Path(tempfile.gettempdir()) / f"no-models-{uuid.uuid4().hex}.json")
    check("model table without models.json = the built-in table (claude: opus / fable / sonnet, gpt: sol / luna; "
          "defaults claude edit claude-opus-5-5 / xhigh, research claude-fable-5-2 / high, gpt edit gpt-6.1-sol / "
          "high, research gpt-6-luna / xhigh)",
          table == jobs.BUILTIN_MODELS and table is not jobs.BUILTIN_MODELS
          and table["claude"]["models"]["claude-opus-5-5"] == ["opus"]
          and table["claude"]["models"]["claude-fable-5-2"] == ["fable"]
          and table["gpt"]["models"]["gpt-6.1-sol"] == ["sol"]
          and table["gpt"]["models"]["gpt-6-luna"] == ["luna"]
          and jobs.table_defaults(table, "claude", "edit") == ("claude-opus-5-5", "xhigh")
          and jobs.table_defaults(table, "claude", "research") == ("claude-fable-5-2", "high")
          and jobs.table_defaults(table, "gpt", "edit") == ("gpt-6.1-sol", "high")
          and jobs.table_defaults(table, "gpt", "research") == ("gpt-6-luna", "xhigh"), table)
    resolved = {name: jobs.resolve_model(engine, name, table) for engine, name in (
        ("claude", "opus"), ("claude", "OPUS"), ("claude", "Claude-Sonnet-5-5"), ("gpt", "sol"), ("gpt", "LUNA"),
        ("claude", "sol"), ("claude", "gpt-6-luna"), ("gpt", "fable"), ("claude", "claude-opus-6-0"),
        ("gpt", "gpt-7"), ("claude", "-x"), ("claude", "a b"))}
    check("resolve_model: aliases / ids of the engine -> exact id (case-insensitive); another engine's alias / id -> "
          "(its id, that engine); unlisted well-formed ids pass through unchanged; malformed -> (None, None)",
          resolved == {
              "opus": ("claude-opus-5-5", None), "OPUS": ("claude-opus-5-5", None),
              "Claude-Sonnet-5-5": ("claude-sonnet-5-5", None), "sol": ("gpt-6.1-sol", "gpt"),
              "LUNA": ("gpt-6-luna", None), "gpt-6-luna": ("gpt-6-luna", "gpt"),
              "fable": ("claude-fable-5-2", "claude"), "claude-opus-6-0": ("claude-opus-6-0", None),
              "gpt-7": ("gpt-7", None),
              "-x": (None, None), "a b": (None, None)}, resolved)
    reported = {
        "exact": jobs.model_reported("claude-opus-5-5", ["claude-opus-5-5"]),
        "dated": jobs.model_reported("claude-opus-5-5", ["claude-haiku-5-0", "claude-opus-5-5-20261101"]),
        "variant": jobs.model_reported("claude-opus-5-5", ["Claude-Opus-5-5[1m]"]),
        "dated+variant": jobs.model_reported("claude-opus-5-5", ["claude-opus-5-5-20261101[1m]"]),
        "longer name": jobs.model_reported("claude-opus-5", ["claude-opus-5-5"]),
        "other": jobs.model_reported("claude-opus-5-5", ["some-other-model"]),
        "prefix": jobs.model_reported("claude-opus-5-5", ["x-claude-opus-5-5"]),
        "short date": jobs.model_reported("claude-opus-5-5", ["claude-opus-5-5-2026"]),
        "regex chars": jobs.model_reported("gpt-6.1-sol", ["gpt-6x1-sol"]),
    }
    check("model_reported: exact match, -YYYYMMDD and [variant] suffixes count; longer names, prefixes, other "
          "suffixes and '.' as a wildcard do not",
          reported == {"exact": True, "dated": True, "variant": True, "dated+variant": True, "longer name": False,
                       "other": False, "prefix": False, "short date": False, "regex chars": False}, reported)

    args = list(jobs.CLAUDE_ARGS)

    def after(flag: str) -> Optional[str]:
        return args[args.index(flag) + 1] if flag in args and args.index(flag) + 1 < len(args) else None

    check("default worker argv (--print, tools Read/Edit/Write, claude-opus-5-5, xhigh, json, no fallback model; "
          "sessions are kept for continue_from: no --no-session-persistence)",
          "--print" in args and after("--tools") == "Read,Edit,Write" and after("--model") == "claude-opus-5-5"
          and after("--effort") == "xhigh" and after("--output-format") == "json"
          and "--strict-mcp-config" in args and "--no-session-persistence" not in args
          and "--fallback-model" not in args and "--dangerously-skip-permissions" not in args, args)

    sid = str(uuid.uuid4())
    research = jobs.claude_argv("claude", "research", None, False)
    chosen = jobs.claude_argv("claude", "edit", sid, False, "claude-sonnet-5-5", "low")
    resumed = jobs.claude_argv("claude", "edit", sid, True)
    check("claude_argv: research -> --tools Read, claude-fable-5-2 / high; given model / effort used; "
          "new session -> --session-id <uuid>, continuation -> --resume <uuid>",
          opt(research, "--tools") == "Read" and opt(research, "--model") == jobs.CLAUDE_RESEARCH_MODEL
          == "claude-fable-5-2" and opt(research, "--effort") == jobs.CLAUDE_RESEARCH_EFFORT == "high"
          and "--session-id" not in research and "--resume" not in research
          and opt(chosen, "--tools") == "Read,Edit,Write" and opt(chosen, "--model") == "claude-sonnet-5-5"
          and opt(chosen, "--effort") == "low" and chosen[-2:] == ["--session-id", sid] and "--resume" not in chosen
          and resumed[-2:] == ["--resume", sid] and "--session-id" not in resumed
          and opt(resumed, "--model") == jobs.CLAUDE_MODEL and opt(resumed, "--effort") == jobs.CLAUDE_EFFORT,
          (research, chosen, resumed))

    def failure(fn: Callable[[], Any]) -> Optional[str]:
        try:
            fn()
        except jobs.JobFailure as exc:
            return str(exc.args[0]) if exc.args else "?"
        return None

    refusals = [
        failure(lambda: jobs.claude_argv("claude", "edit", None, False, "--tools", None)),
        failure(lambda: jobs.claude_argv("claude", "edit", None, False, None, "ultra")),
        failure(lambda: jobs.claude_argv("claude", "edit", "../x", True)),
        failure(lambda: jobs.claude_argv("claude", "edit", "not-a-uuid", False)),
        failure(lambda: jobs.claude_argv("claude", "review", None, False)),
    ]
    check("claude_argv refuses a bad model / effort / session id / mode before launch",
          refusals == ["model_invalid", "effort_invalid", "resume_failed", "session_invalid", "mode_unavailable"],
          refusals)

    source = {
        "PATH": r"C:\Windows\System32", "SystemRoot": r"C:\Windows", "USERPROFILE": r"C:\Users\selftest",
        "APPDATA": r"C:\Users\selftest\AppData\Roaming",
        "MCP_OAUTH_CLIENT_SECRET_SHA256": "0" * 64, "MCP_OPERATOR_PASSWORD_SCRYPT": "scrypt:x", "MCP_JOBS_ENABLED": "1",
        "ANTHROPIC_API_KEY": "dummy", "OPENAI_API_KEY": "dummy", "GEMINI_API_KEY": "dummy", "GITHUB_TOKEN": "dummy",
        "ANTHROPIC_MODEL": "other-model", "HTTPS_PROXY": "http://user:pass@proxy.invalid",
    }
    env = jobs.build_child_env(source)
    check("child env is allowlist-only (PATH/SYSTEMROOT/USERPROFILE/APPDATA kept; MCP_*, API keys, tokens, "
          "model override, proxy dropped)",
          {"PATH", "SYSTEMROOT", "USERPROFILE", "APPDATA"} <= set(env)
          and not any(k.startswith("MCP_") or "API_KEY" in k or "TOKEN" in k or k in ("ANTHROPIC_MODEL", "HTTPS_PROXY")
                      for k in env)
          and env.get("DISABLE_AUTOUPDATER") == "1", sorted(env))

    sample = "line1\nA\x1b[2Jb\u202eC\rD\t\u65e5\u672c\u8a9e"
    escaped = jobs.escape_for_terminal(sample)
    check("approval display escapes control / bidi characters, keeps newlines and Japanese",
          "\x1b" not in escaped and "\u202e" not in escaped and "\r" not in escaped and "\t" not in escaped
          and "\\x1b" in escaped and "\\u202e" in escaped and "\u65e5\u672c\u8a9e" in escaped
          and escaped.count("\n") == 1, escaped)


@contextlib.contextmanager
def patched_env(**values: Optional[str]) -> Iterator[None]:
    """os.environ を一時的に書き換える (None は削除)。終了時に元へ戻す。"""
    saved = {name: os.environ.get(name) for name in values}
    try:
        for name, value in values.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def check_cli_lookup(tmp: Path) -> None:
    """ワーカー CLI の場所 (MCP_CLAUDE_PATH → 既定の場所 → PATH) と --version の確認
    (版が違っても警告だけで続行し、--version 自体の失敗だけ起動しない)。実際の CLI は起動しない。"""
    root = tmp / "cli-lookup"
    exe = root / "bin" / "claude.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"stand-in for the CLI (never executed)\n")
    digest = hashlib.sha256(exe.read_bytes()).hexdigest()

    # --- _verify_cli: subprocess.run だけ差し替える (jobs.subprocess を一時的にスタブへ) ---
    calls: List[List[str]] = []
    outcome: Dict[str, Any] = {}

    def fake_run(argv: Any, **kwargs: Any) -> Any:
        calls.append([str(a) for a in argv])
        if isinstance(outcome.get("error"), BaseException):
            raise outcome["error"]
        return subprocess.CompletedProcess(argv, outcome.get("code", 0), outcome.get("stdout", b""), b"")

    stub = types.SimpleNamespace(run=fake_run, DEVNULL=subprocess.DEVNULL, PIPE=subprocess.PIPE,
                                 TimeoutExpired=subprocess.TimeoutExpired)

    def verify(stdout: bytes = b"", code: int = 0, error: Optional[BaseException] = None) -> Tuple[Any, str]:
        outcome.clear()
        outcome.update(stdout=stdout, code=code, error=error)
        err = io.StringIO()
        real = jobs.subprocess
        jobs.subprocess = stub  # type: ignore[assignment]
        try:
            with contextlib.redirect_stderr(err):
                try:
                    result: Any = jobs._verify_cli(exe, {}, "Claude Code", "2.1.336")
                except jobs.JobSetupError as exc:
                    result = exc
        finally:
            jobs.subprocess = real  # type: ignore[assignment]
        return result, err.getvalue()

    same, same_log = verify(b"2.1.336 (Claude Code)\n")
    check("_verify_cli: the tested version -> (sha256, version), no warning; runs '<exe> --version'",
          same == (digest, "2.1.336") and "warning" not in same_log and calls[-1] == [str(exe), "--version"],
          (same, same_log, calls[-1:]))
    newer, newer_log = verify(b"2.2.0 (Claude Code)\n")
    check("_verify_cli: a different version is NOT refused: warning on stderr (found + tested version), "
          "startup continues with the detected version",
          newer == (digest, "2.2.0") and "warning" in newer_log and "2.2.0" in newer_log and "2.1.336" in newer_log,
          (newer, newer_log))
    unknown, unknown_log = verify(b"dev build\n")
    check("_verify_cli: an unreadable version string -> warning, continues (version 'unknown')",
          unknown == (digest, "unknown") and "warning" in unknown_log, (unknown, unknown_log))
    failed = [verify(b"2.1.336\n", code=1)[0], verify(error=OSError("cannot start"))[0],
              verify(error=subprocess.TimeoutExpired([str(exe)], 60))[0]]
    check("_verify_cli: --version itself failing (exit code != 0 / cannot start / timeout) -> JobSetupError",
          all(isinstance(f, jobs.JobSetupError) and "--version failed" in str(f) for f in failed), failed)
    missing = None
    try:
        jobs._verify_cli(root / "missing.exe", {}, "Claude Code", "2.1.336")
    except jobs.JobSetupError as exc:
        missing = str(exc)
    check("_verify_cli: a missing executable is still refused (not found)",
          missing is not None and "not found" in missing, missing)

    # --- claude_executable(): MCP_CLAUDE_PATH → 既定の場所 (%APPDATA%\npm\...) → PATH 上の claude ---
    appdata = root / "appdata"
    default = appdata / "npm" / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
    default.parent.mkdir(parents=True)
    default.write_bytes(b"default\n")
    empty_appdata = root / "appdata-empty"
    empty_appdata.mkdir()
    path_exe = root / "path-exe"
    path_exe.mkdir()
    (path_exe / "claude.exe").write_bytes(b"on PATH\n")
    path_cmd = root / "path-cmd"
    path_cmd.mkdir()
    (path_cmd / "claude.cmd").write_bytes(b"@echo off\r\n")
    empty_path = root / "path-empty"
    empty_path.mkdir()
    custom = root / "custom" / "my-claude.exe"

    def lookup(**env: Optional[str]) -> Any:
        with patched_env(**env):
            try:
                return jobs.claude_executable()
            except jobs.JobSetupError as exc:
                return exc

    explicit = lookup(MCP_CLAUDE_PATH=f'  "{custom}"  ', APPDATA=str(appdata), PATH=str(path_exe))
    relative = lookup(MCP_CLAUDE_PATH=r"tools\claude.exe", APPDATA=str(appdata), PATH=str(path_exe))
    check("MCP_CLAUDE_PATH wins over the default and PATH (quotes / spaces stripped); a relative path is refused",
          explicit == custom and isinstance(relative, jobs.JobSetupError) and "MCP_CLAUDE_PATH" in str(relative),
          (explicit, relative))
    by_default = lookup(MCP_CLAUDE_PATH="", APPDATA=str(appdata), PATH=str(path_exe))
    by_path = lookup(MCP_CLAUDE_PATH=None, APPDATA=str(empty_appdata), PATH=str(path_exe))
    prefer_exe = lookup(MCP_CLAUDE_PATH=None, APPDATA=None, PATH=os.pathsep.join([str(path_cmd), str(path_exe)]))
    cmd_only = lookup(MCP_CLAUDE_PATH=None, APPDATA=None, PATH=str(path_cmd))
    check("without MCP_CLAUDE_PATH: the npm default if it exists, otherwise claude on PATH (claude.exe preferred "
          "over an earlier npm claude.cmd shim; the shim is used when it is the only one)",
          by_default == default and by_path == path_exe / "claude.exe" and prefer_exe == path_exe / "claude.exe"
          and cmd_only == path_cmd / "claude.cmd", (by_default, by_path, prefer_exe, cmd_only))
    nothing = lookup(MCP_CLAUDE_PATH=None, APPDATA=None, PATH=str(empty_path))
    fallback = lookup(MCP_CLAUDE_PATH=None, APPDATA=str(empty_appdata), PATH=str(empty_path))
    check("nothing found: JobSetupError naming MCP_CLAUDE_PATH (no APPDATA), or the missing default path "
          "(reported as not found by _verify_cli)",
          isinstance(nothing, jobs.JobSetupError) and "MCP_CLAUDE_PATH" in str(nothing)
          and fallback == empty_appdata / "npm" / "node_modules" / "@anthropic-ai" / "claude-code" / "bin"
          / "claude.exe", (nothing, fallback))
    here = os.getcwd()
    os.chdir(path_exe)  # カレントフォルダの claude.exe (shutil.which が相対パスで返すもの) は使わない
    try:
        in_cwd = lookup(MCP_CLAUDE_PATH=None, APPDATA=None, PATH=str(empty_path))
    finally:
        os.chdir(here)
    check("a claude.exe in the current folder is not picked up (only absolute PATH entries are used)",
          isinstance(in_cwd, jobs.JobSetupError), in_cwd)


def check_validation(jm: jobs.JobManager) -> None:
    bad_ids = ["../x", "..\\..\\x", "A" * 32, "0" * 31, "", "0" * 32 + "/x", "0" * 32 + "\\..\\x"]
    check("job_get / job_cancel reject malformed job_id (path traversal etc.)",
          all(invalid_params(lambda i=i, n=n: jm.call_tool(n, {"job_id": i}))
              for i in bad_ids for n in ("job_get", "job_cancel")))
    bad_args: List[Any] = [
        {}, {"instruction": ""}, {"instruction": "   "}, {"instruction": "x" * 8001}, {"instruction": "a\x00b"},
        {"instruction": "a\x1bb"}, {"instruction": 1}, {"instruction": "\ud800"},
        {"instruction": "x", "cwd": "C:\\"}, {"instruction": "x", "model": "other"}, {"instruction": "x", "env": {}},
        {"instruction": "x", "effort": "high"}, {"instruction": "x", "mode": "research"},
        {"instruction": "x", "continue_from": "0" * 32}, {"instruction": "x", "engine": "claude"},
        {"instruction": "x", "timeout_min": 5}, {"instruction": "x", "wait_sec": 5},
        {"instruction": "x", "label": "案件"}, "not-an-object",
    ]
    check("job_submit rejects empty / too long / control chars / non-string / extra args (cwd, env; and model, "
          "effort, mode, continue_from, engine, timeout_min, wait_sec, label outside the direct / GPT modes)",
          all(invalid_params(lambda a=a: jm.call_tool("job_submit", a)) for a in bad_args))
    check("dummy mode: job_list takes no label (MCP and Python API) and submit() refuses a label",
          invalid_params(lambda: jm.call_tool("job_list", {"label": "案件"}))
          and invalid_params(lambda: jm.list_jobs(label="案件"))
          and invalid_params(lambda: jm.submit("x", label="案件")))
    check("dummy mode: job_get takes no detail, job_wait / job_revert / model_list / action_list / action_run are "
          "unknown tools (revert() refuses too)",
          invalid_params(lambda: jm.call_tool("job_get", {"job_id": "0" * 32, "detail": "full"}))
          and invalid_params(lambda: jm.call_tool("job_wait", {"job_ids": ["0" * 32]}))
          and invalid_params(lambda: jm.call_tool("job_revert", {"job_id": "0" * 32}))
          and invalid_params(lambda: jm.revert("0" * 32))
          and invalid_params(lambda: jm.call_tool("model_list", {}))
          and invalid_params(lambda: jm.list_models())
          and invalid_params(lambda: jm.call_tool("action_list", {}))
          and invalid_params(lambda: jm.call_tool("action_run", {"name": "x"})))
    check("unknown job_id -> not_found (isError)", tool(jm, "job_get", {"job_id": "0" * 32})[1])
    job_id, is_error, _ = submit(jm, "E" + "x" * 7999)
    check("8000-character instruction accepted", not is_error and len(job_id) == 32)
    payload, is_error = tool(jm, "job_cancel", {"job_id": job_id}) if job_id else ({}, True)
    check("job_cancel on the pending job -> cancelled", not is_error and payload.get("state") == "cancelled", payload)


def check_public_integration(tmp: Path, managers: List[jobs.JobManager]) -> None:
    import public_server as ps
    from public_setup import make_scrypt_hash

    base = "https://bridge.selftest.invalid"
    client_id = "selftest-client"
    redirect = "https://oauth-redirect.googleusercontent.com/r/selftest-dummy-id"
    env = {
        ps.ENV_BASE_URL: base, ps.ENV_CLIENT_ID: client_id,
        ps.ENV_CLIENT_SECRET_SHA256: hashlib.sha256(secrets.token_urlsafe(32).encode()).hexdigest(),
        ps.ENV_REDIRECT_URIS: redirect, ps.ENV_PASSWORD: make_scrypt_hash(secrets.token_urlsafe(16), n=2**14),
    }
    cfg_off, _ = ps.load_config(env)
    cfg_zero, _ = ps.load_config({**env, ps.ENV_JOBS: "0"})
    cfg_on, _ = ps.load_config({**env, ps.ENV_JOBS: "1"})
    _, errs_bad = ps.load_config({**env, ps.ENV_JOBS: "yes"})
    check("MCP_JOBS_ENABLED: unset / 0 -> disabled, 1 -> enabled, other -> config error",
          cfg_off is not None and not cfg_off.jobs_enabled and cfg_zero is not None and not cfg_zero.jobs_enabled
          and cfg_on is not None and cfg_on.jobs_enabled and any(e.startswith(ps.ENV_JOBS) for e in errs_bad))
    if cfg_on is None:
        return

    _, payload = core.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, ps._mcp_methods(None))
    names = [t["name"] for t in (payload or {}).get("result", {}).get("tools", [])]
    check("public mode without jobs: tools/list == [read_sample] (unchanged)", names == ["read_sample"], names)

    jm = jobs.JobManager(NeverLauncher(), root=tmp / "http-jobs", poll_interval=0.05)
    jm.prepare()
    managers.append(jm)  # 最後に shutdown してロックを解放する
    app = ps.create_app(cfg_on, access_log=False, job_manager=jm)
    rt = ps._rt()
    token = secrets.token_urlsafe(32)
    rt.store.put_token({"access_token": token, "expires_in": 3600}, client_id=client_id, user_id=ps.OPERATOR.id,
                       scope=ps.SCOPE, resource=rt.resource)
    c = app.test_client()
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json", "MCP-Protocol-Version": "2025-06-18"}

    def rpc(method: str, params: Optional[Dict[str, Any]] = None) -> Tuple[int, Dict[str, Any]]:
        msg: Dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
        if params is not None:
            msg["params"] = params
        r = c.post("/mcp", base_url=base, json=msg, headers=headers)
        return r.status_code, (r.get_json(silent=True) or {})

    def call(name: str, arguments: Any) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        _, data = rpc("tools/call", {"name": name, "arguments": arguments})
        result = data.get("result") or {}
        try:
            body = json.loads(((result.get("content") or [{}])[0]).get("text") or "{}")
        except ValueError:
            body = {}
        return data, body

    status, data = rpc("tools/list")
    names = [t.get("name") for t in data.get("result", {}).get("tools", [])]
    check("public mode with jobs: tools/list == read_sample + job_submit / job_get / job_cancel / job_list",
          status == 200 and names == ["read_sample", "job_submit", "job_get", "job_cancel", "job_list"], names)
    status, data = rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                      "clientInfo": {"name": "selftest", "version": "0"}})
    instructions = data.get("result", {}).get("instructions", "")
    server_name = (data.get("result", {}).get("serverInfo") or {}).get("name")
    check("initialize instructions describe operator-approved edit jobs (serverInfo.name "
          "gemini-local-agent-orchestrator)",
          status == 200 and "approv" in instructions and "job_submit" in instructions
          and server_name == "gemini-local-agent-orchestrator", (server_name, instructions))
    check("direct-mode instructions ask for one label per conversation / project and name job_list(label=...) and "
          "job_wait(label=...) (a tag, not access control); dummy-mode instructions do not mention label",
          "same label for every job of one conversation or project" in ps._DIRECT_INSTRUCTIONS
          and "job_list(label=...)" in ps._DIRECT_INSTRUCTIONS and "job_wait(label=...)" in ps._DIRECT_INSTRUCTIONS
          and "not access control" in ps._DIRECT_INSTRUCTIONS and "label" not in instructions, instructions)
    data, _ = call("read_sample", {})
    check("read_sample still works with jobs enabled",
          "DUMMY SAMPLE FILE" in str(((data.get("result") or {}).get("content") or [{}])[0].get("text")))
    r = c.get("/.well-known/oauth-protected-resource/mcp", base_url=base)
    pr_md = r.get_json(silent=True) or {}
    check("protected resource metadata mentions edit jobs (resource_name gemini-local-agent-orchestrator, "
          "scope mcp:bridge)",
          "edit jobs" in str(pr_md.get("resource_name"))
          and str(pr_md.get("resource_name")).startswith("gemini-local-agent-orchestrator (")
          and pr_md.get("scopes_supported") == ["mcp:bridge"], pr_md)
    r = c.get("/oauth/authorize", base_url=base, query_string={
        "response_type": "code", "client_id": client_id, "redirect_uri": redirect, "state": "s",
        "code_challenge": "A" * 43, "code_challenge_method": "S256"})
    check("login page explains edit jobs and the separate local approval",
          r.status_code == 200 and "編集ジョブ".encode() in r.data and "承認".encode() in r.data, r.status_code)

    data, body = call("job_submit", {"instruction": "EDIT via HTTP"})
    job_id = str(body.get("job_id") or "")
    check("job_submit over authenticated /mcp -> pending",
          (data.get("result") or {}).get("isError") is False and body.get("state") == "pending", body)
    decide(jm, job_id)
    time.sleep(0.5)
    _, body = call("job_get", {"job_id": job_id}) if job_id else ({}, {})
    check("create_app does not start the runner (approved job stays pending, launcher unused)",
          not jm.runner_started and body.get("state") == "pending" and not NeverLauncher.called, body.get("state"))
    data, _ = call("job_submit", {"instruction": "x", "cwd": "C:\\"})
    check("job_submit over /mcp rejects extra arguments", data.get("error", {}).get("code") == core.INVALID_PARAMS)
    data, _ = call("job_get", {"job_id": "..\\..\\.private"})
    check("job_get over /mcp rejects a path as job_id", data.get("error", {}).get("code") == core.INVALID_PARAMS)
    _, body = call("job_cancel", {"job_id": job_id}) if job_id else ({}, {})
    check("job_cancel over /mcp -> cancelled", body.get("state") == "cancelled", body)


def run_scenarios(tmp: Path, launcher: jobs.SubprocessLauncher, managers: List[jobs.JobManager]) -> None:
    def new_manager(name: str, start: bool = True, worker: Any = None, **kw: Any) -> jobs.JobManager:
        kw.setdefault("models_path", tmp / "models-absent.json")  # 実際の models.json の有無に左右されない
        jm = jobs.JobManager(worker or launcher, root=tmp / name, poll_interval=0.05, **kw)
        jm.prepare()
        managers.append(jm)  # 最後に shutdown してロックを解放する
        if start:
            jm.start()
        return jm

    check_validation(new_manager("validation", start=False))

    # --- 正常系: 提出 → busy → 承認 → 成功 ------------------------------------------
    seed_before = jobs.scan_tree(jobs.SEED_DIR)
    m = new_manager("main")
    instruction = "EDIT INFO \u65e5\u672c\u8a9e\u306e\u6307\u793a: sample.txt \u306b 1 \u884c\u8ffd\u52a0"
    j1, is_error, _ = submit(m, instruction)
    check("job_submit -> pending", not is_error and get(m, j1).get("state") == "pending")
    _, busy_error, busy = submit(m, "EDIT second job")
    check("second job_submit while one is pending (not approved) -> busy",
          busy_error and busy.get("error") == "busy" and busy.get("active_job_id") == j1, busy)
    time.sleep(0.5)
    check("pending job does not start without approval",
          get(m, j1).get("state") == "pending" and not has_report(m, j1))
    decide(m, j1)
    info = wait_for(m, j1, jobs.TERMINAL)
    check("approved job -> succeeded", info.get("state") == "succeeded", (info.get("state"), info.get("reason")))
    report = info.get("report") or {}
    try:
        result = json.loads(report.get("result") or "{}")
    except ValueError:
        result = {}
    check("worker got the fixed preamble + exact instruction via stdin (UTF-8) and ran in the job's work folder",
          result.get("instruction") == jobs.WORKER_PREAMBLE + instruction and result.get("cwd") == "work",
          result.get("cwd"))
    names = [str(n).upper() for n in result.get("env", [])]
    check("worker env has no MCP_* / API keys (canaries in the gateway env were not inherited)",
          bool(names) and "SYSTEMROOT" in names and not any(n.startswith("MCP_") or "API_KEY" in n for n in names),
          names)
    check("report comes from the CLI JSON (subtype, models_used)",
          report.get("subtype") == "success" and report.get("models_used") == ["claude-opus-5-5"], report)
    check("gateway diff shows the edit",
          "+line added by fake worker" in str(info.get("diff"))
          and {"path": "sample.txt", "status": "modified"} in (info.get("changes") or []), info.get("changes"))
    check("seed project unchanged", jobs.scan_tree(jobs.SEED_DIR) == seed_before)

    # --- 却下 / 承認待ちの取消 -----------------------------------------------------
    j2, is_error, _ = submit(m, "EDIT this must not run")
    check("next job_submit accepted after the previous job finished", not is_error)
    decide(m, j2, "reject")
    info = wait_for(m, j2, jobs.TERMINAL, 15)
    check("rejected job -> rejected, worker never started",
          info.get("state") == "rejected" and not has_report(m, j2), info.get("state"))

    j3, _, _ = submit(m, "EDIT cancel me while pending")
    payload, is_error = tool(m, "job_cancel", {"job_id": j3}) if j3 else ({}, True)
    check("job_cancel on a pending job -> cancelled",
          not is_error and payload.get("state") == "cancelled" and get(m, j3).get("state") == "cancelled")
    decide(m, j3)
    time.sleep(0.5)
    check("approval recorded after cancel is ignored (no run)",
          get(m, j3).get("state") == "cancelled" and not has_report(m, j3))
    payload, is_error = tool(m, "job_cancel", {"job_id": j3}) if j3 else ({}, True)
    check("job_cancel on a finished job reports its final state", not is_error and payload.get("state") == "cancelled")

    # --- 実行中の取消 (子孫ごと終了) ---------------------------------------------------
    j4, _, _ = submit(m, "SPAWN SLEEP")
    decide(m, j4)
    pid = wait_pid(m.root / j4 / "work" / "child.pid")
    check("running worker started a grandchild process", pid is not None and not pid_exited(pid, 0), pid)
    payload, is_error = tool(m, "job_cancel", {"job_id": j4}) if j4 else ({}, True)
    check("job_cancel on a running job -> cancel_requested", not is_error and payload.get("cancel_requested") is True,
          payload)
    info = wait_for(m, j4, jobs.TERMINAL)
    check("running job cancelled -> cancelled, whole process tree killed (Job Object)",
          info.get("state") == "cancelled" and pid_exited(pid), (info.get("state"), info.get("reason")))

    # --- 出力上限 -----------------------------------------------------------------
    j5, _, _ = submit(m, "FLOOD")
    decide(m, j5)
    info = wait_for(m, j5, jobs.TERMINAL)
    stdout_file = m.root / j5 / "report" / "stdout.txt"
    stored = stdout_file.stat().st_size if stdout_file.is_file() else -1
    check("output over 2 MB -> failed (output_limit), stored output capped",
          info.get("state") == "failed" and info.get("reason") == "output_limit"
          and 0 < stored <= jobs.OUTPUT_LIMIT_BYTES, (info.get("state"), info.get("reason"), stored))

    # --- 承認と指示文の一致 -----------------------------------------------------------
    j6, _, _ = submit(m, "EDIT approval hash mismatch")
    decide(m, j6, sha="0" * 64)
    info = wait_for(m, j6, jobs.TERMINAL, 15)
    check("approval for a different instruction hash -> failed (approval_mismatch), not run",
          info.get("state") == "failed" and info.get("reason") == "approval_mismatch" and not has_report(m, j6),
          (info.get("state"), info.get("reason")))
    j7, _, _ = submit(m, "EDIT original instruction")
    if j7:
        (m.root / j7 / "instruction.md").write_bytes(b"EDIT replaced after submission")
    decide(m, j7)  # 承認は提出時のハッシュに結び付いている
    info = wait_for(m, j7, jobs.TERMINAL, 15)
    check("instruction.md changed after submission -> failed (instruction_mismatch), not run",
          info.get("state") == "failed" and info.get("reason") == "instruction_mismatch" and not has_report(m, j7),
          (info.get("state"), info.get("reason")))

    # --- 事後チェック・CLI の失敗 -------------------------------------------------------
    for text, reason, label in [
        ("BASE", "base_modified", "worker modified the base copy"),
        ("OUTSIDE", "files_written_outside_work", "worker wrote into the job folder outside work"),
        ("LINK", "unsafe_work_tree", "hard link created in the work folder"),
        ("FAIL", "cli_failed", "CLI exited with an error"),
    ]:
        jid, _, _ = submit(m, text)
        decide(m, jid)
        info = wait_for(m, jid, jobs.TERMINAL)
        check(f"{label} -> failed ({reason})",
              info.get("state") == "failed" and info.get("reason") == reason, (info.get("state"), info.get("reason")))

    # --- 報告されたモデルが指定と違う: 失敗にせず warnings: ["model_mismatch"] ---------------------------
    jid, _, _ = submit(m, "WRONGMODEL")
    decide(m, jid)
    info = wait_for(m, jid, jobs.TERMINAL)
    rec = jobs.read_json(m.root / jid / "job.json") if jid else None
    check("CLI reported a different model -> succeeded with warnings ['model_mismatch'] (job.json too)",
          info.get("state") == "succeeded" and info.get("reason") is None
          and info.get("warnings") == ["model_mismatch"] and isinstance(rec, dict)
          and rec.get("warnings") == ["model_mismatch"]
          and (info.get("report") or {}).get("models_used") == ["some-other-model"],
          (info.get("state"), info.get("reason"), info.get("warnings")))
    jid, _, _ = submit(m, "DATEDMODEL")
    decide(m, jid)
    info = wait_for(m, jid, jobs.TERMINAL)
    check("CLI reported the requested model with a date / [1m] suffix -> succeeded, no warnings key in job_get",
          info.get("state") == "succeeded" and "warnings" not in info
          and (info.get("report") or {}).get("models_used") == ["claude-opus-5-5-20261101[1m]"],
          (info.get("state"), info.get("reason"), info.get("warnings")))

    # --- Job Object に入れられなければ実行しない ------------------------------------------
    original = jobs.WinJobObject.assign_and_resume

    def refuse(self: Any, pid: int) -> None:
        raise OSError("simulated Job Object assignment failure")

    jobs.WinJobObject.assign_and_resume = refuse  # type: ignore[method-assign]
    try:
        j8, _, _ = submit(m, "EDIT must not run without a Job Object")
        decide(m, j8)
        info = wait_for(m, j8, jobs.TERMINAL)
    finally:
        jobs.WinJobObject.assign_and_resume = original  # type: ignore[method-assign]
    rec = jobs.read_json(m.root / j8 / "job.json") if j8 else None
    unchanged = isinstance(rec, dict) and jobs.scan_tree(m.root / j8 / "work") == rec.get("base_manifest")
    check("Job Object assignment failure -> failed (jobobject_assign_failed), worker never ran",
          info.get("state") == "failed" and info.get("reason") == "jobobject_assign_failed" and unchanged,
          (info.get("state"), info.get("reason")))

    # --- 起動時チェックの実体ハッシュと起動直前の一致確認 -----------------------------------
    changed = new_manager("cli-changed", worker=jobs.SubprocessLauncher(
        launcher.argv, launcher.env, expected_sha256="0" * 64))
    jc, _, _ = submit(changed, "EDIT must not run with a changed CLI")
    decide(changed, jc)
    info = wait_for(changed, jc, jobs.TERMINAL)
    rec = jobs.read_json(changed.root / jc / "job.json") if jc else None
    unchanged = isinstance(rec, dict) and jobs.scan_tree(changed.root / jc / "work") == rec.get("base_manifest")
    check("worker executable differs from the startup check -> failed (cli_changed), not run",
          info.get("state") == "failed" and info.get("reason") == "cli_changed" and unchanged,
          (info.get("state"), info.get("reason")))
    same = new_manager("cli-same", worker=jobs.SubprocessLauncher(
        launcher.argv, launcher.env, expected_sha256=jobs._file_sha256(Path(launcher.argv[0]))))
    js, _, _ = submit(same, "EDIT")
    decide(same, js)
    info = wait_for(same, js, jobs.TERMINAL)
    check("worker executable unchanged -> runs normally", info.get("state") == "succeeded",
          (info.get("state"), info.get("reason")))

    # --- report / diff を保存できなければ成功にしない -------------------------------------------
    for method, expected in (("_save_report", "report_unavailable"), ("_save_diff", "diff_unavailable")):
        original_method = getattr(jobs.JobManager, method)

        def broken(self: Any, *args: Any, **kwargs: Any) -> None:
            raise OSError("simulated save failure")

        setattr(jobs.JobManager, method, broken)
        try:
            jb, _, _ = submit(m, "EDIT")
            decide(m, jb)
            info = wait_for(m, jb, jobs.TERMINAL)
        finally:
            setattr(jobs.JobManager, method, original_method)
        check(f"{method} failure -> failed ({expected}), not succeeded",
              info.get("state") == "failed" and info.get("reason") == expected,
              (info.get("state"), info.get("reason")))

    # --- 起動直後の例外 (ログ出力の失敗) でも子を放置しない -----------------------------------
    recording = RecordingLauncher(launcher)
    lf = new_manager("log-failure", worker=recording)
    original_log = jobs._log

    def failing_log(message: str) -> None:
        if message.endswith(" running"):
            raise RuntimeError("simulated log failure")
        original_log(message)

    jobs._log = failing_log  # type: ignore[assignment]
    try:
        jl, _, _ = submit(lf, "SPAWN SLEEP")
        decide(lf, jl)
        info = wait_for(lf, jl, jobs.TERMINAL)
    finally:
        jobs._log = original_log  # type: ignore[assignment]
    started = recording.started[-1] if recording.started else None
    main_exited = started is not None and started._proc.poll() is not None
    pid = wait_pid(lf.root / jl / "work" / "child.pid", timeout=2) if jl else None
    check("exception right after launch -> failed (internal_error), worker tree not left running",
          info.get("state") == "failed" and info.get("reason") == "internal_error" and main_exited
          and (pid is None or pid_exited(pid)), (info.get("state"), info.get("reason"), main_exited))
    jn, is_error, _ = submit(lf, "EDIT")
    check("after the internal error the manager is not stuck busy", not is_error)
    if jn:
        tool(lf, "job_cancel", {"job_id": jn})

    # --- CLI 出力の孤立サロゲート ----------------------------------------------------------
    ju, _, _ = submit(m, "SURROGATE")
    decide(m, ju)
    info = wait_for(m, ju, jobs.TERMINAL)
    raw = m.call_tool("job_get", {"job_id": ju}) if ju else {}
    try:
        json.dumps(raw, ensure_ascii=False).encode("utf-8")
        encodable = True
    except UnicodeEncodeError:
        encodable = False
    jn, is_error, _ = submit(m, "EDIT after surrogate")
    check("lone surrogates in CLI output: job finishes, job_get output is UTF-8 safe, no busy jam",
          info.get("state") == "succeeded" and encodable and not is_error, (info.get("state"), encodable, is_error))
    if jn:
        tool(m, "job_cancel", {"job_id": jn})

    # --- 実行時間の上限 ---------------------------------------------------------------
    t = new_manager("timeout", run_timeout=4)
    jt, _, _ = submit(t, "SPAWN SLEEP")
    decide(t, jt)
    pid = wait_pid(t.root / jt / "work" / "child.pid")
    info = wait_for(t, jt, jobs.TERMINAL)
    check("run time limit -> failed (timeout), process tree killed",
          info.get("state") == "failed" and info.get("reason") == "timeout" and pid_exited(pid),
          (info.get("state"), info.get("reason"), pid))

    # --- 承認期限切れ -----------------------------------------------------------------
    e = new_manager("expire", approval_ttl=1)
    je, _, _ = submit(e, "EDIT never approved")
    info = wait_for(e, je, jobs.TERMINAL, 15)
    check("no approval within the window -> expired",
          info.get("state") == "expired" and info.get("reason") == "approval_timeout", info.get("state"))

    # --- .jobs のプロセス間ロック (二重起動の拒否) ------------------------------------------
    first = new_manager("lock", start=False)
    jp, _, _ = submit(first, "EDIT pending in the first gateway")
    second = jobs.JobManager(launcher, root=tmp / "lock", poll_interval=0.05)
    try:
        second.prepare()
        refused = False
        managers.append(second)
    except jobs.JobSetupError:
        refused = True
    rec = jobs.read_json(tmp / "lock" / jp / "job.json") if jp else None
    check("second gateway on the same .jobs is refused before recovery; the first one's pending job is unchanged",
          refused and isinstance(rec, dict) and rec.get("state") == "pending" and rec.get("reason") is None,
          (refused, (rec or {}).get("state") if isinstance(rec, dict) else None))
    first.shutdown(timeout=30)  # 正常停止でロックを解放する
    third = jobs.JobManager(launcher, root=tmp / "lock", poll_interval=0.05)
    try:
        third.prepare()
        reopened = True
        managers.append(third)
    except jobs.JobSetupError:
        reopened = False
    check("shutdown releases the .jobs lock (the next gateway can start)", reopened)

    # --- 再起動時の復元 (自動再開しない) ---------------------------------------------------
    r1 = jobs.JobManager(launcher, root=tmp / "restart", poll_interval=0.05)
    r1.prepare()
    jr, _, _ = submit(r1, "EDIT before restart")
    # ゲートウェイの強制終了を模擬: shutdown は呼ばず、OS がロックを解放した状態にする
    r1._release_root_lock()
    r2 = jobs.JobManager(launcher, root=tmp / "restart", poll_interval=0.05)
    recovered = r2.prepare()
    r2.start()
    managers.append(r2)
    info = get(r2, jr)
    check("restart after a forced stop: unfinished job -> failed (gateway_restarted)",
          recovered == 1 and info.get("state") == "failed" and info.get("reason") == "gateway_restarted",
          (recovered, info.get("state"), info.get("reason")))
    decide(r2, jr)
    time.sleep(0.5)
    check("restart: the old job is not resumed even if approved afterwards",
          get(r2, jr).get("state") == "failed" and not has_report(r2, jr))
    jn, is_error, _ = submit(r2, "EDIT after restart")
    check("restart: new jobs are accepted (not busy)", not is_error)
    # 正常停止 → 次の起動: 承認待ちは停止時に failed (gateway_shutdown) になり、復元対象は残らない
    r2.shutdown(timeout=30)
    r3 = jobs.JobManager(launcher, root=tmp / "restart", poll_interval=0.05)
    recovered = r3.prepare()
    managers.append(r3)
    rec = jobs.read_json(tmp / "restart" / jn / "job.json") if jn else None
    check("restart after a normal shutdown: pending job was closed as failed (gateway_shutdown), nothing resumed",
          recovered == 0 and isinstance(rec, dict) and rec.get("state") == "failed"
          and rec.get("reason") == "gateway_shutdown", (recovered, (rec or {}).get("reason") if rec else None))

    # --- 保存上限 (上限に達したら最も古い終了済みジョブを自動削除して受け付ける) -----------------------
    lim = new_manager("limit", start=False)
    stored: List[str] = []
    for i in range(jobs.MAX_STORED_JOBS):
        jid, _, _ = submit(lim, f"EDIT stored job {i}")
        if jid:
            tool(lim, "job_cancel", {"job_id": jid})  # 終了済み (cancelled) にする
            stored.append(jid)
        if i == 0:
            time.sleep(0.1)  # 最も古いジョブの作成時刻を他と確実に区別する
    jn, is_error, payload = submit(lim, f"EDIT job number {jobs.MAX_STORED_JOBS + 1}")
    remaining = jobs.list_job_ids(lim.root)
    check(f"job #{jobs.MAX_STORED_JOBS + 1} at the storage limit ({jobs.MAX_STORED_JOBS}) -> accepted; the oldest "
          "finished job is deleted automatically (no storage_full)",
          len(stored) == jobs.MAX_STORED_JOBS and not is_error and get(lim, jn).get("state") == "pending"
          and stored[0] not in remaining and all(j in remaining for j in stored[1:]) and jn in remaining
          and len(remaining) == jobs.MAX_STORED_JOBS and payload.get("error") != "storage_full",
          (len(stored), is_error, payload.get("error"), len(remaining), stored[:1]))
    if jn:
        tool(lim, "job_cancel", {"job_id": jn})
    lim2 = new_manager("limit-unremovable", start=False, max_stored=2)
    junk = [uuid.uuid4().hex for _ in range(2)]
    for name in junk:
        (lim2.root / name).mkdir()
    jn, is_error, payload = submit(lim2, "EDIT over the limit")
    check("storage limit with nothing finished to delete (folders without job.json) -> still accepted, those "
          "folders are left alone", not is_error and all((lim2.root / n).is_dir() for n in junk), payload)
    if jn:
        tool(lim2, "job_cancel", {"job_id": jn})

    # --- seed のリンク拒否 -------------------------------------------------------------
    seed = tmp / "seed-hardlink"
    seed.mkdir()
    (seed / "a.txt").write_text("a\n", encoding="utf-8")
    os.link(seed / "a.txt", seed / "b.txt")
    s = new_manager("seed-hardlink-jobs", start=False, seed_dir=seed)
    _, is_error, payload = submit(s, "EDIT")
    check("seed containing a hard link -> refused, no job left behind",
          is_error and payload.get("error") == "workspace_unavailable" and not jobs.list_job_ids(s.root), payload)

    try:
        import _winapi
        create_junction = getattr(_winapi, "CreateJunction", None)
    except ImportError:
        create_junction = None
    if create_junction is None:
        print("[SKIP] junction checks (_winapi.CreateJunction is not available)")
    else:
        outside = tmp / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("outside\n", encoding="utf-8")
        seed = tmp / "seed-junction"
        seed.mkdir()
        (seed / "a.txt").write_text("a\n", encoding="utf-8")
        create_junction(str(outside), str(seed / "linked"))
        s = new_manager("seed-junction-jobs", start=False, seed_dir=seed)
        _, is_error, payload = submit(s, "EDIT")
        check("seed containing a junction (reparse point) -> refused, no job left behind",
              is_error and payload.get("error") == "workspace_unavailable" and not jobs.list_job_ids(s.root), payload)
        tree = tmp / "junction-tree"
        tree.mkdir()
        create_junction(str(outside), str(tree / "j"))
        try:
            jobs.scan_tree(tree)
            refused = False
        except jobs.UnsafeTree:
            refused = True
        check("scan_tree refuses a junction inside a tree (does not follow it)", refused)

    # --- KILL_ON_JOB_CLOSE (ゲートウェイの強制終了を模擬) ----------------------------------
    work = tmp / "direct-work"
    work.mkdir()
    proc = launcher.start(work, b"SPAWN SLEEP")
    pid = wait_pid(work / "child.pid")
    alive = pid is not None and not pid_exited(pid, 0)
    proc._job.close()  # ハンドルが閉じる = ゲートウェイ終了時と同じ
    try:
        proc._proc.wait(timeout=15)
        main_exited = True
    except subprocess.TimeoutExpired:
        main_exited = False
        proc._proc.kill()
    check("closing the Job Object handle kills the worker and its descendants (KILL_ON_JOB_CLOSE)",
          alive and main_exited and pid_exited(pid), (alive, main_exited, pid))
    proc.finish()

    # --- 通常停止 (shutdown) で実行中ジョブを止める --------------------------------------------
    d = new_manager("shutdown")
    jd, _, _ = submit(d, "SPAWN SLEEP")
    decide(d, jd)
    pid = wait_pid(d.root / jd / "work" / "child.pid")
    d.shutdown(timeout=60)
    rec = jobs.read_json(d.root / jd / "job.json") if jd else None
    check("gateway shutdown stops a running job (failed gateway_shutdown) and kills its process tree",
          isinstance(rec, dict) and rec.get("state") == "failed" and rec.get("reason") == "gateway_shutdown"
          and pid_exited(pid), (rec or {}).get("reason") if isinstance(rec, dict) else None)


def check_direct_features(tmp: Path, managers: List[jobs.JobManager]) -> None:
    """直接編集モードの新機能: model / effort・Claude の調査ジョブ・continue_from (resume / handoff)・並行実行・
    job_list。ワーカーは本番の claude_argv() / codex_argv() の argv を受け取る偽 CLI (FAKE_SESSION_*)。"""
    fake_claude = tmp / "fake_session_claude.py"
    fake_claude.write_text(FAKE_SESSION_CLAUDE, encoding="utf-8")
    fake_codex = tmp / "fake_session_codex.py"
    fake_codex.write_text(FAKE_SESSION_CODEX, encoding="utf-8")
    claude = session_launcher(fake_claude, jobs.claude_argv)
    codex = session_launcher(fake_codex, jobs.codex_argv)
    ws = tmp / "features-ws"
    ws.mkdir()
    notes = ws / "notes.txt"
    notes.write_text("start\n", encoding="utf-8")
    root = workspace.check_root(str(ws))

    def new_manager(name: str, start: bool = True, gpt: bool = False,
                    models_path: Optional[Path] = None) -> jobs.JobManager:
        jm = jobs.JobManager(claude, root=tmp / name, poll_interval=0.05, workspace_root=root,
                             gpt_launcher=codex if gpt else None, gpt_auto_start=gpt,
                             models_path=models_path or tmp / "models-absent.json")
        jm.prepare()
        managers.append(jm)  # 最後に shutdown してロックを解放する
        if start:
            jm.start()
        return jm

    def send(jm: jobs.JobManager, **args: Any) -> Tuple[str, bool, Dict[str, Any]]:
        payload, is_error = tool(jm, "job_submit", args)
        return str(payload.get("job_id") or ""), is_error, payload

    def listing(jm: jobs.JobManager, **args: Any) -> Dict[str, Any]:
        return tool(jm, "job_list", args)[0]

    def release(name: str) -> None:
        """stdin に "WAIT:<name>" を含むワーカーを先へ進める。"""
        (tmp / f"{name}.go").write_text("go", encoding="ascii")

    def finished(jm: jobs.JobManager, job_id: str) -> Tuple[Dict[str, Any], Dict[str, Any], List[str]]:
        info = wait_for(jm, job_id, jobs.TERMINAL)
        call = worker_call(info)
        return info, call, [str(a) for a in (call.get("argv") or [])]

    # --- model / effort などの入力検査 (ランナーは起動しない) ----------------------------------
    v = new_manager("features-validation", start=False)
    bad: List[Dict[str, Any]] = [
        {"model": ""}, {"model": "-x"}, {"model": "--tools"}, {"model": "a b"}, {"model": "a/b"},
        {"model": "m" * 65}, {"model": "モデル"}, {"model": 5}, {"model": None},
        {"effort": ""}, {"effort": "ultra"}, {"effort": "XHIGH"}, {"effort": "high "}, {"effort": 3},
        {"mode": "review"}, {"mode": ""}, {"engine": "gpt"}, {"continue_from": "0" * 31},
        {"continue_from": "..\\x"}, {"argv": ["x"]},
    ]
    check("direct mode job_submit: malformed model / effort / mode, engine 'gpt' without GPT, malformed "
          "continue_from, extra args -> INVALID_PARAMS",
          all(invalid_params(lambda a=a: v.call_tool("job_submit", {"instruction": "x", **a})) for a in bad))
    bad_list: List[Any] = [{"state": "done"}, {"state": 1}, {"limit": 0}, {"limit": jobs.LIST_MAX_LIMIT + 1},
                           {"limit": "5"}, {"limit": True}, {"limit": 1.5}, {"job_id": "0" * 32}]
    check("job_list rejects a bad state / limit / label / extra args -> INVALID_PARAMS",
          all(invalid_params(lambda a=a: v.call_tool("job_list", a)) for a in bad_list + [{"label": "a/b"}]))
    long_model = "m" + "x-._" * 15 + "abc"  # 64 文字
    jv, is_error, payload = send(v, instruction="x", mode="research", model=long_model, effort="max")
    check("64-character model and effort 'max' accepted; job_submit echoes engine / mode / model / effort",
          not is_error and payload.get("engine") == "claude" and payload.get("mode") == "research"
          and payload.get("model") == long_model and payload.get("effort") == "max", payload)
    if jv:
        tool(v, "job_cancel", {"job_id": jv})
    _, is_error, payload = send(v, instruction="x", continue_from="0" * 32)
    check("continue_from an unknown job -> not_found", is_error and payload.get("error") == "not_found", payload)

    # --- モデル表: 短縮名の解決・別エンジンの名前の拒否・未登録 ID の通過・model_list ---------------------
    wrong = [send(v, instruction="x", model=name) for name in ("sol", "GPT-6-LUNA")]
    check("model of another engine (alias 'sol' / id 'GPT-6-LUNA') with engine claude -> model_wrong_engine "
          "(isError; names engine gpt, not enabled here); nothing is created",
          all(is_error and p.get("error") == "model_wrong_engine" and p.get("model_engine") == "gpt"
              and p.get("engine") == "claude" and "not enabled" in str(p.get("message"))
              and "model_list" in str(p.get("message")) and not jid for jid, is_error, p in wrong)
          and wrong[0][2].get("model") == "sol", [p for _, _, p in wrong])
    alias_ids = []
    for name in ("opus", "Sonnet", "FABLE"):
        jid, is_error, payload = send(v, instruction="x", model=name)
        alias_ids.append((name, is_error, payload.get("model"),
                          (jobs.read_json(v.root / jid / "job.json") or {}).get("model") if jid else None))
        if jid:
            tool(v, "job_cancel", {"job_id": jid})
    check("aliases resolve to the exact id (case-insensitive): opus -> claude-opus-5-5, Sonnet -> "
          "claude-sonnet-5-5, FABLE -> claude-fable-5-2; job_submit and job.json show the id",
          alias_ids == [("opus", False, "claude-opus-5-5", "claude-opus-5-5"),
                        ("Sonnet", False, "claude-sonnet-5-5", "claude-sonnet-5-5"),
                        ("FABLE", False, "claude-fable-5-2", "claude-fable-5-2")], alias_ids)
    jn, is_error, payload = send(v, instruction="x", model="Claude-Opus-6-0-Preview")
    check("an unlisted (new) model id is accepted and passed through unchanged",
          not is_error and payload.get("model") == "Claude-Opus-6-0-Preview", payload)
    if jn:
        tool(v, "job_cancel", {"job_id": jn})
    listed, is_error = tool(v, "model_list", {})
    claude_entry = (listed.get("engines") or {}).get("claude") or {}
    check("model_list (GPT disabled): only engine claude, its defaults and models with aliases, and the note",
          not is_error and list(listed.get("engines") or {}) == ["claude"]
          and claude_entry.get("defaults") == {"edit": {"model": "claude-opus-5-5", "effort": "xhigh"},
                                               "research": {"model": "claude-fable-5-2", "effort": "high"}}
          and claude_entry.get("models") == [{"id": k, "aliases": v}
                                             for k, v in jobs.BUILTIN_MODELS["claude"]["models"].items()]
          and listed.get("note") == ("Pass any alias or model id to job_submit(model=...). Unlisted new model IDs "
                                     "are also accepted."), listed)
    check("model_list rejects arguments -> INVALID_PARAMS",
          invalid_params(lambda: v.call_tool("model_list", {"engine": "claude"})))

    # --- models.json: 読み込み・呼び出しのたびの読み直し・壊れていれば組み込み表へ戻る ------------------------
    models_file = tmp / "features-models.json"
    models_file.write_text(json.dumps({"version": 1, "engines": {"claude": {
        "models": {"claude-opus-6-0": ["opus6", "next"], "claude-opus-5-5": ["opus"]},
        "defaults": {"research": ["opus6", "medium"]}}}}), encoding="utf-8")
    mf = new_manager("features-models", start=False, models_path=models_file)
    listed, _ = tool(mf, "model_list", {})
    entry = (listed.get("engines") or {}).get("claude") or {}
    jr, _, research_payload = send(mf, instruction="x", mode="research")
    je, _, alias_payload = send(mf, instruction="x", model="NEXT")
    for jid in (jr, je):
        if jid:
            tool(mf, "job_cancel", {"job_id": jid})
    check("models.json: models / aliases replace the claude list, a default given as an alias is resolved, the "
          "edit default not given stays built-in; job_submit uses them",
          entry.get("models") == [{"id": "claude-opus-6-0", "aliases": ["opus6", "next"]},
                                  {"id": "claude-opus-5-5", "aliases": ["opus"]}]
          and entry.get("defaults") == {"edit": {"model": "claude-opus-5-5", "effort": "xhigh"},
                                        "research": {"model": "claude-opus-6-0", "effort": "medium"}}
          and research_payload.get("model") == "claude-opus-6-0" and research_payload.get("effort") == "medium"
          and alias_payload.get("model") == "claude-opus-6-0", (listed, research_payload, alias_payload))
    models_file.write_text(json.dumps({"version": 1, "engines": {"claude": {
        "models": {"claude-haiku-5-0": ["haiku"]}}}}), encoding="utf-8")
    listed, _ = tool(mf, "model_list", {})
    jh, _, haiku_payload = send(mf, instruction="x", model="haiku")
    if jh:
        tool(mf, "job_cancel", {"job_id": jh})
    check("models.json is re-read on every call (no restart): an edited file takes effect at once",
          [m.get("id") for m in ((listed.get("engines") or {}).get("claude") or {}).get("models") or []]
          == ["claude-haiku-5-0"] and haiku_payload.get("model") == "claude-haiku-5-0", (listed, haiku_payload))
    broken = [
        b"{not json", json.dumps({"engines": {}}).encode(),
        json.dumps({"version": 1, "engines": {"llama": {}}}).encode(),
        json.dumps({"version": 1, "engines": {"claude": {"models": {"-bad": []}}}}).encode(),
        json.dumps({"version": 1, "engines": {"claude": {"models": {"a": ["x", "X"]}}}}).encode(),
        json.dumps({"version": 1, "engines": {"claude": {"defaults": {"edit": ["sol", "high"]}}}}).encode(),
        json.dumps({"version": 1, "engines": {"claude": {"defaults": {"edit": ["opus", "ultra"]}}}}).encode(),
    ]
    fallbacks = []
    for data in broken:
        models_file.write_bytes(data)
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            listed, is_error = tool(mf, "model_list", {})
        claude_models = ((listed.get("engines") or {}).get("claude") or {}).get("models") or []
        fallbacks.append(not is_error and [m.get("id") for m in claude_models]
                         == list(jobs.BUILTIN_MODELS["claude"]["models"])
                         and "features-models.json" in log.getvalue() and "built-in model table" in log.getvalue())
    check("a broken models.json (bad JSON / format / engine / model id / duplicate name / default of another "
          "engine / bad effort) -> warning in the log and the built-in table is used",
          all(fallbacks), fallbacks)

    # --- Claude の調査ジョブ (Read のみ・既定 claude-fable-5-2 / high・差分なし) ---------------------
    f = new_manager("features")
    before = notes.read_bytes()
    r1, is_error, payload = send(f, instruction="EDIT INVESTIGATE notes.txt", mode="research")
    check("claude research job_submit (GPT disabled): engine claude, default model claude-fable-5-2 / effort high",
          not is_error and payload.get("engine") == "claude" and payload.get("mode") == "research"
          and payload.get("model") == "claude-fable-5-2" and payload.get("effort") == "high", payload)
    info, call, argv = finished(f, r1)
    r1_session = opt(argv, "--session-id")
    check("claude research run: --tools Read only, --model claude-fable-5-2 --effort high, new --session-id, "
          "research preamble + instruction on stdin",
          info.get("state") == "succeeded" and opt(argv, "--tools") == "Read"
          and opt(argv, "--model") == "claude-fable-5-2" and opt(argv, "--effort") == "high"
          and jobs.valid_session_id(r1_session) is not None and "--resume" not in argv
          and call.get("stdin") == jobs.CLAUDE_RESEARCH_PREAMBLE + "EDIT INVESTIGATE notes.txt",
          (info.get("state"), info.get("reason"), argv))
    check("research job_get: mode / model / effort shown, report only (no changes / diff / snapshot), workspace "
          "unchanged, resumable",
          info.get("mode") == "research" and info.get("model") == "claude-fable-5-2" and info.get("effort") == "high"
          and "changes" not in info and "diff" not in info and isinstance(info.get("report"), dict)
          and info.get("resumable") is True and notes.read_bytes() == before and bool(r1)
          and not (f.root / r1 / "base").exists() and not (f.root / r1 / "diff").exists(), sorted(info))

    # --- 編集ジョブの既定値・model / effort の指定 --------------------------------------------------
    e1, is_error, payload = send(f, instruction="EDIT notes.txt")
    info, call, argv = finished(f, e1)
    check("claude edit (defaults): claude-opus-5-5 / xhigh, --tools Read,Edit,Write, new --session-id; diff shows "
          "the edit",
          not is_error and payload.get("mode") == "edit" and payload.get("model") == "claude-opus-5-5"
          and payload.get("effort") == "xhigh" and info.get("state") == "succeeded"
          and opt(argv, "--tools") == "Read,Edit,Write" and opt(argv, "--model") == "claude-opus-5-5"
          and opt(argv, "--effort") == "xhigh" and jobs.valid_session_id(opt(argv, "--session-id")) is not None
          and call.get("stdin") == jobs.DIRECT_PREAMBLE + "EDIT notes.txt"
          and {"path": "notes.txt", "status": "modified"} in (info.get("changes") or [])
          and "+edited by fake claude" in str(info.get("diff")), (info.get("state"), info.get("reason"), argv))
    m1, is_error, payload = send(f, instruction="EDIT with a chosen model", model="claude-sonnet-5-5", effort="low")
    info, call, argv = finished(f, m1)
    m1_session = opt(argv, "--session-id")
    check("model / effort given -> --model / --effort, shown by job_submit / job_get, reported model accepted",
          not is_error and payload.get("model") == "claude-sonnet-5-5" and payload.get("effort") == "low"
          and info.get("state") == "succeeded" and opt(argv, "--model") == "claude-sonnet-5-5"
          and opt(argv, "--effort") == "low" and info.get("model") == "claude-sonnet-5-5"
          and info.get("effort") == "low"
          and (info.get("report") or {}).get("models_used") == ["claude-sonnet-5-5"],
          (info.get("state"), info.get("reason"), argv))

    # --- continue_from: 同じエンジンはセッションを再開 (resume) --------------------------------------
    c1, is_error, payload = send(f, instruction="EDIT follow-up", continue_from=m1)
    info, call, argv = finished(f, c1)
    check("continue_from (same engine) -> resume: --resume <previous session>, no --session-id, no handoff; "
          "mode / model / effort inherited",
          not is_error and payload.get("continuation") == "resume" and payload.get("continued_from") == m1
          and payload.get("mode") == "edit" and payload.get("model") == "claude-sonnet-5-5"
          and payload.get("effort") == "low" and info.get("state") == "succeeded"
          and m1_session is not None and opt(argv, "--resume") == m1_session and "--session-id" not in argv
          and opt(argv, "--tools") == "Read,Edit,Write" and opt(argv, "--model") == "claude-sonnet-5-5"
          and opt(argv, "--effort") == "low" and call.get("stdin") == jobs.DIRECT_PREAMBLE + "EDIT follow-up"
          and info.get("continuation") == "resume" and info.get("continued_from") == m1
          and info.get("resumable") is True and bool(c1) and not (f.root / c1 / "handoff.md").exists(),
          (payload, info.get("state"), info.get("reason"), argv))
    c2, is_error, payload = send(f, instruction="override", continue_from=m1, model="claude-opus-5-5", effort="max")
    info, call, argv = finished(f, c2)
    check("continue_from with model / effort given -> those override the inherited ones (same session resumed)",
          not is_error and payload.get("model") == "claude-opus-5-5" and payload.get("effort") == "max"
          and info.get("state") == "succeeded" and opt(argv, "--model") == "claude-opus-5-5"
          and opt(argv, "--effort") == "max" and opt(argv, "--resume") == m1_session,
          (payload, info.get("state"), info.get("reason"), argv))

    # --- session_in_use / 未終了のジョブへの continue_from は予約実行 ---------------------------------
    w1, is_error, _ = send(f, instruction="WAIT:sess consult again", continue_from=r1)
    running = wait_for(f, w1, {"running"})
    _, err_in_use, in_use = send(f, instruction="same session", continue_from=r1)
    early, err_early, sched = send(f, instruction="scheduled follow-up", continue_from=w1)
    check("continue_from a session another active job is using -> session_in_use (active_job_id)",
          not is_error and running.get("state") == "running" and err_in_use
          and in_use.get("error") == "session_in_use" and in_use.get("active_job_id") == w1, in_use)
    waiting = get(f, early)
    check("continue_from a job that has not finished -> scheduled (pending, scheduled_after; mode inherited; "
          "continuation decided at release)",
          not err_early and sched.get("state") == "pending" and sched.get("scheduled_after") == w1
          and sched.get("continued_from") == w1 and sched.get("continuation") is None
          and sched.get("mode") == "research" and "job_wait" in str(sched.get("message"))
          and waiting.get("state") == "pending" and waiting.get("waiting_for") == w1
          and waiting.get("scheduled_after") == w1, (sched, waiting))
    time.sleep(0.5)
    check("the scheduled job does not start while the job it waits for is running",
          get(f, early).get("state") == "pending" and bool(early) and not (f.root / early / "report").exists())
    release("sess")
    info, call, argv = finished(f, w1)
    check("resumed research job: mode / model / effort inherited (--tools Read, claude-fable-5-2 / high), "
          "--resume <research session>",
          info.get("state") == "succeeded" and info.get("mode") == "research" and opt(argv, "--tools") == "Read"
          and opt(argv, "--model") == "claude-fable-5-2" and opt(argv, "--effort") == "high"
          and opt(argv, "--resume") == r1_session, (info.get("state"), info.get("reason"), argv))
    info, call, argv = finished(f, early)
    check("after that job succeeded the scheduled job starts by itself: same engine -> resume of its session",
          info.get("state") == "succeeded" and info.get("continuation") == "resume"
          and info.get("continued_from") == w1 and info.get("scheduled_after") == w1 and "waiting_for" not in info
          and opt(argv, "--resume") == r1_session and opt(argv, "--tools") == "Read"
          and call.get("stdin") == jobs.CLAUDE_RESEARCH_PREAMBLE + "scheduled follow-up",
          (info.get("state"), info.get("reason"), info.get("continuation"), argv))

    # --- 再開できなかったら resume_failed (新しいセッションへ切り替えない)。その後の継続は handoff ----------
    jf, _, _ = send(f, instruction="NOSESSION follow-up", continue_from=e1)
    info, _, _ = finished(f, jf)
    check("resume the CLI cannot do -> failed (resume_failed), no session recorded (not resumable)",
          info.get("state") == "failed" and info.get("reason") == "resume_failed"
          and info.get("resumable") is False, (info.get("state"), info.get("reason"), info.get("resumable")))
    jh, is_error, payload = send(f, instruction="after the failed resume", continue_from=jf)
    info, call, argv = finished(f, jh)
    stdin = str(call.get("stdin") or "")
    check("continue_from a job without a session (same engine) -> handoff in a new session",
          not is_error and payload.get("continuation") == "handoff" and info.get("state") == "succeeded"
          and "--resume" not in argv and jobs.valid_session_id(opt(argv, "--session-id")) is not None
          and stdin.startswith(jobs.HANDOFF_PREAMBLE) and "NOSESSION follow-up" in stdin
          and "failed (resume_failed)" in stdin
          and stdin.endswith(jobs.DIRECT_PREAMBLE + "after the failed resume"),
          (payload, info.get("state"), info.get("reason"), stdin[:200]))

    # --- 並行実行: 編集 1 件 + 調査 2 件まで -------------------------------------------------------
    ed, _, _ = send(f, instruction="EDIT WAIT:c1")
    wait_for(f, ed, {"running"})
    time.sleep(0.1)  # 作成時刻の順序を確実にする
    ra, _, _ = send(f, instruction="WAIT:c2 first research", mode="research")
    time.sleep(0.1)
    rb, _, _ = send(f, instruction="WAIT:c3 second research", mode="research")
    states = [wait_for(f, j, {"running"}).get("state") for j in (ra, rb)] + [get(f, ed).get("state")]
    check("edit job + 2 research jobs run at the same time", bool(ed and ra and rb) and states == ["running"] * 3,
          states)
    _, busy_edit, pe = send(f, instruction="EDIT second edit")
    active = {(j.get("job_id"), j.get("mode"), j.get("engine")) for j in pe.get("active_jobs") or []}
    check("second edit job while one runs -> busy (active_job_id = the running edit; active_jobs lists all 3)",
          busy_edit and pe.get("error") == "busy" and pe.get("active_job_id") == ed
          and active == {(ed, "edit", "claude"), (ra, "research", "claude"), (rb, "research", "claude")}, pe)
    _, busy_research, pr = send(f, instruction="third research", mode="research")
    check("third research job while 2 run -> busy (limit 2; active_job_id = the oldest research job)",
          busy_research and pr.get("error") == "busy" and pr.get("active_job_id") == ra, pr)
    act = listing(f, state="active")
    check("job_list state=active during the run: the 3 jobs newest first; slots edit 1/1, research 2/2, "
          "action 0/1",
          [j.get("job_id") for j in act.get("jobs") or []] == [rb, ra, ed] and act.get("total") == 3
          and act.get("slots") == {"edit": "1/1", "research": "2/2", "action": "0/1"}, act)
    payload, _ = tool(f, "job_cancel", {"job_id": ed}) if ed else ({}, True)
    cancelled = wait_for(f, ed, jobs.TERMINAL)
    check("cancelling the edit job stops only it; both research jobs keep running",
          payload.get("cancel_requested") is True and cancelled.get("state") == "cancelled"
          and get(f, ra).get("state") == "running" and get(f, rb).get("state") == "running",
          (cancelled.get("state"), get(f, ra).get("state"), get(f, rb).get("state")))
    e2, is_error, _ = send(f, instruction="EDIT after the cancel")
    info = wait_for(f, e2, jobs.TERMINAL)
    check("the edit slot is free again: a new edit job runs while the research jobs are still running",
          not is_error and info.get("state") == "succeeded" and get(f, ra).get("state") == "running",
          (is_error, info.get("state"), info.get("reason")))
    release("c2")
    release("c3")
    results = [wait_for(f, j, jobs.TERMINAL).get("state") for j in (ra, rb)]
    check("the research jobs then finish normally", results == ["succeeded", "succeeded"], results)

    # --- job_list: 順序・limit・state="active"・slots ------------------------------------------
    ls = new_manager("features-list")
    texts = ["first list job", "second list job", "third list job " + "x" * 200]
    done: List[str] = []
    for text in texts:
        jid, _, _ = send(ls, instruction=text, mode="research")
        wait_for(ls, jid, jobs.TERMINAL)
        done.append(jid)
        time.sleep(0.1)  # 作成時刻の順序を確実にする
    live, _, _ = send(ls, instruction="WAIT:ls still running", mode="research")
    wait_for(ls, live, {"running"})
    full = listing(ls)
    items = {j.get("job_id"): j for j in full.get("jobs") or []}
    check("job_list (defaults): newest first, total, slots (edit 0/1, research 1/2, action 0/1)",
          [j.get("job_id") for j in full.get("jobs") or []] == [live, done[2], done[1], done[0]]
          and full.get("total") == 4
          and full.get("slots") == {"edit": "0/1", "research": "1/2", "action": "0/1"}, full)
    first, third, running = items.get(done[0]) or {}, items.get(done[2]) or {}, items.get(live) or {}
    check("job_list items: state / engine / mode / model / effort / target / resumable / instruction_head "
          f"(first {jobs.INSTRUCTION_HEAD_CHARS} characters)",
          first.get("state") == "succeeded" and first.get("engine") == "claude" and first.get("mode") == "research"
          and first.get("model") == "claude-fable-5-2" and first.get("effort") == "high"
          and first.get("target") == "workspace" and first.get("resumable") is True
          and first.get("instruction_head") == texts[0]
          and third.get("instruction_head") == texts[2][:jobs.INSTRUCTION_HEAD_CHARS]
          and running.get("state") == "running" and running.get("resumable") is False, (first, running))
    limited = listing(ls, limit=2)
    check("job_list limit=2: the 2 newest jobs, total still 4",
          [j.get("job_id") for j in limited.get("jobs") or []] == [live, done[2]] and limited.get("total") == 4,
          limited)
    only_active = listing(ls, state="active")
    check("job_list state=active: only pending / running jobs",
          [j.get("job_id") for j in only_active.get("jobs") or []] == [live] and only_active.get("total") == 1,
          only_active)
    release("ls")
    wait_for(ls, live, jobs.TERMINAL)

    # --- continue_from: 別エンジンは前ジョブの記録を引き継ぐ (handoff) ----------------------------------
    g = new_manager("features-gpt", gpt=True)
    p, _, _ = send(g, instruction="EDIT handoff source", engine="claude")
    pinfo = wait_for(g, p, jobs.TERMINAL)
    h, is_error, payload = send(g, instruction="continue on GPT", continue_from=p, engine="gpt")
    info, call, argv = finished(g, h)
    stdin = str(call.get("stdin") or "")
    check("continue_from with another engine -> handoff; GPT defaults (gpt-6.1-sol / high, not inherited), "
          "mode inherited",
          not is_error and payload.get("continuation") == "handoff" and payload.get("continued_from") == p
          and payload.get("engine") == "gpt" and payload.get("mode") == "edit"
          and payload.get("model") == "gpt-6.1-sol" and payload.get("effort") == "high", payload)
    check("handoff stdin: handoff preamble + previous instruction / report / changed files, then the direct "
          "preamble + new instruction; a new Codex session (codex exec, not resume)",
          pinfo.get("state") == "succeeded" and info.get("state") == "succeeded"
          and stdin.startswith(jobs.HANDOFF_PREAMBLE) and "engine: claude, mode: edit" in stdin
          and "前のジョブの指示]\nEDIT handoff source" in stdin
          and "(報告なし)" not in stdin and "- modified: notes.txt" in stdin
          and stdin.endswith(jobs.DIRECT_PREAMBLE + "continue on GPT")
          and argv[:1] == ["exec"] and argv[1:2] != ["resume"] and opt(argv, "--model") == "gpt-6.1-sol"
          and 'sandbox_mode="workspace-write"' in argv and bool(h) and (g.root / h / "handoff.md").is_file()
          and info.get("continuation") == "handoff" and info.get("resumable") is True,
          (info.get("state"), info.get("reason"), argv, stdin[:300]))

    # --- GPT 有効時のモデル表: model_list は両エンジン、別エンジンの名前は engine の指定を案内する --------------
    listed, is_error = tool(g, "model_list", {})
    engines = listed.get("engines") or {}
    check("model_list (GPT enabled): engines claude and gpt; gpt defaults gpt-6.1-sol / high and gpt-6-luna / "
          "xhigh, models gpt-6.1-sol (sol) and gpt-6-luna (luna)",
          not is_error and list(engines) == ["claude", "gpt"]
          and (engines.get("gpt") or {}).get("defaults") == {"edit": {"model": "gpt-6.1-sol", "effort": "high"},
                                                            "research": {"model": "gpt-6-luna", "effort": "xhigh"}}
          and (engines.get("gpt") or {}).get("models") == [{"id": k, "aliases": v}
                                                          for k, v in jobs.BUILTIN_MODELS["gpt"]["models"].items()], listed)
    jw, is_error, payload = send(g, instruction="x", engine="gpt", model="opus")
    check("engine gpt with model 'opus' -> model_wrong_engine, the message suggests engine='claude'",
          is_error and not jw and payload.get("error") == "model_wrong_engine"
          and payload.get("model_engine") == "claude" and "engine='claude'" in str(payload.get("message"))
          and "not enabled" not in str(payload.get("message")), payload)
    ja, is_error, payload = send(g, instruction="EDIT via alias", engine="claude", model="sonnet", effort="low")
    info, call, argv = finished(g, ja)
    check("alias on a real run: model 'sonnet' -> --model claude-sonnet-5-5, the reported model matches (succeeded, "
          "no warnings)",
          not is_error and payload.get("model") == "claude-sonnet-5-5" and info.get("state") == "succeeded"
          and opt(argv, "--model") == "claude-sonnet-5-5" and info.get("model") == "claude-sonnet-5-5"
          and "warnings" not in info, (payload, info.get("state"), info.get("reason"), argv))


def check_wait_and_schedule(tmp: Path, managers: List[jobs.JobManager]) -> None:
    """直接編集モードの job_wait・job_get の detail (summary / full)・予約実行 (未終了のジョブへの continue_from)・
    timeout_min・outputs/ (action の出力先) の差分除外。ワーカーは FAKE_SESSION_CLAUDE。"""
    fake_claude = tmp / "fake_session_claude.py"
    if not fake_claude.is_file():
        fake_claude.write_text(FAKE_SESSION_CLAUDE, encoding="utf-8")
    claude = session_launcher(fake_claude, jobs.claude_argv)
    ws = tmp / "sched-ws"
    ws.mkdir()
    (ws / "notes.txt").write_text("start\n", encoding="utf-8")
    root = workspace.check_root(str(ws))

    def new_manager(name: str, **kw: Any) -> jobs.JobManager:
        kw.setdefault("models_path", tmp / "models-absent.json")  # 実際の models.json の有無に左右されない
        jm = jobs.JobManager(claude, root=tmp / name, poll_interval=0.05, workspace_root=root, **kw)
        jm.prepare()
        managers.append(jm)  # 最後に shutdown してロックを解放する
        jm.start()
        return jm

    def send(jm: jobs.JobManager, **args: Any) -> Tuple[str, bool, Dict[str, Any]]:
        payload, is_error = tool(jm, "job_submit", args)
        return str(payload.get("job_id") or ""), is_error, payload

    def release(name: str) -> None:
        """stdin に "WAIT:<name>" を含むワーカーを先へ進める。"""
        (tmp / f"{name}.go").write_text("go", encoding="ascii")

    def wait_call(jm: jobs.JobManager, job_ids: List[str],
                  timeout_sec: Optional[int] = None) -> Tuple[Dict[str, Any], bool, float]:
        args: Dict[str, Any] = {"job_ids": job_ids}
        if timeout_sec is not None:
            args["timeout_sec"] = timeout_sec
        started = time.monotonic()
        payload, is_error = tool(jm, "job_wait", args)
        return payload, is_error, time.monotonic() - started

    def argv_of(info: Dict[str, Any]) -> List[str]:
        return [str(a) for a in (worker_call(info).get("argv") or [])]

    s = new_manager("sched")

    # --- job_wait: 入力検査 -----------------------------------------------------------------
    ids6 = [f"{i:032x}" for i in range(jobs.WAIT_MAX_IDS + 1)]
    bad_wait: List[Any] = [
        {}, {"job_ids": []}, {"job_ids": ids6}, {"job_ids": "0" * 32}, {"job_ids": ["..\\x"]}, {"job_ids": [1]},
        {"job_ids": ["A" * 32]}, {"job_ids": ["0" * 32], "timeout_sec": jobs.WAIT_MAX_SEC + 1},
        {"job_ids": ["0" * 32], "timeout_sec": -1}, {"job_ids": ["0" * 32], "timeout_sec": True},
        {"job_ids": ["0" * 32], "timeout_sec": "5"}, {"job_ids": ["0" * 32], "timeout_sec": 1.5},
        {"job_ids": ["0" * 32], "state": "all"}, "not-an-object",
    ]
    check(f"job_wait rejects an empty / over-{jobs.WAIT_MAX_IDS} / malformed job_ids, timeout_sec outside "
          f"0-{jobs.WAIT_MAX_SEC} or not an integer, extra args -> INVALID_PARAMS",
          all(invalid_params(lambda a=a: s.call_tool("job_wait", a)) for a in bad_wait))

    # --- job_wait: 終了済み + not_found はすぐ返る ----------------------------------------------
    d1, _, _ = send(s, instruction="EDIT first job")
    wait_for(s, d1, jobs.TERMINAL)
    payload, is_error, elapsed = wait_call(s, [d1, "0" * 32], 30)
    items = payload.get("jobs") or []
    check("job_wait on a finished job + an unknown job_id: returns at once with done=true, the finished job as a "
          "summary (no diff) and not_found for the other",
          not is_error and payload.get("done") is True and elapsed < 3 and len(items) == 2
          and items[0].get("job_id") == d1 and items[0].get("state") == "succeeded" and "diff" not in items[0]
          and items[0].get("diff_available") is True and items[1] == {"job_id": "0" * 32, "error": "not_found"},
          (payload, round(elapsed, 2)))

    # --- job_wait: timeout / timeout_sec=0 / 終了したらすぐ返る ------------------------------------------
    lw, _, _ = send(s, instruction="WAIT:sw_long research", mode="research")
    wait_for(s, lw, {"running"})
    payload, is_error, elapsed = wait_call(s, [lw], 1)
    items = payload.get("jobs") or []
    check("job_wait timeout_sec=1 on a running job: returns after about 1 s, done=false, the job still running, "
          "message says to call job_wait again",
          not is_error and payload.get("done") is False and 0.9 <= elapsed < 5 and payload.get("waited_sec") in (1, 2)
          and len(items) == 1 and items[0].get("state") == "running"
          and "job_wait again" in str(payload.get("message")), (payload, round(elapsed, 2)))
    payload, is_error, elapsed = wait_call(s, [lw], 0)
    check("job_wait timeout_sec=0: returns the current state without waiting",
          not is_error and payload.get("done") is False and payload.get("waited_sec") == 0 and elapsed < 1,
          (payload, round(elapsed, 2)))
    timer = threading.Timer(1.0, release, args=("sw_long",))
    timer.start()
    payload, is_error, elapsed = wait_call(s, [lw], 30)
    timer.join()
    items = payload.get("jobs") or []
    check("job_wait returns as soon as the job finishes (about 1 s here, not the 30 s timeout_sec)",
          not is_error and payload.get("done") is True and 0.5 <= elapsed < 20 and len(items) == 1
          and items[0].get("state") == "succeeded" and "message" not in payload, (payload, round(elapsed, 2)))

    # --- job_wait: 同時待機の上限 (MAX_WAITERS) -----------------------------------------------------
    cw, _, _ = send(s, instruction="WAIT:sw_crowd research", mode="research")
    wait_for(s, cw, {"running"})
    results: List[Dict[str, Any]] = []

    def waiter() -> None:
        results.append(tool(s, "job_wait", {"job_ids": [cw], "timeout_sec": 30})[0])

    threads = [threading.Thread(target=waiter, daemon=True) for _ in range(jobs.MAX_WAITERS)]
    for thread in threads:
        thread.start()
    deadline = time.time() + 10
    while s._waiters < jobs.MAX_WAITERS and time.time() < deadline:
        time.sleep(0.02)
    payload, is_error, elapsed = wait_call(s, [cw], 30)
    check(f"job_wait while {jobs.MAX_WAITERS} calls are already waiting: returns at once (done=false, waited_sec 0, "
          "message about the limit) with the current state",
          not is_error and payload.get("done") is False and payload.get("waited_sec") == 0 and elapsed < 2
          and "Too many" in str(payload.get("message"))
          and ((payload.get("jobs") or [{}])[0]).get("state") == "running", (payload, round(elapsed, 2)))
    release("sw_crowd")
    for thread in threads:
        thread.join(30)
    check("the waiting job_wait calls all return done=true when the job finishes",
          len(results) == jobs.MAX_WAITERS and all(r.get("done") is True for r in results), results)

    # --- job_submit の wait_sec: 入力検査 ------------------------------------------------------
    before_ids = jobs.list_job_ids(s.root)
    check(f"job_submit wait_sec must be an integer 0-{jobs.WAIT_MAX_SEC} (-1, {jobs.WAIT_MAX_SEC + 1}, '5', 1.5, "
          "true, null -> INVALID_PARAMS); no job is created",
          all(invalid_params(lambda w=w: s.call_tool("job_submit", {"instruction": "EDIT x", "wait_sec": w}))
              for w in (-1, jobs.WAIT_MAX_SEC + 1, "5", 1.5, True, None))
          and jobs.list_job_ids(s.root) == before_ids)

    # --- wait_sec: 終わればその場で job_get の要約が返る ------------------------------------------
    started = time.monotonic()
    we, err, pay = send(s, instruction="EDIT finished within wait_sec", wait_sec=30)
    elapsed = time.monotonic() - started
    check("job_submit wait_sec=30 on a quick edit job: one call returns the finished job as the job_get summary "
          "(state succeeded, report, changes, diff_available, hint; no diff) plus waited_sec",
          not err and bool(we) and pay.get("job_id") == we and pay.get("state") == "succeeded"
          and isinstance(pay.get("waited_sec"), int) and 0 <= pay["waited_sec"] <= 30 and elapsed < 25
          and pay.get("diff_available") is True and "diff" not in pay and "detail='full'" in str(pay.get("hint"))
          and pay.get("changes") == [{"path": "notes.txt", "status": "modified"}]
          and isinstance((pay.get("report") or {}).get("result"), str), (pay, round(elapsed, 2)))
    w0, err0, pay0 = send(s, instruction="research with wait_sec 0", mode="research", wait_sec=0)
    check("job_submit wait_sec=0: the plain submission reply at once (state pending, no waited_sec)",
          not err0 and pay0.get("state") == "pending" and "waited_sec" not in pay0, pay0)
    wait_for(s, w0, jobs.TERMINAL)

    # --- wait_sec: 時間内に終わらなければ running と waited_sec ---------------------------------------
    started = time.monotonic()
    wr, err, pay = send(s, instruction="WAIT:sw_auto research", mode="research", wait_sec=1)
    elapsed = time.monotonic() - started
    check("job_submit wait_sec=1 on a job that keeps running: returns after about 1 s with job_id, state running, "
          "waited_sec and a message pointing to job_wait (no report yet)",
          not err and bool(wr) and pay.get("job_id") == wr and pay.get("state") == "running"
          and pay.get("waited_sec") in (1, 2) and 0.9 <= elapsed < 5 and pay.get("mode") == "research"
          and "job_wait" in str(pay.get("message")) and "report" not in pay, (pay, round(elapsed, 2)))

    # --- wait_sec: 予約ジョブ (未終了のジョブへの continue_from) は待たずに返る ---------------------------
    started = time.monotonic()
    wc, err, pay = send(s, instruction="scheduled child with wait_sec", continue_from=wr, wait_sec=30)
    elapsed = time.monotonic() - started
    check("job_submit wait_sec=30 on a scheduled job (continue_from a running job): returns at once without "
          "waiting for the parent (state pending, scheduled_after, waited_sec 0)",
          not err and bool(wc) and pay.get("state") == "pending" and pay.get("scheduled_after") == wr
          and pay.get("waited_sec") == 0 and elapsed < 3, (pay, round(elapsed, 2)))
    release("sw_auto")
    wrinfo = wait_for(s, wr, jobs.TERMINAL)
    wcinfo = wait_for(s, wc, jobs.TERMINAL)
    check("after release, the job that outlived wait_sec and its scheduled child both succeed",
          wrinfo.get("state") == "succeeded" and wcinfo.get("state") == "succeeded"
          and wcinfo.get("continuation") == "resume",
          (wrinfo.get("state"), wcinfo.get("state"), wcinfo.get("reason")))

    # --- wait_sec: 同時待機数 (MAX_WAITERS) が埋まっていてもエラーにせず、作ったジョブを待たずに返す ---------------
    hold, _, _ = send(s, instruction="WAIT:sw_hold research", mode="research")
    wait_for(s, hold, {"running"})
    held: List[Dict[str, Any]] = []

    def holder() -> None:
        held.append(tool(s, "job_wait", {"job_ids": [hold], "timeout_sec": 30})[0])

    holders = [threading.Thread(target=holder, daemon=True) for _ in range(jobs.MAX_WAITERS)]
    for thread in holders:
        thread.start()
    deadline = time.time() + 10
    while s._waiters < jobs.MAX_WAITERS and time.time() < deadline:
        time.sleep(0.02)
    started = time.monotonic()
    wq, err, pay = send(s, instruction="WAIT:sw_crowd2 research", mode="research", wait_sec=30)
    elapsed = time.monotonic() - started
    check(f"job_submit wait_sec=30 while {jobs.MAX_WAITERS} waits are in progress: not an error; returns at once "
          "with the created job_id, its state and waited_sec 0 (message: too many waits, use job_wait)",
          not err and bool(wq) and pay.get("job_id") == wq and pay.get("state") in ("pending", "running")
          and pay.get("waited_sec") == 0 and elapsed < 3 and "too many" in str(pay.get("message")).lower()
          and "job_wait" in str(pay.get("message")), (pay, round(elapsed, 2)))
    release("sw_hold")
    release("sw_crowd2")
    for thread in holders:
        thread.join(30)
    wait_for(s, hold, jobs.TERMINAL)
    wait_for(s, wq, jobs.TERMINAL)

    # --- wait_sec: 運用者の承認待ち (GPT、自動開始なし) は待たずに返る ------------------------------------
    fake_codex = tmp / "fake_session_codex.py"
    if not fake_codex.is_file():
        fake_codex.write_text(FAKE_SESSION_CODEX, encoding="utf-8")
    g = new_manager("sched-gpt", gpt_launcher=session_launcher(fake_codex, jobs.codex_argv))
    started = time.monotonic()
    wg, err, pay = send(g, instruction="EDIT gpt job that waits for approval", engine="gpt", wait_sec=30)
    elapsed = time.monotonic() - started
    check("job_submit wait_sec=30 on a GPT job that needs the operator's approval: returns at once (state "
          "pending, expires_at, waited_sec 0)",
          not err and bool(wg) and pay.get("state") == "pending" and pay.get("engine") == "gpt"
          and bool(pay.get("expires_at")) and pay.get("waited_sec") == 0 and elapsed < 3,
          (pay, round(elapsed, 2)))
    if wg:
        tool(g, "job_cancel", {"job_id": wg})

    # --- job_get: detail summary (既定) / full ------------------------------------------------
    summary, _ = tool(s, "job_get", {"job_id": d1})
    explicit, _ = tool(s, "job_get", {"job_id": d1, "detail": "summary"})
    full, _ = tool(s, "job_get", {"job_id": d1, "detail": "full"})
    check("job_get in direct mode defaults to detail 'summary': report, changes + changes_count, diff_available, "
          "skipped_count, hint pointing to detail='full'; no diff / skipped list",
          set(summary) == set(explicit) and summary.get("state") == "succeeded" and "diff" not in summary
          and "skipped" not in summary and summary.get("diff_available") is True
          and summary.get("changes_count") == 1
          and summary.get("changes") == [{"path": "notes.txt", "status": "modified"}]
          and summary.get("skipped_count") == 0 and "detail='full'" in str(summary.get("hint"))
          and isinstance((summary.get("report") or {}).get("result"), str), sorted(summary))
    check("job_get detail='full': whole report, changes, unified diff and the skipped list; no hint",
          "+edited by fake claude" in str(full.get("diff")) and isinstance(full.get("skipped"), list)
          and "diff_available" not in full and "changes_count" not in full and "hint" not in full
          and full.get("changes") == summary.get("changes"), sorted(full))
    check("job_get rejects a bad detail -> INVALID_PARAMS",
          all(invalid_params(lambda d=d: s.call_tool("job_get", {"job_id": d1, "detail": d}))
              for d in ("brief", "FULL", "", 1, None, True)))
    lr, _, _ = send(s, instruction="LONG " + "y" * 6000, mode="research")
    wait_for(s, lr, jobs.TERMINAL)
    brief, _ = tool(s, "job_get", {"job_id": lr})
    whole, _ = tool(s, "job_get", {"job_id": lr, "detail": "full"})
    brief_report, whole_report = brief.get("report") or {}, whole.get("report") or {}
    check(f"a long report: summary cuts it to {jobs.SUMMARY_RESULT_CHARS} characters (result_truncated, hint); "
          "full returns all of it",
          brief.get("state") == "succeeded" and brief_report.get("result_truncated") is True
          and len(str(brief_report.get("result"))) == jobs.SUMMARY_RESULT_CHARS
          and "detail='full'" in str(brief.get("hint")) and whole_report.get("result_truncated") is False
          and len(str(whole_report.get("result"))) > 6000 and "hint" not in whole,
          (brief_report.get("result_truncated"), len(str(whole_report.get("result")))))

    # --- 予約実行: 親が成功したら開始 ------------------------------------------------------------
    p1, _, _ = send(s, instruction="EDIT WAIT:sp1 parent edit")
    wait_for(s, p1, {"running"})
    c1, err1, pay1 = send(s, instruction="EDIT child of p1", continue_from=p1)
    _, busy_err, busy = send(s, instruction="EDIT regular job while p1 runs")
    active = tool(s, "job_list", {"state": "active"})[0]
    item = next((j for j in active.get("jobs") or [] if j.get("job_id") == c1), {})
    check("continue_from a running edit job -> scheduled although the edit slot is taken (a regular edit job is "
          "busy); job_list shows waiting_for, and the slots do not count the scheduled job",
          not err1 and pay1.get("state") == "pending" and pay1.get("scheduled_after") == p1
          and busy_err and busy.get("error") == "busy" and item.get("state") == "pending"
          and item.get("waiting_for") == p1 and item.get("scheduled_after") == p1
          and active.get("slots") == {"edit": "1/1", "research": "0/2", "action": "0/1"},
          (pay1, busy.get("error"), active))
    release("sp1")
    pinfo = wait_for(s, p1, jobs.TERMINAL)
    cinfo = wait_for(s, c1, jobs.TERMINAL)
    p_session = opt(argv_of(pinfo), "--session-id")
    check("the parent succeeded -> the scheduled job started by itself and resumed the parent's session",
          pinfo.get("state") == "succeeded" and cinfo.get("state") == "succeeded"
          and cinfo.get("continuation") == "resume" and cinfo.get("continued_from") == p1
          and p_session is not None and opt(argv_of(cinfo), "--resume") == p_session,
          (pinfo.get("state"), cinfo.get("state"), cinfo.get("reason"), cinfo.get("continuation")))

    # --- 予約実行: 親が取り消されたら parent_failed --------------------------------------------------
    p2, _, _ = send(s, instruction="EDIT WAIT:sp2 parent to cancel")
    wait_for(s, p2, {"running"})
    c2, err2, _ = send(s, instruction="EDIT child of p2", continue_from=p2)
    tool(s, "job_cancel", {"job_id": p2})
    p2info = wait_for(s, p2, jobs.TERMINAL)
    c2info = wait_for(s, c2, jobs.TERMINAL)
    check("the parent was cancelled -> the scheduled job fails with parent_failed (parent_state cancelled) "
          "without running",
          not err2 and p2info.get("state") == "cancelled" and c2info.get("state") == "failed"
          and c2info.get("reason") == "parent_failed" and c2info.get("parent_state") == "cancelled"
          and bool(c2) and not (s.root / c2 / "report").exists(),
          (p2info.get("state"), c2info.get("state"), c2info.get("reason"), c2info.get("parent_state")))

    # --- 予約実行: 上限と予約中の取消 -------------------------------------------------------------
    p3, _, _ = send(s, instruction="WAIT:sp3 research parent", mode="research")
    wait_for(s, p3, {"running"})
    queued: List[str] = []
    for i in range(jobs.MAX_SCHEDULED_JOBS):
        jid, err, _ = send(s, instruction=f"scheduled job {i}", continue_from=p3)
        if not err and jid:
            queued.append(jid)
    _, over_err, over = send(s, instruction="one scheduled job too many", continue_from=p3)
    check(f"at most {jobs.MAX_SCHEDULED_JOBS} scheduled jobs at a time; the next one -> busy (scheduled limit)",
          len(queued) == jobs.MAX_SCHEDULED_JOBS and over_err and over.get("error") == "busy"
          and "scheduled" in str(over.get("message")), (len(queued), over))
    cancels = [tool(s, "job_cancel", {"job_id": j})[0].get("state") for j in queued]
    release("sp3")
    p3info = wait_for(s, p3, jobs.TERMINAL)
    time.sleep(0.5)
    states = [get(s, j).get("state") for j in queued]
    check("job_cancel on scheduled jobs -> cancelled at once; they stay cancelled after the parent succeeds and "
          "never run",
          cancels == ["cancelled"] * len(queued) and states == ["cancelled"] * len(queued) and bool(queued)
          and p3info.get("state") == "succeeded" and not any((s.root / j / "report").exists() for j in queued),
          (cancels, states, p3info.get("state")))

    # --- timeout_min -------------------------------------------------------------------------
    check(f"timeout_min must be an integer 1-{jobs.TIMEOUT_MIN_MAX} (0, 61, -1, '5', 1.5, true, null -> "
          "INVALID_PARAMS)",
          all(invalid_params(lambda t=t: s.call_tool("job_submit", {"instruction": "x", "timeout_min": t}))
              for t in (0, jobs.TIMEOUT_MIN_MAX + 1, -1, "5", 1.5, True, None)))
    t = new_manager("sched-timeout", run_timeout=2)
    ta, _, pa = send(t, instruction="WAIT:never_ta default limit", mode="research")
    tb, _, pb = send(t, instruction="WAIT:never_tb longer limit", mode="research", timeout_min=1)
    tc, errc, _ = send(t, instruction="after the job that times out", continue_from=ta)
    ainfo = wait_for(t, ta, jobs.TERMINAL, 30)
    time.sleep(1.5)  # tb はマネージャ既定の 2 秒を確実に超えている
    binfo = get(t, tb)
    cinfo = wait_for(t, tc, jobs.TERMINAL, 15)
    check("without timeout_min the manager's limit applies (2 s here) -> failed (timeout); job_get timeout_sec 2",
          ainfo.get("state") == "failed" and ainfo.get("reason") == "timeout" and ainfo.get("timeout_sec") == 2
          and "timeout_min" not in pa, (ainfo.get("state"), ainfo.get("reason"), ainfo.get("timeout_sec")))
    check("timeout_min=1 replaces that limit: still running after 2 s; job_submit echoes timeout_min, job_get "
          "shows timeout_sec 60",
          pb.get("timeout_min") == 1 and binfo.get("state") == "running" and binfo.get("timeout_sec") == 60,
          (pb.get("timeout_min"), binfo.get("state"), binfo.get("timeout_sec")))
    check("a job scheduled after a job that timed out -> parent_failed (parent_state failed, parent_reason timeout)",
          not errc and cinfo.get("state") == "failed" and cinfo.get("reason") == "parent_failed"
          and cinfo.get("parent_state") == "failed" and cinfo.get("parent_reason") == "timeout",
          (cinfo.get("state"), cinfo.get("reason"), cinfo.get("parent_state"), cinfo.get("parent_reason")))
    if tb:
        tool(t, "job_cancel", {"job_id": tb})
        wait_for(t, tb, jobs.TERMINAL)

    # --- outputs/ (action の出力先) は編集ジョブのスナップショット・差分に入らない ------------------------------
    out_dir = ws / jobs.OUTPUTS_DIR / "tool"
    out_dir.mkdir(parents=True)
    (out_dir / "old.txt").write_text("old output\n", encoding="utf-8")
    oe, _, _ = send(s, instruction="EDIT WAIT:sout while an action writes outputs")
    deadline = time.time() + 30
    while oe and time.time() < deadline:  # スナップショットを取り終えてから outputs/ を変える
        rec = jobs.read_json(s.root / oe / "job.json")
        if isinstance(rec, dict) and rec.get("base_manifest") is not None:
            break
        time.sleep(0.05)
    (out_dir / "old.txt").write_text("changed by an action\n", encoding="utf-8")
    (out_dir / "new.bin").write_bytes(b"\x00\x01action output")
    release("sout")
    info = wait_for(s, oe, jobs.TERMINAL)
    rec = jobs.read_json(s.root / oe / "job.json") if oe else None
    check("outputs/ is left out of edit jobs: not in the snapshot, changes, diff or skipped list, even when files "
          "there change during the run (only notes.txt is reported)",
          info.get("state") == "succeeded"
          and info.get("changes") == [{"path": "notes.txt", "status": "modified"}]
          and "outputs" not in str(info.get("diff")) and "outputs" not in json.dumps(info.get("skipped"))
          and isinstance(rec, dict) and "outputs" not in json.dumps(rec.get("base_manifest"))
          and not (s.root / oe / "base" / jobs.OUTPUTS_DIR).exists(),
          (info.get("state"), info.get("reason"), info.get("changes"), info.get("skipped")))


def check_labels(tmp: Path, managers: List[jobs.JobManager]) -> None:
    """label (案件名・会話タグ): 入力検査 (日本語可・記号拒否)・保存と表示・continue_from での継承 (予約実行を含む)・
    job_list(label=...)・job_wait(label=...)・busy の active_jobs。ワーカーは FAKE_SESSION_CLAUDE。
    action_run の label と after での継承は actions_selftest.py で確かめる。"""
    fake_claude = tmp / "fake_session_claude.py"
    if not fake_claude.is_file():
        fake_claude.write_text(FAKE_SESSION_CLAUDE, encoding="utf-8")
    claude = session_launcher(fake_claude, jobs.claude_argv)
    ws = tmp / "label-ws"
    ws.mkdir()
    (ws / "notes.txt").write_text("start\n", encoding="utf-8")
    root = workspace.check_root(str(ws))

    def new_manager(name: str, start: bool = True, **kw: Any) -> jobs.JobManager:
        jm = jobs.JobManager(claude, root=tmp / name, poll_interval=0.05, workspace_root=root,
                             models_path=tmp / "models-absent.json", **kw)
        jm.prepare()
        managers.append(jm)  # 最後に shutdown してロックを解放する
        if start:
            jm.start()
        return jm

    def send(jm: jobs.JobManager, **args: Any) -> Tuple[str, bool, Dict[str, Any]]:
        payload, is_error = tool(jm, "job_submit", args)
        return str(payload.get("job_id") or ""), is_error, payload

    def listing(jm: jobs.JobManager, **args: Any) -> Dict[str, Any]:
        return tool(jm, "job_list", args)[0]

    def ids_of(payload: Dict[str, Any]) -> List[str]:
        return [str(j.get("job_id")) for j in payload.get("jobs") or []]

    def release(name: str) -> None:
        """stdin に "WAIT:<name>" を含むワーカーを先へ進める。"""
        (tmp / f"{name}.go").write_text("go", encoding="ascii")

    # --- 入力検査 (ランナーは起動しない): 不正な label はどのツールでも INVALID_PARAMS、ジョブは作らない ----------
    v = new_manager("label-validation", start=False)
    before = jobs.list_job_ids(v.root)
    check("bad labels (blank, 41 characters, leading '-' / '.', symbols, emoji, control / bidi characters, null, "
          "non-strings) -> INVALID_PARAMS for job_submit, job_list and job_wait; no job is created",
          all(invalid_params(lambda b=b: v.call_tool("job_submit", {"instruction": "x", "label": b}))
              and invalid_params(lambda b=b: v.call_tool("job_list", {"label": b}))
              and invalid_params(lambda b=b: v.call_tool("job_wait", {"label": b}))
              for b in BAD_LABELS)
          and jobs.list_job_ids(v.root) == before)
    check("job_wait takes exactly one of job_ids / label: neither, both, or only timeout_sec -> INVALID_PARAMS "
          "(MCP and Python API)",
          invalid_params(lambda: v.call_tool("job_wait", {}))
          and invalid_params(lambda: v.call_tool("job_wait", {"timeout_sec": 5}))
          and invalid_params(lambda: v.call_tool("job_wait", {"job_ids": ["0" * 32], "label": "案件"}))
          and invalid_params(lambda: v.call_tool("job_wait", {"job_ids": None, "label": "案件"}))
          and invalid_params(lambda: v.wait(None, 5))
          and invalid_params(lambda: v.wait(["0" * 32], 5, label="案件")))

    # --- 保存と表示: 前後の空白を除いて保存、job_submit / job.json / job_get / job_list に出す (未設定は null) ------
    j1, err1, pay1 = send(v, instruction="x", label="  会話 2026-12_v1.2  ")
    j2, err2, pay2 = send(v, instruction="x", mode="research")
    j3, err3, pay3 = send(v, instruction="x", mode="research", label="あ" * 40)
    rec1 = (jobs.read_json(v.root / j1 / "job.json") or {}) if j1 else {}
    rec2 = (jobs.read_json(v.root / j2 / "job.json") or {}) if j2 else {}
    info1, info2 = get(v, j1), get(v, j2)
    listed = {j.get("job_id"): j for j in listing(v).get("jobs") or []}
    check("a Japanese label with spaces / '-' / '_' / '.' is stored without the surrounding spaces: job_submit "
          "echoes it, job.json / job_get / job_list show it; a 40-character label is accepted; without a label "
          "every view shows label null",
          not (err1 or err2 or err3) and pay1.get("label") == "会話 2026-12_v1.2"
          and rec1.get("label") == "会話 2026-12_v1.2" and info1.get("label") == "会話 2026-12_v1.2"
          and (listed.get(j1) or {}).get("label") == "会話 2026-12_v1.2" and pay3.get("label") == "あ" * 40
          and "label" in pay2 and pay2.get("label") is None and "label" in rec2 and rec2.get("label") is None
          and "label" in info2 and info2.get("label") is None
          and "label" in (listed.get(j2) or {}) and (listed.get(j2) or {}).get("label") is None,
          (pay1, pay2, pay3.get("label"), rec1.get("label"), info1.get("label")))

    # --- busy の active_jobs に label (未設定は null) ------------------------------------------------
    _, busy_err, busy = send(v, instruction="x", label="other")
    active = {j.get("job_id"): j.get("label") for j in busy.get("active_jobs") or []}
    check("busy (a second edit job): active_jobs lists every active job with its label (null when unset); the "
          "refused job is not created",
          busy_err and busy.get("error") == "busy" and busy.get("active_job_id") == j1
          and active == {j1: "会話 2026-12_v1.2", j2: None, j3: "あ" * 40}
          and all("label" in j for j in busy.get("active_jobs") or [])
          and len(jobs.list_job_ids(v.root)) == len(before) + 3, busy)

    # --- continue_from での継承: 省略なら前ジョブの label、指定があればそちら (予約実行でも同じ) ------------------
    s1, err_s, pay_s = send(v, instruction="scheduled child", continue_from=j1)
    s2, err_o, pay_o = send(v, instruction="scheduled child", continue_from=j1, label="別案件")
    check("continue_from a job that has not finished (scheduled): the label is inherited when omitted, an explicit "
          "label wins (job_submit and job_get)",
          not err_s and pay_s.get("scheduled_after") == j1 and pay_s.get("label") == "会話 2026-12_v1.2"
          and get(v, s1).get("label") == "会話 2026-12_v1.2"
          and not err_o and pay_o.get("label") == "別案件" and get(v, s2).get("label") == "別案件",
          (pay_s, pay_o))
    for jid in (s1, s2, j1, j2, j3):
        if jid:
            tool(v, "job_cancel", {"job_id": jid})

    # --- 実行するマネージャー: 終了済みジョブからの継承と job_list(label=...) ---------------------------------
    m = new_manager("labels")
    p, _, ppay = send(m, instruction="EDIT label parent", label="Proj-Α")  # ギリシャ文字の大文字アルファ
    wait_for(m, p, jobs.TERMINAL)
    time.sleep(0.05)  # 作成時刻の順序を確実にする
    c1, err_c1, cpay1 = send(m, instruction="EDIT inherits", continue_from=p)
    c1info = wait_for(m, c1, jobs.TERMINAL)
    time.sleep(0.05)
    c2, err_c2, cpay2 = send(m, instruction="EDIT overrides", continue_from=p, label="別案件")
    c2info = wait_for(m, c2, jobs.TERMINAL)
    time.sleep(0.05)
    n, _, _ = send(m, instruction="no label", mode="research")
    wait_for(m, n, jobs.TERMINAL)
    check("continue_from a finished job: the label is inherited when omitted (resume), an explicit label wins",
          ppay.get("label") == "Proj-Α" and not err_c1 and cpay1.get("label") == "Proj-Α"
          and cpay1.get("continuation") == "resume" and c1info.get("state") == "succeeded"
          and c1info.get("label") == "Proj-Α" and not err_c2 and cpay2.get("label") == "別案件"
          and c2info.get("label") == "別案件", (ppay, cpay1, cpay2, c1info.get("state")))
    whole = listing(m)
    by_label = listing(m, label="proj-α")       # casefold で一致 (Α -> α)
    spaced = listing(m, label="  PROJ-Α  ")
    limited = listing(m, label="Proj-Α", limit=1)
    other = listing(m, label="別案件")
    none = listing(m, label="no-such-label")
    active_only = listing(m, state="active", label="Proj-Α")
    check("job_list(label=...): only jobs with that label (case-insensitive via casefold, surrounding spaces "
          "ignored), newest first, total = matches; limit applies after the filter; slots unchanged",
          ids_of(whole) == [n, c2, c1, p] and whole.get("total") == 4
          and ids_of(by_label) == [c1, p] and by_label.get("total") == 2
          and ids_of(spaced) == [c1, p] and ids_of(limited) == [c1] and limited.get("total") == 2
          and ids_of(other) == [c2] and other.get("total") == 1
          and ids_of(none) == [] and none.get("total") == 0
          and ids_of(active_only) == [] and active_only.get("total") == 0
          and by_label.get("slots") == none.get("slots") == whole.get("slots")
          == {"edit": "0/1", "research": "0/2", "action": "0/1"},
          (whole, by_label, limited, other, none))

    # --- job_wait(label=...): 該当なしは即座に done ----------------------------------------------------
    started = time.monotonic()
    payload, is_error = tool(m, "job_wait", {"label": "Proj-Α", "timeout_sec": 30})
    elapsed = time.monotonic() - started
    check("job_wait(label=...) with no unfinished job of that label (all finished) -> at once "
          "{done: true, waited_sec: 0, jobs: []}",
          not is_error and payload == {"done": True, "waited_sec": 0, "jobs": []} and elapsed < 2,
          (payload, round(elapsed, 2)))

    # --- job_wait(label=...): その時点で未終了の該当ジョブ (予約中を含む、古い順) を待つ ---------------------
    r1, _, _ = send(m, instruction="WAIT:lb_r1 first research", mode="research", label="Straße")
    wait_for(m, r1, {"running"})
    time.sleep(0.05)
    r2, _, _ = send(m, instruction="WAIT:lb_r2 second research", mode="research", label="STRASSE")
    wait_for(m, r2, {"running"})
    time.sleep(0.05)
    e3, _, _ = send(m, instruction="EDIT WAIT:lb_e3 other label", label="other")
    wait_for(m, e3, {"running"})
    time.sleep(0.05)
    sc, err_sc, scpay = send(m, instruction="after the first research", continue_from=r1)
    _, busy_err, busy = send(m, instruction="EDIT while e3 runs", label="Straße")
    active = {j.get("job_id"): j.get("label") for j in busy.get("active_jobs") or []}
    check("busy while jobs run: active_jobs shows the labels of the running and scheduled jobs (the scheduled "
          "job inherited its label from continue_from)",
          not err_sc and scpay.get("label") == "Straße" and scpay.get("scheduled_after") == r1
          and busy_err and busy.get("error") == "busy" and busy.get("active_job_id") == e3
          and active == {r1: "Straße", r2: "STRASSE", e3: "other", sc: "Straße"}, (scpay, busy))
    started = time.monotonic()
    payload, is_error = tool(m, "job_wait", {"label": "strasse", "timeout_sec": 1})
    elapsed = time.monotonic() - started
    check("job_wait(label='strasse', timeout_sec=1): waits for the unfinished jobs labelled 'Straße' / 'STRASSE' "
          "(casefold), oldest first, including the scheduled one and not the job of another label; done=false "
          "after about 1 s",
          not is_error and payload.get("done") is False and ids_of(payload) == [r1, r2, sc]
          and [j.get("label") for j in payload.get("jobs") or []] == ["Straße", "STRASSE", "Straße"]
          and 0.9 <= elapsed < 5 and "job_wait again" in str(payload.get("message")),
          (payload, round(elapsed, 2)))
    timer = threading.Timer(1.0, lambda: (release("lb_r1"), release("lb_r2")))
    timer.start()
    started = time.monotonic()
    payload, is_error = tool(m, "job_wait", {"label": "STRASSE", "timeout_sec": 30})
    elapsed = time.monotonic() - started
    timer.join()
    check("job_wait(label=...) returns when all of them have finished (the scheduled child ran after its parent); "
          "the job of another label is still running",
          not is_error and payload.get("done") is True and ids_of(payload) == [r1, r2, sc]
          and [j.get("state") for j in payload.get("jobs") or []] == ["succeeded"] * 3
          and 0.5 <= elapsed < 25 and "message" not in payload and get(m, e3).get("state") == "running",
          (payload, round(elapsed, 2)))
    release("lb_e3")
    wait_for(m, e3, jobs.TERMINAL)

    # --- job_wait(label=...) は最大 WAIT_LABEL_MAX_JOBS 件 (古い順)。超えた分は message で知らせる -------------
    many = new_manager("label-many", start=False, max_research_jobs=jobs.WAIT_LABEL_MAX_JOBS + 2)
    queued = [send(many, instruction=f"research {i}", mode="research", label="many")[0]
              for i in range(jobs.WAIT_LABEL_MAX_JOBS + 1)]
    payload, is_error = tool(many, "job_wait", {"label": "MANY", "timeout_sec": 0})
    check(f"job_wait(label=...) waits for at most {jobs.WAIT_LABEL_MAX_JOBS} unfinished jobs (the oldest); the "
          "message says how many were left out",
          not is_error and all(queued) and payload.get("done") is False
          and ids_of(payload) == queued[:jobs.WAIT_LABEL_MAX_JOBS] and payload.get("waited_sec") == 0
          and "1 more unfinished job" in str(payload.get("message")), payload)
    for jid in queued:
        if jid:
            tool(many, "job_cancel", {"job_id": jid})


def check_direct_post_checks(tmp: Path, managers: List[jobs.JobManager]) -> None:
    """直接編集モードの編集ジョブの事後チェック: 除外名 (.git・.env*・.claude・node_modules 等) の追加・変更・削除は
    excluded_paths_modified、実行中に増えたリンク・ジャンクションは unsafe_work_tree で失敗にする。
    どちらも差分は作り、除外名の中身や指紋は job_get / job.json に出さない。"""
    fake = tmp / "fake_tamper.py"
    fake.write_text(FAKE_TAMPER_CLI, encoding="utf-8")
    launcher = jobs.SubprocessLauncher([sys.executable, "-I", str(fake)], jobs.build_child_env(os.environ))
    ws = tmp / "tamper-ws"
    (ws / ".git" / "hooks").mkdir(parents=True)
    (ws / ".git" / "hooks" / "pre-commit").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (ws / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (ws / ".env").write_text("SECRET-ENV-MARKER=1\n", encoding="utf-8")
    (ws / "node_modules" / "pkg").mkdir(parents=True)
    (ws / "node_modules" / "pkg" / "index.js").write_text("module.exports = 1;\n", encoding="utf-8")
    (ws / "outputs" / "tool").mkdir(parents=True)
    (ws / "outputs" / "tool" / ".env").write_text("IN-OUTPUTS=1\n", encoding="utf-8")
    (ws / "notes.txt").write_text("start\n", encoding="utf-8")
    outside = tmp / "tamper-outside"
    outside.mkdir()
    (outside / "target.txt").write_text("outside\n", encoding="utf-8")
    root = workspace.check_root(str(ws))
    markers = ("SECRET-ENV-MARKER", "TAMPERED-HOOK-MARKER", "TAMPERED-ENV-MARKER", "TAMPERED-CLAUDE-MARKER",
               "TAMPERED-MODULE-MARKER")
    try:
        import _winapi
        create_junction = getattr(_winapi, "CreateJunction", None)
    except ImportError:
        create_junction = None

    # --- fingerprint_excluded (単体) ----------------------------------------------------------
    fp = workspace.fingerprint_excluded(root, exclude_top={"outputs"})
    whole = workspace.fingerprint_excluded(root)
    check("fingerprint_excluded: one SHA-256 per excluded entry (.env, .git, node_modules), no contents; outputs/ "
          "is left out only when given in exclude_top",
          sorted(fp) == [".env", ".git", "node_modules"]
          and all(len(v) == 64 and set(v) <= set("0123456789abcdef") for v in fp.values())
          and not any(m in json.dumps(fp) for m in markers)
          and "outputs/tool/.env" in whole and "outputs/tool/.env" not in fp, (fp, sorted(whole)))
    (ws / "notes.txt").write_text("start\n\n", encoding="utf-8")
    head = ws / ".git" / "HEAD"
    old_mtime = head.stat().st_mtime_ns
    head.write_text("ref: refs/heads/main\n", encoding="utf-8")  # 同じ内容・同じサイズで書き直す
    os.utime(head, ns=(old_mtime, old_mtime + 2_000_000_000))  # 時計の粒度に左右されないよう更新時刻を進める
    (ws / "notes.txt").write_text("start\n", encoding="utf-8")
    same = workspace.fingerprint_excluded(root, exclude_top={"outputs"})
    check("fingerprint_excluded ignores files outside excluded names, but sees .git/HEAD rewritten with the same "
          "size (newer mtime)",
          sorted(same) == sorted(fp) and same.get(".env") == fp.get(".env")
          and same.get("node_modules") == fp.get("node_modules") and same.get(".git") != fp.get(".git"), (fp, same))
    if create_junction is not None:
        create_junction(str(outside), str(ws / ".git" / "linked"))
        linked = workspace.fingerprint_excluded(root, exclude_top={"outputs"})
        (outside / "target.txt").write_text("outside changed, longer\n", encoding="utf-8")
        check("fingerprint_excluded does not follow a junction inside .git (changing its target changes nothing)",
              workspace.fingerprint_excluded(root, exclude_top={"outputs"}) == linked)

    jm = jobs.JobManager(launcher, root=tmp / "tamper-jobs", poll_interval=0.05, workspace_root=root,
                         models_path=tmp / "models-absent.json")
    jm.prepare()
    managers.append(jm)  # 最後に shutdown してロックを解放する
    jm.start()

    def run(text: str) -> Tuple[str, Dict[str, Any]]:
        jid, _, _ = submit(jm, text)
        return jid, wait_for(jm, jid, jobs.TERMINAL)

    def no_secrets(jid: str, info: Dict[str, Any]) -> bool:
        raw = (jm.root / jid / "job.json").read_text(encoding="utf-8") if jid else ""
        dumped = json.dumps(info, ensure_ascii=False)
        return bool(raw) and not any(m in dumped or m in raw for m in markers) and "fingerprint" not in raw

    # --- 正常系: 除外名に触れない (outputs/ への書き込みも対象外) -------------------------------------
    jid, info = run("EDIT OUTPUTS")
    check("edit job that leaves the excluded names alone (and writes into outputs/) -> succeeded",
          info.get("state") == "succeeded" and info.get("changes") == [{"path": "notes.txt", "status": "modified"}],
          (info.get("state"), info.get("reason"), info.get("changes")))

    # --- 除外名の追加・変更・削除 -> excluded_paths_modified ----------------------------------------
    for keyword, label in [("HOOK", ".git/hooks/pre-commit rewritten"),
                           ("NEWENV", "a new sub/.env.local"),
                           ("CLAUDEDIR", "a new .claude/settings.json"),
                           ("NODEMOD", "a file in node_modules changed"),
                           ("DELENV", ".env deleted")]:
        jid, info = run("EDIT " + keyword)
        check(f"edit job with {label} -> failed (excluded_paths_modified); the diff of notes.txt is still "
              "reported; no excluded contents in job_get / job.json",
              info.get("state") == "failed" and info.get("reason") == "excluded_paths_modified"
              and {"path": "notes.txt", "status": "modified"} in (info.get("changes") or [])
              and "+edited by the tamper worker" in str(info.get("diff")) and no_secrets(jid, info),
              (info.get("state"), info.get("reason"), info.get("changes")))

    # --- リンク・ジャンクションの増加 -> unsafe_work_tree ---------------------------------------------
    if create_junction is None:
        print("[SKIP] junction checks for direct edit jobs (_winapi.CreateJunction is not available)")
    else:
        jid, info = run("EDIT JUNCTION")
        check("edit job that creates a junction to a folder outside the workspace -> failed (unsafe_work_tree); "
              "the junction is listed in skipped (not followed), the diff is still reported",
              info.get("state") == "failed" and info.get("reason") == "unsafe_work_tree"
              and {"path": "escape", "reason": "link"} in (info.get("skipped") or [])
              and info.get("changes") == [{"path": "notes.txt", "status": "modified"}],
              (info.get("state"), info.get("reason"), info.get("skipped")))
        jid, info = run("EDIT")
        check("the next edit job with that junction already there before the run -> succeeded (only new links fail)",
              info.get("state") == "succeeded" and info.get("changes") == [{"path": "notes.txt", "status": "modified"}],
              (info.get("state"), info.get("reason")))

    # --- 指紋の件数上限: 確かめられないので開始しない ------------------------------------------------
    before = (ws / "notes.txt").read_bytes()
    saved = workspace.FINGERPRINT_MAX_ENTRIES
    workspace.FINGERPRINT_MAX_ENTRIES = 3
    try:
        jid, info = run("EDIT")
    finally:
        workspace.FINGERPRINT_MAX_ENTRIES = saved
    check("more entries (excluded folders included) than the fingerprint limit -> failed (workspace_too_large), "
          "the worker is not started",
          info.get("state") == "failed" and info.get("reason") == "workspace_too_large"
          and (ws / "notes.txt").read_bytes() == before and not (jm.root / jid / "report").exists(),
          (info.get("state"), info.get("reason")))


def check_revert(tmp: Path, managers: List[jobs.JobManager]) -> None:
    """job_revert (直接編集モード): 実行後ハッシュ (post_hashes) の記録・dry_run・復元と追加ファイルの削除・後続ジョブの
    上書きによる conflict・手で戻したファイル (unchanged)・二重 revert の拒否・編集ジョブ実行中の busy・revert 中の
    提出の拒否・partial からの再実行・対象外のジョブ。ワーカーは指示文の WRITE / DELETE / WAIT 行に従う偽 CLI
    (FAKE_REVERT_CLI)。"""
    fake = tmp / "fake_revert.py"
    fake.write_text(FAKE_REVERT_CLI, encoding="utf-8")
    launcher = jobs.SubprocessLauncher([sys.executable, "-I", str(fake)], jobs.build_child_env(os.environ))
    ws = tmp / "revert-ws"
    (ws / "sub").mkdir(parents=True)
    files = {"keep.txt": "keep\n", "mod.txt": "original\n", "gone.txt": "to be deleted\n", "sub/deep.txt": "deep\n"}
    for rel, text in files.items():
        (ws / rel).write_bytes(text.encode("utf-8"))
    (ws / ".env").write_bytes(b"SECRET=1\n")
    root = workspace.check_root(str(ws))
    jm = jobs.JobManager(launcher, root=tmp / "revert-jobs", poll_interval=0.05, workspace_root=root,
                         models_path=tmp / "models-absent.json")
    jm.prepare()
    managers.append(jm)  # 最後に shutdown してロックを解放する
    jm.start()

    def read(rel: str) -> Optional[str]:
        path = ws / rel
        return path.read_bytes().decode("utf-8") if path.exists() else None

    def sha(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def run(*lines: str) -> Tuple[str, Dict[str, Any]]:
        jid, _, _ = submit(jm, "\n".join(lines))
        return jid, wait_for(jm, jid, jobs.TERMINAL)

    def revert(job_id: str, **args: Any) -> Tuple[Dict[str, Any], bool]:
        return tool(jm, "job_revert", {"job_id": job_id, **args})

    def record(job_id: str) -> Dict[str, Any]:
        return jobs.read_json(jm.root / job_id / "job.json") or {}

    # --- 入力検査 -----------------------------------------------------------------------------
    bad: List[Any] = [{}, {"job_id": "0" * 31}, {"job_id": "..\\x"}, {"job_id": "A" * 32}, {"job_id": 5},
                      {"job_id": "0" * 32, "dry_run": "true"}, {"job_id": "0" * 32, "dry_run": 1},
                      {"job_id": "0" * 32, "dry_run": None}, {"job_id": "0" * 32, "force": True}, "not-an-object"]
    payload, is_error = revert("0" * 32)
    check("job_revert rejects a missing / malformed job_id, a non-boolean dry_run and extra args (no force option) "
          "-> INVALID_PARAMS; an unknown job -> not_found",
          all(invalid_params(lambda a=a: jm.call_tool("job_revert", a)) for a in bad)
          and is_error and payload.get("error") == "not_found", payload)

    # --- ジョブ A: 変更・追加 (フォルダごと)・削除。post_hashes の記録 -----------------------------------
    ja, info = run("WRITE mod.txt=changed by A", "WRITE sub/new.txt=added by A", "WRITE newdir/x.txt=added by A",
                   "DELETE gone.txt")
    rec_a = record(ja)
    check("edit job A succeeded; job.json records post_hashes (after-run SHA-256, deleted -> null) for every changed "
          "path; job_get does not show them",
          info.get("state") == "succeeded"
          and rec_a.get("post_hashes") == {"mod.txt": sha("changed by A\n"), "sub/new.txt": sha("added by A\n"),
                                           "newdir/x.txt": sha("added by A\n"), "gone.txt": None}
          and "post_hashes" not in info and "reverted_at" not in rec_a,
          (info.get("state"), info.get("reason"), rec_a.get("post_hashes")))

    payload, is_error = revert(ja, dry_run=True)
    check("dry_run on A: would_restore [gone.txt, mod.txt], would_delete [newdir/x.txt, sub/new.txt], no conflicts; "
          "nothing is written (files and job.json unchanged)",
          not is_error and payload.get("dry_run") is True and payload.get("revertable") is True
          and payload.get("would_restore") == ["gone.txt", "mod.txt"]
          and payload.get("would_delete") == ["newdir/x.txt", "sub/new.txt"]
          and payload.get("conflicts") == [] and payload.get("unchanged") == []
          and read("mod.txt") == "changed by A\n" and read("gone.txt") is None
          and read("sub/new.txt") == "added by A\n" and "reverted_at" not in record(ja), payload)

    # --- ジョブ B が同じファイルを上書き -> A の revert は conflict ----------------------------------------
    jb, info = run("WRITE mod.txt=changed by B")
    payload, is_error = revert(ja)
    later = payload.get("later_jobs") or []
    check("revert A after a later job B changed mod.txt -> conflict (mod.txt: changed_after_job) naming B as the "
          "later job to revert first (newest first); nothing is written",
          info.get("state") == "succeeded" and is_error and payload.get("error") == "conflict"
          and payload.get("conflicts") == [{"path": "mod.txt", "reason": "changed_after_job"}]
          and [j.get("job_id") for j in later] == [jb] and later[0].get("paths") == ["mod.txt"]
          and "newest first" in str(payload.get("message")) and jb in str(payload.get("message"))
          and read("mod.txt") == "changed by B\n" and read("sub/new.txt") == "added by A\n"
          and read("newdir/x.txt") == "added by A\n" and read("gone.txt") is None
          and "reverted_at" not in record(ja), payload)
    payload, is_error = revert(ja, dry_run=True)
    check("dry_run on A now reports the conflict as well (revertable false, later_jobs [B]) and writes nothing",
          not is_error and payload.get("revertable") is False
          and payload.get("conflicts") == [{"path": "mod.txt", "reason": "changed_after_job"}]
          and [j.get("job_id") for j in payload.get("later_jobs") or []] == [jb]
          and payload.get("would_delete") == ["newdir/x.txt", "sub/new.txt"] and read("mod.txt") == "changed by B\n",
          payload)

    # --- 編集ジョブの実行中は busy ------------------------------------------------------------------
    jc, _, _ = submit(jm, "WAIT revert_c")
    wait_for(jm, jc, {"running"})
    payload, is_error = revert(jb)
    dry, dry_error = revert(jb, dry_run=True)
    own, _ = revert(jc)
    check("job_revert (and its dry_run) while an edit job is running -> busy (active_job_id = that job), nothing "
          "written; the running job itself -> not_revertable (not_finished)",
          is_error and payload.get("error") == "busy" and payload.get("active_job_id") == jc
          and dry_error and dry.get("error") == "busy" and read("mod.txt") == "changed by B\n"
          and own.get("error") == "not_revertable" and own.get("reason") == "not_finished", (payload, dry, own))
    (tmp / "revert_c.go").write_text("go", encoding="ascii")
    wait_for(jm, jc, jobs.TERMINAL)

    # --- revert の実行中は編集の提出と別の revert を断る (調査は受け付ける) --------------------------------
    with jm._lock:
        jm._reverting, jm._revert_job = True, jb
    try:
        edit_payload, edit_error = tool(jm, "job_submit", {"instruction": "WRITE never.txt=x"})
        other_payload, other_error = revert(ja)
        research_payload, research_error = tool(jm, "job_submit", {"instruction": "look around", "mode": "research"})
    finally:
        with jm._lock:
            jm._reverting, jm._revert_job = False, None
    jr = str(research_payload.get("job_id") or "")
    check("while a revert runs: job_submit (edit) -> busy mentioning job_revert, another job_revert -> busy; a "
          "research job is still accepted",
          edit_error and edit_payload.get("error") == "busy" and "job_revert" in str(edit_payload.get("message"))
          and other_error and other_payload.get("error") == "busy" and not research_error and len(jr) == 32
          and read("never.txt") is None, (edit_payload, other_payload, research_payload))
    wait_for(jm, jr, jobs.TERMINAL)

    # --- 新しい順に戻す: B -> A ----------------------------------------------------------------
    payload, is_error = revert(jb)
    check("revert B (the newest) -> reverted: mod.txt back to A's version (restored [mod.txt]); reverted_at recorded",
          not is_error and payload.get("reverted") is True and payload.get("restored") == ["mod.txt"]
          and payload.get("deleted") == [] and payload.get("unchanged") == [] and read("mod.txt") == "changed by A\n"
          and isinstance(record(jb).get("reverted_at"), (int, float)), payload)
    payload, is_error = revert(jb)
    check("reverting B again -> not_revertable (already_reverted); nothing written",
          is_error and payload.get("error") == "not_revertable" and payload.get("reason") == "already_reverted"
          and read("mod.txt") == "changed by A\n", payload)
    payload, is_error = revert(ja)
    leftovers = [p.name for p in ws.rglob("*.revert.tmp")]
    check("revert A -> reverted: mod.txt / gone.txt restored from the snapshot, the added sub/new.txt and "
          "newdir/x.txt deleted; other files and the excluded .env untouched; no temporary files left",
          not is_error and payload.get("reverted") is True
          and payload.get("restored") == ["gone.txt", "mod.txt"]
          and payload.get("deleted") == ["newdir/x.txt", "sub/new.txt"] and payload.get("unchanged") == []
          and all(read(rel) == text for rel, text in files.items())
          and read("sub/new.txt") is None and read("newdir/x.txt") is None
          and (ws / ".env").read_bytes() == b"SECRET=1\n" and not leftovers, (payload, leftovers))
    info = get(jm, ja)
    listed = [j for j in (tool(jm, "job_list", {})[0].get("jobs") or []) if j.get("job_id") == ja]
    payload, is_error = revert(ja, dry_run=True)
    check("after the revert: job_get / job_list show reverted_at (job_get with a note); job_revert on A again (even "
          "dry_run) -> already_reverted",
          isinstance(info.get("reverted_at"), str) and "reverted with job_revert" in str(info.get("note"))
          and bool(listed) and listed[0].get("reverted_at") == info.get("reverted_at")
          and is_error and payload.get("reason") == "already_reverted",
          (info.get("reverted_at"), info.get("note"), listed, payload))

    # --- 手で元に戻したファイルは unchanged ------------------------------------------------------
    jd, info = run("WRITE keep.txt=changed by D", "WRITE d.txt=added by D")
    (ws / "keep.txt").write_bytes(b"keep\n")
    (ws / "d.txt").unlink()
    payload, is_error = revert(jd)
    check("files put back by hand count as unchanged (current == snapshot, an added file already gone too) -> "
          "reverted with nothing to write",
          info.get("state") == "succeeded" and not is_error and payload.get("reverted") is True
          and payload.get("unchanged") == ["d.txt", "keep.txt"] and payload.get("restored") == []
          and payload.get("deleted") == [] and read("keep.txt") == "keep\n", payload)

    # --- 手で変えたファイル (後続ジョブなし) は conflict ----------------------------------------------
    je, info = run("WRITE e.txt=added by E")
    (ws / "e.txt").write_bytes(b"edited by hand\n")
    payload, is_error = revert(je)
    check("a file changed by hand after the job -> conflict without later_jobs (the message says to put it back by "
          "hand; no force option); nothing written",
          is_error and payload.get("error") == "conflict" and "later_jobs" not in payload
          and payload.get("conflicts") == [{"path": "e.txt", "reason": "changed_after_job"}]
          and "by hand" in str(payload.get("message")) and read("e.txt") == "edited by hand\n", payload)

    # --- 取り消したジョブも戻せる ---------------------------------------------------------------
    jg, _, _ = submit(jm, "WRITE g.txt=added by G\nWAIT revert_g")
    deadline = time.time() + 30
    while read("g.txt") is None and time.time() < deadline:
        time.sleep(0.05)
    tool(jm, "job_cancel", {"job_id": jg})
    info = wait_for(jm, jg, jobs.TERMINAL)
    payload, is_error = revert(jg)
    check("a cancelled edit job keeps its changes but can be reverted (the file it added is deleted)",
          info.get("state") == "cancelled" and not is_error and payload.get("deleted") == ["g.txt"]
          and read("g.txt") is None, (info.get("state"), payload))

    # --- 途中で失敗 -> partial (reverted_at なし)、再実行で残りだけ進む ---------------------------------
    jh, info = run("WRITE h.txt=added by H", "WRITE keep.txt=changed by H", "WRITE mod.txt=changed by H")
    real_restore = jobs._revert_restore

    def flaky_restore(root_: Path, base_dir: Path, parts: Any, expected: Any, base_sha: str) -> Optional[str]:
        if list(parts) == ["mod.txt"]:
            return "write_failed"
        return real_restore(root_, base_dir, parts, expected, base_sha)

    jobs._revert_restore = flaky_restore
    try:
        partial, partial_error = revert(jh)
    finally:
        jobs._revert_restore = real_restore
    state_after_partial = (read("h.txt"), read("keep.txt"), read("mod.txt"), "reverted_at" in record(jh))
    payload, is_error = revert(jh)
    check("a failure part way -> partial (failed_path mod.txt; h.txt deleted and keep.txt restored before it; no "
          "reverted_at); calling job_revert again finishes only the rest (restored [mod.txt], the others unchanged)",
          info.get("state") == "succeeded" and partial_error and partial.get("error") == "partial"
          and partial.get("failed_path") == "mod.txt" and partial.get("failed_reason") == "write_failed"
          and partial.get("deleted") == ["h.txt"] and partial.get("restored") == ["keep.txt"]
          and partial.get("remaining") == 1
          and state_after_partial == (None, "keep\n", "changed by H\n", False)
          and not is_error and payload.get("restored") == ["mod.txt"] and payload.get("deleted") == []
          and payload.get("unchanged") == ["h.txt", "keep.txt"] and read("mod.txt") == "original\n",
          (partial, state_after_partial, payload))

    # --- 対象外: 調査ジョブ・post_hashes の無いジョブ・base が改ざんされたジョブ ------------------------------
    payload, _ = revert(jr)
    check("a research job -> not_revertable (not_an_edit_job)",
          payload.get("error") == "not_revertable" and payload.get("reason") == "not_an_edit_job", payload)
    rec_e = record(je)
    rec_e.pop("post_hashes", None)
    jobs.write_json_atomic(jm.root / je / "job.json", rec_e)
    payload, _ = revert(je)
    check("an edit job without post_hashes (e.g. from before job_revert) -> not_revertable (no_post_hashes)",
          payload.get("error") == "not_revertable" and payload.get("reason") == "no_post_hashes", payload)
    jf, info = run("WRITE f.txt=added by F")
    (jm.root / jf / "base" / "keep.txt").write_bytes(b"tampered snapshot\n")
    payload, _ = revert(jf)
    check("a job whose snapshot (base) was modified -> not_revertable (base_modified); nothing written",
          info.get("state") == "succeeded" and payload.get("error") == "not_revertable"
          and payload.get("reason") == "base_modified" and read("f.txt") == "added by F\n", payload)


# ---------------------------------------------------------------------------
# 通知 (JobManager(notifier=...)・make_toast_notifier・notify.ps1・MCP_NOTIFY_ENABLED)
# ---------------------------------------------------------------------------

class NotifyRecorder:
    """偽の notifier。受け取った (title, body) を順に記録する。fail に回数を入れると、その回数だけ例外を送出する。"""

    def __init__(self, fail: int = 0) -> None:
        self.items: List[Tuple[str, str]] = []
        self.fail = fail
        self.cond = threading.Condition()

    def __call__(self, title: str, body: str) -> None:
        with self.cond:
            if self.fail > 0:
                self.fail -= 1
                raise RuntimeError("simulated notifier failure")
            self.items.append((title, body))
            self.cond.notify_all()

    def wait_count(self, count: int, timeout: float = 20.0) -> List[Tuple[str, str]]:
        """count 件届くまで (最大 timeout 秒) 待ち、その時点の記録の写しを返す。"""
        deadline = time.monotonic() + timeout
        with self.cond:
            while len(self.items) < count:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.cond.wait(remaining)
            return list(self.items)


def stretch_running(jm: jobs.JobManager, job_id: str, seconds: float) -> bool:
    """実行中のジョブの started_at を seconds 秒前へずらす (長時間かかったジョブを実際に待たずに作る)。"""
    with jm._lock:
        live = jm._active.get(job_id)
        started = live.get("started_at") if live is not None else None
        if live is None or live.get("state") != "running" or not isinstance(started, (int, float)):
            return False
        live["started_at"] = started - seconds
        return True


def check_notifications(tmp: Path, managers: List[jobs.JobManager]) -> None:
    """通知: 承認待ちはすぐ、notify_min_sec 以上かかった succeeded / failed / expired は終了時に通知し、短いジョブ・
    クライアントの取消・gateway_shutdown は通知しない。通知には指示文・レポート・パスを入れない。notifier の例外・
    キューの溢れでジョブ処理を止めない。make_toast_notifier の argv / stdin / env、notify.ps1、MCP_NOTIFY_ENABLED の
    設定も確かめる (実際の PowerShell・トーストは使わない)。"""
    import public_server as ps
    from public_setup import make_scrypt_hash

    # --- notify.ps1 (ASCII のみ。WinRT のトーストに XmlDocument のテキストノードで入れる) -------------------------
    script = jobs.BASE_DIR / jobs.NOTIFY_SCRIPT
    data = script.read_bytes() if script.is_file() else b""
    check("notify.ps1 exists, is ASCII only, reads the JSON on stdin and shows a toast through "
          "ToastNotificationManager with Windows.Data.Xml.Dom.XmlDocument text nodes under PowerShell's own "
          "AppUserModelID (Windows PowerShell 5.1 only)",
          bool(data) and all(b < 0x80 for b in data)
          and all(part in data for part in (
              b"[Console]::In.ReadToEnd()", b"ConvertFrom-Json", b"Windows.UI.Notifications.ToastNotificationManager",
              b"Windows.Data.Xml.Dom.XmlDocument", b"CreateTextNode",
              b"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe",
              b"PSEdition -ne 'Desktop'")), len(data))

    # --- make_toast_notifier: subprocess.run だけ差し替える (PowerShell は起動しない) ------------------------------
    calls: List[Tuple[List[str], Dict[str, Any]]] = []
    outcome: Dict[str, Any] = {}

    def fake_run(argv: Any, **kwargs: Any) -> Any:
        calls.append(([str(a) for a in argv], dict(kwargs)))
        if isinstance(outcome.get("error"), BaseException):
            raise outcome["error"]
        return subprocess.CompletedProcess(argv, outcome.get("code", 0), b"", outcome.get("stderr", b""))

    stub = types.SimpleNamespace(run=fake_run, DEVNULL=subprocess.DEVNULL, PIPE=subprocess.PIPE,
                                 TimeoutExpired=subprocess.TimeoutExpired)
    toast = jobs.make_toast_notifier()

    def toast_call(code: int = 0, error: Optional[BaseException] = None,
                   stderr: bytes = b"") -> Optional[BaseException]:
        outcome.clear()
        outcome.update(code=code, error=error, stderr=stderr)
        real = jobs.subprocess
        jobs.subprocess = stub  # type: ignore[assignment]
        try:
            toast("Job succeeded: claude/edit [\u6848\u4ef6A]", "job 0123abcd | took 1m 5s")
        except Exception as exc:  # noqa: BLE001
            return exc
        finally:
            jobs.subprocess = real  # type: ignore[assignment]
        return None

    ok = toast_call()
    argv, kwargs = calls[-1] if calls else ([], {})
    powershell = str(Path(os.environ["SYSTEMROOT"]) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe")
    payload = kwargs.get("input")
    try:
        decoded = json.loads(payload.decode("ascii")) if isinstance(payload, bytes) else None
    except (UnicodeDecodeError, ValueError):
        decoded = None
    check("make_toast_notifier: runs %SystemRoot%\\System32\\WindowsPowerShell\\v1.0\\powershell.exe -NoProfile "
          "-NonInteractive -ExecutionPolicy Bypass -File <bridge>\\notify.ps1 (no shell, CREATE_NO_WINDOW, 15 s "
          "timeout) with {title, body} as ASCII JSON on stdin (Japanese as \\uXXXX)",
          ok is None and argv == [powershell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
                                  str(jobs.BASE_DIR / "notify.ps1")]
          and kwargs.get("timeout") == jobs.NOTIFY_TIMEOUT_SEC == 15 and kwargs.get("shell") is False
          and kwargs.get("creationflags") == jobs.CREATE_NO_WINDOW
          and isinstance(payload, bytes) and payload.isascii() and b"\\u6848" in payload
          and decoded == {"title": "Job succeeded: claude/edit [\u6848\u4ef6A]", "body": "job 0123abcd | took 1m 5s"},
          (ok, argv, {k: v for k, v in kwargs.items() if k != "env"}))
    env_names = [str(k).upper() for k in (kwargs.get("env") or {})]
    check("make_toast_notifier: the PowerShell env drops MCP_* and secret-looking names (the gateway canaries) and "
          "keeps SYSTEMROOT",
          bool(env_names) and "SYSTEMROOT" in env_names
          and not any(n.startswith("MCP_") or "API_KEY" in n or "SECRET" in n for n in env_names), env_names)
    failures = [toast_call(code=1, stderr=b"notify.ps1: the toast could not be shown (System.Exception)\r\n"),
                toast_call(error=subprocess.TimeoutExpired(["powershell.exe"], 15)),
                toast_call(error=FileNotFoundError("missing"))]
    check("make_toast_notifier: exit code != 0 / timeout / cannot start -> OSError with a short reason (the "
          "notification thread logs and swallows it)",
          isinstance(failures[0], OSError) and "exited with code 1" in str(failures[0])
          and "could not be shown" in str(failures[0])
          and isinstance(failures[1], OSError) and "did not finish" in str(failures[1])
          and isinstance(failures[2], OSError) and "could not be started" in str(failures[2]),
          [repr(f) for f in failures])
    no_script = tmp / "notify-no-script"
    no_script.mkdir()
    try:
        jobs.make_toast_notifier(no_script)
        missing: Optional[str] = None
    except jobs.JobSetupError as exc:
        missing = str(exc)
    check("make_toast_notifier: notify.ps1 missing -> JobSetupError (the server refuses to start)",
          missing is not None and "notify.ps1" in missing, missing)

    # --- MCP_NOTIFY_ENABLED (既定は無効。ジョブ有効時のみ) -----------------------------------------------------
    env = {
        ps.ENV_BASE_URL: "https://bridge.selftest.invalid", ps.ENV_CLIENT_ID: "selftest-client",
        ps.ENV_CLIENT_SECRET_SHA256: hashlib.sha256(secrets.token_urlsafe(32).encode()).hexdigest(),
        ps.ENV_REDIRECT_URIS: "https://oauth-redirect.googleusercontent.com/r/selftest-dummy-id",
        ps.ENV_PASSWORD: make_scrypt_hash(secrets.token_urlsafe(16), n=2**14),
    }
    unset, _ = ps.load_config({**env, ps.ENV_JOBS: "1"})
    zero, _ = ps.load_config({**env, ps.ENV_JOBS: "1", ps.ENV_NOTIFY: "0"})
    enabled, _ = ps.load_config({**env, ps.ENV_JOBS: "1", ps.ENV_NOTIFY: "1"})
    _, errs_nojobs = ps.load_config({**env, ps.ENV_NOTIFY: "1"})
    _, errs_bad = ps.load_config({**env, ps.ENV_JOBS: "1", ps.ENV_NOTIFY: "yes"})
    check("MCP_NOTIFY_ENABLED: unset / 0 -> off (default), 1 with jobs -> on; 1 without jobs or another value -> "
          "config error naming the variable",
          unset is not None and not unset.notify_enabled and zero is not None and not zero.notify_enabled
          and enabled is not None and enabled.notify_enabled
          and any(e.startswith(ps.ENV_NOTIFY) for e in errs_nojobs)
          and any(e.startswith(ps.ENV_NOTIFY) for e in errs_bad), (errs_nojobs, errs_bad))

    # --- JobManager の通知 ----------------------------------------------------------------------------
    fake_claude = tmp / "notify_fake_claude.py"
    fake_claude.write_text(FAKE_SESSION_CLAUDE, encoding="utf-8")
    fake_codex = tmp / "notify_fake_codex.py"
    fake_codex.write_text(FAKE_SESSION_CODEX, encoding="utf-8")
    fake_cli = tmp / "notify_fake_cli.py"
    fake_cli.write_text(FAKE_CLI, encoding="utf-8")
    claude = session_launcher(fake_claude, jobs.claude_argv)
    codex = session_launcher(fake_codex, jobs.codex_argv)
    dummy_worker = jobs.SubprocessLauncher([sys.executable, "-I", str(fake_cli)], jobs.build_child_env(os.environ))
    ws = tmp / "notify-ws"
    ws.mkdir()
    (ws / "notes.txt").write_text("start\n", encoding="utf-8")
    root = workspace.check_root(str(ws))

    def new_manager(name: str, direct: bool = True, **kw: Any) -> jobs.JobManager:
        kw.setdefault("models_path", tmp / "models-absent.json")  # 実際の models.json の有無に左右されない
        if direct:  # Claude は自動開始、GPT は承認制 (gpt_auto_start なし)
            jm = jobs.JobManager(claude, root=tmp / name, poll_interval=0.05, workspace_root=root,
                                 gpt_launcher=codex, **kw)
        else:
            jm = jobs.JobManager(dummy_worker, root=tmp / name, poll_interval=0.05, **kw)
        jm.prepare()
        managers.append(jm)  # 最後に shutdown してロックを解放する
        jm.start()
        return jm

    def send(jm: jobs.JobManager, **args: Any) -> Tuple[str, bool, Dict[str, Any]]:
        payload, is_error = tool(jm, "job_submit", args)
        return str(payload.get("job_id") or ""), is_error, payload

    def release(name: str) -> None:
        """stdin に "WAIT:<name>" を含むワーカーを先へ進める。"""
        (tmp / f"{name}.go").write_text("go", encoding="ascii")

    silent = new_manager("notify-off")
    silent._notify("title", "body")
    check("without a notifier: no notification thread is started and nothing is queued",
          silent.notifier is None and silent._notify_thread is None and silent._notify_queue.empty())

    rec = NotifyRecorder()
    n = new_manager("notify-direct", notifier=rec)
    check("with a notifier: start() runs one daemon notification thread; notify_min_sec defaults to 30 s",
          n._notify_thread is not None and n._notify_thread.is_alive() and n._notify_thread.daemon
          and n.notify_min_sec == jobs.NOTIFY_MIN_SEC == 30.0)
    marker = "NOTIFY-INSTRUCTION-MARKER-7f3a"
    label = "\u901a\u77e5\u30c6\u30b9\u30c8"  # 通知テスト

    # 承認待ち (直接編集モードの GPT): 時間に関係なくすぐ通知する。承認待ちの取消は通知しない
    ja, err_a, _ = send(n, instruction=f"EDIT {marker} needs approval", engine="gpt", label=label)
    items = rec.wait_count(1)
    check("job waiting for approval (gpt in direct mode) -> notified at once: 'Approval needed: gpt/edit [label]', "
          "body = job_id prefix only",
          not err_a and len(items) == 1 and items[0] == (f"Approval needed: gpt/edit [{label}]", f"job {ja[:8]}"),
          items)
    tool(n, "job_cancel", {"job_id": ja})

    # 短いジョブ (30 秒未満) は通知しない。長いジョブ (started_at を 75 秒前へずらす) の成功は通知する
    js, _, _ = send(n, instruction=f"EDIT {marker} short", label=label)
    short = wait_for(n, js, jobs.TERMINAL)
    jl, _, _ = send(n, instruction=f"EDIT {marker} WAIT:ntf-long", label=label)
    wait_for(n, jl, {"running"})
    stretched = stretch_running(n, jl, 75)
    release("ntf-long")
    long_info = wait_for(n, jl, jobs.TERMINAL)
    items = rec.wait_count(2)
    body = items[1][1] if len(items) > 1 else ""
    check("short job (< 30 s) and the cancelled pending job -> not notified; a job that took >= 30 s and succeeded "
          "-> 'Job succeeded: claude/edit [label]' with 'job <8 hex> | took 1m 1Xs' (no reason)",
          short.get("state") == "succeeded" and stretched and long_info.get("state") == "succeeded"
          and len(items) == 2 and items[1][0] == f"Job succeeded: claude/edit [{label}]"
          and re.fullmatch(rf"job {jl[:8]} \| took 1m 1[5-9]s", body) is not None,
          (short.get("state"), long_info.get("state"), stretched, items))

    # 実行中の取消 (長時間) も通知しない: 次の長いジョブの通知が 3 件目になる (通知は 1 本のスレッドが順に送る)
    jc, _, _ = send(n, instruction=f"EDIT {marker} WAIT:ntf-cancel", label=label)
    wait_for(n, jc, {"running"})
    stretch_running(n, jc, 75)
    tool(n, "job_cancel", {"job_id": jc})
    cancelled = wait_for(n, jc, jobs.TERMINAL)
    jl2, _, _ = send(n, instruction=f"EDIT {marker} WAIT:ntf-long2")
    wait_for(n, jl2, {"running"})
    stretch_running(n, jl2, 3700)
    release("ntf-long2")
    wait_for(n, jl2, jobs.TERMINAL)
    items = rec.wait_count(3)
    check("running job cancelled by the client after >= 30 s -> not notified; the next long job is the 3rd "
          "notification (no label -> no [label]; over an hour shown as '1h 1m')",
          cancelled.get("state") == "cancelled" and len(items) == 3
          and items[2][0] == "Job succeeded: claude/edit"
          and re.fullmatch(rf"job {jl2[:8]} \| took 1h 1m", items[2][1]) is not None, items)
    texts = " ".join(f"{t} {b}" for t, b in items)
    check("notifications carry no instruction text, report text or local path",
          marker not in texts and "fake" not in texts.lower() and str(ws) not in texts and str(tmp) not in texts
          and "\\" not in texts and "<workspace>" not in texts, texts)

    # 予約中のジョブは提出時に通知せず、解放されて承認待ちになったときに通知する
    rec_s = NotifyRecorder()
    s = new_manager("notify-sched", notifier=rec_s)
    jp, _, _ = send(s, instruction="EDIT WAIT:ntf-parent")
    wait_for(s, jp, {"running"})
    jch, err_ch, pch = send(s, instruction="EDIT scheduled gpt child", engine="gpt", continue_from=jp)
    time.sleep(0.3)
    before = list(rec_s.items)
    release("ntf-parent")
    wait_for(s, jp, jobs.TERMINAL)
    items_s = rec_s.wait_count(1)
    child = get(s, jch)
    check("scheduled job: no notice while it waits for its parent; released into approval (gpt) -> "
          "'Approval needed: gpt/edit'; the short parent itself -> not notified",
          not err_ch and pch.get("scheduled_after") == jp and before == [] and child.get("state") == "pending"
          and items_s == [("Approval needed: gpt/edit", f"job {jch[:8]}")], (pch, before, items_s))
    tool(s, "job_cancel", {"job_id": jch})

    # ゲートウェイの停止 (gateway_shutdown) は通知しない。承認待ちの調査ジョブは提出時の 1 回だけ
    jd, _, _ = send(n, instruction=f"EDIT {marker} WAIT:ntf-never", label=label)
    wait_for(n, jd, {"running"})
    stretch_running(n, jd, 75)
    jr, err_r, _ = send(n, instruction=f"{marker} research while stopping", engine="gpt", mode="research")
    items = rec.wait_count(4)
    n.shutdown(timeout=30)
    after = list(rec.items)
    stopped = [jobs.read_json(n.root / j / "job.json") or {} for j in (jd, jr)]
    check("gateway shutdown: the long running job and the pending research job end failed (gateway_shutdown) and are "
          "not notified (only the research job's approval notice at submit); the notification thread stops",
          not err_r and len(items) == 4 and items[3] == ("Approval needed: gpt/research", f"job {jr[:8]}")
          and after == items
          and all(st.get("state") == "failed" and st.get("reason") == "gateway_shutdown" for st in stopped)
          and n._notify_thread is not None and not n._notify_thread.is_alive(),
          (after, [(st.get("state"), st.get("reason")) for st in stopped]))

    # 失敗 (reason 付き): run_timeout を短くし、notify_min_sec を 1 秒にしたマネージャ
    rec_t = NotifyRecorder()
    t = new_manager("notify-timeout", notifier=rec_t, run_timeout=1.5, notify_min_sec=1.0)
    jt, _, _ = send(t, instruction="EDIT WAIT:ntf-timeout")
    timed = wait_for(t, jt, jobs.TERMINAL)
    items_t = rec_t.wait_count(1)
    check("a job that failed after >= notify_min_sec -> 'Job failed: claude/edit' with 'job <8 hex> | reason: "
          "timeout | took Ns'",
          timed.get("state") == "failed" and timed.get("reason") == "timeout" and len(items_t) == 1
          and items_t[0][0] == "Job failed: claude/edit"
          and re.fullmatch(rf"job {jt[:8]} \| reason: timeout \| took \d+s", items_t[0][1]) is not None,
          (timed.get("state"), timed.get("reason"), items_t))

    # 期限切れ (ダミーモード・承認されなかった): 承認待ちの通知と expired の通知 (所要時間は提出から)
    rec_e = NotifyRecorder()
    e = new_manager("notify-expire", direct=False, notifier=rec_e, approval_ttl=1, notify_min_sec=0.5)
    je, _, _ = submit(e, "EDIT never approved")
    expired = wait_for(e, je, jobs.TERMINAL, 15)
    items_e = rec_e.wait_count(2)
    check("dummy mode: approval notice at submit, then 'Job expired: claude/edit' with reason approval_timeout "
          "(a job that never started counts from its submission)",
          expired.get("state") == "expired" and len(items_e) == 2
          and items_e[0] == ("Approval needed: claude/edit", f"job {je[:8]}")
          and items_e[1][0] == "Job expired: claude/edit"
          and re.fullmatch(rf"job {je[:8]} \| reason: approval_timeout \| took \d+s", items_e[1][1]) is not None,
          items_e)

    # notifier の例外は握りつぶし (ログに 1 行)、ジョブ処理も次の通知も止めない
    rec_f = NotifyRecorder(fail=1)
    fm = new_manager("notify-fail", direct=False, notifier=rec_f)
    buf = io.StringIO()
    with contextlib.redirect_stderr(buf):
        j1, _, _ = submit(fm, "EDIT first")
        tool(fm, "job_cancel", {"job_id": j1})
        j2, err2, _ = submit(fm, "EDIT second")
        items_f = rec_f.wait_count(1)
    check("a notifier that raises: the error is swallowed with one log line, jobs keep working and the next "
          "notification is delivered",
          not err2 and items_f == [("Approval needed: claude/edit", f"job {j2[:8]}")]
          and "notification could not be shown: RuntimeError" in buf.getvalue(), (items_f, buf.getvalue()[-500:]))
    tool(fm, "job_cancel", {"job_id": j2})

    # 送信待ちは NOTIFY_QUEUE_MAX 件まで。溢れた分は捨て、例外にしない
    gate = threading.Event()
    seen: List[str] = []

    def slow(title: str, body: str) -> None:
        seen.append(title)
        gate.wait(15)

    q = new_manager("notify-queue", direct=False, notifier=slow)
    total = jobs.NOTIFY_QUEUE_MAX + 20
    for i in range(total):
        q._notify(f"n{i}", "body")
    queued, dropped = q._notify_queue.qsize(), q._notify_dropped
    gate.set()
    deadline = time.monotonic() + 15
    while len(seen) < total - dropped and time.monotonic() < deadline:
        time.sleep(0.02)
    order = [int(name[1:]) for name in seen]
    check(f"notification queue holds at most {jobs.NOTIFY_QUEUE_MAX}: the overflow is dropped without an error, the "
          "rest is delivered oldest first",
          queued <= jobs.NOTIFY_QUEUE_MAX == 50 and dropped >= total - jobs.NOTIFY_QUEUE_MAX - 1
          and len(seen) == total - dropped and order == sorted(order), (queued, dropped, len(seen)))


# ---------------------------------------------------------------------------
# EngineSpec (ENGINE_SPECS が唯一の定義元。偽の第 3 エンジンを同じインターフェースで登録して動かす)
# ---------------------------------------------------------------------------

FAKE_ENGINE_PREAMBLE = "[fake engine] Answer the question below without changing any file.\n--- question ---\n"

# 偽の第 3 エンジンの CLI。1 行 1 JSON: {"progress": ...} を途中で出し、最後に {"final": ..., "model", "session"}。
# stdin に "WAIT:<名前>" があれば、この偽 CLI と同じフォルダに <名前>.go ができるまで待つ。
FAKE_THIRD_ENGINE = r'''
import json, os, sys, time
args = sys.argv[1:]
text = sys.stdin.buffer.read().decode("utf-8")
def opt(name):
    return args[args.index(name) + 1] if name in args[:-1] else None
def say(obj):
    sys.stdout.buffer.write((json.dumps(obj) + "\n").encode("ascii"))
    sys.stdout.buffer.flush()
say({"progress": "reading " + os.getcwd()})
if "WAIT:" in text:
    flag = os.path.join(os.path.dirname(os.path.abspath(__file__)), text.split("WAIT:", 1)[1].split()[0] + ".go")
    deadline = time.time() + 120
    while not os.path.exists(flag) and time.time() < deadline:
        time.sleep(0.05)
say({"progress": "answering"})
if "QUOTA" in text:
    say({"final": "Sorry, you hit the Quota Wall. Try again later.", "error": True})
    sys.exit(3)
model = "some-other-model" if "WRONGMODEL" in text else (opt("--model") or "unknown")
say({"final": json.dumps({"argv": args, "stdin": text}), "model": model,
     "session": opt("--resume") or opt("--session-id")})
'''


def fake_engine_argv(exe: str, task: str, session_id: Optional[str], resume: bool,
                     model: Optional[str] = None, effort: Optional[str] = None) -> List[str]:
    """偽の第 3 エンジンの argv (EngineSpec.argv と同じ形)。調査 (research) だけを扱う。"""
    if task != jobs.TASK_RESEARCH:
        raise jobs.JobFailure("mode_unavailable")
    checked_model = jobs.valid_model(model or "fake-model-1")
    checked_effort = jobs.valid_effort(effort or "low")
    if checked_model is None:
        raise jobs.JobFailure("model_invalid")
    if checked_effort is None:
        raise jobs.JobFailure("effort_invalid")
    argv = [exe, "ask", "--model", checked_model, "--effort", checked_effort]
    if session_id is not None or resume:
        sid = jobs.valid_session_id(session_id)
        if sid is None:
            raise jobs.JobFailure("resume_failed" if resume else "session_invalid")
        argv += ["--resume", sid] if resume else ["--session-id", sid]
    return argv


def _fake_engine_events(stdout: bytes) -> List[Dict[str, Any]]:
    events: List[Dict[str, Any]] = []
    for line in stdout.decode("utf-8", "replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def fake_engine_output(stdout: bytes) -> Optional[Dict[str, Any]]:
    """偽の第 3 エンジンの出力 -> レポート (EngineSpec.parse_output と同じ形)。"""
    final = next((e for e in reversed(_fake_engine_events(stdout)) if "final" in e), None)
    if final is None:
        return None
    error = final.get("error") is True
    model = final.get("model")
    return {"subtype": "error" if error else "success", "is_error": error, "num_turns": 1, "duration_ms": None,
            "models_used": [model] if isinstance(model, str) else [], "result": str(final.get("final")),
            "session_id": jobs.valid_session_id(final.get("session"))}


def fake_engine_progress(stdout: bytes) -> Dict[str, Any]:
    """実行中の偽の第 3 エンジンの出力 -> 進捗 (EngineSpec.parse_progress と同じ形)。"""
    steps = [str(e["progress"]) for e in _fake_engine_events(stdout) if "progress" in e]
    return {"events": len(steps), "commands_run": 0, "last_message": steps[-1] if steps else None}


def check_engine_specs(tmp: Path, managers: List[jobs.JobManager]) -> None:
    """EngineSpec: ENGINE_SPECS が唯一の定義元 (ENGINES・engine の候補・各属性)。JobManager の新しい引数
    (launchers / auto_start_engines) が従来の gpt_launcher / gpt_auto_start と同じに動くこと。偽の第 3 エンジン "fake" を
    ENGINE_SPECS と同じインターフェースで登録すると、起動前チェック・提出・実行・進捗・セッション再開・handoff・
    model_mismatch・使用上限・model_list・承認要否がコードの変更なしに動くこと。"""
    specs = jobs.ENGINE_SPECS
    c, g = specs.get("claude"), specs.get("gpt")
    try:
        specs["claude"].label = "changed"  # type: ignore[misc]
        frozen = False
    except dataclasses.FrozenInstanceError:
        frozen = True
    check("ENGINE_SPECS is the single definition: ENGINES == tuple(ENGINE_SPECS) == ('claude', 'gpt', 'agy'), each "
          "entry a frozen EngineSpec named after its key; the job_submit engine enum comes from it",
          jobs.ENGINES == tuple(specs) == ("claude", "gpt", "agy") and frozen
          and all(isinstance(spec, jobs.EngineSpec) and spec.name == name for name, spec in specs.items())
          and jobs.ENGINE_PROPERTY.get("enum") == ["claude", "gpt", "agy"], (jobs.ENGINES, frozen))
    check("EngineSpec claude: Claude Code / MCP_CLAUDE_PATH / tested version, claude_executable + claude_argv + "
          "parse_cli_output, no progress, preambles (dummy edit, direct edit, direct research), edit + research, "
          "session preassign, auto-start by default, reports models, no usage-limit marker, its own env names",
          c is not None and c.label == "Claude Code" and c.path_env == "MCP_CLAUDE_PATH"
          and c.expected_version == jobs.CLAUDE_EXPECTED_VERSION and c.locate is jobs.claude_executable
          and c.argv is jobs.claude_argv and c.parse_output is jobs.parse_cli_output and c.parse_progress is None
          and c.preamble(False, "edit") == jobs.WORKER_PREAMBLE and c.preamble(True, "edit") == jobs.DIRECT_PREAMBLE
          and c.preamble(True, "research") == jobs.CLAUDE_RESEARCH_PREAMBLE and c.preamble(False, "research") is None
          and c.tasks == frozenset({"edit", "research"}) and c.session == jobs.SESSION_PREASSIGN
          and c.approval_default is False and c.reports_models is True and c.usage_limit_marker is None
          and c.env_allow == ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_GIT_BASH_PATH"), c)
    check("EngineSpec gpt: Codex CLI / MCP_CODEX_PATH / tested version, codex_executable + codex_argv + "
          "parse_codex_output + codex_progress, preambles (research = RESEARCH_PREAMBLE), session reported, approval "
          "by default, no model reports, usage-limit marker 'usage limit' -> gpt_usage_limit, env CODEX_HOME",
          g is not None and g.label == "Codex CLI" and g.path_env == "MCP_CODEX_PATH"
          and g.expected_version == jobs.CODEX_EXPECTED_VERSION and g.locate is jobs.codex_executable
          and g.argv is jobs.codex_argv and g.parse_output is jobs.parse_codex_output
          and g.parse_progress is jobs.codex_progress
          and g.preamble(False, "edit") == jobs.WORKER_PREAMBLE and g.preamble(True, "edit") == jobs.DIRECT_PREAMBLE
          and g.preamble(True, "research") == jobs.RESEARCH_PREAMBLE and g.preamble(False, "research") is None
          and g.tasks == frozenset({"edit", "research"}) and g.session == jobs.SESSION_REPORTED
          and g.approval_default is True and g.reports_models is False and g.usage_limit_marker == "usage limit"
          and g.usage_limit_reason == "gpt_usage_limit" and g.env_allow == ("CODEX_HOME",), g)
    claude_out = json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "from claude",
                             "modelUsage": {"claude-opus-5-5": {}}}).encode("ascii")
    codex_out = (b'{"type":"thread.started","thread_id":"x"}\n{"type":"item.completed","item":{"type":'
                 b'"agent_message","text":"from codex"}}\n{"type":"turn.completed"}\n')
    check("parse_worker_output goes through EngineSpec.parse_output (an unknown engine name is read as Claude, as "
          "before)",
          (jobs.parse_worker_output("claude", claude_out) or {}).get("result") == "from claude"
          and (jobs.parse_worker_output("gpt", codex_out) or {}).get("result") == "from codex"
          and (jobs.parse_worker_output("nope", claude_out) or {}).get("result") == "from claude")
    source = {"PATH": r"C:\Windows\System32", "SystemRoot": r"C:\Windows", "CLAUDE_CONFIG_DIR": "c",
              "CLAUDE_CODE_GIT_BASH_PATH": "b", "CODEX_HOME": "h", "MCP_JOBS_ENABLED": "1", "OPENAI_API_KEY": "k"}
    both = jobs.build_child_env(source)
    only_claude = jobs.build_child_env(source, c.env_allow if c else ())
    only_codex = jobs.build_child_env(source, g.env_allow if g else ())
    check("child env = common allowlist + EngineSpec.env_allow (without extra: every engine's names, as before); "
          "MCP_* and API keys never",
          {"PATH", "SYSTEMROOT", "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_GIT_BASH_PATH", "CODEX_HOME"} <= set(both)
          and "CLAUDE_CONFIG_DIR" in only_claude and "CODEX_HOME" not in only_claude
          and "CODEX_HOME" in only_codex and "CLAUDE_CONFIG_DIR" not in only_codex
          and not any(k.startswith("MCP_") or "API_KEY" in k for env in (both, only_claude, only_codex) for k in env),
          (sorted(both), sorted(only_claude), sorted(only_codex)))
    bad_specs: List[Optional[str]] = []
    for change in ({"name": "Bad"}, {"name": "action"}, {"session": "sometimes"}, {"tasks": frozenset()},
                   {"tasks": frozenset({"review"})}):
        try:
            dataclasses.replace(c, **change)  # type: ignore[arg-type]
            bad_specs.append(None)
        except ValueError as exc:
            bad_specs.append(str(exc))
    check("EngineSpec refuses a bad name / 'action' / an unknown session kind / empty or unknown tasks",
          all(bad_specs), bad_specs)
    try:
        jobs.check_engine_environment("nope")
        unknown_engine: Optional[str] = None
    except jobs.JobSetupError as exc:
        unknown_engine = str(exc)
    check("check_engine_environment refuses an engine that is not in ENGINE_SPECS",
          unknown_engine is not None and "nope" in unknown_engine, unknown_engine)

    # --- JobManager: launchers / auto_start_engines と従来の gpt_launcher / gpt_auto_start --------------------
    never_c, never_g = NeverLauncher(), NeverLauncher()
    old = jobs.JobManager(never_c, root=tmp / "spec-old", gpt_launcher=never_g, gpt_auto_start=True)
    new = jobs.JobManager(never_c, root=tmp / "spec-new", launchers={"gpt": never_g},
                          auto_start_engines={"claude", "gpt"})
    plain = jobs.JobManager(never_c, root=tmp / "spec-plain", gpt_launcher=never_g)
    only = jobs.JobManager(never_c, root=tmp / "spec-only")
    check("JobManager(launchers=, auto_start_engines=) == the old gpt_launcher= / gpt_auto_start= (same launchers, "
          "auto-start set, gpt_enabled / gpt_auto_start); default auto-start = engines without approval_default "
          "(claude); job_submit takes engine only when another engine is enabled",
          old.launchers == new.launchers == {"claude": never_c, "gpt": never_g}
          and old.auto_start_engines == new.auto_start_engines == frozenset({"claude", "gpt"})
          and old.gpt_auto_start and new.gpt_auto_start and old.gpt_enabled and new.gpt_enabled
          and plain.auto_start_engines == frozenset({"claude"}) and not plain.gpt_auto_start and plain.gpt_enabled
          and "engine" in (plain.tool_arguments("job_submit") or (set(), set()))[1]
          and "engine" not in (only.tool_arguments("job_submit") or (set(), set()))[1]
          and only.launchers == {"claude": never_c} and not only.multi_engine and not only.gpt_enabled,
          (old.auto_start_engines, new.auto_start_engines, plain.auto_start_engines))
    refused: List[bool] = []
    for kw in ({"launchers": {"nope": never_g}}, {"gpt_launcher": never_g, "launchers": {"gpt": NeverLauncher()}},
               {"auto_start_engines": {"claude", "nope"}}):
        try:
            jobs.JobManager(never_c, root=tmp / "spec-bad", **kw)  # type: ignore[arg-type]
            refused.append(False)
        except ValueError:
            refused.append(True)
    check("JobManager refuses an unknown engine in launchers / auto_start_engines and the same engine given twice",
          all(refused), refused)

    # --- 偽の第 3 エンジンを登録する (モデル表の組み込み表にも既定値を足す) ---------------------------------------
    fake_script = tmp / "fake_third_engine.py"
    fake_script.write_text(FAKE_THIRD_ENGINE, encoding="utf-8")
    fake_exe = tmp / "fake-engine-bin" / "fake-engine.exe"
    fake_exe.parent.mkdir()
    fake_exe.write_bytes(b"stand-in for the fake engine CLI (never executed)\n")
    fake_spec = jobs.EngineSpec(
        name="fake", label="Fake Engine CLI", path_env="MCP_FAKE_ENGINE_PATH", expected_version="9.9.9",
        locate=lambda: fake_exe, argv=fake_engine_argv, parse_output=fake_engine_output,
        parse_progress=fake_engine_progress,
        preambles=types.MappingProxyType({("direct", "research"): FAKE_ENGINE_PREAMBLE}),
        tasks=frozenset({"research"}), session=jobs.SESSION_PREASSIGN, approval_default=True,
        reports_models=True, usage_limit_marker="quota wall", env_allow=("FAKE_ENGINE_HOME",),
    )
    jobs.ENGINE_SPECS["fake"] = fake_spec
    jobs.BUILTIN_MODELS["fake"] = {"models": {"fake-model-1": ["fm1"], "fake-model-2": []},
                                   "defaults": {"research": ("fake-model-1", "low")}}
    try:
        _check_fake_engine(tmp, managers, fake_exe, fake_script)
    finally:
        jobs.ENGINE_SPECS.pop("fake", None)
        jobs.BUILTIN_MODELS.pop("fake", None)


def _check_fake_engine(tmp: Path, managers: List[jobs.JobManager], fake_exe: Path, fake_script: Path) -> None:
    """check_engine_specs の続き (偽の第 3 エンジン "fake" を ENGINE_SPECS に登録した状態で呼ぶ)。"""
    # --- 起動前チェック (subprocess.run だけ差し替える。実際の CLI は起動しない) -------------------------------
    calls: List[List[str]] = []

    def fake_run(argv: Any, **kwargs: Any) -> Any:
        calls.append([str(a) for a in argv])
        return subprocess.CompletedProcess(argv, 0, b"fake-engine 9.9.9\n", b"")

    stub = types.SimpleNamespace(run=fake_run, DEVNULL=subprocess.DEVNULL, PIPE=subprocess.PIPE,
                                 TimeoutExpired=subprocess.TimeoutExpired)
    checked: Any = None
    with patched_env(FAKE_ENGINE_HOME="fake-home", CODEX_HOME="codex-home", CLAUDE_CONFIG_DIR="claude-config"):
        real = jobs.subprocess
        jobs.subprocess = stub  # type: ignore[assignment]
        try:
            checked = jobs.check_engine_environment("fake")
        except jobs.JobSetupError as exc:
            checked = exc
        finally:
            jobs.subprocess = real  # type: ignore[assignment]
    sid = str(uuid.uuid4())
    ok = isinstance(checked, jobs.SubprocessLauncher)
    check("check_engine_environment works for a new engine from its EngineSpec alone: locate -> '<exe> --version' -> "
          "launcher with the exe's SHA-256 and version, env = common allowlist + its env_allow only, argv from "
          "spec.argv (default: first supported mode, no session)",
          ok and calls[-1:] == [[str(fake_exe), "--version"]] and checked.version == "9.9.9"
          and checked.expected_sha256 == hashlib.sha256(fake_exe.read_bytes()).hexdigest()
          and checked.argv == [str(fake_exe), "ask", "--model", "fake-model-1", "--effort", "low"]
          and checked.env.get("FAKE_ENGINE_HOME") == "fake-home" and "CODEX_HOME" not in checked.env
          and "CLAUDE_CONFIG_DIR" not in checked.env and not any(k.startswith("MCP_") for k in checked.env)
          and checked.build_argv("research", sid, False, "fake-model-2", "high")
          == [str(fake_exe), "ask", "--model", "fake-model-2", "--effort", "high", "--session-id", sid],
          checked if not ok else (calls[-1:], checked.argv, sorted(checked.env)))
    check("parse_worker_output uses the registered engine's parse_output",
          (jobs.parse_worker_output("fake", b'{"progress": "x"}\n{"final": "done", "model": "m"}\n') or {})
          .get("result") == "done")

    # --- 直接編集モードで動かす (Claude + fake) ------------------------------------------------------------
    fake_claude = tmp / "spec_fake_claude.py"
    fake_claude.write_text(FAKE_SESSION_CLAUDE, encoding="utf-8")
    claude = session_launcher(fake_claude, jobs.claude_argv)
    fake_launcher = session_launcher(fake_script, fake_engine_argv)
    ws = tmp / "spec-ws"
    ws.mkdir()
    (ws / "notes.txt").write_text("start\n", encoding="utf-8")
    root = workspace.check_root(str(ws))

    def new_manager(name: str, **kw: Any) -> jobs.JobManager:
        jm = jobs.JobManager(claude, root=tmp / name, poll_interval=0.05, workspace_root=root,
                             launchers={"fake": fake_launcher}, models_path=tmp / "models-absent.json", **kw)
        jm.prepare()
        managers.append(jm)  # 最後に shutdown してロックを解放する
        jm.start()
        return jm

    def send(jm: jobs.JobManager, **args: Any) -> Tuple[str, bool, Dict[str, Any]]:
        payload, is_error = tool(jm, "job_submit", args)
        return str(payload.get("job_id") or ""), is_error, payload

    f = new_manager("spec-fake", auto_start_engines={"claude", "fake"})
    bad_mode = [invalid_params(lambda: f.call_tool("job_submit", {"instruction": "x", "engine": "fake"})),
                invalid_params(lambda: f.call_tool("job_submit", {"instruction": "x", "engine": "fake",
                                                                  "mode": "edit"}))]
    listed = tool(f, "model_list", {})[0].get("engines", {}).get("fake")
    check("fake engine: job_submit takes engine 'fake' only for the modes in its tasks (default / explicit edit -> "
          "INVALID_PARAMS); model_list shows it from the model table (defaults only for its modes)",
          all(bad_mode) and "engine" in (f.tool_arguments("job_submit") or (set(), set()))[1]
          and listed == {"defaults": {"research": {"model": "fake-model-1", "effort": "low"}},
                         "models": [{"id": "fake-model-1", "aliases": ["fm1"]},
                                    {"id": "fake-model-2", "aliases": []}]}, (bad_mode, listed))

    question = "WAIT:eng-fake-1 what does notes.txt say?"
    j1, err1, p1 = send(f, instruction=question, engine="fake", mode="research", model="fm1")
    wait_for(f, j1, {"running"})
    progress: Dict[str, Any] = {}
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        progress = tool(f, "job_get", {"job_id": j1})[0].get("progress") or {}
        if progress.get("events"):
            break
        time.sleep(0.05)
    (tmp / "eng-fake-1.go").write_text("go", encoding="ascii")
    info1 = wait_for(f, j1, jobs.TERMINAL)
    call1 = worker_call(info1)
    argv1 = [str(a) for a in (call1.get("argv") or [])]
    rec1 = jobs.read_json(f.root / j1 / "job.json") or {} if j1 else {}
    check("fake engine job: starts automatically (auto_start_engines), the alias is resolved with the model table "
          "(fm1 -> fake-model-1, effort from its defaults), job_get shows progress from parse_progress with the "
          "workspace path redacted",
          not err1 and p1.get("engine") == "fake" and p1.get("model") == "fake-model-1" and p1.get("effort") == "low"
          and progress.get("events") == 1 and progress.get("last_message") == "reading <workspace>", (p1, progress))
    check("fake engine job: stdin = its preamble + the instruction; argv from spec.argv with a pre-assigned session "
          "(SESSION_PREASSIGN) recorded in job.json; report from parse_output (models match, no warnings); the "
          "research note names the engine label",
          info1.get("state") == "succeeded" and info1.get("engine") == "fake" and info1.get("mode") == "research"
          and call1.get("stdin") == FAKE_ENGINE_PREAMBLE + question
          and argv1[:5] == ["ask", "--model", "fake-model-1", "--effort", "low"]
          and opt(argv1, "--session-id") is not None and opt(argv1, "--session-id") == rec1.get("session_id")
          and "warnings" not in info1 and info1.get("resumable") is True
          and (info1.get("report") or {}).get("models_used") == ["fake-model-1"]
          and "Fake Engine CLI" in str(info1.get("note")) and "read-only" in str(info1.get("note")),
          (info1.get("state"), info1.get("reason"), argv1, info1.get("note")))

    j2, err2, p2 = send(f, instruction="follow-up question", continue_from=j1)
    info2 = wait_for(f, j2, jobs.TERMINAL)
    argv2 = [str(a) for a in (worker_call(info2).get("argv") or [])]
    check("continue_from a fake job (engine / mode inherited) -> resume of the same session through spec.argv",
          not err2 and p2.get("engine") == "fake" and p2.get("mode") == "research"
          and p2.get("continuation") == "resume" and info2.get("state") == "succeeded"
          and opt(argv2, "--resume") == rec1.get("session_id") is not None and "--session-id" not in argv2,
          (p2, argv2))

    j3, _, _ = send(f, instruction="WRONGMODEL please", engine="fake", mode="research")
    info3 = wait_for(f, j3, jobs.TERMINAL)
    j4, _, _ = send(f, instruction="QUOTA please", engine="fake", mode="research")
    info4 = wait_for(f, j4, jobs.TERMINAL)
    check("fake engine with reports_models: another reported model -> succeeded with warnings ['model_mismatch']; "
          "its usage_limit_marker in an error report -> failed (fake_usage_limit)",
          info3.get("state") == "succeeded" and info3.get("warnings") == ["model_mismatch"]
          and info4.get("state") == "failed" and info4.get("reason") == "fake_usage_limit",
          (info3.get("state"), info3.get("warnings"), info4.get("state"), info4.get("reason")))

    j5, err5, p5 = send(f, instruction="summarize the fake answer", continue_from=j1, engine="claude")
    info5 = wait_for(f, j5, jobs.TERMINAL)
    stdin5 = str(worker_call(info5).get("stdin") or "")
    _, err6, p6 = send(f, instruction="x", engine="claude", model="fm1")
    check("continue_from a fake job with engine 'claude' -> handoff whose record names engine fake (Claude research "
          "preamble); a fake model alias with engine claude -> model_wrong_engine naming engine fake",
          not err5 and p5.get("continuation") == "handoff" and info5.get("state") == "succeeded"
          and "(engine: fake, mode: research" in stdin5
          and stdin5.endswith(jobs.CLAUDE_RESEARCH_PREAMBLE + "summarize the fake answer")
          and err6 and p6.get("error") == "model_wrong_engine" and p6.get("model_engine") == "fake",
          (p5, stdin5[:200], p6))

    # approval_default=True のエンジンは、auto_start_engines を渡さなければ直接編集モードでも承認制
    a = new_manager("spec-fake-approval")
    ja, erra, pa = send(a, instruction="approve me first", engine="fake", mode="research")
    time.sleep(0.3)
    waiting = get(a, ja)
    decide(a, ja)
    infoa = wait_for(a, ja, jobs.TERMINAL)
    check("fake engine with approval_default=True and no auto_start_engines -> waits for local approval in direct "
          "mode (message names engine 'fake'), then runs once approved",
          not erra and a.auto_start_engines == frozenset({"claude"}) and waiting.get("state") == "pending"
          and bool(waiting.get("expires_at")) and "approv" in str(pa.get("message"))
          and "engine 'fake'" in str(pa.get("message")) and infoa.get("state") == "succeeded",
          (pa, waiting.get("state"), infoa.get("state"), infoa.get("reason")))
    # 登録を外す前に止める (以後このエンジンのジョブは動かない)
    f.shutdown(timeout=30)
    a.shutdown(timeout=30)


# ---------------------------------------------------------------------------
# 第 3 エンジン agy (Antigravity CLI)
# ---------------------------------------------------------------------------

# 偽 agy。本番の agy_argv() の引数を受け取り (session_launcher)、agy --output-format json と同じ形の 1 個の JSON を出す。
# response には受け取った argv と stdin を入れる。--conversation があればその ID を conversation_id として返す。
# stdin のキーワード: EDIT (--mode accept-edits のときだけ notes.txt を書き換える) / AGYERROR (status ERROR、exit 0) /
# AGYEXIT (status SUCCESS、exit 2) / NOCONV (--conversation 付きなら会話が見つからない: status ERROR、exit 1)
FAKE_SESSION_AGY = r'''
import json, os, sys, uuid
args = sys.argv[1:]
text = sys.stdin.buffer.read().decode("utf-8")
def opt(name):
    return args[args.index(name) + 1] if name in args[:-1] else None
conversation = opt("--conversation") or str(uuid.uuid4())
def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()
if "NOCONV" in text and opt("--conversation"):
    emit({"conversation_id": None, "status": "ERROR", "response": "",
          "error": "conversation not found: " + opt("--conversation")})
    sys.exit(1)
if "EDIT" in text and opt("--mode") == "accept-edits":
    with open("notes.txt", "a", encoding="utf-8", newline="\n") as f:
        f.write("edited by fake agy\n")
if "AGYERROR" in text:
    emit({"conversation_id": conversation, "status": "ERROR", "response": "partial answer",
          "error": "model overloaded", "duration_seconds": 0.5, "num_turns": 1, "usage": {}})
    sys.exit(0)
if "AGYEXIT" in text:
    emit({"conversation_id": conversation, "status": "SUCCESS", "response": "done anyway", "error": "",
          "duration_seconds": 0.5, "num_turns": 1, "usage": {}})
    sys.exit(2)
emit({"conversation_id": conversation, "status": "SUCCESS", "response": json.dumps({"argv": args, "stdin": text}),
      "error": "", "duration_seconds": 0.25, "num_turns": 2, "usage": {"input_tokens": 1}})
'''


def check_agy_static(tmp: Path) -> None:
    """agy の定数・argv・出力の解釈・EngineSpec・モデル表・tools/list・実行ファイルの探索・起動前チェック。
    実際の Antigravity CLI は起動しない。"""
    s = jobs.ENGINE_SPECS.get("agy")
    check("agy constants: ENGINE_AGY 'agy', default model gemini-4-neon / effort high for edit and research, "
          "MCP_AGY_PATH",
          jobs.ENGINE_AGY == "agy" and jobs.AGY_MODEL == "gemini-4-neon" and jobs.AGY_EFFORT == "high"
          and jobs.ENV_AGY_PATH == "MCP_AGY_PATH"
          and jobs.default_model_effort("agy", "edit") == ("gemini-4-neon", "high")
          and jobs.default_model_effort("agy", "research") == ("gemini-4-neon", "high"))
    check("EngineSpec agy: Antigravity CLI / MCP_AGY_PATH, agy_executable + agy_argv + parse_agy_output, no progress, "
          "preambles (dummy edit, direct edit, direct research = AGY_RESEARCH_PREAMBLE), edit + research, session "
          "reported, approval by default, no model reports, no usage-limit marker, no extra env names",
          s is not None and s.label == "Antigravity CLI" and s.path_env == "MCP_AGY_PATH"
          and s.expected_version == jobs.AGY_EXPECTED_VERSION and s.locate is jobs.agy_executable
          and s.argv is jobs.agy_argv and s.parse_output is jobs.parse_agy_output and s.parse_progress is None
          and s.preamble(False, "edit") == jobs.WORKER_PREAMBLE and s.preamble(True, "edit") == jobs.DIRECT_PREAMBLE
          and s.preamble(True, "research") == jobs.AGY_RESEARCH_PREAMBLE and s.preamble(False, "research") is None
          and s.tasks == frozenset({"edit", "research"}) and s.session == jobs.SESSION_REPORTED
          and s.approval_default is True and s.reports_models is False and s.usage_limit_marker is None
          and s.env_allow == (), s)

    # --- argv -----------------------------------------------------------------------------------------
    sid = str(uuid.uuid4())
    common = ["--print", "--input-format", "text", "--output-format", "json", "--disable-slash-commands"]
    edit = jobs.agy_argv("agy.exe", "edit", None, False)
    research = jobs.agy_argv("agy.exe", "research", None, False)
    chosen = jobs.agy_argv("agy.exe", "edit", sid, False, "gemini-3.5-pro", "low")
    resumed = jobs.agy_argv("agy.exe", "research", sid, True)
    check("agy_argv edit: agy.exe --print --input-format text --output-format json --disable-slash-commands "
          "--mode accept-edits --sandbox --model gemini-4-neon --effort high (no --conversation)",
          edit == ["agy.exe", *common, "--mode", "accept-edits", "--sandbox", "--model", "gemini-4-neon",
                   "--effort", "high"], edit)
    check("agy_argv research: --mode plan (no accept-edits, no --sandbox); given model / effort used; a new job "
          "ignores session_id; resume -> --conversation <id> at the end",
          research == ["agy.exe", *common, "--mode", "plan", "--model", "gemini-4-neon", "--effort", "high"]
          and opt(chosen, "--model") == "gemini-3.5-pro" and opt(chosen, "--effort") == "low"
          and "--conversation" not in chosen and "--conversation" not in edit
          and resumed == ["agy.exe", *common, "--mode", "plan", "--model", "gemini-4-neon", "--effort", "high",
                          "--conversation", sid], (research, chosen, resumed))

    def failure(fn: Callable[[], Any]) -> Optional[str]:
        try:
            fn()
        except jobs.JobFailure as exc:
            return str(exc.args[0]) if exc.args else "?"
        return None

    refusals = [
        failure(lambda: jobs.agy_argv("agy.exe", "edit", None, False, "--sandbox", None)),
        failure(lambda: jobs.agy_argv("agy.exe", "edit", None, False, None, "ultra")),
        failure(lambda: jobs.agy_argv("agy.exe", "edit", "x; --yolo", True)),
        failure(lambda: jobs.agy_argv("agy.exe", "edit", None, True)),
        failure(lambda: jobs.agy_argv("agy.exe", "review", None, False)),
    ]
    check("agy_argv refuses a bad model / effort / conversation id / missing id on resume / mode before launch",
          refusals == ["model_invalid", "effort_invalid", "resume_failed", "resume_failed", "mode_unavailable"],
          refusals)

    # --- parse_agy_output ------------------------------------------------------------------------------
    conv = "0f6c3c1e-8a4b-4d2e-9b1a-2c3d4e5f6a7b"

    def agy_out(**fields: Any) -> bytes:
        return json.dumps(fields).encode("ascii")

    ok = jobs.parse_agy_output(agy_out(conversation_id=conv, status="SUCCESS", response="done", error="",
                                       duration_seconds=7.16, num_turns=1, usage={"input_tokens": 10}))
    check("parse_agy_output: status SUCCESS -> success report (response as result, conversation_id as session_id, "
          "duration_seconds -> duration_ms, no models)",
          ok == {"subtype": "success", "is_error": False, "num_turns": 1, "duration_ms": 7160, "models_used": [],
                 "result": "done", "session_id": conv}, ok)
    failed = jobs.parse_agy_output(agy_out(conversation_id=conv, status="ERROR", response="", error="quota exceeded"))
    no_error = jobs.parse_agy_output(agy_out(status="CANCELLED", response="half way"))
    no_status = jobs.parse_agy_output(agy_out(response="x"))
    check("parse_agy_output: a status other than SUCCESS is an error; the error text (or the status) is added to "
          "the result",
          failed is not None and failed["is_error"] and failed["subtype"] == "error"
          and failed["result"] == "[Antigravity error] quota exceeded" and failed["session_id"] == conv
          and no_error is not None and no_error["is_error"] and no_error["subtype"] == "cancelled"
          and no_error["result"] == "half way\n\n[Antigravity error] status CANCELLED"
          and no_status is not None and no_status["is_error"] and no_status["subtype"] == "error"
          and no_status["result"].endswith("[Antigravity error] no status reported"), (failed, no_error, no_status))
    odd = jobs.parse_agy_output(agy_out(conversation_id="--remote x", status="SUCCESS", response="r",
                                        duration_seconds=True, num_turns="2"))
    banner = jobs.parse_agy_output(b"warning: update available\n" + agy_out(conversation_id=conv, status="SUCCESS",
                                                                             response="after banner"))
    bom = jobs.parse_agy_output(b"\xef\xbb\xbf" + agy_out(status="SUCCESS", response="bom"))
    check("parse_agy_output: a non-UUID conversation_id is not used; bool / string numbers are dropped; a leading "
          "non-JSON line and a UTF-8 BOM are tolerated",
          odd is not None and odd["session_id"] is None and odd["duration_ms"] is None and odd["num_turns"] is None
          and not odd["is_error"] and banner is not None and banner["result"] == "after banner"
          and banner["session_id"] == conv and bom is not None and bom["result"] == "bom", (odd, banner, bom))
    check("parse_agy_output: not JSON / not an object / undecodable -> None (cli_output_invalid); "
          "parse_worker_output('agy') uses it",
          jobs.parse_agy_output(b"plain text\n") is None and jobs.parse_agy_output(b"[1, 2]") is None
          and jobs.parse_agy_output(b"\xff\xfe") is None and jobs.parse_agy_output(b"") is None
          and (jobs.parse_worker_output("agy", agy_out(status="SUCCESS", response="via spec")) or {}).get("result")
          == "via spec")

    # --- モデル表 --------------------------------------------------------------------------------------
    table = jobs.load_models(tmp / "agy-models-absent.json")
    resolved = {(engine, name): jobs.resolve_model(engine, name, table) for engine, name in (
        ("agy", "NEON"), ("agy", "pro"), ("agy", "gemini-5-ultra"), ("claude", "neon"), ("gpt", "gemini-3.5-pro"),
        ("agy", "opus"), ("agy", "sol"))}
    check("built-in model table agy: gemini-4-neon (neon), gemini-3.5-pro (pro); defaults edit / research "
          "gemini-4-neon / high; aliases resolve, other engines' names are refused both ways, new ids pass",
          table.get("agy") == {"models": {"gemini-4-neon": ["neon"], "gemini-3.5-pro": ["pro"]},
                               "defaults": {"edit": ("gemini-4-neon", "high"), "research": ("gemini-4-neon", "high")}}
          and resolved == {("agy", "NEON"): ("gemini-4-neon", None), ("agy", "pro"): ("gemini-3.5-pro", None),
                           ("agy", "gemini-5-ultra"): ("gemini-5-ultra", None),
                           ("claude", "neon"): ("gemini-4-neon", "agy"), ("gpt", "gemini-3.5-pro"): ("gemini-3.5-pro", "agy"),
                           ("agy", "opus"): ("claude-opus-5-5", "claude"), ("agy", "sol"): ("gpt-6.1-sol", "gpt")},
          (table.get("agy"), resolved))
    example = jobs.BASE_DIR / "models.example.json"
    try:
        parsed: Any = jobs.parse_models(example.read_bytes())
    except (OSError, jobs.ModelsFileError) as exc:
        parsed = exc
    check("models.example.json parses (defaults as [\"<id or alias>\", \"<effort>\"]), has an agy section and equals "
          "the built-in table",
          isinstance(parsed, dict) and parsed == jobs.BUILTIN_MODELS
          and "agy" in json.loads(example.read_text(encoding="utf-8"))["engines"], parsed)
    custom = jobs.parse_models(json.dumps({"version": 1, "engines": {"agy": {
        "models": {"gemini-5-ultra": ["ultra"], "gemini-4-neon": ["neon"]},
        "defaults": {"research": ["ultra", "max"]}}}}).encode())
    check("models.json can override the agy section (research default given as an alias; edit stays built-in)",
          custom["agy"]["defaults"] == {"edit": ("gemini-4-neon", "high"), "research": ("gemini-5-ultra", "max")}
          and list(custom["agy"]["models"]) == ["gemini-5-ultra", "gemini-4-neon"], custom["agy"])

    # --- tools/list: engine の enum は有効なエンジンだけ ------------------------------------------------------
    plain = {t["name"]: t for t in jobs.job_tools(True)}
    gpt_only = {t["name"]: t for t in jobs.job_tools(True, gpt=True)}
    agy_only = {t["name"]: t for t in jobs.job_tools(True, agy=True)}
    both = {t["name"]: t for t in jobs.job_tools(True, gpt=True, agy=True)}
    agy_auto = {t["name"]: t for t in jobs.job_tools(True, agy=True, agy_auto_start=True)}
    both_gpt_auto = {t["name"]: t for t in jobs.job_tools(True, gpt=True, gpt_auto_start=True, agy=True)}
    dummy_agy = {t["name"]: t for t in jobs.job_tools(False, agy=True)}

    def engine_prop(tools: Dict[str, Any]) -> Dict[str, Any]:
        return tools["job_submit"]["inputSchema"]["properties"].get("engine") or {}

    def submit_desc(tools: Dict[str, Any]) -> str:
        return str(tools["job_submit"]["description"])

    check("job_submit engine enum lists only the enabled engines in ENGINE_SPECS order: none without others, "
          "[claude, gpt], [claude, agy], [claude, gpt, agy]; dummy mode with agy: instruction + engine",
          "engine" not in plain["job_submit"]["inputSchema"]["properties"]
          and engine_prop(gpt_only).get("enum") == ["claude", "gpt"]
          and engine_prop(agy_only).get("enum") == ["claude", "agy"]
          and engine_prop(both).get("enum") == ["claude", "gpt", "agy"]
          and set(dummy_agy["job_submit"]["inputSchema"]["properties"]) == {"instruction", "engine"}
          and engine_prop(dummy_agy).get("enum") == ["claude", "agy"] and engine_prop(dummy_agy).get("default") == "claude"
          and jobs.job_tools(False) is jobs.JOB_TOOLS,
          [engine_prop(t).get("enum") for t in (gpt_only, agy_only, both, dummy_agy)])
    check("engine descriptions follow the enabled engines: agy only mentions the Antigravity CLI and not gpt (no "
          "'gpt' research default); gpt only does not mention agy",
          "Antigravity" in engine_prop(agy_only).get("description", "")
          and "'gpt'" not in engine_prop(agy_only).get("description", "")
          and "'agy'" not in engine_prop(gpt_only).get("description", "")
          and "'gpt' for mode 'research'" in engine_prop(gpt_only).get("description", "")
          and "'agy'" not in submit_desc(gpt_only) and "agy edit" not in submit_desc(gpt_only)
          and "engine: claude or agy" in submit_desc(agy_only) and "engine: claude, gpt or agy" in submit_desc(both),
          (engine_prop(agy_only), submit_desc(agy_only)))
    agy_props = agy_only["job_submit"]["inputSchema"]["properties"]
    check("with agy: the defaults (agy edit / research gemini-4-neon / high) appear in job_submit / model / effort, "
          "mode 'research' mentions plan mode; describe_defaults(agy=True) lists them",
          "agy edit gemini-4-neon / high" in submit_desc(agy_only)
          and "agy research gemini-4-neon / high" in agy_props["model"]["description"]
          and "agy edit gemini-4-neon / high" in agy_props["effort"]["description"]
          and "plan mode" in agy_props["mode"]["description"]
          and jobs.describe_defaults(False, agy=True) == ("claude edit claude-opus-5-5 / xhigh, claude research "
                                                         "claude-fable-5-2 / high, agy edit gemini-4-neon / high, "
                                                         "agy research gemini-4-neon / high")
          and "agy" not in jobs.describe_defaults(True), jobs.describe_defaults(False, agy=True))
    check("direct mode: agy jobs are described as waiting for approval unless agy_auto_start; with gpt too, both "
          "engines are named (and only agy when GPT starts automatically)",
          "Exception: jobs with engine 'agy' do not start automatically" in submit_desc(agy_only)
          and "Exception" not in submit_desc(agy_auto)
          and "Exception: jobs with engine 'gpt' or 'agy'" in submit_desc(both)
          and "Exception: jobs with engine 'agy' do not" in submit_desc(both_gpt_auto),
          (submit_desc(agy_only)[-400:], submit_desc(both)[-400:]))

    # --- agy_executable: MCP_AGY_PATH → PATH 上の agy (.exe 優先) ----------------------------------------------
    root = tmp / "agy-lookup"
    path_exe = root / "path-exe"
    path_exe.mkdir(parents=True)
    (path_exe / "agy.exe").write_bytes(b"on PATH\n")
    path_cmd = root / "path-cmd"
    path_cmd.mkdir()
    (path_cmd / "agy.cmd").write_bytes(b"@echo off\r\n")
    empty_path = root / "path-empty"
    empty_path.mkdir()
    custom_exe = root / "custom" / "agy.exe"

    def lookup(**env: Optional[str]) -> Any:
        with patched_env(**env):
            try:
                return jobs.agy_executable()
            except jobs.JobSetupError as exc:
                return exc

    explicit = lookup(MCP_AGY_PATH=f' "{custom_exe}" ', PATH=str(path_exe))
    relative = lookup(MCP_AGY_PATH=r"bin\agy.exe", PATH=str(path_exe))
    by_path = lookup(MCP_AGY_PATH=None, PATH=os.pathsep.join([str(path_cmd), str(path_exe)]))
    cmd_only = lookup(MCP_AGY_PATH=None, PATH=str(path_cmd))
    nothing = lookup(MCP_AGY_PATH=None, PATH=str(empty_path))
    check("agy_executable: MCP_AGY_PATH (absolute; quotes / spaces stripped) wins, a relative one is refused; "
          "otherwise agy.exe on PATH (preferred over an earlier agy.cmd), the .cmd when it is the only one; "
          "nothing found -> JobSetupError naming MCP_AGY_PATH",
          explicit == custom_exe and isinstance(relative, jobs.JobSetupError) and "MCP_AGY_PATH" in str(relative)
          and by_path == path_exe / "agy.exe" and cmd_only == path_cmd / "agy.cmd"
          and isinstance(nothing, jobs.JobSetupError) and "MCP_AGY_PATH" in str(nothing),
          (explicit, relative, by_path, cmd_only, nothing))

    # --- check_agy_environment (subprocess.run だけ差し替える。実際の CLI は起動しない) ---------------------------
    fake_exe = root / "bin" / "agy.exe"
    fake_exe.parent.mkdir()
    fake_exe.write_bytes(b"stand-in for the Antigravity CLI (never executed)\n")
    calls: List[List[str]] = []

    def fake_run(argv: Any, **kwargs: Any) -> Any:
        calls.append([str(a) for a in argv])
        return subprocess.CompletedProcess(argv, 0, b"agy 1.4.2\n", b"")

    stub = types.SimpleNamespace(run=fake_run, DEVNULL=subprocess.DEVNULL, PIPE=subprocess.PIPE,
                                 TimeoutExpired=subprocess.TimeoutExpired)
    log = io.StringIO()
    with patched_env(MCP_AGY_PATH=str(fake_exe), CODEX_HOME="codex-home", CLAUDE_CONFIG_DIR="claude-config"):
        real = jobs.subprocess
        jobs.subprocess = stub  # type: ignore[assignment]
        try:
            with contextlib.redirect_stderr(log):
                checked: Any = jobs.check_agy_environment()
        except jobs.JobSetupError as exc:
            checked = exc
        finally:
            jobs.subprocess = real  # type: ignore[assignment]
    ok_launcher = isinstance(checked, jobs.SubprocessLauncher)
    check("check_agy_environment: MCP_AGY_PATH -> '<exe> --version' (an untested version only warns) -> launcher "
          "with the exe's SHA-256, default argv = new edit job, env without other engines' names or MCP_*; "
          "build_argv resumes with --conversation",
          ok_launcher and calls[-1:] == [[str(fake_exe), "--version"]] and checked.version == "1.4.2"
          and "warning" in log.getvalue() and "Antigravity CLI" in log.getvalue()
          and checked.expected_sha256 == hashlib.sha256(fake_exe.read_bytes()).hexdigest()
          and checked.argv == [str(fake_exe), *edit[1:]]
          and "CODEX_HOME" not in checked.env and "CLAUDE_CONFIG_DIR" not in checked.env
          and not any(k.startswith("MCP_") for k in checked.env)
          and checked.build_argv("edit", sid, True) == [str(fake_exe), *edit[1:], "--conversation", sid],
          checked if not ok_launcher else (calls[-1:], checked.argv, sorted(checked.env)))


def check_agy_config(tmp: Path) -> None:
    """MCP_AGY_ENABLED / MCP_AGY_AUTO_START / MCP_AGY_PATH の設定検査と、start-public.ps1 / autostart.ps1 の
    -EnableAgy / -AgyAutoStart (-AgyAutoStart は -EnableAgy が必須)。"""
    import public_server as ps
    from public_setup import make_scrypt_hash

    ws = tmp / "agy-config-ws"
    ws.mkdir()
    env = {
        ps.ENV_BASE_URL: "https://bridge.selftest.invalid", ps.ENV_CLIENT_ID: "selftest-client",
        ps.ENV_CLIENT_SECRET_SHA256: hashlib.sha256(secrets.token_urlsafe(32).encode()).hexdigest(),
        ps.ENV_REDIRECT_URIS: "https://oauth-redirect.googleusercontent.com/r/selftest-dummy-id",
        ps.ENV_PASSWORD: make_scrypt_hash(secrets.token_urlsafe(16), n=2**14),
    }
    off, _ = ps.load_config({**env, ps.ENV_JOBS: "1"})
    on, _ = ps.load_config({**env, ps.ENV_JOBS: "1", ps.ENV_AGY: "1"})
    _, errs_nojobs = ps.load_config({**env, ps.ENV_AGY: "1"})
    _, errs_bad = ps.load_config({**env, ps.ENV_JOBS: "1", ps.ENV_AGY: "yes"})
    check("MCP_AGY_ENABLED: unset -> off, 1 with jobs -> on, 1 without jobs / other values -> config error",
          ps.ENV_AGY == "MCP_AGY_ENABLED" and off is not None and not off.agy_enabled
          and on is not None and on.agy_enabled and not on.agy_auto_start
          and any(e.startswith(ps.ENV_AGY + ":") for e in errs_nojobs)
          and any(e.startswith(ps.ENV_AGY + ":") for e in errs_bad), (errs_nojobs, errs_bad))
    auto, errs_auto = ps.load_config({**env, ps.ENV_WORKSPACE: str(ws), ps.ENV_AGY: "1", ps.ENV_AGY_AUTO: "1"})
    _, errs_auto_nows = ps.load_config({**env, ps.ENV_JOBS: "1", ps.ENV_AGY: "1", ps.ENV_AGY_AUTO: "1"})
    _, errs_auto_noagy = ps.load_config({**env, ps.ENV_WORKSPACE: str(ws), ps.ENV_AGY_AUTO: "1"})
    _, errs_auto_bad = ps.load_config({**env, ps.ENV_WORKSPACE: str(ws), ps.ENV_AGY: "1", ps.ENV_AGY_AUTO: "on"})
    check("MCP_AGY_AUTO_START=1 needs MCP_AGY_ENABLED=1 and a workspace (otherwise config error); with both -> "
          "agy_auto_start",
          ps.ENV_AGY_AUTO == "MCP_AGY_AUTO_START" and auto is not None and auto.agy_auto_start and not errs_auto
          and any(e.startswith(ps.ENV_AGY_AUTO) for e in errs_auto_nows)
          and any(e.startswith(ps.ENV_AGY_AUTO) for e in errs_auto_noagy)
          and any(e.startswith(ps.ENV_AGY_AUTO) for e in errs_auto_bad), (errs_auto, errs_auto_nows, errs_auto_noagy))
    absolute, _ = ps.load_config({**env, ps.ENV_JOBS: "1", ps.ENV_AGY: "1", ps.ENV_AGY_PATH: str(tmp / "agy.exe")})
    _, errs_rel = ps.load_config({**env, ps.ENV_JOBS: "1", ps.ENV_AGY: "1", ps.ENV_AGY_PATH: r"bin\agy.exe"})
    unused, _ = ps.load_config({**env, ps.ENV_JOBS: "1", ps.ENV_AGY_PATH: r"bin\agy.exe"})
    check("MCP_AGY_PATH: an absolute path is accepted, a relative one is a config error when agy is enabled (not "
          "shown; ignored while agy is off)",
          ps.ENV_AGY_PATH == "MCP_AGY_PATH" and absolute is not None and absolute.agy_enabled
          and any(e.startswith(ps.ENV_AGY_PATH + ":") and "bin" not in e for e in errs_rel) and unused is not None,
          errs_rel)

    # --- PowerShell スクリプト (内容と、-AgyAutoStart だけを渡したときの拒否。どちらも何も登録・起動しない) ---------
    start_ps = (jobs.BASE_DIR / "start-public.ps1").read_text(encoding="utf-8-sig")
    auto_ps = (jobs.BASE_DIR / "autostart.ps1").read_text(encoding="utf-8-sig")
    check("start-public.ps1: [switch] $EnableAgy / $AgyAutoStart -> MCP_AGY_ENABLED / MCP_AGY_AUTO_START (saved and "
          "restored like the other MCP_* names); -EnableAgy also enables jobs; -AgyAutoStart requires -EnableAgy",
          "[switch] $EnableAgy" in start_ps and "[switch] $AgyAutoStart" in start_ps
          and re.search(r"MCP_AGY_ENABLED\s*=\s*\$agyFlag", start_ps) is not None
          and re.search(r"MCP_AGY_AUTO_START\s*=\s*\$agyAutoFlag", start_ps) is not None
          and "'MCP_AGY_ENABLED', 'MCP_AGY_AUTO_START'" in start_ps and "-or $EnableAgy)" in start_ps
          and "if ($AgyAutoStart -and -not $EnableAgy)" in start_ps and "MCP_AGY_PATH" in start_ps)
    check("autostart.ps1: [switch] $EnableAgy / $AgyAutoStart (-Install only) are passed to the task; "
          "-AgyAutoStart requires -EnableAgy",
          "[switch] $EnableAgy" in auto_ps and "[switch] $AgyAutoStart" in auto_ps
          and "$switchArgs += '-EnableAgy '" in auto_ps and "$switchArgs += '-AgyAutoStart '" in auto_ps
          and "if ($AgyAutoStart -and -not $EnableAgy)" in auto_ps and "$EnableAgy -or $AgyAutoStart" in auto_ps)
    powershell = str(Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0"
                     / "powershell.exe")

    def run_ps(script: str, *args: str) -> Tuple[Optional[int], str]:
        try:
            result = subprocess.run(
                [powershell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
                 str(jobs.BASE_DIR / script), *args],
                cwd=str(tmp), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                timeout=120, creationflags=jobs.CREATE_NO_WINDOW)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return None, repr(exc)
        return result.returncode, result.stdout.decode("utf-8", "replace")

    # どちらも最初の引数検査で止まる (タスクの登録・設定の復号・サーバの起動はしない)
    auto_code, auto_out = run_ps("autostart.ps1", "-Install", "-WorkspaceRoot", str(ws), "-AgyAutoStart")
    status_code, status_out = run_ps("autostart.ps1", "-Status", "-EnableAgy")
    start_code, start_out = run_ps("start-public.ps1", "-WorkspaceRoot", str(ws), "-AgyAutoStart")
    check("AgyAutoStart without EnableAgy is refused before anything happens: autostart.ps1 -Install ... "
          "-AgyAutoStart -> exit 2; autostart.ps1 -Status -EnableAgy -> exit 2 (-Install only); start-public.ps1 "
          "-AgyAutoStart -> error",
          auto_code == 2 and "-AgyAutoStart requires -EnableAgy" in auto_out
          and status_code == 2 and "can only be used with -Install" in status_out
          and start_code not in (None, 0) and "-AgyAutoStart requires -EnableAgy" in start_out,
          (auto_code, auto_out[-300:], status_code, status_out[-300:], start_code, start_out[-300:]))


def check_agy_jobs(tmp: Path, managers: List[jobs.JobManager]) -> None:
    """直接編集モードで agy のジョブを動かす (偽 agy が本番の agy_argv() の引数を受け取る): submit(engine="agy")・
    承認 (approval_default)・agy_auto_start・研究 (plan)・continue_from (--conversation <id>)・resume 失敗・
    エラー報告・handoff・model_list・公開サーバの tools/list / instructions / ログイン画面。"""
    import public_server as ps
    from public_setup import make_scrypt_hash

    fake_agy = tmp / "fake_session_agy.py"
    fake_agy.write_text(FAKE_SESSION_AGY, encoding="utf-8")
    fake_claude = tmp / "agy_fake_claude.py"
    fake_claude.write_text(FAKE_SESSION_CLAUDE, encoding="utf-8")
    claude = session_launcher(fake_claude, jobs.claude_argv)
    agy = session_launcher(fake_agy, jobs.agy_argv)

    def new_manager(name: str, **kw: Any) -> Tuple[jobs.JobManager, Path]:
        ws = tmp / f"{name}-ws"
        ws.mkdir()
        (ws / "notes.txt").write_text("start\n", encoding="utf-8")
        jm = jobs.JobManager(claude, root=tmp / name, poll_interval=0.05,
                             workspace_root=workspace.check_root(str(ws)), launchers={"agy": agy},
                             models_path=tmp / "models-absent.json", **kw)
        jm.prepare()
        managers.append(jm)  # 最後に shutdown してロックを解放する
        jm.start()
        return jm, ws

    def send(jm: jobs.JobManager, **args: Any) -> Tuple[str, bool, Dict[str, Any]]:
        payload, is_error = tool(jm, "job_submit", args)
        return str(payload.get("job_id") or ""), is_error, payload

    def finished(jm: jobs.JobManager, job_id: str) -> Tuple[Dict[str, Any], Dict[str, Any], List[str]]:
        info = wait_for(jm, job_id, jobs.TERMINAL)
        call = worker_call(info)
        return info, call, [str(a) for a in (call.get("argv") or [])]

    common = ["--print", "--input-format", "text", "--output-format", "json", "--disable-slash-commands"]

    # --- 既定 (approval_default=True): 直接編集モードでも承認待ち ---------------------------------------------------
    a, ws_a = new_manager("agy-approval")
    instruction = "EDIT notes.txt for agy"
    ja, erra, pa = send(a, instruction=instruction, engine="agy")
    time.sleep(0.3)
    waiting = get(a, ja)
    check("submit(engine='agy') in direct mode without agy_auto_start: pending, waits for local approval (message "
          "names engine 'agy'); defaults gemini-4-neon / high; agy enabled, auto-start only claude",
          not erra and pa.get("engine") == "agy" and pa.get("mode") == "edit" and pa.get("model") == "gemini-4-neon"
          and pa.get("effort") == "high" and waiting.get("state") == "pending" and bool(waiting.get("expires_at"))
          and "engine 'agy'" in str(pa.get("message")) and "approv" in str(pa.get("message"))
          and a.agy_enabled and not a.agy_auto_start and a.auto_start_engines == frozenset({"claude"})
          and not a.gpt_enabled and "engine" in (a.tool_arguments("job_submit") or (set(), set()))[1],
          (pa, waiting.get("state")))
    decide(a, ja)
    info_a, call_a, argv_a = finished(a, ja)
    rec_a = jobs.read_json(a.root / ja / "job.json") or {} if ja else {}
    sid_a = jobs.valid_session_id(rec_a.get("session_id"))
    check("approved agy edit job: argv = agy_argv (accept-edits + --sandbox, gemini-4-neon / high, no "
          "--conversation), stdin = direct preamble + instruction, the edit shows in the diff, report from "
          "parse_agy_output, conversation_id recorded as the session (resumable)",
          info_a.get("state") == "succeeded" and info_a.get("engine") == "agy"
          and argv_a == [*common, "--mode", "accept-edits", "--sandbox", "--model", "gemini-4-neon", "--effort", "high"]
          and call_a.get("stdin") == jobs.DIRECT_PREAMBLE + instruction
          and {"path": "notes.txt", "status": "modified"} in (info_a.get("changes") or [])
          and "edited by fake agy" in str(info_a.get("diff"))
          and (info_a.get("report") or {}).get("num_turns") == 2
          and (info_a.get("report") or {}).get("duration_ms") == 250
          and (info_a.get("report") or {}).get("models_used") == []
          and sid_a is not None and info_a.get("resumable") is True and "warnings" not in info_a,
          (info_a.get("state"), info_a.get("reason"), argv_a, rec_a.get("session_id")))

    # continue_from (同じエンジン) -> --conversation <conversation_id>
    jb, errb, pb = send(a, instruction="EDIT follow-up for agy", continue_from=ja)
    decide(a, jb)
    info_b, _, argv_b = finished(a, jb)
    rec_b = jobs.read_json(a.root / jb / "job.json") or {} if jb else {}
    check("continue_from an agy job (engine / mode inherited) -> resume: argv ends with --conversation <the recorded "
          "conversation_id>; the same id stays recorded",
          not errb and pb.get("engine") == "agy" and pb.get("mode") == "edit" and pb.get("continuation") == "resume"
          and info_b.get("state") == "succeeded" and sid_a is not None and argv_b[-2:] == ["--conversation", sid_a]
          and argv_b.count("--conversation") == 1 and rec_b.get("session_id") == sid_a,
          (pb, info_b.get("state"), info_b.get("reason"), argv_b))

    # Python API の submit(engine="agy", mode="research") -> --mode plan (書き込みなし)
    before = (ws_a / "notes.txt").read_bytes()
    res = a.submit("EDIT INVESTIGATE notes.txt", engine="agy", mode="research")
    pc = json.loads(res["content"][0]["text"])
    jc = str(pc.get("job_id") or "")
    decide(a, jc)
    info_c, call_c, argv_c = finished(a, jc)
    check("JobManager.submit(engine='agy', mode='research'): --mode plan without --sandbox / accept-edits, agy "
          "research preamble, no diff, the workspace is unchanged, the note names the Antigravity CLI",
          not res.get("isError") and pc.get("engine") == "agy" and pc.get("mode") == "research"
          and info_c.get("state") == "succeeded"
          and argv_c == [*common, "--mode", "plan", "--model", "gemini-4-neon", "--effort", "high"]
          and call_c.get("stdin") == jobs.AGY_RESEARCH_PREAMBLE + "EDIT INVESTIGATE notes.txt"
          and "diff" not in info_c and "changes" not in info_c and (ws_a / "notes.txt").read_bytes() == before
          and "Antigravity CLI" in str(info_c.get("note")),
          (pc, info_c.get("state"), info_c.get("reason"), argv_c))

    # --- agy_auto_start=True (MCP_AGY_AUTO_START=1): 承認なしで自動開始 --------------------------------------------
    b, ws_b = new_manager("agy-auto", agy_auto_start=True)
    jx, errx, px = send(b, instruction="EDIT auto agy", engine="agy", model="neon", effort="medium")
    info_x, _, argv_x = finished(b, jx)
    check("agy_auto_start=True: auto_start_engines {claude, agy}; an agy job starts without approval (no expiry), "
          "alias neon -> gemini-4-neon, effort medium",
          b.agy_auto_start and b.auto_start_engines == frozenset({"claude", "agy"}) and not errx
          and "starts automatically" in str(px.get("message")) and px.get("expires_at") is None
          and px.get("model") == "gemini-4-neon" and info_x.get("state") == "succeeded"
          and opt(argv_x, "--model") == "gemini-4-neon" and opt(argv_x, "--effort") == "medium",
          (px, info_x.get("state"), info_x.get("reason"), argv_x))
    jy, _, py = send(b, instruction="AGYERROR please", engine="agy", model="pro")
    info_y, _, _ = finished(b, jy)
    jz, _, _ = send(b, instruction="AGYEXIT please", engine="agy")
    info_z, _, _ = finished(b, jz)
    check("agy status != SUCCESS (exit 0) -> failed cli_reported_error with the error text in the report; status "
          "SUCCESS but exit != 0 -> failed cli_failed; model alias 'pro' -> gemini-3.5-pro",
          py.get("model") == "gemini-3.5-pro" and info_y.get("state") == "failed"
          and info_y.get("reason") == "cli_reported_error"
          and "[Antigravity error] model overloaded" in str((info_y.get("report") or {}).get("result"))
          and (info_y.get("report") or {}).get("is_error") is True
          and info_z.get("state") == "failed" and info_z.get("reason") == "cli_failed",
          (info_y.get("state"), info_y.get("reason"), info_z.get("state"), info_z.get("reason")))
    jr, _, pr = send(b, instruction="NOCONV continue", continue_from=jx)
    info_r, _, _ = finished(b, jr)
    rec_r = jobs.read_json(b.root / jr / "job.json") or {} if jr else {}
    check("resuming an agy conversation that the CLI cannot find -> failed resume_failed (no automatic new "
          "conversation; the session is not recorded)",
          pr.get("continuation") == "resume" and info_r.get("state") == "failed"
          and info_r.get("reason") == "resume_failed" and rec_r.get("session_id") is None,
          (pr, info_r.get("state"), info_r.get("reason")))
    jh, errh, ph = send(b, instruction="summarize the agy work", continue_from=jx, engine="claude")
    info_h, call_h, _ = finished(b, jh)
    stdin_h = str(call_h.get("stdin") or "")
    check("continue_from an agy job with engine 'claude' -> handoff whose record names engine agy",
          not errh and ph.get("continuation") == "handoff" and info_h.get("state") == "succeeded"
          and "(engine: agy, mode: edit" in stdin_h and stdin_h.endswith(jobs.DIRECT_PREAMBLE + "summarize the agy work"),
          (ph, info_h.get("state"), stdin_h[:200]))
    wrong = [send(b, instruction="x", engine="agy", model="opus"), send(b, instruction="x", model="neon")]
    listed = tool(b, "model_list", {})[0].get("engines") or {}
    check("model names across engines are refused (agy + opus -> claude; claude + neon -> agy); model_list shows "
          "claude and agy (not gpt) with the agy defaults and models",
          wrong[0][1] and wrong[0][2].get("error") == "model_wrong_engine" and wrong[0][2].get("model_engine") == "claude"
          and wrong[1][1] and wrong[1][2].get("error") == "model_wrong_engine" and wrong[1][2].get("model_engine") == "agy"
          and list(listed) == ["claude", "agy"]
          and listed["agy"] == {"defaults": {"edit": {"model": "gemini-4-neon", "effort": "high"},
                                             "research": {"model": "gemini-4-neon", "effort": "high"}},
                                "models": [{"id": "gemini-4-neon", "aliases": ["neon"]},
                                           {"id": "gemini-3.5-pro", "aliases": ["pro"]}]},
          ([w[2] for w in wrong], listed.get("agy")))

    # --- 公開サーバ: tools/list の engine・instructions・ログイン画面 (ランナーは起動しない) ---------------------------
    base = "https://bridge.selftest.invalid"
    client_id = "selftest-client"
    redirect = "https://oauth-redirect.googleusercontent.com/r/selftest-dummy-id"
    cfg, _ = ps.load_config({
        ps.ENV_BASE_URL: base, ps.ENV_CLIENT_ID: client_id,
        ps.ENV_CLIENT_SECRET_SHA256: hashlib.sha256(secrets.token_urlsafe(32).encode()).hexdigest(),
        ps.ENV_REDIRECT_URIS: redirect, ps.ENV_PASSWORD: make_scrypt_hash(secrets.token_urlsafe(16), n=2**14),
        ps.ENV_JOBS: "1", ps.ENV_AGY: "1",
    })
    ws_http = tmp / "agy-http-ws"
    ws_http.mkdir()
    jm = jobs.JobManager(NeverLauncher(), root=tmp / "agy-http", workspace_root=workspace.check_root(str(ws_http)),
                         launchers={"agy": NeverLauncher()}, models_path=tmp / "models-absent.json")
    methods = ps._mcp_methods(jm)
    _, listed_tools = core.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, methods)
    tools_by_name = {t["name"]: t for t in (listed_tools or {}).get("result", {}).get("tools", [])}
    engine_schema = (tools_by_name.get("job_submit") or {}).get("inputSchema", {}).get("properties", {}).get("engine")
    _, init = core.handle_message({"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "selftest", "version": "0"}}},
        methods)
    instructions = str((init or {}).get("result", {}).get("instructions", ""))
    check("public server with agy (no GPT): job_submit engine enum [claude, agy]; instructions explain engine 'agy', "
          "research in plan mode, the agy defaults and that agy jobs wait for approval",
          (engine_schema or {}).get("enum") == ["claude", "agy"] and "engine 'agy'" in instructions
          and "plan mode" in instructions and "agy edit gemini-4-neon / high" in instructions
          and "'agy' jobs (edit and research) wait for the operator's approval" in instructions
          and "'gpt'" not in instructions, (engine_schema, instructions[-600:]))
    app = ps.create_app(cfg, access_log=False, job_manager=jm) if cfg is not None else None
    page = b""
    if app is not None:
        r = app.test_client().get("/oauth/authorize", base_url=base, query_string={
            "response_type": "code", "client_id": client_id, "redirect_uri": redirect, "state": "s",
            "code_challenge": "A" * 43, "code_challenge_method": "S256"})
        page = r.data if r.status_code == 200 else b""
    rt = ps._rt() if app is not None else None
    check("login page and runtime with agy: names engine=agy (Antigravity CLI) and that agy jobs start after the "
          "operator's approval; Runtime.agy_enabled, not agy_auto_start; the runner is not started",
          rt is not None and rt.agy_enabled and not rt.agy_auto_start and not rt.gpt_enabled
          and "engine=agy".encode() in page and "Antigravity CLI".encode() in page
          and "agy のジョブは、このホストでの運用者の承認後に開始します".encode() in page
          and not jm.runner_started, (rt.agy_enabled if rt else None, len(page)))


def check_agy_engine(tmp: Path, managers: List[jobs.JobManager]) -> None:
    check_agy_static(tmp)
    check_agy_config(tmp)
    check_agy_jobs(tmp, managers)


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
    if sys.platform != "win32":
        print("jobs_selftest.py requires Windows (Job Objects).")
        return 1
    tmp = Path(tempfile.mkdtemp(prefix="jobs-selftest-"))
    saved_env = {name: os.environ.get(name) for name in CANARY_ENV}
    managers: List[jobs.JobManager] = []
    log = io.StringIO()
    try:
        os.environ.update(CANARY_ENV)
        fake = tmp / "fake_cli.py"
        fake.write_text(FAKE_CLI, encoding="utf-8")
        launcher = jobs.SubprocessLauncher([sys.executable, "-I", str(fake)], jobs.build_child_env(os.environ))
        with contextlib.redirect_stderr(log):
            try:
                check_static()
                check_cli_lookup(tmp)
                check_public_integration(tmp, managers)
                run_scenarios(tmp, launcher, managers)
                check_direct_features(tmp, managers)
                check_wait_and_schedule(tmp, managers)
                check_labels(tmp, managers)
                check_direct_post_checks(tmp, managers)
                check_revert(tmp, managers)
                check_notifications(tmp, managers)
                check_engine_specs(tmp, managers)
                check_agy_engine(tmp, managers)
            finally:
                for jm in managers:
                    with contextlib.suppress(Exception):
                        jm.shutdown(timeout=60)
    finally:
        for name, value in saved_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        shutil.rmtree(tmp, ignore_errors=True)

    passed = sum(_results)
    print(f"\n{passed}/{len(_results)} passed")
    if not all(_results):
        print("\n--- jobs log (stderr, last part) ---")
        print(log.getvalue()[-6000:])
    return 0 if all(_results) else 1


if __name__ == "__main__":
    sys.exit(main())
