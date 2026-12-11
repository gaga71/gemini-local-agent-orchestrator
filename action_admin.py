#!/usr/bin/env python3
r"""ローカルアクション (actions.json) の登録・確認・試運転 CLI (運用者専用)。

MCP からはアクションを登録・変更できない。登録はこの CLI (または actions.json の手編集) だけで行う。

usage:
  python -X utf8 action_admin.py list
  python -X utf8 action_admin.py show <name>
  python -X utf8 action_admin.py add-cli <name> --desc "..." [--cwd DIR] [--input required|optional|none]
        [--ext .txt] [--timeout 900] [--stdin] [--env K=V]... [--allow-leading-dash] [--force] -- <exe> <args...>
  python -X utf8 action_admin.py add-http <name> --desc "..." --url http://127.0.0.1:8000/api/generate
        [--method POST] [--field K=V]... [--json-file PATH] [--body-text STR] [--header K:V]...
        [--response file|text] [--input required|optional|none] [--ext .json] [--timeout 300] [--force]
  python -X utf8 action_admin.py add-mcp <name> --desc "..." --tool <tool_name> [--cwd DIR] [--arg K=V]...
        [--args-file PATH] [--input required|optional|none] [--response text|file] [--ext .txt] [--timeout 120]
        [--env K=V]... [--force] -- <exe> <args...>
  python -X utf8 action_admin.py remove <name>
  python -X utf8 action_admin.py test <name> [--text "こんにちは" | --input-file PATH] [--workspace C:\workspace]

例 (PowerShell。プレースホルダは必ず単引用符で囲む):
  python -X utf8 action_admin.py add-cli count_lines --desc "作業フォルダ内のファイルの行数を数える (読み取りのみ)" `
      --timeout 60 -- C:\path\to\python.exe -I -c `
      'import sys, pathlib; print(len(pathlib.Path(sys.argv[1]).read_bytes().splitlines()))' '{input}'
  python -X utf8 action_admin.py add-cli convert_file --desc "Markdown を HTML に変換する" --ext .html `
      --cwd C:\path\to\mytool -- C:\path\to\mytool\mytool.exe --in '{input}' --out '{output}'
  python -X utf8 action_admin.py add-http local_api --desc "ローカル API でテキストから結果を生成する" `
      --url http://127.0.0.1:8000/api/generate --field prompt='{text}' --field max_items=20 --ext .json
  python -X utf8 action_admin.py add-mcp summarize --desc "ローカル MCP サーバーの summarize ツールで要約する" `
      --tool summarize --arg 'text={text}' --timeout 120 -- C:\path\to\server.exe --stdio
  python -X utf8 action_admin.py test convert_file --input-file C:\workspace\README.md

add-mcp は stdio の MCP サーバー (-- の後ろの起動コマンド) の決まった 1 ツール (--tool) を登録する。プレースホルダを
置換するのは --arg / --args-file の値 (ツールの arguments の文字列値) だけで、起動コマンド・--cwd・--env には使えない。

標準ライブラリのみ。
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import subprocess
import sys
import time
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import actions

TEST_ROOT = actions.BASE_DIR / ".action-test"
TAIL_CHARS = 2000
ARG_PREVIEW_CHARS = 300
BODY_PREVIEW_CHARS = 1000

PS_HINT = ("ヒント: PowerShell では {input} {text} {output} {workspace} を '{input}' のように単引用符で囲んでください"
           "（囲まないとスクリプトブロック扱いになり、波かっこが消えて input などの文字だけが渡ります）。")

PLACEHOLDER_HELP = """\
プレースホルダ (実行時に置換される):
  {input}      入力ファイルの絶対パス (MCP の input_path = 作業フォルダからの相対パスを解決したもの)
  {text}       テキスト (MCP の text)
  {output}     出力ファイルの絶対パス (ブリッジが決める。--ext の拡張子付き)
  {workspace}  作業フォルダの絶対パス
PowerShell では '{text}' のように単引用符で囲むこと (囲まないと波かっこが消える)。
"""


class AdminError(Exception):
    """利用者向けのエラー (main で error: として表示し、終了コード 1)。"""


# ---------------------------------------------------------------------------
# 表示の補助
# ---------------------------------------------------------------------------

def _esc(text: str, keep_newlines: bool = False) -> str:
    """端末表示用。制御文字・不可視文字 (双方向制御など) をエスケープ表記にする。"""
    out: List[str] = []
    for ch in text:
        if (keep_newlines and ch == "\n") or ch.isprintable():
            out.append(ch)
        else:
            cp = ord(ch)
            out.append(f"\\x{cp:02x}" if cp < 0x100 else f"\\u{cp:04x}" if cp < 0x10000 else f"\\U{cp:08x}")
    return "".join(out)


def _preview(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + f"... (全 {len(text)} 文字)"


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    if sys.platform == "win32":
        with suppress(LookupError):
            return data.decode("mbcs", "replace")   # 日本語 Windows の CLI は cp932 で出すことが多い
    return data.decode("utf-8", "replace")


def _print_tail(label: str, data: bytes) -> None:
    text = _decode(data).replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
    if not text:
        print(f"{label:<12}: (なし)")
        return
    omitted = max(0, len(text) - TAIL_CHARS)
    print(f"{label:<12}: 末尾 {min(len(text), TAIL_CHARS)} 文字" + (f" (先頭 {omitted} 文字を省略)" if omitted else ""))
    for line in text[-TAIL_CHARS:].split("\n"):
        print(f"  | {_esc(line)}")


def _print_action(name: str, d: Dict[str, Any]) -> None:
    takes_text, takes_input = actions.accepted_inputs(d)
    accepts = [label for label, ok in (("text", takes_text), ("input file", takes_input)) if ok]
    print(f"Name        : {name}")
    print(f"Type        : {d['type']}")
    print(f"Description : {_esc(d['description'])}")
    print(f"Input       : {d['input']}" + (f" (受け取るもの: {', '.join(accepts)})" if accepts else ""))
    if actions.produces_output(d):
        print(f"Output file : {d['output_ext'] or '(拡張子なし)'}")
    else:
        print("Output file : なし")
    print(f"Timeout     : {d['timeout_sec']} s")
    if d["type"] == "cli":
        print("Command     :")
        for i, arg in enumerate(d["argv"]):
            print(f"  [{i}] {_esc(arg)}")
        print(f"Cwd         : {_esc(d['cwd']) if d['cwd'] else '(作業フォルダ)'}")
        print(f"Stdin       : {'text を UTF-8 で渡す' if d['stdin'] else 'なし'}")
        if d.get("allow_leading_dash"):
            print("Leading dash: 許可 (置換した値が - や / で始まってもそのまま渡す。オプションとして解釈されうる)")
        for key, value in d["env"].items():
            print(f"Env         : {key}={_esc(value)}")
    elif d["type"] == "mcp":
        server = d["server"]
        print("MCP server  : (stdio。プレースホルダは置換しない)")
        for i, arg in enumerate(server["argv"]):
            print(f"  [{i}] {_esc(arg)}")
        print(f"Server cwd  : {_esc(server['cwd']) if server['cwd'] else '(作業フォルダ)'}")
        for key, value in server["env"].items():
            print(f"Server env  : {key}={_esc(value)}")
        print(f"Tool        : {_esc(d['tool'])}")
        print("Arguments   : (文字列値のプレースホルダを置換する)")
        for line in json.dumps(d["arguments"], ensure_ascii=False, indent=2).split("\n"):
            print(f"  {_esc(line)}")
        print("Response    : " + ("結果 (最初の画像・音声などのバイナリ、無ければテキスト) をファイルに保存 (file)"
                                  if d["response"] == "file" else "結果をテキストとして返す (text)"))
    else:
        print(f"Request     : {d['method']} {_esc(d['url'])}")
        for key, value in d["headers"].items():
            print(f"Header      : {key}: {_esc(value)}")
        if "body" in d:
            print("Body (JSON) :")
            for line in json.dumps(d["body"], ensure_ascii=False, indent=2).split("\n"):
                print(f"  {_esc(line)}")
        if "body_text" in d:
            print("Body (text) :")
            for line in d["body_text"].split("\n"):
                print(f"  | {_esc(line)}")
        print(f"Response    : {'本文をファイルに保存 (file)' if d['response'] == 'file' else '本文をテキストとして返す (text)'}")


# ---------------------------------------------------------------------------
# 読み込み・登録の補助
# ---------------------------------------------------------------------------

def _check_name(name: str) -> None:
    if actions.name_problem(name):
        raise AdminError("名前は英小文字で始まり、英小文字・数字・_ だけの 32 文字以内にしてください "
                         "(con / nul / com1 などの Windows デバイス名は不可)")


def _read_raw() -> Dict[str, Any]:
    try:
        return actions.read_actions_file()
    except actions.ActionError as exc:
        raise AdminError(f"{exc}。actions.json を直してから再実行してください。") from None


def _get_action(name: str) -> Dict[str, Any]:
    acts, _ = actions.load_actions()
    if name in acts:
        return acts[name]
    raw = _read_raw()
    if name in raw:
        _, problem = actions.validate_action(name, raw[name])
        raise AdminError(f"'{name}' の定義が不正です: {problem}")
    raise AdminError(f"'{name}' は登録されていません (一覧: python -X utf8 action_admin.py list)")


def _norm_ext(ext: Optional[str]) -> str:
    if not ext:
        return ""
    ext = ext.strip().lower()
    return ext if ext.startswith(".") else "." + ext


def _resolve_exe(exe: str) -> str:
    """実行ファイルを絶対パスにする (存在しなければ拒否)。ブリッジ起動時の PATH に依存しないようにするため。"""
    if actions.has_placeholder(exe):
        raise AdminError("実行ファイル (-- の直後) にはプレースホルダを使えません")
    if Path(exe).is_absolute() or "\\" in exe or "/" in exe:
        if not Path(exe).is_file():
            raise AdminError(f"実行ファイルが見つかりません: {exe}")
        return os.path.abspath(exe)
    found = shutil.which(exe)
    if not found:
        raise AdminError(f"実行ファイルが PATH 上に見つかりません: {exe} (フルパスで指定してください)")
    return os.path.abspath(found)


def _resolve_cwd(cwd: Optional[str]) -> str:
    if not cwd:
        return ""
    if actions.has_placeholder(cwd):
        return cwd   # {workspace} を含む。実在は実行時に確かめる
    if not Path(cwd).is_dir():
        raise AdminError(f"cwd のフォルダが存在しません: {cwd}")
    return os.path.abspath(cwd)


def _parse_env(items: List[str]) -> Dict[str, str]:
    env: Dict[str, str] = {}
    for item in items:
        key, sep, value = item.partition("=")
        if not sep or not key:
            raise AdminError(f"--env は K=V の形で指定してください: {item}")
        env[key] = value
    return env


def _load_json_file(path: str, option: str) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except OSError as exc:
        raise AdminError(f"{option} を読めません: {exc}") from None
    except ValueError as exc:
        raise AdminError(f"{option} が JSON として不正です: {exc}") from None


def _field_value(raw: str) -> Any:
    """--field の値。JSON の数値・真偽・null (と "..." の JSON 文字列) はその値、それ以外は文字列のまま。"""
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return raw
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    return raw   # オブジェクト・配列・NaN などは文字列として扱う (構造が要るなら --json-file)


def _bare_word_warnings(defn: Dict[str, Any]) -> List[str]:
    bare = sorted({s for s in actions.template_strings(defn) if s in actions.PLACEHOLDERS})
    return [f"値がちょうど '{w}' の引数があります。{{{w}}} のつもりなら PowerShell では '{{{w}}}' と単引用符で"
            "囲んでください。" for w in bare]


def _register(name: str, defn: Dict[str, Any], force: bool) -> int:
    _check_name(name)
    kind = defn["type"]
    for warning in _bare_word_warnings(defn):
        print("注意: " + warning)
    takes_any = (actions.uses_placeholder(defn, "text") or actions.uses_placeholder(defn, "input")
                 or (kind == "cli" and bool(defn.get("stdin"))))
    receivers = "{input} / {text}" + {"cli": " / --stdin", "mcp": " (--arg / --args-file の値に置く)"}.get(kind, "")
    mode = defn.get("input")
    if mode != "none" and not takes_any:
        if mode is None:
            raise AdminError(f"入力の受け口 ({receivers}) がありません。入力を取らないアクションなら "
                             f"--input none を指定してください。\n{PS_HINT}")
        raise AdminError(f"--input {mode} ですが入力の受け口 ({receivers}) がありません。\n{PS_HINT}")
    if mode == "none" and takes_any:
        raise AdminError(f"--input none ですが {receivers} が使われています。--input を外すか "
                         "required / optional にしてください。")
    ext = defn.get("output_ext") or ""
    file_response = kind in ("http", "mcp") and defn.get("response", "file" if ext else "text") == "file"
    if ext and not file_response and not actions.uses_placeholder(defn, "output"):
        where = {"cli": "コマンドの引数", "http": "URL・ヘッダ・本文",
                 "mcp": "ツールの引数 (--arg / --args-file の値)"}.get(kind, "定義")
        raise AdminError(f"--ext {ext} を指定しましたが{where}に {{output}} がありません。出力先として "
                         f"'{{output}}' を入れてください。\n{PS_HINT}")
    norm, problem = actions.validate_action(name, defn)
    if norm is None:
        raise AdminError(f"定義が不正です: {problem}" + (f"\n{PS_HINT}" if problem and "{" in problem else ""))
    if actions.produces_output(norm) and not norm["output_ext"]:
        print("注意: 出力ファイルに拡張子が付きません (--ext .txt などの指定を推奨)。")
    if (kind == "cli" and Path(norm["argv"][0]).suffix.lower() in (".bat", ".cmd")
            and actions.uses_placeholder(norm, "text")):
        print("注意: .bat/.cmd に {text} を渡すと、\" % ! ^ & | < > や改行を含むテキストは実行時に拒否されます "
              "(--stdin の利用を推奨)。")

    raw = _read_raw()
    existed = name in raw
    if existed and not force:
        raise AdminError(f"'{name}' は登録済みです。上書きするには --force を付けてください。")
    raw[name] = norm
    actions.save_actions(raw)
    print(("更新" if existed else "登録") + f"しました: {name}  ({actions.ACTIONS_FILE})")
    _print_action(name, norm)
    takes_text, takes_input = actions.accepted_inputs(norm)
    example = " --text 'テスト'" if takes_text else " --input-file <ファイル>" if takes_input else ""
    print(f"\n試運転: python -X utf8 action_admin.py test {name}{example}")
    return 0


# ---------------------------------------------------------------------------
# サブコマンド
# ---------------------------------------------------------------------------

def cmd_list(_: argparse.Namespace) -> int:
    acts, errors = actions.load_actions()
    for problem in errors:
        print(f"warning: 読み込めない定義を飛ばしました: {_esc(problem)}", file=sys.stderr)
    if not acts:
        print("登録済みのアクションはありません (登録: add-cli / add-http / add-mcp)")
        return 0
    for name in sorted(acts):
        d = acts[name]
        takes_text, takes_input = actions.accepted_inputs(d)
        accepts = "+".join(x for x, ok in (("text", takes_text), ("file", takes_input)) if ok) or "-"
        out = (d["output_ext"] or "file") if actions.produces_output(d) else "-"
        print(f"{name:<24} {d['type']:<4}  input={d['input']:<8} [{accepts:<9}]  out={out:<6} "
              f"{d['timeout_sec']:>5}s  {_esc(d['description'])[:60]}")
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    _print_action(args.name, _get_action(args.name))
    return 0


def cmd_add_cli(args: argparse.Namespace) -> int:
    _check_name(args.name)
    command: List[str] = args.command_argv
    if not command:
        raise AdminError("実行するコマンドを -- の後ろに書いてください。\n"
                         "例: python -X utf8 action_admin.py add-cli convert_file --desc \"ファイル変換\" --ext .html "
                         "-- C:\\path\\to\\mytool\\mytool.exe --in '{input}' --out '{output}'\n"
                         "(Windows PowerShell 5.1 で -- が渡らない場合は '--' と引用符で囲んでください)")
    defn: Dict[str, Any] = {
        "type": "cli", "description": args.desc, "argv": [_resolve_exe(command[0]), *command[1:]],
        "cwd": _resolve_cwd(args.cwd), "output_ext": _norm_ext(args.ext), "stdin": bool(args.stdin),
        "env": _parse_env(args.env),
    }
    if args.timeout is not None:
        defn["timeout_sec"] = args.timeout
    if args.input is not None:
        defn["input"] = args.input
    if args.allow_leading_dash:
        defn["allow_leading_dash"] = True
    return _register(args.name, defn, args.force)


def cmd_add_http(args: argparse.Namespace) -> int:
    _check_name(args.name)
    body: Any = None
    if args.json_file:
        try:
            body = json.loads(Path(args.json_file).read_text(encoding="utf-8-sig"))
        except OSError as exc:
            raise AdminError(f"--json-file を読めません: {exc}") from None
        except ValueError as exc:
            raise AdminError(f"--json-file が JSON として不正です: {exc}") from None
        if not isinstance(body, (dict, list)):
            raise AdminError("--json-file の中身は JSON のオブジェクトか配列にしてください")
    if args.field:
        if isinstance(body, list):
            raise AdminError("--json-file が配列のときは --field を併用できません")
        body = dict(body or {})
        for item in args.field:
            key, sep, value = item.partition("=")
            if not sep or not key:
                raise AdminError(f"--field は K=V の形で指定してください: {item}")
            body[key] = _field_value(value)
    if args.body_text is not None and body is not None:
        raise AdminError("--body-text は --field / --json-file と同時に使えません")
    headers: Dict[str, str] = {}
    for item in args.header:
        key, sep, value = item.partition(":")
        if not sep or not key.strip():
            raise AdminError(f"--header は Name:Value の形で指定してください: {item}")
        headers[key.strip()] = value.strip()
    defn: Dict[str, Any] = {"type": "http", "description": args.desc, "method": args.method, "url": args.url,
                            "headers": headers, "output_ext": _norm_ext(args.ext)}
    if body is not None:
        defn["body"] = body
    if args.body_text is not None:
        defn["body_text"] = args.body_text
    if args.response is not None:
        defn["response"] = args.response
    if args.timeout is not None:
        defn["timeout_sec"] = args.timeout
    if args.input is not None:
        defn["input"] = args.input
    return _register(args.name, defn, args.force)


def cmd_add_mcp(args: argparse.Namespace) -> int:
    _check_name(args.name)
    command: List[str] = args.command_argv
    if not command:
        raise AdminError("MCP サーバー (stdio) の起動コマンドを -- の後ろに書いてください。\n"
                         "例: python -X utf8 action_admin.py add-mcp summarize --desc \"要約\" --tool summarize "
                         "--arg 'text={text}' -- C:\\path\\to\\server.exe --stdio\n"
                         "(Windows PowerShell 5.1 で -- が渡らない場合は '--' と引用符で囲んでください)")
    if any(actions.has_placeholder(arg) for arg in command):
        raise AdminError("MCP サーバーの起動コマンド (-- の後ろ) にはプレースホルダを使えません。"
                         "{text} などを置換するのは --arg / --args-file の値 (ツールの引数) だけです。")
    env = _parse_env(args.env)
    if any(actions.has_placeholder(value) for value in env.values()):
        raise AdminError("--env の値にはプレースホルダを使えません (置換するのは --arg / --args-file の値だけです)")
    arguments: Dict[str, Any] = {}
    if args.args_file:
        loaded = _load_json_file(args.args_file, "--args-file")
        if not isinstance(loaded, dict):
            raise AdminError("--args-file の中身は JSON のオブジェクト (ツールの arguments) にしてください")
        arguments.update(loaded)
    for item in args.arg:
        key, sep, value = item.partition("=")
        if not sep or not key:
            raise AdminError(f"--arg は K=V の形で指定してください: {item}")
        arguments[key] = _field_value(value)
    ext = _norm_ext(args.ext)
    if args.response == "file" and not ext:
        raise AdminError("--response file には --ext (保存するファイルの拡張子。.txt / .png など) が必要です")
    defn: Dict[str, Any] = {
        "type": "mcp", "description": args.desc, "tool": args.tool, "arguments": arguments, "output_ext": ext,
        "server": {"argv": [_resolve_exe(command[0]), *command[1:]], "cwd": _resolve_cwd(args.cwd), "env": env},
    }
    if args.response is not None:
        defn["response"] = args.response
    if args.timeout is not None:
        defn["timeout_sec"] = args.timeout
    if args.input is not None:
        defn["input"] = args.input
    return _register(args.name, defn, args.force)


def cmd_remove(args: argparse.Namespace) -> int:
    raw = _read_raw()
    if args.name not in raw:
        raise AdminError(f"'{args.name}' は登録されていません")
    del raw[args.name]
    actions.save_actions(raw)
    print(f"削除しました: {args.name}")
    return 0


def _kill_tree(proc: subprocess.Popen) -> None:
    if sys.platform == "win32":
        with suppress(OSError, subprocess.SubprocessError):
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, timeout=15)
    with suppress(OSError):
        proc.kill()


def _run(argv: List[str], cwd: Path, env: Dict[str, str], stdin: bytes,
         timeout: int) -> Tuple[Optional[int], bool, bytes, bytes, float]:
    """(終了コード, 時間切れか, stdout, stderr, 経過秒)。"""
    started = time.monotonic()
    try:
        proc = subprocess.Popen(argv, cwd=str(cwd), env=env, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as exc:
        raise AdminError(f"起動できませんでした: {type(exc).__name__}: {exc}") from None
    timed_out = False
    try:
        out, err = proc.communicate(stdin, timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_tree(proc)
        try:
            out, err = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:   # 孫プロセスがパイプを握ったまま
            out, err = b"", b""
    except KeyboardInterrupt:
        _kill_tree(proc)
        raise
    with suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=5)
    return proc.returncode, timed_out, out or b"", err or b"", time.monotonic() - started


def cmd_test(args: argparse.Namespace) -> int:
    defn = _get_action(args.name)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]
    test_dir = TEST_ROOT / args.name
    test_dir.mkdir(parents=True, exist_ok=True)
    if args.workspace:
        if not Path(args.workspace).is_dir():
            raise AdminError(f"--workspace のフォルダが存在しません: {args.workspace}")
        workspace = Path(os.path.abspath(args.workspace))
    else:
        workspace = test_dir
    input_abs: Optional[Path] = None
    if args.input_file:
        if not Path(args.input_file).is_file():
            raise AdminError(f"--input-file が見つかりません: {args.input_file}")
        input_abs = Path(os.path.abspath(args.input_file))
    text = args.text or ""
    problem = actions.check_run_inputs(defn, text=text, has_input=input_abs is not None)
    if problem:
        raise AdminError(f"{problem} (--text または --input-file で指定してください)")
    output_abs = test_dir / f"output-{stamp}{defn['output_ext']}" if actions.produces_output(defn) else None
    run_json = test_dir / f"run-{stamp}.json" if defn["type"] in ("http", "mcp") else None
    argv, cwd, env, stdin = actions.build_invocation(defn, text=text, input_abs=input_abs, output_abs=output_abs,
                                                     workspace=workspace, run_json_path=run_json)

    print("=" * 72)
    print(f"Test        : {args.name} ({defn['type']})")
    print(f"Test folder : {test_dir}")
    print(f"Workspace   : {workspace}" + ("" if args.workspace else " (--workspace 省略時はテスト用フォルダ)"))
    print(f"Cwd         : {cwd}")
    print("Argv        :")
    for i, arg in enumerate(argv):
        print(f"  [{i}] {_esc(_preview(arg, ARG_PREVIEW_CHARS))}")
    print(f"Stdin       : {f'{len(stdin)} bytes' if stdin else 'なし'}")
    if run_json is not None and defn["type"] == "mcp":
        request = json.loads(run_json.read_text(encoding="utf-8"))
        print("MCP server  :")
        for i, arg in enumerate(request["server"]["argv"]):
            print(f"  [{i}] {_esc(_preview(arg, ARG_PREVIEW_CHARS))}")
        print(f"Server cwd  : {request['server']['cwd']}")
        print(f"Tool        : {_esc(request['tool'])}")
        print(f"Arguments   : {_esc(_preview(json.dumps(request['arguments'], ensure_ascii=False), BODY_PREVIEW_CHARS))}")
    elif run_json is not None:
        request = json.loads(run_json.read_text(encoding="utf-8"))
        print(f"Request     : {request['method']} {_esc(_preview(request['url'], ARG_PREVIEW_CHARS))}")
        for key, value in request["headers"].items():
            print(f"Header      : {key}: {_esc(value)}")
        if request.get("body") is not None:
            print(f"Body        : {_esc(_preview(request['body'], BODY_PREVIEW_CHARS))}")
    if output_abs is not None:
        print(f"Output      : {output_abs}")
    print(f"Timeout     : {defn['timeout_sec']} s")
    if not cwd.is_dir():
        raise AdminError(f"cwd が存在しません: {cwd}")
    print("-" * 72, flush=True)

    code, timed_out, out, err, elapsed = _run(argv, cwd, env, stdin, defn["timeout_sec"])
    if timed_out:
        print(f"Exit code   : 時間切れ ({defn['timeout_sec']} s) で停止しました")
    else:
        print(f"Exit code   : {code}  ({elapsed:.1f} s)")
    _print_tail("Stdout", out)
    _print_tail("Stderr", err)
    ok = not timed_out and code == 0
    if output_abs is not None:
        try:
            size = output_abs.stat().st_size
        except OSError:
            print("Output size : 出力ファイルが作られていません")
            ok = False
        else:
            print(f"Output size : {size} bytes  ({output_abs})")
            ok = ok and size > 0
    print("Result      : " + ("OK" if ok else "NG"))
    return 0 if ok else 1


# ---------------------------------------------------------------------------
# 引数
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="action_admin.py", formatter_class=argparse.RawDescriptionHelpFormatter, epilog=PLACEHOLDER_HELP,
        description="Gemini から action_run で呼べるローカルアクション (actions.json) を管理する。")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    sub.add_parser("list", help="登録済みアクションの一覧").set_defaults(func=cmd_list)

    p = sub.add_parser("show", help="アクションの詳細")
    p.add_argument("name")
    p.set_defaults(func=cmd_show)

    timeout_help = (f"時間制限 (秒, {actions.MIN_TIMEOUT_SEC}-{actions.MAX_TIMEOUT_SEC}。"
                    f"既定 {actions.DEFAULT_TIMEOUT_SEC})")
    input_help = ("入力の扱い。required: text か input_path が必須 / optional: 任意 / none: 受け取らない。"
                  "省略時は {input} {text} があれば required、無ければエラー (入力なしは none を明示)")
    ext_help = "出力ファイルの拡張子 (.txt など)。指定時は {output} が必要 (http の --response file を除く)"

    p = sub.add_parser("add-cli", help="CLI アクションを登録 (コマンドは -- の後ろ)",
                       formatter_class=argparse.RawDescriptionHelpFormatter, epilog=PLACEHOLDER_HELP,
                       usage="%(prog)s <name> --desc TEXT [options] -- <exe> <args...>")
    p.add_argument("name", help="アクション名 (英小文字で始まり英小文字・数字・_、32 文字以内)")
    p.add_argument("--desc", required=True, help="Gemini に見せる説明")
    p.add_argument("--cwd", help="作業ディレクトリ (省略時は作業フォルダ)")
    p.add_argument("--input", choices=actions.INPUT_MODES, help=input_help)
    p.add_argument("--ext", help=ext_help)
    p.add_argument("--timeout", type=int, help=timeout_help)
    p.add_argument("--stdin", action="store_true", help="text を UTF-8 で標準入力へ渡す")
    p.add_argument("--env", action="append", default=[], metavar="K=V", help="追加の環境変数 (複数可)")
    p.add_argument("--allow-leading-dash", action="store_true",
                   help="置換した値が - や / で始まる引数も許可する (既定は拒否。値がツールのオプションとして解釈され"
                        "うるため、そのツールで問題ないと確認した場合だけ指定)")
    p.add_argument("--force", action="store_true", help="同名の定義を上書きする")
    p.set_defaults(func=cmd_add_cli)

    p = sub.add_parser("add-http", help="ローカル HTTP アクションを登録",
                       formatter_class=argparse.RawDescriptionHelpFormatter, epilog=PLACEHOLDER_HELP)
    p.add_argument("name", help="アクション名 (英小文字で始まり英小文字・数字・_、32 文字以内)")
    p.add_argument("--desc", required=True, help="Gemini に見せる説明")
    p.add_argument("--url", required=True,
                   help="http://127.0.0.1:PORT/... または http://localhost:PORT/... (パス・クエリに {text} 等を置ける)")
    p.add_argument("--method", type=str.upper, choices=actions.HTTP_METHODS, default="POST", help="既定 POST")
    p.add_argument("--field", action="append", default=[], metavar="K=V",
                   help="JSON 本文のフィールド (複数可)。値が JSON の数値・true/false/null ならその型、それ以外は文字列 "
                        "(数字を文字列にしたいときは '\"1\"' のように JSON 文字列で書く)")
    p.add_argument("--json-file", help="JSON 本文のひな形ファイル (--field で上書き・追加できる)")
    p.add_argument("--body-text", help="テキスト本文 (--field / --json-file とは併用不可)")
    p.add_argument("--header", action="append", default=[], metavar="K:V", help="追加ヘッダ (複数可)")
    p.add_argument("--response", choices=actions.RESPONSE_MODES,
                   help="file: 応答本文を出力ファイルに保存 / text: 応答本文をテキストとして返す "
                        "(省略時は --ext があれば file、無ければ text)")
    p.add_argument("--input", choices=actions.INPUT_MODES, help=input_help)
    p.add_argument("--ext", help=ext_help)
    p.add_argument("--timeout", type=int, help=timeout_help)
    p.add_argument("--force", action="store_true", help="同名の定義を上書きする")
    p.set_defaults(func=cmd_add_http)

    p = sub.add_parser("add-mcp", help="ローカル MCP サーバー (stdio) の 1 ツールを登録 (起動コマンドは -- の後ろ)",
                       formatter_class=argparse.RawDescriptionHelpFormatter,
                       epilog=PLACEHOLDER_HELP + "add-mcp で置換するのは --arg / --args-file の値だけ "
                       "(起動コマンド・--cwd・--env には使えない)。\n",
                       usage="%(prog)s <name> --desc TEXT --tool NAME [options] -- <exe> <args...>")
    p.add_argument("name", help="アクション名 (英小文字で始まり英小文字・数字・_、32 文字以内)")
    p.add_argument("--desc", required=True, help="Gemini に見せる説明")
    p.add_argument("--tool", required=True, help="呼び出す MCP ツールの名前 (tools/call の name。固定)")
    p.add_argument("--cwd", help="サーバーの作業ディレクトリ (省略時は作業フォルダ。プレースホルダ不可)")
    p.add_argument("--arg", action="append", default=[], metavar="K=V",
                   help="ツールの引数 (arguments) のフィールド (複数可)。値の型の規則は add-http の --field と同じ。"
                        "{text} などは値の中だけで置換される")
    p.add_argument("--args-file", help="arguments のひな形 JSON ファイル (オブジェクト。--arg で上書き・追加できる)")
    p.add_argument("--input", choices=actions.INPUT_MODES, help=input_help)
    p.add_argument("--response", choices=actions.RESPONSE_MODES,
                   help="text: ツールの結果をテキストとして返す / file: 結果 (最初の画像・音声などのバイナリ、無ければ"
                        "テキスト) を出力ファイルに保存 (--ext 必須)。省略時は --ext があれば file、無ければ text")
    p.add_argument("--ext", help="出力ファイルの拡張子 (.txt / .png など)。--response file のとき必須")
    p.add_argument("--timeout", type=int, help=timeout_help)
    p.add_argument("--env", action="append", default=[], metavar="K=V",
                   help="サーバーに渡す追加の環境変数 (複数可。プレースホルダ不可)")
    p.add_argument("--force", action="store_true", help="同名の定義を上書きする")
    p.set_defaults(func=cmd_add_mcp)

    p = sub.add_parser("remove", help="アクションを削除")
    p.add_argument("name")
    p.set_defaults(func=cmd_remove)

    p = sub.add_parser("test", help="アクションを試運転 (.action-test\\<name>\\ に出力)")
    p.add_argument("name")
    group = p.add_mutually_exclusive_group()
    group.add_argument("--text", help="{text} / stdin に渡すテキスト")
    group.add_argument("--input-file", help="{input} に渡すファイル")
    p.add_argument("--workspace", help="{workspace} と既定の cwd に使うフォルダ (省略時はテスト用フォルダ)")
    p.set_defaults(func=cmd_test)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    raw_args = list(sys.argv[1:] if argv is None else argv)
    command: List[str] = []
    if raw_args[:1] in (["add-cli"], ["add-mcp"]) and "--" in raw_args:
        cut = raw_args.index("--")
        raw_args, command = raw_args[:cut], raw_args[cut + 1:]
    parser = build_parser()
    args, extras = parser.parse_known_args(raw_args)
    if extras:
        if args.command == "add-cli":
            parser.error(f"認識できない引数: {' '.join(extras)}\n"
                         "実行するコマンドは -- の後ろに書いてください (例: ... -- C:\\path\\to\\mytool\\mytool.exe '{text}')。"
                         "Windows PowerShell 5.1 で -- が渡らない場合は '--' と引用符で囲んでください。")
        if args.command == "add-mcp":
            parser.error(f"認識できない引数: {' '.join(extras)}\n"
                         "MCP サーバーの起動コマンドは -- の後ろに書いてください (例: ... -- C:\\path\\to\\server.exe --stdio)。"
                         "Windows PowerShell 5.1 で -- が渡らない場合は '--' と引用符で囲んでください。")
        parser.error(f"認識できない引数: {' '.join(extras)}")
    args.command_argv = command
    try:
        return args.func(args)
    except (AdminError, actions.ActionError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("中断しました", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
