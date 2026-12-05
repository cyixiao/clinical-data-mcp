# Clinical Data MCP

Eight tools for finding ICD codes, searching MIMIC records, summarizing patients and comparing cohorts.

## What it does

- **`search_patient_notes`** finds a patient's radiology reports and discharge summaries by note type, date, keyword or admission ID. It returns original text, IDs and dates, newest first. Optional `max_chars` limits the amount of note text per page.
- **`get_patient_overview`** returns patient information, admissions, recorded diagnoses, and note counts and date ranges. For notes missing an admission ID, it checks whether the note date falls within one of that patient's admissions. Inferred counts are separate from verified counts.
- **`search_notes_semantic`** searches a patient's notes by meaning. Hybrid search combines keywords, medical embeddings and a medical reranker over current source notes. It returns full original notes, IDs, dates, matching passages and relevance scores. Databricks vector search remains available.
- **`search_icd_codes`** looks up disease names in the MIMIC diagnosis dictionary and returns candidate ICD codes, versions and full titles. It searches both ICD-9 and ICD-10 unless a version is specified.
- **`search_cohort`** finds admissions matching diagnosis, gender, age and admission date filters. Each row contains a patient ID and admission ID, demographic fields and admission dates. Results are ordered by patient ID and admission ID, with 20 admissions per page by default.
- **`get_cohort_overview`** summarizes all admissions matching the same filters. It returns patient and admission counts, gender counts, age and length-of-stay statistics, the ten most frequent coded diagnoses, and note availability.
- **`compare_cohorts`** compares two cohorts on age, length of stay or the prevalence of a specified recorded diagnosis. It returns summary statistics, effect sizes, confidence intervals and statistical tests. Optional age/sex standardization and analysis fingerprints support repeatable comparisons.
- **`get_evidence`** retrieves original `patient`, `admissions`, `diagnoses` or `notes` records. Optional `concept` searches note text or diagnosis descriptions for a literal phrase.

The tools use MIMIC tables in Databricks. Patient tools require `subject_id`; cohort tools use cohort filters.

## Repository structure

```text
src/clinical_data_mcp/   MCP server, analysis, retrieval and access controls
scripts/                Startup, data loading, indexing, model setup and audit commands
config/                 Environment and MCP client examples
requirements/           Optional retrieval, hosted and development dependencies
docs/                   Tool arguments and examples
tests/                  Offline unit tests (synthetic data, no Databricks access)
evaluation/             Accuracy, governance, authorization and retrieval evaluation against Databricks
```

`requirements.txt` pins the core dependencies. `pyproject.toml` defines the Python package.

## How to use

Run these commands from the repository root.

Install dependencies with Python 3.12 or newer:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e .
```

Log into Databricks using the CLI with access to the MIMIC tables. For a new setup, copy the example config and fill in your profile, warehouse, catalog and schema:

```sh
cp config/.env.example .env
```

Keep `.env` on your computer. It is excluded from Git; `config/.env.example` is the shared template.

Start the server:

```sh
./scripts/run_mcp.sh
```

The server waits for MCP requests. To connect a client, use `config/mcp_client_config.json` with this folder as the client's server working directory. Its paths are relative to this folder.

Local use is through stdio. Each person signs in with their own Databricks CLI profile. The server checks the SQL user identity and applies that user's table permissions. Local mode cannot serve tools over HTTP with the owner's credentials.

For governed access, register the external server as a Unity Catalog MCP Service and connect the client to the Databricks gateway endpoint. Separate Researcher and Admin services control which tools each role can call. Each user authorizes their own Databricks account. The server queries with that user's OAuth token and records the verified SQL identity. Small-cohort protection, configurable return-row limits and persistent audit apply to each call. Databricks Apps with delegated user authorization is also supported as a separate deployment option.

## Loading the data

`scripts/load_mimic_tables.py` loads the prepared Parquet files (one folder per table) into the catalog and schema named in `.env`, then validates the eight tables. Each step can be re-run safely and never overwrites existing files or tables:

```sh
.venv/bin/python scripts/load_mimic_tables.py reference --source <parquet-dir>   # aggregate statistics; needs pyarrow
.venv/bin/python scripts/load_mimic_tables.py upload --source <parquet-dir>
.venv/bin/python scripts/load_mimic_tables.py create
.venv/bin/python scripts/load_mimic_tables.py validate
```

Validation checks column names, order and types, row and null counts, unique note IDs, note-text length and line breaks, date ranges, and admission and patient linkage.

## Tests and evaluation

```sh
.venv/bin/python -m pip install -r requirements/dev.txt
.venv/bin/python -m pytest tests
```

The unit tests use a synthetic SQL backend and need no workspace or clinical data. `evaluation/` runs the tools against Databricks; see [its README](evaluation/README.md).

On Intel Macs, where the pinned torch release is unavailable, hybrid retrieval can use `requirements/retrieval-intel-mac.txt` in a separate environment, followed once by `scripts/convert_cross_encoder_safetensors.py data/retrieval_models`.

## More details

- [Tool arguments and examples](docs/tools.md)
