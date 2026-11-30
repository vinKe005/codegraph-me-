"""Encode R's metrics as a typed Parquet snapshot."""

import json

import pyarrow as pa
import pyarrow.parquet as pq

SCHEMA = pa.schema([
    ("id", pa.string()), ("score", pa.float64()), ("risk", pa.string()),
    ("betweenness", pa.float64()), ("pagerank", pa.float64()),
    ("fan_in", pa.int64()), ("fan_out", pa.int64()), ("churn", pa.int64()),
    ("cochange_degree", pa.int64()),
])


def write_risk(work, generation):
    rows = json.loads((work / "risk.json").read_text(encoding="utf-8"))
    table = pa.Table.from_pylist(rows, schema=SCHEMA.with_metadata({"generation": generation}))
    pq.write_table(table, work / "node_risk.parquet")
