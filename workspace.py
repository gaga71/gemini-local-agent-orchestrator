#!/usr/bin/env python3
"""作業フォルダ (MCP_WORKSPACE_ROOT) の検査と、除外つきの一覧・読み取り・検索・スナップショット。

公開モードで MCP_WORKSPACE_ROOT が設定されたときだけ使う (直接編集モード)。
* root はローカル設定でのみ決まる。MCP から受け取るのは root からの相対パスだけ。
* 相対パスは 1 階層ずつ実在するエントリ名と照合する (8.3 短縮名などでは除外を回避できない)。
* リンク・ジャンクション・ハードリンクはたどらず、読まない。
* 秘密が入りがちな名前 (.git, .env, 鍵ファイル等) は一覧・読み取り・検索・差分の対象外。
  その代わり、編集ジョブの前後で fingerprint_excluded (中身を読まないメタデータの指紋) を比べて改ざんを検知する。
* MCP への応答には root の絶対パスを含めない。

標準ライブラリのみ。
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import stat
import sys
import threading
import time
from pathlib import Path
from typing import AbstractSet, Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Tuple

import server as core

EXCLUDED_DIRS = frozenset({".git", ".hg", ".svn", ".venv", "venv", "node_modules", "__pycache__",
                           ".private", ".jobs", ".claude", ".codex", ".gemini", ".antigravity", ".ssh", ".aws"})
EXCLUDED_FILES = frozenset({".npmrc", ".pypirc", ".netrc", ".git-credentials"})
EXCLUDED_SUFFIXES = (".pem", ".key", ".pfx", ".p12", ".dpapi")
ENV_ALLOWED = frozenset({".env.example", ".env.sample", ".env.template"})

LIST_LIMIT = 1000
READ_MAX_BYTES = 1024 * 1024
READ_MAX_CHARS = 64000
SEARCH_MAX_FILES = 3000
SEARCH_MAX_BYTES = 30 * 1024 * 1024
SEARCH_MAX_SECONDS = 5.0
SEARCH_MAX_HITS = 200
SEARCH_LINE_CHARS = 300
SEARCH_QUERY_CHARS = 200
SNAPSHOT_MAX_FILES = 5000
SNAPSHOT_MAX_BYTES = 100 * 1024 * 1024
SKIPPED_RECORD_LIMIT = 200
# skipped のうちリンク・reparse point の記録は別枠で数える (他の理由の記録で枠を埋めて、新しく作られたリンクを
# 記録から外せないように)。編集ジョブは実行前後のこの記録を比べ、増えていれば unsafe_work_tree にする。
# _walk は reparse point (ジャンクション等) も "link" として記録する ("reparse" は区別したときのために含めておく)。
LINK_SKIP_REASONS = frozenset({"link", "reparse"})
SKIPPED_LINK_RECORD_LIMIT = 1000
# fingerprint_excluded が走査するエントリ数の上限 (除外フォルダの中身を含む。node_modules などが大きくても
# 足りる値にする)。超えたら WorkspaceLimit (改ざん検知ができないので編集ジョブを始めない)。
FINGERPRINT_MAX_ENTRIES = 500_000

_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_DEVICE_RE = re.compile(r"(con|prn|aux|nul|com[0-9\u00b9\u00b2\u00b3]|lpt[0-9\u00b9\u00b2\u00b3]|conin\$|conout\$)",
                        re.IGNORECASE)
_BAD_NAME_RE = re.compile(r'[\x00-\x1f\x7f<>:"|?*]')
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_SEARCH_LOCK = threading.Lock()


class WorkspaceError(Exception):
    """利用者向けの理由。root の絶対パスは含めない。"""


class WorkspaceLimit(WorkspaceError):
    """件数・サイズ上限の超過。"""


def is_excluded(name: str) -> bool:
    low = name.lower()
    if low in EXCLUDED_DIRS or low in EXCLUDED_FILES or low.endswith(EXCLUDED_SUFFIXES):
        return True
    return low.startswith(".env") and low not in ENV_ALLOWED


def _is_link_like(st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & _REPARSE_POINT)


def _is_remote_drive(anchor: str) -> bool:
    if sys.platform != "win32":
        return False
    return ctypes.windll.kernel32.GetDriveTypeW(anchor) == 4  # DRIVE_REMOTE (ネットワークドライブ)


def check_root(raw: str, bridge_root: Path = core.BASE_DIR) -> Path:
    """既存のローカル絶対パスで、各階層が通常のディレクトリ (リンク・ジャンクションでない)、
    ドライブ直下そのものではなく、ブリッジ本体のフォルダと重ならないこと。実パスを返す。"""
    text = str(raw).strip()
    if not text:
        raise WorkspaceError("not set")
    if text.startswith(("\\\\", "//")):
        raise WorkspaceError("must be a local path (UNC / device paths are not allowed)")
    path = Path(text)
    if not path.is_absolute() or not path.drive:
        raise WorkspaceError("must be an absolute path such as C:\\workspace")
    if len(path.parts) < 2:
        raise WorkspaceError("must not be a drive root")
    if any(part in (".", "..") for part in path.parts[1:]):
        raise WorkspaceError("must not contain . or .. components")
    if _is_remote_drive(path.anchor):
        raise WorkspaceError("must be on a local drive (not a network drive)")
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current = current / part
        try:
            st = os.lstat(current)
        except OSError:
            raise WorkspaceError("does not exist (create the folder first)") from None
        if _is_link_like(st) or not stat.S_ISDIR(st.st_mode):
            raise WorkspaceError("every level must be a plain directory (no file, link or junction)")
    real = Path(os.path.realpath(path))
    a = os.path.normcase(str(real)).rstrip("\\/")
    b = os.path.normcase(os.path.realpath(bridge_root)).rstrip("\\/")
    if a == b or a.startswith(b + os.sep) or b.startswith(a + os.sep):
        raise WorkspaceError("must not overlap the bridge folder")
    return real


def _split(rel: Any) -> List[str]:
    if not isinstance(rel, str):
        raise WorkspaceError("path must be a string")
    if rel.startswith(("/", "\\")):
        raise WorkspaceError("path must be relative to the workspace")
    parts = [p for p in re.split(r"[\\/]", rel) if p]
    for part in parts:
        if part in (".", ".."):
            raise WorkspaceError("path must not contain . or ..")
        if _BAD_NAME_RE.search(part) or part[-1] in ". ":
            raise WorkspaceError("path contains a character that is not allowed")
        if _DEVICE_RE.fullmatch(part.split(".")[0].rstrip(" ")):
            raise WorkspaceError("path uses a reserved device name")
        if is_excluded(part):
            raise WorkspaceError("this path is excluded from the workspace tools")
    return parts


def resolve(root: Path, rel: Any) -> Tuple[Path, str, os.stat_result]:
    """相対パスを 1 階層ずつ実在のエントリ名と照合して解決する。(実パス, 実名の相対パス, lstat)。"""
    current = Path(root)
    st = os.lstat(current)
    names: List[str] = []
    for part in _split(rel):
        if not stat.S_ISDIR(st.st_mode):
            raise WorkspaceError("not a directory: " + "/".join(names))
        with os.scandir(current) as it:
            entries = [e.name for e in it]
        name = part if part in entries else next((e for e in entries if e.casefold() == part.casefold()), None)
        if name is None:
            raise WorkspaceError("not found: " + "/".join(names + [part]))
        if is_excluded(name):
            raise WorkspaceError("this path is excluded from the workspace tools")
        names.append(name)
        current = current / name
        st = os.lstat(current)
        if _is_link_like(st):
            raise WorkspaceError("links and junctions are not followed: " + "/".join(names))
    return current, "/".join(names), st


def _open_checked(path: Path, st: os.stat_result) -> Any:
    """lstat で確認したものと同じ通常ファイル (ハードリンクでない) であることを開いた後に確かめる。"""
    f = open(path, "rb")
    try:
        fst = os.fstat(f.fileno())
        if (fst.st_ino, fst.st_dev) != (st.st_ino, st.st_dev) or fst.st_nlink > 1 or not stat.S_ISREG(fst.st_mode):
            raise WorkspaceError("the file changed while it was being opened")
    except BaseException:
        f.close()
        raise
    return f


def _walk(start: Path, start_rel: str, on_skip: Optional[Callable[[str, str], None]],
          exclude_top: AbstractSet[str] = frozenset()) -> Iterator[Tuple[str, Path, os.stat_result]]:
    """除外名・リンク・ハードリンク等を飛ばして通常ファイルを列挙する (たどらない)。飛ばしたものは
    on_skip(相対パス, 理由) で知らせる。exclude_top (casefold 済みの名前) は start 直下 (prefix が空の階層) で
    だけ黙って飛ばす。"""

    def skip(rel: str, reason: str) -> None:
        if on_skip is not None:
            on_skip(rel, reason)

    stack: List[Tuple[Path, str]] = [(start, start_rel + "/" if start_rel else "")]
    while stack:
        directory, prefix = stack.pop()
        try:
            with os.scandir(directory) as it:
                entries = sorted(e.name for e in it)
        except OSError:
            skip(prefix.rstrip("/"), "unreadable")
            continue
        subdirs: List[Tuple[Path, str]] = []
        for name in entries:
            rel = prefix + name
            if not prefix and exclude_top and name.casefold() in exclude_top:
                continue  # 呼び出し側が明示した直下フォルダ (例: outputs)。skipped にも記録しない
            if is_excluded(name):
                skip(rel, "excluded")
                continue
            path = directory / name
            try:
                st = os.lstat(path)
            except OSError:
                skip(rel, "unreadable")
                continue
            if _is_link_like(st):
                skip(rel, "link")
            elif stat.S_ISDIR(st.st_mode):
                subdirs.append((path, rel + "/"))
            elif not stat.S_ISREG(st.st_mode):
                skip(rel, "not_regular")
            elif st.st_nlink > 1:
                skip(rel, "hardlink")
            else:
                yield rel, path, st
        stack.extend(reversed(subdirs))


def _plain_root(root: Path) -> Path:
    st = os.lstat(root)
    if _is_link_like(st) or not stat.S_ISDIR(st.st_mode):
        raise WorkspaceError("the workspace is not a plain directory")
    return Path(root)


def _copy_or_hash(path: Path, st: os.stat_result, target: Optional[Path]) -> Dict[str, Any]:
    digest = hashlib.sha256()
    size = 0
    with _open_checked(path, st) as fin:
        fout = open(target, "xb") if target is not None else None
        try:
            for chunk in iter(lambda: fin.read(1024 * 1024), b""):
                digest.update(chunk)
                size += len(chunk)
                if fout is not None:
                    fout.write(chunk)
        finally:
            if fout is not None:
                fout.close()
    return {"sha256": digest.hexdigest(), "size": size}


def _exclude_set(exclude_top: Optional[Iterable[str]]) -> AbstractSet[str]:
    if not exclude_top:
        return frozenset()
    if isinstance(exclude_top, str):
        exclude_top = (exclude_top,)
    return frozenset(str(name).casefold() for name in exclude_top if name)


def _manifest(root: Path, dst: Optional[Path], exclude_top: Optional[Iterable[str]] = None) -> Tuple[
        Dict[str, Dict[str, Any]], List[Dict[str, str]]]:
    root = _plain_root(root)
    if dst is not None:
        os.mkdir(dst)
    manifest: Dict[str, Dict[str, Any]] = {}
    skipped: List[Dict[str, str]] = []
    recorded = {True: 0, False: 0}  # リンク (LINK_SKIP_REASONS) か否かで別枠に数える

    def skip(rel: str, reason: str) -> None:
        link = reason in LINK_SKIP_REASONS
        if recorded[link] < (SKIPPED_LINK_RECORD_LIMIT if link else SKIPPED_RECORD_LIMIT):
            recorded[link] += 1
            skipped.append({"path": rel, "reason": reason})

    total = 0
    for rel, path, st in _walk(root, "", skip, _exclude_set(exclude_top)):
        total += st.st_size
        if len(manifest) >= SNAPSHOT_MAX_FILES or total > SNAPSHOT_MAX_BYTES:
            raise WorkspaceLimit(f"the workspace exceeds {SNAPSHOT_MAX_FILES} files / "
                                 f"{SNAPSHOT_MAX_BYTES // (1024 * 1024)} MB (excluded names not counted)")
        target = None
        if dst is not None:
            target = dst.joinpath(*rel.split("/"))
            target.parent.mkdir(parents=True, exist_ok=True)
        try:
            manifest[rel] = _copy_or_hash(path, st, target)
        except (OSError, WorkspaceError):
            if target is not None and os.path.lexists(target):
                os.unlink(target)  # 失敗すれば OSError のまま上げる (スナップショット失敗)
            skip(rel, "unreadable")
    return manifest, skipped


def scan(root: Path, exclude_top: AbstractSet[str] = frozenset()) -> Tuple[
        Dict[str, Dict[str, Any]], List[Dict[str, str]]]:
    """{相対パス: {"sha256", "size"}} と、対象外にしたものの一覧。
    exclude_top: root 直下で丸ごと除外するフォルダ名 (大文字小文字を区別しない。例: {"outputs"})。"""
    return _manifest(root, None, exclude_top)


def snapshot(root: Path, dst: Path, exclude_top: AbstractSet[str] = frozenset()) -> Tuple[
        Dict[str, Dict[str, Any]], List[Dict[str, str]]]:
    """root の対象ファイルを dst (新規作成) へコピーしながらハッシュする (差分比較用。編集には使わない)。
    exclude_top: scan と同じ (root 直下の指定フォルダをコピー・ハッシュの対象から外す)。"""
    return _manifest(root, dst, exclude_top)


def _meta_line(rel: str, st: os.stat_result) -> bytes:
    """指紋に入れる 1 エントリ分のメタデータ (中身は含めない)。フォルダは名前と種類だけ
    (中のファイルの一時的な作成・削除で変わる更新時刻は入れない)。"""
    if _is_link_like(st):
        kind = "l"
    elif stat.S_ISDIR(st.st_mode):
        return f"d\0{rel}\n".encode("utf-8", "surrogatepass")
    elif stat.S_ISREG(st.st_mode):
        kind = "f"
    else:
        kind = "o"
    return f"{kind}\0{rel}\0{st.st_size}\0{st.st_mtime_ns}\n".encode("utf-8", "surrogatepass")


def fingerprint_excluded(root: Path, *, exclude_top: Optional[Iterable[str]] = None) -> Dict[str, str]:
    """除外名 (.git・.claude・.codex・.gemini・.antigravity・.venv・venv・node_modules・.env*・鍵ファイル等) の改ざん検知用の指紋。
    これらはスナップショット・差分に出ないので、直接編集モードの編集ジョブは実行前後でこの指紋を比べる。

    返すのは {除外エントリの相対パス ("/" 区切り): SHA-256 (16 進)} だけ。値はそのエントリ以下のメタデータ
    (相対名・種類・サイズ・更新時刻 ns。フォルダは名前と種類だけ) を決まった順に連ねたもののハッシュで、
    ファイルの中身は読まない・返さない。root から除外名でないフォルダをたどって除外エントリを探し、見つけたら
    その下を丸ごと指紋にする。リンク・ジャンクションはどこでもたどらない (除外エントリの中ではリンク自体の
    メタデータだけを入れる)。読めないフォルダは目印を入れる (読める / 読めないが変わっても差になる)。
    exclude_top (大文字小文字を区別しない。例: {"outputs"}) は root 直下で丸ごと対象外。
    走査したエントリが FINGERPRINT_MAX_ENTRIES を超えたら WorkspaceLimit。

    更新時刻とサイズで比べるので、コマンドを実行できるワーカーが更新時刻まで戻した書き換えは検出できない
    (事後の検出であり、防止ではない)。"""
    root = _plain_root(root)
    top = _exclude_set(exclude_top)
    left = [FINGERPRINT_MAX_ENTRIES]

    def entries_of(directory: Path) -> Optional[List[os.DirEntry]]:
        found: List[os.DirEntry] = []
        try:
            with os.scandir(directory) as it:
                for entry in it:
                    left[0] -= 1
                    if left[0] < 0:
                        raise WorkspaceLimit(f"the workspace has more than {FINGERPRINT_MAX_ENTRIES} entries "
                                             "including excluded folders (.git, node_modules, ...); the check of "
                                             "excluded paths cannot run")
                    found.append(entry)
        except OSError:
            return None
        found.sort(key=lambda e: e.name)
        return found

    def stat_of(entry: os.DirEntry) -> Optional[os.stat_result]:
        try:
            return entry.stat(follow_symlinks=False)
        except OSError:
            return None

    def plain_dir(st: os.stat_result) -> bool:
        return stat.S_ISDIR(st.st_mode) and not _is_link_like(st)

    def unreadable(rel: str) -> bytes:
        return f"u\0{rel}\n".encode("utf-8", "surrogatepass")

    def digest_of(path: Path, st: os.stat_result) -> str:
        digest = hashlib.sha256(_meta_line("", st))
        if not plain_dir(st):
            return digest.hexdigest()
        stack: List[Tuple[Path, str]] = [(path, "")]
        while stack:
            directory, prefix = stack.pop()
            found = entries_of(directory)
            if found is None:
                digest.update(unreadable(prefix))
                continue
            subdirs: List[Tuple[Path, str]] = []
            for entry in found:
                rel = prefix + entry.name
                est = stat_of(entry)
                if est is None:
                    digest.update(unreadable(rel))
                    continue
                digest.update(_meta_line(rel, est))
                if plain_dir(est):
                    subdirs.append((Path(entry.path), rel + "/"))
            stack.extend(reversed(subdirs))
        return digest.hexdigest()

    result: Dict[str, str] = {}
    stack: List[Tuple[Path, str]] = [(root, "")]
    while stack:
        directory, prefix = stack.pop()
        found = entries_of(directory)
        if found is None:
            continue  # 除外名でないフォルダが読めない (差分側の skipped に unreadable として出る)
        subdirs: List[Tuple[Path, str]] = []
        for entry in found:
            if not prefix and top and entry.name.casefold() in top:
                continue
            st = stat_of(entry)
            if st is None:
                continue
            rel = prefix + entry.name
            if is_excluded(entry.name):
                result[rel] = digest_of(Path(entry.path), st)
            elif plain_dir(st):
                subdirs.append((Path(entry.path), rel + "/"))
        stack.extend(reversed(subdirs))
    return result


def list_dir(root: Path, rel: Any = "") -> Dict[str, Any]:
    path, real_rel, st = resolve(root, rel)
    if not stat.S_ISDIR(st.st_mode):
        raise WorkspaceError("not a directory: " + real_rel)
    with os.scandir(path) as it:
        names = sorted((e.name for e in it), key=str.casefold)
    entries: List[Dict[str, Any]] = []
    truncated = False
    for name in names:
        if is_excluded(name):
            continue
        if len(entries) >= LIST_LIMIT:
            truncated = True
            break
        try:
            est = os.lstat(path / name)
        except OSError:
            continue
        if _is_link_like(est):
            kind = "link"
        elif stat.S_ISDIR(est.st_mode):
            kind = "dir"
        elif not stat.S_ISREG(est.st_mode):
            kind = "other"
        else:
            kind = "hardlink" if est.st_nlink > 1 else "file"
        item: Dict[str, Any] = {"name": name, "type": kind}
        if kind == "file":
            item["size"] = est.st_size
        entries.append(item)
    return {"path": real_rel, "entries": entries, "truncated": truncated}


def read_file(root: Path, rel: Any) -> Dict[str, Any]:
    path, real_rel, st = resolve(root, rel)
    if not stat.S_ISREG(st.st_mode):
        raise WorkspaceError("not a regular file: " + real_rel)
    if st.st_nlink > 1:
        raise WorkspaceError("hard-linked files are not read: " + real_rel)
    if st.st_size > READ_MAX_BYTES:
        raise WorkspaceError(f"file is larger than {READ_MAX_BYTES // 1024} KB: " + real_rel)
    with _open_checked(path, st) as f:
        data = f.read(READ_MAX_BYTES + 1)
    if len(data) > READ_MAX_BYTES:
        raise WorkspaceError(f"file is larger than {READ_MAX_BYTES // 1024} KB: " + real_rel)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise WorkspaceError("not UTF-8 text: " + real_rel) from None
    return {"path": real_rel, "size": len(data), "text": text[:READ_MAX_CHARS],
            "truncated": len(text) > READ_MAX_CHARS}


def search(root: Path, query: str, path_prefix: Any = "") -> Dict[str, Any]:
    if not _SEARCH_LOCK.acquire(blocking=False):
        raise WorkspaceError("another search is running; retry shortly")
    try:
        start, start_rel, st = resolve(root, path_prefix)
        if not stat.S_ISDIR(st.st_mode):
            raise WorkspaceError("path_prefix must be a directory: " + start_rel)
        deadline = time.monotonic() + SEARCH_MAX_SECONDS
        hits: List[Dict[str, Any]] = []
        files = total = 0
        stopped: Optional[str] = None
        for rel, path, fst in _walk(start, start_rel, None):
            if time.monotonic() >= deadline:
                stopped = "time_limit"
            elif files >= SEARCH_MAX_FILES:
                stopped = "file_limit"
            elif total + min(fst.st_size, READ_MAX_BYTES) > SEARCH_MAX_BYTES:
                stopped = "byte_limit"
            if stopped:
                break
            if fst.st_size > READ_MAX_BYTES:
                continue  # 1 MB を超えるファイルは検索しない
            files += 1
            total += fst.st_size
            try:
                with _open_checked(path, fst) as f:
                    text = f.read(READ_MAX_BYTES + 1).decode("utf-8")
            except (OSError, WorkspaceError, UnicodeDecodeError):
                continue
            if query not in text:
                continue
            for number, line in enumerate(text.splitlines(), start=1):
                if query in line:
                    hits.append({"path": rel, "line": number, "text": line[:SEARCH_LINE_CHARS]})
                    if len(hits) >= SEARCH_MAX_HITS:
                        stopped = "hit_limit"
                        break
            if stopped:
                break
        return {"query": query, "path_prefix": start_rel, "files_searched": files, "hits": hits,
                "stopped": stopped}
    finally:
        _SEARCH_LOCK.release()


# ---------------------------------------------------------------------------
# MCP ツール (MCP_WORKSPACE_ROOT 設定時のみ公開)
# ---------------------------------------------------------------------------

_PATH_PROP = {"type": "string", "maxLength": 1000}
_READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}

WORKSPACE_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "workspace_list",
        "title": "List workspace folder",
        "description": ("List a folder in the workspace (path relative to the workspace root; default: the root). "
                        f"Up to {LIST_LIMIT} entries. Sensitive names (.git, .env, key files, etc.) are hidden; "
                        "links and junctions are shown but never followed."),
        "inputSchema": {"type": "object", "properties": {"path": {**_PATH_PROP, "description":
                                                                  "Folder path relative to the workspace root."}},
                        "additionalProperties": False},
        "annotations": _READ_ONLY,
    },
    {
        "name": "workspace_read",
        "title": "Read workspace file",
        "description": (f"Read a UTF-8 text file in the workspace (up to {READ_MAX_BYTES // 1024} KB; the first "
                        f"{READ_MAX_CHARS} characters are returned). Path is relative to the workspace root."),
        "inputSchema": {"type": "object", "properties": {"path": {**_PATH_PROP, "description":
                                                                  "File path relative to the workspace root."}},
                        "required": ["path"], "additionalProperties": False},
        "annotations": _READ_ONLY,
    },
    {
        "name": "workspace_search",
        "title": "Search workspace",
        "description": (f"Case-sensitive plain substring search in UTF-8 files of the workspace (optionally under "
                        f"path_prefix). Stops at {SEARCH_MAX_HITS} hits, {SEARCH_MAX_FILES} files, "
                        f"{SEARCH_MAX_BYTES // (1024 * 1024)} MB or {int(SEARCH_MAX_SECONDS)} seconds."),
        "inputSchema": {"type": "object", "properties": {
            "query": {"type": "string", "minLength": 1, "maxLength": SEARCH_QUERY_CHARS,
                      "description": "Text to find (no regular expressions)."},
            "path_prefix": {**_PATH_PROP, "description": "Folder to search in, relative to the workspace root."}},
            "required": ["query"], "additionalProperties": False},
        "annotations": _READ_ONLY,
    },
]
WORKSPACE_TOOL_NAMES = frozenset(tool["name"] for tool in WORKSPACE_TOOLS)
_TOOL_ARGS = {tool["name"]: (frozenset(tool["inputSchema"]["properties"]),
                             frozenset(tool["inputSchema"].get("required", ()))) for tool in WORKSPACE_TOOLS}


def _tool_result(payload: Mapping[str, Any], is_error: bool = False) -> Dict[str, Any]:
    text = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8", "replace").decode("utf-8")
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def call_tool(root: Path, name: str, arguments: Any) -> Dict[str, Any]:
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise core.JsonRpcError(core.INVALID_PARAMS, "arguments must be an object")
    if name not in _TOOL_ARGS:
        raise core.JsonRpcError(core.INVALID_PARAMS, "Unknown tool")
    allowed, required = _TOOL_ARGS[name]
    if not set(arguments) <= allowed or not required <= set(arguments):
        raise core.JsonRpcError(core.INVALID_PARAMS,
                                f"{name} accepts only: {', '.join(sorted(allowed))} (required: "
                                f"{', '.join(sorted(required)) or 'none'})")
    for key, value in arguments.items():
        if not isinstance(value, str):
            raise core.JsonRpcError(core.INVALID_PARAMS, f"{key} must be a string")
        if key != "query" and len(value) > _PATH_PROP["maxLength"]:
            raise core.JsonRpcError(core.INVALID_PARAMS, f"{key} is too long")
    if name == "workspace_search":
        query = arguments["query"]
        if not 1 <= len(query) <= SEARCH_QUERY_CHARS or _CONTROL_RE.search(query):
            raise core.JsonRpcError(core.INVALID_PARAMS,
                                    f"query must be 1-{SEARCH_QUERY_CHARS} characters without control characters")
    try:
        real_root = check_root(str(root))
        if name == "workspace_list":
            payload = list_dir(real_root, arguments.get("path", ""))
        elif name == "workspace_read":
            payload = read_file(real_root, arguments["path"])
        else:
            payload = search(real_root, arguments["query"], arguments.get("path_prefix", ""))
    except WorkspaceError as exc:
        return _tool_result({"error": str(exc)}, is_error=True)
    except OSError as exc:
        sys.stderr.write(f"{name} failed: {type(exc).__name__}\n")
        return _tool_result({"error": "the file or folder could not be read"}, is_error=True)
    return _tool_result(payload)
