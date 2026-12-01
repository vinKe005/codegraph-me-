"""Proxy the local CodeGraph MCP server and expose lineage-aware tools over stdio."""

from contextlib import asynccontextmanager
import asyncio
import argparse
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname

from fastmcp import FastMCP
from fastmcp.client.transports import StdioTransport
from fastmcp.server.middleware import Middleware
from fastmcp.server.providers.proxy import ProxyClient, ProxyProvider
from fastmcp.tools import ToolResult
from mcp.types import TextContent

from cobol_lineage.build import OUTPUT, build
from cobol_lineage.graph import CONFIG

from .lsp_client import AsyncLSPClient, declaration_symbol, position_to_byte_offset, workspace_edits
from .mutation import ByteEdit, MutationEngine, source_file
from .test_runner import GraphTestRunner
from .query import Query, changed_paths
from .languages import ADAPTERS, adapter_for, clean_test_patterns, default_scope_patterns

TRUNCATED = "\n[Response truncated by local budget.]"
TEST_PATTERNS = default_scope_patterns()


def rust_snapshot(root, source, node):
    paths = subprocess.check_output(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", "*.rs"],
                                    cwd=root)
    versions = {}
    for entry in paths.split(b"\0"):
        if entry:
            path = root / os.fsdecode(entry)
            if path.resolve() == path and path.is_file():
                versions[path] = hashlib.sha256(path.read_bytes()).digest()
    if source not in versions:
        raise ValueError("The Rust source must be visible to Git in this workspace.")
    data = source.read_bytes()
    if hashlib.sha256(data).digest() != versions[source]:
        raise ValueError("Rust source changed while taking the rename snapshot.")
    if hashlib.sha256(data).hexdigest() != node.get("source_hash"):
        raise ValueError("Rust declaration is stale. Sync CodeGraph before renaming.")

    return versions, data


@asynccontextmanager
async def rust_declaration(client, root, source, node):
    async with client.operation:
        versions, data = await asyncio.to_thread(rust_snapshot, root, source, node)
        await client.start()
        changes = [{"uri": p.as_uri(), "type": 3 if p not in versions else 2 if p in client.versions else 1}
                   for p in versions.keys() | client.versions.keys() if versions.get(p) != client.versions.get(p)]
        if client.versions and changes:
            await client.send(method="workspace/didChangeWatchedFiles", params={"changes": changes})
        client.versions = versions
        document = {"uri": source.as_uri()}
        await client.send(method="textDocument/didOpen", params={"textDocument": {
            **document, "languageId": "rust", "version": 1, "text": data.decode()}})
        try:
            symbol = await declaration_symbol(client, document, node)
            yield versions, data, symbol
        finally:
            if client.process:
                await client.send(method="textDocument/didClose", params={"textDocument": document})


def deletion_edit(path, data, span, start_line, end_line):
    start = position_to_byte_offset(path, **span["start"], snapshot=data)
    end = position_to_byte_offset(path, **span["end"], snapshot=data)
    if start_line is not None or end_line is not None:
        if start_line is None or end_line is None or not (
            span["start"]["line"] < start_line <= end_line <= span["end"]["line"] + 1
        ):
            raise ValueError("Provide an inclusive pair of source lines inside the selected symbol.")
        offsets = [0] + [i + 1 for i, byte in enumerate(data) if byte == 10]
        left = offsets[start_line - 1]
        right = offsets[end_line] if end_line < len(offsets) else len(data)
        if left >= end or (left < start and data[left:start].strip()) or (right > end and data[end:right].strip()):
            raise ValueError("Selected lines include source outside the symbol.")
        start, end = left, right
    return ByteEdit(path, start, end, b"")


async def rust_rename_edits(client, root, source, node, new_name):
    async with rust_declaration(client, root, source, node) as (versions, _, symbol):
        pos = symbol["selectionRange"]["start"]
        result = await client.request_rename(source, pos["line"], pos["character"], new_name)
    encoding = "utf-16"
    changes = []
    for uri, edits in workspace_edits(result or {}).items():
        parsed = urlsplit(uri)
        if parsed.scheme != "file" or parsed.netloc not in {"", "localhost"} or parsed.query or parsed.fragment:
            raise ValueError(f"Unsupported Rust edit URI: {uri}")
        path = Path(url2pathname(parsed.path))
        if path not in versions or path.resolve() != path:
            raise ValueError(f"Rust rename would edit a file outside the workspace snapshot: {path}")
        before = path.read_bytes()
        if hashlib.sha256(before).digest() != versions[path]:
            raise ValueError(f"Rust source changed while planning the rename: {path.relative_to(root)}")
        for edit in edits:
            start = position_to_byte_offset(path, **edit["range"]["start"], encoding=encoding, snapshot=before)
            end = position_to_byte_offset(path, **edit["range"]["end"], encoding=encoding, snapshot=before)
            if end < start:
                raise ValueError("Invalid rust-analyzer edit range.")
            replacement = edit["newText"]
            if b"\r\n" in before:
                replacement = replacement.replace("\r\n", "\n").replace("\n", "\r\n")
            changes.append(ByteEdit(path.relative_to(root).as_posix(), start, end, replacement.encode()))
    if not any(root / edit.file_path == source for edit in changes):
        raise ValueError("rust-analyzer did not edit the selected declaration.")
    return changes, versions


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
    clients = {}

    def lsp_client(backend):
        # Um cliente LSP por linguagem, criado só quando a primeira operação o exige.
        if backend.language_id not in clients:
            clients[backend.language_id] = AsyncLSPClient(backend.command(), root)
        return clients[backend.language_id]

    @asynccontextmanager
    async def lifespan(server):
        try:
            yield {}
        finally:
            for client in clients.values():
                await client.shutdown()

    server = FastMCP(
        "CodeGraph Hybrid", lifespan=lifespan,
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
        config = json.loads(config_path.read_text(encoding="utf-8")) if config_path.is_file() else {}
        if isinstance(config, dict) and "test_patterns" in config:
            patterns, warning = clean_test_patterns(config["test_patterns"])
            if warning:
                print(warning, file=sys.stderr)
                del config["test_patterns"]
        return config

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

    runner = GraphTestRunner(root)

    async def run_graph_tests(select):
        def discover():
            graph = Query(root, tests_only=True, test_patterns=load_config().get("test_patterns", []))
            return graph.find_tests(select(graph))
        try:
            rows = await runner.run(await asyncio.to_thread(discover))
        except (OSError, ValueError, sqlite3.Error) as error:
            rows = [str(error)]
        return ToolResult(content="\n".join(rows))

    @server.tool
    async def graph_test_node(node_id: str) -> ToolResult:
        """Run tests linked to an exact CodeGraph node ID."""
        return await run_graph_tests(lambda graph: [node_id])

    @server.tool
    async def graph_test_area(path_prefix: str) -> ToolResult:
        """Run tests linked to nodes at a repository-relative path."""
        path = Path(path_prefix)
        if path.is_absolute() or ".." in path.parts:
            return ToolResult(content="Informe um caminho relativo ao projeto.")
        return await run_graph_tests(lambda graph: [
            identity for identity, node in graph.nodes.items()
            if node.get("path") and Path(node["path"]).is_relative_to(path)
        ])

    @server.tool
    def token_usage() -> ToolResult:
        """Show the latest response budget status and cumulative output of this proxy process."""
        return ToolResult(content=cap(meter.summary()))

    if enable_mutations:
        def sync():
            subprocess.run([command, "sync", str(root)], cwd=root, check=True, capture_output=True,
                           env={**os.environ, "CODEGRAPH_TELEMETRY": "0", "DO_NOT_TRACK": "1"})

            build(root, analytics=(root / OUTPUT / "node_risk.parquet").is_file())

        engine = MutationEngine(root, sync)

        @server.tool
        def graph_mutation_targets(symbol: str) -> ToolResult:
            """Find source-backed declarations of languages with a rename backend."""
            def query():
                graph = Query(root, structure=True)
                roots = graph.resolve(symbol)
                targets, _ = graph.walk(roots, graph.outgoing)
                return [f"{identity} | {graph.description(identity)}"
                        for identity in sorted(targets, key=lambda node: (node not in roots, node))
                        if getattr(adapter_for(graph.nodes[identity].get("language")), "rename_backend", None)
                        and graph.nodes[identity].get("path")] or ["No source-backed nodes found."]
            return answer(query)

        async def preview_edit(tool, backend_name, node_id, plan):
            try:
                graph = Query(root, structure=True)
                node = graph.nodes.get(node_id)
                if not node or not node.get("path"):
                    raise ValueError(f"{tool}: selecione uma declaração indexada com arquivo de origem.")
                adapter = adapter_for(node.get("language"))
                backend = getattr(adapter, backend_name, None)
                # Hoje só a lógica Rust (rust_declaration/rust_rename_edits) existe; outro backend não a roda em silêncio.
                if backend is None or backend.language_id != "rust":
                    caps = ", ".join(adapter.capabilities()) if adapter else "nenhuma"
                    return ToolResult(content=f'{tool}: não suportado para {node.get("language") or "linguagem desconhecida"}'
                                              f" (capacidades: {caps})")
                client = lsp_client(getattr(adapter, backend_name))
                source = source_file(root, node["path"])
                edits, versions = await plan(client, source, node)
                affected, _ = graph.walk([node_id], graph.impact, depth=3)
                scores = [graph.risk[n]["score"] for n in affected if n in graph.risk]
                risk = f"R risk {max(scores):.3f}" if scores else "R risk unavailable"
                tx_id = engine.create_transaction(edits, expected_hashes=versions)
                result = f"Transaction {tx_id} | {risk} | {len(affected)} impacted nodes\n{engine.diff(tx_id)}"
                if cap(result) != result:
                    engine.discard_preview(tx_id)
                    result = "Preview exceeds the response budget. Increase --budget or request a smaller mutation."
            except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
                result = str(error)
            return ToolResult(content=result)

        @server.tool
        async def graph_rename_symbol(node_id: str, new_name: str) -> ToolResult:
            """Preview a semantic workspace rename for an indexed declaration (languages with a rename backend)."""
            return await preview_edit("graph_rename_symbol", "rename_backend", node_id,
                                      lambda client, source, node: rust_rename_edits(
                                          client, root, source, node, new_name))

        @server.tool
        async def graph_delete_code(node_id: str, start_line: int | None = None,
                                    end_line: int | None = None) -> ToolResult:
            """Preview deletion of a declaration or inclusive 1-based file lines within it (languages with a delete backend)."""
            async def plan(client, source, node):
                async with rust_declaration(client, root, source, node) as (versions, data, symbol):
                    edit = deletion_edit(node["path"], data, symbol["range"], start_line, end_line)
                    return [edit], versions
            return await preview_edit("graph_delete_code", "delete_backend", node_id, plan)

        def writable_target(path):
            return any(path.suffix in adapter.source_suffixes for adapter in ADAPTERS.values()
                       if adapter.rename_backend or adapter.delete_backend)

        @server.tool
        def graph_commit_transaction(tx_id: str, approved: bool = False) -> ToolResult:
            """Apply a reviewed preview, check source versions, and refresh the local graphs."""
            if not approved:
                return ToolResult(content="Review the preview and explicitly approve the transaction to apply it.")
            return answer(lambda: [engine.change(tx_id, allow_path=writable_target)])

        @server.tool
        def graph_rollback(tx_id: str) -> ToolResult:
            """Restore a transaction's original files after checking for conflicting edits."""
            return answer(lambda: [engine.change(tx_id, rollback=True, allow_path=writable_target)])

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
