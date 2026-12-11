#!/usr/bin/env python3
"""編集ジョブのローカル承認 CLI (運用者専用)。

HTTP やネットワークの窓口は持たない (Funnel 経由の要求もループバックから来たように見えるため、
管理操作はこの CLI だけで行う)。approve / reject は対話端末でのみ実行でき、指示文の全文を
(制御文字・不可視文字はエスケープして) 表示したうえで、job_id の末尾 6 文字の入力を求める。
記録するのは .jobs/<job_id>/approval.json だけ。実行はゲートウェイ (public_server.py) が行う。

usage:
  python job_admin.py list
  python job_admin.py show <job_id>
  python job_admin.py approve <job_id>
  python job_admin.py reject <job_id>
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import jobs


def _local_time(ts: Any) -> str:
    if not isinstance(ts, (int, float)) or isinstance(ts, bool):
        return "-"
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def _fail(message: str) -> int:
    print(f"error: {message}", file=sys.stderr)
    return 1


def _load(job_id: str) -> Tuple[Optional[Path], Optional[Dict[str, Any]], str]:
    if not jobs.JOB_ID_RE.fullmatch(job_id):
        return None, None, "job_id must be 32 lowercase hex characters (see: python job_admin.py list)"
    job_dir = jobs.JOBS_ROOT / job_id
    try:
        jobs.ensure_plain_dir(jobs.JOBS_ROOT)
        jobs.ensure_plain_dir(job_dir)
    except jobs.UnsafeTree:
        return None, None, "job not found"
    rec = jobs.read_json(job_dir / "job.json")
    if not isinstance(rec, dict) or rec.get("job_id") != job_id:
        return None, None, "the job record is missing or broken"
    return job_dir, rec, ""


def _instruction(job_dir: Path, rec: Dict[str, Any]) -> Tuple[Optional[str], bool]:
    """(指示文, 提出時の SHA-256 と一致するか)。"""
    try:
        data = (job_dir / "instruction.md").read_bytes()
    except OSError:
        return None, False
    return data.decode("utf-8", "replace"), jobs.sha256_hex(data) == rec.get("instruction_sha256")


def _print_job(job_id: str, rec: Dict[str, Any], text: Optional[str]) -> None:
    sha = str(rec.get("instruction_sha256") or "")
    print("=" * 72)
    print(f"Job ID      : {job_id}")
    print(f"State       : {rec.get('state')}" + (f" ({rec.get('reason')})" if rec.get("reason") else ""))
    print(f"Submitted   : {_local_time(rec.get('created_at'))}    "
          f"approval expires: {_local_time(rec.get('expires_at'))}")
    print(f"Instruction : {rec.get('instruction_chars')} characters, sha256 {sha[:16]}...")
    if rec.get("mode") == "direct":
        target = ("the workspace folder itself (direct edit; started automatically, no approval)"
                  if rec.get("auto_start") else "the workspace folder itself (direct edit; runs after this approval)")
    else:
        target = "a fresh copy of job_seed/dummy_project (this job's work folder only)"
    print("Target      : " + target)
    if rec.get("engine") == jobs.ENGINE_GPT:
        print(f"Worker      : GPT via Codex CLI, model {rec.get('model') or jobs.CODEX_MODEL}, "
              f"effort {rec.get('effort') or jobs.CODEX_EFFORT}, "
              "workspace-write sandbox (can run commands; writes only to the target folder; no network)")
        print("WARNING     : GPT's sandbox can READ files outside the target folder (other drives, ~/.codex, "
              "~/.claude, Documents). Reject instructions that ask it to read or report such files.")
        print("              GPT also follows AGENTS.md and runs scripts found in the folder, which earlier jobs "
              "(Claude's too) may have written: check those as well, not only the instruction below.")
    else:
        print(f"Worker      : Claude Code, model {rec.get('model') or jobs.CLAUDE_MODEL}, "
              f"effort {rec.get('effort') or jobs.CLAUDE_EFFORT}, tools Read/Edit/Write")
    print("Worker input: a fixed preamble (edit-only; not commands) followed by the instruction below")
    print("Control and invisible characters are shown escaped (for example \\x1b, \\u202e).")
    print("-" * 72)
    for line in jobs.escape_for_terminal(text or "").split("\n"):
        print(f"  | {line}")
    print("-" * 72)


def cmd_list(_: argparse.Namespace) -> int:
    rows = []
    for job_id in jobs.list_job_ids(jobs.JOBS_ROOT):
        job_dir = jobs.JOBS_ROOT / job_id
        rec = jobs.read_json(job_dir / "job.json")
        if not isinstance(rec, dict):
            rows.append((0.0, job_id, "?", "", ""))
            continue
        text, _ = _instruction(job_dir, rec)
        preview = jobs.escape_for_terminal((text or "").split("\n", 1)[0])[:48]
        created = rec.get("created_at") if isinstance(rec.get("created_at"), (int, float)) else 0.0
        engine = str(rec.get("engine") or jobs.ENGINE_CLAUDE)
        rows.append((created, job_id, str(rec.get("state")), str(rec.get("reason") or ""), f"[{engine}] {preview}"))
    if not rows:
        print("no jobs")
        return 0
    for created, job_id, state, reason, preview in sorted(rows):
        print(f"{job_id}  {_local_time(created)}  {state:<9}  {reason:<26}  {preview}")
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    job_dir, rec, problem = _load(args.job_id)
    if job_dir is None or rec is None:
        return _fail(problem)
    text, ok = _instruction(job_dir, rec)
    if not ok:
        print("WARNING: instruction.md is missing or does not match the submitted hash.")
    _print_job(args.job_id, rec, text)
    for label, path in (("Report", job_dir / "report" / "report.md"), ("Diff", job_dir / "diff" / "changes.diff")):
        if path.is_file():
            print(f"{label:<12}: {path}")
    return 0


def cmd_decide(args: argparse.Namespace) -> int:
    decision = args.command  # "approve" / "reject"
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return _fail(f"{decision} must be run in an interactive terminal (stdin/stdout must not be redirected)")
    job_dir, rec, problem = _load(args.job_id)
    if job_dir is None or rec is None:
        return _fail(problem)
    if rec.get("state") != jobs.PENDING:
        return _fail(f"the job is {rec.get('state')}, not pending")
    if time.time() >= float(rec.get("expires_at") or 0):
        return _fail("the approval window has expired")
    if (job_dir / "approval.json").exists():
        return _fail("a decision has already been recorded for this job")
    text, ok = _instruction(job_dir, rec)
    if text is None or not ok:
        return _fail("instruction.md is missing or does not match the submitted hash; refusing")

    _print_job(args.job_id, rec, text)
    tail = args.job_id[-jobs.APPROVAL_TAIL_CHARS:]
    try:
        answer = input(f"Type the last {jobs.APPROVAL_TAIL_CHARS} characters of the job ID to "
                       f"{decision.upper()} (anything else cancels): ")
    except EOFError:
        answer = ""
    if answer.strip() != tail:
        print("Cancelled. Nothing was recorded.")
        return 1

    # 入力を待つ間に状態が変わっていないか再確認する
    _, current, problem = _load(args.job_id)
    if (current is None or current.get("state") != jobs.PENDING
            or time.time() >= float(current.get("expires_at") or 0)
            or current.get("instruction_sha256") != rec.get("instruction_sha256")):
        return _fail("the job changed while waiting (no longer pending, or expired). Nothing was recorded.")
    try:
        jobs.write_decision(job_dir, args.job_id, decision, str(rec["instruction_sha256"]))
    except FileExistsError:
        return _fail("a decision has already been recorded for this job")
    except OSError as exc:
        return _fail(f"could not record the decision ({type(exc).__name__})")
    if decision == "approve":
        print("Approved. The running bridge starts the job within a few seconds (see its log).")
    else:
        print("Rejected. The job will not run.")
    return 0


def main(argv: Optional[list] = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
    parser = argparse.ArgumentParser(description="Local approval CLI for gemini-local-agent-orchestrator edit jobs.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="list jobs").set_defaults(func=cmd_list)
    for name, func, text in (("show", cmd_show, "show a job and its full instruction"),
                             ("approve", cmd_decide, "approve a pending job (interactive)"),
                             ("reject", cmd_decide, "reject a pending job (interactive)")):
        p = sub.add_parser(name, help=text)
        p.add_argument("job_id")
        p.set_defaults(func=func)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
