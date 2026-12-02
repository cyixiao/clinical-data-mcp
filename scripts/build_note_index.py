import argparse
import os
import re
import time
from datetime import timedelta

from databricks.sdk.errors import NotFound
from databricks.sdk.service.vectorsearch import (
    DeltaSyncVectorIndexSpecRequest,
    EmbeddingSourceColumn,
    EndpointType,
    PipelineType,
    VectorIndexType,
)

from clinical_data_mcp.server import check_integer, query, workspace


def identifier(name):
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*){2}", name):
        raise ValueError("Use a catalog.schema.table name containing letters, numbers and underscores.")
    return ".".join(f"`{part}`" for part in name.split("."))


def build_index(subject_ids=None, all_patients=False):
    if bool(subject_ids) == bool(all_patients):
        raise ValueError("Choose --subject-id or --all.")
    for subject_id in subject_ids or []:
        check_integer(subject_id, "subject_id")
    index_name = os.environ["DATABRICKS_VECTOR_INDEX"]
    identifier(index_name)
    source_name = index_name + "_chunks"
    source = identifier(source_name)
    endpoint = os.environ.get("DATABRICKS_VECTOR_ENDPOINT", "clinical-notes")
    model = os.environ.get("DATABRICKS_EMBEDDING_ENDPOINT", "databricks-gte-large-en")
    marker = "Clinical Data MCP note chunks v1"
    query(f"""CREATE TABLE IF NOT EXISTS {source} (
        chunk_id STRING, note_id STRING, subject_id BIGINT, hadm_id BIGINT,
        note_category STRING, charttime STRING, chunk_text STRING, text_sha256 STRING
    ) USING DELTA COMMENT '{marker}' TBLPROPERTIES ('delta.enableChangeDataFeed' = 'true')""", {})
    description = query(f"DESCRIBE TABLE EXTENDED {source}", {})
    if not any(row.get("col_name") == "Comment" and row.get("data_type") == marker for row in description):
        raise ValueError("The source table is not owned by this script. Choose a different index name.")
    values = {f"subject_{i}": value for i, value in enumerate(sorted(set(subject_ids or [])))}
    scope = "subject_id IN (" + ", ".join(":" + key for key in values) + ")" if values else "TRUE"
    query(f"""MERGE INTO {source} target USING (
        WITH notes AS (
            SELECT 'radiology' AS note_category, note_id, subject_id, hadm_id, charttime, text
            FROM radiology WHERE {scope}
            UNION ALL
            SELECT 'discharge' AS note_category, note_id, subject_id, hadm_id, charttime, text
            FROM discharge WHERE {scope}
        ), chunks AS (
            SELECT n.note_id, n.subject_id,
                   CASE WHEN a.subject_id = n.subject_id THEN n.hadm_id ELSE NULL END AS hadm_id,
                   n.note_category, CAST(n.charttime AS STRING) AS charttime,
                   n.text, explode(sequence(1, length(n.text), 1800)) AS start_pos
            FROM notes n LEFT JOIN admissions a ON n.hadm_id = a.hadm_id
            WHERE n.text IS NOT NULL AND length(trim(n.text)) > 0
        )
        SELECT concat(note_category, ':', note_id, ':', CAST(start_pos AS STRING)) AS chunk_id,
               note_id, subject_id, hadm_id, note_category, charttime,
               substring(text, start_pos, 2000) AS chunk_text, sha2(text, 256) AS text_sha256
        FROM chunks
    ) source ON target.chunk_id = source.chunk_id
    WHEN MATCHED AND (target.text_sha256 <> source.text_sha256
      OR NOT (target.hadm_id <=> source.hadm_id) OR NOT (target.charttime <=> source.charttime))
      THEN UPDATE SET *
    WHEN NOT MATCHED THEN INSERT *
    WHEN NOT MATCHED BY SOURCE AND {('target.' + scope) if values else 'TRUE'} THEN DELETE
    """, values)
    summary = query(f"""SELECT count(*) AS chunks, count(DISTINCT note_id) AS notes,
                            count(DISTINCT subject_id) AS patients FROM {source}""", {})[0]
    if not summary["chunks"]:
        raise ValueError("No nonempty notes were found for the requested patients.")
    print(f"Source ready: {summary}", flush=True)
    w = workspace()
    endpoints = {item.name: item for item in w.vector_search_endpoints.list_endpoints()}
    if endpoint not in endpoints:
        print("Creating vector search endpoint.", flush=True)
        w.vector_search_endpoints.create_endpoint(endpoint, EndpointType.STANDARD).result(timeout=timedelta(minutes=30))
    elif endpoints[endpoint].endpoint_type != EndpointType.STANDARD:
        raise ValueError("Use a STANDARD endpoint for the patient metadata filters.")
    try:
        index = w.vector_search_indexes.get_index(index_name)
    except NotFound:
        index = None
    if index is None:
        w.vector_search_indexes.create_index(
            index_name, endpoint, "chunk_id", VectorIndexType.DELTA_SYNC,
            delta_sync_index_spec=DeltaSyncVectorIndexSpecRequest(
                source_table=source_name, pipeline_type=PipelineType.TRIGGERED,
                embedding_source_columns=[EmbeddingSourceColumn(name="chunk_text", embedding_model_endpoint_name=model)],
                embedding_writeback_table=index_name + "_writeback_table",
            ),
        )
        print("Index created; waiting for embeddings and initial sync.", flush=True)
    else:
        spec = index.delta_sync_index_spec
        if (index.endpoint_name != endpoint or spec is None or spec.source_table != source_name
                or not spec.embedding_source_columns
                or spec.embedding_source_columns[0].embedding_model_endpoint_name != model):
            raise ValueError("Existing index settings differ. Choose a new index name.")
        w.vector_search_indexes.sync_index(index_name)
        print("Index refresh requested.", flush=True)
    deadline = time.monotonic() + 1800
    while time.monotonic() < deadline:
        status = w.api_client.do("GET", "/api/2.0/vector-search/indexes/" + index_name).get("status", {})
        if (status.get("ready") and status.get("detailed_state") == "ONLINE_NO_PENDING_UPDATE"
                and status.get("indexed_row_count") == summary["chunks"]):
            print(f"Index ready: {index_name}; indexed chunks: {summary['chunks']}", flush=True)
            return summary
        if "FAILED" in status.get("detailed_state", ""):
            raise RuntimeError(f"Index sync failed: {status.get('message')}")
        time.sleep(10)
    raise TimeoutError("Index is still preparing. Check its status in Databricks before semantic search.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--subject-id", type=int, action="append")
    group.add_argument("--all", action="store_true")
    args = parser.parse_args()
    build_index(args.subject_id, args.all)
