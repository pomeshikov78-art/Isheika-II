"""Испытания разбора параметров строки запроса (ИД-38, ред. 1.6.0).

Основание — ревизия кода 1.5.3: `int(req.qs.get("limit"))` падал на опечатке
клиента, ответ был 500 E_INTERNAL, а в журнал действий писалась «ошибка сервера»
(две опечатки давали четыре записи уровня error, которые диагностика DIA-15/16
считает повторяющимся дефектом). `limit=-1` SQLite понимает как «без предела».

VAL-01 — нечисловой предел: 422 E_VALIDATION, а не 500.
VAL-02 — отрицательный предел и смещение: 422.
VAL-03 — предел выше допустимого: 422 (защита от выгрузки всей таблицы).
VAL-04 — неизвестный класс релевантности: 422, а не молча пустая выдача.
VAL-05 — корректные значения работают как раньше.
VAL-06 — отказ разбора параметра не пишется в журнал как ошибка сервера.
VAL-07 — журнал и его выгрузка проверяют параметры так же, как остальные маршруты.
VAL-08 — в обработчиках HTTP-класса проверка параметров вызывается с self, а не с req.
"""
from __future__ import annotations

from isheika.api import server as SRV
from isheika.contracts import CoreError
from isheika.storage import db

from .base import BaseCase


class _Req:
    """Мини-запрос: разбор параметров не зависит от сокета."""

    def __init__(self, qs: dict):
        self.qs = qs


class QueryParamTests(BaseCase):
    def test_VAL_01_non_numeric_limit_is_validation_error(self):
        with self.assertRaises(CoreError) as ctx:
            SRV.qs_int(_Req({"limit": "abc"}), "limit", 100)
        self.assertEqual(ctx.exception.error.code, "E_VALIDATION")
        with self.assertRaises(CoreError):
            SRV.qs_int(_Req({"limit": "1e3"}), "limit", 100)

    def test_VAL_02_negative_values_rejected(self):
        for name, value in (("limit", "-1"), ("offset", "-5")):
            with self.assertRaises(CoreError) as ctx:
                SRV.qs_int(_Req({name: value}), name, 0)
            self.assertEqual(ctx.exception.error.code, "E_VALIDATION")

    def test_VAL_03_oversized_limit_rejected(self):
        with self.assertRaises(CoreError):
            SRV.qs_int(_Req({"limit": "99999999"}), "limit", 100)
        self.assertEqual(SRV.qs_int(_Req({"limit": "1000"}), "limit", 100), 1000)

    def test_VAL_04_unknown_class_rejected(self):
        with self.assertRaises(CoreError) as ctx:
            SRV.qs_choice(_Req({"class": "BOGUS"}), "class", ("DIRECT", "ADJACENT", "BELOW_THRESHOLD"))
        self.assertEqual(ctx.exception.error.code, "E_VALIDATION")
        self.assertEqual(SRV.qs_choice(_Req({"class": "direct"}), "class", ("DIRECT",)), "DIRECT")
        self.assertIsNone(SRV.qs_choice(_Req({}), "class", ("DIRECT",)))

    def test_VAL_05_valid_values_unchanged(self):
        self.assertEqual(SRV.qs_int(_Req({}), "limit", 50), 50)
        self.assertEqual(SRV.qs_int(_Req({"limit": ""}), "limit", 50), 50)
        self.assertEqual(SRV.qs_int(_Req({"limit": "25"}), "limit", 50), 25)
        self.assertEqual(SRV.qs_int(_Req({"offset": "40"}), "offset", 0), 40)
        self.assertEqual(SRV.qs_int(_Req({"limit": "0"}), "limit", 50), 0)

    def test_VAL_06_param_error_is_not_server_error(self):
        """Отказ разбора — E_VALIDATION (422), он не попадает в журнал как E_INTERNAL."""
        before = db.count("ops_journal", "error_code=?", ("E_INTERNAL",))
        try:
            SRV.qs_int(_Req({"limit": "abc"}), "limit", 100)
        except CoreError as e:
            self.assertEqual(e.error.code, "E_VALIDATION")
        self.assertEqual(db.count("ops_journal", "error_code=?", ("E_INTERNAL",)), before)


class JournalParamTests(BaseCase):
    def test_VAL_07_journal_routes_validate_params(self):
        """ИД-38: маршрут журнала и выгрузка разбирали limit напрямую."""
        import inspect

        from isheika.api import server as SRV
        for fn in (SRV.r_journal,):
            src = inspect.getsource(fn)
            self.assertNotIn("int(q.get", src)
        self.assertEqual(SRV.qs_int(_Req({"limit": "200"}), "limit", 200), 200)
        with self.assertRaises(CoreError):
            SRV.qs_int(_Req({"limit": "abc"}), "limit", 200)
        # выгрузка журнала допускает больший предел, но тоже проверяет значение
        self.assertEqual(SRV.qs_int(_Req({"limit": "20000"}), "limit", 5000, hi=50_000), 20000)
        with self.assertRaises(CoreError):
            SRV.qs_int(_Req({"limit": "999999"}), "limit", 5000, hi=50_000)


class HandlerGuardTests(BaseCase):
    def test_VAL_08_handler_methods_pass_self_to_param_checks(self):
        """ИД-38: в методах Handler нет переменной req — вызов qs_int(req, …)
        ронял соединение без ответа (выгрузка журнала). Сторожевая проверка."""
        import inspect

        from isheika.api import server as SRV
        src = inspect.getsource(SRV)
        tail = src[src.index("class Handler("):]
        self.assertNotIn("qs_int(req", tail)
        self.assertNotIn("qs_choice(req", tail)
