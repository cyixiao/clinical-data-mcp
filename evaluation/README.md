# Evaluation

Scripts that evaluate the eight tools against the MIMIC tables in Databricks. Each test set writes its results to
`results_dir` (set in `config.json`). Results contain MIMIC patient IDs and may contain note text, so keep them
outside version control and share them only within the credentialed team.

| Test set | What it checks | Run |
|---|---|---|
| `tool_accuracy/` | Each tool called with fixed parameters and compared with independent reference SQL: precision, recall, exact order, statistics and expected suppression. Cases cover common, rare, empty and edge situations (missing admission IDs, date-inferred links, missing patient records, top-coded ages, cross-patient IDs). | `python -m tool_accuracy.run --split dev` |
| `governance/run_local.py` | Small-cohort suppression, near-duplicate cohort refusal, per-call and per-session row limits (including after a restart), audit completeness and privacy, and input validation for every tool. | `python -m governance.run_local` |
| `governance/run_authorization.py` | The server in hosted (gateway) mode on localhost with a local PostgreSQL audit store: missing, forged and spoofed credentials, per-user identity, role-based tool access, researcher counts-only output, unlisted users, and audit persistence across a restart. | `python -m governance.run_authorization` |
| `semantic_relevance/` | `search_notes_semantic` (hybrid) on lay paraphrases of clinical concepts: success@k, precision@3 and recall@5 against automatic literal-term labels (no human labels; a documented limitation), and a keyword baseline. | `MCP_RETRIEVAL_MODEL_DIR=../data/retrieval_models python -m semantic_relevance.run` |

## Setup

1. Copy `config.example.json` to `config.json` and fill in the CLI profile, SQL warehouse, catalog, schema and `results_dir`.
2. Sign in with `databricks auth login --profile <profile>`.
3. From this folder, run each test set with the repository environment (`../.venv/bin/python -m ...`). Install `requirements/dev.txt` for the authorization test (local PostgreSQL via `pgserver`). Semantic relevance needs the retrieval dependencies and models (see `docs/tools.md`; on Intel Macs, `requirements/retrieval-intel-mac.txt`).

## Rules

- **Split:** held-out patients have `subject_id % 10 >= 3`; development patients have `subject_id % 10 < 3`. Patients are chosen by deterministic SQL rules, never by reading notes. Develop on `dev`; run `heldout` after the cases are frozen. Each run records the hash of the case file.
- **Reference SQL** is written from the tool specification (`docs/tools.md`), not copied from the tool code, and should be reviewed by someone other than its author.
- **Disclosure rules apply to expected answers.** Counts from 1 to 10 (and their complements) are hidden by design, so the expected answer for such cases is "suppressed" or "withheld".
- Each case uses a fresh audit store, so a privacy refusal in one case cannot affect another.
- Console output shows only case IDs, pass/fail, counts and latency. Each run saves `metadata.json` (code commit, local-change hash, package versions, configuration), detailed results, a summary and the audit trail.
