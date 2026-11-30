import asyncio
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

from cobol_lineage.build import OUTPUT, build
from cobol_lineage.layout import layout
from mcp_proxy.query import Query, changed_paths
from mcp_proxy.server import bounded, bounded_tokens, create_server

COPYBOOK = """       01 SALES.
          05 AMOUNT PIC S9(5)V99 COMP-3.
          05 PRINTABLE REDEFINES AMOUNT PIC X(4).
          05 ITEMS OCCURS 2 TIMES.
             10 ITEM-ID PIC 9(5) BINARY.
          05 CATEGORY PIC X(3).
"""
COBOL = """IDENTIFICATION DIVISION.
PROGRAM-ID. EXPORTER.
ENVIRONMENT DIVISION.
INPUT-OUTPUT SECTION.
FILE-CONTROL.
    SELECT SALES-OUTPUT ASSIGN TO OUTDD.
DATA DIVISION.
FILE SECTION.
FD SALES-OUTPUT.
COPY SALES.
PROCEDURE DIVISION.
    STOP RUN.
"""
PYTHON = """import pandas as pd

df = pd.read_fwf("sales.txt", names=["AMOUNT", "CATEGORY"])
df["value"] = df["AMOUNT"].astype("float64")
df.to_csv("sales.csv")
other = pd.read_csv("sales.csv")
other.to_parquet("sales.parquet")
"""
R = """sales <- arrow::read_parquet("sales.parquet")
model_data <- sales |> dplyr::rename(amount = value)
fit <- lm(amount ~ CATEGORY, data = model_data)
"""


class LayoutTest(unittest.TestCase):
    def test_overlay_group_and_binary_offsets(self):
        fields = {item["name"]: item for item in layout(COPYBOOK)}
        self.assertEqual((fields["AMOUNT"]["offset"], fields["AMOUNT"]["size"],
                          fields["AMOUNT"]["scale"]), (0, 4, 2))
        self.assertEqual(fields["PRINTABLE"]["offset"], 0)
        self.assertEqual(fields["ITEMS"]["size"], 8)
        self.assertEqual(fields["CATEGORY"]["offset"], 12)
        self.assertEqual(fields["SALES"]["size"], 15)

    def test_variable_layout_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "unsupported"):
            layout("01 A.\n05 B PIC X OCCURS 1 TO 4 DEPENDING ON C.\n")


class IntegrationTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        (self.root / ".codegraph").mkdir()
        with sqlite3.connect(self.root / ".codegraph/codegraph.db") as db:
            schema = Path(__file__).resolve().parents[3] / "src/db/schema.sql"
            db.executescript(schema.read_text())
            db.executemany("""INSERT INTO nodes
                (id, kind, name, qualified_name, file_path, language, start_line, end_line,
                 start_column, end_column, signature, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 1, ?, 0)""", [
                ("etl", "file", "etl.py", "etl.py", "etl.py", "python", 1, 9, None),
                ("model", "file", "model.R", "model.R", "model.R", "r", 1, 3, None),
                ("amount", "field", "AMOUNT", "SALES.AMOUNT", "sales.cpy", "cobol", 2, 2, None),
                ("test", "function", "test_etl", "test_etl", "test_etl.py", "python", 1, 1, "test_etl()"),
            ])
            db.execute("INSERT INTO edges(source, target, kind) VALUES ('test', 'etl', 'imports')")
        self.write("sales.cpy", COPYBOOK)
        self.write("export.cbl", COBOL)
        self.write("batch.jcl", "//EXPORT EXEC PGM=EXPORTER\n//OUTDD DD DSN=ACCT.SALES,DISP=SHR\n")
        self.write("etl.py", PYTHON)
        self.write("model.R", R)
        self.write("codegraph-hybrid.json", json.dumps(dict(
            aliases={"ACCT.SALES": "sales.txt"}, critical_fields=["sales.cpy:SALES.AMOUNT"]
        )))

    def write(self, name, value):
        (self.root / name).write_text(value, encoding="utf-8")

    def test_trace_blast_and_scope(self):
        build(self.root)
        trace = "\n".join(Query(self.root).trace("sales.cpy:SALES.AMOUNT"))
        self.assertIn("model_variable, model.R:3", trace)
        self.assertIn("evidence batch.jcl:2", trace)
        self.assertIn("exact decimal precision may be lost", trace)
        query = Query(self.root, structure=True)
        self.assertIn("test_etl()", "\n".join(query.blast("etl.py", set())))
        diff = "diff --git a/etl.py b/etl.py\n--- a/etl.py\n+++ b/etl.py\n@@ -1 +1 @@\n-old\n+new\n"
        self.assertEqual(query.tests(changed_paths(self.root, diff), ["test_*.py"]),
                         ["test_etl.py covers etl.py"])

    def test_polars_and_sql_boundary(self):
        self.write("etl.py", """import polars as pl
df = pl.read_csv("sales.txt", schema={"AMOUNT": pl.String})
df = df.with_columns(pl.col("AMOUNT").cast(pl.Float64).alias("value"))
df.write_parquet("sales.parquet")
""")
        self.write("load.py", """import pandas as pd
table = pd.read_parquet("sales.parquet")
table.to_sql("daily_sales", engine)
""")
        self.write("model.R", """model_data <- DBI::dbReadTable(connection, "daily_sales")
fit <- lm(value ~ 1, data = model_data)
""")
        build(self.root)
        trace = "\n".join(Query(self.root).trace("AMOUNT"))
        self.assertIn("dataset_column, daily_sales", trace)
        self.assertIn("model_variable, model.R:2", trace)
        self.assertIn("exact decimal precision may be lost", trace)

    def test_critical_orphan_preserves_previous_snapshot(self):
        build(self.root)
        snapshot = self.root / OUTPUT / "lineage_graph.json"
        previous = snapshot.read_bytes()
        self.write("model.R", 'sales <- arrow::read_parquet("unknown.parquet")\n')
        with self.assertRaisesRegex(ValueError, "Critical field"):
            build(self.root)
        self.assertEqual(snapshot.read_bytes(), previous)

    @unittest.skipUnless(shutil.which("Rscript") or os.environ.get("HYBRID_RSCRIPT"), "Rscript unavailable")
    def test_r_outputs_match_snapshot(self):
        subprocess.run(["git", "add", "sales.cpy", "etl.py"], cwd=self.root, check=True)
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.test",
                        "commit", "-qm", "Initial layout"], cwd=self.root, check=True)
        build(self.root, analytics=True, rscript=os.environ.get("HYBRID_RSCRIPT", "Rscript"))
        query = Query(self.root, structure=True)
        self.assertTrue(query.risk_available)
        self.assertEqual(query.risk["amount"]["id"], "amount")
        self.assertTrue((self.root / OUTPUT / "hotspots.png").stat().st_size)
        build(self.root)
        self.assertFalse(Query(self.root, structure=True).risk_available)

    def test_native_and_hybrid_mcp_tools(self):
        from fastmcp import Client

        binary = os.environ.get("HYBRID_CODEGRAPH_BIN")
        if not binary:
            self.skipTest("Set HYBRID_CODEGRAPH_BIN to a built CodeGraph CLI")
        shutil.rmtree(self.root / ".codegraph")
        subprocess.run([binary, "init", "--yes", "--local-only", str(self.root)], check=True,
                       capture_output=True, env={**os.environ, "DO_NOT_TRACK": "1", "CODEGRAPH_TELEMETRY": "0"})
        build(self.root)
        query = Query(self.root, structure=True)
        self.assertTrue(any(node.get("path") == "export.cbl" for node in query.nodes.values()))

        async def run():
            async with Client(create_server(self.root, binary, budget=1024, metrics=True)) as client:
                names = {tool.name for tool in await client.list_tools()}
                self.assertTrue({"trace_data_field", "safe_blast_radius", "suggest_test_scope",
                                 "codegraph_explore", "token_usage"}.issubset(names))
                empty = await client.call_tool("token_usage", {})
                self.assertIn("Sem medições", empty.content[0].text)
                await client.call_tool("trace_data_field", {"campo": "UNKNOWN"})
                normal = await client.call_tool("token_usage", {})
                self.assertIn("NORMAL", normal.content[0].text)
                self.assertIn("1 resposta", normal.content[0].text)
                native = await client.call_tool("codegraph_explore", {"query": "AMOUNT"})
                self.assertTrue(native.content[0].text)
                self.assertLessEqual(len(native.content[0].text.encode()), 1024)
                trace = await client.call_tool("trace_data_field", {"campo": "AMOUNT"})
                self.assertIn("COMP-3", trace.content[0].text)
                self.assertLessEqual(len(trace.content[0].text.encode()), 1024)
                high = await client.call_tool("token_usage", {})
                self.assertIn("ALTO", high.content[0].text)
                self.assertIn("3 respostas", high.content[0].text)
        asyncio.run(run())
        records = [json.loads(line) for line in (self.root / OUTPUT / "budget_metrics.jsonl").read_text().splitlines()]
        self.assertEqual([row["tool"] for row in records],
                         ["trace_data_field", "codegraph_explore", "trace_data_field"])
        self.assertEqual(records[0]["level"], "NORMAL")
        self.assertEqual(records[-1]["level"], "ALTO")
        self.assertIn("native_bytes", records[1])

    def test_unicode_budget(self):
        text = bounded("Crítico " * 100, 129)
        self.assertLessEqual(len(text.encode()), 129)
        self.assertIn("truncated", text)

    def test_local_tokenizer_budget(self):
        try:
            from tokenizers import Tokenizer
            from tokenizers.models import WordLevel
            from tokenizers.pre_tokenizers import Whitespace
        except ImportError:
            self.skipTest("Optional tokenizers package unavailable")

        tokenizer = Tokenizer(WordLevel({"[UNK]": 0, "amount": 1}, unk_token="[UNK]"))
        tokenizer.pre_tokenizer = Whitespace()

        def count(text):
            return len(tokenizer.encode(text, add_special_tokens=False).ids)

        raw = "amount " * 100
        response = bounded_tokens(raw, 13, count)
        self.assertLessEqual(count(response), 13)
        self.assertIn("truncated", response)
        self.assertLess(len(response.encode()), len(raw.encode()))
