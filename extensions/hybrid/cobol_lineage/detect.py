"""Recognize literal boundaries and simple dataframe operations in source code."""

import ast
import re

from .layout import source_lines

READ = {"read_csv", "read_fwf", "read_parquet", "read_table", "read_sql_table"}
WRITE = {"to_csv", "to_parquet", "to_sql", "write_csv", "write_parquet", "write_table"}


def python_operations(text):
    tree = ast.parse(text)
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    scoped = []
    for statement in ast.walk(tree):
        if not isinstance(statement, ast.stmt):
            continue
        scope = parents[statement]
        while not isinstance(scope, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            scope = parents[scope]
        scoped.append((statement, scope))
    for statement, scope in sorted(scoped, key=lambda entry: (entry[0].lineno, entry[0].col_offset)):
        end_line = getattr(statement, "end_lineno", statement.lineno)
        location = (statement.lineno, end_line)

        if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
            target, value = statement.targets[0], statement.value
            if isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name):
                column = literal(target.slice)
                if isinstance(column, str):
                    inputs = sorted({
                        (ref.value.id, literal(ref.slice))
                        for ref in ast.walk(value)
                        if isinstance(ref, ast.Subscript) and isinstance(ref.value, ast.Name)
                        and isinstance(literal(ref.slice), str)
                    })
                    dtype = None
                    if isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute):
                        if value.func.attr == "astype" and value.args:
                            dtype = literal(value.args[0])
                    yield (scope, "derive", target.value.id, column, inputs, dtype, *location)
        else:
            target = None
            value = statement.value if isinstance(statement, ast.Expr) else None
        if not isinstance(value, ast.Call) or not isinstance(value.func, ast.Attribute):
            if isinstance(target, ast.Name):
                yield (scope, "forget", target.id)
            continue
        name, receiver = value.func.attr, value.func.value
        if name == "with_columns" and isinstance(target, ast.Name) and isinstance(receiver, ast.Name):
            expressions = value.args
            if len(expressions) == 1 and isinstance(expressions[0], (ast.Tuple, ast.List)):
                expressions = expressions[0].elts
            operations = []
            for expression in expressions:
                if not isinstance(expression, ast.Call) or not isinstance(expression.func, ast.Attribute):
                    continue
                if expression.func.attr != "alias" or len(expression.args) != 1:
                    continue
                column = literal(expression.args[0])
                if not isinstance(column, str):
                    continue
                inputs, dtype = set(), None
                for child in ast.walk(expression.func.value):
                    if not isinstance(child, ast.Call) or not isinstance(child.func, ast.Attribute):
                        continue
                    if child.func.attr == "col" and len(child.args) == 1:
                        name_arg = literal(child.args[0])
                        if isinstance(name_arg, str):
                            inputs.add(name_arg)
                    if child.func.attr == "cast" and len(child.args) == 1:
                        cast = child.args[0]
                        dtype = cast.attr if isinstance(cast, ast.Attribute) else literal(cast)
                if inputs:
                    operations.append((column, sorted(inputs), dtype))
            if operations:
                yield (scope, "with_columns", target.id, receiver.id, operations, *location)
            else:
                yield (scope, "forget", target.id)
            continue
        if isinstance(target, ast.Name):
            yield (scope, "forget", target.id)
        if name in READ and isinstance(target, ast.Name):
            dataset = literal(value.args[0]) if value.args else next(
                (literal(kw.value) for kw in value.keywords if kw.arg in {"filepath_or_buffer", "source", "path", "table_name"}),
                None,
            )
            if isinstance(dataset, str):
                names = next((literal(kw.value) for kw in value.keywords
                              if kw.arg in {"names", "new_columns", "column_names"}), None)
                schema = next((kw.value for kw in value.keywords if kw.arg in {"schema", "dtype", "dtypes"}), None)
                if names is None and isinstance(schema, ast.Dict) and all(
                    isinstance(literal(key), str) for key in schema.keys
                ):
                    names = [literal(key) for key in schema.keys]
                yield (scope, "read", target.id, dataset, names, *location)
        if name in WRITE:
            if name in {"write_table"}:
                if len(value.args) < 2:
                    continue
                receiver, dataset = value.args[:2]
            else:
                dataset = value.args[0] if value.args else None
            if isinstance(receiver, ast.Name) and isinstance(literal(dataset), str):
                yield (scope, "write", receiver.id, literal(dataset), *location)


def literal(node):
    if node is None:
        return None
    try:
        return ast.literal_eval(node)
    except (TypeError, ValueError):
        return None


def jcl_bindings(text):
    """Resolve literal in-stream PGM and DSN values within a step."""
    program = None
    for line, row in enumerate(text.splitlines(), 1):
        step = re.match(r"//\S*\s+EXEC\s+(.*)", row, re.I)
        if step:
            match = re.match(r"PGM\s*=\s*([\w-]+)\b", step[1], re.I)
            program = match[1].upper() if match else None
        dd = re.match(r"//([\w-]+)\s+DD\s+.*?\bDSN(?:AME)?\s*=\s*'?([\w.$#@-]+)", row, re.I)
        if program and dd:
            yield program, dd[1].upper(), dd[2].upper(), line


def cobol_bindings(text):
    source = "\n".join(row for _, row in source_lines(text)).upper()
    program = re.search(r"\bPROGRAM-ID\s*\.\s*([\w-]+)", source)
    if not program:
        return
    assigns = dict(re.findall(r"\bSELECT\s+(?:OPTIONAL\s+)?([\w-]+)\s+ASSIGN\s+"
                              r"(?:TO\s+)?['\"]?([\w-]+)", source))
    for fd in re.finditer(r"\bFD\s+([\w-]+)(.*?)(?=\b(?:FD|SD|WORKING-STORAGE|"
                          r"LOCAL-STORAGE|LINKAGE|PROCEDURE)\b|\Z)", source, re.S):
        if fd[1] not in assigns:
            continue
        for copy in re.findall(r"\bCOPY\s+['\"]?([\w-]+)(?:\.CPY)?['\"]?\s*\.", fd[2]):
            yield program[1], fd[1], assigns[fd[1]], copy


R_READ = re.compile(r"""^\s*([\w.]+)\s*(?:<-|=)\s*(?:(?:arrow|readr|utils)::)?(?:read_parquet|read_csv|read\.csv)\s*\(\s*(['"])([^'"]+)\2""")
R_TABLE = re.compile(r"""^\s*([\w.]+)\s*(?:<-|=)\s*(?:DBI::)?dbReadTable\s*\(\s*[\w.]+\s*,\s*(['"])([^'"]+)\2""")
R_MODEL = re.compile(r"""\b(?:lm|glm|aov)\s*\(\s*([\w.]+)\s*~\s*([\w.\s+*:^-]+),\s*data\s*=\s*([\w.]+)\s*[,)]""")
R_DPLYR = re.compile(r"""^\s*([\w.]+)\s*(?:<-|=)\s*([\w.]+)\s*(?:\|>|%>%)\s*(?:dplyr::)?(select|rename)\(([^()]*)\)""")
