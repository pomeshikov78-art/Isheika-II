"""Демо-состояние из эталона (RM-09, IS-10/IS-29).

var/ — runtime-каталог и не версионируется. Эталонный снимок демо-состояния
поставляется файлом demo/isheika-demo.db (согласованный одиночный файл БД,
без WAL/SHM). При первом запуске он материализуется в каталог данных;
существующая БД никогда не перезаписывается. Кэш ответов API и файлы
отчётов создаются в рантайме и в git не попадают.
"""
from __future__ import annotations

import os
import shutil
import sqlite3

from ..config import ROOT

DEMO_ARTIFACT = os.path.join(ROOT, "demo", "isheika-demo.db")

# Счётчики эталонного демо-состояния (сверяются tools/seed_demo.py и тестами).
DEMO_COUNTERS = {
    "core_researches": 6,
    "workflow_events": 982,
    "reporting_reports": 10,
    "evidence_items": 450,
    "knowledge_claims": 175,
    "content_documents": 80,
    "content_occurrences": 242,
}


def ensure_demo_db(db_path: str) -> bool:
    """Создать БД из эталона, если её ещё нет. True — демо-состояние создано."""
    if os.path.exists(db_path):
        return False
    if not os.path.isfile(DEMO_ARTIFACT):
        return False
    os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
    shutil.copy2(DEMO_ARTIFACT, db_path)
    return True


def counters(db_path: str) -> dict:
    """Счётчики демо-состояния для сверки с заявленными (README)."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in DEMO_COUNTERS}
    finally:
        conn.close()
