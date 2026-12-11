#!/usr/bin/env python3
"""GPT ワーカー (engine="gpt"、Codex CLI) の自己テスト。

* 実際の Codex CLI は起動しない。Python で書いた偽 Codex (codex exec --json と同じ JSONL を出す) を、
  本番と同じ SubprocessLauncher (Job Object・一時停止起動・stdin・出力上限) 経由で動かす。
* 作業はすべて一時フォルダで行う。実際の .jobs・作業フォルダ・実設定・実シークレットには触れない。
* Windows 専用。

usage: python gpt_selftest.py
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import io
import json
import os
import secrets
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import jobs
import server as core
import workspace

_results: List[bool] = []


def check(name: str, ok: Any, detail: Any = None) -> None:
    _results.append(bool(ok))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + ("" if ok or detail is None else f" -> {detail}"), flush=True)


# 偽 Codex。stdin の指示文のキーワードで動作を変え、codex exec --json と同じ形のイベントを 1 行ずつ出す。
# argv_builder 付きのランチャーでは codex_argv() と同じ引数 (実行ファイルを除く) を受け取る:
#   新規 exec ... - は新しい thread_id、継続 exec resume ... <thread_id> - はその thread_id で thread.started を出す。
FAKE_CODEX = r'''
import json, os, sys, time, uuid
text = sys.stdin.buffer.read().decode("utf-8")
argv = sys.argv[1:]
def emit(obj):  # 本物と同じく UTF-8 で出す (コンソールのコードページに依存しない)
    sys.stdout.buffer.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()
if "GARBAGE" in text:
    sys.stdout.buffer.write(b"this is not json\n")
    sys.exit(0)
resume = argv[:2] == ["exec", "resume"]
if resume and "RESUMEFAIL" in text:  # 再開できない (セッションが見つからない) 場合を模す
    emit({"type": "error", "message": "no rollout found for thread"})
    sys.exit(1)
thread = argv[-2] if resume and len(argv) >= 4 else str(uuid.uuid4())
emit({"type": "thread.started", "thread_id": thread})
emit({"type": "turn.started"})
if "LIMIT" in text:
    msg = "You’ve hit your usage limit. Try again at 5:11 PM."
    emit({"type": "error", "message": msg})
    emit({"type": "turn.failed", "error": {"message": msg}})
    sys.exit(1)
if "NOTURN" in text:
    sys.exit(0)
if "RETRY" in text:
    emit({"type": "error", "message": "Reconnecting... 1/5"})
if "EDIT" in text:
    with open("sample.txt", "a", encoding="utf-8", newline="\n") as f:
        f.write("line added by fake codex in " + os.getcwd() + "\n")
emit({"type": "item.completed", "item": {"id": "item_1", "type": "command_execution",
      "command": "python -m pytest -q", "aggregated_output": "1 passed", "exit_code": 0, "status": "completed"}})
if "SLOW" in text:  # 途中経過を出して待つ (自己テストが job_get の progress を見てから job_cancel で止める)
    emit({"type": "item.completed", "item": {"id": "item_p", "type": "agent_message",
          "text": "working in " + os.getcwd() + " " + "x" * 1000}})
    time.sleep(60)
message = "fake codex finished"
if "INFO" in text:
    message = json.dumps({"env": sorted(os.environ), "cwd": os.path.basename(os.getcwd()), "instruction": text,
                          "argv": argv, "thread_id": thread})
emit({"type": "item.completed", "item": {"id": "item_2", "type": "agent_message", "text": message}})
emit({"type": "turn.completed", "usage": {"input_tokens": 1, "cached_input_tokens": 0, "output_tokens": 1}})
'''

# 偽 Claude (engine 省略時に Claude 側が動くことの確認用。claude --output-format json の形)
FAKE_CLAUDE = r'''
import json, sys
sys.stdin.buffer.read()
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "num_turns": 1, "duration_ms": 5,
                  "result": "fake claude finished", "modelUsage": {"claude-opus-5-5": {}}}))
'''

CANARY_ENV = {"MCP_OAUTH_CLIENT_SECRET_SHA256": "selftest-canary", "OPENAI_API_KEY": "selftest-canary"}


def tool(jm: jobs.JobManager, name: str, args: Any) -> Tuple[Dict[str, Any], bool]:
    res = jm.call_tool(name, args)
    return json.loads(res["content"][0]["text"]), bool(res.get("isError"))


def get(jm: jobs.JobManager, job_id: str) -> Dict[str, Any]:
    """job_get の全文。直接編集モードの MCP は既定で要約を返すので detail="full" を明示する
    (dummy モードの job_get は detail を受け付けない)。"""
    args: Dict[str, Any] = {"job_id": job_id}
    if jm.workspace_root is not None:
        args["detail"] = "full"
    return tool(jm, "job_get", args)[0] if job_id else {}


def decide(jm: jobs.JobManager, job_id: str) -> None:
    rec = jobs.read_json(jm.root / job_id / "job.json") or {}
    jobs.write_decision(jm.root / job_id, job_id, "approve", str(rec.get("instruction_sha256")))


def wait_for(jm: jobs.JobManager, job_id: str, timeout: float = 60.0) -> Dict[str, Any]:
    deadline = time.time() + timeout
    info = get(jm, job_id)
    while job_id and info.get("state") not in jobs.TERMINAL and time.time() < deadline:
        time.sleep(0.1)
        info = get(jm, job_id)
    return info


def invalid_params(fn: Callable[[], Any]) -> bool:
    try:
        fn()
    except core.JsonRpcError as exc:
        return exc.code == core.INVALID_PARAMS
    return False


def failure(fn: Callable[[], Any]) -> Optional[str]:
    """fn が JobFailure を投げたらその理由コード、投げなければ None。"""
    try:
        fn()
    except jobs.JobFailure as exc:
        return str(exc.args[0]) if exc.args else ""
    return None


def c_values(argv: List[str]) -> List[str]:
    """argv の -c の値 (設定の上書き) の一覧。"""
    return [argv[i + 1] for i, arg in enumerate(argv[:-1]) if arg == "-c"]


def after(argv: List[str], flag: str) -> Optional[str]:
    return argv[argv.index(flag) + 1] if flag in argv and argv.index(flag) + 1 < len(argv) else None


def info_result(info: Dict[str, Any]) -> Dict[str, Any]:
    """INFO を含む指示で偽 Codex が返した JSON (レポート本文の先頭部分)。"""
    text = str((info.get("report") or {}).get("result") or "")
    try:
        data = json.loads(text.split("\n\n---\n")[0])
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def fake_codex_argv(script: str, task: str, session_id: Optional[str], resume: bool,
                    model: Optional[str], effort: Optional[str]) -> List[str]:
    """本番の argv_builder と同じ codex_argv() で引数を組み、実行ファイルだけ偽 Codex に差し替える。"""
    real = jobs.codex_argv("codex.exe", task, session_id, resume, model, effort)
    return [sys.executable, "-I", script, *real[1:]]


class NeverLauncher:
    def start(self, cwd: Path, stdin_data: bytes) -> Any:
        raise RuntimeError("the runner must not run in this test")


# ---------------------------------------------------------------------------

def check_static() -> None:
    args = list(jobs.CODEX_ARGS)
    cvals = c_values(args)
    check("codex argv is fixed: exec, user config / rules ignored, JSON events, prompt from stdin, "
          "sessions kept for continue_from (no --ephemeral)",
          args[0] == "exec" and args[1] != "resume" and args[-1] == "-"
          and {"--ignore-user-config", "--ignore-rules", "--json", "--skip-git-repo-check"} <= set(args)
          and "--ephemeral" not in args, args)
    check("codex argv: -c sandbox_mode=\"workspace-write\", -c network_access=false, approval never, "
          "default model gpt-6.1-sol / effort high",
          'sandbox_mode="workspace-write"' in cvals and "sandbox_workspace_write.network_access=false" in cvals
          and "--sandbox" not in args and after(args, "--model") == jobs.CODEX_MODEL == "gpt-6.1-sol"
          and args.count("--model") == 1 and 'approval_policy="never"' in cvals
          and 'model_reasoning_effort="high"' in cvals and 'web_search="live"' not in cvals, args)
    research = jobs.codex_argv("codex.exe", jobs.TASK_RESEARCH, None, False)
    rvals = c_values(research)
    check("codex argv research: -c sandbox_mode=\"read-only\" + -c web_search=\"live\", no workspace-write / "
          "network setting, new session",
          research[:2] == ["codex.exe", "exec"] and research[2] != "resume" and research[-1] == "-"
          and 'sandbox_mode="read-only"' in rvals and 'web_search="live"' in rvals
          and not any("workspace-write" in v or "network_access" in v for v in rvals)
          and after(research, "--model") == jobs.CODEX_RESEARCH_MODEL and "--ephemeral" not in research, research)
    sid = "0123abcd-4567-89ef-0123-456789abcdef"
    resumed = jobs.codex_argv("codex.exe", jobs.TASK_EDIT, sid, True)
    check("codex argv continue_from: 'exec resume <same args> <thread_id> -'; a missing / non-UUID thread_id "
          "is refused (resume_failed)",
          resumed[:3] == ["codex.exe", "exec", "resume"] and resumed[-2:] == [sid, "-"]
          and resumed[3:-2] == args[1:-1]
          and failure(lambda: jobs.codex_argv("codex.exe", jobs.TASK_EDIT, "x; --remote", True)) == "resume_failed"
          and failure(lambda: jobs.codex_argv("codex.exe", jobs.TASK_EDIT, None, True)) == "resume_failed", resumed)
    banned = ("--trust", "--dangerously-bypass-approvals-and-sandbox", "--dangerously-bypass-hook-trust",
              "danger-full-access", "--add-dir", "--remote", "--oss", "-C", "--cd", "--profile", "-p")
    check("codex argv has no trust / bypass / extra dirs / remote / cwd override (edit, research, resume)",
          not any(set(banned) & set(a) for a in (args, research, resumed)), (args, research, resumed))

    env = jobs.build_child_env({"PATH": "x", "USERPROFILE": "y", "CODEX_HOME": "z", "OPENAI_API_KEY": "k",
                                "CODEX_API_KEY": "k", "MCP_GPT_ENABLED": "1"})
    check("child env keeps CODEX_HOME but drops API keys and MCP_*",
          env.get("CODEX_HOME") == "z" and "OPENAI_API_KEY" not in env and "CODEX_API_KEY" not in env
          and not any(k.startswith("MCP_") for k in env), sorted(env))

    plain_dummy = {t["name"]: t for t in jobs.job_tools(False)}
    plain_direct = {t["name"]: t for t in jobs.job_tools(True)}
    gpt = {t["name"]: t for t in jobs.job_tools(True, gpt=True)}
    dummy_gpt = {t["name"]: t for t in jobs.job_tools(False, gpt=True)}
    schema = gpt["job_submit"]["inputSchema"]
    props = schema["properties"]
    check("dummy mode without GPT: the job_submit schema is unchanged (instruction only)",
          set(plain_dummy["job_submit"]["inputSchema"]["properties"]) == {"instruction"})
    check("dummy mode with GPT: job_submit takes instruction + engine only (no mode/continue_from/model/effort)",
          set(dummy_gpt["job_submit"]["inputSchema"]["properties"]) == {"instruction", "engine"})
    check("direct mode without GPT: job_submit adds mode / continue_from / model / effort / timeout_min / wait_sec / "
          "label, but no engine",
          set(plain_direct["job_submit"]["inputSchema"]["properties"])
          == {"instruction", "mode", "continue_from", "model", "effort", "timeout_min", "wait_sec", "label"})
    check("label is direct-mode only: dummy job_submit / job_list (with or without GPT) have no label; direct "
          "job_list and job_wait take it",
          all("label" not in tools[name]["inputSchema"]["properties"]
              for tools in (plain_dummy, dummy_gpt) for name in ("job_submit", "job_list"))
          and all("label" in tools[name]["inputSchema"]["properties"]
                  for tools in (plain_direct, gpt) for name in ("job_list", "job_wait")))
    check("direct-mode job tools (with and without GPT) end with job_wait + job_revert + model_list; dummy mode has "
          "none of them",
          list(gpt) == list(plain_direct) == ["job_submit", "job_get", "job_cancel", "job_list", "job_wait",
                                              "job_revert", "model_list"]
          and list(dummy_gpt) == list(plain_dummy) == ["job_submit", "job_get", "job_cancel", "job_list"],
          (list(gpt), list(dummy_gpt)))
    check("direct mode with GPT: tool descriptions show the GPT defaults from the model table",
          "gpt edit gpt-6.1-sol / high" in gpt["job_submit"]["description"]
          and "gpt research gpt-6-luna / xhigh" in props["model"]["description"]
          and "gpt edit" not in plain_direct["job_submit"]["description"], props["model"]["description"])
    check("direct mode with GPT: job_submit takes instruction + optional engine / mode / continue_from / model / "
          "effort / timeout_min (1-60) / wait_sec / label (1-40, no pattern); still no path/cwd/argv/env",
          set(props) == {"instruction", "engine", "mode", "continue_from", "model", "effort", "timeout_min",
                         "wait_sec", "label"}
          and props["label"].get("type") == "string" and props["label"].get("minLength") == 1
          and props["label"].get("maxLength") == jobs.LABEL_MAX_CHARS and "pattern" not in props["label"]
          and props["timeout_min"].get("type") == "integer" and props["timeout_min"].get("minimum") == 1
          and props["timeout_min"].get("maximum") == jobs.TIMEOUT_MIN_MAX == 60
          and schema["required"] == ["instruction"] and props["engine"]["enum"] == ["claude", "gpt"]
          and props["mode"]["enum"] == ["edit", "research"]
          and props["continue_from"].get("pattern") == "^[0-9a-f]{32}$"
          and props["model"].get("pattern") == jobs.MODEL_PATTERN and props["effort"]["enum"] == list(jobs.EFFORTS)
          and schema.get("additionalProperties") is False, schema)
    check("direct mode with GPT: description explains GPT research (read-only sandbox, web search)",
          "research" in gpt["job_submit"]["description"] and "read-only" in gpt["job_submit"]["description"]
          and "web" in gpt["job_submit"]["description"])
    check("tool descriptions mention the engine choice (direct and dummy modes)",
          "engine" in gpt["job_submit"]["description"] and "engine" in dummy_gpt["job_submit"]["description"]
          and "Claude Code edits a fresh copy" not in dummy_gpt["job_submit"]["description"])
    check("JOB_TOOLS constant itself is not modified", "engine" not in jobs.JOB_TOOLS[0]["inputSchema"]["properties"])
    auto = {t["name"]: t for t in jobs.job_tools(True, gpt=True, gpt_auto_start=True)}
    check("direct mode description says GPT jobs wait for approval (and not when gpt_auto_start)",
          "wait" in gpt["job_submit"]["description"] and "approve" in gpt["job_submit"]["description"]
          and "Exception" not in auto["job_submit"]["description"])

    ok = jobs.parse_codex_output(b'{"type":"error","message":"Reconnecting... 1/5"}\n'
                                 b'{"type":"item.completed","item":{"type":"agent_message","text":"done"}}\n'
                                 b'{"type":"turn.completed","usage":{}}\n')
    check("parse_codex_output: a transient error event followed by turn.completed is a success",
          ok is not None and not ok["is_error"] and ok["result"] == "done" and ok["subtype"] == "success", ok)
    check("parse_codex_output: no JSON events -> None (cli_output_invalid)",
          jobs.parse_codex_output(b"plain text\n") is None and jobs.parse_codex_output(b"\xff\xfe") is None)
    mixed = jobs.parse_codex_output(b'{"type":"item.completed","item":{"type":"agent_message","text":"ok \xff"}}\n'
                                    b'{"type":"turn.completed"}\n')
    check("parse_codex_output: an undecodable byte is replaced, the rest still parses",
          mixed is not None and not mixed["is_error"] and mixed["result"].startswith("ok "), mixed)
    tid = "0123abcd-4567-89ef-0123-456789abcdef"
    sess = jobs.parse_codex_output(('{"type":"thread.started","thread_id":"%s"}\n{"type":"turn.completed"}\n'
                                    % tid).encode())
    bad_sess = jobs.parse_codex_output(b'{"type":"thread.started","thread_id":"--remote x"}\n'
                                       b'{"type":"turn.completed"}\n')
    check("parse_codex_output: thread.started thread_id becomes session_id only when it is a UUID",
          sess is not None and sess.get("session_id") == tid and bad_sess is not None
          and bad_sess.get("session_id") is None, (sess, bad_sess))
    prog = jobs.codex_progress(b'{"type":"thread.started","thread_id":"x"}\n'
                               b'{"type":"item.completed","item":{"type":"command_execution","command":"ls"}}\n'
                               b'{"type":"item.completed","item":{"type":"agent_message","text":"half way"}}\n'
                               b'{"type":"item.comp')
    check("codex_progress: counts complete events / commands, keeps the latest message, ignores a partial line",
          prog == {"events": 3, "commands_run": 1, "last_message": "half way"}, prog)


def check_codex_lookup(tmp: Path) -> None:
    """codex_executable(): MCP_CODEX_PATH → 既定の場所 (CODEX_HOME / %USERPROFILE%\\.codex の検証済みの版。
    自動更新される 'current' ではない) → PATH 上の codex。実際の Codex CLI は起動しない。"""
    from jobs_selftest import patched_env

    root = tmp / "codex-lookup"
    home = root / "codex-home"
    pinned = home / "packages" / "standalone" / "releases" / jobs.CODEX_RELEASE_DIR / "bin" / "codex.exe"
    pinned.parent.mkdir(parents=True)
    pinned.write_bytes(b"pinned release\n")
    empty_home = root / "codex-home-empty"
    empty_home.mkdir()
    on_path = root / "path"
    on_path.mkdir()
    (on_path / "codex.exe").write_bytes(b"on PATH\n")
    empty_path = root / "path-empty"
    empty_path.mkdir()
    custom = root / "custom" / "codex.exe"
    profile = root / "profile"

    def lookup(**env: Optional[str]) -> Any:
        with patched_env(**env):
            try:
                return jobs.codex_executable()
            except jobs.JobSetupError as exc:
                return exc

    explicit = lookup(MCP_CODEX_PATH=str(custom), CODEX_HOME=str(home), PATH=str(on_path))
    relative = lookup(MCP_CODEX_PATH=r"bin\codex.exe", CODEX_HOME=str(home), PATH=str(on_path))
    check("MCP_CODEX_PATH wins over the pinned release and PATH; a relative path is refused",
          explicit == custom and isinstance(relative, jobs.JobSetupError) and "MCP_CODEX_PATH" in str(relative),
          (explicit, relative))
    by_default = lookup(MCP_CODEX_PATH=None, CODEX_HOME=str(home), PATH=str(on_path))
    check("without MCP_CODEX_PATH: the pinned release under CODEX_HOME (not the auto-updated 'current' link), "
          "even if codex is also on PATH",
          isinstance(by_default, Path) and by_default == pinned and jobs.CODEX_RELEASE_DIR in by_default.parts
          and "current" not in by_default.parts, by_default)
    by_path = lookup(MCP_CODEX_PATH=None, CODEX_HOME=str(empty_home), PATH=str(on_path))
    profile_default = lookup(MCP_CODEX_PATH=None, CODEX_HOME=None, USERPROFILE=str(profile), PATH=str(empty_path))
    nothing = lookup(MCP_CODEX_PATH=None, CODEX_HOME=None, USERPROFILE=None, PATH=str(empty_path))
    check("pinned release missing: codex on PATH is used; nothing found: the (missing) pinned path under "
          "%USERPROFILE%\\.codex, reported later as not found, or without CODEX_HOME / USERPROFILE a JobSetupError "
          "naming MCP_CODEX_PATH",
          by_path == on_path / "codex.exe"
          and profile_default == profile / ".codex" / "packages" / "standalone" / "releases" / jobs.CODEX_RELEASE_DIR
          / "bin" / "codex.exe"
          and isinstance(nothing, jobs.JobSetupError) and "MCP_CODEX_PATH" in str(nothing),
          (by_path, profile_default, nothing))


def check_config() -> None:
    import public_server as ps
    from public_setup import make_scrypt_hash

    env = {
        ps.ENV_BASE_URL: "https://bridge.selftest.invalid", ps.ENV_CLIENT_ID: "selftest-client",
        ps.ENV_CLIENT_SECRET_SHA256: hashlib.sha256(secrets.token_urlsafe(32).encode()).hexdigest(),
        ps.ENV_REDIRECT_URIS: "https://oauth-redirect.googleusercontent.com/r/selftest-dummy-id",
        ps.ENV_PASSWORD: make_scrypt_hash(secrets.token_urlsafe(16), n=2**14),
    }
    off, _ = ps.load_config({**env, ps.ENV_JOBS: "1"})
    on, _ = ps.load_config({**env, ps.ENV_JOBS: "1", ps.ENV_GPT: "1"})
    _, errs_nojobs = ps.load_config({**env, ps.ENV_GPT: "1"})
    _, errs_bad = ps.load_config({**env, ps.ENV_JOBS: "1", ps.ENV_GPT: "yes"})
    check("MCP_GPT_ENABLED: unset -> off, 1 with jobs -> on, 1 without jobs / other values -> config error",
          off is not None and not off.gpt_enabled and on is not None and on.gpt_enabled
          and any(e.startswith(ps.ENV_GPT) for e in errs_nojobs) and any(e.startswith(ps.ENV_GPT) for e in errs_bad),
          (errs_nojobs, errs_bad))
    _, errs_auto_nows = ps.load_config({**env, ps.ENV_JOBS: "1", ps.ENV_GPT: "1", ps.ENV_GPT_AUTO: "1"})
    _, errs_auto_nogpt = ps.load_config({**env, ps.ENV_JOBS: "1", ps.ENV_GPT_AUTO: "1"})
    check("MCP_GPT_AUTO_START=1 needs MCP_GPT_ENABLED=1 and a workspace (otherwise config error); default off",
          on is not None and not on.gpt_auto_start
          and any(e.startswith(ps.ENV_GPT_AUTO) for e in errs_auto_nows)
          and any(e.startswith(ps.ENV_GPT_AUTO) for e in errs_auto_nogpt), (errs_auto_nows, errs_auto_nogpt))


def check_jobs(tmp: Path, claude: jobs.SubprocessLauncher, gpt: jobs.SubprocessLauncher,
               managers: List[jobs.JobManager]) -> None:
    def new_manager(name: str, with_gpt: bool = True, **kw: Any) -> jobs.JobManager:
        kw.setdefault("models_path", tmp / "models-absent.json")  # 実際の models.json の有無に左右されない
        jm = jobs.JobManager(claude, root=tmp / name, poll_interval=0.05, gpt_launcher=gpt if with_gpt else None, **kw)
        jm.prepare()
        managers.append(jm)
        jm.start()
        return jm

    # --- GPT 無効のマネージャは engine を受け付けない -----------------------------------
    plain = new_manager("plain", with_gpt=False)
    check("GPT disabled: job_submit with engine is rejected (extra argument), submit(engine='gpt') too",
          invalid_params(lambda: plain.call_tool("job_submit", {"instruction": "x", "engine": "gpt"}))
          and invalid_params(lambda: plain.call_tool("job_submit", {"instruction": "x", "engine": "claude"}))
          and invalid_params(lambda: plain.submit("x", "gpt")) and not plain.gpt_enabled)

    # --- ダミーモード: 承認 → GPT が編集 ---------------------------------------------
    m = new_manager("dummy")
    bad = [{"instruction": "x", "engine": "codex"}, {"instruction": "x", "engine": 1},
           {"instruction": "x", "engine": None}, {"instruction": "x", "engine": "gpt", "model": "o3"},
           {"engine": "gpt"}]
    check("GPT enabled: unknown / non-string engine, extra args and missing instruction are rejected",
          all(invalid_params(lambda a=a: m.call_tool("job_submit", a)) for a in bad))
    instruction = "EDIT INFO 日本語の指示"
    payload, is_error = tool(m, "job_submit", {"instruction": instruction, "engine": "gpt"})
    j1 = str(payload.get("job_id") or "")
    check("job_submit engine=gpt -> pending, response names the engine",
          not is_error and payload.get("engine") == "gpt" and payload.get("state") == "pending", payload)
    time.sleep(0.3)
    check("GPT job still needs the local approval in dummy mode", get(m, j1).get("state") == "pending")
    decide(m, j1)
    info = wait_for(m, j1)
    report = info.get("report") or {}
    text = str(report.get("result") or "")
    check("approved GPT job -> succeeded, job_get shows engine=gpt",
          info.get("state") == "succeeded" and info.get("engine") == "gpt", (info.get("state"), info.get("reason")))
    try:
        result = json.loads(text.split("\n\n---\n")[0])
    except ValueError:
        result = {}
    check("codex got the fixed preamble + exact instruction on stdin and ran in the job's work folder",
          result.get("instruction") == jobs.WORKER_PREAMBLE + instruction and result.get("cwd") == "work",
          result.get("cwd"))
    names = [str(n).upper() for n in result.get("env", [])]
    check("codex env has no MCP_* / API keys (gateway canaries not inherited)",
          bool(names) and not any(n.startswith("MCP_") or "API_KEY" in n for n in names), names)
    check("report: success from the JSONL events, lists the commands the worker ran",
          report.get("subtype") == "success" and report.get("is_error") is False
          and "Commands run by the worker" in text and "pytest" in text, report)
    check("gateway diff shows the GPT edit with the work path redacted",
          "+line added by fake codex in <work>" in str(info.get("diff"))
          and {"path": "sample.txt", "status": "modified"} in (info.get("changes") or []), info.get("changes"))
    rec = jobs.read_json(m.root / j1 / "job.json") or {}
    check("job.json records engine=gpt and no internal helper fields",
          rec.get("engine") == "gpt" and "_result_text" not in rec, sorted(rec))

    # --- engine 省略 = Claude -------------------------------------------------------
    payload, _ = tool(m, "job_submit", {"instruction": "EDIT default engine"})
    j2 = str(payload.get("job_id") or "")
    decide(m, j2)
    info = wait_for(m, j2)
    check("engine omitted -> Claude worker runs (engine=claude, Claude JSON report)",
          info.get("state") == "succeeded" and info.get("engine") == "claude"
          and (info.get("report") or {}).get("models_used") == ["claude-opus-5-5"], info.get("report"))

    # --- 失敗系 -------------------------------------------------------------------------
    for keyword, reason, label in (("LIMIT", "gpt_usage_limit", "ChatGPT usage limit -> failed (gpt_usage_limit)"),
                                   ("NOTURN", "cli_reported_error", "no turn.completed -> failed (cli_reported_error)"),
                                   ("GARBAGE", "cli_output_invalid", "non-JSON output -> failed (cli_output_invalid)")):
        payload, _ = tool(m, "job_submit", {"instruction": keyword, "engine": "gpt"})
        jid = str(payload.get("job_id") or "")
        decide(m, jid)
        info = wait_for(m, jid)
        extra = "usage limit" in str((info.get("report") or {}).get("result")) if keyword == "LIMIT" else True
        check(label, info.get("state") == "failed" and info.get("reason") == reason and extra,
              (info.get("state"), info.get("reason")))

    # --- 直接編集モード (既定): GPT は承認制、Claude は自動開始 ------------------------------------
    ws = tmp / "ws"
    ws.mkdir()
    (ws / "sample.txt").write_bytes(b"before\n")
    d = new_manager("direct", workspace_root=workspace.check_root(str(ws)))
    payload, is_error = tool(d, "job_submit", {"instruction": "EDIT INFO direct", "engine": "gpt"})
    jd = str(payload.get("job_id") or "")
    time.sleep(0.5)
    waiting = get(d, jd)
    check("direct mode (default): GPT job waits for the local approval and does not touch the workspace",
          not is_error and waiting.get("state") == "pending" and "approv" in str(payload.get("message"))
          and waiting.get("expires_at") and (ws / "sample.txt").read_bytes() == b"before\n", (payload, waiting))
    decide(d, jd)
    info = wait_for(d, jd)
    check("direct mode: after approval GPT edits the workspace itself",
          info.get("state") == "succeeded" and info.get("engine") == "gpt"
          and "line added by fake codex" in (ws / "sample.txt").read_text(encoding="utf-8"),
          (info.get("state"), info.get("reason")))
    check("direct mode: diff and report do not leak the absolute workspace path",
          str(ws) not in json.dumps(info, ensure_ascii=False) and "<workspace>" in str(info.get("diff")))
    payload, _ = tool(d, "job_submit", {"instruction": "EDIT claude in direct mode", "engine": "claude"})
    jc = str(payload.get("job_id") or "")
    info = wait_for(d, jc)
    check("direct mode: Claude jobs still start automatically (no approval file)",
          info.get("state") == "succeeded" and not (d.root / jc / "approval.json").exists(),
          (info.get("state"), info.get("reason")))

    # --- 直接編集モード + gpt_auto_start: GPT も承認なし ------------------------------------------
    ws2 = tmp / "ws2"
    ws2.mkdir()
    (ws2 / "sample.txt").write_bytes(b"before\n")
    a = new_manager("direct-auto", workspace_root=workspace.check_root(str(ws2)), gpt_auto_start=True)
    payload, is_error = tool(a, "job_submit", {"instruction": "EDIT auto", "engine": "gpt"})
    ja = str(payload.get("job_id") or "")
    info = wait_for(a, ja)
    check("gpt_auto_start: GPT job starts without approval and edits the workspace",
          not is_error and info.get("state") == "succeeded" and not (a.root / ja / "approval.json").exists()
          and "line added by fake codex" in (ws2 / "sample.txt").read_text(encoding="utf-8"),
          (info.get("state"), info.get("reason")))


def check_research_continue(tmp: Path, claude: jobs.SubprocessLauncher, gpt_dyn: jobs.SubprocessLauncher,
                            managers: List[jobs.JobManager]) -> None:
    """直接編集モード + GPT (gpt_auto_start): research モード・continue_from (exec resume)・実行中の progress。
    gpt_dyn は本番と同じ codex_argv() で argv を組むので、偽 Codex が受け取った argv をそのまま確かめられる。"""
    ws = tmp / "ws-research"
    ws.mkdir()
    (ws / "sample.txt").write_bytes(b"before\n")
    r = jobs.JobManager(claude, root=tmp / "research", poll_interval=0.05, gpt_launcher=gpt_dyn,
                        workspace_root=workspace.check_root(str(ws)), gpt_auto_start=True,
                        models_path=tmp / "models-absent.json")
    r.prepare()
    managers.append(r)
    r.start()

    # --- research モード (engine 省略 = gpt) -------------------------------------------------
    question = "INFO research question"
    payload, is_error = tool(r, "job_submit", {"instruction": question, "mode": "research"})
    jr = str(payload.get("job_id") or "")
    check("research without engine -> gpt, default model gpt-6-luna / effort xhigh",
          not is_error and payload.get("engine") == "gpt" and payload.get("mode") == "research"
          and payload.get("model") == jobs.CODEX_RESEARCH_MODEL and payload.get("effort") == jobs.CODEX_RESEARCH_EFFORT, payload)
    info = wait_for(r, jr)
    res = info_result(info)
    argv = [str(a) for a in res.get("argv") or []]
    cv = c_values(argv)
    check("GPT research: succeeded; codex ran 'exec ... -' with -c sandbox_mode=\"read-only\" and "
          "-c web_search=\"live\" (no workspace-write / network setting)",
          info.get("state") == "succeeded" and info.get("engine") == "gpt" and info.get("mode") == "research"
          and argv[:1] == ["exec"] and "resume" not in argv and argv[-1:] == ["-"]
          and 'sandbox_mode="read-only"' in cv and 'web_search="live"' in cv
          and not any("workspace-write" in v or "network_access" in v for v in cv)
          and after(argv, "--model") == jobs.CODEX_RESEARCH_MODEL and 'model_reasoning_effort="xhigh"' in cv,
          (info.get("state"), info.get("reason"), argv))
    check("GPT research: stdin = research preamble + instruction, run in the workspace",
          res.get("instruction") == jobs.RESEARCH_PREAMBLE + question and res.get("cwd") == ws.name, res.get("cwd"))
    check("GPT research: job_get has no changes / diff, no snapshot or diff folder, workspace untouched",
          "changes" not in info and "diff" not in info and "read-only" in str(info.get("note"))
          and not (r.root / jr / "base").exists() and not (r.root / jr / "diff").exists()
          and (ws / "sample.txt").read_bytes() == b"before\n", sorted(info))
    rec = jobs.read_json(r.root / jr / "job.json") or {}
    thread = str(res.get("thread_id") or "")
    check("GPT research: codex thread_id is recorded as the session (task=research) and the job is resumable",
          jobs.valid_session_id(thread) is not None and rec.get("session_id") == thread
          and rec.get("task") == "research" and info.get("resumable") is True, (thread, rec.get("session_id")))

    # --- continue_from: 同じエンジン + 記録済み thread -> codex exec resume <thread_id> ---------------------
    follow = "INFO follow-up question"
    payload, is_error = tool(r, "job_submit", {"instruction": follow, "continue_from": jr})
    jr2 = str(payload.get("job_id") or "")
    check("continue_from a GPT job: continuation=resume, engine / mode / model / effort inherited",
          not is_error and payload.get("continuation") == "resume" and payload.get("continued_from") == jr
          and payload.get("engine") == "gpt" and payload.get("mode") == "research"
          and payload.get("model") == jobs.CODEX_RESEARCH_MODEL and payload.get("effort") == jobs.CODEX_RESEARCH_EFFORT, payload)
    info = wait_for(r, jr2)
    res2 = info_result(info)
    argv2 = [str(a) for a in res2.get("argv") or []]
    check("continue_from: codex ran 'exec resume <args> <thread_id> -' with the same read-only sandbox",
          info.get("state") == "succeeded" and argv2[:2] == ["exec", "resume"] and argv2[-2:] == [thread, "-"]
          and 'sandbox_mode="read-only"' in c_values(argv2) and 'web_search="live"' in c_values(argv2)
          and after(argv2, "--model") == jobs.CODEX_RESEARCH_MODEL, (info.get("state"), info.get("reason"), argv2))
    rec2 = jobs.read_json(r.root / jr2 / "job.json") or {}
    check("continue_from (resume): no handoff, stdin = preamble + new instruction, same session recorded",
          res2.get("instruction") == jobs.RESEARCH_PREAMBLE + follow and not (r.root / jr2 / "handoff.md").exists()
          and rec2.get("session_id") == thread and info.get("continuation") == "resume"
          and info.get("continued_from") == jr, (rec2.get("session_id"), info.get("continuation")))

    payload, is_error = tool(r, "job_submit", {"instruction": "INFO now edit", "continue_from": jr2,
                                               "mode": "edit", "effort": "low"})
    je = str(payload.get("job_id") or "")
    info = wait_for(r, je)
    argv3 = [str(a) for a in info_result(info).get("argv") or []]
    cv3 = c_values(argv3)
    check("continue_from with mode 'edit' + effort 'low': resume with -c sandbox_mode=\"workspace-write\", "
          "no network, effort low, model inherited",
          not is_error and payload.get("continuation") == "resume" and info.get("state") == "succeeded"
          and info.get("mode") == "edit" and info.get("effort") == "low" and "changes" in info
          and argv3[:2] == ["exec", "resume"] and argv3[-2:] == [thread, "-"]
          and 'sandbox_mode="workspace-write"' in cv3 and "sandbox_workspace_write.network_access=false" in cv3
          and 'web_search="live"' not in cv3 and 'model_reasoning_effort="low"' in cv3
          and after(argv3, "--model") == jobs.CODEX_RESEARCH_MODEL, (payload, info.get("state"), info.get("reason"), argv3))

    payload, _ = tool(r, "job_submit", {"instruction": "RESUMEFAIL", "continue_from": jr})
    jf = str(payload.get("job_id") or "")
    info = wait_for(r, jf)
    recf = jobs.read_json(r.root / jf / "job.json") or {}
    check("continue_from: codex cannot resume the thread -> failed (resume_failed), no session recorded",
          payload.get("continuation") == "resume" and info.get("state") == "failed"
          and info.get("reason") == "resume_failed" and recf.get("session_id") is None
          and info.get("resumable") is False, (info.get("state"), info.get("reason"), recf.get("session_id")))

    # --- 実行中の progress ---------------------------------------------------------------------------
    payload, is_error = tool(r, "job_submit", {"instruction": "SLOW progress", "engine": "gpt", "mode": "research"})
    jp = str(payload.get("job_id") or "")
    deadline = time.time() + 60
    running = get(r, jp)
    while (jp and running.get("state") in jobs.NON_TERMINAL and time.time() < deadline
           and int((running.get("progress") or {}).get("events") or 0) < 4):
        time.sleep(0.1)
        running = get(r, jp)
    progress = running.get("progress") or {}
    last = str(progress.get("last_message") or "")
    check("running GPT job: job_get shows elapsed_sec and progress (4 events, 1 command run)",
          not is_error and running.get("state") == "running" and isinstance(running.get("elapsed_sec"), int)
          and progress.get("events") == 4 and progress.get("commands_run") == 1, running)
    check("progress: latest message has the workspace path redacted and is capped at PROGRESS_MESSAGE_CHARS",
          last.startswith("working in <workspace> x") and len(last) == jobs.PROGRESS_MESSAGE_CHARS
          and str(ws) not in last and str(r.workspace_root) not in last, last[:80])
    tool(r, "job_cancel", {"job_id": jp})
    info = wait_for(r, jp)
    check("cancelled GPT job: state cancelled, progress no longer shown",
          info.get("state") == "cancelled" and "progress" not in info, (info.get("state"), info.get("reason")))

    # --- モデル表: 短縮名 (sol / luna) の解決・別エンジンの名前の拒否・未登録 ID の通過・model_list -----------
    payload, is_error = tool(r, "job_submit", {"instruction": "INFO alias sol", "engine": "gpt",
                                               "mode": "research", "model": "sol"})
    info = wait_for(r, str(payload.get("job_id") or ""))
    argv = [str(a) for a in info_result(info).get("argv") or []]
    check("GPT alias 'sol' -> gpt-6.1-sol: job_submit / job_get show the id and codex got --model gpt-6.1-sol",
          not is_error and payload.get("model") == "gpt-6.1-sol" and info.get("state") == "succeeded"
          and info.get("model") == "gpt-6.1-sol" and after(argv, "--model") == "gpt-6.1-sol",
          (payload, info.get("state"), info.get("reason"), argv))
    payload, is_error = tool(r, "job_submit", {"instruction": "INFO alias LUNA", "engine": "gpt",
                                               "mode": "research", "model": "LUNA"})
    info = wait_for(r, str(payload.get("job_id") or ""))
    argv = [str(a) for a in info_result(info).get("argv") or []]
    check("GPT alias 'LUNA' (case-insensitive) -> --model gpt-6-luna",
          not is_error and payload.get("model") == "gpt-6-luna" and after(argv, "--model") == "gpt-6-luna",
          (payload, argv))
    payload, is_error = tool(r, "job_submit", {"instruction": "INFO new model", "engine": "gpt",
                                               "mode": "research", "model": "gpt-7-nova"})
    info = wait_for(r, str(payload.get("job_id") or ""))
    argv = [str(a) for a in info_result(info).get("argv") or []]
    check("unlisted GPT model id 'gpt-7-nova' passes through unchanged to --model",
          not is_error and payload.get("model") == "gpt-7-nova" and info.get("state") == "succeeded"
          and after(argv, "--model") == "gpt-7-nova", (payload, argv))
    wrong = [tool(r, "job_submit", {"instruction": "x", "engine": engine, "model": model})
             for engine, model in (("gpt", "opus"), ("gpt", "claude-fable-5-2"), ("claude", "sol"))]
    check("a model of the other engine -> model_wrong_engine (opus / claude-fable-5-2 with gpt, sol with claude); "
          "the message suggests the right engine",
          [(p.get("error"), p.get("model_engine")) for p, _ in wrong]
          == [("model_wrong_engine", "claude"), ("model_wrong_engine", "claude"), ("model_wrong_engine", "gpt")]
          and all(is_error and "job_id" not in p for p, is_error in wrong)
          and "engine='gpt'" in str(wrong[2][0].get("message")), [p for p, _ in wrong])
    listed, is_error = tool(r, "model_list", {})
    engines = listed.get("engines") or {}
    check("model_list (GPT enabled): claude and gpt with defaults and aliases",
          not is_error and list(engines) == ["claude", "gpt"]
          and (engines.get("gpt") or {}).get("defaults") == {
              "edit": {"model": jobs.CODEX_MODEL, "effort": jobs.CODEX_EFFORT},
              "research": {"model": jobs.CODEX_RESEARCH_MODEL, "effort": jobs.CODEX_RESEARCH_EFFORT}}
          and {"id": "gpt-6.1-sol", "aliases": ["sol"]} in ((engines.get("gpt") or {}).get("models") or [])
          and {"id": "claude-opus-5-5", "aliases": ["opus"]} in ((engines.get("claude") or {}).get("models") or []),
          listed)


def check_http(tmp: Path, managers: List[jobs.JobManager]) -> None:
    import public_server as ps
    from public_setup import make_scrypt_hash

    base = "https://bridge.selftest.invalid"
    client_id = "selftest-client"
    redirect = "https://oauth-redirect.googleusercontent.com/r/selftest-dummy-id"
    cfg, _ = ps.load_config({
        ps.ENV_BASE_URL: base, ps.ENV_CLIENT_ID: client_id,
        ps.ENV_CLIENT_SECRET_SHA256: hashlib.sha256(secrets.token_urlsafe(32).encode()).hexdigest(),
        ps.ENV_REDIRECT_URIS: redirect, ps.ENV_PASSWORD: make_scrypt_hash(secrets.token_urlsafe(16), n=2**14),
        ps.ENV_JOBS: "1", ps.ENV_GPT: "1",
    })
    if cfg is None:
        check("http: config loads", False)
        return
    jm = jobs.JobManager(NeverLauncher(), root=tmp / "http-jobs", poll_interval=0.05, gpt_launcher=NeverLauncher())
    jm.prepare()
    managers.append(jm)
    app = ps.create_app(cfg, access_log=False, job_manager=jm)
    rt = ps._rt()
    token = secrets.token_urlsafe(32)
    rt.store.put_token({"access_token": token, "expires_in": 3600}, client_id=client_id, user_id=ps.OPERATOR.id,
                       scope=ps.SCOPE, resource=rt.resource)
    c = app.test_client()
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json", "MCP-Protocol-Version": "2025-06-18"}

    def rpc(method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        msg: Dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
        if params is not None:
            msg["params"] = params
        return c.post("/mcp", base_url=base, json=msg, headers=headers).get_json(silent=True) or {}

    tools = {t.get("name"): t for t in rpc("tools/list").get("result", {}).get("tools", [])}
    check("http: tools/list job_submit has the engine option",
          "engine" in ((tools.get("job_submit") or {}).get("inputSchema") or {}).get("properties", {}))
    instructions = rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                      "clientInfo": {"name": "selftest", "version": "0"}}
                       ).get("result", {}).get("instructions", "")
    check("http: initialize instructions explain engine 'gpt'", "'gpt'" in instructions, instructions)
    data = rpc("tools/call", {"name": "job_submit", "arguments": {"instruction": "x", "engine": "gpt"}})
    body = json.loads(((data.get("result") or {}).get("content") or [{}])[0].get("text") or "{}")
    check("http: job_submit engine=gpt accepted (pending, waits for approval)",
          body.get("engine") == "gpt" and body.get("state") == "pending", body)
    r = c.get("/oauth/authorize", base_url=base, query_string={
        "response_type": "code", "client_id": client_id, "redirect_uri": redirect, "state": "s",
        "code_challenge": "A" * 43, "code_challenge_method": "S256"})
    check("http: login page says the editing AI can be Claude or GPT",
          r.status_code == 200 and "GPT".encode() in r.data, r.status_code)


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
    if sys.platform != "win32":
        print("gpt_selftest.py requires Windows (Job Objects).")
        return 1
    tmp = Path(tempfile.mkdtemp(prefix="gpt-selftest-"))
    saved_env = {name: os.environ.get(name) for name in CANARY_ENV}
    managers: List[jobs.JobManager] = []
    log = io.StringIO()
    try:
        os.environ.update(CANARY_ENV)
        fake_codex = tmp / "fake_codex.py"
        fake_codex.write_text(FAKE_CODEX, encoding="utf-8")
        fake_claude = tmp / "fake_claude.py"
        fake_claude.write_text(FAKE_CLAUDE, encoding="utf-8")
        env = jobs.build_child_env(os.environ)
        gpt = jobs.SubprocessLauncher([sys.executable, "-I", str(fake_codex)], env)
        # argv_builder 付き (本番と同じ経路): mode / continue_from / model / effort が argv に反映される
        gpt_dyn = jobs.SubprocessLauncher([sys.executable, "-I", str(fake_codex)], env,
                                          argv_builder=functools.partial(fake_codex_argv, str(fake_codex)))
        claude = jobs.SubprocessLauncher([sys.executable, "-I", str(fake_claude)], env)
        with contextlib.redirect_stderr(log):
            try:
                check_static()
                check_codex_lookup(tmp)
                check_config()
                check_jobs(tmp, claude, gpt, managers)
                check_research_continue(tmp, claude, gpt_dyn, managers)
                check_http(tmp, managers)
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
        print("\n--- log (stderr, last part) ---")
        print(log.getvalue()[-6000:])
    return 0 if all(_results) else 1


if __name__ == "__main__":
    sys.exit(main())
