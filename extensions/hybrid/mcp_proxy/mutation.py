"""Prepare and apply local graph-anchored source edits."""

import ast
import difflib
import hashlib
import json
import keyword
import os
import re
import sqlite3
import stat
import subprocess
import tempfile
import tokenize
import uuid
from contextlib import closing
from io import BytesIO
from pathlib import Path

from byte_edits import Edit, apply_edits, select_edit
from cobol_lineage.build import OUTPUT, build
from cobol_lineage.graph import CONFIG
from cobol_lineage.layout import layout, source_areas
from .query import Query
from .syntax_anchors import python_spans, r_spans

COBOL_NAME = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)*")
TX_ID = re.compile(r"[a-f0-9]{32}")


def digest(content):
    return hashlib.sha256(content).digest()


def match_case(value, spelling):
    if spelling.islower():
        return value.lower()
    if spelling.isupper():
        return value.upper()
    return value.title() if spelling.istitle() else value


def source_file(root, name):
    relative = Path(name)
    path = root / relative
    if (relative.is_absolute() or ".." in relative.parts
            or path.resolve() != path or not path.is_file()
            or (name != CONFIG and path.suffix.lower() not in {".cpy", ".py", ".r", ".rs"})):
        raise ValueError(f"Unsupported source path: {name}")
    return path


def line_range(content, line):
    lines = content.splitlines(keepends=True)
    if not 1 <= line <= len(lines):
        raise ValueError(f"Source line {line} is unavailable. Refresh the graph.")
    start = sum(map(len, lines[:line - 1]))
    return start, lines[line - 1]


def cobol_tokens(area):
    index = 0
    while index < len(area):
        if area[index].isspace():
            index += 1
            continue
        if area.startswith("*>", index):
            return
        start = index
        quote = area[index] if area[index] in {"'", '"'} else None
        index += 1
        if quote:
            while index < len(area):
                index += 1
                if area[index - 1] == quote:
                    if index == len(area) or area[index] != quote:
                        break
                    index += 1
        elif area[start] != ".":
            while (index < len(area) and not area[index].isspace()
                   and area[index] != "." and not area.startswith("*>", index)):
                index += 1
        yield area[start:index], start, index


def clause_operand(tokens, keywords, optional_is=False):
    for index, (word, _, _) in enumerate(tokens[:-1]):
        if word.upper() in keywords:
            operand = index + 1
            if optional_is and tokens[operand][0].upper() == "IS":
                operand += 1
            if operand < len(tokens):
                return tokens[operand]
    return None


def declaration(data, node):
    line = node["line"]
    _, row = line_range(data, line)
    raw = row.decode().rstrip("\r\n")
    areas = {number: (area, start) for number, area, start in source_areas(data.decode())}
    code, start = areas.get(line, ("", 0))
    tokens = list(cobol_tokens(code))
    if len(tokens) < 2 or tokens[0][0] != f'{node["level"]:02d}' or tokens[1][0].upper() != node["name"].upper():
        raise ValueError("The COBOL declaration changed. Refresh the graph.")
    if start and ("\t" in raw[:72] or not raw[:72].isascii() or raw[6] != " "):
        raise ValueError("Fixed COBOL edits require an ASCII declaration on a normal source line.")
    return raw, tokens, start


def fixed_columns(source, edits, lines):
    result = list(edits)
    for number in lines:
        start, row = line_range(source, number)
        chunk = row.rstrip(b"\r\n")
        locals_ = [edit for edit in edits if start <= edit.start < start + len(chunk)]
        if not locals_:
            continue
        if any(edit.start < start + 7 or edit.end > start + min(72, len(chunk)) for edit in locals_):
            raise ValueError("Fixed COBOL edit exceeds the code area.")
        local = [Edit(edit.start - start, edit.expected, edit.replacement) for edit in locals_]
        changed = apply_edits(chunk[:72], local)
        if len(changed.rstrip(b" ")) > 72:
            raise ValueError("Mutation crosses fixed COBOL column 72.")
        width = min(72, len(chunk))
        changed = changed[:72].ljust(width)
        result = [edit for edit in result if edit not in locals_]
        result.append(Edit(start, chunk[:72], changed))
    return result


def validate(source, data, root):
    suffix = source.suffix.lower()
    if suffix == ".py":
        ast.parse(data, filename=str(source))
    elif suffix == ".cpy":
        if not layout(data.decode()):
            raise ValueError(f"No supported declarations in {source.name}")
    elif suffix == ".r":
        subprocess.run(
            [os.environ.get("HYBRID_RSCRIPT", "Rscript"), "--vanilla", "-e", 'invisible(parse(file=file("stdin")))'],
            cwd=root, input=data, check=True, capture_output=True
        )


def replace_file(path, data):
    mode = stat.S_IMODE(path.stat().st_mode)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
            output.close()
            temporary.chmod(mode)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


class MutationEngine:
    def __init__(self, root, sync):
        self.root = root
        self.sync = sync
        self.state = root / OUTPUT

    def _journal(self):
        self.state.mkdir(parents=True, exist_ok=True)
        journal = self.state / "mutations.db"
        if journal.resolve() != journal:
            raise ValueError("Mutation journal must be a local file inside the project.")
        fd = os.open(journal, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
        db = sqlite3.connect(journal, timeout=10)
        db.executescript("""
            CREATE TABLE IF NOT EXISTS plans (id TEXT PRIMARY KEY, status TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS files (
                tx TEXT NOT NULL, path TEXT NOT NULL, before BLOB NOT NULL, after BLOB NOT NULL,
                PRIMARY KEY(tx, path)
            );
        """)
        return db

    def discard_preview(self, tx_id):
        if not TX_ID.fullmatch(tx_id):
            raise ValueError("Invalid preview transaction ID.")
        with closing(self._journal()) as db, db:
            if db.execute("DELETE FROM plans WHERE id = ? AND status = 'previewed'", (tx_id,)).rowcount:
                db.execute("DELETE FROM files WHERE tx = ?", (tx_id,))

    def preview(self, operation, node_id, value, anchors=(), position=None, propagate=False):
        graph = Query(self.root, structure=True)
        node = graph.nodes.get(node_id)
        if not node or not node.get("path"):
            raise ValueError("Provide an exact source-backed node ID from the graph.")
        path = node["path"]
        originals = {path: source_file(self.root, path).read_bytes()}
        data = originals[path]
        if operation == "rename" and node.get("language") == "rust":
            if anchors or position:
                raise ValueError("Rust renames use semantic workspace edits supplied by rust-analyzer.")
            from .rust_rename import rename_files

            files = rename_files(self.root, source_file(self.root, path), node, value)
            return self._stage(graph, [node_id], files, ["Semantic Rust workspace rename."])

        edits = {path: []}
        syntax = {}
        fixed_lines = set()
        notes = []
        if operation in {"rename", "alter_type", "add_field"}:
            if node["kind"] not in {"cobol_field", "cobol_group"} or Path(path).suffix.lower() != ".cpy":
                raise ValueError("This schema operation requires a COBOL copybook node.")
            raw, tokens, column = declaration(data, node)
            fixed = bool(column)
            number = node["line"]
            if fixed:
                fixed_lines.add(number)
            start, _ = line_range(data, number)

            def span(left, right, replacement):
                begin = start + len(raw[:column + left].encode())
                end = start + len(raw[:column + right].encode())
                return Edit(begin, data[begin:end], replacement.encode())

            if operation == "rename":
                if not COBOL_NAME.fullmatch(value):
                    raise ValueError("Invalid COBOL data name.")
                edits[path].append(span(*tokens[1][1:], value.upper()))
                parent = node["qualified_name"].rpartition(".")[0]
                for sibling in layout(data.decode()):
                    if (sibling["redefines"] != node["name"]
                            or sibling["qualified_name"].rpartition(".")[0] != parent):
                        continue
                    row, sibling_tokens, prefix = declaration(data, sibling)
                    reference = clause_operand(sibling_tokens[2:], {"REDEFINES"})
                    if not reference or reference[0].upper() != node["name"]:
                        raise ValueError("A REDEFINES reference spans multiple lines.")
                    row_start, _ = line_range(data, sibling["line"])
                    _, left, right = reference
                    begin = row_start + len(row[:prefix + left].encode())
                    end = row_start + len(row[:prefix + right].encode())
                    edits[path].append(Edit(begin, data[begin:end], value.upper().encode()))
                    if prefix:
                        fixed_lines.add(sibling["line"])
                notes.append("Review external COBOL references and dataset contracts before applying.")
            elif operation == "alter_type":
                picture = clause_operand(tokens[2:], {"PIC", "PICTURE"}, optional_is=True)
                if not picture or picture[0].upper() != node.get("picture") or not re.fullmatch(r"[AX9SV()0-9]+", value.upper()):
                    raise ValueError("Provide a supported single-line PIC for the indexed field.")
                edits[path].append(span(*picture[1:], value.upper()))
                notes.append("Review the changed record layout and consumer types before applying.")
            else:
                name, _, picture = value.partition(" ")
                if (node["kind"] != "cobol_group" or not COBOL_NAME.fullmatch(name)
                        or not re.fullmatch(r"[AX9SV()0-9]+", picture.upper())):
                    raise ValueError("Provide a group and a field value in the form NAME PIC.")
                rows = layout(data.decode())
                children = [row for row in rows
                            if row["qualified_name"].rpartition(".")[0] == node["qualified_name"]]
                if children:
                    level = children[0]["level"]
                    if any(row["level"] != level for row in children):
                        raise ValueError("Group children have mixed levels.")
                else:
                    level = node["level"] + 1
                if level > 49 or position != "first":
                    raise ValueError("Supported insertion position is first, at a child level through 49.")
                prefix = " " * 11 if fixed else " " * (len(raw) - len(raw.lstrip()) + 2)
                newline = "\r\n" if b"\r\n" in data else "\n"
                entry = f"{prefix}{level:02d} {name.upper()} PIC {picture.upper()}.{newline}"
                _, first_line = line_range(data, number)
                if not first_line.endswith(b"\n") or tokens[-1][0] != ".":
                    raise ValueError("The group header must end with a period and newline.")
                offset = start + len(first_line)
                if fixed and len(entry.rstrip("\r\n").encode()) > 72:
                    raise ValueError("New field crosses fixed COBOL column 72.")
                edits[path].append(Edit(offset, b"", entry.encode()))
        elif operation == "patch_logic":
            if Path(path).suffix.lower() != ".py":
                raise ValueError("Logic patches currently require a Python symbol.")
        else:
            raise ValueError("Supported operations: rename, alter_type, add_field, patch_logic.")

        reachable, _ = graph.walk([node_id], graph.outgoing)

        def source_spans(target_path):
            if target_path not in originals:
                originals[target_path] = source_file(self.root, target_path).read_bytes()
            original = originals[target_path]
            if target_path not in syntax:
                spans = python_spans(original) if Path(target_path).suffix.lower() == ".py" else r_spans(original, self.root)
                syntax[target_path] = list(spans)
            return original, syntax[target_path]

        anchors = list(anchors)
        if operation == "rename" and propagate:
            old_name = node["name"].casefold()
            matching = {
                identity for identity in reachable
                if graph.nodes[identity]["kind"] in {"frame_column", "model_variable"}
                and graph.nodes[identity]["name"].casefold() == old_name
            }
            # A transform can read the old column while producing a differently named column.
            usages = {
                downstream for identity in matching for downstream, edge in graph.outgoing[identity]
                if edge["kind"] == "transform"
                and graph.nodes[downstream].get("path") == edge.get("path")
                and graph.nodes[downstream].get("line") == edge.get("line")
            }
            for identity in sorted(matching | usages):
                target = graph.nodes[identity]
                target_path = target["path"]
                if Path(target_path).suffix.lower() not in {".py", ".r"}:
                    continue
                original, spans = source_spans(target_path)
                for first, last, left, right in sorted(set(spans)):
                    if not target["line"] <= first <= last <= (target.get("end_line") or target["line"]):
                        continue
                    expected = original[left:right].decode()
                    quoted = len(expected) > 1 and expected[0] in {"'", '"'} and expected[-1] == expected[0]
                    spelling = expected[1:-1] if quoted else expected
                    if spelling.casefold() != old_name:
                        continue
                    replacement = match_case(value, spelling)
                    if quoted:
                        replacement = expected[0] + replacement + expected[-1]
                    elif (not replacement.isidentifier()
                          or keyword.iskeyword(replacement)
                          or (Path(target_path).suffix.lower() == ".r"
                              and replacement in {"if", "else", "repeat", "while", "function", "for", "in",
                                                  "next", "break", "TRUE", "FALSE", "NULL", "Inf", "NaN", "NA"})):
                        raise ValueError(f"Rename requires a valid identifier for {target_path}:{first}.")
                    anchors.append(dict(node_id=identity, line=first, expected=expected,
                                        replacement=replacement, _offset=left, _automatic=True))

        for request in anchors:
            target = graph.nodes.get(request["node_id"])
            if (not target or not target.get("path") or not target.get("line")
                    or request["node_id"] not in reachable):
                raise ValueError("An edit anchor must name the target or a downstream lineage node.")
            target_path = target["path"]
            target_line = request["line"]
            if not target["line"] <= target_line <= (target.get("end_line") or target["line"]):
                raise ValueError("Anchor is outside the indexed node span.")
            if Path(target_path).suffix.lower() not in {".py", ".r"}:
                raise ValueError("Explicit replacement anchors support Python and R.")
            original, spans = source_spans(target_path)
            candidates = [(start, end) for first, last, start, end in spans
                          if first == target_line and last <= (target.get("end_line") or target["line"])
                          and start == request.get("_offset", start)]
            edit = select_edit(original, candidates, request["expected"].encode(), request["replacement"].encode())
            pending = edits.setdefault(target_path, [])
            if request.get("_automatic") and any(other.start < edit.end and edit.start < other.end for other in pending):
                continue
            pending.append(edit)
        if operation == "patch_logic" and not edits[path]:
            raise ValueError("Include an exact before/after anchor on the Python node.")

        files = {}
        for name, changes in edits.items():
            before = originals[name]
            if name == path:
                changes = fixed_columns(before, changes, fixed_lines)
            after = apply_edits(before, changes)
            validate(source_file(self.root, name), after, self.root)
            if name == path and Path(name).suffix.lower() == ".cpy":
                names = [row["qualified_name"] for row in layout(after.decode()) if row["name"] != "FILLER"]
                if len(names) != len(set(names)):
                    raise ValueError("Mutation would leave duplicate qualified COBOL names.")
            if before != after:
                files[name] = before, after

        if operation == "rename" and (self.root / CONFIG).is_file():
            config_path = source_file(self.root, CONFIG)
            original = config_path.read_bytes()
            config = json.loads(original)
            old = node["qualified_name"]
            prefix = old.rpartition(".")[0]
            new = f"{prefix}.{value.upper()}" if prefix else value.upper()

            def renamed(field):
                return new + field[len(old):] if field == old or field.startswith(old + ".") else field

            before_config = json.loads(original)
            for contract in config.get("contracts", []):
                columns = contract.get("columns")
                if contract["copybook"] == path and columns is not None:
                    updated = {
                        renamed(field): (
                            match_case(value, alias)
                            if propagate and field == old and isinstance(alias, str)
                            and alias.casefold() == node["name"].casefold() else alias
                        )
                        for field, alias in columns.items()
                    }
                    if len(updated) != len(columns):
                        raise ValueError("Mutation would merge two contract columns.")
                    contract["columns"] = updated
            if "critical_fields" in config:
                config["critical_fields"] = [
                    path + ":" + renamed(field[len(path) + 1:]) if field.startswith(path + ":") else field
                    for field in config["critical_fields"]
                ]
            if before_config != config:
                files[CONFIG] = original, (json.dumps(config, ensure_ascii=False, indent=2) + "\n").encode()
        return self._stage(graph, [node_id, *(request["node_id"] for request in anchors)], files, notes)

    def _stage(self, graph, roots, files, notes):
        if not files:
            raise ValueError("The mutation would change no files.")
        tx_id = uuid.uuid4().hex
        with closing(self._journal()) as db, db:
            db.execute("INSERT INTO plans VALUES (?, 'previewed')", (tx_id,))
            db.executemany("INSERT INTO files VALUES (?, ?, ?, ?)",
                           ((tx_id, name, before, after) for name, (before, after) in files.items()))
        affected, _ = graph.walk(roots, graph.impact, depth=3)
        scores = [graph.risk[node]["score"] for node in affected if node in graph.risk]
        risk = max(scores, default=None)
        note = f"R risk {risk:.3f}" if risk is not None else "R risk unavailable"
        diff = []
        for name, (before, after) in files.items():
            diff.extend(difflib.unified_diff(before.decode().splitlines(), after.decode().splitlines(),
                                            f"a/{name}", f"b/{name}", n=2, lineterm=""))
        return "\n".join([f"Transaction {tx_id} | {note} | {len(affected)} impacted nodes", *notes, *diff])

    def extract(self, node_id, line, new_func_name):
        graph = Query(self.root, structure=True)
        node = graph.nodes.get(node_id)
        if not node or node.get("language") != "python" or node.get("kind") != "function":
            raise ValueError("Provide an indexed Python function.")
        if not new_func_name.isidentifier() or new_func_name.startswith("__"):
            raise ValueError("Provide a Python helper name.")
        text = source_file(self.root, node["path"]).read_bytes()
        candidates = [item for item in ast.walk(ast.parse(text))
                      if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == node["name"]
                      and node["line"] <= item.lineno <= line <= node["end_line"]]
        if len(candidates) != 1:
            raise ValueError("The indexed function is ambiguous or unavailable.")
        function = candidates[0]
        returns = [item for item in function.body if isinstance(item, ast.Return)
                   and item.lineno == line == item.end_lineno and item.value is not None]
        if len(returns) != 1:
            raise ValueError("Extract supports one single-line return directly inside the Python function.")
        statement = returns[0]
        safe_nodes = (ast.Constant, ast.Name, ast.Load, ast.BinOp, ast.UnaryOp,
                      ast.BoolOp, ast.Compare, ast.operator, ast.unaryop, ast.boolop, ast.cmpop)
        if any(not isinstance(item, safe_nodes) for item in ast.walk(statement.value)):
            raise ValueError("Extract supports simple expressions over literals and names.")
        # Introducing a local helper must not shadow an existing identifier in the enclosing function.
        identifiers = {token.string for token in tokenize.tokenize(BytesIO(text).readline)
                       if token.type == tokenize.NAME}
        if new_func_name in identifiers:
            raise ValueError("Choose a fresh helper name.")
        start, row = line_range(text, line)
        indent = row[:statement.col_offset].decode()
        if not indent or set(indent) - {" "}:
            raise ValueError("Extract requires space indentation.")
        newline = "\r\n" if row.endswith(b"\r\n") else "\n"
        expected = row[statement.col_offset:statement.end_col_offset].decode()
        expression = row[statement.value.col_offset:statement.value.end_col_offset].decode()
        replacement = newline.join([
            f"def {new_func_name}():",
            f"{indent}    return {expression}",
            f"{indent}return {new_func_name}()",
        ])
        return self.preview("patch_logic", node_id, "", [
            dict(node_id=node_id, line=line, expected=expected, replacement=replacement,
                 _offset=start + statement.col_offset)
        ])

    def disconnect(self, source_id, target_id, fallback):
        graph = Query(self.root, structure=True)
        source, target = graph.nodes.get(source_id), graph.nodes.get(target_id)
        if not source or not target or source.get("language") != "python":
            raise ValueError("Provide a Python caller and its indexed call target.")
        matches = [edge for caller, edge in graph.impact[target_id]
                   if caller == source_id and edge["kind"] == "calls" and edge.get("line")]
        if len(matches) != 1:
            raise ValueError("Disconnect requires one indexed call site with line evidence.")
        filename = source_file(self.root, source["path"])
        text = filename.read_bytes()
        line = matches[0]["line"]
        ast.parse(fallback, mode="eval")
        matches = [node for node in ast.walk(ast.parse(text)) if isinstance(node, ast.Call)
                   and isinstance(node.func, ast.Name) and node.func.id == target["name"]
                   and node.lineno == line == node.end_lineno]
        if len(matches) != 1:
            raise ValueError("The indexed call must match one direct, single-line Python call.")
        call = matches[0]
        start, row = line_range(text, line)
        expected = row[call.col_offset:call.end_col_offset].decode()
        return self.preview("patch_logic", source_id, "", [
            dict(node_id=source_id, line=line, expected=expected, replacement=f"({fallback})",
                 _offset=start + call.col_offset)
        ])

    def change(self, tx_id, rollback=False):
        if not TX_ID.fullmatch(tx_id):
            raise ValueError("Invalid transaction ID.")
        self.state.mkdir(parents=True, exist_ok=True)
        # Keep the lock separate from the persisted journal so status survives interruption.
        with closing(sqlite3.connect(self.state / "mutation.lock.db", timeout=10)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            with closing(self._journal()) as db:
                row = db.execute("SELECT status FROM plans WHERE id = ?", (tx_id,)).fetchone()
                allowed = {"applied", "applying", "rolling_back"} if rollback else {"previewed"}
                if not row or row[0] not in allowed:
                    raise ValueError("Transaction is unavailable for this operation.")
                changes = []
                for name, before, after in db.execute(
                    "SELECT path, before, after FROM files WHERE tx = ? ORDER BY path", (tx_id,)
                ):
                    path = source_file(self.root, name)
                    current = path.read_bytes()
                    expected = [after] if rollback else [before]
                    if rollback and row[0] != "applied":
                        expected.append(before)
                    if digest(current) not in {digest(content) for content in expected}:
                        raise ValueError(f"Source changed since the transaction: {name}. No changes applied.")
                    changes.append((path, current, before if rollback else after))

                def status(value):
                    with db:
                        db.execute("UPDATE plans SET status = ? WHERE id = ?", (value, tx_id))

                status("rolling_back" if rollback else "applying")
                written = []
                analytics = (self.state / "node_risk.parquet").is_file()
                try:
                    for path, current, replacement in changes:
                        if path.read_bytes() != current:
                            raise ValueError(f"Concurrent edit detected: {path.name}")
                        if current != replacement:
                            replace_file(path, replacement)
                            written.append((path, current, replacement))
                    self.sync()
                    build(self.root, analytics=analytics)
                except Exception:
                    conflict = False
                    for path, original, replacement in reversed(written):
                        if path.read_bytes() == replacement:
                            replace_file(path, original)
                        else:
                            conflict = True
                    if not conflict:
                        status(row[0])
                        try:
                            self.sync()
                            build(self.root, analytics=analytics)
                        except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError):
                            raise ValueError("Source restored, but graph refresh failed. Run sync and rebuild lineage.") from None
                    raise
                status("reverted" if rollback else "applied")
        return f"Transaction {tx_id} {'reverted' if rollback else 'applied'} and graph refreshed."
