#!/usr/bin/env python3
"""直接編集モード (MCP_WORKSPACE_ROOT / workspace.py / jobs.py の direct 部分) の自己テスト。

* 作業フォルダ・.jobs はすべて一時フォルダに作る。実際の作業フォルダ・.jobs・実設定には触れない
  (check_root の拒否確認でブリッジ本体のフォルダ等を lstat するだけ)。
* ワーカーは Python の偽 CLI (本番と同じ SubprocessLauncher 経由)。Claude Code は起動しない。
* Windows 専用。

usage: python workspace_selftest.py
"""

from __future__ import annotations

import contextlib
import ctypes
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
from jobs_selftest import pid_exited, wait_pid

_results: List[bool] = []


def check(name: str, ok: Any, detail: Any = None) -> None:
    _results.append(bool(ok))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + ("" if ok or detail is None else f" -> {detail}"), flush=True)


FAKE_CLI = r'''
import json, os, subprocess, sys, time
text = sys.stdin.buffer.read().decode("utf-8")
result = "fake worker finished in " + os.getcwd()
if "EDIT" in text:
    with open("notes.txt", "a", encoding="utf-8", newline="\n") as f:
        f.write("line added by fake worker in " + os.getcwd() + "\n")
if "SECRETFILE" in text:
    with open(".env", "a", encoding="utf-8") as f:
        f.write("SECRET=changed\n")
    os.makedirs(".git", exist_ok=True)
    with open(os.path.join(".git", "config"), "a", encoding="utf-8") as f:
        f.write("changed\n")
if "INFO" in text:
    result = json.dumps({"cwd": os.getcwd(), "instruction": text})
if "SPAWN" in text:
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    with open("child.pid", "w", encoding="ascii") as f:
        f.write(str(child.pid))
if "SLEEP" in text:
    time.sleep(600)
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "num_turns": 1,
                  "duration_ms": 5, "result": result, "modelUsage": {"claude-opus-5-5": {}}}))
'''

try:
    import _winapi
    create_junction: Optional[Callable[[str, str], None]] = getattr(_winapi, "CreateJunction", None)
except ImportError:
    create_junction = None


def short_name(path: Path) -> Optional[str]:
    """8.3 短縮名 (無効なボリュームでは None)。"""
    buf = ctypes.create_unicode_buffer(1024)
    if not ctypes.windll.kernel32.GetShortPathNameW(str(path), buf, 1024):
        return None
    name = Path(buf.value).name
    return name if name.lower() != path.name.lower() else None


def strings(obj: Any) -> str:
    """JSON 値に含まれる全文字列 (ツール結果の text 内の JSON も展開)。"""
    out: List[str] = []

    def walk(o: Any) -> None:
        if isinstance(o, str):
            out.append(o)
            with contextlib.suppress(ValueError):
                inner = json.loads(o)
                if isinstance(inner, (dict, list)):
                    walk(inner)
        elif isinstance(o, dict):
            for k, v in o.items():
                walk(k)
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(obj)
    return "\n".join(out)


def leaks(obj: Any, *roots: Path) -> bool:
    text = strings(obj).lower()
    variants = set()
    for root in roots:
        for raw in (str(root), os.path.realpath(root)):
            variants |= {raw.lower(), raw.replace("\\", "/").lower()}
    return any(v in text for v in variants)


def ws_tool(root: Path, name: str, args: Any) -> Tuple[Dict[str, Any], bool]:
    res = workspace.call_tool(root, name, args)
    return json.loads(res["content"][0]["text"]), bool(res.get("isError"))


def invalid_params(fn: Callable[[], Any]) -> bool:
    try:
        fn()
    except core.JsonRpcError as exc:
        return exc.code == core.INVALID_PARAMS
    return False


def job_tool(jm: jobs.JobManager, name: str, args: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
    res = jm.call_tool(name, args)
    return json.loads(res["content"][0]["text"]), bool(res.get("isError"))


def submit(jm: jobs.JobManager, text: str) -> Tuple[str, Dict[str, Any]]:
    payload, _ = job_tool(jm, "job_submit", {"instruction": text})
    return str(payload.get("job_id") or ""), payload


def get(jm: jobs.JobManager, job_id: str) -> Dict[str, Any]:
    """job_get の全文。直接編集モードの MCP は既定で要約を返すので detail="full" を明示する
    (dummy モードの job_get は detail を受け付けない)。"""
    args: Dict[str, Any] = {"job_id": job_id}
    if jm.workspace_root is not None:
        args["detail"] = "full"
    return job_tool(jm, "job_get", args)[0] if job_id else {}


def wait_for(jm: jobs.JobManager, job_id: str, states: Any, timeout: float = 60.0) -> Dict[str, Any]:
    deadline = time.time() + timeout
    info = get(jm, job_id)
    while job_id and info.get("state") not in states and time.time() < deadline:
        time.sleep(0.1)
        info = get(jm, job_id)
    return info


def has_report(jm: jobs.JobManager, job_id: str) -> bool:
    return bool(job_id) and (jm.root / job_id / "report").exists()


class NeverLauncher:
    called = False

    def start(self, cwd: Path, stdin_data: bytes) -> Any:
        NeverLauncher.called = True
        raise RuntimeError("the runner must not run in this test")


# ---------------------------------------------------------------------------

def check_root_rules(tmp: Path, ws: Path) -> None:
    real = workspace.check_root(str(ws))
    check("check_root accepts an existing plain local folder (returns its real path)",
          os.path.normcase(str(real)) == os.path.normcase(os.path.realpath(ws)), real)

    (ws / "afile.txt").write_text("x\n", encoding="utf-8")
    bad = {
        "empty": "",
        "relative": "ws",
        "UNC": r"\\localhost\c$\selftest",
        "device path": "\\\\?\\" + str(ws),
        "drive-relative": core.BASE_DIR.drive + "selftest",
        "drive root": core.BASE_DIR.anchor,
        "missing": str(tmp / "missing-folder"),
        "file": str(ws / "afile.txt"),
        "dot-dot": str(ws) + "\\..\\" + ws.name,
        "bridge root": str(core.BASE_DIR),
        "inside the bridge": str(core.BASE_DIR / "job_seed"),
        "parent of the bridge": str(core.BASE_DIR.parent),
    }
    if create_junction is not None:
        create_junction(str(ws), str(tmp / "junction-root"))
        bad["junction"] = str(tmp / "junction-root")
        bad["under a junction"] = str(tmp / "junction-root" / "sub")
    refused, messages = [], []
    for label, raw in bad.items():
        try:
            workspace.check_root(raw)
        except workspace.WorkspaceError as exc:
            refused.append(label)
            messages.append(str(exc))
    check("check_root refuses empty / relative / UNC / device / drive root / missing / file / .. / "
          "bridge overlap (self, inside, parent) / junction", set(refused) == set(bad), set(bad) - set(refused))
    check("check_root error messages do not contain the path",
          not any(tmp.name.lower() in m.lower() or str(core.BASE_DIR).lower() in m.lower() for m in messages),
          messages)
    os.unlink(ws / "afile.txt")


def build_tree(ws: Path, outside: Path) -> None:
    (ws / "src").mkdir()
    (ws / "src" / "app.py").write_text("print('hello')\n# TODO: fix\n", encoding="utf-8")
    (ws / "README.md").write_text("# demo\nTODO top\n", encoding="utf-8")
    (ws / ".env").write_text("SECRET=1\nTODO env\n", encoding="utf-8")
    (ws / ".ENV.local").write_text("TODO env local\n", encoding="utf-8")
    (ws / ".env.example").write_text("EXAMPLE=1\n", encoding="utf-8")
    (ws / ".git").mkdir()
    (ws / ".git" / "config").write_text("TODO git\n", encoding="utf-8")
    (ws / "Node_Modules" / "pkg").mkdir(parents=True)
    (ws / "Node_Modules" / "pkg" / "index.js").write_text("// TODO module\n", encoding="utf-8")
    (ws / "id_rsa.PEM").write_text("TODO key\n", encoding="utf-8")
    (ws / "server.key").write_text("TODO key\n", encoding="utf-8")
    (ws / "big.txt").write_bytes(b"a" * (workspace.READ_MAX_BYTES + 1))
    (ws / "long.txt").write_text("b" * 70000, encoding="utf-8")
    (ws / "bin.dat").write_bytes(b"\xff\xfe\x00TODO")
    (ws / "hl1.txt").write_text("TODO hardlink\n", encoding="utf-8")
    os.link(ws / "hl1.txt", ws / "hl2.txt")
    outside.mkdir()
    (outside / "secret.txt").write_text("TODO outside\n", encoding="utf-8")
    if create_junction is not None:
        create_junction(str(outside), str(ws / "jdir"))


def check_tools(ws: Path, outside: Path) -> None:
    root = workspace.check_root(str(ws))
    outputs: List[Any] = []

    def call(name: str, args: Any) -> Tuple[Dict[str, Any], bool]:
        payload, is_error = ws_tool(root, name, args)
        outputs.append(payload)
        return payload, is_error

    listing, is_error = call("workspace_list", {})
    entries = {e["name"]: e for e in listing.get("entries", [])}
    hidden = {".env", ".ENV.local", ".git", "Node_Modules", "id_rsa.PEM", "server.key"}
    check("workspace_list hides excluded names (case-insensitive), keeps .env.example and normal files",
          not is_error and not hidden & set(entries) and {".env.example", "src", "README.md"} <= set(entries),
          sorted(entries))
    check("workspace_list marks hard links (and junctions) without following them",
          entries.get("hl1.txt", {}).get("type") == "hardlink"
          and (create_junction is None or entries.get("jdir", {}).get("type") == "link"),
          {k: entries.get(k) for k in ("hl1.txt", "jdir")})

    payload, is_error = call("workspace_read", {"path": "src/app.py"})
    payload2, is_error2 = call("workspace_read", {"path": "SRC\\APP.PY"})
    check("workspace_read returns UTF-8 text; case-insensitive / backslash path maps to the real name",
          not is_error and "TODO: fix" in payload.get("text", "") and not is_error2
          and payload2.get("path") == "src/app.py", (payload, payload2))
    payload, is_error = call("workspace_read", {"path": "long.txt"})
    check("workspace_read returns at most 64000 characters (truncated flag)",
          not is_error and len(payload.get("text", "")) == workspace.READ_MAX_CHARS and payload.get("truncated"))

    bad_paths = ["../outside/secret.txt", "src/../README.md", "C:\\Windows\\win.ini", "/README.md", "\\README.md",
                 "README.md:stream", "nul", "con.txt", "COM1", "README.md.", "README.md ", "a\x01b",
                 ".env", ".ENV.local", ".git/config", "node_modules/pkg/index.js", "NODE_MODULES\\pkg\\index.js",
                 "id_rsa.pem", "server.key", "hl1.txt", "big.txt", "bin.dat", "missing.txt", "src"]
    if create_junction is not None:
        bad_paths += ["jdir/secret.txt", "jdir"]
    results = {p: call("workspace_read", {"path": p}) for p in bad_paths}
    allowed = [p for p, (payload, is_error) in results.items() if not is_error]
    check("workspace_read refuses traversal / absolute / ADS / device names / trailing dot or space / control chars "
          "/ excluded names / hard links / junctions / >1 MB / non-UTF-8 / folders", not allowed, allowed)
    check("refused reads leak no protected content",
          not any("TODO" in strings(r[0]) or "SECRET" in strings(r[0]) for r in results.values()))

    shorts = [(label, short_name(ws / name)) for label, name in (("node_modules", "Node_Modules"), (".git", ".git"),
                                                                ("id_rsa.PEM", "id_rsa.PEM"))]
    shorts = [(label, s) for label, s in shorts if s]
    if not shorts:
        print("[SKIP] 8.3 short-name checks (short names are disabled on this volume)")
    else:
        refused = all(call("workspace_read", {"path": s + ("/pkg/index.js" if label == "node_modules" else
                                                            "/config" if label == ".git" else "")})[1]
                      and call("workspace_list", {"path": s})[1] for label, s in shorts)
        check(f"8.3 short names do not bypass exclusions ({', '.join(s for _, s in shorts)})", refused)

    payload, is_error = call("workspace_search", {"query": "TODO"})
    paths = {h["path"] for h in payload.get("hits", [])}
    check("workspace_search finds normal files only (no excluded / hard link / junction / non-UTF-8 / outside)",
          not is_error and paths == {"src/app.py", "README.md"}, paths)
    payload, is_error = call("workspace_search", {"query": "TODO", "path_prefix": "src"})
    check("workspace_search path_prefix limits the search",
          not is_error and {h["path"] for h in payload.get("hits", [])} == {"src/app.py"}, payload)
    payload, is_error = call("workspace_search", {"query": "TODO", "path_prefix": ".git"})
    check("workspace_search refuses an excluded path_prefix", is_error)
    workspace._SEARCH_LOCK.acquire()
    try:
        payload, is_error = call("workspace_search", {"query": "TODO"})
    finally:
        workspace._SEARCH_LOCK.release()
    check("only one search at a time (busy -> error)", is_error and "another search" in str(payload.get("error")))

    bad_args: List[Tuple[str, Any]] = [
        ("workspace_read", {}), ("workspace_read", {"path": "README.md", "root": "C:\\"}),
        ("workspace_read", {"path": 1}), ("workspace_list", {"path": "", "recursive": True}),
        ("workspace_list", "src"), ("workspace_search", {}), ("workspace_search", {"query": ""}),
        ("workspace_search", {"query": "a\nb"}), ("workspace_search", {"query": "x" * 201}),
        ("workspace_search", {"query": "x", "path": "src"}), ("workspace_read", {"path": "a" * 1001}),
    ]
    check("workspace tools reject missing / extra / non-string / oversized arguments (INVALID_PARAMS)",
          all(invalid_params(lambda n=n, a=a: workspace.call_tool(root, n, a)) for n, a in bad_args))
    check("no workspace tool output contains the absolute workspace path", not leaks(outputs, ws), "leak")

    manifest, skipped = workspace.scan(root)
    reasons = {s["path"]: s["reason"] for s in skipped}
    check("scan: excluded names / hard links / junctions are skipped (recorded), never followed",
          not {".env", ".ENV.local", "id_rsa.PEM", "server.key", "hl1.txt", "hl2.txt"} & set(manifest)
          and not any(p.startswith((".git/", "Node_Modules/", "jdir/")) for p in manifest)
          and reasons.get(".env") == "excluded" and reasons.get("hl1.txt") == "hardlink"
          and (create_junction is None or reasons.get("jdir") == "link")
          and {"src/app.py", "README.md", ".env.example", "bin.dat", "big.txt"} <= set(manifest), sorted(manifest))
    saved = workspace.SNAPSHOT_MAX_FILES
    workspace.SNAPSHOT_MAX_FILES = 2
    try:
        workspace.scan(root)
        limited = False
    except workspace.WorkspaceLimit:
        limited = True
    finally:
        workspace.SNAPSHOT_MAX_FILES = saved
    check("scan / snapshot enforce the file-count limit (WorkspaceLimit)", limited)


def check_direct_jobs(tmp: Path, launcher: jobs.SubprocessLauncher, managers: List[jobs.JobManager]) -> None:
    def new_manager(name: str, ws: Path, start: bool = True, worker: Any = None) -> jobs.JobManager:
        jm = jobs.JobManager(worker or launcher, root=tmp / name, poll_interval=0.05,
                             workspace_root=workspace.check_root(str(ws)), models_path=tmp / "models-absent.json")
        jm.prepare()
        managers.append(jm)
        if start:
            jm.start()
        return jm

    wsj = tmp / "wsj"
    wsj.mkdir()
    m = new_manager("jobs-direct", wsj)
    instruction = "EDIT INFO \u76f4\u63a5\u7de8\u96c6\u306e\u6307\u793a"
    j1, payload = submit(m, instruction)
    check("direct job_submit -> accepted, starts automatically (message says so)",
          len(j1) == 32 and "automatically" in str(payload.get("message")), payload)
    info = wait_for(m, j1, jobs.TERMINAL)
    rec = jobs.read_json(m.root / j1 / "job.json") or {}
    check("empty workspace: direct job runs with no approval -> succeeded",
          info.get("state") == "succeeded" and not (m.root / j1 / "approval.json").exists()
          and rec.get("mode") == "direct" and rec.get("auto_start") is True and rec.get("base_manifest") == {},
          (info.get("state"), info.get("reason")))
    check("worker edited the workspace itself (no work copy)",
          (wsj / "notes.txt").is_file() and not (m.root / j1 / "work").exists())
    try:
        result = json.loads((info.get("report") or {}).get("result") or "{}")
    except ValueError:
        result = {}
    check("worker got the direct-mode preamble + exact instruction, cwd = workspace (shown redacted)",
          result.get("instruction") == jobs.DIRECT_PREAMBLE + instruction and result.get("cwd") == "<workspace>",
          result.get("cwd"))
    check("diff: added file reported, absolute workspace path redacted in diff",
          info.get("changes") == [{"path": "notes.txt", "status": "added"}]
          and "+line added by fake worker in <workspace>" in str(info.get("diff")), info.get("changes"))
    check("job_get output never contains the absolute workspace path", not leaks(info, wsj))

    j2, _ = submit(m, "EDIT SECRETFILE")
    info = wait_for(m, j2, jobs.TERMINAL)
    skipped = {s.get("path"): s.get("reason") for s in info.get("skipped") or []}
    check("excluded files changed by the worker -> failed (excluded_paths_modified); they stay out of the diff "
          "(listed as skipped) and their contents are not reported",
          info.get("state") == "failed" and info.get("reason") == "excluded_paths_modified"
          and info.get("changes") == [{"path": "notes.txt", "status": "modified"}]
          and "SECRET=changed" not in json.dumps(info, ensure_ascii=False) and skipped.get(".env") == "excluded"
          and skipped.get(".git") == "excluded", (info.get("state"), info.get("reason"), info.get("changes"), skipped))

    j3, _ = submit(m, "EDIT SPAWN SLEEP")
    pid = wait_pid(wsj / "child.pid")
    _, busy = job_tool(m, "job_submit", {"instruction": "EDIT second"})
    payload, _ = job_tool(m, "job_cancel", {"job_id": j3})
    check("while a direct job runs: second submit is busy; cancel says changes are kept (no automatic rollback; "
          "job_revert can undo them)",
          busy and payload.get("cancel_requested") is True
          and "no automatic rollback" in str(payload.get("message")) and "job_revert" in str(payload.get("message")),
          payload)
    info = wait_for(m, j3, jobs.TERMINAL)
    lines = (wsj / "notes.txt").read_text(encoding="utf-8").count("\n")
    check("cancelled direct job: process tree killed, changes stay in the workspace, diff still reported",
          info.get("state") == "cancelled" and pid_exited(pid) and lines == 3
          and {"path": "notes.txt", "status": "modified"} in (info.get("changes") or [])
          and "no automatic rollback" in str(info.get("note")) and "job_revert" in str(info.get("note")),
          (info.get("state"), info.get("reason"), lines))

    # 実行直前の root 再検査: 提出後に root が差し替えられたら実行しない
    wsg = tmp / "wsg"
    wsg.mkdir()
    g = new_manager("jobs-gone", wsg, start=False)
    jg, _ = submit(g, "EDIT")
    os.rename(wsg, tmp / "wsg-moved")
    outside = tmp / "outside-g"
    outside.mkdir()
    if create_junction is not None:
        create_junction(str(outside), str(wsg))
    g.start()
    info = wait_for(g, jg, jobs.TERMINAL)
    check("workspace removed / replaced by a junction after submit -> failed (workspace_unavailable), not run",
          info.get("state") == "failed" and info.get("reason") == "workspace_unavailable"
          and not has_report(g, jg) and not os.listdir(outside), (info.get("state"), info.get("reason")))

    wsl = tmp / "wsl"
    wsl.mkdir()
    for name in ("a.txt", "b.txt"):
        (wsl / name).write_text("x\n", encoding="utf-8")
    big = new_manager("jobs-large", wsl, start=False)
    jl, _ = submit(big, "EDIT")
    saved = workspace.SNAPSHOT_MAX_FILES
    workspace.SNAPSHOT_MAX_FILES = 1
    try:
        big.start()
        info = wait_for(big, jl, jobs.TERMINAL)
    finally:
        workspace.SNAPSHOT_MAX_FILES = saved
    check("workspace over the snapshot limit -> failed (workspace_too_large), not run",
          info.get("state") == "failed" and info.get("reason") == "workspace_too_large"
          and not (wsl / "notes.txt").exists(), (info.get("state"), info.get("reason")))

    # 従来の dummy モード (workspace_root なし) は承認待ちのまま
    d = jobs.JobManager(launcher, root=tmp / "jobs-dummy", poll_interval=0.05)
    d.prepare()
    managers.append(d)
    d.start()
    jd, payload = submit(d, "EDIT")
    time.sleep(0.5)
    rec = jobs.read_json(d.root / jd / "job.json") or {}
    check("dummy mode unchanged: job waits for approval, copies seed to base/work, mode=dummy",
          get(d, jd).get("state") == "pending" and not has_report(d, jd) and rec.get("mode") == "dummy"
          and (d.root / jd / "work" / "sample.txt").is_file() and "approves" in str(payload.get("message")),
          (get(d, jd).get("state"), rec.get("mode")))
    job_tool(d, "job_cancel", {"job_id": jd})


def check_http(tmp: Path, ws: Path, managers: List[jobs.JobManager]) -> None:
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
    cfg_plain, _ = ps.load_config(env)
    cfg, _ = ps.load_config({**env, ps.ENV_WORKSPACE: str(ws)})
    _, errs_rel = ps.load_config({**env, ps.ENV_WORKSPACE: "relative-selftest-folder"})
    _, errs_bridge = ps.load_config({**env, ps.ENV_WORKSPACE: str(core.BASE_DIR)})
    check("MCP_WORKSPACE_ROOT: unset -> no workspace; valid -> jobs enabled + real path; invalid -> error "
          "naming only the variable",
          cfg_plain is not None and cfg_plain.workspace_root is None and cfg is not None and cfg.jobs_enabled
          and os.path.normcase(cfg.workspace_root or "") == os.path.normcase(os.path.realpath(ws))
          and any(e.startswith(ps.ENV_WORKSPACE) for e in errs_rel)
          and not any("relative-selftest-folder" in e for e in errs_rel)
          and any(e.startswith(ps.ENV_WORKSPACE) for e in errs_bridge), (errs_rel, errs_bridge))
    if cfg is None:
        return

    # 従来の dummy モードのメソッド表 (workspace ツールなし)
    dummy = jobs.JobManager(NeverLauncher(), root=tmp / "http-dummy-jobs", poll_interval=0.05)
    _, payload = core.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, ps._mcp_methods(dummy))
    names = [t["name"] for t in (payload or {}).get("result", {}).get("tools", [])]
    _, payload = core.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                      "params": {"name": "workspace_list", "arguments": {}}}, ps._mcp_methods(dummy))
    dummy_unknown = []
    for name, arguments in (("job_wait", {"job_ids": ["0" * 32]}), ("job_revert", {"job_id": "0" * 32}),
                            ("action_list", {}), ("action_run", {"name": "x"}), ("model_list", {})):
        _, p = core.handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                    "params": {"name": name, "arguments": arguments}}, ps._mcp_methods(dummy))
        dummy_unknown.append((p or {}).get("error", {}).get("code") == core.INVALID_PARAMS)
    check("dummy-mode jobs: tools = read_sample + job_submit / job_get / job_cancel / job_list (JOB_TOOLS as is), "
          "workspace_* / job_wait / job_revert / action_* / model_list are unknown tools",
          names == ["read_sample", "job_submit", "job_get", "job_cancel", "job_list"]
          and jobs.job_tools(False) is jobs.JOB_TOOLS
          and (payload or {}).get("error", {}).get("code") == core.INVALID_PARAMS and all(dummy_unknown),
          (names, dummy_unknown))

    jm = jobs.JobManager(NeverLauncher(), root=tmp / "http-jobs", poll_interval=0.05,
                         workspace_root=Path(cfg.workspace_root), models_path=tmp / "models-absent.json")
    jm.prepare()
    managers.append(jm)
    app = ps.create_app(cfg, access_log=False, job_manager=jm)
    rt = ps._rt()
    token = secrets.token_urlsafe(32)
    rt.store.put_token({"access_token": token, "expires_in": 3600}, client_id=client_id, user_id=ps.OPERATOR.id,
                       scope=ps.SCOPE, resource=rt.resource)
    c = app.test_client()
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json", "MCP-Protocol-Version": "2025-06-18"}
    responses: List[Any] = []

    def rpc(method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        msg: Dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
        if params is not None:
            msg["params"] = params
        r = c.post("/mcp", base_url=base, json=msg, headers=headers)
        data = r.get_json(silent=True) or {}
        responses.append(data)
        return data

    def call(name: str, arguments: Any) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        data = rpc("tools/call", {"name": name, "arguments": arguments})
        result = data.get("result") or {}
        try:
            body = json.loads(((result.get("content") or [{}])[0]).get("text") or "{}")
        except ValueError:
            body = {}
        return data, body

    tools = rpc("tools/list").get("result", {}).get("tools", [])
    names = [t.get("name") for t in tools]
    submit_tool = next((t for t in tools if t.get("name") == "job_submit"), {})
    check("direct mode tools/list (fixed order, 13 tools): read_sample + job tools (incl. job_list / job_wait / "
          "job_revert) + workspace_list / workspace_read / workspace_search + action_list / action_run + model_list",
          names == ["read_sample", "job_submit", "job_get", "job_cancel", "job_list", "job_wait", "job_revert",
                    "workspace_list", "workspace_read", "workspace_search", "action_list", "action_run", "model_list"]
          and names == list(ps.DIRECT_TOOL_ORDER) and len(names) == 13, names)
    revert_tool = next((t for t in tools if t.get("name") == "job_revert"), {})
    check("job_submit description: no additional PC approval, direct edit, no automatic rollback but job_revert "
          "(destructiveHint); job_revert itself is destructive and takes job_id + dry_run only",
          "no additional approval" in submit_tool.get("description", "")
          and "no automatic rollback" in submit_tool.get("description", "")
          and "job_revert" in submit_tool.get("description", "")
          and submit_tool.get("annotations", {}).get("destructiveHint") is True
          and jobs.JOB_TOOLS[0]["annotations"]["destructiveHint"] is False
          and set(revert_tool.get("inputSchema", {}).get("properties", {})) == {"job_id", "dry_run"}
          and revert_tool.get("annotations", {}).get("destructiveHint") is True, revert_tool)
    init = rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                              "clientInfo": {"name": "selftest", "version": "0"}}).get("result", {})
    instructions = init.get("instructions", "")
    check("initialize instructions describe direct editing without additional approval (no automatic rollback, "
          "job_revert by hand) and ask to switch model / effort flexibly; they mention model_list / aliases and show "
          "the defaults (serverInfo.name gemini-local-agent-orchestrator)",
          "no additional approval" in instructions and "workspace" in instructions
          and "no automatic rollback" in instructions and "job_revert" in instructions
          and "model the user names" in instructions and "simple tasks" in instructions
          and "model_list" in instructions and "alias" in instructions
          and "defaults: " + jobs.describe_defaults(False) in instructions and "{model_defaults}" not in instructions
          and (init.get("serverInfo") or {}).get("name") == "gemini-local-agent-orchestrator", instructions)
    _, body = call("model_list", {})
    data, _ = call("model_list", {"engine": "claude"})
    check("model_list over authenticated /mcp: claude defaults / models (GPT disabled -> claude only); extra "
          "arguments -> INVALID_PARAMS",
          list(body.get("engines") or {}) == ["claude"]
          and ((body.get("engines") or {}).get("claude") or {}).get("defaults", {}).get("edit")
          == {"model": "claude-opus-5-5", "effort": "xhigh"}
          and {"id": "claude-opus-5-5", "aliases": ["opus"]}
          in (((body.get("engines") or {}).get("claude") or {}).get("models") or [])
          and "Unlisted new model IDs" in str(body.get("note"))
          and data.get("error", {}).get("code") == core.INVALID_PARAMS, (body, data))
    r = c.get("/.well-known/oauth-protected-resource/mcp", base_url=base)
    pr_md = r.get_json(silent=True) or {}
    check("protected resource metadata mentions direct edit without PC-side approval (resource_name "
          "gemini-local-agent-orchestrator, scope mcp:bridge)",
          "without additional PC-side approval" in str(pr_md.get("resource_name"))
          and str(pr_md.get("resource_name")).startswith("gemini-local-agent-orchestrator (")
          and pr_md.get("scopes_supported") == ["mcp:bridge"], pr_md)
    r = c.get("/oauth/authorize", base_url=base, query_string={
        "response_type": "code", "client_id": client_id, "redirect_uri": redirect, "state": "s",
        "code_challenge": "A" * 43, "code_challenge_method": "S256"})
    check("login page states direct changes without additional PC-side approval",
          r.status_code == 200 and "PC側での追加承認なし".encode() in r.data and "直接変更".encode() in r.data,
          r.status_code)

    # 改行は LF で書く (write_text は Windows で CRLF に変換し、workspace_read はバイト列どおり返すため)
    (ws / "hello.txt").write_bytes("hello from the workspace\n".encode("utf-8"))
    _, body = call("workspace_list", {})
    _, read = call("workspace_read", {"path": "hello.txt"})
    check("workspace_list / workspace_read work over authenticated /mcp",
          any(e.get("name") == "hello.txt" for e in body.get("entries", []))
          and read.get("text") == "hello from the workspace\n", (body, read))
    data, _ = call("workspace_read", {"path": "hello.txt", "root": "C:\\"})
    check("workspace_read over /mcp rejects extra arguments", data.get("error", {}).get("code") == core.INVALID_PARAMS)
    data, body = call("job_submit", {"instruction": "EDIT via HTTP"})
    job_id = str(body.get("job_id") or "")
    check("job_submit over /mcp -> accepted (auto start; the runner is started only by main)",
          (data.get("result") or {}).get("isError") is False and "automatically" in str(body.get("message"))
          and not jm.runner_started and not NeverLauncher.called, body)
    if job_id:
        call("job_cancel", {"job_id": job_id})
    check("no /mcp response contains the absolute workspace path", not leaks(responses, ws))


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
    if sys.platform != "win32":
        print("workspace_selftest.py requires Windows.")
        return 1
    tmp = Path(tempfile.mkdtemp(prefix="workspace-selftest-"))
    managers: List[jobs.JobManager] = []
    log = io.StringIO()
    try:
        fake = tmp / "fake_cli.py"
        fake.write_text(FAKE_CLI, encoding="utf-8")
        launcher = jobs.SubprocessLauncher([sys.executable, "-I", str(fake)], jobs.build_child_env(os.environ))
        if create_junction is None:
            print("[SKIP] junction checks (_winapi.CreateJunction is not available)")
        with contextlib.redirect_stderr(log):
            try:
                ws = tmp / "ws"
                ws.mkdir()
                check_root_rules(tmp, ws)
                empty = tmp / "empty"
                empty.mkdir()
                check("empty workspace: scan / snapshot return an empty manifest",
                      workspace.scan(empty) == ({}, []) and workspace.snapshot(empty, tmp / "empty-snap")[0] == {})
                build_tree(ws, tmp / "outside")
                check_tools(ws, tmp / "outside")
                check_direct_jobs(tmp, launcher, managers)
                http_ws = tmp / "http-ws"
                http_ws.mkdir()
                check_http(tmp, http_ws, managers)
            finally:
                for jm in managers:
                    with contextlib.suppress(Exception):
                        jm.shutdown(timeout=60)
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
