"""Регрессионные испытания этапа 4 дорожной карты аудита (рефакторинг).

RM-10 (IS-11/12, долгосрочная часть IS-01): PBKDF2 с солью, троттлинг входа,
отзыв токена при выходе, персистентные сессии, доверенный заголовок proxy.
Контракт транспортов RM-08 — в tests/test_dispatch_contract.py.
"""
from __future__ import annotations

import hashlib
import time

from isheika.api import auth as A
from isheika.api import service as S
from isheika.config import SETTINGS
from isheika.contracts import CoreError
from isheika.storage import db

from .base import BaseCase


class PasswordTests(BaseCase):
    def test_RM10_pbkdf2_roundtrip_and_salt(self):
        h1 = A.hash_password("секрет-123")
        h2 = A.hash_password("секрет-123")
        self.assertTrue(h1.startswith("pbkdf2_sha256$"))
        self.assertNotEqual(h1, h2, "соль должна быть случайной")
        A.verify_password("секрет-123", h1)
        A.verify_password("секрет-123", h2)
        with self.assertRaises(CoreError) as ctx:
            A.verify_password("неверный", h1)
        self.assertEqual(ctx.exception.error.code, "E_AUTH")

    def test_RM10_legacy_sha256_only_in_dev(self):
        legacy = hashlib.sha256(b"old-pass").hexdigest()
        old = SETTINGS.profile
        try:
            SETTINGS.profile = "DEV"
            A.verify_password("old-pass", legacy)
            for prof in ("PILOT", "PROD"):
                SETTINGS.profile = prof
                with self.assertRaises(CoreError) as ctx:
                    A.verify_password("old-pass", legacy)
                self.assertEqual(ctx.exception.error.code, "E_POLICY")
        finally:
            SETTINGS.profile = old

    def test_RM10_pbkdf2_accepted_in_prod(self):
        old = SETTINGS.profile
        row = db.one("SELECT id, password_hash FROM core_users WHERE login='admin'")
        try:
            db.update("core_users", "id", row["id"], {"password_hash": A.hash_password("corp-pass")})
            SETTINGS.profile = "PROD"
            out = S.login("admin", "corp-pass")
            self.assertTrue(out["token"])
        finally:
            SETTINGS.profile = old
            db.update("core_users", "id", row["id"], {"password_hash": row["password_hash"]})


class ThrottleTests(BaseCase):
    def tearDown(self):
        A._FAILURES.clear()
        super().tearDown()

    def test_RM10_ten_failures_then_429(self):
        for _ in range(10):
            with self.assertRaises(CoreError) as ctx:
                S.login("admin", "wrong", peer="10.0.0.9")
            self.assertEqual(ctx.exception.error.code, "E_AUTH")
        with self.assertRaises(CoreError) as ctx:
            S.login("admin", "wrong", peer="10.0.0.9")
        self.assertEqual(ctx.exception.error.code, "E_RATE_LIMIT")
        # троттлинг действует и на верный пароль с того же peer
        with self.assertRaises(CoreError) as ctx:
            S.login("admin", "dev:admin", peer="10.0.0.9")
        self.assertEqual(ctx.exception.error.code, "E_RATE_LIMIT")
        # другой peer не затронут
        out = S.login("admin", "dev:admin", peer="10.0.0.10")
        self.assertTrue(out["token"])

    def test_RM10_success_resets_counter(self):
        for _ in range(5):
            with self.assertRaises(CoreError):
                S.login("admin", "wrong", peer="10.0.0.11")
        S.login("admin", "dev:admin", peer="10.0.0.11")
        for _ in range(5):
            with self.assertRaises(CoreError) as ctx:
                S.login("admin", "wrong", peer="10.0.0.11")
            self.assertEqual(ctx.exception.error.code, "E_AUTH")


class SessionTests(BaseCase):
    def test_RM10_logout_revokes_token(self):
        tok = S.login("admin", "dev:admin")["token"]
        self.assertEqual(S.session(tok)["login"], "admin")
        out = S.logout(tok)
        self.assertTrue(out["ok"])
        with self.assertRaises(CoreError) as ctx:
            S.session(tok)
        self.assertEqual(ctx.exception.error.code, "E_AUTH")
        with self.assertRaises(CoreError):
            S.logout(tok)

    def test_RM10_sessions_survive_restart(self):
        """Персистентность в БД: очистка памяти (перезапуск) не рвёт сессию."""
        tok = S.login("admin", "dev:admin")["token"]
        A._MEM.clear()
        s = S.session(tok)
        self.assertEqual(s["login"], "admin")
        self.assertEqual(s["role"], "admin")
        A._MEM.clear()
        S.logout(tok)
        A._MEM.clear()
        with self.assertRaises(CoreError):
            S.session(tok)

    def test_RM10_expired_session_pruned(self):
        tok = S.login("admin", "dev:admin")["token"]
        th = A._token_hash(tok)
        db.execute("UPDATE auth_sessions SET created=created-?, expires=expires-? WHERE token_hash=?",
                   (13 * 3600, 13 * 3600, th))
        A._MEM.clear()
        with self.assertRaises(CoreError) as ctx:
            S.session(tok)
        self.assertEqual(ctx.exception.error.code, "E_AUTH")
        A.prune_sessions()
        self.assertIsNone(db.one("SELECT * FROM auth_sessions WHERE token_hash=?", (th,)))

    def test_RM10_raw_token_not_stored(self):
        tok = S.login("admin", "dev:admin")["token"]
        rows = db.query("SELECT * FROM auth_sessions")
        self.assertTrue(rows)
        for row in rows:
            for v in row.values():
                self.assertNotEqual(v, tok, "сырой токен не должен храниться в БД")
        self.assertIsNotNone(db.one("SELECT * FROM auth_sessions WHERE token_hash=?",
                                    (hashlib.sha256(tok.encode()).hexdigest(),)))


class ProxyProviderTests(BaseCase):
    def setUp(self):
        super().setUp()
        self._old = (SETTINGS.profile, SETTINGS.auth_proxy_header, SETTINGS.auth_proxy_secret)
        SETTINGS.profile = "PILOT"
        SETTINGS.auth_proxy_header = "X-Auth-User"
        SETTINGS.auth_proxy_secret = "proxy-shared-secret-1"

    def tearDown(self):
        SETTINGS.profile, SETTINGS.auth_proxy_header, SETTINGS.auth_proxy_secret = self._old
        A._FAILURES.clear()
        super().tearDown()

    def test_RM10_trusted_header_login(self):
        out = S.login("", "", peer="127.0.0.1",
                      headers={"X-Auth-User": "admin", "X-Auth-Secret": "proxy-shared-secret-1"})
        self.assertEqual(out["user"]["login"], "admin")
        self.assertTrue(out["token"])

    def test_RM10_wrong_secret_refused(self):
        with self.assertRaises(CoreError) as ctx:
            S.login("", "", peer="127.0.0.1",
                    headers={"X-Auth-User": "admin", "X-Auth-Secret": "wrong"})
        self.assertEqual(ctx.exception.error.code, "E_AUTH")

    def test_RM10_unknown_user_refused(self):
        with self.assertRaises(CoreError) as ctx:
            S.login("", "", peer="127.0.0.1",
                    headers={"X-Auth-User": "nobody", "X-Auth-Secret": "proxy-shared-secret-1"})
        self.assertEqual(ctx.exception.error.code, "E_AUTH")

    def test_RM10_prod_without_provider_explicit_policy(self):
        SETTINGS.auth_proxy_header = ""
        SETTINGS.auth_proxy_secret = ""
        with self.assertRaises(CoreError) as ctx:
            S.login("admin", "", peer="127.0.0.1")
        self.assertEqual(ctx.exception.error.code, "E_POLICY")
        self.assertIn("reverse-proxy", ctx.exception.error.message)

    def test_RM10_proxy_secret_not_in_public_settings(self):
        pub = SETTINGS.public_dict()
        self.assertNotIn("auth_proxy_secret", pub)
        self.assertTrue(pub["auth_proxy_configured"])


class DemoSeedTests(BaseCase):
    def test_RM09_seed_creates_demo_db_once(self):
        import os
        import tempfile
        from isheika.storage import seed
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "isheika.db")
            self.assertTrue(seed.ensure_demo_db(path))
            actual = seed.counters(path)
            for table, expected in seed.DEMO_COUNTERS.items():
                self.assertEqual(actual[table], expected, table)
            # существующая БД не перезаписывается
            with open(path, "ab") as f:
                f.write(b"")
            mtime = os.path.getmtime(path)
            self.assertFalse(seed.ensure_demo_db(path))
            self.assertEqual(os.path.getmtime(path), mtime)

    def test_RM09_no_runtime_files_tracked(self):
        import os
        import shutil
        import subprocess
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if not os.path.isdir(os.path.join(root, ".git")) or not shutil.which("git"):
            self.skipTest("проверка выполняется в git-клоне")
        out = subprocess.run(["git", "ls-files", "var/"], cwd=root,
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(out.stdout.strip(), "", "runtime-файлы var/ не должны быть в git")


class DemoMigrationTests(BaseCase):
    def test_RM09_migrations_apply_to_demo_artifact(self):
        """Свежий клон: миграции 0004–0013 применяются к демо-эталону без ошибок.

        Регрессия падения foreign_key_check на исторических нарушениях
        legacy-таблиц v10, не связанных с пересозданной evidence_items.
        """
        import os
        import shutil
        import sqlite3
        import tempfile
        from isheika.storage import migrate, seed
        if not os.path.isfile(seed.DEMO_ARTIFACT):
            self.skipTest("эталон демо-состояния отсутствует")
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "demo.db")
            shutil.copy2(seed.DEMO_ARTIFACT, path)
            conn = sqlite3.connect(path, timeout=30, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            try:
                migrate.apply_all(conn)
                sql = conn.execute("SELECT sql FROM sqlite_master WHERE name='evidence_items'").fetchone()[0]
                self.assertIn("CHECK (status IN", sql)
                n = conn.execute("SELECT COUNT(*) FROM evidence_items").fetchone()[0]
                self.assertEqual(n, seed.DEMO_COUNTERS["evidence_items"])
                bad = conn.execute("PRAGMA foreign_key_check(evidence_items)").fetchall()
                self.assertEqual(bad, [])
            finally:
                conn.close()
