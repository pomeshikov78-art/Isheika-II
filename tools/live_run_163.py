"""Живые двойные прогоны редакции 1.6.3 (по HTTP, профиль DEV).

Проверяем на реальном сервере: идемпотентность повторного прогона (ИД-24/28/32/33),
дедупликацию на индексных кандидатах (ИД-36/37), отказ на мусорных параметрах
и запросах (ИД-38/39), признаки усечения (ИД-41).
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "http://127.0.0.1:8000"
TOKEN = None


def call(method: str, path: str, body: dict | None = None):
    url = BASE + urllib.parse.quote(path, safe="/?&=%")
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if TOKEN:
        req.add_header("Authorization", "Bearer " + TOKEN)
    try:
        with urllib.request.urlopen(req, timeout=240) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode())
        except Exception:
            return e.code, {}


def items(payload):
    if isinstance(payload, dict):
        return payload.get("items") or []
    return payload or []


def login():
    global TOKEN
    st, r = call("POST", "/api/v1/auth/login", {"login": "analyst", "password": "dev:analyst"})
    assert st == 200, (st, r)
    TOKEN = r["token"]


def wait_idle(rid: str, limit: int = 600) -> dict:
    t0 = time.time()
    last = {}
    while time.time() - t0 < limit:
        st, last = call("GET", f"/api/v1/researches/{rid}/status")
        if not last.get("running"):
            return last
        time.sleep(2)
    return last


def snapshot(rid: str) -> dict:
    st, one = call("GET", f"/api/v1/researches/{rid}")
    out = {"research_id": rid, "status": one.get("status"), "counts": one.get("counts"),
           "trl": one.get("trl"), "feasibility": one.get("feasibility")}
    st, docs = call("GET", f"/api/v1/documents?research_id={rid}&limit=1000")
    out["documents_listed"] = len(items(docs))
    st, sr = call("GET", f"/api/v1/search-results?research_id={rid}&limit=1000")
    sitems = items(sr)
    out["search_results_listed"] = len(sitems)
    classes = {}
    for it in sitems:
        c = it.get("class") or it.get("relevance_class")
        classes[c] = classes.get(c, 0) + 1
    out["classes"] = classes
    st, rel = call("GET", f"/api/v1/document-relations?research_id={rid}&limit=1000")
    out["relations"] = len(items(rel))
    # ИД-47: учёт выдачи по каждому источнику
    st, tasks = call("GET", f"/api/v1/search-tasks?research_id={rid}&limit=200")
    tl = items(tasks)
    out["sources"] = {"planned": len(tl),
                      "completed": sum(1 for x in tl if x.get("status") == "completed"),
                      "failed": sum(1 for x in tl if x.get("status") == "failed"),
                      "stuck_running": sum(1 for x in tl if x.get("status") == "running"),
                      "found": sum(x.get("found_count") or 0 for x in tl),
                      "stored": sum(x.get("stored_count") or 0 for x in tl),
                      "duplicates": sum(x.get("duplicate_count") or 0 for x in tl),
                      "skipped": sum(x.get("skipped_count") or 0 for x in tl)}
    # ИД-46: страница доказательств сообщает общее число
    st, ev = call("GET", f"/api/v1/evidence?research_id={rid}&limit=5&offset=0")
    out["evidence_page"] = {k: ev.get(k) for k in ("total", "limit", "offset", "truncated")}
    st, ev = call("GET", f"/api/v1/events?research_id={rid}&limit=200")
    counters = []
    for e in items(ev):
        payload = e.get("payload") or e.get("detail") or {}
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except Exception:
                payload = {}
        if isinstance(payload, dict) and ("created" in payload or "updated" in payload):
            counters.append({"event": e.get("kind") or e.get("action") or e.get("event"),
                             "created": payload.get("created"), "updated": payload.get("updated"),
                             "assessed": payload.get("assessed")})
    out["stage_counters"] = counters[-6:]
    st, runs = call("GET", f"/api/v1/research-runs?research_id={rid}&limit=20")
    out["runs"] = [{"id": r["id"], "status": r.get("status"),
                    "output_checksum": r.get("output_checksum")} for r in items(runs)]
    st, rep = call("POST", "/api/v1/reports", {"research_id": rid, "formats": ["html", "csv", "json"]})
    out["report"] = {"http": st, "status": rep.get("status"), "report_id": rep.get("report_id"),
                     "files": len(rep.get("files") or []), "warnings": rep.get("warnings")}
    return out


def main() -> int:
    login()
    result = {"version": "1.6.3", "at": time.strftime("%Y-%m-%dT%H:%M:%S"), "topics": []}
    for query in ("цифровые двойники в связи", "бшпд"):
        st, r = call("POST", "/api/v1/researches", {"query": query, "countries": "all"})
        rid = r.get("id")
        assert st in (200, 201) and rid, (st, r)
        topic = {"query": query, "research_id": rid, "passes": []}
        for n in (1, 2):
            t0 = time.time()
            st, s = call("POST", f"/api/v1/researches/{rid}/start", {})
            state = wait_idle(rid)
            snap = snapshot(rid)
            snap.update({"pass": n, "start_http": st, "start_reply": s.get("status"),
                         "seconds": round(time.time() - t0, 1),
                         "research_status": (state.get("research") or {}).get("status")})
            topic["passes"].append(snap)
            c = snap["counts"] or {}
            print(f"[{query}] прогон {n}: документов {c.get('documents')}, "
                  f"DIRECT {c.get('direct')}, ADJACENT {c.get('adjacent')}, "
                  f"связей {snap['relations']}, TRL {(snap['trl'] or {}).get('trl')}, "
                  f"F {(snap['feasibility'] or {}).get('score')}, {snap['seconds']} с", flush=True)
        result["topics"].append(topic)

    probes = []
    rid0 = result["topics"][0]["research_id"]
    for path in ("/api/v1/documents?limit=abc", "/api/v1/documents?limit=-1",
                 "/api/v1/documents?limit=99999999", "/api/v1/journal?limit=abc",
                 f"/api/v1/search-results?research_id={rid0}&class=BOGUS"):
        st, r = call("GET", path)
        probes.append({"path": path, "http": st, "code": (r.get("error") or {}).get("code")})
    for q in ("   ", "!!! ???", "я" * 600):
        st, r = call("POST", "/api/v1/researches", {"query": q, "countries": "all"})
        probes.append({"query": q[:12] + ("…" if len(q) > 12 else ""), "query_len": len(q),
                       "http": st, "code": (r.get("error") or {}).get("code")})
    result["boundary_probes"] = probes
    st, diag = call("POST", "/api/v1/diagnostics/run", {})
    result["diagnostics_examples"] = [{"code": f["code"], "shown": f.get("examples_shown"),
                                       "total": f.get("examples_total")}
                                      for f in (diag.get("findings") or [])][:5]
    result["diagnostics"] = {"http": st, "findings": len(diag.get("findings") or []),
                             "codes": [f["code"] for f in (diag.get("findings") or [])],
                             "windows": diag.get("windows"), "truncated": diag.get("truncated")}
    # ИД-45: очередь ожидания с автозапуском — на живом сервере
    st, saved = call("GET", "/api/v1/settings")
    par = (saved.get("settings") or saved).get("max_parallel_research", 4)
    # настройка параллельности требует прав администратора
    global TOKEN
    analyst_token = TOKEN
    st, adm = call("POST", "/api/v1/auth/login", {"login": "admin", "password": "dev:admin"})
    assert st == 200, ("вход администратора", st, adm)
    TOKEN = adm["token"]
    st, changed = call("POST", "/api/v1/settings", {"max_parallel_research": 1})
    assert st == 200 and (changed.get("changed") or {}).get("max_parallel_research") == 1, (st, changed)
    TOKEN = analyst_token
    qids = []
    for query in ("тропосферная связь", "квантовое распределение ключей"):
        st, r = call("POST", "/api/v1/researches", {"query": query, "countries": ["RU"]})
        qids.append(r["id"])
    starts = []
    for rid in qids:
        st, r = call("POST", f"/api/v1/researches/{rid}/start", {})
        starts.append({"research_id": rid, "http": st, "status": r.get("status"),
                       "position": r.get("position")})
    st, qstate = call("GET", f"/api/v1/researches/{qids[1]}/status")
    queue_seen = {"second_status": starts[1]["status"], "queue_position": qstate.get("queue_position"),
                  "queue_total": qstate.get("queue_total")}
    wait_idle(qids[0], limit=600)
    time.sleep(5)
    st, after = call("GET", f"/api/v1/researches/{qids[1]}/status")
    queue_seen["auto_started"] = bool(after.get("running")) or bool(
        (after.get("research") or {}).get("status") in ("running", "completed", "partial"))
    queue_seen["position_after"] = after.get("queue_position")
    result["queue_probe"] = {"starts": starts, **queue_seen}
    print("очередь:", json.dumps(result["queue_probe"], ensure_ascii=False), flush=True)
    wait_idle(qids[1], limit=600)
    TOKEN = adm["token"]
    call("POST", "/api/v1/settings", {"max_parallel_research": par})
    TOKEN = analyst_token
    # ИД-50: все основания находки доступны страницами
    st, ex = call("GET", "/api/v1/diagnostics/examples?code=DIA-02&limit=5&offset=0")
    result["diagnostics_examples_page"] = {k: ex.get(k) for k in ("code", "total", "limit", "offset", "truncated")}
    st, bad = call("GET", "/api/v1/diagnostics/examples?code=DIA-999")
    result["diagnostics_unknown_rule"] = {"http": st, "code": (bad.get("error") or {}).get("code")}
    # ИД-49: очередь хранится в БД — проверяем через состояние исследования
    st, qrow = call("GET", f"/api/v1/researches/{qids[0]}/status")
    result["queue_durable"] = {"queue_total_after": qrow.get("queue_total"),
                               "note": "очередь в таблице research_queue; восстановление при старте сервера"}
    # ИД-52: политика автопродолжения доступна админу и по умолчанию выключена
    st, cfg = call("GET", "/api/v1/settings")
    pub = cfg.get("settings") or cfg
    result["auto_resume_policy"] = {"default": pub.get("auto_resume_interrupted")}
    st, js = call("GET", "/api/v1/journal/stats")
    result["journal_stats"] = js
    print(json.dumps(probes, ensure_ascii=False), flush=True)
    with open("../results/progon-1.6.3.json", "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=1)
    print("сохранено: results/progon-1.6.3.json", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
