"""Миграции схемы данных (ведомость корректирующих изменений v1.1).

0002_tz_v11 — переход с редакции 1.0 на 1.1:
  * ИД-03: content_documents разделяется на blobs / documents / occurrences / clusters;
  * ИД-06: статус обработки (extraction_status) отделяется от класса релевантности;
  * ИД-07: классы приводятся к DIRECT / ADJACENT / BELOW_THRESHOLD;
  * ИД-02: F допускает NULL, добавляются покрытие и предупреждения;
  * ИД-05/08/09/10/11/12: новые таблицы методик, критериев TRL, уверенности,
    групп независимости, точек прогноза и снимков воспроизводимости.

Исходные таблицы не удаляются: они переименовываются в *_v10 и остаются
доступны для аудита и отката. Данные переносятся без потери происхождения.
"""
from __future__ import annotations

import hashlib
import json
import re
from urllib.parse import urlparse

from ..contracts import iso_now, new_id

CLASS_MAP = {"direct": "DIRECT", "adjacent": "ADJACENT", "contextual": "BELOW_THRESHOLD",
             "excluded": "BELOW_THRESHOLD"}
EXTRACTION_MAP = {
    "discovered": "DISCOVERED", "queued": "DISCOVERED", "fetching": "DISCOVERED",
    "fetched": "FETCHED", "extracting": "FETCHED", "extracted": "EXTRACTED",
    "normalizing": "EXTRACTED", "normalized": "NORMALIZED", "deduplication": "NORMALIZED",
    "unique": "NORMALIZED", "duplicate": "NORMALIZED", "relevance_check": "NORMALIZED",
    "direct": "NORMALIZED", "adjacent": "NORMALIZED", "excluded": "NORMALIZED",
    "failed": "FAILED", "unsupported": "UNSUPPORTED",
}
ORIGIN_BY_CLASS = {"primary_peer_reviewed": "PRIMARY", "primary_report": "PRIMARY",
                   "dataset": "PRIMARY", "official_register": "PRIMARY", "standard": "PRIMARY",
                   "patent": "PRIMARY", "preprint": "PRIMARY",
                   "press_release": "PRIMARY", "media": "REPRINT", "forum": "SUMMARY",
                   "encyclopedia": "SUMMARY", "unknown": "DERIVATIVE"}

RENAMES = ["content_documents", "content_relevance", "analytics_feasibility",
           "analytics_trl", "forecast_runs", "evidence_items"]


def _tables(conn) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _cols(conn, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def is_legacy(conn) -> bool:
    t = _tables(conn)
    return "content_documents" in t and "state" in _cols(conn, "content_documents")


def _canon_url(url: str) -> str:
    try:
        p = urlparse((url or "").strip())
        host = (p.netloc or "").lower().replace("www.", "")
        return f"https://{host}{re.sub(r'/+$', '', p.path or '')}"
    except Exception:
        return url or ""


def _logical_key(row: dict) -> str:
    doi = (row.get("doi") or "").lower().strip()
    if doi:
        return "doi:" + doi
    if row.get("content_hash"):
        return "hash:" + row["content_hash"]
    if row.get("external_id"):
        return f"ext:{row.get('source_code')}:{row['external_id']}"
    return "url:" + _canon_url(row.get("url") or "")


def _sha(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _j(v, default):
    if isinstance(v, str):
        try:
            return json.loads(v)
        except Exception:
            return default
    return v if v is not None else default


def migrate_0002(conn) -> dict:
    """Перенос данных редакции 1.0 в модель v1.1. Идемпотентна."""
    if not is_legacy(conn):
        return {"skipped": True}
    stats = {"documents": 0, "logical_documents": 0, "occurrences": 0, "blobs": 0,
             "search_results": 0, "feasibility": 0, "trl": 0, "forecasts": 0, "evidence": 0,
             "clusters": 0}
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("PRAGMA legacy_alter_table = ON")
    for t in RENAMES:
        if t in _tables(conn):
            conn.execute(f"ALTER TABLE {t} RENAME TO {t}_v10")
    with open(__file__.replace("migrate.py", "schema.sql"), encoding="utf-8") as f:
        conn.executescript(f.read())
    conn.execute("PRAGMA legacy_alter_table = OFF")

    now = iso_now()
    legacy_docs = [dict(r) for r in conn.execute("SELECT * FROM content_documents_v10 ORDER BY created_at")]
    by_key: dict[str, str] = {}
    id_map: dict[str, str] = {}
    blobs: dict[str, str] = {}
    hosts: dict[str, set] = {}

    for row in legacy_docs:
        key = _logical_key(row)
        text = " | ".join([row.get("title") or "", row.get("abstract") or "", row.get("text_excerpt") or ""])
        sha = _sha(text)
        blob_id = blobs.get(sha)
        if not blob_id:
            blob_id = new_id("blb-")
            blobs[sha] = blob_id
            conn.execute("""INSERT OR IGNORE INTO content_blobs
                            (id, content_sha256, hash_algorithm, size_bytes, format, text_ref, created_at)
                            VALUES (?,?,?,?,?,?,?)""",
                         (blob_id, sha, "sha256", len(text.encode("utf-8")), "text/plain",
                          row.get("raw_ref"), now))
            stats["blobs"] += 1
        doc_id = by_key.get(key)
        if not doc_id:
            doc_id = row["id"]
            by_key[key] = doc_id
            conn.execute("""INSERT INTO content_documents
                (id, logical_key, blob_id, title, normalized_title, doc_type, authors, organizations,
                 country_code, language, published_at, publication_year, abstract, text_excerpt,
                 license, oa_status, doi, external_id, identifiers, content_hash, simhash,
                 extraction_status, deduplication_status, evidence_class, independence_group,
                 origin_class, marker, first_research_id, created_at, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                         (doc_id, key, blob_id, row["title"],
                          re.sub(r"\W+", " ", (row["title"] or "").lower()).strip(),
                          row["doc_type"], row["authors"], row["organizations"], row["country_code"],
                          row["language"], row["published_at"], row["publication_year"], row["abstract"],
                          row["text_excerpt"], row["license"], row["oa_status"], row["doi"],
                          row["external_id"], row["identifiers"], row["content_hash"], row["simhash"],
                          EXTRACTION_MAP.get(row["state"], "NORMALIZED"),
                          "DUPLICATE" if row.get("duplicate_of") else "UNIQUE",
                          row["evidence_class"], row["independence_group"],
                          ORIGIN_BY_CLASS.get(row["evidence_class"], "PRIMARY"),
                          row["marker"], row["research_id"], row["created_at"], row["updated_at"]))
            stats["logical_documents"] += 1
        id_map[row["id"]] = doc_id
        hosts.setdefault(doc_id, set()).add(urlparse(row.get("url") or "").netloc.lower())
        cu = _canon_url(row.get("url") or "")
        exists = conn.execute("""SELECT id FROM content_occurrences
                                 WHERE research_id=? AND source_code=? AND canonical_url=?""",
                              (row["research_id"], row["source_code"], cu)).fetchone()
        if not exists:
            conn.execute("""INSERT INTO content_occurrences
                (id, document_id, research_id, source_code, connector_code, url, canonical_url,
                 accessed_at, fetch_http_status, raw_ref, blob_id, created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                         (new_id("occ-"), doc_id, row["research_id"], row["source_code"],
                          row["connector_code"], row["url"], cu, row["accessed_at"],
                          row["fetch_http_status"], row["raw_ref"], blob_id, row["created_at"]))
            stats["occurrences"] += 1
        stats["documents"] += 1

    # связи «дубликат → канонический документ» и кластеры версий
    for row in legacy_docs:
        dup_of = row.get("duplicate_of")
        target = id_map.get(dup_of) if dup_of else None
        src = id_map.get(row["id"])
        if target and src and target != src:
            conn.execute("UPDATE content_documents SET duplicate_of_document_id=? WHERE id=?", (target, src))
            conn.execute("""INSERT INTO content_relations
                            (id, from_document_id, to_document_id, relation_type, confidence, basis,
                             decided_by, created_at) VALUES (?,?,?,?,?,?,?,?)""",
                         (new_id("rel-"), src, target, "EXACT_DUPLICATE", 0.95,
                          "миграция v1.0→v1.1", "migration", now))
    for doc_id, hs in hosts.items():
        if len(hs) < 2:
            continue
        ck = "host-group:" + doc_id
        cid = new_id("cls-")
        conn.execute("""INSERT OR IGNORE INTO content_clusters
                        (id, cluster_key, title, cluster_type, primary_document_id, created_at)
                        VALUES (?,?,?,?,?,?)""",
                     (cid, ck, "Разные размещения одного материала", "ALTERNATIVE_HOSTING", doc_id, now))
        got = conn.execute("SELECT id FROM content_clusters WHERE cluster_key=?", (ck,)).fetchone()[0]
        conn.execute("""INSERT OR IGNORE INTO content_cluster_members
                        (cluster_id, document_id, relation, role, confidence, decided_by, created_at)
                        VALUES (?,?,?,?,?,?,?)""",
                     (got, doc_id, "ALTERNATIVE_HOSTING", "primary", 0.9, "migration", now))
        conn.execute("UPDATE content_documents SET cluster_id=? WHERE id=?", (got, doc_id))
        stats["clusters"] += 1

    # --- результаты оценки → search_results
    if "content_relevance_v10" in _tables(conn):
        for r in conn.execute("SELECT * FROM content_relevance_v10"):
            r = dict(r)
            comp = _j(r.get("components"), {})
            cls = CLASS_MAP.get(r["class"], "BELOW_THRESHOLD")
            did = id_map.get(r["document_id"], r["document_id"])
            conn.execute("""INSERT INTO search_results
                (id, research_id, document_id, relevance_score, relevance_class, decision,
                 score_s, score_t, score_c, score_e, score_k, score_f, components, weights, gate,
                 reason, reason_codes, methodology_version, created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                         (r["id"], r["research_id"], did, r["score"], cls,
                          "EXCLUDE" if cls == "BELOW_THRESHOLD" else "INCLUDE",
                          comp.get("S"), comp.get("T"), comp.get("C"), comp.get("E"),
                          comp.get("K"), comp.get("F"), r["components"], r["weights"], "{}",
                          r["reason"], json.dumps(["MIGRATED_V10"], ensure_ascii=False),
                          r["methodology_version"], r["created_at"]))
            stats["search_results"] += 1

    # --- реализуемость: F = NULL, если все факторы неизвестны (ИД-02)
    if "analytics_feasibility_v10" in _tables(conn):
        for r in conn.execute("SELECT * FROM analytics_feasibility_v10"):
            r = dict(r)
            factors = _j(r.get("factors"), [])
            known = [f for f in factors if f.get("x") is not None and f.get("assessment") != "unknown"]
            for f in factors:
                f["is_available"] = bool(f.get("x") is not None and f.get("assessment") != "unknown")
            score = r["score"] if known else None
            coverage = r["coverage"] or 0.0
            allowed = 1 if (score is not None and coverage >= 0.6) else 0
            warn = None if allowed else (
                "Недостаточное покрытие факторов: интерпретация итоговой оценки ограничена"
                if score is not None else "Все факторы неизвестны: итоговая оценка не рассчитывается")
            conn.execute("""INSERT INTO analytics_feasibility
                (id, research_id, technology_id, score, coverage, interpretation_allowed, coverage_warning,
                 unknown_factors, range_low, range_high, conservative, factors, weights, sensitivity,
                 interpretation, methodology_version, input_hash, created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                         (r["id"], r["research_id"], r["technology_id"], score, coverage, allowed, warn,
                          json.dumps([f["code"] for f in factors if not f["is_available"]]),
                          r["range_low"], r["range_high"], r["conservative"], json.dumps(factors, ensure_ascii=False),
                          r["weights"], r["sensitivity"], r["interpretation"], r["methodology_version"],
                          r["input_hash"], r["created_at"]))
            stats["feasibility"] += 1

    if "analytics_trl_v10" in _tables(conn):
        for r in conn.execute("SELECT * FROM analytics_trl_v10"):
            r = dict(r)
            conn.execute("""INSERT INTO analytics_trl
                (id, research_id, technology_id, trl, criteria, gaps, confidence, methodology_version,
                 input_hash, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                         (r["id"], r["research_id"], r["technology_id"], r["trl"], r["criteria"],
                          r["gaps"], r["confidence"], r["methodology_version"], r["input_hash"], r["created_at"]))
            stats["trl"] += 1

    if "forecast_runs_v10" in _tables(conn):
        for r in conn.execute("SELECT * FROM forecast_runs_v10"):
            r = dict(r)
            conn.execute("""INSERT INTO forecast_runs
                (id, research_id, target, horizons, scenarios, method, assumptions, intervals,
                 monotonic_ok, methodology_version, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                         (r["id"], r["research_id"], r["target"], r["horizons"], r["scenarios"],
                          r["method"], r["assumptions"], r["intervals"], r["monotonic_ok"],
                          r["methodology_version"], r["created_at"]))
            stats["forecasts"] += 1

    if "evidence_items_v10" in _tables(conn):
        for r in conn.execute("SELECT * FROM evidence_items_v10"):
            r = dict(r)
            conn.execute("""INSERT INTO evidence_items
                (id, claim_id, document_id, research_id, source_code, url, locator, quote, published_at,
                 accessed_at, evidence_class, independence_group, origin_class, quality, status, marker,
                 archive_url, contradiction_of, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                         (r["id"], r["claim_id"], id_map.get(r["document_id"], r["document_id"]),
                          r["research_id"], r["source_code"], r["url"], r["locator"], r["quote"],
                          r["published_at"], r["accessed_at"], r["evidence_class"], r["independence_group"],
                          ORIGIN_BY_CLASS.get(r["evidence_class"], "PRIMARY"), r["quality"], r["status"],
                          r["marker"], r["archive_url"], r["contradiction_of"], r["created_at"]))
            stats["evidence"] += 1

    conn.execute("PRAGMA foreign_keys = ON")
    return stats


def migrate_0003_observability(conn) -> dict:
    """ROADMAP P6: трассировка запросов и длительности этапов.

    Колонки добавляются идемпотентно: свежая схема уже содержит их,
    ранее созданные базы получают их без пересоздания таблиц.
    """
    added = []
    plan = {
        "workflow_events": [("correlation_id", "TEXT"), ("request_id", "TEXT")],
        "audit_api_calls": [("correlation_id", "TEXT"), ("request_id", "TEXT")],
        "workflow_jobs": [("correlation_id", "TEXT"), ("duration_ms", "INTEGER")],
        "audit_log": [("correlation_id", "TEXT")],
    }
    for table, cols in plan.items():
        if table not in _tables(conn):
            continue
        have = _cols(conn, table)
        for name, decl in cols:
            if name not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
                added.append(f"{table}.{name}")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_events_correlation ON workflow_events(correlation_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_api_calls_correlation ON audit_api_calls(correlation_id)")
    return {"columns_added": added}


def migrate_0004_ops(conn) -> dict:
    """ROADMAP P6 (ред. 1.3): самопроверки доступности, алерты, реестр копий.

    Таблицы создаются идемпотентно; предметные данные не изменяются.
    """
    created = []
    ddl = {
        "service_probes": """CREATE TABLE IF NOT EXISTS service_probes (
            id TEXT PRIMARY KEY, at TEXT NOT NULL, component TEXT NOT NULL,
            ok INTEGER NOT NULL, latency_ms REAL, detail TEXT)""",
        "ops_alerts": """CREATE TABLE IF NOT EXISTS ops_alerts (
            id TEXT PRIMARY KEY, rule_code TEXT NOT NULL, severity TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'open', message TEXT,
            context TEXT NOT NULL DEFAULT '{}', opened_at TEXT NOT NULL,
            closed_at TEXT, ack_by TEXT, ack_at TEXT)""",
        "ops_backups": """CREATE TABLE IF NOT EXISTS ops_backups (
            id TEXT PRIMARY KEY, created_at TEXT NOT NULL, path TEXT NOT NULL,
            file_name TEXT, size_bytes INTEGER, sha256 TEXT, kind TEXT,
            app_version TEXT, items TEXT NOT NULL DEFAULT '{}',
            verified_at TEXT, verify_result TEXT, created_by TEXT)""",
    }
    have = _tables(conn)
    for name, sql in ddl.items():
        if name not in have:
            created.append(name)
        conn.execute(sql)
    for sql in ("CREATE INDEX IF NOT EXISTS ix_probes_at ON service_probes(at)",
                "CREATE INDEX IF NOT EXISTS ix_probes_component ON service_probes(component, at)",
                "CREATE INDEX IF NOT EXISTS ix_alerts_state ON ops_alerts(state, rule_code)",
                "CREATE INDEX IF NOT EXISTS ix_backups_created ON ops_backups(created_at DESC)"):
        conn.execute(sql)
    return {"tables_created": created}


def migrate_0005_boot_log(conn) -> dict:
    """Журнал загрузки (замечание пользователя: диагностика вместо «белого экрана»)."""
    created = "ops_boot_log" not in _tables(conn)
    conn.execute("""CREATE TABLE IF NOT EXISTS ops_boot_log (
        id TEXT PRIMARY KEY, boot_id TEXT NOT NULL, at TEXT NOT NULL,
        step TEXT NOT NULL, status TEXT NOT NULL, detail TEXT, duration_ms REAL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_boot_log_boot ON ops_boot_log(boot_id, at)")
    return {"tables_created": ["ops_boot_log"] if created else []}


def migrate_0006_journal(conn) -> dict:
    """Журнал действий времени работы (ред. 1.4.0, задача пользователя).

    Предметные данные не изменяются: добавляется только таблица журнала и индексы.
    Существующие audit_log / workflow_events / audit_api_calls остаются как есть —
    журнал их не подменяет, а связывает через request_id / correlation_id.
    """
    created = "ops_journal" not in _tables(conn)
    conn.execute("""CREATE TABLE IF NOT EXISTS ops_journal (
        id TEXT PRIMARY KEY, at TEXT NOT NULL,
        level TEXT NOT NULL CHECK (level IN ('debug','info','warn','error','critical')), kind TEXT NOT NULL,
        action TEXT NOT NULL, message TEXT, actor TEXT, role TEXT,
        source TEXT NOT NULL DEFAULT 'server', outcome TEXT, http_status INTEGER,
        duration_ms REAL, research_id TEXT, entity_kind TEXT, entity_id TEXT, job_id TEXT,
        request_id TEXT, correlation_id TEXT, boot_id TEXT, error_code TEXT, error_type TEXT,
        stack TEXT, fingerprint TEXT, detail TEXT NOT NULL DEFAULT '{}',
        client TEXT NOT NULL DEFAULT '{}')""")
    for sql in ("CREATE INDEX IF NOT EXISTS ix_journal_at ON ops_journal(at DESC)",
                "CREATE INDEX IF NOT EXISTS ix_journal_level ON ops_journal(level, at DESC)",
                "CREATE INDEX IF NOT EXISTS ix_journal_kind ON ops_journal(kind, at DESC)",
                "CREATE INDEX IF NOT EXISTS ix_journal_research ON ops_journal(research_id, at DESC)",
                "CREATE INDEX IF NOT EXISTS ix_journal_correlation ON ops_journal(correlation_id)",
                "CREATE INDEX IF NOT EXISTS ix_journal_fingerprint ON ops_journal(fingerprint, at DESC)",
                "CREATE INDEX IF NOT EXISTS ix_journal_actor ON ops_journal(actor, at DESC)"):
        conn.execute(sql)
    return {"tables_created": ["ops_journal"] if created else []}



def migrate_0007_translation(conn) -> dict:
    """Технический перевод найденных материалов на русский (ред. 1.5.0).

    Предметные данные не изменяются: перевод хранится отдельно от оригинала,
    рядом с режимом перевода, долей переведённого и признаком вычитки.
    """
    created = "document_translations" not in _tables(conn)
    conn.execute("""CREATE TABLE IF NOT EXISTS document_translations (
        id TEXT PRIMARY KEY, document_id TEXT NOT NULL, research_id TEXT,
        lang_from TEXT, lang_to TEXT NOT NULL DEFAULT 'ru',
        title_ru TEXT, abstract_ru TEXT, text_ru TEXT,
        mode TEXT NOT NULL CHECK (mode IN ('original','terminology','ai_technical')),
        provider TEXT, model TEXT, glossary_version TEXT,
        coverage REAL, untranslated TEXT NOT NULL DEFAULT '[]',
        review_required INTEGER NOT NULL DEFAULT 1,
        source_hash TEXT, created_at TEXT, updated_at TEXT)""")
    for sql in ("CREATE UNIQUE INDEX IF NOT EXISTS ux_translation_doc ON document_translations(document_id, lang_to)",
                "CREATE INDEX IF NOT EXISTS ix_translation_research ON document_translations(research_id)",
                "CREATE INDEX IF NOT EXISTS ix_translation_mode ON document_translations(mode)"):
        conn.execute(sql)
    return {"tables_created": ["document_translations"] if created else []}

def migrate_0008_idempotency(conn) -> dict:
    """Идемпотентность изменяющих запросов (ИД-22, ред. 1.5.1).

    Клиент отправляет `Idempotency-Key` и повторяет запрос после сетевого сбоя.
    Без серверной поддержки повтор создавал второе исследование.
    """
    created = "ops_idempotency" not in _tables(conn)
    conn.execute("""CREATE TABLE IF NOT EXISTS ops_idempotency (
        key TEXT PRIMARY KEY, actor TEXT, route TEXT NOT NULL, body_hash TEXT NOT NULL,
        response TEXT NOT NULL, created_at TEXT NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_idempotency_created ON ops_idempotency(created_at)")
    return {"tables_created": ["ops_idempotency"] if created else []}


def migrate_0009_integrity_scale(conn) -> dict:
    """Целостность и масштаб дедупликации (ИД-34/ИД-36/ИД-37, ред. 1.6.0).

    * body_hash — отпечаток содержимого: заголовок и год не различают разные
      статьи с одинаковым названием, и они склеивались в один документ;
    * simhash_b1/b2 — полосы отпечатка для отбора близких кандидатов по индексу
      вместо перебора последних 2000 документов (окно молча теряло дубли);
    * индексы под фактические запросы дедупликации и выборок доказательств.
    """
    from ..search.normalize import body_hash, simhash_bands
    cols = _cols(conn, "content_documents")
    added = []
    for col in ("body_hash", "simhash_b1", "simhash_b2"):
        if col not in cols:
            conn.execute(f"ALTER TABLE content_documents ADD COLUMN {col} TEXT")
            added.append(col)
    filled = 0
    rows = conn.execute("""SELECT id, abstract, text_excerpt, simhash FROM content_documents
                           WHERE body_hash IS NULL OR simhash_b1 IS NULL""").fetchall()
    for r in rows:
        b1, b2 = simhash_bands(r["simhash"])
        conn.execute("UPDATE content_documents SET body_hash=?, simhash_b1=?, simhash_b2=? WHERE id=?",
                     (body_hash(r["abstract"], r["text_excerpt"]), b1, b2, r["id"]))
        filled += 1
    for sql in (
        "CREATE INDEX IF NOT EXISTS ix_documents_ntitle ON content_documents(normalized_title, publication_year)",
        "CREATE INDEX IF NOT EXISTS ix_documents_chash ON content_documents(content_hash)",
        "CREATE INDEX IF NOT EXISTS ix_documents_body ON content_documents(body_hash)",
        "CREATE INDEX IF NOT EXISTS ix_documents_doi_l ON content_documents(lower(doi))",
        "CREATE INDEX IF NOT EXISTS ix_documents_band1 ON content_documents(simhash_b1)",
        "CREATE INDEX IF NOT EXISTS ix_documents_band2 ON content_documents(simhash_b2)",
        "CREATE INDEX IF NOT EXISTS ix_evidence_research ON evidence_items(research_id)",
        "CREATE INDEX IF NOT EXISTS ix_links_research ON knowledge_links(research_id)",
        "CREATE INDEX IF NOT EXISTS ix_relations_pair ON content_relations(from_document_id, to_document_id, relation_type)",
    ):
        conn.execute(sql)
    return {"columns_added": added, "documents_backfilled": filled, "indexes_created": 9}


def migrate_0010_source_accounting(conn) -> dict:
    """Учёт выдачи источника (ИД-47, ред. 1.6.1).

    `found_count` показывал, сколько записей вернул источник, но не сколько
    сохранено, сколько дублей и сколько отбраковано с причиной. Сбой потока
    коннектора вообще оставлял задание в состоянии running без причины.
    """
    cols = _cols(conn, "search_jobs")
    added = []
    for col, typ in (("stored_count", "INTEGER"), ("duplicate_count", "INTEGER"),
                     ("skipped_count", "INTEGER"), ("skip_reasons", "TEXT")):
        if col not in cols:
            conn.execute(f"ALTER TABLE search_jobs ADD COLUMN {col} {typ}")
            added.append(col)
    conn.execute("CREATE INDEX IF NOT EXISTS ix_search_jobs_status ON search_jobs(research_id, status)")
    # зависшие задания прошлых редакций:running без завершения и без ошибки
    stale = conn.execute("""UPDATE search_jobs SET status='failed', error_code='E_INTERNAL',
                            error_message='Задание не завершено: сбой обработчика источника (ред. < 1.6.1)',
                            finished_at=COALESCE(finished_at, started_at)
                            WHERE status='running' AND finished_at IS NULL""").rowcount
    return {"columns_added": added, "indexes_created": 1, "stale_jobs_closed": max(0, stale)}


def migrate_0011_durable_queue(conn) -> dict:
    """Очередь исследований переживает перезапуск (ИД-49, ред. 1.6.2).

    Очередь жила в памяти процесса: после перезапуска ожидающие исследования
    оставались в состоянии queued, но никто их не запускал.
    """
    conn.execute("""CREATE TABLE IF NOT EXISTS research_queue (
        research_id TEXT PRIMARY KEY,
        resume INTEGER NOT NULL DEFAULT 0,
        correlation_id TEXT,
        created_at TEXT NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_research_queue_at ON research_queue(created_at)")
    return {"tables_created": ["research_queue"], "indexes_created": 1}


def migrate_0012_audit_hardening(conn) -> dict:
    """RM-06/RM-07 (аудит 2026-12): атомарная идемпотентность и CHECK статуса доказательств.

    * ops_idempotency.status — резервация ключа до исполнения обработчика:
      параллельные повторы с одним Idempotency-Key больше не создают дубли;
    * evidence_items.status — CHECK по нормативному перечислению (IS-14).
      SQLite не умеет ADD CONSTRAINT: таблица пересоздаётся с переносом данных,
      индексов и сохранением внешних ключей (штатная процедура SQLite).
      Недопустимые статусы существующих записей не теряются: приводятся к UNVERIFIED.
    """
    out: dict = {"columns_added": [], "tables_rebuilt": []}
    if "status" not in _cols(conn, "ops_idempotency"):
        conn.execute("ALTER TABLE ops_idempotency ADD COLUMN status TEXT NOT NULL DEFAULT 'done'")
        out["columns_added"].append("ops_idempotency.status")
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='evidence_items'").fetchone()
    sql = row[0] if row else ""
    if sql and "CHECK (status IN" not in sql:
        m = re.search(r"(status\s+TEXT NOT NULL DEFAULT 'UNVERIFIED')", sql)
        if m:
            newsql = sql.replace("CREATE TABLE IF NOT EXISTS evidence_items",
                                 "CREATE TABLE evidence_items_new", 1)
            newsql = newsql.replace("CREATE TABLE evidence_items",
                                    "CREATE TABLE evidence_items_new", 1)
            newsql = newsql.replace(
                m.group(1),
                m.group(1) + " CHECK (status IN ('SUPPORTED','PARTIAL','CONTRADICTED','UNVERIFIED','SUPERSEDED'))",
                1)
            cols = [r[1] for r in conn.execute("PRAGMA table_info(evidence_items)")]
            collist = ", ".join(cols)
            idx_sql = [r[0] for r in conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name='evidence_items' AND sql IS NOT NULL")]
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("UPDATE evidence_items SET status='UNVERIFIED' "
                             "WHERE status NOT IN ('SUPPORTED','PARTIAL','CONTRADICTED','UNVERIFIED','SUPERSEDED')")
                conn.execute(newsql)
                conn.execute(f"INSERT INTO evidence_items_new ({collist}) SELECT {collist} FROM evidence_items")
                conn.execute("DROP TABLE evidence_items")
                conn.execute("ALTER TABLE evidence_items_new RENAME TO evidence_items")
                for isql in idx_sql:
                    conn.execute(isql)
                # Проверяются ссылки самой пересозданной таблицы: посторонние
                # исторические нарушения (legacy-таблицы v10 в демо-состоянии)
                # не должны блокировать миграцию.
                bad = conn.execute("PRAGMA foreign_key_check(evidence_items)").fetchall()
                if bad:
                    raise RuntimeError(f"foreign_key_check после пересоздания evidence_items: {bad[:3]}")
                conn.execute("COMMIT")
                out["tables_rebuilt"].append("evidence_items")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.execute("PRAGMA foreign_keys=ON")
    return out


def migrate_0013_auth_sessions(conn) -> dict:
    """RM-10 (IS-11/12): персистентные сессии — токен хранится как SHA-256."""
    conn.execute("CREATE TABLE IF NOT EXISTS auth_sessions ("
                 "token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL, login TEXT NOT NULL, "
                 "role TEXT NOT NULL, display_name TEXT, created REAL NOT NULL, expires REAL NOT NULL)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_auth_sessions_expires ON auth_sessions(expires)")
    return {"tables_created": ["auth_sessions"]}


def migrate_0014_list_indexes(conn) -> dict:
    """RM-25: индексы под оконный выбор последней оценки и агрегат вхождений."""
    conn.execute("CREATE INDEX IF NOT EXISTS ix_search_results_res_doc_created "
                 "ON search_results(research_id, document_id, created_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_occurrences_res_doc "
                 "ON content_occurrences(research_id, document_id)")
    return {"indexes_created": ["ix_search_results_res_doc_created", "ix_occurrences_res_doc"]}


MIGRATIONS = [("0002_tz_v11", migrate_0002), ("0003_observability", migrate_0003_observability),
              ("0004_ops", migrate_0004_ops), ("0005_boot_log", migrate_0005_boot_log),
              ("0006_journal", migrate_0006_journal),
              ("0007_translation", migrate_0007_translation),
              ("0008_idempotency", migrate_0008_idempotency),
              ("0009_integrity_scale", migrate_0009_integrity_scale),
              ("0010_source_accounting", migrate_0010_source_accounting),
              ("0011_durable_queue", migrate_0011_durable_queue),
              ("0012_audit_hardening", migrate_0012_audit_hardening),
              ("0013_auth_sessions", migrate_0013_auth_sessions),
              ("0014_list_indexes", migrate_0014_list_indexes)]


def apply_all(conn) -> list[dict]:
    applied = {r[0] for r in conn.execute("SELECT version FROM meta_migrations")}
    out = []
    for version, fn in MIGRATIONS:
        if version in applied:
            continue
        res = fn(conn)
        conn.execute("INSERT OR IGNORE INTO meta_migrations(version, applied_at) VALUES (?,?)",
                     (version, iso_now()))
        out.append({"version": version, "result": res})
    return out
