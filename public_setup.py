#!/usr/bin/env python3
"""公開モード用の検証値 (ハッシュ) を運用者が作るための補助ツール (標準ライブラリのみ)。

* 入力は getpass で受け取り、画面に表示しない。
* 標準出力にはハッシュだけを出す。平文のパスワードやシークレットは出力しない。
* PowerShell では環境変数へ直接代入し、画面に残さない使い方を推奨:

    $env:MCP_OPERATOR_PASSWORD_SCRYPT   = python public_setup.py password
    $env:MCP_OAUTH_CLIENT_SECRET_SHA256 = python public_setup.py client-secret

このツールはシークレットを生成しない。値は運用者自身が用意する。
"""

from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import os
import sys
from typing import List, Optional

DEFAULT_SCRYPT_N = 2**15
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_MAXMEM = 256 * 1024 * 1024

MIN_PASSWORD_CHARS = 10
MIN_CLIENT_SECRET_CHARS = 32


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def make_scrypt_hash(password: str, n: int = DEFAULT_SCRYPT_N) -> str:
    """public_server.ScryptHash.parse が読める形式 (scrypt:N:r:p:salt:hash) を返す。"""
    salt = os.urandom(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=SCRYPT_R, p=SCRYPT_P,
                            maxmem=SCRYPT_MAXMEM, dklen=32)
    return f"scrypt:{n}:{SCRYPT_R}:{SCRYPT_P}:{_b64(salt)}:{_b64(digest)}"


def _ask_twice(prompt: str, min_chars: int) -> str:
    first = getpass.getpass(prompt)
    if len(first) < min_chars:
        sys.exit(f"error: must be at least {min_chars} characters")
    if getpass.getpass("confirm: ") != first:
        sys.exit("error: inputs do not match")
    return first


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Create verifier hashes for public_server.py (operator only).")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("password", help="operator password -> value for MCP_OPERATOR_PASSWORD_SCRYPT")
    sub.add_parser("client-secret", help="client secret -> value for MCP_OAUTH_CLIENT_SECRET_SHA256")
    args = parser.parse_args(argv)

    if sys.stdout.isatty():
        print("note: capture the output into an environment variable instead of displaying it, e.g.\n"
              "      $env:MCP_OPERATOR_PASSWORD_SCRYPT = python public_setup.py password",
              file=sys.stderr)

    if args.command == "password":
        password = _ask_twice("operator password: ", MIN_PASSWORD_CHARS)
        print(make_scrypt_hash(password))
    else:
        secret = _ask_twice("client secret (the same value registered on the Gemini side): ",
                            MIN_CLIENT_SECRET_CHARS)
        print(hashlib.sha256(secret.encode("utf-8")).hexdigest())
    return 0


if __name__ == "__main__":
    sys.exit(main())
