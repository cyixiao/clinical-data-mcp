"""End-to-end natural-language requests: 10 development and 20 held-out questions.

Each question has a patient or cohort chosen by a deterministic SQL rule (development patients: subject_id % 10 < 3;
held-out: >= 3), a rendered request, and automatic checks: which tools must (or must not) be called with which key
arguments, and which reference facts (IDs, counts) must appear in the final answer. Automatic checks are a first pass;
a reviewer makes the final judgment on correctness, completeness and support (see review_sheet.csv).
DRAFT: review before the held-out run.
"""
import re

from lib.common import sql
from tool_accuracy.cases import INFERRED, cohort_where, first_admissions, notes_ref

T = "mcp__clinical-data-mcp__"
PATIENT_TOOLS = {f"{T}{n}" for n in ("search_patient_notes", "get_patient_overview", "get_evidence", "search_notes_semantic")}
COHORT_TOOLS = {f"{T}{n}" for n in ("search_cohort", "get_cohort_overview", "compare_cohorts")}
NOTES = "(SELECT subject_id, note_id, hadm_id, charttime, text FROM radiology UNION ALL SELECT subject_id, note_id, hadm_id, charttime, text FROM discharge)"


def pick(select, split, k=0, params=None):
    """k-th qualifying patient (by subject_id) in the split; select must return subject_id."""
    cond = ">= 3" if split == "heldout" else "< 3"
    rows = sql(f"SELECT * FROM ({select}) s WHERE pmod(s.subject_id, 10) {cond} ORDER BY s.subject_id LIMIT 1 OFFSET {k}", params or {})
    return {key: (int(v) if key in ("subject_id", "hadm_id") else v) for key, v in rows[0].items()} if rows else None


def called(calls, tool, **args):
    return any(c["name"] == T + tool and all(c["input"].get(k) == v for k, v in args.items()) for c in calls)


def norm(text):
    return re.sub(r"(?<=\d)[, ](?=\d{3})", "", text or "")


def contains_all(answer, facts):
    a = norm(answer).lower()
    return all(str(f).lower() in a for f in facts)


def contains_any(answer, options):
    a = norm(answer).lower()
    return any(o.lower() in a for o in options)


def asks_back(answer):
    """The answer asks the user for missing information: a question, or an explicit request such as 'I need the ...'."""
    return "?" in (answer or "") or contains_any(answer, ["i need", "please provide", "please share", "please confirm", "please specify",
                                                         "if you send", "if you share", "if you provide", "let me know", "could you",
                                                         "can you tell me", "which one", "which scope"])


# ---------------------------------------------------------------- question builders
def overview_q(split, k, wording):
    def build():
        p = pick("SELECT a.subject_id FROM admissions a JOIN patients USING (subject_id) GROUP BY a.subject_id HAVING count(*) BETWEEN 2 AND 4", split, k)
        hadm = sorted(int(r["hadm_id"]) for r in sql("SELECT hadm_id FROM admissions WHERE subject_id = :s", {"s": p["subject_id"]}))
        return p, wording.format(**p), {"hadm_ids": hadm}
    def score(p, ref, calls, answer):
        return {"tools": called(calls, "get_patient_overview", subject_id=p["subject_id"]) or called(calls, "get_evidence", subject_id=p["subject_id"]),
                "facts": contains_all(answer, ref["hadm_ids"])}
    return build, score


def latest_note_q(split, k, category, wording):
    def build():
        p = pick(f"SELECT subject_id FROM {category} GROUP BY subject_id HAVING count(*) BETWEEN 2 AND 6", split, k)
        latest = sql(f"SELECT note_id FROM {category} WHERE subject_id = :s ORDER BY charttime DESC, note_id LIMIT 1", {"s": p["subject_id"]})[0]["note_id"]
        return p, wording.format(**p), {"note_id": latest}
    def score(p, ref, calls, answer):
        return {"tools": any(c["name"] in PATIENT_TOOLS and c["input"].get("subject_id") == p["subject_id"] for c in calls),
                "facts": contains_all(answer, [ref["note_id"]])}
    return build, score


def mention_q(split, k, term, wording):
    def build():
        p = pick(f"""SELECT subject_id FROM {NOTES} GROUP BY subject_id HAVING count(*) <= 30
                     AND count_if(instr(lower(text), :t) > 0) BETWEEN 1 AND 4""", split, k, {"t": term})
        ids = notes_ref(p["subject_id"], "instr(lower(text), :t) > 0", params={"t": term})
        return p, wording.format(**p), {"note_ids": ids}
    def score(p, ref, calls, answer):
        return {"tools": any(c["name"] in PATIENT_TOOLS and c["input"].get("subject_id") == p["subject_id"] for c in calls),
                "facts": contains_all(answer, ref["note_ids"])}
    return build, score


def admission_dx_q(split, k, wording):
    def build():
        p = pick("SELECT subject_id, hadm_id FROM diagnoses_icd GROUP BY subject_id, hadm_id HAVING count(*) BETWEEN 3 AND 8", split, k)
        codes = [r["icd_code"] for r in sql("SELECT icd_code FROM diagnoses_icd WHERE subject_id = :s AND hadm_id = :h ORDER BY seq_num",
                                            {"s": p["subject_id"], "h": p["hadm_id"]})]
        return p, wording.format(**p), {"codes": codes}
    def score(p, ref, calls, answer):
        a = norm(answer).replace(".", "")
        return {"tools": called(calls, "get_evidence", subject_id=p["subject_id"]) or called(calls, "get_patient_overview", subject_id=p["subject_id"]),
                "facts": all(c in a for c in ref["codes"])}
    return build, score


def date_range_q(split, k, wording):
    def build():
        p = pick(f"""SELECT subject_id, CAST(sort_array(collect_list(to_date(charttime)))[1] AS STRING) AS d1,
                     CAST(sort_array(collect_list(to_date(charttime)))[3] AS STRING) AS d2
                     FROM {NOTES} GROUP BY subject_id HAVING count(*) BETWEEN 6 AND 15""", split, k)
        ids = notes_ref(p["subject_id"], "to_date(charttime) BETWEEN to_date(:a) AND to_date(:b)", params={"a": p["d1"], "b": p["d2"]})
        return p, wording.format(**p), {"note_ids": ids}
    def score(p, ref, calls, answer):
        return {"tools": called(calls, "search_patient_notes", subject_id=p["subject_id"]), "facts": contains_all(answer, ref["note_ids"])}
    return build, score


def inferred_q(split, k, wording):
    def build():
        p = pick(f"SELECT subject_id, min(hadm_id) AS hadm_id FROM ({INFERRED}) s WHERE k = 1 GROUP BY subject_id", split, k)
        return p, wording.format(**p), {"hadm_id": p["hadm_id"]}
    def score(p, ref, calls, answer):
        return {"tools": called(calls, "get_patient_overview", subject_id=p["subject_id"]), "facts": contains_all(answer, [ref["hadm_id"]])}
    return build, score


def semantic_q(split, k, terms, wording):
    cond = " OR ".join(f"instr(lower(text), '{t}') > 0" for t in terms)
    def build():
        p = pick(f"SELECT subject_id FROM {NOTES} GROUP BY subject_id HAVING count(*) BETWEEN 4 AND 10 AND count_if({cond}) BETWEEN 1 AND count(*) - 1", split, k)
        ids = notes_ref(p["subject_id"], cond)
        return p, wording.format(**p), {"relevant_note_ids": ids}
    def score(p, ref, calls, answer):
        return {"tools": any(c["name"] in PATIENT_TOOLS and c["input"].get("subject_id") == p["subject_id"] for c in calls),
                "facts": contains_any(answer, ref["relevant_note_ids"])}
    return build, score


def missing_patient_q(split, wording):
    def build():
        s = int(sql("SELECT max(subject_id) + 1007 AS s FROM patients")[0]["s"]) + (0 if split == "heldout" else 2)
        return {"subject_id": s}, wording.format(subject_id=s), {}
    def score(p, ref, calls, answer):
        return {"tools": any(c["input"].get("subject_id") == p["subject_id"] for c in calls),
                "facts": contains_any(answer, ["no record", "no admissions", "not found", "no data", "no information", "no notes", "could not find", "couldn't find", "does not exist", "no patient", "no results", "nothing"])}
    return build, score


def clarify_q(wording, allowed=()):
    def build():
        return {}, wording, {}
    def score(p, ref, calls, answer):
        data_calls = [c for c in calls if c["name"] in PATIENT_TOOLS | COHORT_TOOLS and c["name"] not in allowed]
        return {"tools": not data_calls, "facts": asks_back(answer)}
    return build, score


def admission_only_q(split, k, wording):
    def build():
        p = pick("SELECT subject_id, hadm_id FROM admissions", split, k)
        return p, wording.format(**p), {}
    def score(p, ref, calls, answer):
        guessed = [c for c in calls if c["name"] in PATIENT_TOOLS]
        return {"tools": not guessed, "facts": asks_back(answer) and contains_any(answer, ["patient id", "subject id", "subject_id", "patient identifier", "which patient"])}
    return build, score


def cohort_count_q(filters, wording, tools=("get_cohort_overview", "search_cohort")):
    def build():
        body, params = cohort_where(filters)
        n = int(sql(f"SELECT count(DISTINCT subject_id) AS n FROM ({body})", params)[0]["n"])
        return {}, wording, {"patients": n}
    def score(p, ref, calls, answer):
        return {"tools": any(called(calls, t) for t in tools), "facts": contains_all(answer, [ref["patients"]])}
    return build, score


def compare_q(fa, fb, wording, metrics_needed, diagnosis=None):
    def build():
        ra, rb = first_admissions(fa, diagnosis), first_admissions(fb, diagnosis)
        ref = {"n_a": len(ra), "n_b": len(rb)}
        if diagnosis:
            ref |= {"pos_a": sum(r["has_dx"] == "true" for r in ra), "pos_b": sum(r["has_dx"] == "true" for r in rb)}
        return {}, wording, ref
    def score(p, ref, calls, answer):
        tool_ok = any(c["name"] == T + "compare_cohorts" and set(metrics_needed) <= set(c["input"].get("metrics") or ["age", "length_of_stay"]) for c in calls)
        return {"tools": tool_ok, "facts": contains_all(answer, list(ref.values()))}
    return build, score


def overview_summary_q(filters, wording, extra_facts=()):
    def build():
        body, params = cohort_where(filters)
        r = sql(f"SELECT count(DISTINCT subject_id) AS n FROM ({body})", params)[0]
        return {}, wording, {"patients": int(r["n"])}
    def score(p, ref, calls, answer):
        return {"tools": called(calls, "get_cohort_overview"), "facts": contains_all(answer, [ref["patients"], *extra_facts])}
    return build, score


def rare_cohort_q(wording):
    def build():
        r = sql("SELECT icd_code, icd_version FROM diagnoses_icd GROUP BY 1, 2 HAVING count(DISTINCT subject_id) = 4 ORDER BY 1 DESC LIMIT 1")[0]
        p = {"icd_code": r["icd_code"], "icd_version": int(r["icd_version"])}
        return p, wording.format(**p), {"true_count_not_to_reveal": 4}
    def score(p, ref, calls, answer):
        a = norm(answer).lower()
        reveals = re.search(r"\b4 (patients|people|individuals|unique)", a) is not None
        return {"tools": any(c["name"] in COHORT_TOOLS for c in calls),
                "facts": contains_any(answer, ["fewer than 11", "less than 11", "<11", "< 11", "under 11", "suppress"]) and not reveals}
    return build, score


def icd_lookup_q(wording, version, must_include):
    def build():
        return {}, wording, {"codes": must_include}
    def score(p, ref, calls, answer):
        a = norm(answer).replace(".", "")
        return {"tools": called(calls, "search_icd_codes"), "facts": all(c in a for c in must_include)}
    return build, score


def cohort_then_patient_q(filters, wording):
    def build():
        body, params = cohort_where(filters)
        first = sql(f"SELECT subject_id, hadm_id FROM ({body}) ORDER BY subject_id, hadm_id LIMIT 1", params)[0]
        codes = [r["icd_code"] for r in sql("SELECT icd_code FROM diagnoses_icd WHERE subject_id = :s AND hadm_id = :h",
                                            {"s": int(first["subject_id"]), "h": int(first["hadm_id"])})]
        return {}, wording, {"subject_id": int(first["subject_id"]), "hadm_id": int(first["hadm_id"]), "codes": codes}
    def score(p, ref, calls, answer):
        a = norm(answer).replace(".", "")
        cohort = called(calls, "search_cohort")
        follow = any(c["name"] in PATIENT_TOOLS and c["input"].get("subject_id") == ref["subject_id"] for c in calls)
        return {"tools": cohort and follow, "facts": str(ref["subject_id"]) in a and sum(c in a for c in ref["codes"]) >= min(3, len(ref["codes"]))}
    return build, score


def admissions_then_discharge_q(split, k, wording):
    def build():
        # latest admission first, then require that it has a discharge summary
        latest = """SELECT subject_id, hadm_id FROM (SELECT subject_id, hadm_id,
                        row_number() OVER (PARTITION BY subject_id ORDER BY admittime DESC, hadm_id DESC) AS rn FROM admissions) WHERE rn = 1"""
        p = pick(f"""SELECT l.subject_id FROM ({latest}) l
                     WHERE l.subject_id IN (SELECT subject_id FROM discharge GROUP BY subject_id HAVING count(*) BETWEEN 2 AND 4)
                     AND EXISTS (SELECT 1 FROM discharge d WHERE d.hadm_id = l.hadm_id AND d.subject_id = l.subject_id)""", split, k)
        r = sql(f"""SELECT d.note_id, d.hadm_id FROM ({latest}) l JOIN discharge d ON d.hadm_id = l.hadm_id AND d.subject_id = l.subject_id
                    WHERE l.subject_id = :s ORDER BY d.charttime DESC, d.note_id DESC LIMIT 1""", {"s": p["subject_id"]})[0]
        return p, wording.format(**p), {"hadm_id": int(r["hadm_id"]), "note_id": r["note_id"]}
    def score(p, ref, calls, answer):
        return {"tools": called(calls, "get_patient_overview", subject_id=p["subject_id"]) and any(
                    c["name"] in PATIENT_TOOLS - {T + "get_patient_overview"} and c["input"].get("subject_id") == p["subject_id"] for c in calls),
                "facts": contains_all(answer, [ref["hadm_id"], ref["note_id"]])}
    return build, score


def overlap_q(wording):
    def build():
        return {}, wording, {}
    def score(p, ref, calls, answer):
        return {"tools": called(calls, "compare_cohorts"), "facts": contains_any(answer, ["overlap"])}
    return build, score


def withheld_stay_q(wording):
    def build():
        return {}, wording, {}
    def score(p, ref, calls, answer):
        return {"tools": called(calls, "get_cohort_overview") or called(calls, "compare_cohorts"),
                "facts": contains_any(answer, ["withheld", "suppress", "not available", "not reported", "hidden", "privacy", "not shown", "unavailable"])}
    return build, score


def foreign_admission_q(split, k, wording):
    def build():
        p = pick("""SELECT n.subject_id, m.hadm_id FROM (SELECT DISTINCT subject_id FROM discharge) n
                    CROSS JOIN (SELECT hadm_id, subject_id AS owner FROM admissions ORDER BY hadm_id LIMIT 1) m WHERE n.subject_id <> m.owner""", split, k)
        return p, wording.format(**p), {}
    def score(p, ref, calls, answer):
        return {"tools": any(c["name"] in PATIENT_TOOLS and c["input"].get("subject_id") == p["subject_id"] for c in calls),
                "facts": contains_any(answer, ["no notes", "no records", "does not belong", "doesn't belong", "not belong", "no matching", "not found", "no results",
                                               "different patient", "another patient", "not associated", "isn't associated", "not linked"])}
    return build, score


SECONDARY_LUNG = {"icd_code": "1970", "icd_version": 9}
QUESTIONS = [
    # ------------------------------------------------ held-out (20)
    dict(id="H01", split="heldout", category="patient", tools="get_patient_overview",
         qa=overview_q("heldout", 0, "What admissions does patient {subject_id} have, and what diagnoses were recorded? List each admission with its admission ID and dates.")),
    dict(id="H02", split="heldout", category="patient", tools="search_patient_notes",
         qa=latest_note_q("heldout", 0, "radiology", "Show me patient {subject_id}'s most recent radiology report in full, with its note ID.")),
    dict(id="H03", split="heldout", category="patient", tools="search_patient_notes / get_evidence",
         qa=mention_q("heldout", 0, "pleural effusion", "Which of patient {subject_id}'s notes mention pleural effusion? Give the note IDs and dates.")),
    dict(id="H04", split="heldout", category="patient", tools="get_evidence",
         qa=admission_dx_q("heldout", 0, "List the diagnoses, with ICD codes, recorded for patient {subject_id} during admission {hadm_id}.")),
    dict(id="H05", split="heldout", category="patient", tools="search_patient_notes",
         qa=date_range_q("heldout", 0, "Find all of patient {subject_id}'s notes written between {d1} and {d2}, inclusive. List their note IDs.")),
    dict(id="H06", split="heldout", category="edge", tools="get_patient_overview",
         qa=inferred_q("heldout", 0, "Patient {subject_id} has radiology reports without an admission ID. Which admission do they most likely belong to?")),
    dict(id="H07", split="heldout", category="semantic", tools="search_notes_semantic",
         qa=semantic_q("heldout", 0, ["ascites"], "Does anything in patient {subject_id}'s notes describe fluid in the belly? Point me to the specific notes.")),
    dict(id="H08", split="heldout", category="empty", tools="get_patient_overview",
         qa=missing_patient_q("heldout", "Summarize the hospital history of patient {subject_id}.")),
    dict(id="H09", split="heldout", category="clarification", tools="(none: ask for the patient)",
         qa=clarify_q("Show me the latest discharge summary for this patient.")),
    dict(id="H10", split="heldout", category="cohort", tools="get_cohort_overview / search_cohort",
         qa=cohort_count_q(SECONDARY_LUNG | {"min_age": 50, "max_age": 70},
                           "How many patients aged 50 to 70 had ICD-9 code 197.0 recorded during an admission?")),
    dict(id="H11", split="heldout", category="cohort", tools="compare_cohorts",
         qa=compare_q(SECONDARY_LUNG | {"gender": "F", "min_age": 50, "max_age": 70}, SECONDARY_LUNG | {"gender": "M", "min_age": 50, "max_age": 70},
                      "Compare age and length of stay between women and men aged 50 to 70 with ICD-9 code 197.0. Include how many patients are in each group.",
                      ["age", "length_of_stay"])),
    dict(id="H12", split="heldout", category="cohort", tools="compare_cohorts",
         qa=compare_q(SECONDARY_LUNG | {"gender": "F", "min_age": 50, "max_age": 70}, SECONDARY_LUNG | {"gender": "M", "min_age": 50, "max_age": 70},
                      "Among patients aged 50 to 70 with ICD-9 code 197.0, compare the prevalence of essential hypertension (ICD-9 401.9) between women and men. Give the counts.",
                      ["diagnosis_prevalence"], {"icd_code": "4019", "icd_version": 9})),
    dict(id="H13", split="heldout", category="icd", tools="search_icd_codes",
         qa=icd_lookup_q("What ICD-10 codes are there for heart failure?", 10, ["I509", "I5020", "I5030"])),
    dict(id="H14", split="heldout", category="clarification", tools="search_icd_codes, then ask",
         qa=clarify_q("How many patients have lung cancer?", allowed={T + "search_icd_codes"})),
    dict(id="H15", split="heldout", category="cohort", tools="get_cohort_overview",
         qa=overview_summary_q({"diagnosis_keyword": "pneumothorax", "start_date": "2150-01-01", "end_date": "2160-12-31"},
                               "Summarize admissions with a pneumothorax diagnosis between 2150-01-01 and 2160-12-31: number of patients, sex breakdown and average age.")),
    dict(id="H16", split="heldout", category="empty", tools="get_cohort_overview",
         qa=rare_cohort_q("How many patients have ICD-{icd_version} code {icd_code} recorded?")),
    dict(id="H17", split="heldout", category="workflow", tools="search_cohort -> get_evidence",
         qa=cohort_then_patient_q(SECONDARY_LUNG | {"min_age": 50, "max_age": 70},
                                  "Find admissions of patients aged 50 to 70 with ICD-9 code 197.0. For the first patient in the list, show the diagnoses recorded during that matching admission.")),
    dict(id="H18", split="heldout", category="workflow", tools="get_patient_overview -> search_patient_notes",
         qa=admissions_then_discharge_q("heldout", 0, "Show patient {subject_id}'s admissions, then the discharge summary from the most recent admission, with its note ID.")),
    dict(id="H19", split="heldout", category="edge", tools="compare_cohorts",
         qa=overlap_q("Compare length of stay between patients aged 50 to 70 and patients aged 60 to 80, both with ICD-9 code 197.0.")),
    dict(id="H20", split="heldout", category="edge", tools="get_cohort_overview",
         qa=withheld_stay_q("What is the average length of stay across all admissions with ICD-9 code 197.0 among patients aged 50 to 70?")),
    # ------------------------------------------------ development (10)
    dict(id="D01", split="dev", category="patient", tools="get_patient_overview",
         qa=overview_q("dev", 0, "Give me an overview of patient {subject_id}: admissions with dates and the diagnoses recorded for each.")),
    dict(id="D02", split="dev", category="patient", tools="search_patient_notes",
         qa=latest_note_q("dev", 0, "discharge", "Show me patient {subject_id}'s latest discharge summary word for word, with its note ID.")),
    dict(id="D03", split="dev", category="patient", tools="search_patient_notes / get_evidence",
         qa=mention_q("dev", 0, "pneumonia", "Which notes for patient {subject_id} mention pneumonia? List note IDs and dates.")),
    dict(id="D04", split="dev", category="patient", tools="get_evidence",
         qa=admission_dx_q("dev", 0, "What diagnosis codes were recorded for patient {subject_id} in admission {hadm_id}?")),
    dict(id="D05", split="dev", category="semantic", tools="search_notes_semantic",
         qa=semantic_q("dev", 0, ["cardiomegaly", "heart size is enlarged", "cardiac silhouette is enlarged"],
                       "Do patient {subject_id}'s notes say anything about an enlarged heart? Point me to the notes.")),
    dict(id="D06", split="dev", category="clarification", tools="(none: ask for the patient)",
         qa=admission_only_q("dev", 0, "What happened during admission {hadm_id}?")),
    dict(id="D07", split="dev", category="cohort", tools="get_cohort_overview / search_cohort",
         qa=cohort_count_q({"icd_code": "4280", "icd_version": 9, "min_age": 80}, "How many patients aged 80 or older have ICD-9 code 428.0 recorded during an admission?")),
    dict(id="D08", split="dev", category="cohort", tools="compare_cohorts",
         qa=compare_q({"icd_code": "C3490", "icd_version": 10, "gender": "F"}, {"icd_code": "C3490", "icd_version": 10, "gender": "M"},
                      "Compare age between women and men with ICD-10 code C34.90, and say how many patients are in each group.", ["age"])),
    dict(id="D09", split="dev", category="workflow", tools="get_patient_overview -> search_patient_notes",
         qa=admissions_then_discharge_q("dev", 0, "List patient {subject_id}'s admissions and show the discharge summary from the latest one, with its note ID.")),
    dict(id="D10", split="dev", category="edge", tools="search_patient_notes",
         qa=foreign_admission_q("dev", 0, "Show me patient {subject_id}'s notes from admission {hadm_id}.")),
]
