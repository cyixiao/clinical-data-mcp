"""Tool accuracy: run each tool with fixed parameters, compare with reference SQL, save everything under results/<run_id>/.

Usage (from the evaluation folder, with the repository venv):
    ../.venv/bin/python -m tool_accuracy.run --split heldout
    ../.venv/bin/python -m tool_accuracy.run --split dev --cases N1,O1

Console output is limited to case IDs, pass/fail, counts and latency. Saved files contain patient IDs and
tool outputs (MIMIC data): keep the results folder private and out of public repositories.
"""
import argparse
import csv
import json
import statistics
import traceback
from datetime import datetime
from pathlib import Path

from lib.common import EVAL_DIR, RESULTS_DIR, run_metadata, sql
from tool_accuracy.cases import CASES

SPLITS = {"heldout": ">= 3", "dev": "< 3"}


def select_params(case, split):
    if case.get("select_fixed"):
        return sql(case["select_fixed"])[0]
    if not case.get("select"):
        return {}
    if case.get("no_split"):
        rows = sql(case["select"])
    else:
        rows = sql(f"SELECT * FROM ({case['select']}) sel WHERE pmod(sel.subject_id, 10) {SPLITS[split]} ORDER BY sel.subject_id LIMIT 1")
    if not rows:
        return None
    return {k: (int(v) if k == "subject_id" else v) for k, v in rows[0].items()}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", choices=SPLITS, default="heldout")
    ap.add_argument("--cases", help="comma-separated case IDs (default: all)")
    ap.add_argument("--run-id", default=None)
    a = ap.parse_args()
    run_id = a.run_id or f"tool_accuracy_{a.split}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    out_dir = RESULTS_DIR / run_id
    (out_dir / "state").mkdir(parents=True, exist_ok=True)
    import hashlib
    cases_file = Path(__file__).with_name("cases.py")
    meta = run_metadata("tool_accuracy") | {"split": a.split, "run_id": run_id,
                                            "cases_sha256": hashlib.sha256(cases_file.read_bytes()).hexdigest()}
    wanted = set(a.cases.split(",")) if a.cases else None
    results = []
    for case in CASES:
        if wanted and case["id"] not in wanted:
            continue
        rec = {k: case[k] for k in ("id", "tool", "stratum", "description")}
        try:
            params = select_params(case, a.split)
            if params is None:
                rec |= {"status": "not_applicable", "passed": None, "reason": "no patient in this split meets the selection rule"}
            else:
                rec["params"] = params
                outcome = case["check"](out_dir / "state" / case["id"], params)
                rec |= outcome | {"status": "pass" if outcome["passed"] else "fail"}
        except Exception as error:  # record and continue
            rec |= {"status": "error", "passed": False, "error": f"{type(error).__name__}: {str(error)[:300]}",
                    "traceback": traceback.format_exc()[-2000:]}
        results.append(rec)
        lat = rec.get("latencies_ms") or []
        p, r = rec.get("precision"), rec.get("recall")
        print(f"{rec['id']:<4} {rec['tool']:<22} {rec['stratum']:<7} {rec['status'].upper():<15}"
              f" P={'-' if p is None else f'{p:.3f}'} R={'-' if r is None else f'{r:.3f}'}"
              f" exp={rec.get('expected_n', '-')} got={rec.get('returned_n', '-')}"
              f" calls={len(lat)} med_ms={statistics.median(lat) if lat else '-'}"
              + (f"  mismatches={rec['mismatches']}" if rec.get("mismatches") else "")
              + (f"  checks_failed={[k for k, v in rec.get('checks', {}).items() if not v]}" if rec.get("checks") and not rec.get("passed") else "")
              + (f"  error={rec['error'] if isinstance(rec.get('error'), str) else 'tool error'}" if rec.get("error") else ""), flush=True)
    meta["finished_utc"] = datetime.now().astimezone().isoformat()
    scored = [x for x in results if x["status"] in {"pass", "fail", "error"}]
    defined = lambda k: [x[k] for x in scored if x.get(k) is not None]  # noqa: E731
    summary = {"cases": len(results), "scored": len(scored), "passed": sum(x["status"] == "pass" for x in scored),
               "not_applicable": sum(x["status"] == "not_applicable" for x in results),
               "mean_precision": statistics.mean(defined("precision")) if defined("precision") else None,
               "mean_recall": statistics.mean(defined("recall")) if defined("recall") else None,
               "by_tool": {}, "by_stratum": {}}
    for key, field in (("by_tool", "tool"), ("by_stratum", "stratum")):
        for x in scored:
            d = summary[key].setdefault(x[field], {"scored": 0, "passed": 0})
            d["scored"] += 1; d["passed"] += x["status"] == "pass"
    (out_dir / "metadata.json").write_text(json.dumps(meta, indent=2, default=str))
    (out_dir / "results.json").write_text(json.dumps(results, indent=2, default=str))
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2))
    with open(out_dir / "results.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["id", "tool", "stratum", "status", "precision", "recall", "expected_n", "returned_n", "calls", "median_latency_ms", "description"])
        for x in results:
            lat = x.get("latencies_ms") or []
            w.writerow([x["id"], x["tool"], x["stratum"], x["status"], x.get("precision"), x.get("recall"), x.get("expected_n"),
                        x.get("returned_n"), len(lat), statistics.median(lat) if lat else None, x["description"]])
    print(f"\nSUMMARY {summary['passed']}/{summary['scored']} passed ({summary['not_applicable']} not applicable); "
          f"mean precision {summary['mean_precision']}, mean recall {summary['mean_recall']}\nSaved to {out_dir}")


if __name__ == "__main__":
    main()
