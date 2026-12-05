import hashlib
import json
import math
import os
import re
import time
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any

from databricks.sdk import WorkspaceClient
from databricks.sdk.service.sql import QueryTag, StatementParameterListItem
from dotenv import load_dotenv
from pydantic import StrictInt
from scipy import stats
from .cohort_analysis import add_analysis_details
from .governance import CURRENT_CLIENT, CURRENT_EVENT, GovernedMCP, InputError, PolicyError

load_dotenv(Path.cwd() / ".env")

mcp = GovernedMCP("Clinical Data MIMIC Tools", instructions=(
    "Ask for subject_id when a patient is not identified; an admission ID alone is not sufficient for the patient tools. "
    "For a broad or ambiguous disease name, look up candidate ICD titles and ask the user "
    "to confirm the disease scope before retrieving a cohort. Primary cancer, secondary cancer "
    "and history codes are different cohorts. A keyword or one code may cover only part of a disease. "
    "Keep confirmed admission links separate from date-inferred links. "
    "Use source IDs when explaining findings, and distinguish negative findings from evidence of disease. "
    "When asked for original or whole notes, include the returned text verbatim in the visible answer. "
    "Limit empty-result statements to the searched sources and filters. "
    "For a comparison with several requested metrics, send those metrics together in one call. "
    "When a tool fails, explain the failure before changing the search scope. "
    "Preserve access notices and suppression markers. Do not reconstruct suppressed counts."
), host=os.environ.get("MCP_HOST", "127.0.0.1"), port=int(os.environ.get("MCP_PORT", os.environ.get("DATABRICKS_APP_PORT", "8000"))))

NOTES_SQL = """
    SELECT 'radiology' AS note_category, * FROM radiology WHERE subject_id = :subject_id
    UNION ALL
    SELECT 'discharge' AS note_category, * FROM discharge WHERE subject_id = :subject_id
"""
LINK_STATUS = """CASE
    WHEN n.hadm_id IS NULL THEN 'missing_id'
    WHEN a.hadm_id IS NULL THEN 'unmatched'
    WHEN a.subject_id <> n.subject_id THEN 'patient_mismatch'
    ELSE 'matched' END"""
COHORT_GUIDANCE = (
    "For a broad disease request such as lung cancer, first look up ICD titles and ask the user "
    "to choose the intended scope (for example primary, secondary or history). "
    "Do not call this tool with a guessed disease scope or a broader keyword just to obtain matches. "
)


@lru_cache(maxsize=1)
def local_workspace():
    return WorkspaceClient(profile=os.environ.get("DATABRICKS_CONFIG_PROFILE"))


def workspace():
    client = CURRENT_CLIENT.get()
    if client is not None:
        return client
    # Hosted modes must never fall back to the server process's own Databricks identity.
    if os.environ.get("MCP_AUTH_MODE", "local") != "local":
        raise PolicyError("No verified user credential is available for this query.")
    return local_workspace()


def query(sql, values, client=None):
    api = (client or workspace()).statement_execution
    event = CURRENT_EVENT.get()
    parameters = [StatementParameterListItem(
        name=name, value=str(value),
        type="INT" if name in {"fetch_limit", "offset"} else
             "BIGINT" if isinstance(value, int) else "STRING",
    ) for name, value in values.items()]
    response = api.execute_statement(
        warehouse_id=os.environ["DATABRICKS_WAREHOUSE_ID"],
        catalog=os.environ["DATABRICKS_CATALOG"],
        schema=os.environ["DATABRICKS_SCHEMA"],
        statement=sql, parameters=parameters, wait_timeout="30s",
        **({"query_tags": [QueryTag(key="mcp_event_id", value=event["event_id"]),
                           QueryTag(key="mcp_tool", value=event["tool"])]} if event else {}),
    )
    if event and response.statement_id:
        event["statement_ids"].append(response.statement_id)
    deadline = time.monotonic() + 300
    while response.status.state.value in {"PENDING", "RUNNING"}:
        if time.monotonic() >= deadline:
            api.cancel_execution(response.statement_id)
            raise TimeoutError("Databricks query timed out. Please try again.")
        time.sleep(1)
        response = api.get_statement(response.statement_id)
    if response.status.state.value != "SUCCEEDED":
        error = response.status.error
        code = getattr(error.error_code, "value", error.error_code) if error else None
        message = (error.message or "") if error else ""
        if code in {"PERMISSION_DENIED", "UNAUTHENTICATED", "INSUFFICIENT_PERMISSIONS"} or re.search(
                r"\[(?:INSUFFICIENT_PERMISSIONS|INSUFFICIENT_PRIVILEGES)\]|\bSQLSTATE:\s*42501\b", message):
            raise PermissionError("Databricks denied access for the current user.")
        raise RuntimeError(f"Databricks query failed: {error.message if error else response.status.state.value}")
    if response.manifest.truncated:
        raise RuntimeError("Databricks truncated the result. Use a smaller page or one admission.")

    columns = response.manifest.schema.columns
    rows, chunk = [], response.result
    while chunk:
        for values in chunk.data_array or []:
            row = {}
            for column, value in zip(columns, values):
                kind = column.type_name.value if column.type_name else column.type_text.upper()
                if value is not None and kind in {"BYTE", "SHORT", "INT", "LONG", "BIGINT"}:
                    value = int(value)
                elif value is not None and kind in {"FLOAT", "DOUBLE", "DECIMAL"}:
                    value = float(value)
                elif value is not None and kind in {"ARRAY", "STRUCT", "MAP", "BOOLEAN"}:
                    value = json.loads(value)
                row[column.name] = value
            rows.append(row)
        chunk = (api.get_statement_result_chunk_n(response.statement_id, chunk.next_chunk_index)
                 if chunk.next_chunk_index is not None else None)
    return rows


def check_integer(value, name, minimum=1, maximum=2**63 - 1):
    if type(value) is not int or not minimum <= value <= maximum:
        raise InputError(f"{name} must be an integer from {minimum} to {maximum}.")


@mcp.tool(description="Search a patient's radiology or discharge notes by keyword, date or verified admission. Optional max_chars limits total original note text per page. A first note exceeding that budget is returned whole and flagged. Continue with next_offset. When asked to show whole notes, include the returned text in the visible answer and state whether another page is available.")
def search_patient_notes(
    subject_id: StrictInt,
    note_type: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    keyword: str | None = None,
    hadm_id: StrictInt | None = None,
    limit: StrictInt = 20,
    offset: StrictInt = 0,
    max_chars: StrictInt | None = None,
) -> dict[str, Any]:
    check_integer(subject_id, "subject_id")
    check_integer(limit, "limit", maximum=100)
    check_integer(offset, "offset", minimum=0, maximum=2**31 - 1)
    if max_chars is not None:
        check_integer(max_chars, "max_chars")
    values = {"subject_id": subject_id, "fetch_limit": limit + 1, "offset": offset}
    filters = []
    if hadm_id is not None:
        check_integer(hadm_id, "hadm_id")
        values["hadm_id"] = hadm_id
        filters.append("n.hadm_id = :hadm_id AND a.subject_id = n.subject_id")
    if note_type is not None:
        note_type = note_type.strip().lower()
        if note_type not in {"radiology", "discharge"}:
            raise InputError("note_type must be radiology or discharge.")
        values["note_category"] = note_type
        filters.append("n.note_category = :note_category")
    for name, value in [("start_date", start_date), ("end_date", end_date)]:
        if value is not None:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                raise InputError(f"{name} must use YYYY-MM-DD.")
            try:
                date.fromisoformat(value)
            except ValueError:
                raise InputError(f"{name} must be a valid calendar date in YYYY-MM-DD.") from None
            values[name] = value
    if start_date and end_date and start_date > end_date:
        raise InputError("start_date must be on or before end_date.")
    if start_date:
        filters.append("CAST(n.charttime AS DATE) >= CAST(:start_date AS DATE)")
    if end_date:
        filters.append("CAST(n.charttime AS DATE) <= CAST(:end_date AS DATE)")
    if keyword is not None:
        keyword = keyword.strip()
        if not keyword:
            raise InputError("keyword must contain text, or use null to omit it.")
        values["keyword"] = keyword
        filters.append("instr(lower(n.text), lower(:keyword)) > 0")
    where = " AND ".join(filters) or "TRUE"
    rows = query(f"""
        WITH notes AS ({NOTES_SQL}), page AS (
            SELECT n.*, {LINK_STATUS} AS admission_link_status
            FROM notes n LEFT JOIN admissions a ON n.hadm_id = a.hadm_id
            WHERE {where}
            ORDER BY n.charttime DESC NULLS LAST, n.note_id
            LIMIT :fetch_limit OFFSET :offset
        ), details AS (
            SELECT d.* FROM radiology_detail d JOIN page p
              ON d.note_id = p.note_id AND d.subject_id = p.subject_id
              AND p.note_category = 'radiology'
            UNION ALL
            SELECT d.* FROM discharge_detail d JOIN page p
              ON d.note_id = p.note_id AND d.subject_id = p.subject_id
              AND p.note_category = 'discharge'
        ), grouped_details AS (
            SELECT note_id, subject_id, sort_array(collect_list(named_struct(
                'field_name', field_name, 'field_ordinal', field_ordinal,
                'field_value', field_value))) AS details
            FROM details GROUP BY note_id, subject_id
        )
        SELECT p.*, coalesce(d.details, array()) AS details FROM page p
        LEFT JOIN grouped_details d ON p.note_id = d.note_id AND p.subject_id = d.subject_id
        ORDER BY p.charttime DESC NULLS LAST, p.note_id
    """, values)
    for note in rows:
        for detail in note["details"]:
            if detail["field_ordinal"] is not None:
                detail["field_ordinal"] = int(detail["field_ordinal"])
    page, total_chars = [], 0
    for note in rows[:limit]:
        size = len(note.get("text") or "")
        if max_chars is not None and page and total_chars + size > max_chars:
            break
        page.append(note)
        total_chars += size
    has_more = len(rows) > len(page)
    result = {"subject_id": subject_id, "notes": page, "returned_count": len(page),
              "has_more": has_more, "next_offset": offset + len(page) if has_more else None}
    if max_chars is not None:
        result.update(max_chars=max_chars, returned_chars=total_chars,
                      max_chars_exceeded=total_chars > max_chars)
    return result


@mcp.tool(description="Get patient details, admissions, coded diagnoses and note counts. Notes with a missing admission ID may be inferred from the same patient's admission time range; inferred counts and dates are separate from verified counts. Multiple candidate admissions are reported in ambiguous_notes.")
def get_patient_overview(subject_id: StrictInt, hadm_id: StrictInt | None = None) -> dict[str, Any]:
    check_integer(subject_id, "subject_id")
    if hadm_id is not None:
        check_integer(hadm_id, "hadm_id")
    patient = query("SELECT * FROM patients WHERE subject_id = :subject_id", {"subject_id": subject_id})
    values = {"subject_id": subject_id}
    admission_filter = "a.subject_id = :subject_id"
    note_filter = "TRUE"
    if hadm_id is not None:
        values["hadm_id"] = hadm_id
        admission_filter += " AND a.hadm_id = :hadm_id"
        note_filter = "linked_hadm_id = :hadm_id AND admission_link_status IN ('matched', 'inferred_by_date')"
    admissions = query(f"""
        SELECT a.subject_id, a.hadm_id, a.admittime, a.dischtime,
               a.admission_type, a.discharge_location
        FROM admissions a WHERE {admission_filter}
        ORDER BY a.admittime DESC NULLS LAST, a.hadm_id
    """, values)
    diagnoses = query(f"""
        SELECT d.hadm_id, d.seq_num, d.icd_code, d.icd_version, x.long_title AS diagnosis_name
        FROM diagnoses_icd d JOIN admissions a
          ON d.subject_id = a.subject_id AND d.hadm_id = a.hadm_id
        LEFT JOIN d_icd_diagnoses x ON d.icd_code = x.icd_code AND d.icd_version = x.icd_version
        WHERE {admission_filter}
        ORDER BY d.hadm_id, d.seq_num, d.icd_version, d.icd_code
    """, values)
    note_groups = query(f"""
        WITH notes AS ({NOTES_SQL}), candidates AS (
            SELECT n.note_id, n.note_category, count(DISTINCT a.hadm_id) AS candidate_count,
                   min(a.hadm_id) AS inferred_hadm_id
            FROM notes n JOIN admissions a ON n.subject_id = a.subject_id
              AND n.charttime >= a.admittime AND n.charttime <= a.dischtime
            WHERE n.hadm_id IS NULL
            GROUP BY n.note_id, n.note_category
        ), linked_notes AS (
            SELECT n.*, CASE WHEN n.hadm_id IS NULL AND c.candidate_count = 1
                        THEN c.inferred_hadm_id ELSE n.hadm_id END AS linked_hadm_id,
                   CASE WHEN n.hadm_id IS NULL AND c.candidate_count = 1 THEN 'inferred_by_date'
                        WHEN n.hadm_id IS NULL AND c.candidate_count > 1 THEN 'ambiguous_by_date'
                        ELSE {LINK_STATUS} END AS admission_link_status,
                   coalesce(c.candidate_count, 0) AS candidate_count
            FROM notes n LEFT JOIN admissions a ON n.hadm_id = a.hadm_id
            LEFT JOIN candidates c ON n.note_id = c.note_id AND n.note_category = c.note_category
        )
        SELECT linked_hadm_id AS hadm_id, note_category, admission_link_status, candidate_count,
               count(*) AS note_count, min(charttime) AS first_note_date,
               max(charttime) AS last_note_date
        FROM linked_notes
        WHERE {note_filter}
        GROUP BY linked_hadm_id, note_category, admission_link_status, candidate_count
        ORDER BY linked_hadm_id NULLS FIRST, note_category, admission_link_status, candidate_count
    """, values)

    by_admission = {row["hadm_id"]: row for row in admissions}
    for admission in admissions:
        admission["diagnoses"] = []
        admission["notes_by_type"] = {
            kind: {"note_count": 0, "first_note_date": None, "last_note_date": None,
                   "note_count_inferred": 0, "first_note_date_inferred": None, "last_note_date_inferred": None}
            for kind in ("radiology", "discharge")
        }
    for diagnosis in diagnoses:
        by_admission[diagnosis.pop("hadm_id")]["diagnoses"].append(diagnosis)
    unlinked, ambiguous = [], []
    for group in note_groups:
        if group["admission_link_status"] == "matched":
            by_admission[group["hadm_id"]]["notes_by_type"][group["note_category"]].update({
                key: group[key] for key in ("note_count", "first_note_date", "last_note_date")
            })
        elif group["admission_link_status"] == "inferred_by_date":
            by_admission[group["hadm_id"]]["notes_by_type"][group["note_category"]].update({
                key + "_inferred": group[key] for key in ("note_count", "first_note_date", "last_note_date")
            })
        elif group["admission_link_status"] == "ambiguous_by_date":
            ambiguous.append(group)
        else:
            unlinked.append(group)
    return {"subject_id": subject_id, "patient_record_available": bool(patient),
            "patient": patient[0] if patient else None, "requested_hadm_id": hadm_id,
            "admissions": admissions, "unlinked_notes": unlinked, "ambiguous_notes": ambiguous}


@mcp.tool(description="Get source records behind a patient or cohort result. evidence_type: patient, admissions, diagnoses or notes. Optional concept searches literal text in notes or diagnosis descriptions, case-insensitively. For paraphrases use search_notes_semantic, then retrieve its note IDs here. Returns original rows and source tables; a mention alone does not establish a diagnosis. If the user asks for original note text, quote the returned text verbatim in the visible answer instead of only summarizing it or pointing to a tool result.")
def get_evidence(
    subject_id: StrictInt,
    evidence_type: str,
    hadm_id: StrictInt | None = None,
    note_id: str | None = None,
    limit: StrictInt = 20,
    offset: StrictInt = 0,
    concept: str | None = None,
) -> dict[str, Any]:
    check_integer(subject_id, "subject_id")
    check_integer(limit, "limit", maximum=100)
    check_integer(offset, "offset", minimum=0, maximum=2**31 - 1)
    evidence_type = evidence_type.strip().lower()
    if evidence_type not in {"patient", "admissions", "diagnoses", "notes"}:
        raise InputError("evidence_type must be patient, admissions, diagnoses or notes.")
    values = {"subject_id": subject_id, "fetch_limit": limit + 1, "offset": offset}
    if concept is not None:
        concept = concept.strip()
        if not concept or evidence_type not in {"notes", "diagnoses"}:
            raise InputError("concept requires text and evidence_type notes or diagnoses.")
        values["concept"] = concept
    admission_filter = ""
    if hadm_id is not None:
        check_integer(hadm_id, "hadm_id")
        values["hadm_id"] = hadm_id
        admission_filter = " AND a.hadm_id = :hadm_id"
    if note_id is not None:
        note_id = note_id.strip()
        if evidence_type != "notes" or not note_id:
            raise InputError("note_id must contain text and can only be used with notes.")
        values["note_id"] = note_id

    if evidence_type == "patient":
        source_tables = ["patients"]
        where = "p.subject_id = :subject_id"
        if hadm_id is not None:
            where += " AND EXISTS (SELECT 1 FROM admissions a WHERE a.subject_id = p.subject_id AND a.hadm_id = :hadm_id)"
        sql = f"SELECT p.* FROM patients p WHERE {where} ORDER BY p.subject_id"
    elif evidence_type == "admissions":
        source_tables = ["admissions"]
        sql = f"""
            SELECT a.* FROM admissions a
            WHERE a.subject_id = :subject_id {admission_filter}
            ORDER BY a.admittime DESC NULLS LAST, a.hadm_id
        """
    elif evidence_type == "diagnoses":
        source_tables = ["diagnoses_icd", "d_icd_diagnoses"]
        if concept is not None:
            admission_filter += " AND instr(lower(x.long_title), lower(:concept)) > 0"
        sql = f"""
            SELECT d.*, x.long_title AS diagnosis_name
            FROM diagnoses_icd d JOIN admissions a
              ON d.subject_id = a.subject_id AND d.hadm_id = a.hadm_id
            LEFT JOIN d_icd_diagnoses x ON d.icd_code = x.icd_code AND d.icd_version = x.icd_version
            WHERE d.subject_id = :subject_id {admission_filter}
            ORDER BY d.hadm_id, d.seq_num, d.icd_version, d.icd_code
        """
    else:
        source_tables = ["radiology", "discharge"]
        where = "TRUE"
        if hadm_id is not None:
            where += " AND n.hadm_id = :hadm_id AND a.subject_id = n.subject_id"
        if note_id is not None:
            where += " AND n.note_id = :note_id"
        if concept is not None:
            where += " AND instr(lower(n.text), lower(:concept)) > 0"
        sql = f"""
            WITH notes AS ({NOTES_SQL})
            SELECT n.*, {LINK_STATUS} AS admission_link_status
            FROM notes n LEFT JOIN admissions a ON n.hadm_id = a.hadm_id
            WHERE {where}
            ORDER BY n.charttime DESC NULLS LAST, n.note_id
        """
    rows = query(sql + " LIMIT :fetch_limit OFFSET :offset", values)
    has_more = len(rows) > limit
    return {"subject_id": subject_id, "evidence_type": evidence_type, "source_tables": source_tables,
            "requested_hadm_id": hadm_id, "requested_note_id": note_id, "records": rows[:limit],
            "returned_count": min(len(rows), limit), "has_more": has_more,
            "next_offset": offset + limit if has_more else None}


@mcp.tool(description="Find candidate ICD diagnosis codes by disease name in the MIMIC diagnosis dictionary. All words must occur in the English title, in any order, case-insensitively. Use medical terms or retry with synonyms for everyday names and abbreviations. Searches ICD-9 and ICD-10 by default; optional icd_version selects 9 or 10. Returns stored codes, versions and full titles with pagination. Review titles and clarify the intended disease when needed, then pass a selected code and version to the cohort tools.")
def search_icd_codes(
    disease_name: str,
    icd_version: StrictInt | None = None,
    limit: StrictInt = 20,
    offset: StrictInt = 0,
) -> dict[str, Any]:
    if not isinstance(disease_name, str) or not disease_name.strip():
        raise InputError("disease_name must contain text.")
    disease_name = " ".join(disease_name.split())
    check_integer(limit, "limit", maximum=100)
    check_integer(offset, "offset", minimum=0, maximum=2**31 - 1)
    values = {"disease_name": disease_name, "fetch_limit": limit + 1, "offset": offset}
    filters = ["icd_version IN (9, 10)"]
    if icd_version is not None:
        check_integer(icd_version, "icd_version", minimum=9, maximum=10)
        values["icd_version"] = icd_version
        filters.append("icd_version = :icd_version")
    for i, word in enumerate(dict.fromkeys(disease_name.lower().split())):
        values[f"word_{i}"] = word
        filters.append(f"instr(lower(long_title), :word_{i}) > 0")
    rows = query(f"""
        SELECT icd_code, icd_version, long_title
        FROM d_icd_diagnoses
        WHERE {' AND '.join(filters)}
        ORDER BY CASE WHEN lower(long_title) = lower(:disease_name) THEN 0 ELSE 1 END,
                 icd_version, icd_code
        LIMIT :fetch_limit OFFSET :offset
    """, values)
    has_more = len(rows) > limit
    return {"disease_name": disease_name, "icd_version": icd_version,
            "source_tables": ["d_icd_diagnoses"], "codes": rows[:limit],
            "returned_count": min(len(rows), limit), "has_more": has_more,
            "next_offset": offset + limit if has_more else None}


def cohort_query(diagnosis_keyword=None, icd_code=None, icd_version=None, gender=None,
                 min_age=None, max_age=None, start_date=None, end_date=None):
    values, filters, diagnosis_filters = {}, [], []
    for name, value in [("diagnosis_keyword", diagnosis_keyword), ("icd_code", icd_code),
                        ("gender", gender), ("start_date", start_date), ("end_date", end_date)]:
        if value is not None and not isinstance(value, str):
            raise InputError(f"{name} must be text.")
    if diagnosis_keyword is not None:
        diagnosis_keyword = diagnosis_keyword.strip()
        if not diagnosis_keyword:
            raise InputError("diagnosis_keyword must contain text, or use null to omit it.")
        values["diagnosis_keyword"] = diagnosis_keyword
        diagnosis_filters.append("instr(lower(x.long_title), lower(:diagnosis_keyword)) > 0")
    if icd_code is not None:
        icd_code = icd_code.strip().upper().replace(".", "")
        if not re.fullmatch(r"[A-Z0-9]{1,7}", icd_code) or icd_version is None:
            raise InputError("icd_code must be an ICD code with icd_version set to 9 or 10.")
        values["icd_code"] = icd_code
        diagnosis_filters.append("d.icd_code = :icd_code")
    if icd_version is not None:
        check_integer(icd_version, "icd_version", minimum=9, maximum=10)
        values["icd_version"] = icd_version
        diagnosis_filters.append("d.icd_version = :icd_version")
    if diagnosis_filters:
        filters.append(f"""EXISTS (
            SELECT 1 FROM diagnoses_icd d
            LEFT JOIN d_icd_diagnoses x ON d.icd_code = x.icd_code AND d.icd_version = x.icd_version
            WHERE d.subject_id = a.subject_id AND d.hadm_id = a.hadm_id
              AND {' AND '.join(diagnosis_filters)}
        )""")
    if gender is not None:
        gender = gender.strip().upper()
        if gender not in {"F", "M"}:
            raise InputError("gender must be F or M.")
        values["gender"] = gender
        filters.append("p.gender = :gender")
    age = "p.anchor_age + year(a.admittime) - p.anchor_year"
    for name, value, operator in [("min_age", min_age, ">="), ("max_age", max_age, "<=")]:
        if value is not None:
            check_integer(value, name, minimum=0, maximum=120)
            values[name] = value
            filters.append(f"({age}) {operator} :{name}")
    if min_age is not None and max_age is not None and min_age > max_age:
        raise InputError("min_age must be on or below max_age.")
    for name, value, operator in [("start_date", start_date, ">="), ("end_date", end_date, "<=")]:
        if value is not None:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                raise InputError(f"{name} must use YYYY-MM-DD.")
            try:
                date.fromisoformat(value)
            except ValueError:
                raise InputError(f"{name} must be a valid calendar date in YYYY-MM-DD.") from None
            values[name] = value
            filters.append(f"CAST(a.admittime AS DATE) {operator} CAST(:{name} AS DATE)")
    if start_date and end_date and start_date > end_date:
        raise InputError("start_date must be on or before end_date.")
    where = " AND ".join(filters) or "TRUE"
    sql = f"""WITH cohort AS (
        SELECT a.subject_id, a.hadm_id, p.gender, p.anchor_age, p.anchor_year,
               {age} AS age_at_admission, p.anchor_age = 91 AS age_top_coded,
               a.admittime, a.dischtime, a.admission_type,
               CASE WHEN a.dischtime >= a.admittime
                    THEN (unix_timestamp(a.dischtime) - unix_timestamp(a.admittime)) / CAST(86400 AS DOUBLE)
                    ELSE NULL END AS length_of_stay_days
        FROM admissions a JOIN patients p ON a.subject_id = p.subject_id
        WHERE {where}
    )"""
    return sql, values


@mcp.tool(description=COHORT_GUIDANCE + "Find a research cohort, one row per matching admission, with patient and admission IDs. Filter by diagnosis dictionary wording (literal substring), exact ICD code plus version, F/M gender, approximate age at admission, or inclusive admission dates (YYYY-MM-DD). All filters apply to the same admission. Ages use anchor_age + admission year - anchor_year; age_top_coded marks patients whose anchor age was replaced with 91. Results are paginated; use the same filters with get_cohort_overview for full-cohort statistics.")
def search_cohort(
    diagnosis_keyword: str | None = None,
    icd_code: str | None = None,
    icd_version: StrictInt | None = None,
    gender: str | None = None,
    min_age: StrictInt | None = None,
    max_age: StrictInt | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    limit: StrictInt = 20,
    offset: StrictInt = 0,
) -> dict[str, Any]:
    check_integer(limit, "limit", maximum=100)
    check_integer(offset, "offset", minimum=0, maximum=2**31 - 1)
    sql, values = cohort_query(diagnosis_keyword, icd_code, icd_version, gender,
                               min_age, max_age, start_date, end_date)
    rows = query(sql + """
        SELECT * FROM cohort ORDER BY subject_id, hadm_id LIMIT :fetch_limit OFFSET :offset
    """, values | {"fetch_limit": limit + 1, "offset": offset})
    has_more = len(rows) > limit
    return {"filters": values, "admissions": rows[:limit], "returned_count": min(len(rows), limit),
            "has_more": has_more, "next_offset": offset + limit if has_more else None}


@mcp.tool(description=COHORT_GUIDANCE + "Summarize the entire research cohort using the same filters as search_cohort. Returns patient/admission counts, gender counts, approximate ages, length of stay in days, admission dates, top diagnoses and note availability. Missing or negative stays are excluded from stay statistics. Ages include the deidentified 91 age group. Dates filter admissions, not notes.")
def get_cohort_overview(
    diagnosis_keyword: str | None = None,
    icd_code: str | None = None,
    icd_version: StrictInt | None = None,
    gender: str | None = None,
    min_age: StrictInt | None = None,
    max_age: StrictInt | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict[str, Any]:
    sql, values = cohort_query(diagnosis_keyword, icd_code, icd_version, gender,
                               min_age, max_age, start_date, end_date)
    summary = query(sql + """
        SELECT count(DISTINCT subject_id) AS patient_count, count(*) AS admission_count,
               min(admittime) AS first_admission_date, max(admittime) AS last_admission_date,
               count(age_at_admission) AS admissions_with_age,
               min(age_at_admission) AS min_age_at_admission,
               max(age_at_admission) AS max_age_at_admission,
               avg(age_at_admission) AS mean_age_at_admission,
               count(DISTINCT CASE WHEN age_top_coded THEN subject_id END) AS age_top_coded_patient_count,
               count(length_of_stay_days) AS admissions_with_length_of_stay,
               min(length_of_stay_days) AS min_length_of_stay_days,
               max(length_of_stay_days) AS max_length_of_stay_days,
               avg(length_of_stay_days) AS mean_length_of_stay_days,
               median(length_of_stay_days) AS median_length_of_stay_days
        FROM cohort
    """, values)[0]
    for key in ["mean_age_at_admission", "min_length_of_stay_days", "max_length_of_stay_days",
                "mean_length_of_stay_days", "median_length_of_stay_days"]:
        if summary[key] is not None:
            summary[key] = float(summary[key])
    genders = query(sql + """
        SELECT gender, count(DISTINCT subject_id) AS patient_count
        FROM cohort GROUP BY gender ORDER BY gender NULLS LAST
    """, values)
    diagnoses = query(sql + """
        SELECT d.icd_code, d.icd_version, x.long_title AS diagnosis_name,
               count(DISTINCT d.subject_id) AS patient_count,
               count(DISTINCT d.hadm_id) AS admission_count
        FROM cohort c JOIN diagnoses_icd d ON c.subject_id = d.subject_id AND c.hadm_id = d.hadm_id
        LEFT JOIN d_icd_diagnoses x ON d.icd_code = x.icd_code AND d.icd_version = x.icd_version
        GROUP BY d.icd_code, d.icd_version, x.long_title
        ORDER BY patient_count DESC, admission_count DESC, d.icd_version, d.icd_code
        LIMIT 10
    """, values)
    note_groups = query(sql + """, notes AS (
        SELECT 'radiology' AS note_category, n.subject_id, n.hadm_id, n.charttime
        FROM radiology n JOIN cohort c ON n.subject_id = c.subject_id AND n.hadm_id = c.hadm_id
        UNION ALL
        SELECT 'discharge' AS note_category, n.subject_id, n.hadm_id, n.charttime
        FROM discharge n JOIN cohort c ON n.subject_id = c.subject_id AND n.hadm_id = c.hadm_id
    )
        SELECT note_category, count(*) AS note_count,
               count(DISTINCT subject_id) AS patient_count, count(DISTINCT hadm_id) AS admission_count,
               min(charttime) AS first_note_date, max(charttime) AS last_note_date
        FROM notes GROUP BY note_category ORDER BY note_category
    """, values)
    notes_by_type = {kind: {"note_count": 0, "patient_count": 0, "admission_count": 0,
                            "first_note_date": None, "last_note_date": None}
                     for kind in ("radiology", "discharge")}
    for group in note_groups:
        notes_by_type[group.pop("note_category")] = group
    return {"filters": values, **summary, "patients_by_gender": genders,
            "top_diagnoses": diagnoses, "notes_by_type": notes_by_type,
            "note_scope": "Notes linked to matching admissions by both subject_id and hadm_id."}


def comparison_rows(filters, diagnosis):
    allowed = {"diagnosis_keyword", "icd_code", "icd_version", "gender",
               "min_age", "max_age", "start_date", "end_date"}
    if not isinstance(filters, dict) or set(filters) - allowed:
        raise InputError("Cohort filters must use the same filter names as search_cohort.")
    sql, values = cohort_query(**filters)
    indicator = "NULL"
    if diagnosis is not None:
        target_sql, target_values = cohort_query(**diagnosis)
        target_sql = target_sql.replace("WITH cohort AS", ", target AS", 1)
        target_sql = re.sub(r":([a-z_]+)", r":target_\1", target_sql)
        sql += target_sql
        values.update({"target_" + key: value for key, value in target_values.items()})
        indicator = "EXISTS (SELECT 1 FROM target t WHERE t.subject_id = c.subject_id AND t.hadm_id = c.hadm_id)"
    rows = query(sql + f""", ranked AS (
        SELECT c.*, {indicator} AS diagnosis_present,
               count(*) OVER () AS matching_admission_count,
               row_number() OVER (PARTITION BY subject_id ORDER BY admittime NULLS LAST, hadm_id) AS rn
        FROM cohort c
    )
        SELECT * FROM ranked WHERE rn = 1 ORDER BY subject_id LIMIT 10001
    """, values)
    if len(rows) > 10000:
        raise InputError("A cohort exceeds 10,000 patients. Use narrower filters for this comparison.")
    return rows


def numeric_summary(values):
    if not values:
        return {"n": 0, "mean": None, "median": None, "min": None, "max": None, "std": None}
    ordered = sorted(values)
    n = len(values)
    mean = math.fsum(ordered) / n
    return {"n": n, "mean": mean, "median": (ordered[(n - 1) // 2] + ordered[n // 2]) / 2,
            "min": ordered[0], "max": ordered[-1],
            "std": math.sqrt(math.fsum((v - mean) ** 2 for v in ordered) / (n - 1)) if n > 1 else None}


@mcp.tool(description=COHORT_GUIDANCE + "Compare two cohorts using search_cohort filters. Metrics: age, length_of_stay, diagnosis_prevalence. For prevalence supply diagnosis with diagnosis_keyword or icd_code plus icd_version. Uses one earliest matching admission per patient, Welch's t-test for age, Mann-Whitney U for stay, and Fisher's exact test for prevalence. Overlapping patients suppress tests. Returns exploratory summaries, effect sizes, confidence intervals and Holm-adjusted p-values. Optional stratify_by=[age_band, gender] also standardizes to pooled common strata with support diagnostics; this is an association, not a causal estimate. Reproducibility includes analysis_id and input fingerprints; pass expected_analysis_id to reject changed inputs or plans.")
def compare_cohorts(
    cohort_a: dict[str, Any],
    cohort_b: dict[str, Any],
    metrics: list[str] | None = None,
    diagnosis: dict[str, Any] | None = None,
    stratify_by: list[str] | None = None,
    expected_analysis_id: str | None = None,
) -> dict[str, Any]:
    if stratify_by is not None and (not isinstance(stratify_by, list)
            or any(not isinstance(x, str) for x in stratify_by)
            or len(set(stratify_by)) != len(stratify_by)
            or set(stratify_by) - {"age_band", "gender"}):
        raise InputError("stratify_by may contain age_band and gender, once each.")
    if expected_analysis_id is not None and not re.fullmatch(r"[0-9a-f]{64}", expected_analysis_id):
        raise InputError("expected_analysis_id must be a prior 64-character analysis ID.")
    metrics = ["age", "length_of_stay"] if metrics is None else metrics
    if not metrics or len(set(metrics)) != len(metrics) or set(metrics) - {"age", "length_of_stay", "diagnosis_prevalence"}:
        raise InputError("Choose distinct metrics from age, length_of_stay and diagnosis_prevalence.")
    if "diagnosis_prevalence" in metrics:
        if not isinstance(diagnosis, dict) or set(diagnosis) - {"diagnosis_keyword", "icd_code", "icd_version"}:
            raise InputError("diagnosis must contain diagnosis_keyword or icd_code with icd_version.")
        if not (diagnosis.get("diagnosis_keyword") or diagnosis.get("icd_code")):
            raise InputError("Specify the diagnosis whose prevalence should be compared.")
        cohort_query(**diagnosis)
    elif diagnosis is not None:
        raise InputError("diagnosis is only used with diagnosis_prevalence.")
    for filters in (cohort_a, cohort_b):
        allowed = {"diagnosis_keyword", "icd_code", "icd_version", "gender",
                   "min_age", "max_age", "start_date", "end_date"}
        if not isinstance(filters, dict) or set(filters) - allowed:
            raise InputError("Use search_cohort filter names in cohort_a and cohort_b.")
        cohort_query(**filters)
    groups = [comparison_rows(filters, diagnosis) for filters in (cohort_a, cohort_b)]
    overlap = len({r["subject_id"] for r in groups[0]} & {r["subject_id"] for r in groups[1]})
    results = {}
    for metric in metrics:
        item = {"test": None, "p_value": None, "p_value_adjusted": None,
                "significant": None, "status": "ok"}
        if metric == "diagnosis_prevalence":
            counts = [sum(bool(r["diagnosis_present"]) for r in group) for group in groups]
            for label, group, count in zip(("cohort_a", "cohort_b"), groups, counts):
                item[label] = {"n": len(group), "positive": count,
                               "proportion": count / len(group) if group else None}
            if all(groups):
                item["difference_a_minus_b"] = counts[0] / len(groups[0]) - counts[1] / len(groups[1])
            if overlap:
                item["status"] = "overlapping_patients"
            elif not all(groups):
                item["status"] = "insufficient_data"
            else:
                table = [[count, len(group) - count] for count, group in zip(counts, groups)]
                item.update(test="Fisher exact (two-sided)", p_value=float(stats.fisher_exact(table).pvalue))
        else:
            column = "age_at_admission" if metric == "age" else "length_of_stay_days"
            values = [sorted(float(r[column]) for r in group if r[column] is not None
                       and math.isfinite(float(r[column]))) for group in groups]
            item["cohort_a"], item["cohort_b"] = [numeric_summary(v) for v in values]
            item["unit"] = "years" if metric == "age" else "days"
            item["missing_a"], item["missing_b"] = [len(g) - len(v) for g, v in zip(groups, values)]
            if all(values):
                item["mean_difference_a_minus_b"] = item["cohort_a"]["mean"] - item["cohort_b"]["mean"]
            if overlap:
                item["status"] = "overlapping_patients"
            elif min(map(len, values)) < 2:
                item["status"] = "insufficient_data"
            elif metric == "age" and all(len(set(v)) == 1 for v in values):
                item["status"] = "zero_variance"
            elif metric == "age":
                test = stats.ttest_ind(*values, equal_var=False)
                interval = test.confidence_interval(confidence_level=0.95)
                item.update(test="Welch t-test (two-sided)", p_value=float(test.pvalue),
                            mean_difference_ci95=[float(interval.low), float(interval.high)])
            else:
                test = stats.mannwhitneyu(*values, alternative="two-sided", method="auto")
                item.update(test="Mann-Whitney U (two-sided)", p_value=float(test.pvalue))
        results[metric] = item
    tested = sorted((r for r in results.values() if r["p_value"] is not None), key=lambda r: r["p_value"])
    adjusted = 0.0
    for i, item in enumerate(tested):
        adjusted = min(1.0, max(adjusted, (len(tested) - i) * item["p_value"]))
        item.update(p_value_adjusted=adjusted, significant=adjusted < 0.05)
        item["interpretation"] = ("Exploratory difference detected after Holm adjustment." if adjusted < 0.05
                                  else "No difference detected at the 0.05 Holm-adjusted threshold.")
    for item in results.values():
        if item["p_value"] is None:
            item["interpretation"] = "Descriptive results only: " + item["status"].replace("_", " ") + "."
    output = {"cohort_a_filters": cohort_a, "cohort_b_filters": cohort_b, "diagnosis": diagnosis,
            "analysis_unit": "One earliest matching admission per patient in each cohort.",
            "cohort_a_patient_count": len(groups[0]), "cohort_b_patient_count": len(groups[1]),
            "cohort_a_admission_count": groups[0][0]["matching_admission_count"] if groups[0] else 0,
            "cohort_b_admission_count": groups[1][0]["matching_admission_count"] if groups[1] else 0,
            "overlapping_patient_count": overlap,
            "age_top_coded_patient_counts": [sum(bool(r["age_top_coded"]) for r in group) for group in groups],
            "results": results, "multiple_testing": "Holm adjustment across the tests returned in this call.",
            "limitations": "Primary tests are unadjusted for confounding. Optional standardized_analysis accounts only for its listed strata. MIMIC dates are shifted and ages over 89 are top-coded. Prevalence uses recorded diagnoses in the selected admission; missing codes do not establish absence of disease."}
    return add_analysis_details(groups, output, [cohort_query(**f)[1] for f in (cohort_a, cohort_b)],
                                stratify_by, expected_analysis_id)


@mcp.tool(description="Search one patient's notes by meaning. method=auto selects hybrid when local medical models are configured, otherwise the Databricks vector index. Hybrid searches the patient's current source notes with BM25, medical embeddings and a medical reranker, then returns original text and the matching passage. Optional note_type, verified hadm_id, top_k, offset and max_chars. Preserve negative and uncertain findings when explaining evidence; relevance scores are not probabilities or diagnoses. For another page keep the query and filters unchanged and pass expected_search_id for hybrid search. Candidate retrieval cannot establish absence of disease or exhaustively prove a negative finding.")
def search_notes_semantic(
    subject_id: StrictInt,
    query: str,
    note_type: str | None = None,
    hadm_id: StrictInt | None = None,
    top_k: StrictInt = 10,
    offset: StrictInt = 0,
    method: str = "auto",
    max_chars: StrictInt | None = None,
    expected_search_id: str | None = None,
) -> dict[str, Any]:
    check_integer(subject_id, "subject_id")
    check_integer(top_k, "top_k", maximum=100)
    check_integer(offset, "offset", minimum=0, maximum=9999)
    if not query.strip():
        raise InputError("query must contain text.")
    if len(query)>2000:
        raise InputError("Keep the search question within 2,000 characters.")
    if method not in {"auto", "hybrid", "vector"}:
        raise InputError("method must be auto, hybrid or vector.")
    if max_chars is not None:
        check_integer(max_chars,"max_chars")
    if expected_search_id is not None and not re.fullmatch(r"[0-9a-f]{64}",expected_search_id):
        raise InputError("expected_search_id must be a prior 64-character search ID.")
    filters = {"subject_id": subject_id}
    if hadm_id is not None:
        check_integer(hadm_id, "hadm_id")
        filters["hadm_id"] = hadm_id
    if note_type is not None:
        note_type = note_type.strip().lower()
        if note_type not in {"radiology", "discharge"}:
            raise InputError("note_type must be radiology or discharge.")
        filters["note_category"] = note_type
    if method == "auto":
        method = "hybrid" if os.environ.get("MCP_RETRIEVAL_MODEL_DIR") else "vector"
    if method == "hybrid":
        return hybrid_notes(subject_id,query.strip(),filters,top_k,offset,max_chars,expected_search_id)
    if expected_search_id is not None or max_chars is not None:
        raise InputError("expected_search_id and max_chars are supported by hybrid search. Select method=hybrid.")
    index_name = os.environ.get("DATABRICKS_VECTOR_INDEX")
    if not index_name:
        raise RuntimeError("Set DATABRICKS_VECTOR_INDEX and run scripts/build_note_index.py before semantic search.")
    api = workspace().vector_search_indexes
    columns = ["note_id", "subject_id", "hadm_id", "note_category", "chunk_text", "text_sha256"]
    response = api.query_index(index_name, columns, query_text=query.strip(),
                               query_type="ANN", filters_json=json.dumps(filters), num_results=10000)
    matches, chunk_count, tokens = {}, 0, set()
    while True:
        names = [c.name for c in response.manifest.columns]
        for row in response.result.data_array or []:
            result = dict(zip(names, row))
            if any(result.get(key) != value for key, value in filters.items()):
                raise RuntimeError("Vector index returned records outside the requested patient or admission.")
            score = float(result["score"])
            if not math.isfinite(score):
                raise RuntimeError("Vector index returned an invalid similarity score.")
            key = (result["note_category"], result["note_id"])
            if key not in matches or score > matches[key]["score"]:
                matches[key] = result | {"score": score}
            chunk_count += 1
        token = response.next_page_token
        if not token:
            break
        if token in tokens:
            raise RuntimeError("Vector index repeated a page token.")
        tokens.add(token)
        response = api.query_next_page(index_name, page_token=token)
    ranked = sorted(matches.values(), key=lambda r: (-r["score"], r["note_category"], r["note_id"]))
    page = ranked[offset:offset + top_k]
    notes = []
    for match in page:
        evidence = get_evidence(subject_id, "notes", hadm_id=hadm_id, note_id=match["note_id"], limit=2)
        originals = [r for r in evidence["records"] if r["note_category"] == match["note_category"]]
        if len(originals) != 1:
            raise RuntimeError("An indexed note no longer matches the source. Refresh the note index.")
        note = originals[0]
        text = note.get("text") or ""
        if hashlib.sha256(text.encode()).hexdigest() != match["text_sha256"]:
            raise RuntimeError("An indexed note has changed. Refresh the note index before searching again.")
        passage = match["chunk_text"]
        if not isinstance(passage, str) or not passage or passage not in text:
            raise RuntimeError("An indexed passage does not match the original note. Refresh the note index.")
        notes.append(note | {"similarity_score": match["score"], "matching_chunk": passage})
    has_more = offset + len(notes) < len(ranked)
    return {"subject_id": subject_id, "query": query.strip(), "notes": notes, "returned_count": len(notes),
            "has_more": has_more, "next_offset": offset + len(notes) if has_more else None,
            "index_name": index_name, "candidate_chunks": chunk_count, "search_truncated": chunk_count >= 10000,
            "search_scope": "Indexed notes only; the best 10,000 matching chunks are considered. Refresh after source changes."}


def hybrid_notes(subject_id, question, filters, top_k, offset, max_chars, expected_search_id):
    from .retrieval import patient_search, MODEL_REVISIONS, SEARCH_CONFIG
    conditions = []
    if "hadm_id" in filters:
        conditions.append("n.hadm_id = :hadm_id AND a.subject_id = n.subject_id")
    if "note_category" in filters:
        conditions.append("n.note_category = :note_category")
    where = " AND ".join(conditions) or "TRUE"
    rows = query(f"""
        WITH notes AS ({NOTES_SQL})
        SELECT n.*, {LINK_STATUS} AS admission_link_status
        FROM notes n LEFT JOIN admissions a ON n.hadm_id = a.hadm_id
        WHERE {where} ORDER BY n.note_category, n.note_id LIMIT 5001
    """,filters)
    if len(rows)>5000 or sum(len(r.get("text") or "") for r in rows)>10_000_000:
        raise InputError("This patient scope exceeds the local search budget. Choose one admission or note type.")
    if any(any(row.get(k)!=v for k,v in filters.items()) for row in rows):
        raise RuntimeError("The source returned notes outside the requested patient scope.")
    if len({(r['note_category'],r['note_id']) for r in rows})!=len(rows):
        raise RuntimeError("Duplicate note identifiers in the source; repair them before searching.")
    scope_hash=hashlib.sha256(json.dumps({"question":question,"filters":filters,"rows":rows,
        "models":MODEL_REVISIONS,"search_config":SEARCH_CONFIG},
        sort_keys=True,separators=(",",":"),default=str).encode()).hexdigest()
    if expected_search_id is not None and scope_hash!=expected_search_id:
        raise InputError("The source or search changed. Start at offset 0 without expected_search_id.")
    matches,metadata = patient_search(rows,question) if rows else ([],{"method":"hybrid","source_notes":0,"source_chunks":0})
    notes=[];characters=0
    for match in matches[offset:offset+top_k]:
        note=rows[match['document']]
        text=note.get('text') or ''
        if text[match['chunk_start']:match['chunk_end']]!=match['matching_chunk']:
            raise RuntimeError("The returned passage does not match the original note.")
        if max_chars is not None and notes and characters+len(text)>max_chars:
            break
        notes.append(note|{key:value for key,value in match.items() if key!='document'})
        characters+=len(text)
    has_more=offset+len(notes)<len(matches)
    return {"subject_id":subject_id,"query":question,"method":"hybrid","notes":notes,
            "returned_count":len(notes),"has_more":has_more,"next_offset":offset+len(notes) if has_more else None,
            "search_id":scope_hash,"retrieval":metadata,"returned_chars":characters,"max_chars":max_chars,
            "max_chars_exceeded":max_chars is not None and characters>max_chars,
            "search_scope":"All notes in the requested patient scope feed retrieval; the candidate passage budget limits ranking. Original text is returned whole.",
            "interpretation":"These are ranked candidate passages, including possible negative or uncertain findings. Inspect the original wording before making a claim."}


mcp.configure(local_workspace, query, lambda name, arguments: cohort_populations(name, arguments))


def cohort_populations(name, arguments):
    fields = {"diagnosis_keyword", "icd_code", "icd_version", "gender", "min_age", "max_age", "start_date", "end_date"}
    filters = [arguments["cohort_a"], arguments["cohort_b"]] if name == "compare_cohorts" else [
        {key: value for key, value in arguments.items() if key in fields}]
    populations = []
    for selected in filters:
        if not isinstance(selected, dict) or set(selected) - fields:
            raise InputError("Use search_cohort filter names in cohort_a and cohort_b.")
        sql, values = cohort_query(**selected)
        rows = query(sql + " SELECT DISTINCT subject_id FROM cohort ORDER BY subject_id LIMIT 500001", values)
        if len(rows) > 500000:
            raise InputError("The privacy check supports up to 500,000 patients. Narrow the cohort.")
        populations.append({row["subject_id"] for row in rows})
    return populations


if __name__ == "__main__":
    mcp.run(transport=os.environ.get("MCP_TRANSPORT", "stdio"))
