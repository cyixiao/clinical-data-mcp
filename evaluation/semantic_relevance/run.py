"""Semantic relevance of search_notes_semantic (hybrid method, run locally).

Each query is a lay paraphrase of a clinical concept. One held-out patient is chosen per concept such that some, but
not all, of their notes literally contain a clinical term for it. Automatic ("silver") relevance: a note is relevant
if it contains one of the concept's terms (mentions include negated findings, which are still topically relevant).
Baseline: search_patient_notes with the same lay words as a keyword. Reported results use the automatic labels only;
human relevance labels were not collected (a documented limitation). labeling_sheet.csv lists the returned passages
in case a clinical reviewer labels them later.

Usage (from the evaluation folder; needs the hybrid environment and models):
    MCP_RETRIEVAL_MODEL_DIR=../data/retrieval_models <hybrid-env>/bin/python -m semantic_relevance.run
Console output: per-query metrics only. Saved files contain patient IDs and note passages; keep them private.
"""
import csv
import json
import os
import statistics
from datetime import datetime
from pathlib import Path

from lib.common import EVAL_DIR, RESULTS_DIR, call_tool, run_metadata, sql

CONCEPTS = [
    ("fluid around the lungs", ["pleural effusion", "effusion"]),
    ("collapsed lung", ["pneumothorax", "atelectasis", "collapse"]),
    ("enlarged heart", ["cardiomegaly", "heart size is enlarged", "cardiac silhouette is enlarged"]),
    ("lung infection", ["pneumonia", "consolidation"]),
    ("broken bone", ["fracture"]),
    ("fluid in the belly", ["ascites"]),
    ("kidney stones", ["nephrolithiasis", "renal calculus", "renal calculi", "ureteral stone"]),
    ("blood clot in the lungs", ["pulmonary embolism", "pulmonary emboli", "filling defect"]),
    ("blocked intestines", ["bowel obstruction", "ileus"]),
    ("water in the lungs", ["pulmonary edema", "vascular congestion"]),
]
TOP_K = 5


def term_condition(terms):
    params = {f"t{i}": t for i, t in enumerate(terms)}
    return " OR ".join(f"instr(lower(text), :t{i}) > 0" for i in range(len(terms))), params


def main():
    model_dir = os.environ.get("MCP_RETRIEVAL_MODEL_DIR")
    if not model_dir:
        raise SystemExit("Set MCP_RETRIEVAL_MODEL_DIR to the prepared MedCPT model directory.")
    os.environ["MCP_RETRIEVAL_MODEL_DIR"] = str(Path(model_dir).resolve())
    run_id = f"semantic_relevance_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    out_dir = RESULTS_DIR / run_id
    (out_dir / "state").mkdir(parents=True)
    meta = run_metadata("semantic_relevance") | {"run_id": run_id, "top_k": TOP_K, "split": "heldout"}
    import torch, transformers  # noqa: E401
    meta["packages"] |= {"torch": torch.__version__, "transformers": transformers.__version__}
    results, sheet, used = [], [], set()
    for query, terms in CONCEPTS:
        cond, params = term_condition(terms)
        excluded = ",".join(str(s) for s in used) or "-1"
        rows = sql(f"""SELECT subject_id FROM (SELECT subject_id, text FROM radiology UNION ALL SELECT subject_id, text FROM discharge)
                       WHERE pmod(subject_id, 10) >= 3 AND subject_id NOT IN ({excluded}) GROUP BY subject_id
                       HAVING count(*) BETWEEN 4 AND 10 AND count_if({cond}) BETWEEN 1 AND count(*) - 1 ORDER BY subject_id LIMIT 1""", params)
        if not rows:
            results.append({"query": query, "status": "not_applicable"}); print(f"{query:<26} NOT APPLICABLE", flush=True); continue
        s = int(rows[0]["subject_id"]); used.add(s)
        labels = {r["note_id"]: r["rel"] == "true" for r in sql(
            f"""SELECT note_id, ({cond}) AS rel FROM (SELECT note_id, text FROM radiology WHERE subject_id = :s
                UNION ALL SELECT note_id, text FROM discharge WHERE subject_id = :s)""", params | {"s": s})}
        relevant = {n for n, r in labels.items() if r}
        out, err, ms = call_tool("search_notes_semantic", {"subject_id": s, "query": query, "top_k": TOP_K, "method": "hybrid"},
                                 out_dir / "state" / query.replace(" ", "_"))
        base, berr, bms = call_tool("search_patient_notes", {"subject_id": s, "keyword": query, "limit": 100}, out_dir / "state" / "baseline")
        if err:
            results.append({"query": query, "subject_id": s, "status": "error", "error": out.get("error"), "latency_ms": ms})
            print(f"{query:<26} ERROR {out.get('error', '')[:80]}", flush=True); continue
        ranked = [n["note_id"] for n in out["notes"]]
        hits = [n in relevant for n in ranked]
        base_hits = [n["note_id"] in relevant for n in (base.get("notes", []) if not berr else [])]
        rec = {"query": query, "terms": terms, "subject_id": s, "status": "ok", "notes_in_scope": len(labels), "relevant_notes": len(relevant),
               "returned": ranked, "silver_hits": hits,
               "success_at_1": bool(hits[:1] and hits[0]), "success_at_3": any(hits[:3]),
               "precision_at_3": sum(hits[:3]) / min(3, len(hits)) if hits else None,
               "recall_at_5": sum(hits[:5]) / len(relevant) if relevant else None,
               "baseline_keyword_returned": len(base_hits), "baseline_keyword_relevant": sum(base_hits),
               "passages_verified_in_notes": all(n["matching_chunk"] in (n.get("text") or "") for n in out["notes"]),
               "latency_ms": ms, "retrieval": out["retrieval"]}
        results.append(rec)
        for rank, n in enumerate(out["notes"], 1):
            sheet.append({"query": query, "subject_id": s, "rank": rank, "note_id": n["note_id"], "note_category": n["note_category"],
                          "silver_relevant": n["note_id"] in relevant, "matching_passage": n["matching_chunk"], "gold_relevant (y/n)": ""})
        print(f"{query:<26} S@1={int(rec['success_at_1'])} S@3={int(rec['success_at_3'])} P@3={rec['precision_at_3']:.2f} "
              f"R@5={rec['recall_at_5']:.2f} | keyword baseline: {rec['baseline_keyword_relevant']}/{rec['baseline_keyword_returned']} relevant | "
              f"{len(labels)} notes, {rec['retrieval']['source_chunks']} passages, {ms / 1000:.0f}s", flush=True)
    ok = [r for r in results if r["status"] == "ok"]
    mean = lambda k: statistics.mean(float(r[k]) for r in ok if r[k] is not None) if ok else None  # noqa: E731
    summary = {"queries": len(results), "scored": len(ok), "success_at_1": mean("success_at_1"), "success_at_3": mean("success_at_3"),
               "precision_at_3": mean("precision_at_3"), "recall_at_5": mean("recall_at_5"),
               "baseline_queries_with_any_relevant_hit": sum(r["baseline_keyword_relevant"] > 0 for r in ok),
               "median_latency_s": statistics.median(r["latency_ms"] for r in ok) / 1000 if ok else None,
               "labels": "automatic (silver): literal clinical-term match; no human labels"}
    meta["finished_utc"] = datetime.now().astimezone().isoformat()
    (out_dir / "metadata.json").write_text(json.dumps(meta, indent=2, default=str))
    (out_dir / "results.json").write_text(json.dumps(results, indent=2, default=str))
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2))
    with open(out_dir / "labeling_sheet.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(sheet[0]) if sheet else ["query"]); w.writeheader(); w.writerows(sheet)
    print(f"\nSUMMARY {json.dumps({k: v for k, v in summary.items() if k != 'labels'})}\nSaved to {out_dir}")


if __name__ == "__main__":
    main()
