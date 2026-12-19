"""Адаптер FastAPI (промышленный транспорт по ТЗ-05 §9.2).

RM-08 (IS-09): адаптер — тонкая обёртка над общим конвейером
isheika/api/dispatch.py: аутентификация, RBAC, идемпотентность, карта
ошибок и журнал действий совпадают со stdlib-транспортом один в один.
Здесь остаются только транспортные обязанности: разбор HTTP, маршруты
FastAPI, потоковая выдача SSE и статика.

Запуск (после установки зависимостей из requirements-optional.txt):

    uvicorn isheika.api.adapters_fastapi:app --host 0.0.0.0 --port 8000

Файл намеренно не импортируется ядром: отсутствие FastAPI не мешает работе
автономного профиля.
"""
from __future__ import annotations

import json
import os
import re
import time

try:
    from fastapi import FastAPI, Request
    from fastapi.responses import JSONResponse, Response, StreamingResponse, FileResponse
    from fastapi.staticfiles import StaticFiles
except ImportError as e:  # pragma: no cover
    raise SystemExit("FastAPI не установлен. Установите зависимости: pip install -r requirements-optional.txt") from e

from ..config import SETTINGS, WEB_DIR
from ..contracts import CoreError, new_id
from ..storage import db
from ..registry import loader
from ..workflow import events, pipeline  # noqa: F401
from .. import telemetry
from . import dispatch as D
from . import service as S
from .server import ROUTES, static_ctype
from .. import __version__

db.init_db()
loader.seed_all()

app = FastAPI(title="ИЩЕЙКА НТР AI", version=__version__)


@app.middleware("http")
async def pipeline_middleware(request: Request, call_next):
    """Трассировка и журнал действий — те же функции конвейера, что у stdlib."""
    rid = telemetry.sanitize(request.headers.get("x-request-id")) or new_id("req-")
    cid = telemetry.sanitize(request.headers.get("x-correlation-id")) or rid
    request.state.request_id = rid
    request.state.correlation_id = cid
    request.state.session = None
    request.state.err_code = None
    t0 = time.perf_counter()
    with telemetry.scope(request=rid, correlation=cid):
        response = await call_next(request)
        # RM-21 (IS-23): заголовки безопасности — как в stdlib-транспорте.
        response.headers.setdefault("Content-Security-Policy", D.SECURITY_CSP)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("X-Frame-Options", "DENY")
    D.journal_request(request.method, request.url.path, dict(request.query_params),
                      request.state.session, response.status_code, request.state.err_code,
                      (time.perf_counter() - t0) * 1000,
                      peer=request.client.host if request.client else "",
                      user_agent=request.headers.get("user-agent", ""))
    response.headers["X-Request-ID"] = rid
    response.headers["X-Correlation-ID"] = cid
    response.headers.setdefault("Cache-Control", "no-store")
    return response


async def _read_body(request: Request):
    """Тело запроса с тем же лимитом, что у stdlib-транспорта (RM-11)."""
    raw = await request.body()
    if len(raw) > SETTINGS.max_request_bytes:
        return None, D.Response(413, json_body={"error": {
            "code": "E_VALIDATION",
            "message": f"Тело запроса больше лимита {SETTINGS.max_request_bytes} байт"}})
    body = {}
    if raw:
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            body = {}
    return body, None


def _build_req(request: Request, body) -> D.Request:
    return D.Request(request.method, request.url.path, dict(request.query_params),
                     dict(request.headers), body,
                     peer=request.client.host if request.client else "",
                     request_id=request.state.request_id,
                     correlation_id=request.state.correlation_id)


def _render(resp: D.Response):
    if resp.payload is not None:
        return Response(content=resp.payload, status_code=resp.status,
                        media_type=resp.ctype, headers=resp.headers)
    # Этап 18: Content-Type берётся из конвейера (включая charset=utf-8) —
    # JSONResponse по умолчанию отдаёт «application/json» без charset,
    # что ломало пословное совпадение заголовков со stdlib-транспортом.
    return JSONResponse(resp.json_body, status_code=resp.status, headers=resp.headers,
                        media_type=resp.ctype)


def _make_handler(fn, pattern):
    async def handler(request: Request):
        body, err = await _read_body(request)
        if err is not None:
            request.state.err_code = "E_VALIDATION"
            return _render(err)
        req = _build_req(request, body)
        resp = D.dispatch_api(req, ROUTES)
        request.state.session = req.session
        request.state.err_code = resp.error_code
        return _render(resp)
    return handler


def _fastapi_path(pattern: str) -> str:
    """regexp-маршрут stdlib (строка шаблона) → синтаксис FastAPI; группы
    получают имена argN. Совпадение и группы проверяет конвейер тем же
    исходным шаблоном. Принимает именно строку: вызывающий цикл передаёт
    `_pattern.pattern` скомпилированного шаблона (этап 18: двойное
    разыменование `.pattern` ломало импорт адаптера)."""
    path = pattern.strip("^$")
    n = 0

    def sub(_m):
        nonlocal n
        name = f"{{arg{n}}}"
        n += 1
        return name

    return re.sub(r"\(\[\^/\]\+\)", sub, path)


for _method, _pattern, _fn in ROUTES:
    app.add_api_route(_fastapi_path(_pattern.pattern), _make_handler(_fn, _pattern),
                      methods=[_method])


# --- эксплуатационные эндпоинты конвейера (вне таблицы ROUTES)
def _special_handler():
    async def handler(request: Request):
        body, err = await _read_body(request)
        if err is not None:
            request.state.err_code = "E_VALIDATION"
            return _render(err)
        req = _build_req(request, body)
        resp = D.dispatch_api(req, ROUTES)
        request.state.session = req.session
        request.state.err_code = resp.error_code
        return _render(resp)
    return handler


for _path in ("/metrics", "/api/v1/boot-log/export", "/api/v1/logs/export",
              "/api/v1/journal/export"):
    app.add_api_route(_path, _special_handler(), methods=["GET"])


@app.get("/api/v1/reports/{report_id}/file")
async def report_file(request: Request, report_id: str, fmt: str = "html"):
    req = _build_req(request, {})
    resp = D.dispatch_api(req, ROUTES)
    request.state.session = req.session
    request.state.err_code = resp.error_code
    if resp.payload is None:
        return _render(resp)
    return Response(content=resp.payload, status_code=resp.status, media_type=resp.ctype,
                    headers=resp.headers)


@app.get("/api/v1/events/stream")
async def sse(request: Request):
    req = _build_req(request, {})
    try:
        q = D.prepare_sse(req)
    except CoreError as e:
        resp = D.error_response(e, req.request_id, method="GET", path=req.path)
        request.state.err_code = resp.error_code
        return _render(resp)
    rid = req.qs.get("research_id")

    def gen():
        try:
            yield ": connected\n\n"
            for chunk in events.stream(q):
                if D.sse_chunk_allowed(chunk, rid):
                    yield chunk
        finally:
            events.unsubscribe(q)

    return StreamingResponse(gen(), media_type="text/event-stream; charset=utf-8",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# Этап 18: catch-all для /api/* — неизвестные маршруты и несовпавшие методы
# должны отдавать канонические ошибки конвейера (E_NOT_FOUND/E_METHOD), а не
# дефолтные {'detail': 'Not Found'} FastAPI. Регистрируется ПОСЛЕДНИМ: Starlette
# пропускает partial-match (405) маршрутов выше и использует полное совпадение.
@app.api_route("/api/{rest:path}",
               methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
async def api_fallback(request: Request):
    body, err = await _read_body(request)
    if err is not None:
        request.state.err_code = "E_VALIDATION"
        return _render(err)
    req = _build_req(request, body)
    resp = D.dispatch_api(req, ROUTES)
    request.state.session = req.session
    if resp is None:  # не-API путь под /api/ — канонический 404 конвейера
        resp = D.error_response(CoreError("E_NOT_FOUND", f"Маршрут не найден: {req.method} {req.path}"),
                                req.request_id, method=req.method, path=req.path)
    request.state.err_code = resp.error_code
    return _render(resp)


class _UIStatic(StaticFiles):
    """Этап 18: Content-Type статики — из явной карты server.static_ctype.
    mimetypes на Windows читает реестр и может вернуть text/plain для .js
    (защита stdlib-транспорта); на Linux .js → text/javascript вместо
    application/javascript. Оба транспорта должны отдавать один тип."""

    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        if isinstance(resp, FileResponse):
            resp.headers["content-type"] = static_ctype(str(resp.path))
        return resp


if os.path.isdir(WEB_DIR):
    app.mount("/", _UIStatic(directory=WEB_DIR, html=True), name="ui")
