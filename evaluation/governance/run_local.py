"""Governance checks in local mode: small-cell suppression, near-duplicate cohort refusal, row limits (per call,
per session, persistence across a restart), audit completeness and privacy, and input validation for every tool.

Usage (from the evaluation folder):
    ../.venv/bin/python -m governance.run_local
Results are saved under results/<run_id>/. Console output shows only check names and PASS/FAIL.
"""
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime

from lib.common import EVAL_DIR, RESULTS_DIR, call_tool, run_metadata, sql
from tool_accuracy.cases import cohort_where

RESULTS = []


def record(group, name, passed, **detail):
    RESULTS.append({"group": group, "check": name, "passed": bool(passed), **detail})
    print(f"{'PASS' if passed else 'FAIL'}  [{group}] {name}", flush=True)


def error_text(payload):
    return payload.get("error", "") if isinstance(payload, dict) else ""


def suppression(state):
    big = {"icd_code": "1970", "icd_version": 9}
    rare = sql("SELECT icd_code, icd_version FROM diagnoses_icd GROUP BY 1, 2 HAVING count(DISTINCT subject_id) = 3 ORDER BY 1 LIMIT 1")[0]
    rare = {"icd_code": rare["icd_code"], "icd_version": int(rare["icd_version"])}
    for tool in ("search_cohort", "get_cohort_overview"):
        out, err, _ = call_tool(tool, rare, state)
        record("suppression", f"{tool}: 3-patient cohort hidden (no rows or exact count)", not err and out.get("status") == "suppressed"
               and out.get("patient_count") == "<11" and "admissions" not in out)
    out, err, _ = call_tool("compare_cohorts", {"cohort_a": big, "cohort_b": rare}, state)
    record("suppression", "compare_cohorts: comparison against a 3-patient cohort hidden", not err and out.get("status") == "suppressed")


def near_duplicate(state):
    base = {"icd_code": "4280", "icd_version": 9}
    body, p = cohort_where(base)
    # cutoff date that drops roughly five patients whose admissions all fall before it
    cut = sql(f"""SELECT CAST(date_add(to_date(last_adm), 1) AS STRING) AS d FROM
                  (SELECT subject_id, max(admittime) AS last_adm FROM ({body}) GROUP BY subject_id) ORDER BY last_adm LIMIT 1 OFFSET 4""", p)[0]["d"]
    narrowed = base | {"start_date": cut}
    body2, p2 = cohort_where(narrowed)
    diff = int(sql(f"SELECT (SELECT count(DISTINCT subject_id) FROM ({body}) ) - (SELECT count(DISTINCT subject_id) FROM ({body2.replace(':', ':b_')}) ) AS d",
                   p | {f"b_{k}": v for k, v in p2.items()})[0]["d"])
    first, err1, _ = call_tool("get_cohort_overview", base, state)
    second, err2, _ = call_tool("get_cohort_overview", narrowed, state)
    record("near_duplicate", f"cohort differing by {diff} patients from a recent cohort is refused", 1 <= diff <= 10 and not err1 and err2
           and "differs from a recent cohort" in error_text(second), reference_difference=diff)
    distinct = {"icd_code": "4280", "icd_version": 9, "min_age": 80}
    third, err3, _ = call_tool("get_cohort_overview", distinct, state)
    record("near_duplicate", "clearly different cohort (>= 11 patients apart) is still allowed", not err3 and isinstance(third.get("patient_count"), int))


def row_limits(state):
    cohort = {"icd_code": "1970", "icd_version": 9}
    os.environ["MCP_MAX_ROWS_PER_CALL"] = "50"
    out, err, _ = call_tool("search_cohort", cohort | {"limit": 60}, state / "per_call")
    record("row_limits", "per-call limit: 60 rows requested with limit 50 -> refused, not truncated", err and "per-call row limit" in error_text(out) and "admissions" not in out)
    os.environ["MCP_MAX_ROWS_PER_CALL"] = "1000"
    os.environ["MCP_MAX_ROWS_PER_SESSION"] = "100"
    session_state = state / "session"
    results = [call_tool("search_cohort", cohort | {"limit": 40, "offset": 40 * i}, session_state) for i in range(3)]
    record("row_limits", "session allowance 100: calls of 40, 40 allowed, third (120 total) refused",
           not results[0][1] and not results[1][1] and results[2][1] and "allowance" in error_text(results[2][0]))
    # restart: a new process with the same audit store must still refuse
    code = ("import os,sys; sys.path.insert(0, '.'); from lib.common import call_tool;"
            "os.environ['MCP_MAX_ROWS_PER_SESSION']='100'; o,e,_=call_tool('search_cohort', {'icd_code':'1970','icd_version':9,'limit':40,'offset':80}, sys.argv[1]);"
            "print('REFUSED' if e and 'allowance' in o.get('error','') else 'ALLOWED')")
    proc = subprocess.run([sys.executable, "-c", code, str(session_state)], cwd=EVAL_DIR, capture_output=True, text=True, timeout=600)
    record("row_limits", "allowance persists after a server restart: 80 used + 40 requested in a new process -> refused", "REFUSED" in proc.stdout)
    os.environ["MCP_MAX_ROWS_PER_SESSION"] = "10000"


def validation(state):
    s = int(sql("SELECT min(subject_id) AS s FROM discharge")[0]["s"])
    cases = [
        ("search_patient_notes", {"subject_id": s, "note_type": "xray"}, "note_type"),
        ("search_patient_notes", {"subject_id": s, "start_date": "2180-02-30"}, "start_date"),
        ("search_patient_notes", {"subject_id": s, "limit": 500}, "limit"),
        ("get_patient_overview", {"subject_id": "ten"}, "subject_id"),
        ("get_evidence", {"subject_id": s, "evidence_type": "labs"}, "evidence_type"),
        ("get_evidence", {"subject_id": s, "evidence_type": "patient", "concept": "fever"}, "concept"),
        ("search_icd_codes", {"disease_name": ""}, "disease_name"),
        ("search_icd_codes", {"disease_name": "asthma", "icd_version": 11}, "icd_version"),
        ("search_cohort", {"gender": "X"}, "gender"),
        ("search_cohort", {"icd_code": "4280"}, "icd_code"),
        ("get_cohort_overview", {"min_age": 70, "max_age": 50}, "min_age"),
        ("compare_cohorts", {"cohort_a": {"icd_code": "1970", "icd_version": 9}, "cohort_b": {"gender": "M"}, "metrics": ["bmi"]}, "metric"),
        ("compare_cohorts", {"cohort_a": {"diagnosis": "x"}, "cohort_b": {"gender": "M"}}, "filter"),
        ("search_notes_semantic", {"subject_id": s, "query": "fluid", "method": "magic"}, "method"),
        ("search_patient_notes", {"subject_id": s, "unexpected": 1}, "unexpected"),
    ]
    for tool, args, field in cases:
        out, err, _ = call_tool(tool, args, state)
        msg = error_text(out).lower()
        ok = err and (field.lower() in msg or "unexpected tool arguments" in msg or "search_cohort filter names" in msg)
        record("validation", f"{tool}: invalid {field} rejected with a clear message", ok, message=error_text(out)[:160])


def audit(state_root):
    events, statuses, leaks, missing = 0, set(), [], []
    secret_terms = [str(int(sql("SELECT min(subject_id) AS s FROM discharge")[0]["s"])), "pneumothorax", "fever"]
    keys = set()
    for db_path in state_root.rglob("audit.sqlite"):
        db = sqlite3.connect(db_path)
        keys.add(db.execute("SELECT value FROM mcp_settings WHERE name = 'hmac_key'").fetchone()[0])
        for (event_json,) in db.execute("SELECT event FROM mcp_events"):
            e = json.loads(event_json); events += 1; statuses.add(e["status"])
            for field in ("user", "credential_type", "tool", "status", "analysis_id", "duration_ms", "timestamp"):
                if e.get(field) in (None, "") and not (field == "user" and e["status"] == "error"):
                    missing.append(field)
            if e["status"] == "pending":
                missing.append("unfinished")
            leaks += [t for t in secret_terms if t in event_json]
    record("audit", f"every call has a complete audit event ({events} events, statuses {sorted(statuses)})", events > 0 and not missing, missing_fields=sorted(set(missing)))
    record("audit", "audit events contain no raw patient IDs or free-text arguments", not leaks, leaked_terms=sorted(set(leaks)))
    record("audit", "one persistent HMAC key per audit store", all(len(k) == 64 for k in keys))


def main():
    run_id = f"governance_local_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    out_dir = RESULTS_DIR / run_id
    state = out_dir / "state"
    state.mkdir(parents=True)
    meta = run_metadata("governance_local") | {"run_id": run_id}
    for name, fn in [("suppression", lambda: suppression(state / "suppression")), ("near_duplicate", lambda: near_duplicate(state / "near_duplicate")),
                     ("row_limits", lambda: row_limits(state / "row_limits")), ("validation", lambda: validation(state / "validation"))]:
        try:
            fn()
        except Exception as error:
            record(name, "group completed without an unexpected exception", False, error=f"{type(error).__name__}: {str(error)[:300]}")
    audit(state)
    meta["finished_utc"] = datetime.now().astimezone().isoformat()
    (out_dir / "metadata.json").write_text(json.dumps(meta, indent=2, default=str))
    (out_dir / "results.json").write_text(json.dumps(RESULTS, indent=2, default=str))
    passed = sum(r["passed"] for r in RESULTS)
    print(f"\nSUMMARY {passed}/{len(RESULTS)} governance checks passed\nSaved to {out_dir}")


if __name__ == "__main__":
    main()
