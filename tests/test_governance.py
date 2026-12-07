import json
import sqlite3
from pathlib import Path

from conftest import CLIENT, call


def test_typical_overview_is_returned(fake_db):
    out, error = call("get_patient_overview", {"subject_id": 1})
    assert not error
    assert out["access"]["returned_rows"] == 1 + 3 + 3 * 12  # patient + admissions + nested diagnoses


def test_output_over_per_call_limit_is_refused_not_truncated(fake_db):
    fake_db.admissions = 8  # 1 + 8 + 96 rows > 100
    out, error = call("get_patient_overview", {"subject_id": 1})
    assert error and "per-call row limit" in out["error"]
    assert "admissions" not in out


def test_session_allowance_is_enforced(fake_db):
    results = [call("search_patient_notes", {"subject_id": 1, "limit": 20}) for _ in range(7)]  # 80 rows each
    assert all(not error for _, error in results[:6])
    out, error = results[6]
    assert error and "allowance" in out["error"]


def test_small_cohort_is_suppressed(fake_db):
    fake_db.population = list(range(1, 6))
    out, error = call("search_cohort", {"icd_code": "1970", "icd_version": 9})
    assert not error and out["status"] == "suppressed" and out["patient_count"] == "<11"
    assert "admissions" not in out


def test_near_duplicate_cohort_is_refused(fake_db):
    call("search_cohort", {"icd_code": "1970", "icd_version": 9, "limit": 5})
    fake_db.population = list(range(1, 96))  # differs by 5 patients
    out, error = call("search_cohort", {"icd_code": "1970", "icd_version": 9, "min_age": 1, "limit": 5})
    assert error and "differs from a recent cohort" in out["error"]


def test_every_query_runs_with_the_callers_client(fake_db):
    call("get_patient_overview", {"subject_id": 1})
    call("search_cohort", {"icd_code": "1970", "icd_version": 9, "limit": 5})
    assert fake_db.clients and all(client is CLIENT for client in fake_db.clients)


def test_audit_events_are_complete_and_contain_no_raw_arguments(fake_db, tmp_path):
    call("search_patient_notes", {"subject_id": 12345678, "keyword": "effusion", "limit": 5})
    call("search_patient_notes", {"subject_id": 1, "note_type": "xray"})
    db = sqlite3.connect(Path(tmp_path) / "state" / "audit.sqlite")
    events = [json.loads(row[0]) for row in db.execute("SELECT event FROM mcp_events")]
    assert [e["status"] for e in events] == ["allowed", "error"]
    assert all(e["user"] == "tester@example.org" and e["analysis_id"] and "duration_ms" in e for e in events)
    raw = json.dumps(events)
    assert "12345678" not in raw and "effusion" not in raw
