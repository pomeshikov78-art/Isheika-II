#!/usr/bin/env python3
"""RM-16 (IS-19): сводка фактических чисел проекта для README/ACCEPTANCE.

Каждое число получается из кода HEAD или из свежего прогона; то, что не
запускалось, помечается «не запускался», а не берётся из документации.

  python3 tools/report_numbers.py                     # статические числа HEAD
  python3 tools/report_numbers.py --tests             # + полный набор unittest
  python3 tools/report_numbers.py --data var          # + счётчики живой БД
  python3 tools/report_numbers.py --base http://127.0.0.1:8000 --roles
                                                      # + api_check (6 ролей) и ui_check
  python3 tools/report_numbers.py --base … --run      # + сквозной цикл --run --wait 280
  python3 tools/report_numbers.py --json out.json     # машинный вывод

Условия измерения: числа коннекторов/провайдеров зависят от среды (сеть,
ключи); прогоны API/UI требуют живого сервера и node+jsdom. Windows/SFX
проверки данным скриптом не выполняются.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def _lines(path: str) -> int:
    with io.open(path, encoding="utf-8") as f:
        return sum(1 for _ in f)


def static_numbers() -> dict:
    from isheika.api import server as SV
    from isheika.storage import migrate
    from isheika import diagnostics as DG
    from isheika.registry import loader as L
    from isheika import boot

    schema = io.open(os.path.join(ROOT, "isheika", "storage", "schema.sql"), encoding="utf-8").read()
    py = [os.path.join(dp, f) for dp, _, fs in os.walk(os.path.join(ROOT, "isheika"))
          for f in fs if f.endswith(".py")]
    web = [os.path.join(ROOT, "isheika", "web", f) for f in os.listdir(os.path.join(ROOT, "isheika", "web"))
           if f.endswith((".js", ".html", ".css"))]
    tools = [f for f in os.listdir(os.path.join(ROOT, "tools"))
             if f.endswith((".py", ".mjs")) and not f.startswith("live_")]
    dia_codes = set()
    for code, title, _ in DG.RULES:
        nums = re.findall(r"\d+", code)
        if "…" in code and len(nums) >= 2:          # диапазон DIA-15…18
            dia_codes.update(range(int(nums[0]), int(nums[-1]) + 1))
        else:                                        # перечень DIA-04/05
            dia_codes.update(int(n) for n in nums)
    assets = boot.ui_assets()
    spec = None
    try:
        from isheika.api.openapi import build_spec
        spec = build_spec(SV.ROUTES)
    except Exception:
        pass
    return {
        "маршрутов REST (ROUTES)": len(SV.ROUTES),
        "миграций (0001_init + список)": 1 + len(migrate.MIGRATIONS),
        "таблиц в schema.sql (без sqlite_*)": len(re.findall(r"CREATE TABLE IF NOT EXISTS (?!sqlite_)", schema)),
        "представлений в schema.sql": len(re.findall(r"CREATE VIEW IF NOT EXISTS", schema)),
        "индексов в schema.sql": len(re.findall(r"CREATE (?:UNIQUE )?INDEX IF NOT EXISTS", schema)),
        "правил диагностики противоречий": len(DG.RULES),
        "кодов находок DIA": len(dia_codes),
        "источников в реестре (файл)": len(L.sources_seed()["items"]),
        "стран в справочнике": len(L.countries_seed()["items"]),
        "коннекторов в реестре": len(L.connectors_seed()["items"]),
        "ИИ-провайдеров в реестре": len(L.providers_seed()["items"]),
        "ИИ-агентов в реестре": len(L.agents_seed()["items"]),
        "ресурсов интерфейса (index.html)": len(assets),
        "ресурсов интерфейса на месте": sum(1 for a in assets if a["ok"]),
        "файлов .py ядра": len(py),
        "строк .py ядра": sum(_lines(p) for p in py),
        "файлов web (js/html/css)": len(web),
        "строк web": sum(_lines(p) for p in web),
        "инструментов tools": len(tools),
        "paths в OpenAPI": len(spec.get("paths", {})) if spec else "не собирался",
    }


def db_numbers(data_dir: str) -> dict:
    import sqlite3
    path = os.path.join(data_dir, "isheika.db")
    if not os.path.exists(path):
        return {"БД": f"не найдена: {path}"}
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        out = {}
        for t in ("registry_sources", "dict_countries", "registry_connectors", "ai_providers",
                  "core_researches", "content_documents", "ops_journal"):
            try:
                out[f"БД: {t}"] = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            except sqlite3.Error:
                out[f"БД: {t}"] = "нет таблицы"
        out["БД: миграций применено"] = conn.execute("SELECT COUNT(*) FROM meta_migrations").fetchone()[0]
        out["БД: индексов"] = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'").fetchone()[0]
        out["БД: quick_check"] = conn.execute("PRAGMA quick_check").fetchone()[0]
        return out
    finally:
        conn.close()


def _run(cmd: list[str], timeout: int) -> str:
    p = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=timeout)
    return (p.stdout or "") + (p.stderr or "")


def test_numbers() -> dict:
    out = _run([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-t", "."], 600)
    m = re.search(r"Ran (\d+) tests?", out)
    ok = re.search(r"^OK", out, re.M)
    skip = re.search(r"OK \(skipped=(\d+)\)", out)
    return {
        "unittest: тестов": int(m.group(1)) if m else "прогон не дал итога",
        "unittest: результат": ("OK" if ok else "FAILED") + (f" (skipped={skip.group(1)})" if skip else ""),
    }


def api_numbers(base: str, roles: bool, run: bool) -> dict:
    out: dict = {}
    logins = ["admin", "lead", "analyst", "expert", "observer", "auditor"] if roles else ["admin"]
    for login in logins:
        text = _run([sys.executable, "tools/api_check.py", "--base", base, "--login", login], 600)
        m = re.search(r"Итого:\s*(\d+)/(\d+)", text)
        out[f"api_check {login}"] = f"{m.group(1)}/{m.group(2)}" if m else "итог не найден"
    if run:
        text = _run([sys.executable, "tools/api_check.py", "--base", base, "--run", "--wait", "280"], 900)
        m = re.search(r"Итого:\s*(\d+)/(\d+)", text)
        out["api_check --run --wait 280"] = f"{m.group(1)}/{m.group(2)}" if m else "итог не найден"
    text = _run(["node", "tools/ui_check.mjs", "--base", base], 600)
    m = re.search(r"Итого:\s*(\d+)/(\d+)", text)
    out["ui_check"] = f"{m.group(1)}/{m.group(2)}" if m else "итог не найден (нужен node+jsdom)"
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tests", action="store_true", help="прогнать полный набор unittest")
    ap.add_argument("--data", metavar="DIR", help="каталог данных живой БД (счётчики)")
    ap.add_argument("--base", metavar="URL", help="живой сервер для api_check/ui_check")
    ap.add_argument("--roles", action="store_true", help="api_check для всех 6 ролей")
    ap.add_argument("--run", action="store_true", help="api_check --run --wait 280 (долго)")
    ap.add_argument("--json", metavar="FILE", help="записать машинный вывод")
    a = ap.parse_args()

    report = {"HEAD": static_numbers()}
    if a.data:
        report["БД"] = db_numbers(a.data)
    report["unittest"] = test_numbers() if a.tests else {"результат": "не запускался (--tests)"}
    report["API/UI"] = api_numbers(a.base, a.roles, a.run) if a.base else {"результат": "не запускался (--base)"}

    print("# Сводка фактических чисел (tools/report_numbers.py)")
    for section, rows in report.items():
        print(f"\n## {section}")
        for k, v in rows.items():
            print(f"- {k}: **{v}**")
    if a.json:
        with io.open(a.json, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=1)
        print(f"\nJSON: {a.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
