"""Join source evidence across storage boundaries using explicit dataset identities."""

import hashlib
import json
import os
import re
import subprocess
import tempfile
from collections import defaultdict
from pathlib import Path

from .detect import R_DPLYR, R_MODEL, R_READ, R_TABLE, cobol_bindings, jcl_bindings, python_operations
from .layout import layout

SUFFIXES = {".cpy", ".cbl", ".cob", ".jcl", ".py", ".r"}
CONFIG = "codegraph-hybrid.json"


def source_paths(root):
    files = subprocess.check_output(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=root
    )
    return sorted({
        path for raw in files.split(b"\0") if raw
        for path in [root / os.fsdecode(raw)]
        if path.suffix.lower() in SUFFIXES and path.resolve().is_relative_to(root)
        and not path.is_symlink() and path.is_file()
    })


def atomic_json(path, data):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            json.dump(data, file, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            file.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


class Graph:
    def __init__(self, config):
        self.config = config
        self.nodes = {}
        self.edges = {}
        self.diagnostics = []
        self.datasets = defaultdict(set)
        self.frames = defaultdict(set)
        self.frame_ends = {}
        self.transfers = []

    def node(self, kind, name, *scope, **metadata):
        key = json.dumps((kind, *scope, name), ensure_ascii=False)
        identity = "hybrid:" + hashlib.sha256(key.encode()).hexdigest()
        self.nodes.setdefault(identity, dict(id=identity, kind=kind, name=name, **metadata))
        return identity

    def link(self, source, target, kind, **evidence):
        key = source, target, kind, evidence.get("path"), evidence.get("line")
        self.edges[key] = dict(source=source, target=target, kind=kind, **evidence)

    def dataset(self, name):
        return self.config.get("aliases", {}).get(name, name)

    def column(self, dataset, name):
        self.datasets[dataset].add(name)
        return self.node("dataset_column", name, dataset, dataset=dataset)

    def frame_column(self, frame, name):
        self.frames[frame].add(name)
        path, line, variable, language = frame
        return self.node("frame_column", name, *frame, path=path, line=line,
                         qualified_name=f"{variable}.{name}", language=language,
                         end_line=self.frame_ends.get(frame, line))

    def wire(self, frame, dataset, direction, line, names=None):
        dataset = self.dataset(dataset)
        if names:
            self.datasets[dataset].update(names)
        self.transfers.append((frame, dataset, direction, line, set(names) if names else None))

    def transfers_to_edges(self):
        # Resolve schemas across files regardless of discovery order.
        changed = True
        while changed:
            changed = False
            for frame, dataset, direction, _, names in self.transfers:
                if direction == "carry":
                    source, target = self.frames[frame], self.frames[dataset]
                    count = len(target)
                    target.update(source - names)
                    changed |= len(target) != count
                    continue
                frame_columns = self.frames[frame]
                columns = self.datasets[dataset]
                source, target = (columns, frame_columns) if direction == "read" else (frame_columns, columns)
                count = len(target)
                target.update(source if names is None else source & names)
                changed |= len(target) != count
        for frame, dataset, direction, line, names in self.transfers:
            if direction == "carry":
                for name in sorted(self.frames[frame] - names):
                    self.link(self.frame_column(frame, name), self.frame_column(dataset, name),
                              "transform", path=frame[0], line=line)
                continue
            common = self.frames[frame] & self.datasets[dataset]
            if names is not None:
                common &= names
            for name in sorted(common):
                column, variable = self.column(dataset, name), self.frame_column(frame, name)
                source, target = (column, variable) if direction == "read" else (variable, column)
                self.link(source, target, direction, path=frame[0], line=line)

    def python(self, path, source):
        scopes = defaultdict(dict)
        for scope, kind, variable, *args in python_operations(source):
            frames = scopes[scope]
            if kind == "forget":
                frames.pop(variable, None)
            elif kind == "read":
                dataset, names, line, end_line = args
                frame = frames[variable] = (path, line, variable, "python")
                self.frame_ends[frame] = end_line
                self.wire(frame, dataset, kind, line,
                          names if isinstance(names, (tuple, list)) and all(isinstance(n, str) for n in names) else None)
            elif kind == "write" and variable in frames:
                dataset, line, _ = args
                self.wire(frames[variable], dataset, kind, line)
            elif kind == "with_columns":
                source_variable, operations, line, end_line = args
                old_frame = frames.get(source_variable)
                target_frame = frames[variable] = (path, line, variable, "python")
                self.frame_ends[target_frame] = end_line
                if old_frame:
                    self.transfers.append((old_frame, target_frame, "carry", line,
                                           {column for column, _, _ in operations}))
                    for column, inputs, dtype in operations:
                        target = self.frame_column(target_frame, column)
                        for name in inputs:
                            self.link(self.frame_column(old_frame, name), target, "transform",
                                      path=path, line=line, dtype=dtype if isinstance(dtype, str) else None)
            elif kind == "derive":
                column, inputs, dtype, line, end_line = args
                # Give the write a new version so casting a column in place is an edge.
                old_frame = frames.get(variable)
                target_frame = (path, line, variable, "python")
                self.frame_ends[target_frame] = end_line
                if old_frame:
                    self.transfers.append((old_frame, target_frame, "carry", line, {column}))
                target = self.frame_column(target_frame, column)
                for source_var, source_col in inputs:
                    if source_var in frames:
                        self.link(self.frame_column(frames[source_var], source_col), target, "transform",
                                  path=path, line=line, dtype=dtype if isinstance(dtype, str) else None)
                frames[variable] = target_frame

    def r(self, path, source):
        frames = {}
        for line, row in enumerate(source.splitlines(), 1):
            if row.lstrip().startswith("#"):
                continue
            read = R_READ.match(row) or R_TABLE.match(row)
            if read:
                frame = frames[read[1]] = (path, line, read[1], "r")
                self.wire(frame, read[3], "read", line)
                continue
            transform = R_DPLYR.match(row)
            if transform and transform[2] in frames:
                source_frame = frames[transform[2]]
                target_frame = frames[transform[1]] = (path, line, transform[1], "r")
                renames = set()
                for term in transform[4].split(","):
                    parts = [p.strip() for p in term.split("=")]
                    if 1 <= len(parts) <= 2 and all(re.fullmatch(r"[A-Za-z_.][\w.]*", p) for p in parts):
                        self.link(self.frame_column(source_frame, parts[-1]),
                                  self.frame_column(target_frame, parts[0]), "transform", path=path, line=line)
                        renames.add(parts[-1])
                if transform[3] == "rename":
                    self.transfers.append((source_frame, target_frame, "carry", line, renames))
                continue
            match = R_MODEL.search(row)
            if match and match[3] in frames:
                for name in sorted({match[1], *re.findall(r"[A-Za-z_][\w.]*", match[2])} - {"."}):
                    target = self.node("model_variable", name, path, line, path=path, line=line, end_line=line,
                                       language="r", role="response" if name == match[1] else "predictor")
                    self.link(self.frame_column(frames[match[3]], name), target, "model", path=path, line=line)
            assignment = re.match(r"^\s*([\w.]+)\s*(?:<-|=(?!=))", row)
            if assignment:
                frames.pop(assignment[1], None)

    def copybook(self, path, text):
        for row in layout(text):
            metadata = dict(row)
            name = metadata.pop("name")
            self.node("cobol_field" if row["picture"] else "cobol_group", name,
                      path, row["qualified_name"], row["line"], path=path, language="cobol", **metadata)

    def cobol_datasets(self, sources):
        books = defaultdict(set)
        for path in sources:
            if Path(path).suffix.lower() == ".cpy":
                books[Path(path).stem.upper()].add(path)

        jcl = defaultdict(list)
        for path, source in sources.items():
            if Path(path).suffix.lower() == ".jcl":
                for program, dd, dataset, line in jcl_bindings(source):
                    jcl[program, dd].append((dataset, path, line))

        bindings = list(self.config.get("contracts", []))
        configured = {(item["copybook"], self.dataset(item["dataset"])) for item in bindings}
        for path, source in sources.items():
            if Path(path).suffix.lower() not in {".cbl", ".cob"}:
                continue
            for program, fd, dd, book in cobol_bindings(source):
                if len(books[book]) != 1:
                    self.diagnostics.append(f"{path}: unresolved or ambiguous COPY {book} for FD {fd}")
                    continue
                copybook = next(iter(books[book]))
                for dataset, job, line in jcl[program, dd]:
                    if (copybook, self.dataset(dataset)) not in configured:
                        bindings.append(dict(copybook=copybook, dataset=dataset, evidence=dict(
                            path=job, line=line, program=program, fd=fd, ddname=dd)))

        for binding in bindings:
            book, dataset = binding["copybook"], self.dataset(binding["dataset"])
            new_names = binding.get("columns")
            matches = []
            for node in list(self.nodes.values()):
                if node["kind"] != "cobol_field" or node["path"] != book:
                    continue
                field = node["qualified_name"]
                if new_names is not None and field not in new_names:
                    continue
                if node["repeated"] or node["name"] == "FILLER":
                    continue
                name = node["name"] if new_names is None else new_names[field]
                if isinstance(name, str) and name:
                    matches.append((node, name))
            counts = defaultdict(int)
            for _, name in matches:
                counts[name] += 1
            for node, name in matches:
                if counts[name] > 1:
                    self.diagnostics.append(f"{book}: ambiguous dataset column {name} in {dataset}")
                    continue
                self.link(node["id"], self.column(dataset, name), "serialize", **binding.get("evidence", {}))
            if not matches:
                self.diagnostics.append(f"{book}: no supported fields matched contract for {dataset}")

    def connect_structure(self, structural):
        symbols = defaultdict(set)
        structural_files = defaultdict(list)
        for node in structural["nodes"]:
            if node["kind"] == "file":
                structural_files[node["path"]].append(node["id"])
            if node["language"] == "cobol":
                symbols[node["path"], node["line"], node["name"].upper()].add(node["id"])
        for node in self.nodes.values():
            if node["kind"] in {"cobol_field", "cobol_group"}:
                anchors = symbols[node["path"], node["line"], node["name"]]
                for symbol in sorted(anchors or structural_files[node["path"]]):
                    self.link(symbol, node["id"], "defines")
            elif node["kind"] in {"frame_column", "model_variable"}:
                # File nodes anchor data flow when the structural index has no column symbol.
                for symbol in structural_files.get(node["path"], ()):
                    self.link(symbol, node["id"], "defines")
