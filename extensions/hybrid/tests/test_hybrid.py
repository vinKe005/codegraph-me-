import asyncio
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

from byte_edits import Edit, apply_edits
from cobol_lineage.build import OUTPUT, build, history
from cobol_lineage.graph import Graph
from cobol_lineage.layout import layout
from mcp_proxy.mutation import MutationEngine, ByteEdit
from mcp_proxy.lsp_client import position_offset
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


class ByteAnchorTest(unittest.TestCase):
    def test_shared_editor_rejects_stale_and_overlapping_spans(self):
        with self.assertRaisesRegex(ValueError, "Source bytes changed"):
            apply_edits(b"abcd", [Edit(0, b"xx", b"y")])
        with self.assertRaisesRegex(ValueError, "overlap"):
            apply_edits(b"abcd", [Edit(0, b"ab", b"x"), Edit(1, b"bc", b"y")])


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

    def test_multiline_python_field_in_function(self):
        self.write("etl.py", """import pandas as pd

def transfer():
    df = pd.read_fwf(
        "sales.txt",
        names=["AMOUNT", "CATEGORY"],  # AMOUNT remains in the comment
    )
    df["value"] = df["AMOUNT"].astype("float64")
    df.to_parquet("sales.parquet")

def independent():
    df = pd.read_csv("unrelated.csv", names=["AMOUNT"])
    df.to_csv("unrelated-output.csv")
""")
        self.write("codegraph-hybrid.json", json.dumps({
            "aliases": {"ACCT.SALES": "sales.txt"},
            "contracts": [{"copybook": "sales.cpy", "dataset": "sales.txt",
                           "columns": {"SALES.AMOUNT": "AMOUNT", "SALES.CATEGORY": "CATEGORY"}}],
            "critical_fields": ["sales.cpy:SALES.AMOUNT"],
        }))
        build(self.root)
        graph = Query(self.root)
        target, = graph.resolve("sales.cpy:SALES.AMOUNT", field=True)
        frames = [node for node in graph.nodes.values() if node["kind"] == "frame_column"
                  and node.get("path") == "etl.py" and node["name"] == "AMOUNT"]
        self.assertIn((4, 7), {(node["line"], node["end_line"]) for node in frames})
    @unittest.skipUnless(os.environ.get("HYBRID_CODEGRAPH_BIN") and shutil.which("cargo")
                         and (os.environ.get("HYBRID_RUST_ANALYZER") or shutil.which("rust-analyzer")),
                         "CodeGraph, Cargo and rust-analyzer are required")
    def test_mcp_rust_rename_across_crates_and_rollback(self):
        self.run_workspace_rename(budget=8192)

    @unittest.skipUnless(os.environ.get("HYBRID_CODEGRAPH_BIN") and shutil.which("cargo")
                         and (os.environ.get("HYBRID_RUST_ANALYZER") or shutil.which("rust-analyzer")),
                         "CodeGraph, Cargo and rust-analyzer are required")
    def test_oversized_rust_rename_discards_journal(self):
        self.run_workspace_rename(budget=128)

    def run_workspace_rename(self, budget):
        from fastmcp import Client

        binary = os.environ["HYBRID_CODEGRAPH_BIN"]
        shutil.rmtree(self.root / ".codegraph")
        self.write("Cargo.toml", '[workspace]\nresolver = "2"\nmembers = ["library", "app"]\n')
        for crate in ("library", "app"):
            (self.root / crate / "src").mkdir(parents=True)
            self.write(f"{crate}/Cargo.toml", f'[package]\nname = "{crate}"\nversion = "0.1.0"\nedition = "2021"\n')
        with (self.root / "app/Cargo.toml").open("a") as output:
            output.write('[dependencies]\nlibrary = { path = "../library" }\n')
        original = b"pub fn original() -> u32 { 42 }\r\npub fn spare() {\r\n    let _ = 1;\r\n}\r\n"
        library_file = self.root / "library/src/lib.rs"
        library_file.write_bytes(original)
        caller = b'#[test]\r\nfn call() { let _ = "caf\xc3\xa9"; assert_eq!(library::original(), 42); }\r\n'
        (self.root / "app/src/lib.rs").write_bytes(caller)
        subprocess.run([binary, "init", "--yes", "--local-only", str(self.root)], cwd=self.root,
                       check=True, capture_output=True)
        build(self.root)
        node_id, = Query(self.root, structure=True).resolve("original")

        async def run():
            async with Client(create_server(self.root, binary, budget=budget, enable_mutations=True)) as client:
                result = await client.call_tool("graph_rename_symbol", {"node_id": node_id, "new_name": "renamed"})
                preview = result.content[0].text
                if budget == 128:
                    self.assertIn("Preview exceeds", preview)
                    with sqlite3.connect(self.root / OUTPUT / "mutations.db") as db:
                        for table in ("files", "plans"):
                            self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
                    return
                self.assertTrue(preview.startswith("Transaction"), preview)
                self.assertIn("app/src/lib.rs", preview)
                tx_id = preview.split()[1]
                self.assertEqual((self.root / "app/src/lib.rs").read_bytes(), caller)
                denied = await client.call_tool("graph_commit_transaction", {"tx_id": tx_id})
                self.assertIn("explicitly approve", denied.content[0].text)
                applied = await client.call_tool("graph_commit_transaction", {"tx_id": tx_id, "approved": True})
                self.assertIn("applied", applied.content[0].text)
                self.assertEqual((self.root / "app/src/lib.rs").read_bytes(), caller.replace(b"original", b"renamed"))
                subprocess.run(["cargo", "test", "--workspace", "--quiet"], cwd=self.root, check=True, capture_output=True)
                rolled = await client.call_tool("graph_rollback", {"tx_id": tx_id})
                self.assertIn("reverted", rolled.content[0].text)
                self.assertEqual((self.root / "app/src/lib.rs").read_bytes(), caller)
                spare, = Query(self.root, structure=True).resolve("spare")
                for args, deleted in [({"start_line": 3, "end_line": 3}, b"    let _ = 1;\r\n"),
                                      ({}, b"pub fn spare() {\r\n    let _ = 1;\r\n}")]:
                    plan = await client.call_tool("graph_delete_code", {"node_id": spare, **args})
                    self.assertTrue(plan.content[0].text.startswith("Transaction"), plan.content[0].text)
                    self.assertEqual(library_file.read_bytes(), original)
                    tx = plan.content[0].text.split()[1]
                    await client.call_tool("graph_commit_transaction", {"tx_id": tx, "approved": True})
                    self.assertEqual(library_file.read_bytes(), original.replace(deleted, b""))
                    await client.call_tool("graph_rollback", {"tx_id": tx})
                    self.assertEqual(library_file.read_bytes(), original)
                outside = await client.call_tool("graph_delete_code", {"node_id": spare, "start_line": 1, "end_line": 3})
                self.assertIn("inside the selected symbol", outside.content[0].text)
        asyncio.run(run())

    def test_rust_lsp_utf16_position(self):
        self.assertEqual(position_offset("é😀value\r\n".encode(), {"line": 0, "character": 3}, "utf-16"), 6)
        with self.assertRaises(ValueError):
            position_offset("😀".encode(), {"line": 0, "character": 1}, "utf-16")

    def test_git_history_preserves_unusual_paths_and_commit_boundaries(self):
        paths = ["\netl.py", "model\x1e.R"]
        for path in paths:
            self.write(path, "# original\n")
        command = ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com"]
        subprocess.run(["git", "add", "--", *paths], cwd=self.root, check=True)
        subprocess.run([*command, "commit", "-qm", "Initial"], cwd=self.root, check=True)
        subprocess.run([*command, "commit", "--allow-empty", "-qm", "Empty"], cwd=self.root, check=True)
        self.write(paths[0], "# updated\n")
        subprocess.run(["git", "add", "--", paths[0]], cwd=self.root, check=True)
        subprocess.run([*command, "commit", "-qm", "Edit"], cwd=self.root, check=True)
        structural = {"nodes": [{"id": str(i), "path": path} for i, path in enumerate(paths)], "edges": []}
        churn, _, _ = history(self.root, Graph({}), structural)
        self.assertEqual(churn, {paths[0]: 2, paths[1]: 1})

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

    def test_byte_transactions(self):
        self.write("sample.data", "abcdef")
        engine = MutationEngine(self.root, lambda: None)
        edits = [ByteEdit("sample.data", 0, 2, b"long"), ByteEdit("sample.data", 4, 6, b"!")]
        tx = engine.create_transaction(edits)
        path = self.root / "sample.data"
        self.assertEqual(path.read_bytes(), b"abcdef")
        engine.change(tx)
        self.assertEqual(path.read_bytes(), b"longcd!")
        engine.change(tx, rollback=True)
        self.assertEqual(path.read_bytes(), b"abcdef")
        with self.assertRaisesRegex(ValueError, "overlapping"):
            engine.create_transaction(edits + [ByteEdit("sample.data", 1, 3, b"x")])
        tx = engine.create_transaction(edits)
        path.write_bytes(b"external")
        with self.assertRaisesRegex(ValueError, "Source changed"):
            engine.change(tx)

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
