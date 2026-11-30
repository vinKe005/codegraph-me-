"""Proxy the local CodeGraph MCP server and expose lineage-aware tools over stdio."""

import argparse
import json
import os
import sqlite3
import subprocess
from pathlib import Path
from typing import Literal

from typing_extensions import TypedDict

from fastmcp import FastMCP
from fastmcp.client.transports import StdioTransport
from fastmcp.server.middleware import Middleware
from fastmcp.server.providers.proxy import ProxyClient, ProxyProvider
from fastmcp.tools import ToolResult
from mcp.types import TextContent

from cobol_lineage.build import OUTPUT
from cobol_lineage.graph import CONFIG
from .mutation import MutationEngine
from .query import Query, changed_paths

TRUNCATED = "\n[Response truncated by local budget.]"
TEST_PATTERNS = ["test_*.py", "*_test.py", "test-*.R", "tests/*.R", "tests/testthat/*.R"]


class EditAnchor(TypedDict):
    node_id: str
    line: int
    expected: str
    replacement: str


def bounded(text, budget):
    """Use UTF-8 bytes as a conservative cap for byte-based tokenizers."""
    encoded = text.encode("utf-8")
    if len(encoded) <= budget:
        return text
    prefix = encoded[:budget - len(TRUNCATED)].decode("utf-8", "ignore")
    return prefix + TRUNCATED


def bounded_tokens(text, budget, count):
    if count(text) <= budget:
        return text
    if count(TRUNCATED) > budget:
        return ""
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if count(text[:middle] + TRUNCATED) <= budget:
            low = middle
        else:
            high = middle - 1
    return text[:low] + TRUNCATED


class ResponseBudget(Middleware):
    def __init__(self, root, cap, metrics, token_count, budget, high_usage):
        self.root = root
        self.cap = cap
        self.metrics = metrics
        self.token_count = token_count
        self.budget = budget
        self.high_usage = high_usage
        self.calls = 0
        self.total = 0
        self.last = None

    def summary(self):
        unit = "tokens" if self.token_count else "bytes UTF-8"
        if self.last is None:
            return f"Sem medições. Limite por resposta de {self.budget} {unit}."
        sent, percent, level, truncated = self.last
        status = f"{level} {sent}/{self.budget} {unit} ({percent:.1f}%)"
        if truncated:
            status += " · truncada"
        responses = "resposta" if self.calls == 1 else "respostas"
        return f"{status}\nTotal {self.total} {unit} em {self.calls} {responses}."

    async def on_call_tool(self, context, call_next):
        message = context.message
        native = message.name.startswith("codegraph_")
        if native and (message.arguments or {}).get("projectPath"):
            if (self.root / message.arguments["projectPath"]).resolve() != self.root:
                return ToolResult(content="This hybrid server is scoped to its configured project.")
        result = await call_next(context)
        if message.name == "token_usage":
            return result
        raw = "\n".join(block.text for block in result.content if isinstance(block, TextContent))
        if result.structured_content and not raw:
            raw = json.dumps(result.structured_content, ensure_ascii=False)
        text = self.cap(raw)
        sent_bytes = len(text.encode("utf-8"))
        sent = self.token_count(text) if self.token_count else sent_bytes
        percent = 100 * sent / self.budget
        truncated = text != raw
        level = "ALTO" if truncated or sent * 100 >= self.budget * self.high_usage else "NORMAL"
        self.calls += 1
        self.total += sent
        self.last = sent, percent, level, truncated
        if self.metrics:
            state = self.root / OUTPUT
            state.mkdir(parents=True, exist_ok=True)
            arguments = json.dumps(message.arguments or {}, ensure_ascii=False, separators=(",", ":"))
            record = dict(tool=message.name, argument_bytes=len(arguments.encode("utf-8")),
                          raw_bytes=len(raw.encode("utf-8")), proxy_bytes=sent_bytes,
                          budget=self.budget, unit="tokens" if self.token_count else "bytes",
                          usage_percent=percent, level=level, truncated=truncated)
            if native:
                record["native_bytes"] = record["raw_bytes"]
            if self.token_count:
                record.update(argument_tokens=self.token_count(arguments), raw_tokens=self.token_count(raw),
                              proxy_tokens=sent)
                if native:
                    record["native_tokens"] = record["raw_tokens"]
            with (state / "budget_metrics.jsonl").open("a", encoding="utf-8") as log:
                log.write(json.dumps(record) + "\n")
        return ToolResult(content=text, is_error=result.is_error)


def create_server(root, command="codegraph", budget=8192, metrics=False, tokenizer_path=None, high_usage=80,
                  enable_mutations=False):
    root = root.resolve()
    token_count = None
    if tokenizer_path:
        from tokenizers import Tokenizer

        tokenizer = Tokenizer.from_file(str(tokenizer_path))
        tokenizer.no_padding()
        tokenizer.no_truncation()

        def token_count(text):
            return len(tokenizer.encode(text, add_special_tokens=False).ids)

    def cap(text):
        if token_count:
            return bounded_tokens(text, budget, token_count)
        return bounded(text, budget)
    transport = StdioTransport(
        command, ["serve", "--mcp", "--path", str(root), "--no-telemetry"]
        + (["--no-watch"] if enable_mutations else []),
        cwd=str(root), env={**os.environ, "CODEGRAPH_TELEMETRY": "0", "DO_NOT_TRACK": "1"},
    )
    provider = ProxyProvider(lambda: ProxyClient(transport))
    meter = ResponseBudget(root, cap, metrics, token_count, budget, high_usage)
    server = FastMCP(
        "CodeGraph Hybrid",
        instructions="Use CodeGraph tools for structural queries. Use trace_data_field for COBOL-to-R lineage, "
                     "safe_blast_radius for combined structural and data impact, suggest_test_scope for test evidence, "
                     "and token_usage for response budget usage.",
        providers=[provider], middleware=[meter],
    )

    def answer(callback):
        try:
            result = callback()
        except (OSError, ValueError, SyntaxError, sqlite3.Error, subprocess.SubprocessError) as error:
            stderr = getattr(error, "stderr", None)
            result = [stderr.decode(errors="replace").strip() if stderr else str(error)]
        return ToolResult(content="\n".join(result))

    def load_config():
        config_path = root / CONFIG
        return json.loads(config_path.read_text(encoding="utf-8")) if config_path.is_file() else {}

    @server.tool
    def trace_data_field(campo: str) -> ToolResult:
        """Trace a COBOL field by name, qualified name, or copybook path and qualified name."""
        return answer(lambda: Query(root).trace(campo))

    @server.tool
    def safe_blast_radius(simbolo: str) -> ToolResult:
        """Find structural dependents, downstream data consumers, precision alerts and risk."""
        return answer(lambda: Query(root, structure=True).blast(
            simbolo, changed_paths(root, base=load_config().get("diff_base"))
        ))

    @server.tool
    def suggest_test_scope(diff: str) -> ToolResult:
        """Suggest tests covering changed files from a unified Git diff."""
        def query():
            return Query(root, structure=True).tests(
                changed_paths(root, diff), load_config().get("test_patterns", TEST_PATTERNS)
            )
        return answer(query)

    @server.tool
    def token_usage() -> ToolResult:
        """Show the latest response budget status and cumulative output of this proxy process."""
        return ToolResult(content=cap(meter.summary()))

    if enable_mutations:
        def sync():
            subprocess.run([command, "sync", str(root)], cwd=root, check=True, capture_output=True,
                           env={**os.environ, "CODEGRAPH_TELEMETRY": "0", "DO_NOT_TRACK": "1"})

        engine = MutationEngine(root, sync)

        @server.tool
        def graph_mutation_targets(symbol: str) -> ToolResult:
            """Find exact source node IDs and downstream lineage anchors for a mutation."""
            def query():
                graph = Query(root, structure=True)
                roots = graph.resolve(symbol)
                targets, _ = graph.walk(roots, graph.outgoing)
                return [f"{identity} | {graph.description(identity)}"
                        for identity in sorted(targets, key=lambda node: (node not in roots, node))
                        if graph.nodes[identity].get("path")] or ["No source-backed nodes found."]
            return answer(query)

        def reviewed_preview(callback):
            def preview():
                result = callback()
                if cap(result) != result:
                    engine.discard_preview(result.split(maxsplit=2)[1])
                    return ["Preview exceeds the response budget. Increase --budget or request a smaller mutation."]
                return [result]
            return answer(preview)

        @server.tool
        def graph_preview_mutation(
            operation: Literal["rename", "alter_type", "add_field", "patch_logic"],
            node_id: str,
            value: str = "",
            anchors: list[EditAnchor] | None = None,
            position: str | None = None,
        ) -> ToolResult:
            """Validate an edit and return its transaction ID, risk and source diff."""
            return reviewed_preview(lambda: engine.preview(operation, node_id, value, anchors or (), position))

        @server.tool
        def graph_rename_symbol(
            node_id: str, new_name: str, anchors: list[EditAnchor] | None = None, propagate: bool = True
        ) -> ToolResult:
            """Preview a copybook rename and matching downstream Python and R edits."""
            return reviewed_preview(lambda: engine.preview("rename", node_id, new_name, anchors or (),
                                                           propagate=propagate))

        @server.tool
        def graph_alter_field_type(
            field_id: str, new_pic: str, anchors: list[EditAnchor] | None = None
        ) -> ToolResult:
            """Preview a COBOL PIC change with optional downstream type or cast edits."""
            return reviewed_preview(lambda: engine.preview("alter_type", field_id, new_pic, anchors or ()))

        @server.tool
        def graph_add_field(parent_record_id: str, name: str, picture: str) -> ToolResult:
            """Preview inserting an elementary field as the first child of a copybook group."""
            return reviewed_preview(lambda: engine.preview("add_field", parent_record_id,
                                                           f"{name} {picture}", position="first"))

        @server.tool
        def graph_patch_node_logic(node_id: str, anchors: list[EditAnchor]) -> ToolResult:
            """Preview exact edits inside an indexed Python node."""
            return reviewed_preview(lambda: engine.preview("patch_logic", node_id, "", anchors))

        @server.tool
        def graph_extract_node(node_id: str, line: int, new_func_name: str) -> ToolResult:
            """Preview extracting a simple Python return expression into a local helper."""
            return reviewed_preview(lambda: engine.extract(node_id, line, new_func_name))

        @server.tool
        def graph_disconnect_edge(source_id: str, target_id: str, fallback_value: str) -> ToolResult:
            """Preview replacing one indexed direct Python call with a fallback expression."""
            return reviewed_preview(lambda: engine.disconnect(source_id, target_id, fallback_value))

        @server.tool
        def graph_commit_transaction(tx_id: str, approved: bool = False) -> ToolResult:
            """Apply a reviewed preview, check source versions, and refresh the local graphs."""
            if not approved:
                return ToolResult(content="Review the preview and explicitly approve the transaction to apply it.")
            return answer(lambda: [engine.change(tx_id)])

        @server.tool
        def graph_rollback(tx_id: str) -> ToolResult:
            """Restore a transaction's original files after checking for conflicting edits."""
            return answer(lambda: [engine.change(tx_id, rollback=True)])

    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--codegraph", default="codegraph")
    parser.add_argument("--budget", type=int, default=8192)
    parser.add_argument("--metrics", action="store_true")
    parser.add_argument("--tokenizer", type=Path, help="Use a local tokenizer.json for the visible text budget")
    parser.add_argument("--high-usage", type=int, default=80, metavar="PERCENT",
                        help="Mark responses at or above this budget percentage as high (default: 80)")
    parser.add_argument("--enable-mutations", action="store_true", help="Expose local source mutation tools")
    args = parser.parse_args()
    if args.budget < 128:
        parser.error("--budget must be at least 128")
    if not 1 <= args.high_usage <= 100:
        parser.error("--high-usage must be between 1 and 100")
    try:
        server = create_server(args.root, args.codegraph, args.budget, args.metrics, args.tokenizer, args.high_usage,
                               args.enable_mutations)
    except ImportError as error:
        if args.tokenizer is None:
            raise
        parser.error(f"--tokenizer requires the tokenizers package: {error}")
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
