"""Валидация входов API (RM-07; IS-08/IS-14/IS-25/IS-27).

Единые хелперы для тела запроса и строки параметров: невалидное значение —
422 E_VALIDATION, а не 500 E_INTERNAL. ИД-38 закрыл query-параметры
(qs_int/qs_choice); этот модуль закрывает тело запроса, диапазоны и
перечисления, чтобы опечатка клиента не выглядела «ошибкой сервера».
"""
from __future__ import annotations

from ..contracts import CoreError


def to_int(value, name: str, *, lo: int | None = None, hi: int | None = None) -> int:
    try:
        v = int(value)
    except (TypeError, ValueError):
        raise CoreError("E_VALIDATION", f"Параметр {name} должен быть целым числом")
    if (lo is not None and v < lo) or (hi is not None and v > hi):
        raise CoreError("E_VALIDATION", f"Параметр {name} вне допустимого диапазона {lo}…{hi}")
    return v


def to_float(value, name: str, *, lo: float | None = None, hi: float | None = None) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise CoreError("E_VALIDATION", f"Параметр {name} должен быть числом")
    if (lo is not None and v < lo) or (hi is not None and v > hi):
        raise CoreError("E_VALIDATION", f"Параметр {name} вне допустимого диапазона {lo}…{hi}")
    return v


def to_bool(value, name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str) and value.strip().lower() in ("true", "false", "1", "0", "yes", "no", "on", "off"):
        return value.strip().lower() in ("true", "1", "yes", "on")
    raise CoreError("E_VALIDATION", f"Параметр {name} должен быть логическим (true/false)")


def one_of(value, name: str, allowed):
    if value not in allowed:
        raise CoreError("E_VALIDATION",
                        f"Параметр {name}: допустимы {', '.join(str(a) for a in allowed)}")
    return value


def body_int(body: dict, name: str, default=None, *, lo: int | None = None, hi: int | None = None):
    raw = (body or {}).get(name)
    if raw is None or raw == "":
        return default
    return to_int(raw, name, lo=lo, hi=hi)


def body_float(body: dict, name: str, default=None, *, lo: float | None = None, hi: float | None = None):
    raw = (body or {}).get(name)
    if raw is None or raw == "":
        return default
    return to_float(raw, name, lo=lo, hi=hi)


def body_bool(body: dict, name: str, default=None):
    raw = (body or {}).get(name)
    if raw is None or raw == "":
        return default
    return to_bool(raw, name)


def body_enum(body: dict, name: str, allowed, default=None):
    raw = (body or {}).get(name)
    if raw is None or raw == "":
        return default
    return one_of(raw, name, allowed)


def qs_float(req, name: str, default=None, *, lo: float | None = None, hi: float | None = None):
    """Числовой параметр строки запроса (аналог qs_int для дробных значений)."""
    raw = req.qs.get(name)
    if raw is None or raw == "":
        return default
    return to_float(raw, name, lo=lo, hi=hi)
