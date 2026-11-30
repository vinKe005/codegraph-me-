"""Source boundaries for supported C, JavaScript, HTML, CSS and GNU assembly blocks."""

import subprocess
import tempfile
from importlib import import_module
from pathlib import Path

from tree_sitter import Language, Parser

LANGUAGES = {".rs": "rust", ".c": "c", ".h": "c", ".js": "javascript", ".mjs": "javascript",
             ".cjs": "javascript", ".html": "html", ".htm": "html", ".css": "css",
             ".s": "assembly", ".asm": "assembly"}


def item_name(node, language):
    if language == "c" and node.type == "function_definition":
        name = node.child_by_field_name("declarator")
        while name and name.type != "identifier":
            name = name.child_by_field_name("declarator")
        return name.text.decode() if name else None
    if language == "javascript":
        if node.type == "export_statement":
            node = node.child_by_field_name("declaration")
        if node and node.type in {"function_declaration", "generator_function_declaration", "class_declaration"}:
            name = node.child_by_field_name("name")
            return name.text.decode() if name else None
    if language == "css" and node.type == "rule_set":
        return node.named_children[0].text.decode().strip()
    if language == "html" and node.type in {"element", "script_element", "style_element"}:
        start = node.named_children[0]
        tag = next((child for child in start.named_children if child.type == "tag_name"), None)
        for child in start.named_children:
            if child.type == "attribute":
                parts = child.named_children
                if len(parts) == 2 and parts[0].text.lower() == b"id":
                    value = parts[1]
                    if value.type == "quoted_attribute_value" and value.named_children:
                        value = value.named_children[0]
                    return "#" + value.text.decode()
        if tag and tag.text.lower() not in {b"html", b"head", b"body"}:
            return tag.text.decode()
    return None


def find_item(tree, source, language, first, last, symbol):
    pending = list(tree.named_children)
    while pending:
        node = pending.pop()
        if language == "html" and node.type == "element":
            pending.extend(node.named_children)
        if (node.start_point.row, node.end_point.row) != (first - 1, last - 1):
            continue
        if item_name(node, language) != symbol:
            continue
        begin = source.rfind(b"\n", 0, node.start_byte) + 1
        end = source.find(b"\n", node.end_byte)
        end = len(source) if end == -1 else end + 1
        if not (source[begin:node.start_byte].strip() or source[node.end_byte:end].strip()):
            return begin, end
    raise ValueError(f"Range must identify one supported {language} block named {symbol!r} on its own lines.")


def assembly_tokens(line):
    index = 0
    while index < len(line):
        if line[index:index + 1].isspace():
            index += 1
            continue
        if line[index:index + 1] == b"#":
            break
        start = index
        token = line[index:index + 1]
        if token in {b";", b"/"}:
            raise ValueError("Compound or C-style assembly comments are unsupported here.")
        index += 1
        if token == b'"':
            while index < len(line):
                current = line[index:index + 1]
                index += 1
                if current == b'"':
                    break
                if current == b"\\":
                    index += 1
        elif token not in {b",", b":", b"-", b"(", b")"}:
            while index < len(line) and line[index] not in b" \t\r\n,#:-();/":
                index += 1
        yield line[start:index], start, index


def assembly_bounds(source, first, last, symbol):
    name = symbol.encode()
    lines = source.splitlines(keepends=True)
    if not 1 <= first < last <= len(lines):
        raise ValueError("Invalid GNU assembly line interval.")
    statements = [[token for token, _, _ in assembly_tokens(line)] for line in lines[first - 1:last]]
    statements = [row for row in statements if row]
    type_row = [b".type", name, b",", b"@function"]
    size_row = [b".size", name, b",", b".", b"-", name]
    allowed_directives = {b".type", b".size", b".globl", b".global", b".cfi_startproc",
                          b".cfi_endproc", b".p2align", b".align"}
    if (not statements or type_row not in statements or [name, b":"] not in statements
            or statements[-1] != size_row
            or any(row[0].startswith(b".") and row[0] not in allowed_directives
                   and not (row[0].startswith(b".L") and row[1:2] == [b":"]) for row in statements)
            or any(row[1:2] == [b":"] and row[0] != name and not row[0].startswith(b".L")
                   for row in statements)):
        raise ValueError("Move a GNU function from its .type (or preceding .globl) through its .size.")
    return sum(map(len, lines[:first - 1])), sum(map(len, lines[:last]))


def replacement_spans(parser, item):
    if parser is None:
        offset = 0
        for line in item.splitlines(keepends=True):
            for _, start, end in assembly_tokens(line):
                yield offset + start, offset + end
            offset += len(line)
        return
    pending = list(parser.parse(item).root_node.named_children)
    while pending:
        node = pending.pop()
        if "comment" in node.type:
            continue
        yield node.start_byte, node.end_byte
        if not any(part in node.type for part in ("string", "attribute_value", "template")):
            pending.extend(node.named_children)


def check_assembly(data):
    with tempfile.TemporaryDirectory() as directory:
        result = subprocess.run(["as", "--64", "-o", str(Path(directory) / "validation.o"), "-"],
                                input=data, capture_output=True)
    if result.returncode:
        raise ValueError(f"GNU x86-64 assembly check failed:\n{result.stderr.decode(errors='replace')}")


def make_parser(language):
    grammar = import_module(f"tree_sitter_{language}")
    return Parser(Language(grammar.language()))
