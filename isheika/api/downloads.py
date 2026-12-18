"""Одноразовые токены скачивания (RM-21, IS-23).

Сессионный токен не должен попадать в URL файлов (история браузера, прокси,
журналы доступа). Вместо него UI запрашивает короткоживущий одноразовый
токен, привязанный к виду выгрузки, объекту и формату; сервер принимает его
в параметре ?dl и гасит при первом использовании. SSE остаётся с сессионным
токеном — ограничение EventSource (задокументировано в README).
"""
from __future__ import annotations

import secrets as pysecrets
import threading
import time

from ..contracts import CoreError

TTL_S = 60.0
MAX_TOKENS = 1024
_TOKENS: dict[str, dict] = {}
_LOCK = threading.Lock()

KIND_RIGHT = {"report": "research.read", "boot-log": "logs.read", "journal": "logs.read",
              "logs": "logs.read", "metrics": "logs.read"}


def _prune(now: float) -> None:
    for t in [t for t, v in _TOKENS.items() if now - v["created"] > TTL_S]:
        _TOKENS.pop(t, None)
    if len(_TOKENS) > MAX_TOKENS:
        oldest = sorted(_TOKENS, key=lambda t: _TOKENS[t]["created"])
        for t in oldest[:len(_TOKENS) - MAX_TOKENS]:
            _TOKENS.pop(t, None)


def issue(kind: str, ref: str = "", fmt: str = "", *, actor: str = "") -> dict:
    if kind not in KIND_RIGHT:
        raise CoreError("E_VALIDATION", f"Неизвестный вид выгрузки: {kind}")
    token = pysecrets.token_urlsafe(24)
    now = time.time()
    with _LOCK:
        _prune(now)
        _TOKENS[token] = {"kind": kind, "ref": ref or "", "fmt": (fmt or "").lower(),
                          "actor": actor, "created": now}
    return {"token": token, "expires_in": int(TTL_S), "kind": kind}


def consume(token: str | None, kind: str, ref: str = "", fmt: str = "") -> dict:
    """Проверить и погасить одноразовый токен; привязка к виду/объекту/формату."""
    if not token:
        raise CoreError("E_AUTH", "Требуется токен скачивания")
    now = time.time()
    with _LOCK:
        _prune(now)
        rec = _TOKENS.pop(token, None)
    if not rec:
        raise CoreError("E_AUTH", "Токен скачивания недействителен или уже использован")
    if now - rec["created"] > TTL_S:
        raise CoreError("E_AUTH", "Токен скачивания истёк")
    if rec["kind"] != kind or rec["ref"] != (ref or "") or rec["fmt"] != (fmt or "").lower():
        raise CoreError("E_FORBIDDEN", "Токен скачивания выдан для другой выгрузки")
    return rec
