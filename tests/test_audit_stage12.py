"""Регрессионные испытания этапа 12: контрольный проход после дорожной карты.

Находка: при фильтре research_id транспортные комментарии SSE (keep-alive)
отбрасывались — idle-поток ничего не писал, обрыв соединения не обнаруживался,
слот подписки (лимит 32) утекал навсегда. Комментарии проходят фильтр всегда.
Также: гонка одноразовых токенов скачивания и ссылка журнала на экране загрузки.
"""
from __future__ import annotations

import concurrent.futures as cf
import os

from isheika.api import dispatch as D
from isheika.api import downloads as DL
from isheika.contracts import CoreError

from .base import BaseCase


class SseFilterTests(BaseCase):
    def test_RM20_transport_comments_pass_filter(self):
        # транспортные кадры проходят при любом фильтре — иначе обрыв
        # соединения на idle-потоке не обнаруживается и слот утекает
        self.assertTrue(D.sse_chunk_allowed(": keep-alive\n\n", "res-x"))
        self.assertTrue(D.sse_chunk_allowed(": connected\n\n", "res-x"))

    def test_RM20_data_filter_unchanged(self):
        match = 'data: {"research_id": "res-x", "event_type": "job.completed"}\n\n'
        other = 'data: {"research_id": "res-y", "event_type": "job.completed"}\n\n'
        null = 'data: {"research_id": null, "event_type": "system.warning"}\n\n'
        self.assertTrue(D.sse_chunk_allowed(match, "res-x"))
        self.assertFalse(D.sse_chunk_allowed(other, "res-x"))
        self.assertTrue(D.sse_chunk_allowed(null, "res-x"))
        self.assertTrue(D.sse_chunk_allowed(other, None))

    def test_RM20_both_transports_use_shared_filter(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for rel in ("isheika/api/server.py", "isheika/api/adapters_fastapi.py"):
            with open(os.path.join(root, rel), encoding="utf-8") as f:
                src = f.read()
            self.assertIn("sse_chunk_allowed", src)


class DownloadRaceTests(BaseCase):
    def test_RM21_concurrent_consume_single_winner(self):
        t = DL.issue("journal", "", "txt")["token"]
        results: list[str] = []

        def consume(_):
            try:
                DL.consume(t, "journal", "", "txt")
                return "ok"
            except CoreError as e:
                return e.error.code

        with cf.ThreadPoolExecutor(max_workers=8) as ex:
            results = list(ex.map(consume, range(8)))
        self.assertEqual(results.count("ok"), 1)
        self.assertEqual(results.count("E_AUTH"), 7)


class BootLinkTests(BaseCase):
    def test_RM21_boot_screen_server_log_link_uses_download_token(self):
        root = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "isheika", "web")
        with open(os.path.join(root, "index.html"), encoding="utf-8") as f:
            index = f.read()
        self.assertIn("boot-log/export?fmt=txt&amp;need_dl=1", index)
        self.assertNotIn('href="api/v1/boot-log/export?fmt=txt"', index)
