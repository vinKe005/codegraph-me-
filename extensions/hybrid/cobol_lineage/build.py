"""Refresh local snapshots and coordinate event-driven rebuilds."""

import argparse
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import uuid
from collections import Counter, defaultdict, deque
from contextlib import closing
from itertools import combinations
from pathlib import Path

from .graph import CONFIG, SUFFIXES, Graph, atomic_json, source_paths
from .layout import ENTRY, source_lines
from .structural import read_index

EXTENSION = Path(__file__).resolve().parents[1]
OUTPUT = ".codegraph/hybrid"


def git(root, *args):
    return subprocess.check_output(["git", "--no-pager", *args], cwd=root)


def history(root, graph, structural, limit=250):
    files = {node["path"] for node in [*graph.nodes.values(), *structural["nodes"]] if node.get("path")}
    files = {path for path in files if (root / path).resolve().is_relative_to(root)}
    file_churn, pairs, field_churn = Counter(), Counter(), Counter()
    if subprocess.run(["git", "rev-parse", "--verify", "--quiet", "HEAD"], cwd=root,
                      stdout=subprocess.DEVNULL).returncode:
        return {}, {}, []

    changes = git(root, "log", f"-{limit}", "--first-parent", "--name-only", "--no-renames",
                  "--format=format:%x1e%H", "-z")
    paths = set()
    for field in changes.split(b"\0") + [b""]:
        if not field:
            touched = sorted(paths & files)
            file_churn.update(touched)
            if len(touched) <= 40:
                pairs.update(combinations(touched, 2))
            paths.clear()
            continue
        if not paths and field.startswith(b"\x1e"):
            _, _, field = field.partition(b"\n")
        if field:
            paths.add(os.fsdecode(field))

    books = {node["path"] for node in graph.nodes.values() if node["kind"] == "cobol_field"}
    for book in sorted(books):
        patch = git(root, "log", f"-{limit}", "--first-parent", "--format=%x1e", "--no-ext-diff",
                    "--no-textconv", "--no-color", "-p", "-U0", "--", book).decode("utf-8", "replace")
        for commit in patch.split("\x1e"):
            declarations = "\n".join(row[1:] for row in commit.splitlines()
                                     if row.startswith(("+", "-")) and not row.startswith(("+++", "---")))
            names = {match[2].upper() for _, line in source_lines(declarations)
                     if (match := ENTRY.match(line))}
            field_churn.update((book, name) for name in names)
    for node in graph.nodes.values():
        if node["kind"] == "cobol_field":
            node["field_churn"] = field_churn[node["path"], node["name"]]
    paths_by_id = {node["id"]: node.get("path") for node in [*graph.nodes.values(), *structural["nodes"]]}
    static_pairs = set()
    for edge in structural["edges"] + list(graph.edges.values()):
        left, right = paths_by_id.get(edge["source"]), paths_by_id.get(edge["target"])
        if left and right and left != right:
            static_pairs.add(tuple(sorted((left, right))))
    cochange = []
    for (left, right), count in sorted(pairs.items()):
        affinity = count / (file_churn[left] + file_churn[right] - count)
        if count >= 2 and affinity >= 0.5 and (left, right) not in static_pairs:
            cochange.append(dict(left=left, right=right, count=count, affinity=affinity))
    neighbors = Counter(path for pair in cochange for path in (pair["left"], pair["right"]))
    return dict(file_churn), dict(neighbors), cochange


def mark_precision(graph):
    outgoing = defaultdict(list)
    for edge in graph.edges.values():
        if edge["kind"] != "defines":
            outgoing[edge["source"]].append(edge)
    initial = [node["id"] for node in graph.nodes.values()
               if node.get("usage") in {"COMP-3", "PACKED-DECIMAL"} and node.get("picture")]
    queue, visited = deque(initial), set(initial)
    while queue:
        for edge in outgoing[queue.popleft()]:
            if (edge.get("dtype") or "").lower() in {"float", "float64", "float32", "float16", "double"}:
                edge["alert"] = "Packed decimal converted to binary float; exact decimal precision may be lost."
            target = edge["target"]
            if target not in visited:
                visited.add(target)
                queue.append(target)


def validate_contracts(config, graph):
    adjacency = defaultdict(set)
    for edge in graph.edges.values():
        adjacency[edge["source"]].add(edge["target"])
    for field in config.get("critical_fields", []):
        roots = {node["id"] for node in graph.nodes.values()
                 if node["kind"] == "cobol_field" and f'{node["path"]}:{node["qualified_name"]}' == field}
        reachable = set(roots)
        frontier = list(roots)
        while frontier:
            for target in adjacency[frontier.pop()] - reachable:
                reachable.add(target)
                frontier.append(target)
        if len(roots) != 1 or not any(graph.nodes[node]["kind"] == "model_variable" for node in reachable):
            raise ValueError(f"Critical field has no unique COBOL-to-R model path: {field}")


def build(root, analytics=False, rscript="Rscript"):
    root = root.resolve()
    state = root / OUTPUT
    state.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(state / "refresh.lock.db", timeout=120)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        config_file = root / CONFIG
        config = json.loads(config_file.read_text(encoding="utf-8")) if config_file.exists() else {}
        structure = read_index(root)
        graph = Graph(config)
        sources = {path.relative_to(root).as_posix(): path.read_text(encoding="utf-8", errors="replace")
                   for path in source_paths(root)}
        for path, source in sources.items():
            try:
                suffix = Path(path).suffix.lower()
                if suffix == ".cpy":
                    graph.copybook(path, source)
                elif suffix == ".py":
                    graph.python(path, source)
                elif suffix == ".r":
                    graph.r(path, source)
            except (SyntaxError, ValueError) as error:
                graph.diagnostics.append(f"{path}: {error}")
        graph.cobol_datasets(sources)
        graph.transfers_to_edges()
        graph.connect_structure(structure)
        mark_precision(graph)
        validate_contracts(config, graph)
        snapshot = dict(version=1, generation=uuid.uuid4().hex, nodes=list(graph.nodes.values()),
                        edges=list(graph.edges.values()), diagnostics=graph.diagnostics)
        if analytics:
            churn, coupling, cochange = history(root, graph, structure)
            from .risk import write_risk

            with tempfile.TemporaryDirectory(dir=state) as directory:
                work = Path(directory)
                atomic_json(work / "input.json", dict(
                    nodes=structure["nodes"] + snapshot["nodes"], edges=structure["edges"] + snapshot["edges"],
                    file_churn=churn, cochange_degree=coupling
                ))
                subprocess.run([rscript, "--vanilla", str(EXTENSION / "graph_analytics/risk.R"), str(work)],
                               cwd=root, check=True)
                write_risk(work, snapshot["generation"])
                atomic_json(work / "cochange.json", cochange)
                for name in ("node_risk.parquet", "hotspots.png", "cochange.json"):
                    (work / name).replace(state / name)
        atomic_json(state / "lineage_graph.json", snapshot)
    return len(snapshot["nodes"]), len(snapshot["edges"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--analytics", action="store_true")
    parser.add_argument("--rscript", default="Rscript")
    parser.add_argument("--watch", action="store_true")
    args = parser.parse_args()
    root = args.root.resolve()

    def refresh():
        nodes, edges = build(root, args.analytics, args.rscript)
        print(f"Refreshed {nodes} lineage nodes and {edges} edges", flush=True)

    refresh()
    if args.watch:
        from watchfiles import watch

        def relevant(_, path):
            relative = Path(path).relative_to(root)
            return (not {".git", ".codegraph"}.intersection(relative.parts)
                    and (relative.name == CONFIG or relative.suffix.lower() in SUFFIXES))

        for _ in watch(root, watch_filter=relevant):
            try:
                refresh()
            except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
                print(f"Refresh failed: {error}", flush=True)


if __name__ == "__main__":
    main()
