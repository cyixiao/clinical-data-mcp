"""Load the prepared MIMIC Parquet files into Databricks and validate the eight tables.

Steps (each is safe to re-run; nothing existing is overwritten):
    reference  compute aggregate reference statistics from the local Parquet files (no row values are stored)
    upload     create the Unity Catalog volume if needed and upload the Parquet parts, verifying each file's size
    create     CREATE TABLE IF NOT EXISTS for the eight tables with explicit columns and types
    validate   compare the tables with the reference: schema and column order, row and null counts, unique note IDs,
               total note-text length, line breaks, timestamp ranges and admission/patient linkage

Settings come from .env (or the environment): DATABRICKS_CONFIG_PROFILE, DATABRICKS_WAREHOUSE_ID, DATABRICKS_CATALOG,
DATABRICKS_SCHEMA, and optionally MCP_DATA_VOLUME (default mimic_parquet).

Usage, from the repository root:
    .venv/bin/python scripts/load_mimic_tables.py reference --source <parquet dir> --output data/mimic_reference.json
    .venv/bin/python scripts/load_mimic_tables.py upload --source <parquet dir>
    .venv/bin/python scripts/load_mimic_tables.py create
    .venv/bin/python scripts/load_mimic_tables.py validate --reference data/mimic_reference.json
The Parquet directory has one folder per table (patients/, admissions/, ...) containing part-*.parquet files.
"""
import argparse
import json
import os
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

TS = "TIMESTAMP_NTZ"
NOTE = [("note_id", "STRING"), ("subject_id", "BIGINT"), ("hadm_id", "BIGINT"), ("note_type", "STRING"),
        ("note_seq", "BIGINT"), ("charttime", TS), ("storetime", TS), ("text", "STRING")]
DETAIL = [("note_id", "STRING"), ("subject_id", "BIGINT"), ("field_name", "STRING"), ("field_value", "STRING"), ("field_ordinal", "BIGINT")]
TABLES = {
    "patients": [("subject_id", "BIGINT"), ("gender", "STRING"), ("anchor_age", "BIGINT"), ("anchor_year", "BIGINT"),
                 ("anchor_year_group", "STRING"), ("dod", "DATE")],
    "admissions": [("subject_id", "BIGINT"), ("hadm_id", "BIGINT"), ("admittime", TS), ("dischtime", TS), ("deathtime", TS),
                   ("admission_type", "STRING"), ("admit_provider_id", "STRING"), ("admission_location", "STRING"),
                   ("discharge_location", "STRING"), ("insurance", "STRING"), ("language", "STRING"), ("marital_status", "STRING"),
                   ("race", "STRING"), ("edregtime", TS), ("edouttime", TS), ("hospital_expire_flag", "BIGINT")],
    "d_icd_diagnoses": [("icd_code", "STRING"), ("icd_version", "BIGINT"), ("long_title", "STRING")],
    "diagnoses_icd": [("subject_id", "BIGINT"), ("hadm_id", "BIGINT"), ("seq_num", "BIGINT"), ("icd_code", "STRING"), ("icd_version", "BIGINT")],
    "discharge": NOTE, "radiology": NOTE, "discharge_detail": DETAIL, "radiology_detail": DETAIL,
}
SOURCE = {t: "MIMIC-IV 3.1 hosp" for t in ("patients", "admissions", "d_icd_diagnoses", "diagnoses_icd")}


def settings():
    load_dotenv(Path.cwd() / ".env")
    missing = [k for k in ("DATABRICKS_WAREHOUSE_ID", "DATABRICKS_CATALOG", "DATABRICKS_SCHEMA") if not os.environ.get(k)]
    if missing:
        sys.exit("Missing settings: " + ", ".join(missing))
    c, s = os.environ["DATABRICKS_CATALOG"], os.environ["DATABRICKS_SCHEMA"]
    return c, s, f"/Volumes/{c}/{s}/{os.environ.get('MCP_DATA_VOLUME', 'mimic_parquet')}"


def workspace():
    from databricks.sdk import WorkspaceClient
    return WorkspaceClient(profile=os.environ.get("DATABRICKS_CONFIG_PROFILE"))


def run_sql(w, statement):
    catalog, schema, _ = settings()
    api = w.statement_execution
    r = api.execute_statement(warehouse_id=os.environ["DATABRICKS_WAREHOUSE_ID"], catalog=catalog, schema=schema,
                              statement=statement, wait_timeout="50s")
    while r.status.state.value in {"PENDING", "RUNNING"}:
        time.sleep(3)
        r = api.get_statement(r.statement_id)
    if r.status.state.value != "SUCCEEDED":
        raise RuntimeError(f"{r.status.state.value}: {r.status.error.message if r.status.error else ''}"[:500])
    cols = [c.name for c in r.manifest.schema.columns] if r.manifest and r.manifest.schema else []
    return [dict(zip(cols, v)) for v in ((r.result.data_array if r.result else None) or [])]


def reference(source, output):
    import pyarrow.compute as pc
    import pyarrow.dataset as ds
    out = {}
    hadm = set(ds.dataset(f"{source}/admissions").to_table(columns=["hadm_id"]).column("hadm_id").to_pylist())
    subjects = set(ds.dataset(f"{source}/patients").to_table(columns=["subject_id"]).column("subject_id").to_pylist())
    for table in TABLES:
        d = ds.dataset(f"{source}/{table}", format="parquet")
        ref = {"rows": d.count_rows(), "nulls": {}}
        for name in d.schema.names:
            col = d.to_table(columns=[name]).column(name)
            ref["nulls"][name] = col.null_count
            if str(col.type).startswith(("timestamp", "date")) and name in ("admittime", "charttime"):
                ref.setdefault("ranges", {})[name] = [str(pc.min(col)), str(pc.max(col))]
            if name == "text":
                ref["text_chars"] = int(pc.sum(pc.utf8_length(col)).as_py())
                ref["text_with_newline"] = int(pc.sum(pc.cast(pc.match_substring(col, "\n"), "int64")).as_py())
            if name == "note_id" and table in ("discharge", "radiology"):
                ref["distinct_note_id"] = len(pc.unique(col))
        if table in ("discharge", "radiology"):
            t = d.to_table(columns=["subject_id", "hadm_id"]).to_pydict()
            ref["linkage"] = {"hadm_id_missing": sum(h is None for h in t["hadm_id"]),
                              "hadm_matched_rows": sum(h is not None and h in hadm for h in t["hadm_id"]),
                              "patient_unmatched_rows": sum(s not in subjects for s in t["subject_id"])}
        out[table] = ref
        print(f"reference {table}: {ref['rows']} rows", flush=True)
    Path(output).parent.mkdir(parents=True, exist_ok=True)
    Path(output).write_text(json.dumps(out, indent=1))
    print("Reference written:", output)


def upload(source):
    catalog, schema, volume = settings()
    w = workspace()
    run_sql(w, f"CREATE VOLUME IF NOT EXISTS {catalog}.{schema}.{volume.rsplit('/', 1)[1]}")
    for table in TABLES:
        for part in sorted(Path(source, table).glob("part-*.parquet")):
            target, size = f"{volume}/{table}/{part.name}", part.stat().st_size
            try:
                remote = w.files.get_metadata(target).content_length
            except Exception:
                remote = None
            if remote == size:
                print(f"skip  {table}/{part.name} (already uploaded)"); continue
            if remote is not None:
                sys.exit(f"stop  {table}/{part.name}: a different file exists remotely; not overwriting")
            start = time.time()
            with open(part, "rb") as fh:
                w.files.upload(target, fh, overwrite=False)
            if w.files.get_metadata(target).content_length != size:
                sys.exit(f"fail  {table}/{part.name}: remote size differs after upload")
            print(f"ok    {table}/{part.name} ({size} bytes, {time.time() - start:.0f}s)", flush=True)
    print("Upload complete and verified.")


def create():
    catalog, schema, volume = settings()
    w = workspace()
    existing = {r["tableName"] for r in run_sql(w, f"SHOW TABLES IN {catalog}.{schema}")}
    for table, cols in TABLES.items():
        if table in existing:
            print(f"skip  {table}: already exists (not replaced)"); continue
        select = ", ".join(f"CAST({c} AS {t}) AS {c}" for c, t in cols)
        comment = f"{SOURCE.get(table, 'MIMIC-IV-Note 2.2 note')} / {table}"
        run_sql(w, f"CREATE TABLE IF NOT EXISTS {catalog}.{schema}.{table} COMMENT '{comment}' AS SELECT {select} "
                   f"FROM read_files('{volume}/{table}/', format => 'parquet')")
        print(f"ok    {table} created", flush=True)


def validate(reference_file):
    ref = json.loads(Path(reference_file).read_text())
    w = workspace()
    results = []

    def check(label, got, expected):
        results.append(got == expected)
        print(f"{'PASS' if got == expected else 'FAIL'}  {label}" + ("" if got == expected else f": got {got}, expected {expected}"))

    for table, cols in TABLES.items():
        desc = [(r["col_name"], r["data_type"]) for r in run_sql(w, f"DESCRIBE TABLE {table}") if r["col_name"] and not r["col_name"].startswith("#")]
        check(f"{table} schema (names, order, types)", desc[:len(cols)], [(c, t.lower()) for c, t in cols])
        agg = run_sql(w, f"SELECT count(*) AS n, " + ", ".join(f"count_if({c} IS NULL) AS `{c}`" for c, _ in cols) + f" FROM {table}")[0]
        check(f"{table} row count", int(agg.pop("n")), ref[table]["rows"])
        check(f"{table} null counts", {k: int(v) for k, v in agg.items()}, ref[table]["nulls"])
    for table in ("discharge", "radiology"):
        r = run_sql(w, f"""SELECT count(DISTINCT note_id) AS distinct_note_id, sum(length(text)) AS text_chars,
                           count_if(instr(text, char(10)) > 0) AS text_with_newline,
                           CAST(min(charttime) AS STRING) AS lo, CAST(max(charttime) AS STRING) AS hi FROM {table}""")[0]
        for key in ("distinct_note_id", "text_chars", "text_with_newline"):
            check(f"{table} {key}", int(r[key]), ref[table][key])
        check(f"{table} charttime range", [r["lo"], r["hi"]], ref[table]["ranges"]["charttime"])
        link = run_sql(w, f"""SELECT count_if(n.hadm_id IS NULL) AS hadm_id_missing, count_if(a.hadm_id IS NOT NULL) AS hadm_matched_rows,
                              count_if(p.subject_id IS NULL) AS patient_unmatched_rows FROM {table} n
                              LEFT JOIN admissions a ON n.hadm_id = a.hadm_id LEFT JOIN patients p ON n.subject_id = p.subject_id""")[0]
        check(f"{table} linkage", {k: int(v) for k, v in link.items()}, ref[table]["linkage"])
    keys = run_sql(w, """SELECT (SELECT count(*) - count(DISTINCT subject_id) FROM patients) AS patient_duplicates,
                                (SELECT count(*) - count(DISTINCT hadm_id) FROM admissions) AS admission_duplicates,
                                (SELECT count(*) - count(DISTINCT icd_code, icd_version) FROM d_icd_diagnoses) AS dictionary_duplicates""")[0]
    check("unique patient, admission and dictionary keys", {k: int(v) for k, v in keys.items()},
          {"patient_duplicates": 0, "admission_duplicates": 0, "dictionary_duplicates": 0})
    print(f"\n{sum(results)}/{len(results)} checks passed")
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="step", required=True)
    p = sub.add_parser("reference"); p.add_argument("--source", required=True); p.add_argument("--output", default="data/mimic_reference.json")
    p = sub.add_parser("upload"); p.add_argument("--source", required=True)
    sub.add_parser("create")
    p = sub.add_parser("validate"); p.add_argument("--reference", default="data/mimic_reference.json")
    args = parser.parse_args()
    if args.step != "reference":
        settings()
    {"reference": lambda: reference(args.source, args.output), "upload": lambda: upload(args.source),
     "create": create, "validate": lambda: validate(args.reference)}[args.step]()
