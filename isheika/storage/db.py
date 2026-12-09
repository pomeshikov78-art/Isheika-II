"""Доступ к БД. Профиль DEV — SQLite (ТЗ-01 §7), PILOT/PROD — PostgreSQL.

Слой SQL написан так, чтобы миграция на PostgreSQL требовала замены драйвера
и типов (JSONB/UUID/TIMESTAMPTZ), а не переписывания запросов.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from typing import Any, Iterable

from ..config import SETTINGS
from ..contracts import iso_now, new_id

_LOCK = threading.RLock()
_LOCAL = threading.local()
SCHEMA_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "schema.sql")


def connect() -> sqlite3.Connection:
    conn = getattr(_LOCAL, "conn", None)
    if conn is None:
        SETTINGS.ensure_dirs()
        conn = sqlite3.connect(SETTINGS.db_path, timeout=30, isolation_level=None,
                               check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        _LOCAL.conn = conn
    return conn


def close() -> None:
    """Закрытие соединения текущего потока (нужно при восстановлении из копии)."""
    conn = getattr(_LOCAL, "conn", None)
    if conn is not None:
        try:
            conn.close()
        finally:
            _LOCAL.conn = None


def init_db() -> None:
    """Создание схемы + применение миграций редакции v1.1 (см. storage/migrate.py)."""
    from . import migrate
    with _LOCK:
        conn = connect()
        conn.execute("""CREATE TABLE IF NOT EXISTS meta_migrations (
                            version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)""")
        legacy = migrate.is_legacy(conn)
        if not legacy:
            with open(SCHEMA_PATH, encoding="utf-8") as f:
                conn.executescript(f.read())
        conn.execute("INSERT OR IGNORE INTO meta_migrations(version, applied_at) VALUES (?,?)",
                     ("0001_init", iso_now()))
        # ИД-44: схема выполняется один раз; миграции идемпотентны и создают
        # недостающее сами. Повторный прогон всего скрипта был лишней работой.
        migrate.apply_all(conn)


def query(sql: str, params: Iterable[Any] = ()) -> list[dict]:
    cur = connect().execute(sql, tuple(params))
    return [dict(r) for r in cur.fetchall()]


def one(sql: str, params: Iterable[Any] = ()) -> dict | None:
    rows = query(sql, params)
    return rows[0] if rows else None


def execute(sql: str, params: Iterable[Any] = ()) -> None:
    with _LOCK:
        connect().execute(sql, tuple(params))


def insert(table: str, data: dict) -> str:
    """Вставка словаря; dict/list сериализуются в JSON-текст."""
    row = {k: _enc(v) for k, v in data.items()}
    if "id" in row and not row["id"]:
        row["id"] = new_id()
    cols = ", ".join(row.keys())
    marks = ", ".join("?" for _ in row)
    with _LOCK:
        connect().execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", tuple(row.values()))
    return row.get("id", "")


def upsert(table: str, data: dict, key: str | tuple = "id") -> None:
    row = {k: _enc(v) for k, v in data.items()}
    keys = (key,) if isinstance(key, str) else tuple(key)
    cols = ", ".join(row.keys())
    marks = ", ".join("?" for _ in row)
    conflict = ", ".join(keys)
    updates = ", ".join(f"{k}=excluded.{k}" for k in row if k not in keys)
    if not updates:
        updates = f"{keys[0]}=excluded.{keys[0]}"
    with _LOCK:
        connect().execute(
            f"INSERT INTO {table} ({cols}) VALUES ({marks}) ON CONFLICT({conflict}) DO UPDATE SET {updates}",
            tuple(row.values()))


def update(table: str, key_col: str, key_val: Any, data: dict) -> None:
    row = {k: _enc(v) for k, v in data.items()}
    sets = ", ".join(f"{k}=?" for k in row)
    with _LOCK:
        connect().execute(f"UPDATE {table} SET {sets} WHERE {key_col}=?",
                          tuple(row.values()) + (key_val,))


def _enc(v: Any) -> Any:
    if isinstance(v, (dict, list, tuple)):
        return json.dumps(v, ensure_ascii=False)
    if isinstance(v, bool):
        return 1 if v else 0
    return v


def dec(row: dict | None, *fields: str) -> dict | None:
    """Декодирование JSON-полей строки."""
    if row is None:
        return None
    out = dict(row)
    for f in fields:
        if f in out and isinstance(out[f], str):
            try:
                out[f] = json.loads(out[f])
            except Exception as exc:      # noqa: BLE001
                # ИД-51: повреждённый JSON молча оставался строкой, и расчёт
                # шёл по неверному типу. Причина отмечается один раз на значение.
                _report_bad_json(f, out[f], exc)
    return out


_BAD_JSON_SEEN: set[tuple[str, str]] = set()


def _report_bad_json(field_name: str, raw: str, exc: Exception) -> None:
    key = (field_name, raw[:120])
    if key in _BAD_JSON_SEEN:
        return
    _BAD_JSON_SEEN.add(key)
    try:
        from .. import journal
        journal.record("warn", "system", "storage.bad_json",
                       message=f"Повреждённый JSON в поле {field_name}: значение оставлено строкой",
                       source="storage", outcome="fail",
                       detail={"field": field_name, "value": raw[:200],
                               "reason": f"{type(exc).__name__}: {exc}"[:200]})
    except Exception:
        pass


def count(table: str, where: str = "1=1", params: Iterable[Any] = ()) -> int:
    r = one(f"SELECT COUNT(*) AS c FROM {table} WHERE {where}", params)
    return int(r["c"]) if r else 0


class transaction:
    """Контекст транзакции (ТЗ-06 §9.1, ИД-35 ред. 1.6.0).

    Многозаписные операции (документ → вхождение → связь, утверждение → связи)
    должны быть атомарны: сбой на середине оставлял документ без вхождения,
    который не виден в корпусе, но участвует в дедупликации — материал терялся.

    Контекст реентерабельный: вложенный вызов присоединяется к внешней
    транзакции, а не открывает вторую (SQLite этого не допускает).
    """

    def __enter__(self):
        _LOCK.acquire()
        self.conn = connect()
        self.depth = getattr(_LOCAL, "tx_depth", 0)
        if self.depth == 0:
            self.conn.execute("BEGIN IMMEDIATE")
        _LOCAL.tx_depth = self.depth + 1
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        try:
            _LOCAL.tx_depth = self.depth
            if self.depth == 0:
                if exc_type is None:
                    self.conn.execute("COMMIT")
                else:
                    self.conn.execute("ROLLBACK")
        finally:
            _LOCK.release()
        return False
