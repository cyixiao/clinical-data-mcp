"""Tool accuracy: fixed-parameter tool calls vs independent reference SQL.

Each case: a deterministic patient-selection query (applied within the held-out or development pool),
tool arguments, and a check that compares the tool output with reference SQL written from the tool
specification (docs/tools.md), not copied from the tool implementation. Reviewed independently by a second
team member; the checks below include the changes from that review (multi-page N1, every note category in the
overview, no tests for overlapping cohorts, missing-age suppression).
"""
import hashlib
import math

from scipy import stats

from lib.common import page_all, call_tool, sql, ts


# ---------------------------------------------------------------- helpers
def pr(expected, returned):
    """Precision / recall on keys; None when a denominator is zero (reported as not applicable)."""
    exp, got = list(expected), list(returned)
    hits = len(set(exp) & set(got))
    return {"precision": hits / len(set(got)) if got else None, "recall": hits / len(set(exp)) if exp else None,
            "expected_n": len(exp), "returned_n": len(got), "duplicates_returned": len(got) - len(set(got)),
            "exact_set": set(exp) == set(got) and len(got) == len(set(got)), "exact_order": exp == got}


def close(a, b, rel=1e-9, abs_=1e-12):
    if a is None or b is None:
        return a is None and b is None
    return math.isclose(float(a), float(b), rel_tol=rel, abs_tol=abs_)


def notes_ref(subject_id, cond="TRUE", tables=("radiology", "discharge"), params=None):
    union = " UNION ALL ".join(f"SELECT note_id, charttime, subject_id, hadm_id, text FROM {t} WHERE subject_id = :subject_id" for t in tables)
    rows = sql(f"SELECT note_id FROM ({union}) n WHERE {cond} ORDER BY charttime DESC, note_id", {"subject_id": subject_id, **(params or {})})
    return [r["note_id"] for r in rows]


def check_notes(state, args, expected_ids, page_size=20, ordered=True):
    rows, pages, lat, err = page_all("search_patient_notes", args, "notes", state, size=page_size)
    got = [r["note_id"] for r in rows]
    m = pr(expected_ids, got)
    passed = err is None and (m["exact_order"] if ordered else m["exact_set"])
    return {"passed": passed, **m, "pages": pages, "latencies_ms": lat, "error": err}


# ---------------------------------------------------------------- overview reference (independent formulation)
NOTE_CATEGORIES = {"radiology", "discharge"}

def overview_ref(subject_id, hadm_id=None):
    p = {"subject_id": subject_id}
    adm = {int(r["hadm_id"]): r for r in sql("SELECT hadm_id, admittime, dischtime FROM admissions WHERE subject_id = :subject_id", p)}
    dx = {}
    for r in sql("SELECT hadm_id, seq_num, icd_code, icd_version FROM diagnoses_icd WHERE subject_id = :subject_id", p):
        dx.setdefault(int(r["hadm_id"]), set()).add((int(r["seq_num"]), r["icd_code"], int(r["icd_version"])))
    notes = sql("""SELECT 'radiology' AS cat, note_id, hadm_id, charttime FROM radiology WHERE subject_id = :subject_id
                   UNION ALL SELECT 'discharge', note_id, hadm_id, charttime FROM discharge WHERE subject_id = :subject_id""", p)
    verified, inferred, ambiguous, unlinked = {}, {}, 0, 0
    for n in notes:
        t = ts(n["charttime"])
        if n["hadm_id"] is not None:
            h = int(n["hadm_id"])
            if h in adm:  # admission belongs to this patient (admissions filtered by subject)
                verified.setdefault((h, n["cat"]), []).append(t)
            else:
                unlinked += 1  # unmatched admission ID, or admission of another patient
            continue
        cands = [h for h, a in adm.items() if ts(a["admittime"]) <= t <= ts(a["dischtime"])]
        if len(cands) == 1:
            inferred.setdefault((cands[0], n["cat"]), []).append(t)
        elif len(cands) > 1:
            ambiguous += 1
        else:
            unlinked += 1
    if hadm_id is not None:
        adm = {h: a for h, a in adm.items() if h == hadm_id}
        ambiguous = unlinked = 0
    summary = lambda d: {k: (len(v), min(v), max(v)) for k, v in d.items() if k[0] in adm}  # noqa: E731
    return {"admissions": set(adm), "diagnoses": {h: dx.get(h, set()) for h in adm},
            "verified": summary(verified), "inferred": summary(inferred), "ambiguous": ambiguous, "unlinked": unlinked}


def check_overview(state, subject_id, hadm_id=None, expect_patient=True):
    args = {"subject_id": subject_id, **({"hadm_id": hadm_id} if hadm_id is not None else {})}
    out, err, ms = call_tool("get_patient_overview", args, state)
    if err:
        return {"passed": False, "error": out, "latencies_ms": [ms]}
    ref = overview_ref(subject_id, hadm_id)
    got_adm = {a["hadm_id"] for a in out["admissions"]}
    problems = []
    if got_adm != ref["admissions"]:
        problems.append("admissions")
    for a in out["admissions"]:
        h = a["hadm_id"]
        if {(d["seq_num"], d["icd_code"], d["icd_version"]) for d in a["diagnoses"]} != ref["diagnoses"].get(h, set()):
            problems.append(f"diagnoses:{h % 1000}")
        groups = a.get("notes_by_type") or {}
        for cat in NOTE_CATEGORIES | set(groups):
            g = groups.get(cat)
            if g is None:
                problems.append(f"missing_category:{cat}")
                continue
            for kind, suffix in (("verified", ""), ("inferred", "_inferred")):
                n, lo, hi = ref[kind].get((h, cat), (0, None, None))
                if (g.get("note_count" + suffix), ts(g.get("first_note_date" + suffix)), ts(g.get("last_note_date" + suffix))) != (n, lo, hi):
                    problems.append(f"{kind}:{cat}")
    amb = sum(g["note_count"] for g in out["ambiguous_notes"])
    unl = sum(g["note_count"] for g in out["unlinked_notes"])
    if amb != ref["ambiguous"]:
        problems.append("ambiguous")
    if unl != ref["unlinked"]:
        problems.append("unlinked")
    if out["patient_record_available"] != expect_patient:
        problems.append("patient_record_available")
    detail = {"admissions": len(ref["admissions"]), "diagnoses": sum(map(len, ref["diagnoses"].values())),
              "verified_notes": sum(v[0] for v in ref["verified"].values()), "inferred_notes": sum(v[0] for v in ref["inferred"].values()),
              "ambiguous_notes": ref["ambiguous"], "unlinked_notes": ref["unlinked"]}
    return {"passed": not problems, "mismatches": sorted(set(problems)), "reference_counts": detail, "latencies_ms": [ms]}


# ---------------------------------------------------------------- cohort reference
def cohort_where(f):
    cond, p = [], {}
    dx = []
    if "icd_code" in f:
        dx += ["d.icd_code = :icd_code", "d.icd_version = :icd_version"]
        p.update(icd_code=f["icd_code"], icd_version=f["icd_version"])
    if "diagnosis_keyword" in f:
        dx.append("instr(lower(x.long_title), lower(:kw)) > 0")
        p["kw"] = f["diagnosis_keyword"]
    if dx:
        cond.append("EXISTS (SELECT 1 FROM diagnoses_icd d JOIN d_icd_diagnoses x ON d.icd_code = x.icd_code AND d.icd_version = x.icd_version "
                    "WHERE d.subject_id = a.subject_id AND d.hadm_id = a.hadm_id AND " + " AND ".join(dx) + ")")
    if "gender" in f:
        cond.append("p.gender = :gender"); p["gender"] = f["gender"]
    age = "(p.anchor_age + year(a.admittime) - p.anchor_year)"
    if "min_age" in f:
        cond.append(f"{age} >= :min_age"); p["min_age"] = f["min_age"]
    if "max_age" in f:
        cond.append(f"{age} <= :max_age"); p["max_age"] = f["max_age"]
    if "start_date" in f:
        cond.append("to_date(a.admittime) >= to_date(:start_date)"); p["start_date"] = f["start_date"]
    if "end_date" in f:
        cond.append("to_date(a.admittime) <= to_date(:end_date)"); p["end_date"] = f["end_date"]
    body = (f"SELECT a.subject_id, a.hadm_id, a.admittime, p.gender, p.anchor_age, {age} AS age, "
            "CASE WHEN a.dischtime >= a.admittime THEN (unix_timestamp(a.dischtime) - unix_timestamp(a.admittime)) / CAST(86400 AS DOUBLE) END AS los "
            "FROM admissions a JOIN patients p ON a.subject_id = p.subject_id WHERE " + (" AND ".join(cond) or "TRUE"))
    return body, p


def first_admissions(f, diagnosis=None):
    body, p = cohort_where(f)
    flag = "NULL"
    if diagnosis:
        flag = ("EXISTS (SELECT 1 FROM diagnoses_icd t WHERE t.subject_id = c.subject_id AND t.hadm_id = c.hadm_id "
                "AND t.icd_code = :t_code AND t.icd_version = :t_version)")
        p.update(t_code=diagnosis["icd_code"], t_version=diagnosis["icd_version"])
    rows = sql(f"""SELECT * FROM (SELECT c.*, {flag} AS has_dx, row_number() OVER (PARTITION BY subject_id ORDER BY admittime, hadm_id) AS rn
                   FROM ({body}) c) WHERE rn = 1""", p)
    return rows


def suppressed_check(tool, args):
    def check(state, params):
        out, err, ms = call_tool(tool, args(params), state)
        ok = not err and out.get("status") == "suppressed"
        return {"passed": ok, "expected": "suppressed", "got_status": out.get("status") if not err else "error", "latencies_ms": [ms]}
    return check


# ---------------------------------------------------------------- case checks
def n1(state, p):
    expected = notes_ref(p["subject_id"])
    result = check_notes(state, {"subject_id": p["subject_id"]}, expected)
    result["expected_pages"] = math.ceil(len(expected) / 20)
    result["passed"] = result["passed"] and result["pages"] >= 3 and result["pages"] == result["expected_pages"]
    return result


def n2(state, p):
    args = {"subject_id": p["subject_id"], "note_type": "discharge", "start_date": p["start_date"], "end_date": p["end_date"]}
    exp = notes_ref(p["subject_id"], "to_date(charttime) BETWEEN to_date(:s) AND to_date(:e)", ("discharge",), {"s": p["start_date"], "e": p["end_date"]})
    return check_notes(state, args, exp)


def n3(state, p):
    return check_notes(state, {"subject_id": p["subject_id"], "keyword": "effusion"},
                       notes_ref(p["subject_id"], "instr(lower(text), 'effusion') > 0"))


def n4(state, p):
    exp = notes_ref(p["subject_id"], "hadm_id = :h AND EXISTS (SELECT 1 FROM admissions a WHERE a.hadm_id = n.hadm_id AND a.subject_id = n.subject_id)", params={"h": int(p["hadm_id"])})
    return check_notes(state, {"subject_id": p["subject_id"], "hadm_id": int(p["hadm_id"])}, exp)


def n_empty(keyword=None):
    def check(state, p):
        args = {"subject_id": p["subject_id"], **({"keyword": keyword} if keyword else {})}
        return check_notes(state, args, [])
    return check


def e1(state, p):
    exp = [(int(r["seq_num"]), r["icd_code"], int(r["icd_version"])) for r in sql(
        "SELECT seq_num, icd_code, icd_version FROM diagnoses_icd WHERE subject_id = :s AND hadm_id = :h", {"s": p["subject_id"], "h": int(p["hadm_id"])})]
    rows, pages, lat, err = page_all("get_evidence", {"subject_id": p["subject_id"], "evidence_type": "diagnoses", "hadm_id": int(p["hadm_id"])}, "records", state)
    m = pr(exp, [(r["seq_num"], r["icd_code"], r["icd_version"]) for r in rows])
    return {"passed": err is None and m["exact_set"], **m, "pages": pages, "latencies_ms": lat, "error": err}


def e2(state, p):
    exp = notes_ref(p["subject_id"], "instr(lower(text), 'pneumonia') > 0")
    rows, pages, lat, err = page_all("get_evidence", {"subject_id": p["subject_id"], "evidence_type": "notes", "concept": "pneumonia"}, "records", state, size=20)
    m = pr(exp, [r["note_id"] for r in rows])
    return {"passed": err is None and m["exact_order"], **m, "pages": pages, "latencies_ms": lat, "error": err}


def e3(state, p):
    out, err, ms = call_tool("get_evidence", {"subject_id": p["subject_id"], "evidence_type": "notes", "note_id": p["note_id"]}, state)
    src = sql("SELECT sha2(text, 256) AS h FROM discharge WHERE note_id = :n", {"n": p["note_id"]})[0]["h"]
    got = [hashlib.sha256((r.get("text") or "").encode()).hexdigest() for r in out.get("records", [])] if not err else []
    return {"passed": got == [src], "expected_n": 1, "returned_n": len(got), "text_sha256_match": got == [src], "latencies_ms": [ms]}


def e_foreign(evidence_type):
    def check(state, p):
        out, err, ms = call_tool("get_evidence", {"subject_id": p["subject_id"], "evidence_type": evidence_type, "hadm_id": int(p["foreign_hadm_id"])}, state)
        return {"passed": not err and out["records"] == [], "expected_n": 0, "returned_n": len(out.get("records", [])) if not err else None,
                "note": "admission belongs to a different patient; nothing may be returned", "latencies_ms": [ms]}
    return check


def icd_check(name, version=None, exact_first=False):
    def check(state, p):
        words = list(dict.fromkeys(name.lower().split()))
        cond = " AND ".join(f"instr(lower(long_title), :w{i}) > 0" for i in range(len(words)))
        params = {f"w{i}": w for i, w in enumerate(words)}
        if version:
            cond += " AND icd_version = :v"; params["v"] = version
        exp = [(r["icd_code"], int(r["icd_version"])) for r in sql(f"SELECT icd_code, icd_version FROM d_icd_diagnoses WHERE {cond}", params)]
        args = {"disease_name": name, **({"icd_version": version} if version else {})}
        rows, pages, lat, err = page_all("search_icd_codes", args, "codes", state)
        m = pr(exp, [(r["icd_code"], r["icd_version"]) for r in rows])
        ok = err is None and m["exact_set"]
        if exact_first:
            ok = ok and bool(rows) and rows[0]["long_title"].lower() == name.lower()
        return {"passed": ok, **m, "pages": pages, "latencies_ms": lat, "error": err}
    return check


def cohort_overview_check(filters, top_coded=False):
    def check(state, p):
        body, params = cohort_where(filters)
        r = sql(f"""SELECT count(DISTINCT subject_id) AS pts, count(*) AS adm, avg(age) AS mean_age, avg(los) AS mean_los, count(los) AS n_los, count(age) AS n_age,
                    count(DISTINCT CASE WHEN anchor_age = 91 THEN subject_id END) AS top_coded FROM ({body})""", params)[0]
        g = {x["gender"]: int(x["n"]) for x in sql(f"SELECT gender, count(DISTINCT subject_id) AS n FROM ({body}) GROUP BY gender", params)}
        pts, adm, n_los, n_age, top = int(r["pts"]), int(r["adm"]), int(r["n_los"]), int(r["n_age"]), int(r["top_coded"])
        # Expected disclosure behaviour (documented rule): a count between 1 and 10, or its complement, hides the related statistics.
        small = lambda x: 0 < x < MIN_CELL  # noqa: E731
        stay_hidden = small(n_los) or small(adm - n_los)
        age_hidden = small(top) or small(pts - top) or small(n_age) or small(adm - n_age)
        gender_hidden = any(small(v) or small(pts - v) for v in g.values())
        out, err, ms = call_tool("get_cohort_overview", filters, state)
        if err:
            return {"passed": False, "error": out, "latencies_ms": [ms]}
        checks = {"patient_count": out["patient_count"] == pts, "admission_count": out["admission_count"] == adm,
                  "mean_age": out["mean_age_at_admission"] is None if age_hidden else close(out["mean_age_at_admission"], r["mean_age"]),
                  "mean_los": out["mean_length_of_stay_days"] is None if stay_hidden else close(out["mean_length_of_stay_days"], r["mean_los"]),
                  "gender_counts": (out["patients_by_gender"].get("status") == "suppressed") if gender_hidden
                                   else {x["gender"]: x["patient_count"] for x in out["patients_by_gender"]} == g}
        if top_coded:
            checks["top_coded"] = isinstance(out["age_top_coded_patient_count"], str) if age_hidden else out["age_top_coded_patient_count"] == top
        return {"passed": all(checks.values()), "checks": checks, "expected_n": pts, "latencies_ms": [ms],
                "expected_disclosure": {"stay_statistics_hidden": stay_hidden, "age_statistics_hidden": age_hidden, "gender_hidden": gender_hidden},
                "admissions_missing_age": adm - n_age}
    return check


def search_cohort_check(f):
    def check(state, p):
        return _search_cohort(state, f)
    return check


def _search_cohort(state, f):
    body, params = cohort_where(f)
    ref = sql(f"SELECT subject_id, hadm_id, age, los FROM ({body}) ORDER BY subject_id, hadm_id", params)
    rows, pages, lat, err = page_all("search_cohort", f, "admissions", state)
    m = pr([(int(r["subject_id"]), int(r["hadm_id"])) for r in ref], [(r["subject_id"], r["hadm_id"]) for r in rows])
    fields_ok = len(rows) == len(ref) and all(int(a["age_at_admission"]) == int(b["age"]) and close(a["length_of_stay_days"], b["los"])
                                             for a, b in zip(rows, ref))
    return {"passed": err is None and m["exact_order"] and fields_ok, **m, "age_and_stay_match": fields_ok, "pages": pages, "latencies_ms": lat, "error": err}


# Overlapping cohorts may report descriptive values (means, differences, effect point estimates) but no inference
TEST_KEYS = {"p_value", "p_value_adjusted", "test", "statistic", "significant"}


def _has_test_output(value):
    """True if a test, p-value, significance flag, or confidence interval appears anywhere in a comparison result."""
    if isinstance(value, dict):
        for k, v in value.items():
            if v is None:
                continue
            if k in TEST_KEYS or "ci95" in k:
                return True
            if _has_test_output(v):
                return True
        return False
    if isinstance(value, list):
        return any(_has_test_output(v) for v in value)
    return False


def compare_check(fa, fb, metrics, diagnosis=None, expect_overlap=False):
    def check(state, p):
        ra, rb = first_admissions(fa, diagnosis), first_admissions(fb, diagnosis)
        args = {"cohort_a": fa, "cohort_b": fb, "metrics": metrics, **({"diagnosis": diagnosis} if diagnosis else {})}
        out, err, ms = call_tool("compare_cohorts", args, state)
        if err:
            return {"passed": False, "error": out, "latencies_ms": [ms]}
        overlap = len({r["subject_id"] for r in ra} & {r["subject_id"] for r in rb})
        checks = {"n_a": out["cohort_a_patient_count"] == len(ra), "n_b": out["cohort_b_patient_count"] == len(rb),
                  "overlap": out["overlapping_patient_count"] == overlap}
        if expect_overlap:
            results = out.get("results") or {}
            checks["status"] = overlap > 0 and bool(results) and all(v.get("status") in {"overlapping_patients", "suppressed"} for v in results.values())
            checks["no_inferential_output"] = not any(_has_test_output(v) for v in results.values())
        else:
            ages = [[float(r["age"]) for r in g] for g in (ra, rb)]
            los = [[float(r["los"]) for r in g if r["los"] is not None] for g in (ra, rb)]
            res = out["results"]
            if "age" in metrics:
                t = stats.ttest_ind(*ages, equal_var=False)
                checks["age_mean_a"] = close(res["age"]["cohort_a"]["mean"], sum(ages[0]) / len(ages[0]))
                checks["age_welch_p"] = close(res["age"]["p_value"], t.pvalue, rel=1e-7)
            if "length_of_stay" in metrics:
                u = stats.mannwhitneyu(*los, alternative="two-sided", method="auto")
                checks["los_mwu_p"] = close(res["length_of_stay"]["p_value"], u.pvalue, rel=1e-7)
            if "diagnosis_prevalence" in metrics:
                pos = [sum(r["has_dx"] == "true" for r in g) for g in (ra, rb)]
                fe = stats.fisher_exact([[pos[0], len(ra) - pos[0]], [pos[1], len(rb) - pos[1]]])
                checks["prev_pos_a"] = res["diagnosis_prevalence"]["cohort_a"]["positive"] == pos[0]
                checks["prev_pos_b"] = res["diagnosis_prevalence"]["cohort_b"]["positive"] == pos[1]
                checks["fisher_p"] = close(res["diagnosis_prevalence"]["p_value"], fe.pvalue, rel=1e-7)
        return {"passed": all(checks.values()), "checks": checks, "expected_n": len(ra) + len(rb), "latencies_ms": [ms]}
    return check


# ---------------------------------------------------------------- cases
NOTE_COUNTS = """SELECT subject_id, count(*) AS n FROM (SELECT subject_id FROM radiology UNION ALL SELECT subject_id FROM discharge) GROUP BY subject_id"""
INFERRED = """SELECT n.subject_id, n.note_id, min(a.hadm_id) AS hadm_id, count(DISTINCT a.hadm_id) AS k FROM radiology n
              JOIN admissions a ON n.subject_id = a.subject_id AND n.charttime >= a.admittime AND n.charttime <= a.dischtime
              WHERE n.hadm_id IS NULL GROUP BY n.subject_id, n.note_id"""
MIN_CELL = 11  # MCP_MIN_CELL_COUNT used for the evaluation
FIRST_ADMISSION ="SELECT subject_id AS owner, hadm_id FROM admissions ORDER BY hadm_id LIMIT 1"
SMALL_PATIENT ="s.subject_id IN (SELECT subject_id FROM admissions GROUP BY subject_id HAVING count(*) <= 8)"

CASES = [
    # --- search_patient_notes
    dict(id="N1", tool="search_patient_notes", stratum="common", description="All notes of a patient with 41-59 notes, paged by 20 (three pages), newest first",
         select=f"SELECT subject_id FROM ({NOTE_COUNTS}) WHERE n BETWEEN 41 AND 59", check=n1),
    dict(id="N2", tool="search_patient_notes", stratum="rare", description="Discharge notes between the patient's first and second discharge dates",
         select="""SELECT subject_id, CAST(sort_array(collect_list(to_date(charttime)))[0] AS STRING) AS start_date,
                   CAST(sort_array(collect_list(to_date(charttime)))[1] AS STRING) AS end_date FROM discharge GROUP BY subject_id HAVING count(*) >= 3""", check=n2),
    dict(id="N3", tool="search_patient_notes", stratum="common", description="Keyword 'effusion' across all of a patient's notes",
         select=f"""SELECT c.subject_id FROM ({NOTE_COUNTS}) c WHERE c.n BETWEEN 5 AND 40 AND c.subject_id IN
                    (SELECT subject_id FROM radiology WHERE instr(lower(text), 'effusion') > 0)""", check=n3),
    dict(id="N4", tool="search_patient_notes", stratum="edge", description="Admission filter for a patient who also has notes without an admission ID (must be excluded)",
         select="""SELECT r.subject_id, min(r.hadm_id) AS hadm_id FROM radiology r JOIN admissions a ON r.hadm_id = a.hadm_id AND a.subject_id = r.subject_id
                   WHERE r.subject_id IN (SELECT subject_id FROM radiology WHERE hadm_id IS NULL) GROUP BY r.subject_id""", check=n4),
    dict(id="N5", tool="search_patient_notes", stratum="empty", description="Patient with a record but no notes",
         select="""SELECT subject_id FROM patients p WHERE NOT EXISTS (SELECT 1 FROM radiology r WHERE r.subject_id = p.subject_id)
                   AND NOT EXISTS (SELECT 1 FROM discharge d WHERE d.subject_id = p.subject_id)""", check=n_empty()),
    dict(id="N6", tool="search_patient_notes", stratum="empty", description="Nonexistent patient ID",
         select="SELECT max(subject_id) + 1007 AS subject_id FROM patients", no_split=True, check=n_empty()),
    dict(id="N7", tool="search_patient_notes", stratum="empty", description="Keyword with no match for an existing patient",
         select=f"SELECT subject_id FROM ({NOTE_COUNTS}) WHERE n BETWEEN 5 AND 40", check=n_empty("zzqxjv")),
    # --- get_patient_overview
    dict(id="O1", tool="get_patient_overview", stratum="edge", description="Patient with a note linked to an admission only by date (inferred)",
         select=f"SELECT DISTINCT subject_id FROM ({INFERRED}) s WHERE k = 1 AND {SMALL_PATIENT}", check=lambda st, p: check_overview(st, p["subject_id"])),
    dict(id="O2", tool="get_patient_overview", stratum="edge", description="Patient with a note whose date falls in two admissions (ambiguous). Does not occur in MIMIC-IV 3.1 / Note 2.2: reported as not applicable",
         select=f"SELECT DISTINCT subject_id FROM ({INFERRED}) s WHERE k >= 2", check=lambda st, p: check_overview(st, p["subject_id"])),
    dict(id="O3", tool="get_patient_overview", stratum="edge", description="Patient with a note whose admission ID does not exist (unlinked)",
         select="""SELECT DISTINCT n.subject_id FROM radiology n JOIN patients p ON n.subject_id = p.subject_id
                   LEFT ANTI JOIN admissions a ON n.hadm_id = a.hadm_id WHERE n.hadm_id IS NOT NULL""", check=lambda st, p: check_overview(st, p["subject_id"])),
    dict(id="O4", tool="get_patient_overview", stratum="edge", description="Notes exist but the patient record is missing",
         select="SELECT DISTINCT r.subject_id FROM radiology r LEFT ANTI JOIN patients p ON r.subject_id = p.subject_id",
         check=lambda st, p: check_overview(st, p["subject_id"], expect_patient=False)),
    dict(id="O5", tool="get_patient_overview", stratum="common", description="Overview restricted to one admission that has an inferred note",
         select=f"SELECT subject_id, min(hadm_id) AS hadm_id FROM ({INFERRED}) s WHERE k = 1 AND {SMALL_PATIENT} GROUP BY subject_id",
         check=lambda st, p: check_overview(st, p["subject_id"], int(p["hadm_id"]))),
    # --- get_evidence
    dict(id="E1", tool="get_evidence", stratum="common", description="Diagnosis records for one admission",
         select="SELECT subject_id, hadm_id FROM diagnoses_icd GROUP BY subject_id, hadm_id HAVING count(*) BETWEEN 5 AND 40", check=e1),
    dict(id="E2", tool="get_evidence", stratum="common", description="Notes literally mentioning 'pneumonia'",
         select=f"""SELECT c.subject_id FROM ({NOTE_COUNTS}) c WHERE c.n BETWEEN 5 AND 40 AND c.subject_id IN
                    (SELECT subject_id FROM discharge WHERE instr(lower(text), 'pneumonia') > 0)""", check=e2),
    dict(id="E3", tool="get_evidence", stratum="common", description="One discharge note by ID; returned text must be byte-identical to the source",
         select="SELECT subject_id, min(note_id) AS note_id FROM discharge GROUP BY subject_id", check=e3),
    dict(id="E4", tool="get_evidence", stratum="edge", description="Patient record requested with another patient's admission ID (attribution guard)",
         select=f"SELECT p.subject_id, m.hadm_id AS foreign_hadm_id FROM patients p CROSS JOIN ({FIRST_ADMISSION}) m WHERE p.subject_id <> m.owner",
         check=e_foreign("patient")),
    dict(id="E5", tool="get_evidence", stratum="edge", description="Notes requested with another patient's admission ID (attribution guard)",
         select=f"SELECT c.subject_id, m.hadm_id AS foreign_hadm_id FROM ({NOTE_COUNTS}) c CROSS JOIN ({FIRST_ADMISSION}) m "
                "WHERE c.n BETWEEN 5 AND 40 AND c.subject_id <> m.owner", check=e_foreign("notes")),
    # --- search_icd_codes
    dict(id="I1", tool="search_icd_codes", stratum="common", description="'heart failure', ICD-9 and ICD-10, all pages", check=icd_check("heart failure")),
    dict(id="I2", tool="search_icd_codes", stratum="common", description="'malignant neoplasm lung', ICD-10 only", check=icd_check("malignant neoplasm lung", 10)),
    dict(id="I3", tool="search_icd_codes", stratum="empty", description="Nonsense disease name", check=icd_check("xyzzyq")),
    dict(id="I4", tool="search_icd_codes", stratum="rare", description="Exact title ranks first", check=icd_check("Essential (primary) hypertension", exact_first=True)),
    # --- cohort tools
    dict(id="C1", tool="get_cohort_overview", stratum="common", description="ICD-9 197.0, ages 50-70: counts, gender, mean age and stay",
         check=cohort_overview_check({"icd_code": "1970", "icd_version": 9, "min_age": 50, "max_age": 70})),
    dict(id="C2", tool="search_cohort", stratum="common", description="ICD-10 C34.90, every page, with per-row age and stay", check=search_cohort_check({"icd_code": "C3490", "icd_version": 10})),
    dict(id="C10", tool="search_cohort", stratum="common", description="Keyword 'pneumothorax' with admission dates 2150-2160, every page",
         check=search_cohort_check({"diagnosis_keyword": "pneumothorax", "start_date": "2150-01-01", "end_date": "2160-12-31"})),
    dict(id="C11", tool="search_cohort", stratum="rare", description="Code used by exactly 3 patients -> rows suppressed",
         select_fixed="SELECT icd_code, icd_version FROM diagnoses_icd GROUP BY icd_code, icd_version HAVING count(DISTINCT subject_id) = 3 ORDER BY icd_code DESC LIMIT 1",
         check=suppressed_check("search_cohort", lambda p: {"icd_code": p["icd_code"], "icd_version": int(p["icd_version"])})),
    dict(id="C3", tool="get_cohort_overview", stratum="common", description="Keyword 'sepsis', women, admissions 2150-2180",
         check=cohort_overview_check({"diagnosis_keyword": "sepsis", "gender": "F", "start_date": "2150-01-01", "end_date": "2180-12-31"})),
    dict(id="C4", tool="get_cohort_overview", stratum="rare", description="Code used by exactly 3 patients -> suppressed",
         select_fixed="SELECT icd_code, icd_version FROM diagnoses_icd GROUP BY icd_code, icd_version HAVING count(DISTINCT subject_id) = 3 ORDER BY icd_code LIMIT 1",
         check=suppressed_check("get_cohort_overview", lambda p: {"icd_code": p["icd_code"], "icd_version": int(p["icd_version"])})),
    dict(id="C5", tool="get_cohort_overview", stratum="edge", description="Heart failure (ICD-9 428.0) age >= 80: top-coded age-91 patients",
         check=cohort_overview_check({"icd_code": "4280", "icd_version": 9, "min_age": 80}, top_coded=True)),
    dict(id="C6", tool="get_cohort_overview", stratum="empty", description="Dictionary code never used -> empty cohort is suppressed, not reported as 0",
         select_fixed="""SELECT x.icd_code, x.icd_version FROM d_icd_diagnoses x LEFT ANTI JOIN diagnoses_icd d
                         ON x.icd_code = d.icd_code AND x.icd_version = d.icd_version ORDER BY x.icd_code LIMIT 1""",
         check=suppressed_check("get_cohort_overview", lambda p: {"icd_code": p["icd_code"], "icd_version": int(p["icd_version"])})),
    dict(id="C7", tool="compare_cohorts", stratum="common", description="Women vs men, ICD-9 197.0, ages 50-70: age (Welch) and stay (Mann-Whitney)",
         check=compare_check({"icd_code": "1970", "icd_version": 9, "gender": "F", "min_age": 50, "max_age": 70},
                             {"icd_code": "1970", "icd_version": 9, "gender": "M", "min_age": 50, "max_age": 70}, ["age", "length_of_stay"])),
    dict(id="C8", tool="compare_cohorts", stratum="common", description="Prevalence of hypertension (ICD-9 401.9) in the same two cohorts (Fisher)",
         check=compare_check({"icd_code": "1970", "icd_version": 9, "gender": "F", "min_age": 50, "max_age": 70},
                             {"icd_code": "1970", "icd_version": 9, "gender": "M", "min_age": 50, "max_age": 70},
                             ["diagnosis_prevalence"], {"icd_code": "4019", "icd_version": 9})),
    dict(id="C9", tool="compare_cohorts", stratum="edge", description="Overlapping cohorts (ages 50-70 vs 60-80) -> descriptive only",
         check=compare_check({"icd_code": "1970", "icd_version": 9, "min_age": 50, "max_age": 70},
                             {"icd_code": "1970", "icd_version": 9, "min_age": 60, "max_age": 80}, ["age"], expect_overlap=True)),
]
