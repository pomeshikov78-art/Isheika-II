"""Контракт «один запрос — два транспорта» (RM-08, IS-09).

Эталон — stdlib-транспорт (живой HTTP-сервер в процессе испытания).
Второй транспорт — общий конвейер dispatch.dispatch_api(), который вызывает
FastAPI-адаптер: совпадение кода/тела/заголовков/журнальных записей с эталоном
доказывает эквивалентность транспортов без установленной FastAPI.
При установленной FastAPI добавляется прогон через TestClient (отдельная job CI).
"""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.parse
import urllib.request

from isheika.api import dispatch as D
from isheika.api import server as SV
from isheika.api import service as S
from isheika.storage import db

from .base import BaseCase

try:
    import fastapi  # noqa: F401
    HAVE_FASTAPI = True
except ImportError:
    HAVE_FASTAPI = False

UA = "contract-test"


def _norm(obj):
    """request_id уникален на запрос — исключаем из сравнения."""
    if isinstance(obj, dict):
        return {k: _norm(v) for k, v in obj.items() if k != "request_id"}
    if isinstance(obj, list):
        return [_norm(x) for x in obj]
    return obj


class DispatchContractTests(BaseCase):
    def setUp(self):
        super().setUp()
        from isheika.config import SETTINGS
        self._old_level = SETTINGS.journal_level
        SETTINGS.journal_level = "debug"   # контракт сверяет и debug-записи GET 200
        self.httpd = SV.ThreadingHTTPServer(("127.0.0.1", 0), SV.Handler)
        self.port = self.httpd.server_address[1]
        self.th = threading.Thread(target=self.httpd.serve_forever,
                                   kwargs={"poll_interval": 0.05}, daemon=True)
        self.th.start()
        self.tok = S.login("admin", "dev:admin")["token"]
        self.rid = self.make_research()
        self.cid = self.add_claim(self.rid)
        self.did = self.add_doc(self.rid, "Контрактный документ")
        S.add_evidence(self.rid, {"claim_id": self.cid, "url": "https://example.org/x"})
        self.repid = S.generate_report(self.rid, ["html"])["report_id"]

    def tearDown(self):
        from isheika.config import SETTINGS
        SETTINGS.journal_level = self._old_level
        self.httpd.shutdown()
        self.httpd.server_close()
        super().tearDown()

    # ---------------------------------------------------------- helpers
    def _http(self, method, path, body, headers):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method)
        for k, v in headers.items():
            req.add_header(k, v)
        if data:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, r.read(), dict(r.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read(), dict(e.headers)

    def _core(self, method, path, body, headers):
        parsed = urllib.parse.urlparse(path)
        qs = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
        req = D.Request(method, parsed.path, qs, headers, body,
                        peer="127.0.0.1", request_id="req-contract")
        resp = D.dispatch_api(req, SV.ROUTES)
        return resp, req

    def _journal_tail(self):
        return db.one("SELECT level, action, actor, role, outcome, http_status, error_code, message "
                      "FROM ops_journal WHERE kind='api' ORDER BY rowid DESC LIMIT 1")

    def check(self, name, method, path, *, body=None, token=True, idem=None, mode="full"):
        import time
        from isheika.contracts import new_id
        headers = {"User-Agent": UA, "X-Request-ID": "req-ct-" + new_id("")[:10]}
        if token:
            headers["Authorization"] = "Bearer " + self.tok
        if idem:
            headers["Idempotency-Key"] = idem
        # эталон: живой stdlib-транспорт
        h_status, h_raw, h_hdrs = self._http(method, path, body, headers)
        # журнал пишется после отправки ответа — дожидаемся записи этого запроса
        h_journal = None
        for _ in range(200):
            h_journal = db.one("SELECT level, action, actor, role, outcome, http_status, error_code, message "
                               "FROM ops_journal WHERE kind='api' AND request_id=?",
                               (headers["X-Request-ID"],))
            if h_journal:
                break
            time.sleep(0.02)
        self.assertIsNotNone(h_journal, f"{name}: журнальная запись эталона не найдена")
        mark = db.one("SELECT COALESCE(MAX(rowid), 0) AS m FROM ops_journal")["m"]
        # второй транспорт: общий конвейер (его же вызывает FastAPI-адаптер)
        resp, req = self._core(method, path, body, headers)
        self.assertEqual(resp.status, h_status, f"{name}: статус {resp.status} != {h_status}")
        if resp.payload is not None:
            if mode == "bytes":
                self.assertEqual(resp.payload, h_raw, f"{name}: тело файла различается")
            self.assertEqual(resp.ctype, h_hdrs.get("Content-Type"), f"{name}: Content-Type")
        else:
            h_json = json.loads(h_raw.decode())
            if mode == "full":
                self.assertEqual(_norm(resp.json_body), _norm(h_json), f"{name}: тело различается")
            elif mode == "shape":
                self.assertEqual(sorted(resp.json_body or {}), sorted(h_json or {}),
                                 f"{name}: состав полей различается")
        for hk in ("Content-Disposition",):
            self.assertEqual(resp.headers.get(hk), h_hdrs.get(hk), f"{name}: заголовок {hk}")
        if idem:
            # повтор через конвейер возвращает сохранённый ответ первого транспорта
            self.assertEqual(resp.headers.get("Idempotency-Replayed"), "true",
                             f"{name}: ожидался сохранённый ответ идемпотентности")
        # журнальная запись конвейера совпадает с записью эталона
        D.journal_request(method, req.path, req.qs, req.session, resp.status, resp.error_code,
                          1.0, peer="127.0.0.1", user_agent=UA)
        c_journal = db.one("SELECT level, action, actor, role, outcome, http_status, error_code, message "
                           "FROM ops_journal WHERE rowid>? AND kind='api' ORDER BY rowid LIMIT 1", (mark,))
        self.assertIsNotNone(c_journal, f"{name}: журнальная запись конвейера не найдена")
        for field in ("level", "action", "actor", "role", "outcome", "http_status", "error_code", "message"):
            self.assertEqual(c_journal[field], h_journal[field], f"{name}: журнал.{field}")
        return resp

    # ---------------------------------------------------------- contract
    def test_contract_representative_routes(self):
        rid, cid, repid = self.rid, self.cid, self.repid
        cases = [
            ("login ok", "POST", "/api/v1/auth/login", {"login": "admin", "password": "dev:admin"}, False, None, "shape"),
            ("login bad", "POST", "/api/v1/auth/login", {"login": "admin", "password": "wrong"}, False, None, "full"),
            ("me", "GET", "/api/v1/auth/me", None, True, None, "full"),
            ("me anon", "GET", "/api/v1/auth/me", None, False, None, "full"),
            ("system", "GET", "/api/v1/system", None, False, None, "shape"),
            ("countries", "GET", "/api/v1/countries", None, False, None, "full"),
            ("boot-log", "GET", "/api/v1/boot-log", None, False, None, "shape"),
            ("methodology", "GET", "/api/v1/methodology", None, True, None, "full"),
            ("researches", "GET", "/api/v1/researches?limit=5", None, True, None, "full"),
            ("researches bad limit", "GET", "/api/v1/researches?limit=abc", None, True, None, "full"),
            ("create research", "POST", "/api/v1/researches", {"query": "контрактный запрос", "title": "Контракт"}, True, "ct-r1", "full"),
            ("get research", "GET", f"/api/v1/researches/{rid}", None, True, None, "full"),
            ("get unknown", "GET", "/api/v1/researches/res-none", None, True, None, "full"),
            ("status", "GET", f"/api/v1/researches/{rid}/status", None, True, None, "full"),
            ("claims", "GET", f"/api/v1/claims?research_id={rid}", None, True, None, "full"),
            ("documents", "GET", f"/api/v1/documents?research_id={rid}", None, True, None, "full"),
            ("documents bad score", "GET", f"/api/v1/documents?research_id={rid}&min_score=abc", None, True, None, "full"),
            ("evidence list", "GET", f"/api/v1/evidence?research_id={rid}", None, True, None, "full"),
            ("add evidence", "POST", "/api/v1/evidence", {"research_id": rid, "claim_id": cid, "url": "https://example.org/y"}, True, "ct-e1", "full"),
            ("evidence bad url", "POST", "/api/v1/evidence", {"research_id": rid, "claim_id": cid, "url": "javascript:alert(1)"}, True, None, "full"),
            ("reports list", "GET", f"/api/v1/reports?research_id={rid}", None, True, None, "full"),
            ("create report", "POST", "/api/v1/reports", {"research_id": rid, "formats": ["html"]}, True, "ct-rep1", "full"),
            ("report file", "GET", f"/api/v1/reports/{repid}/file?fmt=html", None, True, None, "bytes"),
            ("report file anon", "GET", f"/api/v1/reports/{repid}/file?fmt=html", None, False, None, "full"),
            ("settings get", "GET", "/api/v1/settings", None, True, None, "full"),
            ("settings bad", "POST", "/api/v1/settings", {"http_timeout": "abc"}, True, None, "full"),
            ("journal critical", "GET", "/api/v1/journal?level=critical", None, True, None, "full"),
            ("journal export", "GET", "/api/v1/journal/export?fmt=json&level=critical", None, True, None, "status"),
            ("logs export", "GET", f"/api/v1/logs/export?research_id={rid}&fmt=json", None, True, None, "status"),
            ("metrics", "GET", "/metrics", None, True, None, "status"),
            ("metrics anon", "GET", "/metrics", None, False, None, "full"),
            ("boot-log export", "GET", "/api/v1/boot-log/export?fmt=json", None, True, None, "status"),
            ("boot-log export anon", "GET", "/api/v1/boot-log/export?fmt=json", None, False, None, "full"),
            ("agents", "GET", "/api/v1/ai/agents", None, True, None, "full"),
            ("providers", "GET", "/api/v1/ai/providers", None, True, None, "full"),
            ("connectors", "GET", "/api/v1/connectors", None, True, None, "full"),
            ("sources", "GET", "/api/v1/sources?limit=5", None, True, None, "full"),
            ("events", "GET", f"/api/v1/events?research_id={rid}", None, True, None, "full"),
            ("journal client", "POST", "/api/v1/journal/client", {"message": "контрактная ошибка UI"}, False, "ct-j1", "full"),
            ("unknown route", "GET", "/api/v1/nope", None, True, None, "full"),
            ("trl-criteria", "GET", "/api/v1/trl-criteria", None, True, None, "full"),
            ("search-tasks", "GET", f"/api/v1/search-tasks?research_id={rid}", None, True, None, "full"),
            ("users", "GET", "/api/v1/users", None, True, None, "full"),
            ("alerts", "GET", "/api/v1/alerts", None, True, None, "full"),
            ("cancel draft", "POST", f"/api/v1/researches/{rid}/cancel", None, True, "ct-c1", "full"),
        ]
        self.assertGreaterEqual(len(cases), 30)
        for name, method, path, body, token, idem, mode in cases:
            with self.subTest(name=name):
                self.check(name, method, path, body=body, token=token, idem=idem, mode=mode)

    def test_adapter_wired_to_common_pipeline(self):
        """Адаптер вызывает тот же конвейер и журнал (статическая проверка wiring)."""
        import io
        import os
        src = io.open(os.path.join(os.path.dirname(SV.__file__), "adapters_fastapi.py"),
                      encoding="utf-8").read()
        self.assertIn("D.dispatch_api(req, ROUTES)", src)
        self.assertIn("D.journal_request(", src)
        self.assertIn("D.prepare_sse(req)", src)
        self.assertIn("ERROR_HTTP = {", io.open(os.path.join(os.path.dirname(SV.__file__), "dispatch.py"),
                                               encoding="utf-8").read())
        # в адаптере не осталось собственной карты ошибок
        self.assertNotIn('"E_AUTH": 401', src)

    @classmethod
    def _fastapi_runtime_available(cls):
        if not HAVE_FASTAPI:
            return False
        try:
            from fastapi.testclient import TestClient  # noqa: F401
            return True
        except Exception:
            return False

    def test_fastapi_transport_if_available(self):
        """При установленной FastAPI — тот же контракт через TestClient."""
        if not self._fastapi_runtime_available():
            self.skipTest("FastAPI/httpx не установлены: runtime-прогон адаптера — отдельная job CI")
        from fastapi.testclient import TestClient
        from isheika.api import adapters_fastapi as AF
        client = TestClient(AF.app)
        r1 = client.get("/api/v1/countries")
        resp, _ = self._core("GET", "/api/v1/countries", None, {"User-Agent": UA})
        self.assertEqual(r1.status_code, resp.status)
        self.assertEqual(_norm(r1.json()), _norm(resp.json_body))

    def test_fastapi_transport_contract_batch(self):
        """Этап 18: представительный пакет маршрутов через реальный FastAPI (TestClient)
        против живого stdlib-транспорта: статус, тело, Content-Type, заголовки
        безопасности, сквозная идемпотентность (один ключ на два транспорта)."""
        if not self._fastapi_runtime_available():
            self.skipTest("FastAPI/httpx не установлены: runtime-прогон адаптера — отдельная job CI")
        from fastapi.testclient import TestClient
        from isheika.api import adapters_fastapi as AF
        from isheika.contracts import new_id
        client = TestClient(AF.app)
        auth = {"Authorization": "Bearer " + self.tok, "User-Agent": UA}
        idem = "idem-batch-" + new_id("")[:12]
        batch = [
            ("countries", "GET", "/api/v1/countries", None, {"User-Agent": UA}),
            ("researches", "GET", "/api/v1/researches?limit=5", None, auth),
            ("research_item", "GET", f"/api/v1/researches/{self.rid}", None, auth),
            ("research_404", "GET", "/api/v1/researches/res-missing-000", None, auth),
            ("anon_401", "GET", "/api/v1/researches", None, {"User-Agent": UA}),
            ("metrics_anon_401", "GET", "/metrics", None, {"User-Agent": UA}),
            ("unknown_404", "GET", "/api/v1/definitely-missing", None, auth),
            ("create_idem", "POST", "/api/v1/researches",
             {"query": "контрактный пакет", "countries": ["RU"]},
             {**auth, "Idempotency-Key": idem}),
            ("create_idem_replay", "POST", "/api/v1/researches",
             {"query": "контрактный пакет", "countries": ["RU"]},
             {**auth, "Idempotency-Key": idem}),
            ("create_invalid", "POST", "/api/v1/researches", {}, auth),
        ]
        for name, method, path, body, headers in batch:
            h_status, h_raw, h_hdrs = self._http(method, path, body, headers)
            r = client.request(method, path, json=body, headers=headers)
            self.assertEqual(r.status_code, h_status, f"{name}: статус {r.status_code} != {h_status}")
            if h_raw:
                self.assertEqual(_norm(r.json()), _norm(json.loads(h_raw)),
                                 f"{name}: тело различается")
            self.assertEqual(r.headers.get("Content-Type"), h_hdrs.get("Content-Type"),
                             f"{name}: Content-Type")
            for h in ("Content-Security-Policy", "X-Content-Type-Options",
                      "X-Frame-Options", "Referrer-Policy"):
                self.assertEqual(r.headers.get(h), h_hdrs.get(h), f"{name}: заголовок {h}")
            self.assertTrue(r.headers.get("X-Request-ID"), f"{name}: нет X-Request-ID")
        # статика: Content-Type из явной карты static_ctype на обоих транспортах
        # (этап 18, расхождение №4: mimetypes даёт text/javascript для .js)
        h_status, h_raw, h_hdrs = self._http("GET", "/app.js", None, {"User-Agent": UA})
        r = client.get("/app.js")
        self.assertEqual(r.status_code, h_status, "static: статус")
        self.assertEqual(r.content, h_raw, "static: тело")
        self.assertEqual(r.headers.get("Content-Type"), h_hdrs.get("Content-Type"),
                         "static: Content-Type .js")
        # сквозная идемпотентность: повтор через FastAPI вернул тот же объект,
        # что создал stdlib (ключ зарезервирован в общей БД, RM-06)
        s1, raw1, _ = self._http("POST", "/api/v1/researches",
                                 {"query": "контрактный пакет", "countries": ["RU"]},
                                 {**auth, "Idempotency-Key": idem})
        r1 = client.request("POST", "/api/v1/researches",
                            json={"query": "контрактный пакет", "countries": ["RU"]},
                            headers={**auth, "Idempotency-Key": idem})
        self.assertEqual(r1.status_code, s1)
        self.assertEqual(_norm(r1.json()), _norm(json.loads(raw1)),
                         "идемпотентный повтор через два транспорта должен совпадать")
