"""Идемпотентность изменяющих запросов (ИД-22, редакция 1.5.1).

Основание — журнал с машины пользователя: `POST /api/v1/researches` падал с
E_NETWORK, клиент повторяет такой запрос (он помечен ключом идемпотентности как
безопасный), а сервер ключ `Idempotency-Key` **игнорировал** — повтор создавал
второе исследование. Заголовок был объявлен в OpenAPI, но не реализован.

Правила:
  * ключ действует в пределах пары (актор, маршрут) и хранится `TTL_HOURS`;
  * повтор с тем же телом возвращает СОХРАНЁННЫЙ ответ, обработчик не вызывается;
  * повтор с другим телом — ошибка E_VALIDATION (ключ переиспользован неверно);
  * ключ уникален для действия, а не для текста запроса: два исследования с
    одинаковым запросом — это два разных действия и два разных ключа.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone

from ..contracts import CoreError, iso_now
from ..storage import db

TTL_HOURS = 24
MAX_KEY = 120
# RM-06 (IS-07): зависшая резервация (процесс упал во время обработчика)
IN_PROGRESS_TTL_S = 600


def _hash(body) -> str:
    return hashlib.sha256(json.dumps(body or {}, sort_keys=True, ensure_ascii=False,
                                     default=str).encode("utf-8")).hexdigest()[:32]


def _norm_key(key: str) -> str:
    return (key or "").strip()[:MAX_KEY]


def _age_seconds(created_at: str) -> float:
    try:
        dt = datetime.fromisoformat((created_at or "").replace("Z", "+00:00"))
        return (datetime.now(timezone.utc) - dt).total_seconds()
    except Exception:      # noqa: BLE001
        return 0.0


def reserve(key: str, *, actor: str | None, route: str, body) -> dict | None:
    """Атомарная резервация ключа ДО исполнения обработчика (RM-06, IS-07).

    Возвращает сохранённый ответ при повторе; None — ключ зарезервирован
    под текущий запрос. Параллельный запрос с тем же ключом и телом получает
    E_STATE (409, retryable) вместо создания второго объекта.
    """
    key = _norm_key(key)
    if not key:
        return None
    h = _hash(body)
    now = iso_now()
    with db.transaction() as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO ops_idempotency(key, actor, route, body_hash, response, status, created_at) "
            "VALUES (?,?,?,?,?,'in_progress',?)", (key, actor or "", route, h, "", now))
        if cur.rowcount == 1:
            return None
        row = dict(conn.execute("SELECT * FROM ops_idempotency WHERE key=?", (key,)).fetchone())
        if row["route"] != route or (row["actor"] or "") != (actor or ""):
            raise CoreError("E_VALIDATION", "Ключ идемпотентности уже использован для другого запроса")
        if row["body_hash"] != h:
            raise CoreError("E_VALIDATION", "Ключ идемпотентности использован с другим телом запроса")
        border = (datetime.now(timezone.utc) - timedelta(hours=TTL_HOURS)).isoformat(timespec="seconds")
        if (row["created_at"] or "") < border:
            conn.execute("DELETE FROM ops_idempotency WHERE key=?", (key,))
            conn.execute(
                "INSERT INTO ops_idempotency(key, actor, route, body_hash, response, status, created_at) "
                "VALUES (?,?,?,?,?,'in_progress',?)", (key, actor or "", route, h, "", now))
            return None
        if (row.get("status") or "done") == "in_progress":
            if _age_seconds(row["created_at"]) > IN_PROGRESS_TTL_S:
                # прошлая резервация зависла (сбой процесса) — перехватываем ключ
                conn.execute("UPDATE ops_idempotency SET response='', created_at=? WHERE key=?", (now, key))
                return None
            raise CoreError("E_STATE",
                            "Запрос с этим ключом идемпотентности ещё выполняется — повторите позже",
                            retryable=True)
        try:
            return json.loads(row["response"])
        except Exception:      # noqa: BLE001 — битая запись не должна ронять запрос
            conn.execute("UPDATE ops_idempotency SET response='', status='in_progress', created_at=? WHERE key=?",
                         (now, key))
            return None


def complete(key: str, *, response) -> None:
    """Зафиксировать ответ зарезервированного ключа (после успеха обработчика)."""
    key = _norm_key(key)
    if not key:
        return
    db.execute("UPDATE ops_idempotency SET response=?, status='done' WHERE key=?",
               (json.dumps(response, ensure_ascii=False, default=str), key))


def release(key: str) -> None:
    """Снять резервацию при отказе обработчика — повтор запроса допустим."""
    key = _norm_key(key)
    if key:
        db.execute("DELETE FROM ops_idempotency WHERE key=? AND status='in_progress'", (key,))


def lookup(key: str, *, actor: str | None, route: str, body) -> dict | None:
    """Сохранённый ответ по ключу либо None. Несовпадение тела — ошибка."""
    key = (key or "").strip()[:MAX_KEY]
    if not key:
        return None
    row = db.one("SELECT * FROM ops_idempotency WHERE key=?", (key,))
    if row is None:
        return None
    if (row.get("status") or "done") == "in_progress":
        return None
    if row["route"] != route or (row["actor"] or "") != (actor or ""):
        raise CoreError("E_VALIDATION", "Ключ идемпотентности уже использован для другого запроса")
    if row["body_hash"] != _hash(body):
        raise CoreError("E_VALIDATION", "Ключ идемпотентности использован с другим телом запроса")
    border = (datetime.now(timezone.utc) - timedelta(hours=TTL_HOURS)).isoformat(timespec="seconds")
    if (row["created_at"] or "") < border:
        db.execute("DELETE FROM ops_idempotency WHERE key=?", (key,))
        return None
    try:
        return json.loads(row["response"])
    except Exception:  # noqa: BLE001 — битая запись не должна ронять запрос
        return None


def store(key: str, *, actor: str | None, route: str, body, response) -> None:
    key = (key or "").strip()[:MAX_KEY]
    if not key or response is None:
        return
    db.upsert("ops_idempotency", {
        "key": key, "actor": actor or "", "route": route, "body_hash": _hash(body),
        "response": json.dumps(response, ensure_ascii=False, default=str),
        "status": "done", "created_at": iso_now()}, key="key")


def prune(*, hours: int = TTL_HOURS) -> int:
    border = (datetime.now(timezone.utc) - timedelta(hours=int(hours))).isoformat(timespec="seconds")
    before = db.count("ops_idempotency")
    db.execute("DELETE FROM ops_idempotency WHERE created_at<?", (border,))
    return before - db.count("ops_idempotency")
