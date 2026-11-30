import asyncio
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

from byte_edits import Edit, apply_edits, select_edit
from cobol_lineage.build import OUTPUT, build, history
from cobol_lineage.graph import Graph
from cobol_lineage.layout import layout
from mcp_proxy.mutation import MutationEngine, fixed_columns
from mcp_proxy.syntax_anchors import python_spans, r_spans
from mcp_proxy.rust_rename import position_offset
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
    def test_python_excludes_comments_and_partial_string_matches(self):
        source = 'é = "needle"  # needle\r\nvalue = f(\r\n    é,\r\n)\r\n'.encode()
        spans = [(start, end) for _, _, start, end in python_spans(source)]
        with self.assertRaisesRegex(ValueError, "complete syntax node"):
            select_edit(source, spans, b"needle", b"other")
        edit = select_edit(source, spans, 'f(\r\n    é,\r\n)'.encode(), b"f(3)")
        self.assertEqual(apply_edits(source, [edit]), 'é = "needle"  # needle\r\nvalue = f(3)\r\n'.encode())

    @unittest.skipUnless(shutil.which("Rscript"), "Rscript unavailable")
    def test_r_unicode_and_tab_offsets(self):
        source = '\té <- "í"; f(é) # f(é)\r\n'.encode()
        spans = [(start, end) for _, _, start, end in r_spans(source, Path.cwd())]
        edit = select_edit(source, spans, "f(é)".encode(), b"f(3)")
        self.assertEqual(apply_edits(source, [edit]), '\té <- "í"; f(3) # f(é)\r\n'.encode())

    def test_fixed_columns_keep_identification_area_and_refuse_overflow(self):
        declaration = b"000001 01 SALES.".ljust(72) + b"TRAILER1\r\n"
        offset = declaration.index(b"SALES")
        edit = Edit(offset, b"SALES", b"TOTAL-SALES")
        changed = apply_edits(declaration, fixed_columns(declaration, [edit], {1}))
        self.assertEqual(changed[:7], declaration[:7])
        self.assertEqual(changed[72:], b"TRAILER1\r\n")
        self.assertIn(b"TOTAL-SALES", changed[:72])
        with self.assertRaisesRegex(ValueError, "column 72"):
            fixed_columns(declaration, [Edit(offset, b"SALES", b"X" * 72)], {1})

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

    @unittest.skipUnless(os.environ.get("HYBRID_RSCRIPT") or shutil.which("Rscript"), "Rscript unavailable")
    def test_automatic_rename_inside_python_function_and_r(self):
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
        engine = MutationEngine(self.root, lambda: None)
        diff = engine.preview("rename", target, "TOTAL", propagate=True)
        engine.change(diff.split()[1])
        python = (self.root / "etl.py").read_text()
        self.assertIn('names=["TOTAL", "CATEGORY"],  # AMOUNT remains', python)
        self.assertIn('df["TOTAL"].astype', python)
        self.assertIn('names=["AMOUNT"]', python)
        self.assertIn("lm(total ~ CATEGORY", (self.root / "model.R").read_text())
        self.assertIn("model_variable", "\n".join(Query(self.root).trace("TOTAL")))
        config = json.loads((self.root / "codegraph-hybrid.json").read_text())
        self.assertEqual(config["contracts"][0]["columns"]["SALES.TOTAL"], "TOTAL")

    @unittest.skipUnless(os.environ.get("HYBRID_CODEGRAPH_BIN") and shutil.which("cargo")
                         and (os.environ.get("HYBRID_RUST_ANALYZER") or shutil.which("rust-analyzer")),
                         "CodeGraph, Cargo and rust-analyzer are required")
    def test_mcp_rust_rename_across_crates_and_rollback(self):
        from fastmcp import Client

        binary = os.environ["HYBRID_CODEGRAPH_BIN"]
        shutil.rmtree(self.root / ".codegraph")
        self.write("Cargo.toml", '[workspace]\nresolver = "2"\nmembers = ["library", "app"]\n')
        for crate in ("library", "app"):
            (self.root / crate / "src").mkdir(parents=True)
            self.write(f"{crate}/Cargo.toml", f'[package]\nname = "{crate}"\nversion = "0.1.0"\nedition = "2021"\n')
        with (self.root / "app/Cargo.toml").open("a") as output:
            output.write('[dependencies]\nlibrary = { path = "../library" }\n')
        self.write("library/src/lib.rs", "pub fn original() -> u32 { 42 }\n")
        caller = b'#[test]\r\nfn call() { let _ = "caf\xc3\xa9"; assert_eq!(library::original(), 42); }\r\n'
        (self.root / "app/src/lib.rs").write_bytes(caller)
        subprocess.run([binary, "init", "--yes", "--local-only", str(self.root)], cwd=self.root,
                       check=True, capture_output=True)
        build(self.root)
        node_id, = Query(self.root, structure=True).resolve("original")

        async def run():
            async with Client(create_server(self.root, binary, enable_mutations=True)) as client:
                result = await client.call_tool("graph_rename_symbol", {"node_id": node_id, "new_name": "renamed"})
                preview = result.content[0].text
                self.assertTrue(preview.startswith("Transaction"), preview)
                self.assertIn("app/src/lib.rs", preview)
                tx_id = preview.split()[1]
                self.assertEqual((self.root / "app/src/lib.rs").read_bytes(), caller)
                applied = await client.call_tool("graph_commit_transaction", {"tx_id": tx_id, "approved": True})
                self.assertIn("applied", applied.content[0].text)
                self.assertEqual((self.root / "app/src/lib.rs").read_bytes(), caller.replace(b"original", b"renamed"))
                subprocess.run(["cargo", "test", "--workspace", "--quiet"], cwd=self.root, check=True, capture_output=True)
                rolled = await client.call_tool("graph_rollback", {"tx_id": tx_id})
                self.assertIn("reverted", rolled.content[0].text)
                self.assertEqual((self.root / "app/src/lib.rs").read_bytes(), caller)
        asyncio.run(run())

    def test_rust_lsp_utf16_position(self):
        self.assertEqual(position_offset("é😀value\r\n".encode(), {"line": 0, "character": 3}, "utf-16"), 6)
        with self.assertRaises(ValueError):
            position_offset("😀".encode(), {"line": 0, "character": 1}, "utf-16")

    def test_oversized_mcp_preview_discards_both_journal_rows(self):
        from fastmcp import Client

        command = os.environ.get("HYBRID_CODEGRAPH_BIN")
        if command:
            shutil.rmtree(self.root / ".codegraph")
            subprocess.run([command, "init", "--yes", "--local-only", str(self.root)],
                           cwd=self.root, check=True, capture_output=True)
        build(self.root)
        target, = Query(self.root).resolve("sales.cpy:SALES.AMOUNT", field=True)

        async def run():
            async with Client(create_server(self.root, command or "codegraph", budget=128, enable_mutations=True)) as client:
                response = await client.call_tool("graph_rename_symbol", {
                    "node_id": target, "new_name": "TOTAL", "propagate": False,
                })
                self.assertIn("Preview exceeds the response budget", response.content[0].text)

        asyncio.run(run())
        with sqlite3.connect(self.root / OUTPUT / "mutations.db") as db:
            self.assertEqual(db.execute("SELECT count(*) FROM plans").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM files").fetchone()[0], 0)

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

    def test_mutation_mcp_preview_approval_and_rollback(self):
        from fastmcp import Client

        binary = os.environ.get("HYBRID_CODEGRAPH_BIN")
        if not binary:
            self.skipTest("Set HYBRID_CODEGRAPH_BIN to a built CodeGraph CLI")
        shutil.rmtree(self.root / ".codegraph")
        subprocess.run([binary, "init", "--yes", "--local-only", str(self.root)], check=True,
                       capture_output=True, env={**os.environ, "CODEGRAPH_TELEMETRY": "0"})
        build(self.root)
        source = self.root / "sales.cpy"

        async def run():
            async with Client(create_server(self.root, binary, enable_mutations=True)) as client:
                targets = await client.call_tool("graph_mutation_targets", {"symbol": "sales.cpy:SALES.AMOUNT"})
                target = targets.content[0].text.split()[0]
                preview = await client.call_tool("graph_alter_field_type", {
                    "field_id": target, "new_pic": "S9(6)V99",
                })
                self.assertIn("Transaction", preview.content[0].text)
                tx_id = preview.content[0].text.split()[1]
                response = await client.call_tool("graph_commit_transaction", {"tx_id": tx_id})
                self.assertIn("explicitly approve", response.content[0].text)
                self.assertEqual(source.read_text(), COPYBOOK)
                response = await client.call_tool("graph_commit_transaction", {"tx_id": tx_id, "approved": True})
                self.assertIn("applied and graph refreshed", response.content[0].text)
                self.assertIn("S9(6)V99", source.read_text())
                response = await client.call_tool("graph_rollback", {"tx_id": tx_id})
                self.assertIn("reverted and graph refreshed", response.content[0].text)
                self.assertEqual(source.read_text(), COPYBOOK)
        asyncio.run(run())

    def test_schema_transaction_and_rollback(self):
        build(self.root)
        graph = Query(self.root, structure=True)
        target, = graph.resolve("sales.cpy:SALES.AMOUNT", field=True)
        engine = MutationEngine(self.root, lambda: None)
        diff = engine.preview("alter_type", target, "S9(6)V99")
        tx_id = diff.split()[1]
        source = self.root / "sales.cpy"
        self.assertEqual(source.read_text(), COPYBOOK)
        engine.change(tx_id)
        self.assertIn("S9(6)V99", source.read_text())
        engine.change(tx_id, rollback=True)
        self.assertEqual(source.read_text(), COPYBOOK)

        tx_id = engine.preview("alter_type", target, "S9(6)V99").split()[1]
        source.write_text(COPYBOOK + "      * external edit\n")
        with self.assertRaisesRegex(ValueError, "Source changed"):
            engine.change(tx_id)
        self.assertIn("external edit", source.read_text())

    def test_add_field_and_python_rewriters(self):
        self.write("logic.py", "def callee():\n    return 5\n"
                               "def caller():\n    return callee()\n"
                               "def arithmetic(a):\n    return a + 2  # keep\n")
        with sqlite3.connect(self.root / ".codegraph/codegraph.db") as db:
            db.executemany("""INSERT INTO nodes
                (id, kind, name, qualified_name, file_path, language, start_line, end_line,
                 start_column, end_column, updated_at)
                VALUES (?, 'function', ?, ?, 'logic.py', 'python', ?, ?, 0, 1, 0)""", [
                ("callee", "callee", "callee", 1, 2), ("caller", "caller", "caller", 3, 4),
                ("arithmetic", "arithmetic", "arithmetic", 5, 6),
            ])
            db.execute("INSERT INTO edges(source, target, kind, line) VALUES ('caller', 'callee', 'calls', 4)")
        build(self.root)
        engine = MutationEngine(self.root, lambda: None)
        record, = Query(self.root).resolve("sales.cpy:SALES")
        tx_id = engine.preview("add_field", record, "REGION X(2)", position="first").split()[1]
        engine.change(tx_id)
        self.assertIn("05 REGION PIC X(2).", (self.root / "sales.cpy").read_text())
        tx_id = engine.disconnect("caller", "callee", "0").split()[1]
        engine.change(tx_id)
        self.assertIn("return (0)", (self.root / "logic.py").read_text())
        tx_id = engine.extract("arithmetic", 6, "calculate").split()[1]
        engine.change(tx_id)
        self.assertIn("return calculate()  # keep", (self.root / "logic.py").read_text())

    def test_failed_sync_restores_code(self):
        build(self.root)
        target, = Query(self.root).resolve("sales.cpy:SALES.AMOUNT", field=True)

        def failed_sync():
            raise ValueError("Sync failed")

        engine = MutationEngine(self.root, failed_sync)
        tx_id = engine.preview("alter_type", target, "S9(6)V99").split()[1]
        with self.assertRaisesRegex(ValueError, "Source restored"):
            engine.change(tx_id)
        self.assertEqual((self.root / "sales.cpy").read_text(), COPYBOOK)

    @unittest.skipUnless(shutil.which("Rscript"), "Rscript unavailable")
    def test_transaction_can_rename_across_lineage(self):
        build(self.root)
        graph = Query(self.root, structure=True)
        target, = graph.resolve("sales.cpy:SALES.AMOUNT", field=True)
        downstream, _ = graph.walk([target], graph.outgoing)
        anchors = []
        for path, line, name, expected, replacement in [
            ("etl.py", 3, "AMOUNT", '"AMOUNT"', '"TOTAL"'),
            ("etl.py", 4, "value", '"AMOUNT"', '"TOTAL"'),
            ("model.R", 3, "amount", "amount ~ CATEGORY", "amount ~ CATEGORY + 1"),
        ]:
            identity, = (identity for identity in downstream if graph.nodes[identity]["name"] == name
                         and graph.nodes[identity].get("path") == path and graph.nodes[identity].get("line") == line)
            anchors.append(dict(node_id=identity, line=line, expected=expected, replacement=replacement))
        engine = MutationEngine(self.root, lambda: None)
        tx_id = engine.preview("rename", target, "TOTAL", anchors).split()[1]
        engine.change(tx_id)
        self.assertIn("REDEFINES TOTAL", (self.root / "sales.cpy").read_text())
        self.assertIn('df["TOTAL"]', (self.root / "etl.py").read_text())
        self.assertIn("CATEGORY + 1", (self.root / "model.R").read_text())
        config = json.loads((self.root / "codegraph-hybrid.json").read_text())
        self.assertEqual(config["critical_fields"], ["sales.cpy:SALES.TOTAL"])
        self.assertIn("model_variable", "\n".join(Query(self.root).trace("TOTAL")))
        engine.change(tx_id, rollback=True)
        self.assertEqual((self.root / "model.R").read_text(), R)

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
