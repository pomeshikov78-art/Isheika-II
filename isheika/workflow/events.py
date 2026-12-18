"""Событийная модель (ТЗ-05 §11).

События пишутся в БД (воспроизводимость и восстановление после потери
соединения) и рассылаются подписчикам SSE. Клиент может запросить события
начиная с последнего полученного id.
"""
from __future__ import annotations

import queue
import threading
from typing import Iterator

from .. import telemetry
from ..contracts import CoreError, iso_now, new_id
from ..storage import db

_SUBSCRIBERS: list[queue.Queue] = []
_LOCK = threading.RLock()

EVENT_TYPES = (
    "research.created", "research.started", "research.state_changed", "research.completed",
    "job.queued", "job.started", "job.progress", "job.completed", "job.failed", "job.retrying",
    "search.source_started", "search.source_finished", "search.source_failed",
    "document.discovered", "document.normalized", "document.duplicate", "document.assessed",
    "ai.request_created", "ai.routed", "ai.response", "ai.schema_error", "ai.fallback",
    "ai.policy_blocked", "ai.quota", "consensus.conflict", "evidence.added",
    "analytics.trl", "analytics.feasibility", "forecast.ready", "quality.updated",
    "report.ready", "system.warning", "system.error",
)


def emit(event_type: str, *, research_id: str | None = None, job_id: str | None = None,
         payload: dict | None = None, severity: str = "info") -> dict:
    trace = telemetry.current()
    ev = {"id": new_id("ev-"), "research_id": research_id, "job_id": job_id,
          "event_type": event_type, "severity": severity, "payload": payload or {},
          "correlation_id": trace["correlation_id"], "request_id": trace["request_id"],
          "created_at": iso_now()}
    try:
        db.insert("workflow_events", ev)
        row = db.one("SELECT seq FROM workflow_events WHERE id=?", (ev["id"],))
        ev["seq"] = row["seq"] if row else None
    except Exception as exc:      # noqa: BLE001
        # ИД-51: событие ленты терялось молча — мониторинг выглядел полным.
        try:
            from .. import journal
            journal.record("warn", "workflow", "workflow.event_lost",
                           message=f"Событие {event_type} не сохранено в ленту",
                           source="workflow", outcome="fail", research_id=research_id,
                           detail={"event_type": event_type,
                                   "reason": f"{type(exc).__name__}: {exc}"[:200]})
        except Exception:
            pass
    # Журнал действий: предупреждения и отказы этапов/ИИ должны быть находимы
    # фильтром по уровню и подписи дефекта, а не только в ленте конкретного запуска.
    if severity in ("warning", "warn", "error", "critical"):
        try:
            from .. import journal
            kind = ("ai" if event_type.startswith(("ai.", "consensus.")) else
                    "analytics" if event_type.startswith(("analytics.", "forecast.", "quality.")) else
                    "connector" if event_type.startswith("search.") else
                    "workflow" if event_type.startswith(("job.", "research.")) else "system")
            data = payload or {}
            journal.record("warn" if severity in ("warning", "warn") else "error",
                           kind, event_type, message=str(data.get("message") or data.get("reason") or ""),
                           source="workflow", research_id=research_id, job_id=job_id,
                           outcome="fail" if severity in ("error", "critical") else "warn",
                           error_code=data.get("error_code") or data.get("code"),
                           error_type=data.get("error_type"), stack=data.get("traceback") or data.get("trace"),
                           duration_ms=data.get("duration_ms"), detail=data)
        except Exception:
            pass
    with _LOCK:
        for q in list(_SUBSCRIBERS):
            try:
                q.put_nowait(ev)
            except queue.Full:
                pass
    return ev


MAX_SSE_SUBSCRIBERS = 32


def subscribe() -> queue.Queue:
    """RM-20 (IS-22): число одновременных SSE-подписок ограничено; отказ — 429.
    Значение покрывает несколько вкладок одного пользователя и малую группу."""
    q: queue.Queue = queue.Queue(maxsize=1000)
    with _LOCK:
        if len(_SUBSCRIBERS) >= MAX_SSE_SUBSCRIBERS:
            raise CoreError("E_RATE_LIMIT", "Слишком много одновременных SSE-подписок")
        _SUBSCRIBERS.append(q)
    return q


def unsubscribe(q: queue.Queue) -> None:
    with _LOCK:
        if q in _SUBSCRIBERS:
            _SUBSCRIBERS.remove(q)


def history(research_id: str | None = None, after: str | None = None, limit: int = 500) -> list[dict]:
    sql = "SELECT * FROM workflow_events WHERE 1=1"
    params: list = []
    if research_id:
        sql += " AND research_id=?"
        params.append(research_id)
    if after:
        sql += " AND created_at>?"
        params.append(after)
    sql += " ORDER BY created_at DESC LIMIT ?"
    params.append(limit)
    rows = db.query(sql, params)
    return [db.dec(r, "payload") for r in rows]


def stream(q: queue.Queue) -> Iterator[str]:
    """Генератор SSE."""
    import json
    import time
    last = time.time()
    while True:
        try:
            ev = q.get(timeout=10)
            yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
        except queue.Empty:
            if time.time() - last > 15:
                yield ": keep-alive\n\n"
                last = time.time()
        except GeneratorExit:
            return
