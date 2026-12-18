"""Серверное хранилище секретов (ТЗ-01 §8, ТЗ-02 §7; RM-22, IS-24).

Ключи хранятся только на сервере в зашифрованном виде, маскируются в логах,
никогда не попадают в HTML/JS/отчёты.

Форматы шифртекста:
* v1 (без префикса) — потоковый шифр на HMAC-SHA256 (keystream) + HMAC-
  аутентификация; мастер-ключ из файла с правами 0600. Действует во всех
  профилях, обратная совместимость сохраняется.
* v2 (префикс «v2:») — AES-256-GCM через необязательную зависимость
  cryptography; включается в профиле PROD при её наличии. Перед первой
  записью v2 создаётся pre-migration копия мастер-ключа и реестра шифртекстов.

RM-22: отказ расшифровки видим (warn в журнале с ref, без значения);
ключ из ISHEIKA_MASTER_KEY выводится PBKDF2 (старый sha256-формат читается);
генерация нового мастер-ключа при существующих шифртекстах предупреждает.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets as pysecrets

from ..config import SETTINGS
from . import db

KDF_ITERATIONS = 120_000
_ENV_SALT = b"isheika-master-key-v2"
_V2_WARNED = False


def _journal_warn(action: str, message: str, detail: dict | None = None) -> None:
    try:
        from .. import journal
        journal.record("warn", "system", action, message=message, source="server",
                       outcome="fail", detail=detail or {})
    except Exception:
        pass


def _env_key_v2(env: str) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", env.encode("utf-8"), _ENV_SALT, KDF_ITERATIONS)


def _legacy_env_key() -> bytes | None:
    env = os.environ.get("ISHEIKA_MASTER_KEY")
    return hashlib.sha256(env.encode("utf-8")).digest() if env else None


def _master_key() -> bytes:
    path = SETTINGS.secrets_path + ".master"
    env = os.environ.get("ISHEIKA_MASTER_KEY")
    if env:
        return _env_key_v2(env)
    if os.path.exists(path):
        with open(path, "rb") as f:
            return f.read()
    SETTINGS.ensure_dirs()
    # RM-22: новый мастер-ключ при существующих шифртекстах означает, что
    # старые секреты не расшифруются — это должно быть видно в журнале.
    try:
        row = db.one("SELECT COUNT(*) AS n FROM core_secrets")
        if row and row["n"]:
            _journal_warn("secret.master_regenerated",
                          f"Создан новый мастер-ключ при существующих шифртекстах ({row['n']}); "
                          "ранее сохранённые секреты не расшифруются этим ключом",
                          {"existing_ciphertexts": row["n"]})
    except Exception:
        pass
    key = pysecrets.token_bytes(32)
    with open(path, "wb") as f:
        f.write(key)
    os.chmod(path, 0o600)
    return key


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        out += hmac.new(key, nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest()
        counter += 1
    return bytes(out[:length])


def _encrypt_v1(plaintext: str, key: bytes) -> str:
    nonce = pysecrets.token_bytes(16)
    data = plaintext.encode("utf-8")
    ks = _keystream(key, nonce, len(data))
    ct = bytes(a ^ b for a, b in zip(data, ks))
    tag = hmac.new(key, nonce + ct, hashlib.sha256).digest()[:16]
    return base64.urlsafe_b64encode(nonce + ct + tag).decode()


def _decrypt_v1(raw: bytes, key: bytes) -> str:
    if len(raw) < 32:
        raise ValueError("Нарушена целостность секрета")
    nonce, ct, tag = raw[:16], raw[16:-16], raw[-16:]
    expect = hmac.new(key, nonce + ct, hashlib.sha256).digest()[:16]
    if not hmac.compare_digest(tag, expect):
        raise ValueError("Нарушена целостность секрета")
    ks = _keystream(key, nonce, len(ct))
    return bytes(a ^ b for a, b in zip(ct, ks)).decode("utf-8")


def _pre_v2_copy() -> None:
    """Обязательная копия перед первой записью формата v2 (RM-22)."""
    master = SETTINGS.secrets_path + ".master"
    copy = SETTINGS.secrets_path + ".pre-v2"
    if os.path.exists(copy):
        return
    SETTINGS.ensure_dirs()
    try:
        if os.path.exists(master):
            with open(master, "rb") as f:
                key = f.read()
            with open(copy + ".master", "wb") as f:
                f.write(key)
            os.chmod(copy + ".master", 0o600)
        rows = db.query("SELECT ref, kind, owner, ciphertext, hint, created_at, updated_at FROM core_secrets")
        with open(copy, "w", encoding="utf-8") as f:
            json.dump(rows, f, ensure_ascii=False)
        os.chmod(copy, 0o600)   # реестр шифртекстов — тоже чувствительные данные
    except Exception as exc:
        _journal_warn("secret.pre_v2_copy_failed", f"Pre-migration копия не создана: {exc}")


def _aesgcm():
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    return AESGCM


def encrypt(plaintext: str) -> str:
    global _V2_WARNED
    key = _master_key()
    if SETTINGS.profile == "PROD":
        try:
            AESGCM = _aesgcm()
        except ImportError:
            if not _V2_WARNED:
                _V2_WARNED = True
                _journal_warn("secret.aesgcm_unavailable",
                              "PROD: cryptography не установлен — шифрование v1 (HMAC-поток). "
                              "Установите requirements-optional.txt для AES-GCM")
            return _encrypt_v1(plaintext, key)
        _pre_v2_copy()
        nonce = pysecrets.token_bytes(12)
        ct = AESGCM(key).encrypt(nonce, plaintext.encode("utf-8"), None)
        return "v2:" + base64.urlsafe_b64encode(nonce + ct).decode()
    return _encrypt_v1(plaintext, key)


def decrypt(blob: str) -> str:
    key = _master_key()
    if blob.startswith("v2:"):
        AESGCM = _aesgcm()
        raw = base64.urlsafe_b64decode(blob[3:].encode())
        nonce, ct = raw[:12], raw[12:]
        return AESGCM(key).decrypt(nonce, ct, None).decode("utf-8")
    raw = base64.urlsafe_b64decode(blob.encode())
    try:
        return _decrypt_v1(raw, key)
    except ValueError:
        # RM-22: обратная совместимость — ключ из env раньше выводился sha256.
        legacy = _legacy_env_key()
        if legacy and legacy != key:
            return _decrypt_v1(raw, legacy)
        raise


# Маскируются пары «ключ=значение», заголовки Authorization и схемы Bearer/Basic:
# значение после префикса схемы тоже является секретом.
MASK_RE = re.compile(r"(?i)\b(api[_-]?key|apikey|token|secret|authorization|password|bearer)\b"
                     r"(\s*[:=]\s*|\s+)((?:bearer|basic)\s+)?[^\s,;\"\']+")


def mask(text: str) -> str:
    """Маскирование секретов в любых журналах и сообщениях об ошибках."""
    if not text:
        return text
    text = MASK_RE.sub(lambda m: m.group(1) + "=***", text)
    text = re.sub(r"\b(sk|pk|ghp|xoxb|AIza)[A-Za-z0-9_\-]{12,}\b", lambda m: m.group(1) + "***", text)
    return text


class SecretStore:
    @staticmethod
    def put(ref: str, kind: str, owner: str, value: str) -> None:
        from ..contracts import iso_now
        db.upsert("core_secrets", {
            "ref": ref, "kind": kind, "owner": owner,
            "ciphertext": encrypt(value), "hint": value[-4:] if len(value) > 8 else "****",
            "created_at": iso_now(), "updated_at": iso_now(),
        }, key="ref")

    @staticmethod
    def get(ref: str) -> str | None:
        row = db.one("SELECT ciphertext FROM core_secrets WHERE ref=?", (ref,))
        if not row:
            return None
        try:
            return decrypt(row["ciphertext"])
        except Exception as exc:
            # RM-22 (IS-24): отказ расшифровки видим — warn с ref, без значения.
            _journal_warn("secret.decrypt_failed",
                          f"Секрет {ref} не расшифрован: {type(exc).__name__}",
                          {"ref": ref, "reason": type(exc).__name__})
            return None

    @staticmethod
    def delete(ref: str) -> None:
        db.execute("DELETE FROM core_secrets WHERE ref=?", (ref,))

    @staticmethod
    def list_public() -> list[dict]:
        """Только факт наличия ключа и последние 4 символа — не сам ключ."""
        return db.query("SELECT ref, kind, owner, hint, created_at, updated_at FROM core_secrets ORDER BY ref")

    @staticmethod
    def has(ref: str) -> bool:
        return db.one("SELECT 1 AS x FROM core_secrets WHERE ref=?", (ref,)) is not None
