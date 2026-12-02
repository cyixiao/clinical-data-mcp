from copy import deepcopy


COHORT_TOOLS = {"search_cohort", "get_cohort_overview", "compare_cohorts"}


def small(value, minimum):
    return isinstance(value, int) and 0 < value < minimum


def hidden(minimum):
    return {"status": "suppressed", "reason": "Small cells or their complements", "minimum_count": minimum}


def protect_overview(result, minimum):
    out = deepcopy(result)
    n, visits = out["patient_count"], out["admission_count"]
    if n < minimum:
        return {"patient_count": f"<{minimum}", **hidden(minimum)}
    changed = False
    for key, total in [("patients_by_gender", n), ("top_diagnoses", n)]:
        rows = out[key]
        if any(small(r["patient_count"], minimum) or small(total-r["patient_count"], minimum) for r in rows):
            out[key] = hidden(minimum)
            changed = True
    notes = out["notes_by_type"]
    if any(small(r["patient_count"], minimum) or small(n-r["patient_count"], minimum) for r in notes.values()):
        out["notes_by_type"] = hidden(minimum)
        changed = True
    for count, fields in [
        ("admissions_with_age", ["min_age_at_admission", "max_age_at_admission", "mean_age_at_admission"]),
        ("admissions_with_length_of_stay", ["min_length_of_stay_days", "max_length_of_stay_days",
                                          "mean_length_of_stay_days", "median_length_of_stay_days"]),
    ]:
        if small(out[count], minimum) or small(visits-out[count], minimum):
            for field in [count, *fields]:
                out[field] = None
            changed = True
    if small(out["age_top_coded_patient_count"], minimum) or small(n-out["age_top_coded_patient_count"], minimum):
        out["age_top_coded_patient_count"] = f"<{minimum} or complementary suppression"
        for field in ["min_age_at_admission", "max_age_at_admission", "mean_age_at_admission"]:
            out[field] = None
        changed = True
    if changed:
        out["disclosure"] = hidden(minimum)
    return out


def protect_comparison(result, minimum):
    out = deepcopy(result)
    totals = [out[f"cohort_{label}_patient_count"] for label in ["a", "b"]]
    if min(totals) < minimum:
        return hidden(minimum)
    overlap = out["overlapping_patient_count"]
    if small(overlap, minimum) or any(small(n-overlap, minimum) for n in totals):
        return hidden(minimum)
    changed = False
    hidden_tests = False
    for metric, item in out["results"].items():
        sensitive = False
        for label, total in zip(["a", "b"], totals):
            cell = item[f"cohort_{label}"]
            if cell["n"] < minimum or small(total-cell["n"], minimum):
                sensitive = True
            if "positive" in cell and (small(cell["positive"], minimum) or small(cell["n"]-cell["positive"], minimum)):
                sensitive = True
        if sensitive:
            out["results"][metric] = hidden(minimum)
            changed = True
            hidden_tests = True
    top_counts = out["age_top_coded_patient_counts"]
    if any(small(k, minimum) or small(n-k, minimum) for k, n in zip(top_counts, totals)):
        out["age_top_coded_patient_counts"] = hidden(minimum)
        if "age" in out["results"]:
            out["results"]["age"] = hidden(minimum)
            hidden_tests = True
        changed = True
    if hidden_tests:
        for item in out["results"].values():
            for key in ["p_value", "p_value_adjusted", "significant", "interpretation"]:
                item.pop(key, None)
        out["multiple_testing"] = "Test outputs withheld because this family contains a suppressed metric."
    unused = out["quality"]["matching_visits_not_used"]
    if any(small(k, minimum) for k in unused):
        out["quality"].pop("matching_visits_not_used")
        out.pop("cohort_a_admission_count")
        out.pop("cohort_b_admission_count")
        changed = True
    standard = out.get("standardized_analysis")
    if standard:
        unsafe = any(small(k, minimum) for k in standard.get("missing_covariates", []))
        for metric, item in standard.get("metrics", {}).items():
            unsafe |= out["results"][metric]["status"] == "suppressed"
            unsafe |= any(small(k, minimum) for k in item["excluded_from_standardization"])
            unsafe |= any(k < minimum for k in item["n"])
            for cell in item["strata"]:
                unsafe |= any(k < minimum for k in cell["n"])
                if metric == "diagnosis_prevalence":
                    unsafe |= any(small(round(k*p), minimum) or small(k-round(k*p), minimum)
                                  for k, p in zip(cell["n"], cell["means"]))
        if unsafe:
            out["standardized_analysis"] = hidden(minimum)
            changed = True
    if changed:
        out["disclosure"] = hidden(minimum)
    return out


def row_count(value, key=""):
    if isinstance(value, dict):
        return sum(row_count(v, k) for k, v in value.items())
    if isinstance(value, list):
        return sum(1 + row_count(v) for v in value if isinstance(v, dict))
    return 0


def protect(name, result, minimum):
    if name == "get_cohort_overview":
        return protect_overview(result, minimum)
    if name == "compare_cohorts":
        return protect_comparison(result, minimum)
    return deepcopy(result)
