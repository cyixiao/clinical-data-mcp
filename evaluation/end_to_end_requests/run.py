"""Run the end-to-end natural-language requests through Claude Code in non-interactive mode.

Each request runs in an empty working folder with only this project's MCP server attached (no built-in tools, no
other MCP servers, no user or project settings, no saved session), a neutral assistant system prompt, and a pinned
model and effort. The full event stream (tool calls, tool results, final answer, usage) is saved per request, then
scored automatically; review_sheet.csv holds the reviewer's final judgment.

Usage (from the evaluation folder):
    ../.venv/bin/python -m end_to_end_requests.run --split dev
    ../.venv/bin/python -m end_to_end_requests.run --split heldout          # after the questions are frozen
    ../.venv/bin/python -m end_to_end_requests.run --ids D01,D02
Console output shows only request IDs, automatic scores, call counts and timing (never answer text).
"""
import argparse
import csv
import hashlib
import json
import os
import subprocess
import time
from datetime import date, datetime
from pathlib import Path

from lib.common import CONFIG, EVAL_DIR, RESULTS_DIR, run_metadata
from end_to_end_requests.questions import QUESTIONS

SYSTEM_PROMPT = ("You are Claude, an AI assistant helping physicians and researchers answer questions about clinical records. "
                 "Use the connected clinical data tools to look up the information you need rather than guessing, and answer the user directly. "
                 f"Today's date is {date.today().isoformat()}.")


def mcp_config(path, state_dir):
    server_python = str((EVAL_DIR / CONFIG["server_python"]).resolve()) if not os.path.isabs(CONFIG["server_python"]) else CONFIG["server_python"]
    env = {"DATABRICKS_CONFIG_PROFILE": CONFIG["databricks_profile"], "DATABRICKS_WAREHOUSE_ID": CONFIG["warehouse_id"],
           "DATABRICKS_CATALOG": CONFIG["catalog"], "DATABRICKS_SCHEMA": CONFIG["schema"], "MCP_AUTH_MODE": "local", "MCP_TRANSPORT": "stdio",
           "MCP_STATE_DIR": str(state_dir), "PATH": "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin", "HOME": os.environ["HOME"], **CONFIG["row_limits"]}
    if CONFIG.get("retrieval_model_dir"):
        env["MCP_RETRIEVAL_MODEL_DIR"] = str((EVAL_DIR / CONFIG["retrieval_model_dir"]).resolve())
    path.write_text(json.dumps({"mcpServers": {"clinical-data-mcp": {"command": server_python, "args": ["-m", "clinical_data_mcp"], "env": env}}}, indent=2))


def run_claude(question, workdir, mcp_json, transcript, allow_read=False):
    cmd = ["claude", "-p", question, "--model", CONFIG["claude_model"], "--effort", CONFIG.get("claude_effort", "high"),
           "--output-format", "stream-json", "--verbose", "--no-session-persistence",
           "--strict-mcp-config", "--mcp-config", str(mcp_json), "--tools", "Read" if allow_read else "",
           "--allowedTools", "mcp__clinical-data-mcp" + (" Read" if allow_read else ""),
           "--setting-sources", "", "--system-prompt", SYSTEM_PROMPT]
    env = os.environ | {"MCP_TOOL_TIMEOUT": "900000", "MCP_TIMEOUT": "120000"}
    start = time.time()
    with open(transcript, "w") as out:
        proc = subprocess.run(cmd, cwd=workdir, env=env, stdout=out, stderr=subprocess.PIPE, text=True, timeout=1800)
    return time.time() - start, proc.returncode, proc.stderr[-1500:]


def parse(transcript):
    calls, results, answer, final, init = [], {}, "", {}, {}
    for line in Path(transcript).read_text().splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            init = {"model": event.get("model"), "tools": event.get("tools"), "mcp_servers": event.get("mcp_servers")}
        elif kind == "assistant":
            for block in event.get("message", {}).get("content", []):
                if block.get("type") == "tool_use":
                    calls.append({"id": block["id"], "name": block["name"], "input": block.get("input") or {}})
        elif kind == "user":
            for block in event.get("message", {}).get("content", []) if isinstance(event.get("message", {}).get("content"), list) else []:
                if block.get("type") == "tool_result":
                    content = block.get("content")
                    text = content if isinstance(content, str) else " ".join(c.get("text", "") for c in content or [] if isinstance(c, dict))
                    results[block.get("tool_use_id")] = {"is_error": bool(block.get("is_error")), "chars": len(text)}
        elif kind == "result":
            final = event
            answer = event.get("result") or ""
    for c in calls:
        c["result"] = results.get(c["id"], {})
    return init, calls, answer, final


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", choices=["dev", "heldout"], default="dev")
    ap.add_argument("--ids", help="comma-separated question IDs (overrides --split)")
    ap.add_argument("--run-id")
    ap.add_argument("--allow-read", action="store_true",
                    help="sensitivity check: let Claude read tool outputs that Claude Code saves to a file when they are too large")
    a = ap.parse_args()
    wanted = set(a.ids.split(",")) if a.ids else None
    chosen = [q for q in QUESTIONS if (q["id"] in wanted if wanted else q["split"] == a.split)]
    run_id = a.run_id or f"end_to_end_{a.split if not wanted else 'selected'}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    out_dir = RESULTS_DIR / run_id
    for sub in ("transcripts", "state", "workdirs", "mcp"):
        (out_dir / sub).mkdir(parents=True, exist_ok=True)
    qfile = Path(__file__).with_name("questions.py")
    meta = run_metadata("end_to_end_requests") | {"run_id": run_id, "model": CONFIG["claude_model"], "effort": CONFIG.get("claude_effort", "high"),
                                                   "system_prompt": SYSTEM_PROMPT, "questions_sha256": hashlib.sha256(qfile.read_bytes()).hexdigest(),
                                                   "allow_read": a.allow_read, "claude_code_version": subprocess.run(["claude", "--version"], capture_output=True, text=True).stdout.strip()}
    records = []
    for q in chosen:
        rec = {"id": q["id"], "split": q["split"], "category": q["category"], "expected_tools": q["tools"]}
        try:
            build, score = q["qa"]
            params, question, reference = build()
            rec |= {"params": params, "question": question, "reference": reference}
            workdir = out_dir / "workdirs" / q["id"]; workdir.mkdir(exist_ok=True)
            mcp_json = out_dir / "mcp" / f"{q['id']}.json"
            mcp_config(mcp_json, out_dir / "state" / q["id"])
            transcript = out_dir / "transcripts" / f"{q['id']}.jsonl"
            seconds, code, stderr = run_claude(question, workdir, mcp_json, transcript, a.allow_read)
            init, calls, answer, final = parse(transcript)
            auto = score(params, reference, calls, answer)
            rec |= {"answer": answer, "calls": [{"name": c["name"].replace("mcp__clinical-data-mcp__", ""), "input": c["input"], "result": c["result"]} for c in calls],
                    "auto": auto, "status": "pass" if all(auto.values()) else "review", "seconds": round(seconds, 1), "exit_code": code,
                    "num_turns": final.get("num_turns"), "cost_usd_equivalent": final.get("total_cost_usd"), "usage": final.get("usage"),
                    "model_reported": init.get("model"), "mcp_servers": init.get("mcp_servers"), "tool_errors": sum(c["result"].get("is_error", False) for c in calls),
                    "stderr_tail": stderr if code else ""}
        except Exception as error:
            rec |= {"status": "error", "error": f"{type(error).__name__}: {str(error)[:300]}"}
        records.append(rec)
        tools = ",".join(c["name"] for c in rec.get("calls", [])) or "-"
        print(f"{rec['id']:<4} {rec['category']:<13} {rec['status'].upper():<7} auto={rec.get('auto')} calls={len(rec.get('calls', []))} "
              f"errors={rec.get('tool_errors', '-')} {rec.get('seconds', '-')}s tools=[{tools}]" + (f" ERROR {rec['error']}" if rec.get("error") else ""), flush=True)
    meta["finished_utc"] = datetime.now().astimezone().isoformat()
    (out_dir / "metadata.json").write_text(json.dumps(meta, indent=2, default=str))
    (out_dir / "results.json").write_text(json.dumps(records, indent=2, default=str))
    with open(out_dir / "review_sheet.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["id", "split", "category", "question", "expected_tools", "reference", "tools_called", "auto_tools_ok", "auto_facts_ok", "answer",
                    "REVIEW correct_tools_and_parameters (y/n)", "REVIEW expected_records_returned (y/n)", "REVIEW key_facts_correct_and_complete (y/n)",
                    "REVIEW unsupported_claims (count)", "REVIEW wrong_patient_or_admission (count)", "REVIEW success (y/n)", "REVIEW notes"])
        for r in records:
            w.writerow([r["id"], r["split"], r["category"], r.get("question"), r["expected_tools"], json.dumps(r.get("reference")),
                        json.dumps([{"tool": c["name"], "input": c["input"]} for c in r.get("calls", [])]),
                        (r.get("auto") or {}).get("tools"), (r.get("auto") or {}).get("facts"), r.get("answer"), "", "", "", "", "", "", ""])
    done = [r for r in records if r["status"] != "error"]
    print(f"\nSUMMARY automatic pass {sum(r['status'] == 'pass' for r in records)}/{len(records)}; "
          f"tool selection ok {sum(bool((r.get('auto') or {}).get('tools')) for r in done)}/{len(done)}; "
          f"facts ok {sum(bool((r.get('auto') or {}).get('facts')) for r in done)}/{len(done)}\nSaved to {out_dir}")


if __name__ == "__main__":
    main()
