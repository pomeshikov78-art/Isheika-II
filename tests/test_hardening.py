"""Испытания граничных случаев и сопровождения (ИД-39…ИД-44, ред. 1.6.0).

Основание — ревизия кода 1.5.3 (`results/РЕВИЗИЯ-КОДА-1.5.3.md`):
  * пробельный запрос давал ядро [''] и выражение (""); «!!! ???» становилось
    термином; длина запроса не ограничивалась;
  * грубая основа слова переводила «систематика видов» как `system`;
  * диагностика и выборки доказательств молча усечены окном;
  * повреждённый отпечаток маскировался под «разные документы»;
  * число одновременных исследований не ограничено; реестр потоков не чистился.

HRD-01 — пустой, пробельный и мусорный запрос отклоняется (422).
HRD-02 — слишком длинный запрос отклоняется.
HRD-03 — обычный запрос проходит без изменений.
HRD-04 — «систематика» не переводится как «система», словоформы переводятся.
HRD-05 — диагностика сообщает окно просмотра и признак усечения.
HRD-06 — выборка доказательств сообщает, что она ограничена окном.
HRD-07 — повреждённый отпечаток отмечается предупреждением, а не молчит.
HRD-08 — предел одновременных исследований соблюдается, реестр чистится
         (ред. 1.6.1: при заполненной очереди — отказ, иначе ожидание, ИД-45).
HRD-09 — испытание не наследует данные соседнего испытания (ИД-43).
"""
from __future__ import annotations

import threading

from isheika.analytics import evidence as EV
from isheika.api import service as S
from isheika.config import SETTINGS
from isheika.contracts import CoreError
from isheika.search import expansion as EX, normalize as norm, query_parser as QP
from isheika.storage import db
from isheika.workflow import engine as ENG
from isheika import diagnostics as DG

from .base import BaseCase


class QueryHardeningTests(BaseCase):
    def test_HRD_01_empty_and_punctuation_queries_rejected(self):
        for raw in ("", "   ", "!!! ??? ", "—", "а"):
            with self.assertRaises(CoreError) as ctx:
                S.validate_query(raw)
            self.assertEqual(ctx.exception.error.code, "E_VALIDATION", f"принято: {raw!r}")
        with self.assertRaises(CoreError):
            S.preview_query({"query": "   "})

    def test_HRD_02_overlong_query_rejected(self):
        with self.assertRaises(CoreError) as ctx:
            S.validate_query("связь " * 200)
        self.assertEqual(ctx.exception.error.code, "E_VALIDATION")
        self.assertIn(str(S.QUERY_MAX_LEN), ctx.exception.error.message)

    def test_HRD_03_normal_query_passes(self):
        self.assertEqual(S.validate_query("  6G   связь "), "6G связь")
        self.assertEqual(S.validate_query("бшпд"), "бшпд")
        p = S.preview_query({"query": "цифровой двойник сети связи"})
        self.assertTrue(p["expansion"]["branches"])

    def test_HRD_04_stem_does_not_translate_a_different_word(self):
        """ИД-40: «систематика видов» получала англоязычную ветвь `system`."""
        ex = EX.build(QP.parse("систематика видов"), languages=["ru", "en"])
        self.assertNotIn("system", ex.translations)
        # словоформы настоящей темы переводятся по-прежнему
        ex2 = EX.build(QP.parse("технологии цифровых двойников в системах связи"), languages=["ru", "en"])
        self.assertIn("digital twin", ex2.translations)
        ex3 = EX.build(QP.parse("система связи"), languages=["ru", "en"])
        self.assertIn("system", ex3.translations)


class WindowTests(BaseCase):
    def test_HRD_05_diagnostics_reports_window(self):
        rid = self.make_research("окна диагностики")
        self.add_doc(rid, "Материал окна")
        res = DG.run(research_id=rid)
        self.assertIn("windows", res)
        self.assertTrue(res["windows"], "окна просмотра не сообщаются")
        self.assertIn("truncated", res)
        for w in res["windows"]:
            self.assertEqual(w["truncated"], w["scanned"] >= w["window"])

    def test_HRD_06_evidence_window_is_visible(self):
        rid = self.make_research("окно доказательств")
        did = self.add_doc(rid, "Материал доказательств")
        cid = self.add_claim(rid, "Утверждение окна")
        for _ in range(3):
            self.add_evidence(rid, cid, did)
        win = EV.evidence_window(rid, limit=2)
        self.assertEqual(win["total"], 3)
        self.assertTrue(win["truncated"])
        self.assertEqual(len(EV.evidence_for(rid, limit=2)), 2)
        self.assertFalse(EV.evidence_window(rid)["truncated"])


class FingerprintTests(BaseCase):
    def test_HRD_07_broken_simhash_is_logged(self):
        before = db.count("ops_journal", "action=?", ("dedup.bad_simhash",))
        self.assertEqual(norm.hamming("zzzz", "0000000000000000"), 64)
        self.assertEqual(db.count("ops_journal", "action=?", ("dedup.bad_simhash",)), before + 1)
        # отсутствие отпечатка — не дефект, а «сравнивать нечего»
        self.assertEqual(norm.hamming("", "0000000000000000"), 64)
        self.assertEqual(db.count("ops_journal", "action=?", ("dedup.bad_simhash",)), before + 1)


class ConcurrencyTests(BaseCase):
    def test_HRD_08_parallel_research_limit_and_cleanup(self):
        rid = self.make_research("предел параллельности")
        stop = threading.Event()
        holder = threading.Thread(target=stop.wait, daemon=True)
        holder.start()
        old_limit = SETTINGS.max_parallel_research
        old_queue = SETTINGS.research_queue_limit
        try:
            SETTINGS.max_parallel_research = 1
            old_queue = SETTINGS.research_queue_limit
            SETTINGS.research_queue_limit = 0
            ENG._RUNNING["res-fake-holder"] = holder
            with self.assertRaises(CoreError) as ctx:
                ENG.start(rid)
            self.assertEqual(ctx.exception.error.code, "E_QUOTA")
            SETTINGS.research_queue_limit = old_queue
            # завершённый поток убирается из реестра и не занимает место
            stop.set()
            holder.join(timeout=5)
            ENG._RUNNING["res-fake-holder"] = holder
            SETTINGS.max_parallel_research = 4
            res = ENG.start(rid)
            self.assertIn(res["status"], ("accepted", "already_running"))
            self.assertNotIn("res-fake-holder", ENG._RUNNING)
        finally:
            SETTINGS.max_parallel_research = old_limit
            SETTINGS.research_queue_limit = old_queue
            stop.set()
            ENG._RUNNING.pop("res-fake-holder", None)
            ENG.cancel(rid)


class IsolationTests(BaseCase):
    def test_HRD_09_test_data_does_not_leak_between_cases(self):
        """ИД-43: база одна на процесс, документы глобальны — нужна очистка."""
        rid = self.make_research("изоляция испытаний")
        self.add_doc(rid, "Материал изоляции")
        self.assertTrue(self._marks, "отметки строк не сняты в setUp")
        self.assertGreater(db.count("content_documents"), 0)
        self.tearDown()
        self.assertEqual(db.count("content_documents", "title=?", ("Материал изоляции",)), 0)
        self.assertEqual(db.count("core_researches", "id=?", (rid,)), 0)
        # повторный вызов из unittest безопасен
        self.setUp()
