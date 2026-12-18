#!/usr/bin/env python3
"""Демо-состояние при первом запуске (RM-09).

    python3 tools/seed_demo.py                 # каталог данных по умолчанию (var/)
    python3 tools/seed_demo.py --data DIR      # указанный каталог данных
    python3 tools/seed_demo.py --check         # только сверить счётчики существующей БД

Существующая БД не перезаписывается. Эталон: demo/isheika-demo.db.
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def main() -> int:
    from isheika.config import configure_console
    configure_console()
    ap = argparse.ArgumentParser(description="Демо-состояние ИЩЕЙКА из эталона")
    ap.add_argument("--data", default=None, help="каталог данных (по умолчанию ISHEIKA_DATA или var/)")
    ap.add_argument("--check", action="store_true", help="только сверить счётчики")
    args = ap.parse_args()

    from isheika.config import DATA_DIR
    from isheika.storage import seed

    data = args.data or DATA_DIR
    db_path = os.path.join(data, "isheika.db")
    if not args.check:
        created = seed.ensure_demo_db(db_path)
        print("Демо-состояние создано из эталона." if created
              else "БД уже существует — демо-состояние не перезаписывалось.")
    if not os.path.exists(db_path):
        print(f"БД не найдена: {db_path}", file=sys.stderr)
        return 2
    actual = seed.counters(db_path)
    ok = True
    for table, expected in seed.DEMO_COUNTERS.items():
        got = actual.get(table)
        mark = "OK " if got == expected else "РАСХОЖДЕНИЕ"
        if got != expected:
            ok = False
        print(f"{mark} {table}: {got} (эталон {expected})")
    print("Счётчики демо-состояния совпадают с эталоном." if ok
          else "Счётчики отличаются от эталона (БД изменялась в рантайме — это ожидаемо).")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
