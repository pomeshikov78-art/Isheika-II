"""Регрессионные испытания этапа 8: SSE без сессионного токена в URL (RM-21).

Поток событий читается fetch-стримингом с заголовком Authorization;
?token сохранён для обратной совместимости со старыми EventSource-клиентами.
"""
from __future__ import annotations

import os

from isheika.api import dispatch as D
from isheika.api import service as S
from isheika.contracts import CoreError
from isheika.workflow import events

from .base import BaseCase


class SseAuthTests(BaseCase):
    def setUp(self):
        super().setUp()
        self.tok = S.login("admin", "dev:admin")["token"]

    def _prepare(self, headers=None, qs=None):
        req = D.Request("GET", "/api/v1/events/stream", qs or {}, headers or {},
                        peer="127.0.0.1", request_id="req-sse-test")
        q = D.prepare_sse(req)
        self.addCleanup(events.unsubscribe, q)
        return q

    def test_RM21_sse_authorization_header(self):
        q = self._prepare(headers={"Authorization": "Bearer " + self.tok})
        self.assertIsNotNone(q)

    def test_RM21_sse_query_token_compat(self):
        q = self._prepare(qs={"token": self.tok})
        self.assertIsNotNone(q)

    def test_RM21_sse_anonymous_rejected(self):
        with self.assertRaises(CoreError) as cm:
            self._prepare()
        self.assertEqual(cm.exception.error.code, "E_AUTH")

    def test_RM21_sse_bad_token_rejected(self):
        with self.assertRaises(CoreError) as cm:
            self._prepare(headers={"Authorization": "Bearer wrong-token"})
        self.assertEqual(cm.exception.error.code, "E_AUTH")

    def test_RM21_ui_no_eventsource_token_url(self):
        root = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "isheika", "web")
        with open(os.path.join(root, "app.js"), encoding="utf-8") as f:
            app = f.read()
        self.assertNotIn("new EventSource", app)
        self.assertNotIn("events/stream?token", app)
        i = app.index("function connectSSE")
        block = app[i:i + 2600]
        self.assertIn("Authorization", block)
        self.assertIn("getReader", block)
