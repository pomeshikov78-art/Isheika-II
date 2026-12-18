"""Регрессионные испытания этапа 6 дорожной карты аудита (оптимизация).

RM-25 — списочные запросы: выбор последней оценки, счётчики исследований,
вхождения графа (идентичность выдачи подтверждена замерами до/после);
RM-20 (IS-22) — TTL-чистка бюджетов клиентских событий, лимит SSE-подписок.
RM-19 (IS-21) — квота rps: tests/test_audit_stage3.py (QuotaRaceTests).
"""
from __future__ import annotations

import time

from isheika.api import service as S
from isheika.contracts import CoreError, iso_now, new_id
from isheika.storage import db
from isheika.workflow import events

from .base import BaseCase


class ListQueryTests(BaseCase):
    def setUp(self):
        super().setUp()
        self.rid = self.make_research()
        self.d1 = self.add_doc(self.rid, "Документ один", score=0.9, cls="DIRECT")
        self.d2 = self.add_doc(self.rid, "Документ два", score=0.5, cls="BELOW_THRESHOLD")
        self.d3 = self.add_doc(self.rid, "Документ три", score=0.7, cls="ADJACENT")
        # вторая, более новая оценка первого документа
        db.insert("search_results", {
            "id": new_id("rel-"), "document_id": self.d1, "research_id": self.rid,
            "relevance_score": 0.95, "relevance_class": "DIRECT", "decision": "INCLUDE",
            "components": {}, "weights": {}, "reason": "новая оценка", "reason_codes": [],
            "methodology_version": "RELEVANCE_V1 1.0.0", "created_at": "2030-01-01T00:00:00Z"})

    def test_RM25_latest_result_chosen(self):
        out = S.list_documents(self.rid, limit=100)
        items = {d["id"]: d for d in out["items"]}
        self.assertEqual(out["total"], 3)
        self.assertEqual(items[self.d1]["reason"], "новая оценка")
        self.assertEqual(items[self.d2]["reason"], "тестовая оценка")

    def test_RM25_research_counts_single_aggregate(self):
        rows = {r["id"]: r for r in S.list_researches(limit=100)}
        counts = rows[self.rid]["counts"]
        self.assertEqual(counts["documents"], 3)
        self.assertEqual(counts["direct"], 1)

    def test_RM25_graph_occurrences_aggregate(self):
        db.insert("content_occurrences", {
            "id": new_id("occ-"), "document_id": self.d1, "research_id": self.rid,
            "source_code": "SRC-0452", "connector_code": "CON-TEST",
            "url": "https://example.org/second", "canonical_url": "https://example.org/second",
            "accessed_at": iso_now(), "fetch_http_status": 200, "created_at": iso_now()})
        g = S.document_graph(self.rid, limit=300)
        nodes = {n["id"]: n for n in g["nodes"]}
        self.assertEqual(nodes[self.d1]["occurrences"], 2)
        self.assertEqual(nodes[self.d2]["occurrences"], 1)
        self.assertEqual(len(g["nodes"]), 3)


class ClientBudgetTests(BaseCase):
    def tearDown(self):
        from isheika import journal
        journal._CLIENT_BUDGET.clear()
        super().tearDown()

    def test_RM20_expired_peer_budgets_swept(self):
        from isheika import journal
        old = time.time() - 120
        for i in range(1000):
            journal._CLIENT_BUDGET[f"10.9.{i // 250}.{i % 250}"] = [old]
        journal.client_event({"message": "зонд RM-20"}, peer="10.9.9.9")
        self.assertLessEqual(len(journal._CLIENT_BUDGET), 512,
                             "истёкшие бюджеты peer должны вычищаться")

    def test_RM20_rate_limit_still_works(self):
        from isheika import journal
        from isheika.config import SETTINGS
        for _ in range(SETTINGS.journal_client_rate):
            journal.client_event({"message": "зонд"}, peer="10.8.8.8")
        with self.assertRaises(CoreError) as ctx:
            journal.client_event({"message": "зонд"}, peer="10.8.8.8")
        self.assertEqual(ctx.exception.error.code, "E_RATE_LIMIT")


class SseLimitTests(BaseCase):
    def tearDown(self):
        for q in list(events._SUBSCRIBERS):
            events.unsubscribe(q)
        super().tearDown()

    def test_RM20_subscriber_limit_and_recovery(self):
        qs = [events.subscribe() for _ in range(events.MAX_SSE_SUBSCRIBERS)]
        try:
            with self.assertRaises(CoreError) as ctx:
                events.subscribe()
            self.assertEqual(ctx.exception.error.code, "E_RATE_LIMIT")
            events.unsubscribe(qs[0])
            q = events.subscribe()          # место освободилось — подписка возможна
            events.unsubscribe(q)
        finally:
            for q in qs[1:]:
                events.unsubscribe(q)
