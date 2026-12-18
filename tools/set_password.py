#!/usr/bin/env python3
"""Установка PBKDF2-пароля учётной записи (RM-10, IS-11).

    python3 tools/set_password.py --login admin

Пароль запрашивается скрытым вводом (getpass) и не передаётся в аргументах.
Хеш: PBKDF2-SHA256, случайная соль, 120 000 итераций (stdlib). Устаревшие
sha256-хеши без соли в профилях PILOT/PROD больше не принимаются.
"""
from __future__ import annotations

import argparse
import getpass
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def main() -> int:
    from isheika.config import configure_console
    configure_console()
    ap = argparse.ArgumentParser(description="Установка PBKDF2-пароля учётной записи ИЩЕЙКА")
    ap.add_argument("--login", required=True, help="логин учётной записи core_users")
    args = ap.parse_args()

    from isheika.api import auth as A
    from isheika.contracts import CoreError
    from isheika.storage import db

    db.init_db()
    u = db.one("SELECT id FROM core_users WHERE login=?", (args.login,))
    if not u:
        print(f"Пользователь не найден: {args.login}", file=sys.stderr)
        return 2
    p1 = getpass.getpass("Новый пароль: ")
    p2 = getpass.getpass("Повторите пароль: ")
    if p1 != p2:
        print("Пароли не совпадают", file=sys.stderr)
        return 2
    try:
        h = A.hash_password(p1)
    except CoreError as e:
        print(f"Отказ: {e}", file=sys.stderr)
        return 3
    db.update("core_users", "id", u["id"], {"password_hash": h})
    print(f"Пароль обновлён (PBKDF2-SHA256, {A.PBKDF2_ITERATIONS} итераций): {args.login}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
