"""Регрессионные испытания этапа 7 дорожной карты аудита (контроль).

RM-21 (IS-23) — заголовки безопасности во всех ответах и одноразовые
короткоживущие токены скачивания вместо сессионного токена в URL файлов.
RM-22 (IS-24) — видимый отказ расшифровки, PBKDF2 для env-ключа с обратной
совместимостью, предупреждение о новом мастер-ключе, AES-GCM в PROD.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request

from isheika.api import dispatch as D
from isheika.api import downloads as DL
from isheika.api import server as SV
from isheika.api import service as S
from isheika.config import SETTINGS
from isheika.contracts import CoreError, iso_now
from isheika.storage import db, secrets as SEC

from .base import BaseCase


class DownloadTokenTests(BaseCase):
    def setUp(self):
        super().setUp()
        self.tok = S.login("admin", "dev:admin")["token"]
        self.rid = self.make_research()
        self.repid = S.generate_report(self.rid, ["html"])["report_id"]

    def _get(self, path, *, token=None, dl=None):
        parsed = urllib.parse.urlparse(path)
        qs = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
        if dl:
            qs["dl"] = dl
        headers = {}
        if token:
            headers["Authorization"] = "Bearer " + token
        req = D.Request("GET", urllib.parse.urlparse(path).path, qs, headers,
                        peer="127.0.0.1", request_id="req-dl-test")
        return D.dispatch_api(req, SV.ROUTES)

    def test_RM21_one_time_token_downloads_without_session(self):
        t = DL.issue("report", self.repid, "html")["token"]
        resp = self._get(f"/api/v1/reports/{self.repid}/file?fmt=html", dl=t)
        self.assertEqual(resp.status, 200)
        self.assertIn(b"<html", resp.payload.lower()[:2000])
        # повторное использование того же токена — отказ
        resp = self._get(f"/api/v1/reports/{self.repid}/file?fmt=html", dl=t)
        self.assertEqual(resp.status, 401)
        self.assertEqual(resp.error_code, "E_AUTH")

    def test_RM21_token_bound_to_object_and_format(self):
        t = DL.issue("report", self.repid, "html")["token"]
        resp = self._get(f"/api/v1/reports/{self.repid}/file?fmt=csv", dl=t)
        self.assertEqual(resp.status, 403)
        self.assertEqual(resp.error_code, "E_FORBIDDEN")
        other = S.generate_report(self.rid, ["html"])["report_id"]
        t2 = DL.issue("report", self.repid, "html")["token"]
        resp = self._get(f"/api/v1/reports/{other}/file?fmt=html", dl=t2)
        self.assertEqual(resp.status, 403)
        self.assertEqual(resp.error_code, "E_FORBIDDEN")

    def test_RM21_expired_token_rejected(self):
        t = DL.issue("report", self.repid, "html")["token"]
        DL._TOKENS[t]["created"] -= DL.TTL_S + 10
        resp = self._get(f"/api/v1/reports/{self.repid}/file?fmt=html", dl=t)
        self.assertEqual(resp.status, 401)
        self.assertEqual(resp.error_code, "E_AUTH")

    def test_RM21_session_access_still_works(self):
        resp = self._get(f"/api/v1/reports/{self.repid}/file?fmt=html", token=self.tok)
        self.assertEqual(resp.status, 200)

    def test_RM21_anonymous_rejected(self):
        resp = self._get(f"/api/v1/reports/{self.repid}/file?fmt=html")
        self.assertEqual(resp.status, 401)
        self.assertEqual(resp.error_code, "E_AUTH")

    def test_RM21_issue_route_validates_kind_and_rights(self):
        headers = {"Authorization": "Bearer " + self.tok}
        req = D.Request("POST", "/api/v1/downloads", {}, headers, {"kind": "evil"},
                        peer="127.0.0.1", request_id="req-dl-test")
        resp = D.dispatch_api(req, SV.ROUTES)
        self.assertEqual(resp.status, 422)
        # наблюдатель не имеет logs.read — выдача токена журнала запрещена
        obs = S.login("observer", "dev:observer")["token"]
        req = D.Request("POST", "/api/v1/downloads", {}, {"Authorization": "Bearer " + obs},
                        {"kind": "boot-log", "fmt": "txt"}, peer="127.0.0.1", request_id="req-dl-test")
        resp = D.dispatch_api(req, SV.ROUTES)
        self.assertEqual(resp.status, 403)
        # но отчёт наблюдателю доступен (research.read)
        req = D.Request("POST", "/api/v1/downloads", {}, {"Authorization": "Bearer " + obs},
                        {"kind": "report", "ref": self.repid, "fmt": "html"},
                        peer="127.0.0.1", request_id="req-dl-test")
        resp = D.dispatch_api(req, SV.ROUTES)
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.json_body["kind"], "report")

    def test_RM21_journal_export_via_download_token(self):
        t = DL.issue("journal", "", "csv")["token"]
        req = D.Request("GET", "/api/v1/journal/export", {"fmt": "csv", "dl": t}, {},
                        peer="127.0.0.1", request_id="req-dl-test")
        resp = D.dispatch_api(req, SV.ROUTES)
        self.assertEqual(resp.status, 200)
        self.assertIn("text/csv", resp.ctype)

    def test_RM21_tokens_not_logged(self):
        old_level = SETTINGS.journal_level
        SETTINGS.journal_level = "debug"      # журнал ведёт и debug-записи GET 200
        self.addCleanup(setattr, SETTINGS, "journal_level", old_level)
        t = DL.issue("journal", "", "txt")["token"]
        req = D.Request("GET", "/api/v1/journal/export", {"fmt": "txt", "dl": t}, {},
                        peer="127.0.0.1", request_id="req-dl-test")
        D.dispatch_api(req, SV.ROUTES)
        D.journal_request("GET", "/api/v1/journal/export", {"fmt": "txt", "dl": t, "token": "sess-secret"},
                          {"login": "admin", "role": "admin"}, 200, None, 1.0)
        row = db.one("SELECT detail FROM ops_journal WHERE kind='api' ORDER BY rowid DESC LIMIT 1")
        detail = row["detail"] if isinstance(row["detail"], str) else json.dumps(row["detail"])
        self.assertNotIn(t, detail)
        self.assertNotIn("sess-secret", detail)


class SecurityHeadersTests(BaseCase):
    def setUp(self):
        super().setUp()
        self.httpd = SV.ThreadingHTTPServer(("127.0.0.1", 0), SV.Handler)
        self.port = self.httpd.server_address[1]
        self.th = threading.Thread(target=self.httpd.serve_forever,
                                   kwargs={"poll_interval": 0.05}, daemon=True)
        self.th.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        super().tearDown()

    def _headers(self, path):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=30) as r:
                return r.status, dict(r.headers)
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers)

    def _assert_security(self, headers):
        csp = headers.get("Content-Security-Policy", "")
        self.assertIn("default-src 'self'", csp)
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(headers.get("Referrer-Policy"), "no-referrer")
        self.assertEqual(headers.get("X-Frame-Options"), "DENY")

    def test_RM21_headers_on_static_api_and_errors(self):
        for path in ("/", "/api/v1/system", "/api/v1/no-such-route"):
            status, headers = self._headers(path)
            self._assert_security(headers)
        self.assertEqual(self._headers("/api/v1/no-such-route")[0], 404)

    def test_RM21_no_inline_script_and_no_session_token_in_file_urls(self):
        root = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "isheika", "web")
        with open(os.path.join(root, "index.html"), encoding="utf-8") as f:
            index = f.read()
        self.assertNotIn("<script>", index)          # inline-скрипт вынесен в boot.js
        self.assertIn('src="boot.js"', index)
        with open(os.path.join(root, "app.js"), encoding="utf-8") as f:
            app = f.read()
        i = app.index("const fileURL")
        block = app[i:i + 700]
        self.assertNotIn("S.token", block)           # сессионный токен не встраивается в URL
        self.assertIn("need_dl", block)


class SecretsTests(BaseCase):
    def test_RM22_decrypt_failure_is_visible(self):
        ref = "sec-test-fail"
        SEC.SecretStore.put(ref, "api_key", "admin", "super-secret-value-123")
        self.addCleanup(SEC.SecretStore.delete, ref)
        db.execute("UPDATE core_secrets SET ciphertext=? WHERE ref=?", ("broken-blob", ref))
        self.assertIsNone(SEC.SecretStore.get(ref))
        row = db.one("SELECT level, message, detail FROM ops_journal "
                     "WHERE action='secret.decrypt_failed' ORDER BY rowid DESC LIMIT 1")
        self.assertIsNotNone(row)
        self.assertEqual(row["level"], "warn")
        self.assertIn(ref, row["message"])
        self.assertNotIn("super-secret-value-123", row["message"])
        detail = row["detail"] if isinstance(row["detail"], str) else json.dumps(row["detail"])
        self.assertNotIn("super-secret-value-123", detail)

    def test_RM22_env_key_pbkdf2_with_legacy_compat(self):
        old = os.environ.get("ISHEIKA_MASTER_KEY")
        os.environ["ISHEIKA_MASTER_KEY"] = "test-env-master-key"
        try:
            blob = SEC.encrypt("значение секрета")
            self.assertEqual(SEC.decrypt(blob), "значение секрета")
            self.assertEqual(SEC._master_key(), SEC._env_key_v2("test-env-master-key"))
            # старый формат: ключ выводился sha256(env) — должен читаться
            legacy_key = hashlib.sha256(b"test-env-master-key").digest()
            legacy_blob = SEC._encrypt_v1("старый секрет", legacy_key)
            self.assertEqual(SEC.decrypt(legacy_blob), "старый секрет")
        finally:
            if old is None:
                os.environ.pop("ISHEIKA_MASTER_KEY", None)
            else:
                os.environ["ISHEIKA_MASTER_KEY"] = old

    def test_RM22_new_master_key_warns_on_existing_ciphertexts(self):
        ref = "sec-test-regen"
        db.insert("core_secrets", {"ref": ref, "kind": "api_key", "owner": "admin",
                                   "ciphertext": "whatever", "hint": "****",
                                   "created_at": iso_now(), "updated_at": iso_now()})
        self.addCleanup(SEC.SecretStore.delete, ref)
        tmp = tempfile.mkdtemp(prefix="isheika-sec-")
        old_path, old_env = SETTINGS.secrets_path, os.environ.pop("ISHEIKA_MASTER_KEY", None)
        SETTINGS.secrets_path = os.path.join(tmp, "secrets.enc")
        try:
            key = SEC._master_key()
            self.assertEqual(len(key), 32)
            self.assertTrue(os.path.exists(SETTINGS.secrets_path + ".master"))
            row = db.one("SELECT level, message FROM ops_journal "
                         "WHERE action='secret.master_regenerated' ORDER BY rowid DESC LIMIT 1")
            self.assertIsNotNone(row)
            self.assertEqual(row["level"], "warn")
        finally:
            SETTINGS.secrets_path = old_path
            if old_env is not None:
                os.environ["ISHEIKA_MASTER_KEY"] = old_env

    def test_RM22_prod_aesgcm_format_and_pre_migration_copy(self):
        try:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: F401
        except ImportError:
            self.skipTest("cryptography не установлен — AES-GCM-бэкенд PROD недоступен")
        tmp = tempfile.mkdtemp(prefix="isheika-sec-v2-")
        old_path, old_profile = SETTINGS.secrets_path, SETTINGS.profile
        SETTINGS.secrets_path = os.path.join(tmp, "secrets.enc")
        try:
            v1_blob = SEC.encrypt("секрет до миграции")     # v1: профиль ещё DEV
            SETTINGS.profile = "PROD"
            SEC._V2_WARNED = False
            db.insert("core_secrets", {"ref": "sec-v2-test", "kind": "api_key", "owner": "admin",
                                       "ciphertext": v1_blob, "hint": "****",
                                       "created_at": iso_now(), "updated_at": iso_now()})
            self.addCleanup(SEC.SecretStore.delete, "sec-v2-test")
            v2_blob = SEC.encrypt("секрет после миграции")
            self.assertTrue(v2_blob.startswith("v2:"))
            self.assertEqual(SEC.decrypt(v2_blob), "секрет после миграции")
            self.assertEqual(SEC.decrypt(v1_blob), "секрет до миграции")   # обратная совместимость
            self.assertTrue(os.path.exists(SETTINGS.secrets_path + ".pre-v2"))
            self.assertTrue(os.path.exists(SETTINGS.secrets_path + ".pre-v2.master"))
            with open(SETTINGS.secrets_path + ".pre-v2", encoding="utf-8") as f:
                copy = json.load(f)
            self.assertTrue(any(r["ref"] == "sec-v2-test" for r in copy))
        finally:
            SETTINGS.secrets_path, SETTINGS.profile = old_path, old_profile

    def test_RM22_masking_still_works(self):
        self.assertEqual(SEC.mask("api_key=abcdef123456789"), "api_key=***")
        self.assertNotIn("abcdef123456789", SEC.mask("Authorization: Bearer abcdef123456789"))
