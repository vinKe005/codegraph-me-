"""Source boundaries for supported C, JavaScript, HTML, CSS and GNU assembly blocks."""

import re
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
                match = re.fullmatch(rb'''id\s*=\s*(?:"([^"]+)"|'([^']+)'|([^\s>]+))''', child.text, re.I)
                if match:
                    return "#" + next(value for value in match.groups() if value).decode()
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


def assembly_bounds(source, first, last, symbol):
    if not re.fullmatch(r"[A-Za-z_.$][\w.$]*", symbol, re.ASCII):
        raise ValueError("Provide an ordinary GNU assembly symbol.")
    lines = source.decode().splitlines(keepends=True)
    if not 1 <= first < last <= len(lines):
        raise ValueError("Invalid GNU assembly line interval.")
    item = "".join(lines[first - 1:last])
    name = re.escape(symbol)
    if (not re.search(rf"(?m)^\s*\.type[ \t]+{name}[ \t]*,[ \t]*@function[ \t]*$", item)
            or not re.search(rf"(?m)^{name}:[ \t]*$", item)
            or not re.fullmatch(rf"[ \t]*\.size[ \t]+{name}[ \t]*,[ \t]*\.[ \t]*-[ \t]*{name}[ \t]*",
                                lines[last - 1].strip())
            or re.search(r"(?m)^\s*\.(section|pushsection|popsection|data|bss|macro|include|if\w*)\b", item)
            or any(label != symbol and not label.startswith(".L")
                   for label in re.findall(r"(?m)^([\w.$]+):", item))):
        raise ValueError("Move a GNU function from its .type (or preceding .globl) through its .size.")
    return len("".join(lines[:first - 1]).encode()), len("".join(lines[:last]).encode())


def check_assembly(data):
    with tempfile.TemporaryDirectory() as directory:
        result = subprocess.run(["as", "--64", "-o", str(Path(directory) / "validation.o"), "-"],
                                input=data, capture_output=True)
    if result.returncode:
        raise ValueError(f"GNU x86-64 assembly check failed:\n{result.stderr.decode(errors='replace')}")


def make_parser(language):
    grammar = import_module(f"tree_sitter_{language}")
    return Parser(Language(grammar.language()))
