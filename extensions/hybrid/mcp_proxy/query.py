"""Resolve lineage and impact queries against local snapshots."""

import json
import subprocess
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from cobol_lineage.build import OUTPUT
from cobol_lineage.structural import read_index


def read_lineage(state):
    path = state / "lineage_graph.json"
    if not path.is_file():
        raise ValueError("Build the hybrid lineage snapshot before querying it.")
    result = json.loads(path.read_text(encoding="utf-8"))
    if result["version"] != 1:
        raise ValueError("Unsupported hybrid snapshot version. Refresh the snapshot.")
    return result


def read_risk(state):
    import pyarrow.parquet as pq

    path = state / "node_risk.parquet"
    if not path.is_file():
        return None, {}
    table = pq.read_table(path, columns=["id", "score", "risk"])
    generation = (table.schema.metadata or {}).get(b"generation", b"").decode()
    return generation, {row["id"]: row for row in table.to_pylist()}


def changed_paths(root, diff=None, base=None):
    if diff is None:
        head = "HEAD"
        for ref in [base] if base else ["origin/main", "main", "origin/master", "master"]:
            result = subprocess.run(["git", "merge-base", "--", "HEAD", ref], cwd=root, capture_output=True)
            if result.returncode == 0:
                head = result.stdout.decode().strip()
                break
        result = subprocess.run(["git", "diff", "--name-only", "--no-renames", "-z", head, "--"],
                                cwd=root, capture_output=True)
        untracked = subprocess.run(["git", "ls-files", "-z", "--others", "--exclude-standard"],
                                   cwd=root, capture_output=True)
        return {path.decode("utf-8", "replace")
                for path in (result.stdout + untracked.stdout).split(b"\0") if path}
    result = subprocess.run(["git", "apply", "--numstat", "-z", "--allow-empty"], cwd=root,
                            input=diff.encode(), capture_output=True)
    if result.returncode:
        raise ValueError("Provide a unified Git diff.")
    paths = set()
    chunks = iter(result.stdout.split(b"\0"))
    for entry in chunks:
        if not entry:
            continue
        path = entry.split(b"\t", 2)[-1]
        records = [path] if path else [next(chunks), next(chunks)]
        paths.update(record.decode("utf-8", "replace") for record in records)
    return paths


STRUCTURAL_DEPENDENCY = {"calls", "imports", "references", "extends", "implements",
                         "instantiates", "type_of", "overrides", "decorates"}


class Query:
    def __init__(self, root, structure=False, *, test_patterns=None, tests_only=False):
        state = root / OUTPUT
        self.test_patterns = test_patterns if test_patterns is not None else ("tests/*.rs", "tests.rs", "test_*.rs", "*_test.rs")
        if tests_only:
            index = read_index(root)
            lineage = {"nodes": [], "edges": [], "generation": None, "diagnostics": []}
            generation, self.risk = None, {}
        elif structure:
            with ThreadPoolExecutor(max_workers=3) as pool:
                local = pool.submit(read_lineage, state)
                native = pool.submit(read_index, root)
                risk = pool.submit(read_risk, state)
                lineage, index = local.result(), native.result()
                generation, self.risk = risk.result()
        else:
            lineage = read_lineage(state)
            index = {"nodes": [], "edges": []}
            generation, self.risk = None, {}
        self.risk_available = generation == lineage["generation"]
        if not self.risk_available:
            self.risk = {}
        self.diagnostics = lineage["diagnostics"]
        self.nodes = {node["id"]: node for node in index["nodes"] + lineage["nodes"]}
        self.outgoing, self.impact = defaultdict(list), defaultdict(list)
        for edge in lineage["edges"]:
            if edge["source"] in self.nodes and edge["target"] in self.nodes:
                self.outgoing[edge["source"]].append((edge["target"], edge))
                self.impact[edge["source"]].append((edge["target"], edge))
                if edge["kind"] == "defines":
                    self.impact[edge["target"]].append((edge["source"], edge))
        self.test_incoming = defaultdict(list)
        for edge in index["edges"]:
            if edge["source"] not in self.nodes or edge["target"] not in self.nodes:
                continue
            if edge["kind"] in {"calls", "references", "imports"}:
                self.test_incoming[edge["target"]].append((edge["source"], edge))
            if edge["kind"] in STRUCTURAL_DEPENDENCY:
                self.impact[edge["target"]].append((edge["source"], edge))
            elif edge["kind"] == "contains":
                self.impact[edge["source"]].append((edge["target"], edge))

    def resolve(self, name, field=False):
        name = name.casefold()
        return sorted(node_id for node_id, node in self.nodes.items()
                      if (not field or node["kind"] == "cobol_field") and name in {
                          node.get("name", "").casefold(), (node.get("qualified_name") or "").casefold(),
                          f'{node.get("path")}:{node.get("qualified_name")}'.casefold(), node_id.casefold()
                      })

    def walk(self, roots, adjacency, depth=None):
        queue = deque((node, 0) for node in roots)
        visited, edges = set(roots), {}
        while queue:
            node, hops = queue.popleft()
            if depth is not None and hops >= depth:
                continue
            for target, edge in adjacency[node]:
                key = edge["source"], edge["target"], edge["kind"], edge.get("path"), edge.get("line")
                edges[key] = edge, target
                if target not in visited:
                    visited.add(target)
                    queue.append((target, hops + 1))
        return visited, edges.values()

    def description(self, identity):
        node = self.nodes[identity]
        location = node.get("path") or node.get("dataset") or ""
        if node.get("line"):
            location += f':{node["line"]}'
        name = node.get("qualified_name") or node["name"]
        return f'{name} [{node["kind"]}{", " + location if location else ""}]'

    def trace(self, field):
        roots = self.resolve(field, field=True)
        if not roots:
            return ["No matching COBOL field.", *self.diagnostics]
        _, edges = self.walk(roots, self.outgoing)
        rows = []
        for identity in roots:
            node = self.nodes[identity]
            rows.append(f'{self.description(identity)} | {node["usage"]} {node["picture"]}'
                        f' | offset {node["offset"]}, size {node["size"]}, scale {node["scale"]}')
        rows.extend(self.edge_text(edge) for edge, _ in edges)
        if len(rows) == len(roots):
            rows.append("No downstream lineage evidence.")
        return rows

    def edge_text(self, edge):
        text = f'{self.description(edge["source"])} --{edge["kind"]}--> {self.description(edge["target"])}'
        if edge.get("path"):
            text += f' | evidence {edge["path"]}:{edge.get("line") or "?"}'
        if edge.get("alert"):
            text += f' | {edge["alert"]}'
        return text

    def blast(self, symbol, edited):
        roots = self.resolve(symbol)
        if not roots:
            return ["No matching symbol or data field."]
        scores = [self.risk.get(node, {}).get("score") for node in roots]
        score = max((value for value in scores if value is not None), default=None)
        depth = 3 if score is None or score >= 0.65 else 2 if score >= 0.35 else 1
        visited, edges = self.walk(roots, self.impact, depth)
        risk_message = "Risk unavailable; refresh with --analytics." if score is None else f'Max risk score {score:.3f}.'
        rows = [f'Impact through {depth} hops. {risk_message}']
        rows.extend(self.description(node) for node in roots)
        sorted_edges = sorted(edges, key=lambda pair: (
            not bool(pair[0].get("alert")), self.nodes[pair[1]].get("path") not in edited,
            -self.risk.get(pair[1], {}).get("score", 0), self.description(pair[1])
        ))
        rows.extend(self.edge_text(edge) for edge, _ in sorted_edges)
        # Signatures retain useful context without including function bodies.
        for identity in sorted(visited, key=lambda node: (self.nodes[node].get("path") not in edited, node)):
            node = self.nodes[identity]
            risk = self.risk.get(identity)
            if node.get("signature") or risk:
                score_text = f' | {risk["risk"]} {risk["score"]:.3f}' if risk else ""
                rows.append(f'{self.description(identity)}{score_text} | {node.get("signature") or ""}'.rstrip(" |"))
        return rows

    def find_tests(self, target_nodes: list[str]) -> dict[str, list[dict]]:
        visited, _ = self.walk([node for node in target_nodes if node in self.nodes], self.test_incoming)
        found = defaultdict(list)
        for identity in sorted(visited):
            node = self.nodes[identity]
            if node["kind"] not in {"function", "method"} or not node.get("path"):
                continue
            language = node.get("language")
            if language == "python" and node["kind"] == "function" and node["name"].startswith("test_"):
                found[language].append(node)
            elif language == "rust" and (
                "#[test]" in (node.get("signature") or "")
                or any(Path(node["path"]).match(pattern) for pattern in self.test_patterns)
            ):
                found[language].append(node)
        return dict(found)

    def tests(self, diff_paths, patterns):
        seeds = defaultdict(list)
        for node_id, node in self.nodes.items():
            if node.get("path") in diff_paths:
                seeds[node["path"]].append(node_id)
        coverage = defaultdict(set)
        for path, roots in sorted(seeds.items()):
            visited, _ = self.walk(roots, self.impact)
            for node in visited:
                candidate = self.nodes[node].get("path")
                if candidate and any(Path(candidate).match(pattern) for pattern in patterns):
                    coverage[candidate].add(path)
        # Greedy set cover over evidence we actually have.
        pending = set(diff_paths)
        rows = []
        for _ in range(len(coverage)):
            path = min(coverage, key=lambda key: (-len(coverage[key] & pending), key))
            covers = coverage.pop(path) & pending
            if not covers:
                break
            rows.append(f'{path} covers {", ".join(sorted(covers))}')
            pending -= covers
        if pending:
            rows.append(f'No linked test or validation script for {", ".join(sorted(pending))}.')
        return rows or ["No changed paths."]
