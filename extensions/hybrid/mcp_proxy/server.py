"""Proxy the local CodeGraph MCP server and expose lineage-aware tools over stdio."""

import argparse
import json
import os
from pathlib import Path

from fastmcp import FastMCP
from fastmcp.client.transports import StdioTransport
from fastmcp.server.middleware import Middleware
from fastmcp.server.providers.proxy import ProxyClient, ProxyProvider
from fastmcp.tools import ToolResult
from mcp.types import TextContent

from cobol_lineage.build import OUTPUT
from cobol_lineage.graph import CONFIG
from .query import Query, changed_paths

TRUNCATED = "\n[Response truncated by local budget.]"
TEST_PATTERNS = ["test_*.py", "*_test.py", "test-*.R", "tests/*.R", "tests/testthat/*.R"]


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
            record = dict(tool=message.name, raw_bytes=len(raw.encode("utf-8")), proxy_bytes=sent_bytes,
                          budget=self.budget, unit="tokens" if self.token_count else "bytes",
                          usage_percent=percent, level=level, truncated=truncated)
            if native:
                record["native_bytes"] = record["raw_bytes"]
            if self.token_count:
                record.update(raw_tokens=self.token_count(raw), proxy_tokens=sent)
                if native:
                    record["native_tokens"] = record["raw_tokens"]
            with (state / "budget_metrics.jsonl").open("a", encoding="utf-8") as log:
                log.write(json.dumps(record) + "\n")
        return ToolResult(content=text, is_error=result.is_error)


def create_server(root, command="codegraph", budget=8192, metrics=False, tokenizer_path=None, high_usage=80):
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
        command, ["serve", "--mcp", "--path", str(root), "--no-telemetry"],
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
        except (OSError, ValueError) as error:
            result = [str(error)]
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
    args = parser.parse_args()
    if args.budget < 128:
        parser.error("--budget must be at least 128")
    if not 1 <= args.high_usage <= 100:
        parser.error("--high-usage must be between 1 and 100")
    try:
        server = create_server(args.root, args.codegraph, args.budget, args.metrics, args.tokenizer, args.high_usage)
    except ImportError as error:
        if args.tokenizer is None:
            raise
        parser.error(f"--tokenizer requires the tokenizers package: {error}")
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
