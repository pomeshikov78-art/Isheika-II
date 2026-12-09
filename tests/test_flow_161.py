"""Испытания редакции 1.6.1 (ИД-45…ИД-47).

Основание — раздел «Осталось на следующие редакции» редакции 1.6.0:
  * при занятом пределе параллельности запуск отклонялся (E_QUOTA) — работу
    приходилось повторять вручную, очереди ожидания не было (ИД-45);
  * выборка доказательств и примеры диагностики молча усечены, а CSV отчёта
    обещал «полную выгрузку», хотя выгружал то же окно 500 записей (ИД-46);
  * сбой обработчика источника оставлял задание в состоянии running навсегда,
    без причины в БД и журнале; кривая запись роняла весь источник (ИД-47).

QUE-01 — при занятости запуск ждёт в очереди, а не отклоняется.
QUE-02 — освободилось место: ожидающее исследование стартует само.
QUE-03 — очередь заполнена: отказ E_QUOTA с внятным сообщением.
QUE-04 — отмена снимает ожидание; повторный запуск не двоит очередь.
PAG-01 — страница доказательств сообщает общее число и признак усечения.
PAG-02 — CSV доказательств содержит все записи, а не окно 500.
PAG-03 — диагностика показывает, что примеры ограничены.
SRC-01 — сбой потока коннектора закрывает задание с причиной и пишет журнал.
SRC-02 — кривая запись отбраковывается со счётчиком и причиной, источник живёт.
SRC-03 — миграция 0010 закрывает зависшие задания прошлых редакций.
SRC-04 — сбой в потоке run_all закрывает задание (проверка места вызова).
CHK-01 — проверка интерфейса считает успехом только явное true (ИД-48).
QUE-05 — предел параллельности настраивается админом и проверяет границы.
QUE-06 — очередь хранится в БД и переживает «перезапуск» (ИД-49, ред. 1.6.2).
QUE-07 — восстановление запускает ожидающих и убирает отменённых.
PAG-04 — все основания находки диагностики доступны страницами (ИД-50).
PAG-05 — неизвестное правило проверки отклоняется.
SIL-01 — повреждённый файл настроек не меняет политику молча (ИД-51).
SIL-02 — повреждённый JSON в поле отмечается предупреждением.
SIL-03 — потерянное событие ленты и непроведённый аудит видны в журнале.
QUE-08 — исследование, прерванное перезапуском, помечается и может быть продолжено.
QUE-09 — автопродолжение прерванных — явная политика (ИД-52, ред. 1.6.3).
LCK-01 — вторая копия программы на том же каталоге данных не запускается (ИД-53).
LCK-02 — разные каталоги данных не мешают друг другу.
SIL-04 — отброшенные при починке поля ответа ИИ видны (ИД-54, ред. 1.6.3).
SIL-05 — отказ типографской PDF-вёрстки отмечается, отчёт всё равно собирается.
"""
from __future__ import annotations

import csv
import io
import threading
import time

from isheika.analytics import evidence as EV
from isheika.api import service as S
from isheika.config import SETTINGS
from isheika.contracts import CoreError, iso_now
from isheika.reports import builder as RB
from isheika.search import manager as M
from isheika.storage import db
from isheika.workflow import engine as ENG
from isheika import diagnostics as DG

from .base import BaseCase


class _Slots:
    """Занятые места параллельности без реального выполнения этапов."""

    def __init__(self, case: BaseCase, running: int, queue: int | None = None):
        self.case, self.running = case, running
        self.old_par = SETTINGS.max_parallel_research
        self.old_queue = SETTINGS.research_queue_limit
        self.holders: list[tuple[threading.Thread, threading.Event]] = []
        self.rids: list[str] = []

    def __enter__(self):
        SETTINGS.max_parallel_research = self.running
        return self

    def occupy(self, n: int):
        for i in range(n):
            stop = threading.Event()
            th = threading.Thread(target=stop.wait, daemon=True)
            th.start()
            rid = f"res-holder-{i}-{time.time_ns()}"
            ENG._RUNNING[rid] = th
            self.holders.append((th, stop))
            self.rids.append(rid)

    def release(self):
        for th, stop in self.holders:
            stop.set()
        for th, _ in self.holders:
            th.join(timeout=5)
        for rid in self.rids:
            ENG._RUNNING.pop(rid, None)
        self.holders.clear()

    def __exit__(self, *exc):
        self.release()
        SETTINGS.max_parallel_research = self.old_par
        SETTINGS.research_queue_limit = self.old_queue
        ENG._QUEUE.clear()
        return False


class QueueTests(BaseCase):
    def test_QUE_01_busy_limit_queues_instead_of_rejecting(self):
        rid = self.make_research("ожидание места")
        old_q = SETTINGS.research_queue_limit
        try:
            with _Slots(self, running=1) as slots:
                slots.occupy(1)
                res = ENG.start(rid)
                self.assertEqual(res["status"], "queued")
                self.assertEqual(res["position"], 1)
                st = ENG.status(rid)
                self.assertEqual(st["queue_position"], 1)
                self.assertFalse(st["running"])
                self.assertEqual(ENG.queue_state()["queued"], [rid])
        finally:
            SETTINGS.research_queue_limit = old_q
            ENG.cancel(rid)

    def test_QUE_02_free_slot_starts_queued_research(self):
        """Освобождение места запускает ожидающего — вручную повторять не нужно."""
        rid = self.make_research("автозапуск из очереди")
        started = threading.Event()
        original = ENG._run_stages

        def stub(research_id, *a, **k):
            started.set()

        ENG._run_stages = stub
        try:
            with _Slots(self, running=1) as slots:
                slots.occupy(1)
                self.assertEqual(ENG.start(rid)["status"], "queued")
                slots.release()
                ENG._pump()
                self.assertTrue(started.wait(timeout=5), "ожидающее исследование не стартовало")
                self.assertEqual(ENG._QUEUE, [])
        finally:
            ENG._run_stages = original
            ENG.cancel(rid)
            ENG._RUNNING.pop(rid, None)

    def test_QUE_03_full_queue_rejects_with_reason(self):
        rid = self.make_research("переполнение очереди")
        old_q = SETTINGS.research_queue_limit
        try:
            SETTINGS.research_queue_limit = 1
            with _Slots(self, running=1) as slots:
                slots.occupy(1)
                first = ENG.start(rid)
                self.assertEqual(first["status"], "queued")
                # повторный запуск того же исследования не занимает второе место
                again = ENG.start(rid)
                self.assertEqual(again["status"], "queued")
                self.assertEqual(again["position"], 1)
                other = self.make_research("второй в очереди")
                with self.assertRaises(CoreError) as ctx:
                    ENG.start(other)
                self.assertEqual(ctx.exception.error.code, "E_QUOTA")
                self.assertIn("очередь заполнена", ctx.exception.error.message)
        finally:
            SETTINGS.research_queue_limit = old_q
            ENG.cancel(rid)

    def test_QUE_04_cancel_removes_from_queue(self):
        rid = self.make_research("отмена ожидания")
        with _Slots(self, running=1) as slots:
            slots.occupy(1)
            ENG.start(rid)
            self.assertIn(rid, ENG.queue_state()["queued"])
            ENG.cancel(rid)
            self.assertNotIn(rid, ENG.queue_state()["queued"])
            self.assertIsNone(ENG.status(rid)["queue_position"])


class PagingTests(BaseCase):
    def _evidence(self, n: int) -> tuple[str, str, str]:
        rid = self.make_research("постраничная выгрузка")
        did = self.add_doc(rid, "Материал постраничной выгрузки")
        cid = self.add_claim(rid, "Утверждение постраничной выгрузки")
        for i in range(n):
            self.add_evidence(rid, cid, did)
        return rid, did, cid

    def test_PAG_01_page_reports_total_and_truncation(self):
        rid, _, _ = self._evidence(7)
        page = S.evidence_page(rid, limit=3, offset=0)
        self.assertEqual(page["total"], 7)
        self.assertEqual(len(page["items"]), 3)
        self.assertTrue(page["truncated"])
        last = S.evidence_page(rid, limit=3, offset=6)
        self.assertEqual(len(last["items"]), 1)
        self.assertFalse(last["truncated"])
        ids = [e["id"] for e in EV.evidence_all(rid, page=3)]
        self.assertEqual(len(ids), 7)
        self.assertEqual(len(set(ids)), 7, "страницы не должны двоить записи")

    def test_PAG_02_csv_export_contains_all_evidence(self):
        """Отчёт обещает полную выгрузку — CSV обязан содержать все записи."""
        rid, _, _ = self._evidence(12)
        data = RB.collect(rid)
        data["evidence"] = EV.evidence_for(rid, limit=5)      # окно просмотра
        data["evidence_window"] = EV.evidence_window(rid, limit=5)
        text = RB.build_csv(data, "evidence")
        rows = [r for r in csv.reader(io.StringIO(text)) if r]
        self.assertEqual(len(rows) - 1, 12, "CSV выгрузил только окно просмотра")
        self.assertTrue(any("полный состав" in w for w in RB.warnings(data)))

    def test_PAG_03_diagnostics_marks_limited_examples(self):
        rid = self.make_research("примеры диагностики")
        for i in range(14):
            db.insert("core_state_history", {
                "id": f"sth-{i}-{time.time_ns()}", "entity_kind": "research", "entity_id": rid,
                "from_state": "completed", "to_state": "draft", "reason": "проверка примеров",
                "actor": "test", "created_at": iso_now()})
        res = DG.run(research_id=rid)
        bad = [f for f in res["findings"] if f["code"] == "DIA-02"]
        self.assertTrue(bad, "нарушение автомата не найдено")
        f = bad[0]
        self.assertEqual(f["examples_total"], 14)
        self.assertEqual(f["examples_shown"], 10)
        self.assertTrue(f["examples_truncated"])


class SourceAccountingTests(BaseCase):
    def test_SRC_01_crashed_connector_closes_job_with_reason(self):
        rid = self.make_research("сбой источника")
        jid = f"sj-crash-{time.time_ns()}"
        db.insert("search_jobs", {
            "id": jid, "research_id": rid, "connector_code": "CON-ARXIV", "source_code": "SRC-0010",
            "branch": "core", "expression": "test", "status": "running", "attempts": 1,
            "found_count": 0, "created_at": iso_now()})
        job = db.one("SELECT * FROM search_jobs WHERE id=?", (jid,))
        before = db.count("ops_journal", "action=?", ("search.source_crash",))
        M.fail_source_job(job, "E_INTERNAL", "TypeError: кривой разбор", research_id=rid,
                          exc=TypeError("кривой разбор"))
        row = db.one("SELECT * FROM search_jobs WHERE id=?", (jid,))
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["error_code"], "E_INTERNAL")
        self.assertIsNotNone(row["finished_at"])
        self.assertEqual(db.count("ops_journal", "action=?", ("search.source_crash",)), before + 1)

    def test_SRC_02_bad_record_is_skipped_with_reason(self):
        """Кривая запись не роняет источник и не теряется молча."""
        rid = self.make_research("отбраковка записи")
        jid = f"sj-skip-{time.time_ns()}"
        db.insert("search_jobs", {
            "id": jid, "research_id": rid, "connector_code": "CON-SIM", "source_code": "SRC-X-CON-SIM",
            "branch": "core", "expression": "тест", "status": "running", "attempts": 1,
            "found_count": 0, "created_at": iso_now()})
        job = db.one("SELECT * FROM search_jobs WHERE id=?", (jid,))
        good = self.document(title="Исправная запись источника")
        bad = self.document(title="Кривая запись источника")
        original = M._store_document
        calls = {"n": 0}

        def flaky(research_id, doc, dedup=None, **kw):
            calls["n"] += 1
            if getattr(doc, "title", "") == "Кривая запись источника":
                raise ValueError("нет обязательного поля")
            return original(research_id, doc, dedup, **kw)

        class _Conn:
            def available(self):
                return True, ""

            def search(self, *a, **k):
                return [good, bad]

        from isheika.search import query_parser as QP, expansion as EX
        q = QP.parse("тестовая тема связи")
        ex = EX.build(q, languages=["ru", "en"])
        profile = {"languages": ["ru", "en"], "max_docs_per_source": 20}
        orig_build = M.build_connector
        M._store_document = flaky
        M.build_connector = lambda meta: _Conn()
        try:
            res = M.run_search_job(job, rid, q, ex, None, profile)
        finally:
            M._store_document = original
            M.build_connector = orig_build
        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["skipped"], 1)
        self.assertEqual(res["stored"], 1)
        row = db.one("SELECT * FROM search_jobs WHERE id=?", (jid,))
        self.assertEqual(row["skipped_count"], 1)
        self.assertEqual(row["stored_count"], 1)
        reasons = db.dec(row, "skip_reasons")["skip_reasons"]
        self.assertTrue(reasons and "нет обязательного поля" in reasons[0]["reason"])
        self.assertGreaterEqual(db.count("ops_journal", "action=?", ("search.record_skipped",)), 1)

    def test_SRC_03_migration_closes_stale_running_jobs(self):
        from isheika.storage import migrate as MIG
        rid = self.make_research("зависшее задание")
        jid = f"sj-stale-{time.time_ns()}"
        db.insert("search_jobs", {
            "id": jid, "research_id": rid, "connector_code": "CON-ARXIV", "source_code": "SRC-0010",
            "branch": "core", "expression": "тест", "status": "running", "attempts": 1,
            "found_count": 0, "created_at": iso_now(), "started_at": iso_now()})
        conn = db.connect()
        info = MIG.migrate_0010_source_accounting(conn)
        conn.commit()
        self.assertGreaterEqual(info["stale_jobs_closed"], 1)
        row = db.one("SELECT * FROM search_jobs WHERE id=?", (jid,))
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["error_code"], "E_INTERNAL")
        self.assertIn("не завершено", row["error_message"])


class SourceCrashPathTests(BaseCase):
    def test_SRC_04_run_all_closes_crashed_job(self):
        """ИД-47: сбой обработчика в пуле потоков оставлял задание running навсегда."""
        from isheika.search import query_parser as QP, expansion as EX
        rid = self.make_research("сбой в пуле источников")
        jid = f"sj-pool-{time.time_ns()}"
        db.insert("search_jobs", {
            "id": jid, "research_id": rid, "connector_code": "CON-SIM", "source_code": "SRC-X-CON-SIM",
            "branch": "core", "expression": "тест", "status": "queued", "attempts": 0,
            "found_count": 0, "created_at": iso_now()})
        job = db.one("SELECT * FROM search_jobs WHERE id=?", (jid,))
        q = QP.parse("тестовая тема связи")
        ex = EX.build(q, languages=["ru", "en"])

        def boom(*a, **k):
            raise RuntimeError("обрыв разбора ответа источника")

        original = M.run_search_job
        M.run_search_job = boom
        try:
            res = M.run_all(rid, [job], q, ex, {"languages": ["ru", "en"]})
        finally:
            M.run_search_job = original
        self.assertEqual(res["sources_failed"], 1)
        row = db.one("SELECT * FROM search_jobs WHERE id=?", (jid,))
        self.assertEqual(row["status"], "failed", "задание осталось висеть в состоянии running")
        self.assertEqual(row["error_code"], "E_INTERNAL")
        self.assertIn("обрыв разбора", row["error_message"])
        self.assertIsNotNone(row["finished_at"])


class CheckHarnessTests(BaseCase):
    def test_CHK_01_ui_harness_counts_only_explicit_true(self):
        """ИД-48: строка с диагнозом считалась успехом — набор не мог провалиться."""
        import pathlib
        src = pathlib.Path(__file__).resolve().parents[1] / "tools" / "ui_check.mjs"
        text = src.read_text(encoding="utf-8")
        self.assertIn("const ok = r === true;", text)
        self.assertNotIn("extra.push([!!r,", text)


class SettingsTests(BaseCase):
    def test_QUE_05_parallelism_setting_is_validated(self):
        old = (SETTINGS.max_parallel_research, SETTINGS.research_queue_limit)
        try:
            res = S.update_settings({"max_parallel_research": 2, "research_queue_limit": 8}, actor="tester")
            self.assertEqual(res["changed"]["max_parallel_research"], 2)
            self.assertEqual(SETTINGS.research_queue_limit, 8)
            for bad in ({"max_parallel_research": 0}, {"max_parallel_research": 99},
                        {"max_parallel_research": "много"}, {"research_queue_limit": -1}):
                with self.assertRaises(CoreError) as ctx:
                    S.update_settings(bad, actor="tester")
                self.assertEqual(ctx.exception.error.code, "E_VALIDATION")
        finally:
            SETTINGS.max_parallel_research, SETTINGS.research_queue_limit = old


class DurableQueueTests(BaseCase):
    def test_QUE_06_queue_survives_process_restart(self):
        """ИД-49: очередь жила в памяти — после перезапуска никто не стартовал."""
        rid = self.make_research("очередь после перезапуска")
        with _Slots(self, running=1) as slots:
            slots.occupy(1)
            self.assertEqual(ENG.start(rid)["status"], "queued")
            self.assertIsNotNone(db.one("SELECT * FROM research_queue WHERE research_id=?", (rid,)))
            # имитация перезапуска: память процесса пуста, БД сохранена
            ENG._QUEUE.clear()
            ENG._RUNNING.clear()
            self.assertEqual(ENG.queue_state()["queued"], [rid])
            self.assertEqual(ENG.status(rid)["queue_position"], 1)

    def test_QUE_07_restore_starts_waiting_and_drops_cancelled(self):
        rid = self.make_research("восстановление очереди")
        gone = self.make_research("отменённый в очереди")
        started = []
        original = ENG._run_stages

        def stub(research_id, *a, **k):
            started.append(research_id)

        ENG._run_stages = stub
        old_par = SETTINGS.max_parallel_research
        try:
            with _Slots(self, running=1) as slots:
                slots.occupy(1)
                ENG.start(rid)
                ENG.start(gone)
                ENG.cancel(gone)
                self.assertIsNone(db.one("SELECT * FROM research_queue WHERE research_id=?", (gone,)))
                slots.release()
                ENG._QUEUE.clear()
                ENG._RUNNING.clear()
                SETTINGS.max_parallel_research = 2
                info = ENG.restore_queue()
                self.assertEqual(info["restored"], 1)
                deadline = time.time() + 5
                while not started and time.time() < deadline:
                    time.sleep(0.05)
                self.assertIn(rid, started, "ожидающее исследование не стартовало после восстановления")
                self.assertEqual(ENG._queue_rows(), [])
        finally:
            ENG._run_stages = original
            SETTINGS.max_parallel_research = old_par
            ENG.cancel(rid)
            ENG._RUNNING.pop(rid, None)


class DiagnosticsExamplesTests(BaseCase):
    def _bad_transitions(self, n: int) -> str:
        rid = self.make_research("основания находки")
        for i in range(n):
            db.insert("core_state_history", {
                "id": f"sth-ex-{i}-{time.time_ns()}", "entity_kind": "research", "entity_id": rid,
                "from_state": "completed", "to_state": "draft", "reason": "проверка оснований",
                "actor": "test", "created_at": iso_now()})
        return rid

    def test_PAG_04_all_examples_are_reachable_by_pages(self):
        rid = self._bad_transitions(23)
        first = DG.examples("DIA-02", rid, limit=10, offset=0)
        self.assertEqual(first["total"], 23)
        self.assertEqual(len(first["items"]), 10)
        self.assertTrue(first["truncated"])
        rest = DG.examples("DIA-02", rid, limit=10, offset=20)
        self.assertEqual(len(rest["items"]), 3)
        self.assertFalse(rest["truncated"])
        seen = []
        offset = 0
        while True:
            page = DG.examples("DIA-02", rid, limit=7, offset=offset)
            seen.extend(page["items"])
            if not page["truncated"]:
                break
            offset += 7
        self.assertEqual(len(seen), 23, "часть оснований недоступна")
        # обычный прогон по-прежнему показывает окно и объявляет его
        run = DG.run(research_id=rid)
        f = next(x for x in run["findings"] if x["code"] == "DIA-02")
        self.assertEqual(f["examples_shown"], 10)
        self.assertEqual(f["examples_total"], 23)

    def test_PAG_05_unknown_rule_rejected(self):
        with self.assertRaises(CoreError) as ctx:
            DG.examples("DIA-999")
        self.assertEqual(ctx.exception.error.code, "E_VALIDATION")
        page = S.diagnostics_examples("DIA-02", None, limit=5, offset=0)
        self.assertIn("total", page)


class SilentFailureTests(BaseCase):
    def test_SIL_01_broken_config_is_reported_and_kept(self):
        """ИД-51: повреждённый config.json молча подменял политику значениями по умолчанию."""
        import os
        import tempfile

        from isheika import config as CFG
        folder = tempfile.mkdtemp()
        cfg = os.path.join(folder, "config.json")
        with open(cfg, "w", encoding="utf-8") as f:
            f.write('{"network_enabled": tru')          # обрезанный JSON
        old_dir = CFG.DATA_DIR
        try:
            CFG.DATA_DIR = folder
            s = CFG.Settings.load()
            self.assertTrue(s.config_load_error, "повреждение файла настроек не отмечено")
            self.assertTrue(s.config_backup and os.path.exists(s.config_backup),
                            "копия повреждённого файла не сохранена")
        finally:
            CFG.DATA_DIR = old_dir

    def test_SIL_02_broken_json_field_is_logged(self):
        before = db.count("ops_journal", "action=?", ("storage.bad_json",))
        row = {"payload": "{не json"}
        out = db.dec(row, "payload")
        self.assertEqual(out["payload"], "{не json")     # значение не потеряно
        self.assertEqual(db.count("ops_journal", "action=?", ("storage.bad_json",)), before + 1)
        db.dec({"payload": "{не json"}, "payload")        # повторно — без спама
        self.assertEqual(db.count("ops_journal", "action=?", ("storage.bad_json",)), before + 1)

    def test_SIL_03_lost_event_and_failed_audit_are_logged(self):
        from isheika.workflow import events as EVW
        rid = self.make_research("потерянное событие")
        original = db.insert

        def flaky(table, row, *a, **k):
            if table == "workflow_events":
                raise RuntimeError("лента недоступна")
            return original(table, row, *a, **k)

        db.insert = flaky
        try:
            before = db.count("ops_journal", "action=?", ("workflow.event_lost",))
            EVW.emit("job.progress", research_id=rid, payload={"stage": "source_search"})
            self.assertEqual(db.count("ops_journal", "action=?", ("workflow.event_lost",)), before + 1)
        finally:
            db.insert = original

        def flaky_audit(table, row, *a, **k):
            if table == "audit_log":
                raise RuntimeError("аудит недоступен")
            return original(table, row, *a, **k)

        db.insert = flaky_audit
        try:
            before = db.count("ops_journal", "action=?", ("audit.write_failed",))
            S.audit("tester", "test.action", "test", None)
            self.assertEqual(db.count("ops_journal", "action=?", ("audit.write_failed",)), before + 1)
        finally:
            db.insert = original


class RestartTests(BaseCase):
    def test_QUE_08_interrupted_research_is_marked_on_restore(self):
        rid = self.make_research("прервано перезапуском")
        ENG.set_research_state(rid, "queued", reason="постановка в очередь")
        ENG.set_research_state(rid, "running", reason="имитация прежнего процесса")
        ENG._RUNNING.clear()
        info = ENG.restore_queue()
        self.assertGreaterEqual(info["interrupted"], 1)
        row = db.one("SELECT status FROM core_researches WHERE id=?", (rid,))
        self.assertEqual(row["status"], "partial")
        self.assertTrue(db.count("workflow_events", "research_id=? AND event_type=?",
                                 (rid, "research.interrupted")) >= 1)


class AutoResumeTests(BaseCase):
    def test_QUE_09_auto_resume_is_explicit_policy(self):
        """ИД-52: по умолчанию прерванное ждёт аналитика; политика включает продолжение."""
        rid = self.make_research("политика автопродолжения")
        ENG.set_research_state(rid, "queued", reason="постановка")
        ENG.set_research_state(rid, "running", reason="имитация прежнего процесса")
        ENG._RUNNING.clear()
        old = SETTINGS.auto_resume_interrupted
        started = []
        original = ENG._run_stages

        def stub(research_id, *a, **k):
            started.append(research_id)

        ENG._run_stages = stub
        try:
            SETTINGS.auto_resume_interrupted = False
            info = ENG.restore_queue()
            self.assertEqual(info["auto_resumed"], 0)
            self.assertEqual(db.one("SELECT status FROM core_researches WHERE id=?", (rid,))["status"],
                             "partial")
            # включённая политика: исследование возвращается в очередь с продолжением
            db.update("core_researches", "id", rid, {"status": "running"})
            SETTINGS.auto_resume_interrupted = True
            with _Slots(self, running=1) as slots:
                slots.occupy(1)                     # место занято — ожидание видно в БД
                info = ENG.restore_queue()
                self.assertEqual(info["auto_resumed"], 1)
                row = db.one("SELECT * FROM research_queue WHERE research_id=?", (rid,))
                self.assertIsNotNone(row)
                self.assertEqual(row["resume"], 1)
                slots.release()
                ENG._pump()
                deadline = time.time() + 5
                while rid not in started and time.time() < deadline:
                    time.sleep(0.05)
                self.assertIn(rid, started)
        finally:
            SETTINGS.auto_resume_interrupted = old
            ENG._run_stages = original
            ENG.cancel(rid)
            ENG._RUNNING.pop(rid, None)


class InstanceLockTests(BaseCase):
    def test_LCK_01_second_copy_on_same_data_dir_is_refused(self):
        import tempfile

        from isheika.storage import instance as INST
        folder = tempfile.mkdtemp()
        try:
            path = INST.acquire(folder)
            self.assertTrue(path.endswith("instance.lock"))
            self.assertIn("pid=", INST.holder())
            # вторая копия: тот же каталог — захват невозможен
            with self.assertRaises(OSError):
                INST._lock_file(path)
        finally:
            INST.release()
        # после освобождения каталог снова доступен
        INST.acquire(folder)
        INST.release()

    def test_LCK_02_different_data_dirs_do_not_conflict(self):
        import tempfile

        from isheika.storage import instance as INST
        a, b = tempfile.mkdtemp(), tempfile.mkdtemp()
        try:
            INST.acquire(a)
            fh = INST._lock_file(__import__("os").path.join(b, "instance.lock"))
            fh.close()                      # другой каталог свободен
        finally:
            INST.release()


class RepairVisibilityTests(BaseCase):
    def test_SIL_04_dropped_fields_are_reported(self):
        """ИД-54: поле исчезало при починке формата, ответ выглядел согласованным."""
        from isheika.ai import orchestrator as O
        schema = {"properties": {"score": {"type": "number"}, "title": {"type": "string"}}}
        dropped: list[dict] = []
        out = O._repair({"score": "не число", "title": "заголовок"}, schema, dropped)
        self.assertNotIn("score", out)
        self.assertEqual(out["title"], "заголовок")
        self.assertEqual(len(dropped), 1)
        self.assertEqual(dropped[0]["field"], "score")
        self.assertEqual(dropped[0]["expected"], "number")

    def test_SIL_05_pdf_fallback_is_logged_and_report_built(self):
        import os
        import sys
        import tempfile
        import types

        rid = self.make_research("отказ вёрстки PDF")
        self.add_doc(rid, "Материал для PDF")
        data = RB.collect(rid)
        path = os.path.join(tempfile.mkdtemp(), "report.pdf")
        fake = types.ModuleType("weasyprint")

        class _HTML:
            def __init__(self, *a, **k):
                pass

            def write_pdf(self, *a, **k):
                raise RuntimeError("вёрстка не удалась")

        fake.HTML = _HTML
        saved = sys.modules.get("weasyprint")
        sys.modules["weasyprint"] = fake
        try:
            before = db.count("ops_journal", "action=?", ("report.pdf_fallback",))
            from isheika.reports import pdf as PDF
            PDF.build_pdf(data, path)
            self.assertEqual(db.count("ops_journal", "action=?", ("report.pdf_fallback",)), before + 1)
        finally:
            if saved is None:
                sys.modules.pop("weasyprint", None)
            else:
                sys.modules["weasyprint"] = saved
        self.assertTrue(os.path.exists(path) and os.path.getsize(path) > 500,
                        "отчёт не собран встроенной вёрсткой")
