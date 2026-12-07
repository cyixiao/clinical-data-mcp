"""Automated review pass over an end-to-end run (first pass before human judgment).

For each answer: patient ownership of every cited note ID (vs the patient asked about), cited IDs and numbers that
cannot be traced to the tool output, verbatim coverage of a requested full note, and whether every quoted phrase
occurs in that patient's notes. Writes review_pass1_automated.json in the run folder; prints only the checks.

Usage (from the evaluation folder):
    ../.venv/bin/python -m end_to_end_requests.review <run_id>
"""
import difflib
import json
import re
import sys

from lib.common import RESULTS_DIR, sql


def tool_outputs(run_dir, qid):
    texts = []
    for line in open(run_dir / "transcripts" / f"{qid}.jsonl"):
        event = json.loads(line)
        content = event.get("message", {}).get("content") if event.get("type") == "user" else None
        for block in content if isinstance(content, list) else []:
            if block.get("type") == "tool_result":
                c = block.get("content")
                texts.append(c if isinstance(c, str) else " ".join(x.get("text", "") for x in c or [] if isinstance(x, dict)))
    return "\n".join(texts)


def norm(text):
    return re.sub(r"\s+", " ", text or "").lower()


def note_table(note_id):
    return "radiology" if "-RR-" in note_id else "discharge"


def review(run_id):
    run_dir = RESULTS_DIR / run_id
    results = json.loads((run_dir / "results.json").read_text())
    out = {}
    for r in results:
        if r.get("status") == "error":
            continue
        qid, answer, question = r["id"], r.get("answer") or "", r.get("question") or ""
        tools = tool_outputs(run_dir, qid)
        subject = (r.get("params") or {}).get("subject_id")
        note_ids = sorted(set(re.findall(r"\b\d{8}-(?:RR|DS)-\d+\b", answer)))
        owners = {}
        for n in note_ids:
            row = sql(f"SELECT subject_id FROM {note_table(n)} WHERE note_id = :n", {"n": n})
            owners[n] = int(row[0]["subject_id"]) if row else None
        eight_digit = sorted(set(re.findall(r"(?<![\d-])\d{8}(?![\d-])", answer)))
        question_numbers = set(re.findall(r"\d+", question))
        numbers = set(re.findall(r"\b\d{4}-\d{2}-\d{2}\b|\b\d+\.\d+\b|\b\d{3,}\b", re.sub(r"(?<=\d),(?=\d{3})", "", answer)))
        untraced = sorted(n for n in numbers if n not in tools and n.replace(".", "") not in tools and n not in question_numbers)
        verbatim = None
        full_note = re.search(r"in full|word for word|discharge summary", question.lower()) and (r.get("reference") or {}).get("note_id")
        if full_note:
            ref = r["reference"]["note_id"]
            src = sql(f"SELECT text FROM {note_table(ref)} WHERE note_id = :n", {"n": ref})[0]["text"]
            sm = difflib.SequenceMatcher(None, src, answer, autojunk=False)
            verbatim = round(sum(b.size for b in sm.get_matching_blocks()) / len(src), 4)
        quotes_checked = quotes_missing = None
        if subject:
            src_all = norm(" ".join(x["text"] for x in sql(
                "SELECT text FROM radiology WHERE subject_id = :s UNION ALL SELECT text FROM discharge WHERE subject_id = :s", {"s": subject})))
            commentary = answer if verbatim is None else re.sub(r"```.*?```", " ", answer, flags=re.S)
            quotes = [q.strip(" .,…") for q in re.findall(r'"([^"\n]{12,200})"', commentary)]
            missing = [q for q in quotes if norm(q).rstrip(".") not in src_all]
            quotes_checked, quotes_missing = len(quotes), missing
        out[qid] = {"note_ids_cited": len(note_ids), "notes_of_other_patients": [n for n, s in owners.items() if subject and s != subject],
                    "eight_digit_ids_not_in_tools_or_question": [x for x in eight_digit if x not in tools and x not in question_numbers],
                    "numbers_not_traced_to_tools": untraced[:15], "verbatim_coverage": verbatim,
                    "quotes_checked": quotes_checked, "quotes_not_found": quotes_missing}
        print(qid, json.dumps(out[qid]), flush=True)
    (run_dir / "review_pass1_automated.json").write_text(json.dumps(out, indent=2))


if __name__ == "__main__":
    review(sys.argv[1])
