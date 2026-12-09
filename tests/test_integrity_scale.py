"""Испытания целостности и масштаба дедупликации (ИД-34…ИД-37, ред. 1.6.0).

Основание — ревизия кода редакции 1.5.3 (`results/РЕВИЗИЯ-КОДА-1.5.3.md`):
  * отпечаток документа = заголовок + год: две разные статьи «Введение» 2024
    с разными авторами склеивались в один логический документ (потеря материала);
  * `db.transaction` был объявлен, но не использовался: сбой при записи вхождения
    оставлял документ без вхождения — он не виден в корпусе, но участвует в дедупликации;
  * окно `LIMIT 2000` молча отключало дедупликацию на большом корпусе;
  * четыре полных скана на документ давали квадратичную стоимость прогона.

DED-04 — одноимённые материалы разных авторов остаются разными документами.
DED-05 — повтор того же материала по-прежнему опознаётся (контроль).
DED-06 — дедупликация работает и на корпусе больше 2000 документов.
TXN-01 — сбой записи вхождения не оставляет частичных данных.
TXN-02 — сбой записи связей не оставляет утверждение без связей.
IDX-01 — запросы дедупликации идут по индексам, а не полным сканом.
PERF-01 — стоимость сохранения документа не растёт с размером корпуса.
"""
from __future__ import annotations

import statistics
import time

from isheika.analytics import evidence as EV
from isheika.contracts import Document, iso_now, new_id
from isheika.search import dedup as DD, normalize as norm
from isheika.storage import db

from .base import BaseCase


def _doc(title: str, abstract: str, *, authors: list[str], year: str = "2024",
         url: str | None = None, excerpt: str = "Текст материала.") -> Document:
    return norm.normalize(Document(
        document_id=new_id("doc-"), source_code="SRC-0451", connector_code="CON-TEST",
        external_id=new_id("ext-"), title=title, url=url or ("https://example.org/" + new_id("u-")),
        doc_type="article", authors=authors, organizations=["НИИ"], country_iso2="RU",
        language="ru", published_at=f"{year}-05-01", abstract=abstract, text_excerpt=excerpt,
        evidence_class="primary_peer_reviewed", marker="П"))


def _filler(i: int, created_at: str = "2026-01-01T00:00:00Z") -> str:
    """Посторонний документ корпуса (вставляется напрямую, без дедупликации)."""
    d = _doc(f"Посторонний материал номер {i} о других темах",
             f"Иная аннотация {i} про другие объекты и темы.", authors=[f"Автор {i}"], year="2023")
    db.insert("content_documents", {
        "id": d.document_id, "logical_key": f"filler:{i}:{d.document_id}", "title": d.title,
        "normalized_title": DD.normalized_title(d.title), "doc_type": "article", "authors": d.authors,
        "organizations": d.organizations, "country_code": "RU", "language": "ru",
        "published_at": d.published_at, "publication_year": 2023, "abstract": d.abstract,
        "text_excerpt": d.text_excerpt, "content_hash": d.content_hash, "simhash": d.simhash,
        "body_hash": norm.body_hash(d.abstract, d.text_excerpt),
        "simhash_b1": norm.simhash_bands(d.simhash)[0], "simhash_b2": norm.simhash_bands(d.simhash)[1],
        "extraction_status": "NORMALIZED", "deduplication_status": "UNIQUE",
        "evidence_class": "primary_peer_reviewed", "origin_class": "PRIMARY", "marker": "П",
        "created_at": created_at, "updated_at": created_at})
    return d.document_id


class IntegrityTests(BaseCase):
    def test_DED_04_same_title_different_authors_stay_separate(self):
        """ИД-34: «Введение» 2024 разных авторов склеивалось в один документ."""
        rid = self.make_research("одноимённые материалы")
        a = DD.store(rid, _doc("Введение", "Совершенно другая статья про антенны.",
                               authors=["Смирнов А.А."]))
        b = DD.store(rid, _doc("Введение", "Другая статья про кодеки и модуляцию.",
                               authors=["Кузнецов Б.Б."]))
        self.assertNotEqual(a["document_id"], b["document_id"],
                            "разные материалы склеились в один документ")
        self.assertNotEqual(b["deduplication_status"], "DUPLICATE")
        self.assertEqual(db.count("content_documents", "normalized_title=?", ("введение",)), 2)

    def test_DED_05_same_material_is_still_deduplicated(self):
        """Контроль: тот же материал (авторы и текст совпали) — по-прежнему дубль."""
        rid = self.make_research("повтор материала")
        d = _doc("Загоризонтная связь на трассе 250 км", "Измерения тропосферного рассеяния.",
                 authors=["Иванов И.И."], year="2021")
        first = DD.store(rid, d)
        again = DD.store(rid, _doc("Загоризонтная связь на трассе 250 км",
                                   "Измерения тропосферного рассеяния.",
                                   authors=["Иванов И.И."], year="2021"))
        self.assertEqual(again["document_id"], first["document_id"])
        self.assertEqual(db.count("content_documents", "normalized_title=?",
                                  ("загоризонтная связь на трассе 250 км",)), 1)

    def test_DED_06_dedup_works_beyond_2000_documents(self):
        """ИД-36: окно LIMIT 2000 отключало дедупликацию на большом корпусе."""
        rid = self.make_research("окно дедупликации")
        title = "Загоризонтная связь на трассе 250 км: результаты натурных измерений"
        abstract = "Экспериментальное исследование тропосферного рассеяния на трассе 250 км."
        first = DD.store(rid, _doc(title, abstract, authors=["Иванов И.И."], year="2021"))
        db.update("content_documents", "id", first["document_id"], {"created_at": "2020-01-01T00:00:00Z"})
        for i in range(2100):
            _filler(i)
        # тот же текст и заголовок, иные авторы/год/адрес: раньше — UNIQUE без связи
        again = DD.store(rid, _doc(title, abstract, authors=["Смирнов А.А."], year="2024"))
        self.assertNotEqual(again["deduplication_status"], "UNIQUE",
                            "материал не опознан: окно дедупликации потеряло его")
        self.assertTrue(again["relation"] or again["cluster_id"],
                        "связь с прежней версией не установлена")

    def test_TXN_01_failed_occurrence_leaves_no_partial_document(self):
        """ИД-35: сбой записи вхождения оставлял документ без вхождения."""
        rid = self.make_research("атомарность записи")
        real = db.insert

        def boom(table, data):
            if table == "content_occurrences":
                raise RuntimeError("сбой записи вхождения")
            return real(table, data)

        db.insert = boom
        try:
            with self.assertRaises(RuntimeError):
                DD.store(rid, _doc("Материал о сбоях записи", "Уникальная аннотация про сбой.",
                                   authors=["Новый А.А."], year="2025"))
        finally:
            db.insert = real
        orphan = db.one("""SELECT d.id FROM content_documents d
                           LEFT JOIN content_occurrences o ON o.document_id=d.id
                           WHERE d.title=? AND o.id IS NULL""", ("Материал о сбоях записи",))
        self.assertIsNone(orphan, "документ остался без вхождения")
        self.assertEqual(db.count("content_documents", "title=?", ("Материал о сбоях записи",)), 0)

    def test_TXN_02_failed_link_leaves_no_claim(self):
        """ИД-35: утверждение и связи записываются одной транзакцией."""
        rid = self.make_research("атомарность утверждения")
        did = self.add_doc(rid, "Материал для утверждения")
        real = db.insert

        def boom(table, data):
            if table == "knowledge_links":
                raise RuntimeError("сбой записи связи")
            return real(table, data)

        db.insert = boom
        try:
            with self.assertRaises(RuntimeError):
                EV.upsert_claim(rid, text="Утверждение о сбое связи", ctype="FACT", section="A02",
                                produced_by="test", doc_ids=[did])
        finally:
            db.insert = real
        self.assertEqual(db.count("knowledge_claims", "research_id=? AND claim_text=?",
                                  (rid, "Утверждение о сбое связи")), 0)

    def test_IDX_01_dedup_queries_use_indexes(self):
        """ИД-37: запросы дедупликации шли полным сканом таблицы."""
        plans = {}
        for name, sql, params in (
            ("doi", "SELECT * FROM content_documents WHERE lower(doi)=?", ("10.1/x",)),
            ("title", "SELECT * FROM content_documents WHERE normalized_title=? LIMIT 50", ("t",)),
            ("chash", "SELECT * FROM content_documents WHERE content_hash=? LIMIT 25", ("h",)),
            ("body", "SELECT * FROM content_documents WHERE body_hash=? LIMIT 50", ("b",)),
            ("evidence", "SELECT * FROM evidence_items WHERE research_id=?", ("r",)),
            ("links", "SELECT * FROM knowledge_links WHERE research_id=?", ("r",)),
        ):
            plans[name] = " | ".join(r.get("detail", "") for r in db.query("EXPLAIN QUERY PLAN " + sql, params))
        for name, plan in plans.items():
            self.assertNotIn("SCAN", plan, f"{name}: полный скан — {plan}")


class ScaleTests(BaseCase):
    def test_PERF_01_store_cost_does_not_grow_with_corpus(self):
        """ИД-36/ИД-37: стоимость сохранения росла линейно (1,7 → 17,3 мс на документ)."""
        rid = self.make_research("масштаб дедупликации")
        times: list[float] = []
        for i in range(1200):
            d = _doc(f"Материал {i} о канале связи и помехах", f"Аннотация {i} про измерения канала.",
                     authors=[f"Автор {i}"], year="2022", url=f"https://scale.example/{i}")
            t0 = time.perf_counter()
            DD.store(rid, d)
            times.append((time.perf_counter() - t0) * 1000)
        head = statistics.median(times[100:200])
        tail = statistics.median(times[-100:])
        self.assertLess(tail, max(3.0, head * 1.5),
                        f"стоимость растёт с корпусом: начало {head:.2f} мс, конец {tail:.2f} мс")
