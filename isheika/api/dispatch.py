"""Общий конвейер запроса для обоих транспортов (RM-08, IS-09).

Единая последовательность: аутентификация → RBAC (в обработчиках) →
идемпотентность (RM-06) → обработчик → единая карта ошибок → журнал.
stdlib-сервер (server.py) и FastAPI-адаптер (adapters_fastapi.py) вызывают
dispatch_api() и только оформляют ответ средствами своего транспорта:
разбор HTTP/Content-Length, потоковая выдача SSE и статика остаются
транспортными, предметная логика едина.
"""
from __future__ import annotations

import mimetypes
import os
import re
import traceback

from ..config import SETTINGS
from ..contracts import CoreError, new_id
from . import service as S

# Единая карта ошибок (ТЗ-05 §9.2, RM-08): один код — один HTTP-статус
# в обоих транспортах.
ERROR_HTTP = {
    "E_AUTH": 401, "E_FORBIDDEN": 403, "E_NOT_FOUND": 404, "E_VALIDATION": 422,
    "E_STATE": 409, "E_QUOTA": 429, "E_RATE_LIMIT": 429, "E_POLICY": 403,
    "E_ROBOTS": 403, "E_SCHEMA": 502, "E_PROVIDER": 502, "E_NETWORK": 503,
    "E_INTERNAL": 500, "E_GONE": 410,
}

PUBLIC_PATHS = {"/api/v1/auth/login", "/api/v1/system", "/api/v1/countries", "/api/v1/boot-log",
                "/api/v1/journal/client"}

# RM-21 (IS-23): единая политика для обоих транспортов. style-src 'unsafe-inline'
# допустим временно (style-атрибуты интерфейса); план ужесточения — ROADMAP_PROGRESS.md.
SECURITY_CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; "
                "base-uri 'self'; form-action 'self'")


class Headers(dict):
    """Заголовки без учёта регистра (как email.message.Message у stdlib)."""

    def __init__(self, items=None):
        super().__init__()
        if items:
            it = items.items() if hasattr(items, "items") else items
            for k, v in it:
                self[str(k).lower()] = v

    def get(self, key, default=None):
        return super().get(str(key).lower(), default)

    def __contains__(self, key):
        return super().__contains__(str(key).lower())


class Request:
    """Транспортно-независимый запрос. Обработчики маршрутов получают его
    вместо объекта HTTP-сервера: атрибуты qs/session/headers/client_address
    совпадают с прежним контрактом stdlib-транспорта."""

    def __init__(self, method, path, qs=None, headers=None, body=None, *,
                 peer="", request_id="", correlation_id=""):
        self.method = method
        self.path = path
        self.qs = dict(qs or {})
        self.headers = headers if isinstance(headers, Headers) else Headers(headers)
        self.body = body if body is not None else {}
        self.session = None
        self.client_address = (peer, 0)
        self.request_id = request_id or new_id("req-")
        self.correlation_id = correlation_id or self.request_id

    def bearer_token(self):
        auth = self.headers.get("Authorization") or ""
        return auth[7:] if auth.startswith("Bearer ") else self.qs.get("token")


class Response:
    """Ответ конвейера: либо JSON, либо готовое тело (файл/метрики/текст)."""

    def __init__(self, status, *, json_body=None, payload=None,
                 ctype="application/json; charset=utf-8", headers=None, error_code=None):
        self.status = status
        self.json_body = json_body
        self.payload = payload
        self.ctype = ctype
        self.headers = dict(headers or {})
        self.error_code = error_code


def error_response(err, request_id, *, method="", path="", peer="", session=None, qs=None):
    """Единое оформление отказа: CoreError → карта статусов; непредвиденное
    исключение → 500 E_INTERNAL, полный traceback — в журнале действий."""
    if isinstance(err, CoreError):
        e = err.error
        e.request_id = request_id
        return Response(ERROR_HTTP.get(e.code, 400), json_body={"error": e.to_dict()},
                        error_code=e.code)
    from .. import journal
    sess = session or {}
    try:
        journal.error(err, "api", f"{method} {path}".strip(), message=str(err),
                      actor=sess.get("login"), role=sess.get("role"), http_status=500,
                      error_code="E_INTERNAL", research_id=(qs or {}).get("research_id"),
                      detail={"path": path, "peer": peer})
    except Exception:
        pass
    body = {"code": "E_INTERNAL", "message": str(err)[:400], "request_id": request_id,
            "hint": "Полный traceback — в журнале действий (UI-32) по этому request_id"}
    if SETTINGS.journal_stack_in_response:
        body["trace"] = traceback.format_exc()[-800:]
    return Response(500, json_body={"error": body}, error_code="E_INTERNAL")


def journal_request(method, path, qs, session, status, err_code, duration_ms, *,
                    peer="", user_agent=""):
    """Одна запись журнала на обращение к API (статика — только при отказе).
    Общая для обоих транспортов: вызывает stdlib-сервер и middleware адаптера."""
    try:
        from .. import journal
        path = path or ""
        status = status or 0
        is_api = path.startswith("/api/") or path == "/metrics"
        if not is_api and status < 400:
            return
        sess = session or {}
        level = ("error" if status >= 500 else "warn" if status >= 400 else
                 "info" if method != "GET" else "debug")
        qs = dict(qs or {})
        rid = qs.pop("research_id", None)
        # RM-21: токены (сессионный в SSE и одноразовый скачивания) не журналируются
        if qs.pop("token", None):
            qs["token"] = "***"
        if qs.pop("dl", None):
            qs["dl"] = "***"
        # путь с идентификаторами сводится к шаблону — иначе действия не группируются
        template = re.sub(r"/(?:res|doc|rep|job|req|aud|ev|rel|bkp|alr|jrn|cid)-[0-9a-zA-Z-]+",
                          "/{id}", path)
        template = re.sub(r"/[0-9a-f]{8}-[0-9a-f-]{20,}", "/{id}", template)
        journal.record(level, "api", f"{method} {template}",
                       message=(err_code or "") + (f" HTTP {status}" if status >= 400 else ""),
                       actor=sess.get("login"), role=sess.get("role"),
                       outcome="fail" if status >= 400 else "ok",
                       http_status=status or None, duration_ms=duration_ms,
                       research_id=rid, error_code=err_code,
                       detail={"path": path, "query": qs, "peer": peer,
                               "user_agent": (user_agent or "")[:200]})
    except Exception:
        pass


def _require_logs(req):
    S.require(S.session(req.bearer_token()), "logs.read")


def _auth_download(req, kind: str, ref: str = "", fmt: str = ""):
    """RM-21 (IS-23): файл отдаётся по одноразовому токену ?dl либо по сессии.
    Токен привязан к виду выгрузки, объекту и формату и гасится при первом
    использовании; сессионный токен в URL файлов больше не нужен."""
    from . import downloads as DL
    dl = req.qs.get("dl")
    if dl:
        DL.consume(dl, kind, ref, fmt)
        return None
    sess = S.session(req.bearer_token())
    S.require(sess, DL.KIND_RIGHT[kind])
    return sess


def prepare_sse(req):
    """Аутентификация SSE и подписка на события. Фильтр и потоковая выдача —
    на стороне транспорта (stdlib: _sse; FastAPI: StreamingResponse).

    RM-21: основной способ — заголовок Authorization (fetch-стриминг в UI);
    ?token сохранён для обратной совместимости со старыми EventSource-клиентами.
    bearer_token() читает заголовок, затем параметр token."""
    S.session(req.bearer_token())
    from ..workflow import events
    return events.subscribe()


def sse_chunk_allowed(chunk, research_id):
    if not research_id:
        return True
    # Этап 12: транспортные комментарии (": connected", ": keep-alive") проходят
    # всегда. Иначе idle-поток с фильтром ничего не пишет, обрыв соединения
    # не обнаруживается и слот подписки (лимит 32) утекает навсегда.
    if chunk.startswith(":"):
        return True
    return '"research_id": "' + research_id in chunk or '"research_id": null' in chunk


def dispatch_api(req, routes):
    """Конвейер API: спец-эндпоинты, маршруты, идемпотентность, карта ошибок.

    Возвращает Response; для не-API путей — None (статика остаётся транспорту).
    """
    path, method = req.path, req.method
    try:
        # --- метрики Prometheus (P6): эксплуатационная информация (logs.read)
        if path == "/metrics" and method == "GET":
            _auth_download(req, "metrics")
            from .metrics import render
            return Response(200, payload=render().encode("utf-8"),
                            ctype="text/plain; version=0.0.4; charset=utf-8")
        # --- журнал загрузки файлом: полный (пути, платформа) — logs.read
        if path == "/api/v1/boot-log/export" and method == "GET":
            from .. import boot
            fmt = (req.qs.get("fmt") or "txt").lower()
            if fmt not in ("txt", "json"):
                fmt = "txt"
            _auth_download(req, "boot-log", fmt=fmt)
            data = boot.export(fmt).encode("utf-8")
            ctype = "application/json; charset=utf-8" if fmt == "json" else "text/plain; charset=utf-8"
            return Response(200, payload=data, ctype=ctype,
                            headers={"Content-Disposition": f'attachment; filename="boot-log.{fmt}"'})
        # --- экспорт журнала событий исследования
        if path == "/api/v1/logs/export" and method == "GET":
            fmt = req.qs.get("fmt", "json")
            _auth_download(req, "logs", ref=req.qs.get("research_id") or "", fmt=fmt)
            text = S.logs_export(req.qs.get("research_id"), fmt)
            ctype = {"json": "application/json; charset=utf-8",
                     "csv": "text/csv; charset=utf-8"}.get(fmt, "text/plain; charset=utf-8")
            return Response(200, payload=text.encode("utf-8"), ctype=ctype,
                            headers={"Content-Disposition":
                                     f'attachment; filename="isheika-log.{fmt if fmt != "txt" else "txt"}"'})
        # --- выгрузка журнала действий файлом (ред. 1.4.0)
        if path == "/api/v1/journal/export" and method == "GET":
            from .server import qs_int          # поздний импорт: без цикла
            q = req.qs
            fmt = (q.get("fmt") or "txt").lower()
            if fmt not in ("txt", "json", "csv"):
                fmt = "txt"
            _auth_download(req, "journal", fmt=fmt)
            text = S.journal_export(fmt, level=q.get("level"), kind=q.get("kind"),
                                    actor=q.get("actor"), source=q.get("source"),
                                    research_id=q.get("research_id"),
                                    correlation_id=q.get("cid"), q=q.get("q"),
                                    since=q.get("since"), until=q.get("until"),
                                    fingerprint_=q.get("fingerprint"),
                                    limit=qs_int(req, "limit", 5000, hi=50_000))
            ctype = {"json": "application/json; charset=utf-8",
                     "csv": "text/csv; charset=utf-8"}.get(fmt, "text/plain; charset=utf-8")
            return Response(200, payload=text.encode("utf-8"), ctype=ctype,
                            headers={"Content-Disposition": f'attachment; filename="journal.{fmt}"'})
        # --- файлы отчётов
        mfile = re.match(r"^/api/v1/reports/([^/]+)/file$", path)
        if mfile and method == "GET":
            _auth_download(req, "report", ref=mfile.group(1), fmt=req.qs.get("fmt", "html"))
            fpath = S.report_file(mfile.group(1), req.qs.get("fmt", "html"))
            ctype = mimetypes.guess_type(fpath)[0] or "application/octet-stream"
            if fpath.endswith(".csv"):
                ctype = "text/csv; charset=utf-8"
            with open(fpath, "rb") as f:
                data = f.read()
            return Response(200, payload=data, ctype=ctype,
                            headers={"Content-Disposition": f'inline; filename="{os.path.basename(fpath)}"'})
        if not path.startswith("/api/"):
            return None
        # --- маршруты API
        for meth, pat, fn in routes:
            if meth != method:
                continue
            m = pat.match(path)
            if not m:
                continue
            req.session = None
            if path not in PUBLIC_PATHS:
                req.session = S.session(req.bearer_token())
            # ИД-22 / RM-06: ключ резервируется ДО обработчика в одной транзакции;
            # параллельный повтор получает 409, завершённый — сохранённый ответ.
            idem = req.headers.get("Idempotency-Key") if method in ("POST", "DELETE") else None
            sess = req.session if isinstance(req.session, dict) else {}
            actor = sess.get("login") or sess.get("user_id") or ""
            route_key = f"{method} {path}"
            reserved = False
            if idem:
                from . import idempotency as IDEM
                saved = IDEM.reserve(idem, actor=actor, route=route_key, body=req.body)
                if saved is not None:
                    return Response(200, json_body=saved, headers={"Idempotency-Replayed": "true"})
                reserved = True
            try:
                result = fn(req, m, req.body)
            except Exception:
                if reserved:
                    from . import idempotency as IDEM
                    IDEM.release(idem)
                raise
            if idem:
                from . import idempotency as IDEM
                IDEM.complete(idem, response=result)
            return Response(200, json_body=result)
        return Response(404, json_body={"error": {"code": "E_NOT_FOUND",
                                                  "message": f"Маршрут не найден: {method} {path}"}})
    except CoreError as e:
        return error_response(e, req.request_id, method=method, path=path,
                              peer=req.client_address[0], session=req.session, qs=req.qs)
    except Exception as e:  # noqa: BLE001
        return error_response(e, req.request_id, method=method, path=path,
                              peer=req.client_address[0], session=req.session, qs=req.qs)
