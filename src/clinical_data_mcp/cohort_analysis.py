from .governance import InputError
import hashlib
import json
import math
from collections import defaultdict
from pathlib import Path

import numpy as np
import scipy
from scipy import stats


VERSION = "patient-comparison-2"
BOOTSTRAPS = 1000
SEED = 325
IMPLEMENTATION = hashlib.sha256(Path(__file__).read_bytes()+Path(__file__).with_name("server.py").read_bytes()).hexdigest()


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=True, allow_nan=False).encode()).hexdigest()


def finite(value):
    return value is not None and isinstance(value, (int, float)) and math.isfinite(value)


def wilson(positive, n):
    p = positive / n
    z = stats.norm.ppf(.975)
    denominator = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denominator
    radius = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denominator
    return center - radius, center + radius


def bootstrap_difference(a, b, statistic, seed=SEED):
    rng = np.random.default_rng(seed)
    estimates = []
    for start in range(0, BOOTSTRAPS, 50):
        size = min(50, BOOTSTRAPS - start)
        av = rng.choice(a, (size, len(a)), replace=True)
        bv = rng.choice(b, (size, len(b)), replace=True)
        estimates.extend((statistic(av, axis=1) - statistic(bv, axis=1)).tolist())
    return [float(v) for v in np.quantile(estimates, [.025, .975])]


def effect_sizes(groups, results, overlap):
    for metric, item in results.items():
        if metric == "diagnosis_prevalence":
            a, b = item["cohort_a"], item["cohort_b"]
            item["effect"] = {"measure": "risk_difference", "estimate": None,
                              "ci95": None, "unit": "proportion"}
            if a["n"] and b["n"]:
                delta = a["proportion"] - b["proportion"]
                item["effect"]["estimate"] = delta
                if not overlap:
                    al, au = wilson(a["positive"], a["n"])
                    bl, bu = wilson(b["positive"], b["n"])
                    item["effect"].update(
                        ci95=[max(-1., delta - math.hypot(a["proportion"] - al, bu - b["proportion"])),
                              min(1., delta + math.hypot(au - a["proportion"], b["proportion"] - bl))],
                        interval_method="Newcombe difference of Wilson intervals")
            continue
        column = "age_at_admission" if metric == "age" else "length_of_stay_days"
        a, b = [np.asarray(sorted(float(r[column]) for r in g if finite(r.get(column)))) for g in groups]
        item["effect"] = {"measure": "hedges_g" if metric == "age" else "rank_biserial",
                          "estimate": None, "direction": "positive means cohort A has higher values"}
        if min(len(a), len(b)) < 2:
            continue
        if metric == "age":
            degrees = len(a) + len(b) - 2
            pooled = math.sqrt(((len(a)-1)*a.var(ddof=1) + (len(b)-1)*b.var(ddof=1))/degrees)
            if pooled:
                item["effect"]["estimate"] = float((1 - 3/(4*degrees-1)) * (a.mean()-b.mean()) / pooled)
        else:
            u = float(stats.mannwhitneyu(a, b, alternative="two-sided").statistic)
            item["effect"].update(estimate=2*u/(len(a)*len(b))-1,
                                  probability_a_greater_with_half_ties=u/(len(a)*len(b)))
            item["median_difference_a_minus_b"] = float(np.median(a)-np.median(b))
            item["median_difference_ci95"] = None if overlap else bootstrap_difference(a,b,np.median)
            item["median_interval_method"] = "Deterministic percentile bootstrap, 1000 resamples"
            interval = item["median_difference_ci95"]
            if interval is not None and interval[0] == interval[1]:
                item["median_difference_ci95"] = None
                item["median_interval_status"] = "no_bootstrap_variation"


def stratum(row, fields):
    values = []
    for field in fields:
        if field == "gender":
            value = row.get("gender")
            if value not in {"F", "M"}:
                return None
        else:
            age = row.get("age_at_admission")
            if not finite(age) or age < 0:
                return None
            if row.get("age_top_coded"):
                value = "top_coded_age"
            else:
                lower = int(age)//10*10
                value = f"{lower}-{lower+9}"
        values.append(str(value))
    return tuple(values)


def standardize(groups, metrics, fields, overlap):
    output = {"fields": fields, "age_bands": "10-year bands; top-coded ages form a separate stratum",
              "method": "Direct standardization to the pooled population in common strata",
              "estimand": "Difference A minus B within the supported, measured-covariate strata",
              "status": "overlapping_patients" if overlap else "ok", "metrics": {}}
    if overlap:
        return output
    grouped = [defaultdict(list), defaultdict(list)]
    missing = [0, 0]
    for i, rows in enumerate(groups):
        for row in rows:
            key = stratum(row, fields)
            if key is None:
                missing[i] += 1
            else:
                grouped[i][key].append(row)
    output["missing_covariates"] = missing
    for metric in sorted(metrics):
        column = {"age":"age_at_admission", "length_of_stay":"length_of_stay_days",
                  "diagnosis_prevalence":"diagnosis_present"}[metric]
        cells = []
        for key in sorted(set(grouped[0]) | set(grouped[1])):
            arrays = [np.asarray(sorted(float(row[column]) for row in g.get(key, [])
                                       if finite(row.get(column)))) for g in grouped]
            if min(map(len,arrays)) >= 2:
                cells.append((key, arrays))
        n = [sum(len(arrays[i]) for _,arrays in cells) for i in [0,1]]
        result = {"n": n, "excluded_from_standardization": [len(g)-size for g,size in zip(groups,n)],
                  "status":"ok" if cells else "no_common_support", "strata": [],
                  "means": None, "difference_a_minus_b": None, "ci95": None}
        if cells:
            total = sum(n)
            rng = np.random.default_rng(SEED)
            boot = np.zeros(BOOTSTRAPS)
            means = np.zeros(2)
            for key, (a,b) in cells:
                weight = (len(a)+len(b))/total
                means += weight*np.asarray([a.mean(),b.mean()])
                for start in range(0,BOOTSTRAPS,50):
                    size = min(50,BOOTSTRAPS-start)
                    av = rng.choice(a,(size,len(a)),replace=True).mean(axis=1)
                    bv = rng.choice(b,(size,len(b)),replace=True).mean(axis=1)
                    boot[start:start+size] += weight*(av-bv)
                result["strata"].append({"values":dict(zip(fields,key)), "n":[len(a),len(b)],
                                         "weight":weight, "means":[float(a.mean()),float(b.mean())]})
            result.update(means=means.tolist(),difference_a_minus_b=float(means[0]-means[1]),
                          ci95=[float(v) for v in np.quantile(boot,[.025,.975])])
            result["interval_method"] = "Percentile bootstrap conditional on observed strata and weights"
            if metric == "diagnosis_prevalence":
                tail = .05/(4*len(cells))
                interval = np.zeros(2)
                for _, (a,b) in cells:
                    bounds=[]
                    for v in (a,b):
                        k,n=int(v.sum()),len(v)
                        bounds.append((0. if k==0 else stats.beta.ppf(tail,k,n-k+1),
                                       1. if k==n else stats.beta.ppf(1-tail,k+1,n-k)))
                    weight=(len(a)+len(b))/total
                    interval+=weight*np.asarray([bounds[0][0]-bounds[1][1],bounds[0][1]-bounds[1][0]])
                result["ci95"]=interval.tolist()
                result["interval_method"]="Weighted Clopper-Pearson bounds with Bonferroni coverage across stratum-arm proportions"
            elif result["ci95"][0] == result["ci95"][1]:
                result["ci95"]=None
                result["interval_status"]="no_bootstrap_variation"
        output["metrics"][metric] = result
    output["interpretation"] = ("Associations standardized for the listed coarse strata only. "
        "No extrapolation to unsupported strata; missing covariates and sparse cells are excluded. "
        "Intervals condition on observed strata and weights. Binary outcomes use conservative binomial bounds; continuous outcomes use bootstrap intervals. They are pointwise across metrics and do not adjust for unmeasured confounding.")
    return output


def add_analysis_details(groups, result, normalized_filters, stratify_by, expected_analysis_id):
    fields = sorted(stratify_by or [])
    columns = ["subject_id","hadm_id","admittime","gender","age_at_admission","age_top_coded",
               "length_of_stay_days","diagnosis_present","matching_admission_count"]
    normalized = []
    for rows in groups:
        values = [{k: (None if isinstance(row.get(k),float) and not math.isfinite(row[k]) else row.get(k))
                   for k in columns} for row in rows]
        values.sort(key=lambda row: (str(row["subject_id"]),str(row["hadm_id"])))
        normalized.append(values)
    plan = {"version":VERSION, "implementation_fingerprint":IMPLEMENTATION, "cohorts":normalized_filters,
            "metrics":sorted(result["results"]), "diagnosis":result["diagnosis"],
            "unit":"patient", "visit_selection":"earliest matching admittime, then hadm_id; missing dates last",
            "missing_numeric":"exclude nonfinite values per metric and report denominators",
            "overlap":"descriptive results only", "stratify_by":fields,
            "alpha":.05, "multiplicity":"Holm within the requested unadjusted tests",
            "bootstrap_resamples":BOOTSTRAPS,"bootstrap_seed":SEED,
            "scipy_version":scipy.__version__,"numpy_version":np.__version__}
    plan_hash, data_hash = fingerprint(plan), fingerprint(normalized)
    analysis_id = fingerprint({"plan":plan_hash,"data":data_hash})
    if expected_analysis_id is not None and expected_analysis_id != analysis_id:
        raise InputError("Analysis inputs or plan changed. Review the updated comparison without expected_analysis_id before accepting it.")
    result["reproducibility"] = {"analysis_id":analysis_id, "plan_fingerprint":plan_hash,
                                  "selected_data_fingerprint":data_hash, "plan":plan}
    result["quality"] = {"matching_visits_not_used":[max(0,result[f"cohort_{label}_admission_count"]-len(g))
                                                     for label,g in zip(["a","b"],groups)],
                          "one_selected_visit_per_patient":True,
                          "source_scope":"Values consumed by this comparison; fingerprint is not a database snapshot or authorization check"}
    effect_sizes(groups,result["results"],result["overlapping_patient_count"])
    if fields:
        result["standardized_analysis"] = standardize(groups,list(result["results"]),fields,
                                                       result["overlapping_patient_count"])
    return result
