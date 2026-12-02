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

## How to use

Run the commands below from this folder.

Install dependencies with Python 3.12 or newer:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

Log into Databricks using the CLI with access to the MIMIC tables. For a new setup, copy the example config and fill in your profile, warehouse, catalog and schema:

```sh
cp .env.example .env
```

Keep `.env` on your computer. It is excluded from Git; `.env.example` is the shared template.

Start the server:

```sh
./run_mcp.sh
```

The server waits for MCP requests. To connect a client, use `mcp_client_config.json` with this folder as the client's server working directory. Its paths are relative to this folder.

Local use is through stdio. Each person signs in with their own Databricks CLI profile. The server checks the SQL user identity and applies that user's table permissions. Local mode cannot serve tools over HTTP with the owner's credentials. For a shared service, see **Hosted use** below.

## Access, privacy and audit

Every MCP tool response includes an access notice: the output reflects the current user's Databricks permissions and may be incomplete. The data owner can help with missing access.

Research cohorts below 11 patients return a suppression marker instead of rows or exact counts. This includes empty cohorts, so the marker does not confirm whether any patient matched. Larger summaries hide small cells and their complements together. Corresponding percentages, intervals, tests and sparse standardized results are withheld when they could expose hidden cells. The researcher role receives counts from `search_cohort`, with summaries available through `get_cohort_overview`. Patient-level cohort rows require the admin role; patient-specific tools require physician/admin access. This prevents a summary-only user from reconstructing suppressed breakdowns by downloading the cohort's individual rows.

The server compares a user's cohort memberships within the access window. A new cohort that adds or removes fewer than 11 patients relative to a recent released cohort is refused. Repeated calls also share a persistent per-user budget, including across new sessions. Each user can retain up to 20 distinct cohorts and 64 MB of compressed membership history per source/window, so the privacy check also has a bounded memory cost. Memberships contain keyed hashes rather than raw patient IDs. These controls limit disclosure through repeated queries; they are not differential privacy or a substitute for institutional data-access rules.

Default limits are 100 returned rows per call, 500 per session, 500 per user per hour, and 100 calls per user per hour. Source and summary rows, including nested rows, count toward the limits; a summary without row lists counts as one row. A tool data payload over 1 MB is refused. Whole notes are preserved. A response that exceeds a hard cap is refused rather than partially returned; narrow the query or request fewer notes. Counts, limits and the window length are configurable in `.env.example`.

Each call has one audit event with time, verified SQL user, credential type, tool, redacted arguments, returned row count, status, duration and analysis ID when available. Patient identifiers and free text are HMAC-hashed with a persistent private key. Notes, tokens, passwords and raw SQL are excluded. SQL statements carry the event ID as a query tag, and their statement IDs are attached to the event. Failed or refused calls are recorded too. A storage failure prevents the response from being released.

Local audit and budget state lives in `data/governance/audit.sqlite`, excluded from Git. Keep this directory between restarts. To see calls, refusals, suppressed outputs and latency:

```sh
.venv/bin/python audit_report.py --hours 24
```

## Hosted use

Shared deployment supports Databricks Apps user authorization. The trusted Apps proxy supplies the delegated user token; SQL and vector-search calls use that token. The server verifies the identity with `current_user()` and never substitutes the app's service principal for a missing user token. Request headers that merely claim a username are ignored. The backend must be reachable only through the platform proxy; setting a header or an environment variable alone is not authentication. See [Databricks Apps user authorization](https://docs.databricks.com/aws/en/dev-tools/databricks-apps/auth).

Install `requirements-hosted.txt` in a Python 3.12+ runtime. Set the following as deployment configuration, keeping secrets in the platform's secret store:

| Setting | Value |
| --- | --- |
| `MCP_AUTH_MODE` | `databricks-app` |
| `MCP_TRANSPORT` | `streamable-http` |
| `MCP_HOST` | `0.0.0.0` |
| `DATABRICKS_WAREHOUSE_ID` | The warehouse accessible to the users |
| `DATABRICKS_CATALOG`, `DATABRICKS_SCHEMA` | The approved source tables |
| `MCP_STATE_DSN` | PostgreSQL connection string for persistent audit and budgets |
| `MCP_USER_ROLES` | JSON mapping of verified SQL usernames to `researcher`, `physician` or `admin` |

The platform supplies the workspace host, app name and port. Start with `python server.py`. Omit local profiles and local `.env` files from deployment. Hosted mode requires PostgreSQL so multiple processes and restarts share the audit history and budgets. Remote database connections verify TLS certificates; configure the provider's CA certificate through the PostgreSQL connection settings. Only the service and authorized audit operators should access this database.

`researcher` permits ICD lookup and the three cohort tools. `physician` permits ICD lookup and the four patient tools. `admin` permits all eight. Unlisted users are denied. These tool permissions supplement Unity Catalog; they do not grant table access. Configure user authorization for SQL, plus the needed vector-search/model-serving scopes if vector mode is enabled. Hybrid retrieval reads source notes through the user's SQL access.

A gateway configured with a shared service credential does not provide per-user SQL authorization. Confirm that the chosen client-to-service route preserves delegated user identity before accepting a shared deployment. Verify allowed and denied calls with two institutional users, table/row permissions, persistent database access and the corresponding platform audit records.

Example arguments for `search_patient_notes`:

```json
{"subject_id": 10000032, "note_type": "radiology", "limit": 5}
```

Optional filters are `note_type` (`radiology` or `discharge`), `start_date`, `end_date`, `keyword` and `hadm_id`. Dates use `YYYY-MM-DD`, including both endpoints. Use the returned `next_offset` as `offset` to get the next page.

Add `"max_chars": 8000` to limit total note text per page. Notes are returned whole; if the first note alone exceeds the budget, it is still returned with `max_chars_exceeded: true`. `next_offset` accounts for the actual number returned. Omitting `max_chars` preserves count-based pagination.

Example arguments for `get_patient_overview`:

```json
{"subject_id": 10000032, "hadm_id": 22595853}
```

`note_count` contains only verified admission links. `note_count_inferred` counts notes with a missing admission ID whose timestamp falls inside exactly one admission for the same patient, including both endpoints. The inferred first and last dates have separate fields. Multiple candidate admissions appear in `ambiguous_notes`; remaining missing or invalid links appear in `unlinked_notes`. Admission filters in note search and evidence retrieval still require a verified link.

### Semantic note search

For hybrid search, install the optional dependencies and download the medical models once:

```sh
.venv/bin/python -m pip install -r requirements-retrieval.txt
.venv/bin/python prepare_retrieval_models.py --output data/retrieval_models
```

Set `MCP_RETRIEVAL_MODEL_DIR=data/retrieval_models` in `.env`. The server resolves this path from its working directory. Model files stay on the server computer; patient text is not sent to a model API for retrieval. The returned notes go to the MCP client that requested them.

```json
{"subject_id": 10000032, "query": "Find procedures that removed fluid from the abdomen", "note_type": "radiology", "method": "hybrid", "top_k": 3, "max_chars": 12000}
```

Hybrid search reads all current notes within the requested patient and optional admission/type filters. It divides text into overlapping passages, combines BM25 keyword matches with MedCPT medical embeddings, and reranks candidates with MedCPT's cross-encoder. The models are pinned to specific versions. A source fingerprint invalidates the in-memory patient index when its input changes. Up to four patient scopes are cached per server process.

Each returned note contains its original text, best `matching_chunk`, character offsets, scores and admission-link status. Negative and uncertain statements remain unchanged. Scores measure relevance; they are not diagnostic probabilities. The optional text budget preserves whole notes, including a first note that exceeds the budget.

For another page, send the same question and filters with `next_offset` as `offset` and `search_id` as `expected_search_id`. If source information changes, the tool asks you to start again. Questions must fit the medical query encoder's 64-token limit. A scope above 5,000 notes, 10 million characters or 20,000 passages is rejected; narrow it by admission or note type. The keyword and dense stages each contribute up to 100 passages. Their union supplies up to 200 reranking candidates, with at most three passages per note. The final order combines the fused retrieval rank and reranker rank. These limits are reported in the output.

`method="auto"` is the default: it selects hybrid when `MCP_RETRIEVAL_MODEL_DIR` is set, otherwise it selects the Databricks vector index. Hybrid failures are returned to the client without silently switching methods. Specify `method="vector"` to use the index described below.

#### Databricks vector index

Set the three vector-search values in `.env`. Use an index name in the form `catalog.schema.mcp_note_index`, with letters, numbers and underscores in each part. The default embedding model is `databricks-gte-large-en`.

Build a small index first:

```sh
PATH="$PWD/.venv/bin:$PATH" .venv/bin/python build_note_index.py --subject-id 10000032
```

Repeat `--subject-id` to add more patients, or use `--all` to index all radiology and discharge notes. The script creates a Standard vector-search endpoint if needed, divides notes into overlapping passages, and creates a Delta Sync index with managed embeddings. It stores passages in `<index_name>_chunks` and embeddings in `<index_name>_writeback_table`. These are additional tables; the original MIMIC tables are unchanged. Larger datasets take more time and embedding capacity.

Run the same command to refresh after note changes. A patient-specific refresh updates that patient's indexed notes and retains other patients already indexed. `--all` refreshes the complete dataset. The script waits for the sync to finish.

Example arguments for `search_notes_semantic`:

```json
{"subject_id": 10000032, "query": "Find notes suggesting a respiratory infection", "note_type": "radiology", "top_k": 3}
```

Optional `hadm_id` restricts results to a verified admission. `top_k` is 1–100, default 10. Follow `next_offset` with the same query and filters. Start a changed query at `offset=0`. Each note appears once, ranked by its best passage score. The tool checks the original note before returning its full text. Scores reflect similarity to the query; review the text to interpret the findings.

In vector mode, results cover indexed patients only. The tool considers up to 10,000 matching passages and reports `search_truncated` if that limit is reached. An unindexed patient returns no results. Repeated pages assume the index stays unchanged. A top-k search cannot establish that a finding is absent from all patient notes.

### ICD code lookup

Look up a disease name before selecting codes for a cohort:

```json
{"disease_name": "heart failure", "limit": 10}
```

`search_icd_codes` queries `d_icd_diagnoses`. All words must appear in the English diagnosis title, in any order and ignoring case. Exact title matches come first, followed by other matches ordered by version and code. Optional `icd_version` selects `9` or `10`; omit it to search both. `limit` is 1–100, default 20. Follow `next_offset` with the same name and version to get more codes.

Each entry in `codes` contains `icd_code`, `icd_version` and `long_title`, as stored in the dictionary. Read the full titles to choose the intended diagnosis. Everyday names and abbreviations may need a medical synonym; for example, try `"malignant neoplasm lung"` for lung cancer. The tool does not expand synonyms itself. A dictionary match does not guarantee that patients have that code.

For broad disease names, confirm the intended scope before retrieving a cohort. For example, primary lung cancer, cancer that has spread to the lung, and a history of lung cancer use different codes. The server includes this guidance for the model, along with asking for missing patient IDs and keeping all requested comparison metrics in one call.

Pass a selected code and its version to `search_cohort`, `get_cohort_overview` or a filter set in `compare_cohorts`. Each current cohort filter accepts one code at a time; a broad disease can require several separate code queries.

Example arguments for `search_cohort`:

```json
{"icd_code": "1970", "icd_version": 9, "min_age": 50, "limit": 10}
```

Use the same filters with `get_cohort_overview`, without pagination arguments:

```json
{"icd_code": "1970", "icd_version": 9, "min_age": 50}
```

Both researcher tools accept `diagnosis_keyword`, `icd_code`, `icd_version`, `gender` (`F` or `M`), `min_age`, `max_age`, `start_date` and `end_date`. Omit filters to include all admissions with a patient record. All supplied conditions must match the same admission. A patient can have several matching admissions; the overview counts distinct patients separately.

`diagnosis_keyword` searches diagnosis dictionary titles using a case-insensitive literal substring. An ICD code is an exact match and requires version `9` or `10`; dots are removed, so `197.0` and `1970` match the same code. If both a keyword and code are supplied, they must match the same diagnosis. These filters select recorded diagnoses, including history codes when their wording matches.

Dates use `YYYY-MM-DD` and filter the admission date, including both endpoints. They are the shifted dates stored in MIMIC. Age limits are inclusive integers from 0 to 120, applied to `age_at_admission = anchor_age + year(admittime) - anchor_year`. This is an approximate age. MIMIC replaces anchor ages over 89 with 91; these patients are marked `age_top_coded`. Age filters and statistics include those substituted values. See the [MIMIC age fields](https://mimic.mit.edu/docs/iv/modules/hosp/patients.html).

`search_cohort` supports `limit` (1–100) and `offset`. Follow `next_offset` for more admissions. The overview covers the full matching cohort. Gender counts use distinct patients; age and length-of-stay statistics use admissions with valid values. Length of stay is the elapsed time from admission to discharge in days, including fractions. Missing or reversed dates are excluded from stay statistics. Top diagnoses include all coded diagnoses on matching admissions. Note statistics use verified admission links. For other notes, use `search_patient_notes` with the patient's ID.

Use the returned `subject_id` and `hadm_id` with `get_patient_overview` or `get_evidence` to inspect a cohort member.

### Cohort comparison

Supply two sets of the same cohort filters:

```json
{"cohort_a": {"icd_code": "1970", "icd_version": 9, "gender": "F", "min_age": 50, "max_age": 70}, "cohort_b": {"icd_code": "1970", "icd_version": 9, "gender": "M", "min_age": 50, "max_age": 70}, "metrics": ["age", "length_of_stay", "diagnosis_prevalence"], "diagnosis": {"icd_code": "4019", "icd_version": 9}}
```

The default metrics are `age` and `length_of_stay`. For `diagnosis_prevalence`, specify the target in `diagnosis` using a keyword or an ICD code with its version. Prevalence refers to recorded diagnoses on the selected admission.

Each patient contributes their earliest matching admission. Cohorts are limited to 10,000 patients each; narrow the filters if needed. Age uses Welch's t-test with a 95% confidence interval for the mean difference. Length of stay uses a two-sided Mann–Whitney U test; prevalence uses Fisher's exact test. Significance uses p-values adjusted by Holm's method across the metrics in that call, at a 0.05 threshold.

The output includes Hedges' g for age, a rank-biserial effect and bootstrap median-difference interval for stay, and a risk difference with a Newcombe interval for recorded-diagnosis prevalence. Effect directions are A minus B. Missing values have metric-specific denominators.

To compare groups with a common age/sex composition, add `"stratify_by": ["age_band", "gender"]`, or select either field. Ten-year age bands are used; top-coded ages have their own stratum. Only strata with at least two valid patients in each cohort contribute. The tool weights those strata by their pooled population and returns standardized means, differences, intervals, counts and exclusions. If comparing women with men, use age bands alone: sex strata would have no patients in common. Standardization describes an association within the supported strata and does not account for unmeasured confounders. Continuous outcomes use bootstrap intervals; binary outcomes use conservative binomial bounds that retain uncertainty when a stratum has no events. Degenerate bootstrap intervals are flagged. Intervals are pointwise across metrics, conditional on observed weights, and separate from the Holm-adjusted primary tests.

The disclosure layer applies after calculation: standardized output is withheld if any contributing stratum, exclusion or binary-outcome cell exposes a count below the configured privacy threshold. The default release threshold is 11, even though the calculation itself can handle two observations.

`reproducibility` includes the analysis plan, implementation fingerprint, package versions, selected-data fingerprint and `analysis_id`. Pass that ID as `expected_analysis_id` when repeating the same comparison. Changed inputs or analysis rules are rejected for review. The fingerprint describes the values consumed; it is not a database snapshot or an access-control mechanism.

If cohorts share patients, the tool returns descriptive summaries without independent-group tests or standardized inference, subject to the disclosure rules. Cohorts below the release threshold are suppressed. Zero age variance is labeled. Shifted dates and top-coded ages still apply.

Example arguments for `get_evidence`:

```json
{"subject_id": 10000032, "evidence_type": "diagnoses", "hadm_id": 22595853}
```

To retrieve one original note:

```json
{"subject_id": 10000032, "evidence_type": "notes", "note_id": "10000032-RR-54"}
```

To find original documentation mentioning a concept:

```json
{"subject_id": 10000032, "evidence_type": "notes", "concept": "pneumonia"}
```

`concept` is a case-insensitive literal text filter for `notes` or `diagnoses`. For related wording, use `search_notes_semantic` and then pass a returned note ID to `get_evidence`.

`hadm_id` limits evidence to a verified admission for that patient. `note_id` is only used with `notes` and must belong to the selected patient and admission, if provided. Without `hadm_id`, notes with missing or unmatched admission IDs are retained and labeled with their link status. Results use `records`, `returned_count`, `has_more` and `next_offset`. The default page size is 20; `limit` can be 1–100. Follow `next_offset` to retrieve the remaining records.

Evidence is read from the current database using the supplied IDs. To check a filtered search, use the note IDs from that search. The tool does not store earlier calls or decide whether a generated statement is correct.

The model is instructed to show the returned text when the user asks for the original note. Empty-result answers should refer to the sources and filters that were searched.
