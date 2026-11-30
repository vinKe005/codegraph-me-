"""Move a source block using the inclusive line range reported by CodeGraph."""

import argparse
import difflib
import re
import sqlite3
import subprocess
import sys
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from byte_edits import apply_edits, select_edit
from impact import boundary, report
from other_languages import LANGUAGES, assembly_bounds, check_assembly, find_item, make_parser, replacement_spans

ITEMS = {"function_item", "struct_item", "enum_item", "type_item", "const_item",
         "static_item", "trait_item", "union_item"}


def run(root, *command, data=None):
    result = subprocess.run(command, cwd=root, input=data, capture_output=True)
    if result.returncode:
        raise ValueError(f"{' '.join(command)} failed:\n{result.stderr.decode(errors='replace')}")
    return result.stdout


def source_path(root, value):
    path = root / value
    if (Path(value).is_absolute() or path.resolve() != path or not path.is_relative_to(root)
            or path.suffix not in LANGUAGES or not re.fullmatch(r"[A-Za-z0-9_./-]+", value)
            or ".." in Path(value).parts or ".git" in Path(value).parts):
        raise ValueError("Use project-relative supported source paths with no symlinks or parent traversal.")
    if not path.parent.is_dir():
        raise ValueError(f"Directory does not exist: {path.parent}")
    return path


def parse(parser, value, path):
    tree = parser.parse(value)
    if tree.root_node.has_error:
        raise ValueError(f"Syntax check failed for {path}.")
    return tree.root_node


def item_bounds(parser, source, first, last, symbol):
    nodes = parse(parser, source, "source").named_children
    matches = [(index, node) for index, node in enumerate(nodes)
               if node.type in ITEMS and first - 1 <= node.start_point.row
               and node.end_point.row == last - 1]
    if len(matches) != 1 or not 1 <= first <= last:
        raise ValueError("Range must identify one complete top-level Rust item.")
    index, node = matches[0]
    name = node.child_by_field_name("name")
    if name is None or name.text.decode() != symbol:
        raise ValueError(f"The range does not match the named item {symbol!r}. Refresh the index.")
    start = node.start_byte
    for preceding in reversed(nodes[:index]):
        gap = source[preceding.end_byte:start].replace(b"\r\n", b"\n")
        is_doc = preceding.type in {"line_comment", "block_comment"} and preceding.text.startswith(
            (b"///", b"/**"))
        if ((preceding.type != "attribute_item" and not is_doc)
                or gap.strip() or gap.count(b"\n") > 1):
            break
        start = preceding.start_byte
    if first - 1 < source.count(b"\n", 0, start):
        raise ValueError("Range starts before the item and its attached attributes or documentation.")
    line_start = source.rfind(b"\n", 0, start) + 1
    line_end = source.find(b"\n", node.end_byte)
    line_end = len(source) if line_end == -1 else line_end + 1
    if source[line_start:start].strip() or source[node.end_byte:line_end].strip():
        raise ValueError("The item requires its own lines.")
    return node, line_start, line_end


def statements(parser, additions, newline, allowed):
    combined = newline.join(item.encode() for item in additions)
    if not combined:
        return b""
    if not allowed:
        raise ValueError("This language does not support adding import declarations.")
    nodes = parse(parser, combined + newline, "added declarations").named_children
    if not nodes or any(node.type not in allowed for node in nodes):
        raise ValueError("Supply explicit use declarations or an external module declaration.")
    if any(node.type == "mod_item" and node.child_by_field_name("body") for node in nodes):
        raise ValueError("Only external module declarations can be added.")
    return combined + newline


def changes(root, args):
    origin = source_path(root, args.source)
    dest_path = source_path(root, args.destination)
    language = LANGUAGES[origin.suffix]
    if LANGUAGES[dest_path.suffix] != language:
        raise ValueError("Source and destination must use the same language.")
    in_place = origin == dest_path
    if in_place and (not args.replace or args.source_add or args.dest_use or args.visibility):
        raise ValueError("For an in-place edit, supply only exact replacements.")
    source = origin.read_bytes()
    dest = dest_path.read_bytes() if dest_path.exists() else None
    parser = None if language == "assembly" else make_parser(language)
    if language == "rust":
        node, begin, end = item_bounds(parser, source, args.first, args.last, args.symbol)
    elif language == "assembly":
        begin, end = assembly_bounds(source, args.first, args.last, args.symbol)
    else:
        tree = parse(parser, source, args.source)
        begin, end = find_item(tree, source, language, args.first, args.last, args.symbol)
    item = source[begin:end]
    newline = b"\r\n" if b"\r\n" in source else b"\n"
    if args.visibility is not None:
        if language != "rust":
            raise ValueError("--visibility currently applies to Rust.")
        existing = next((child for child in node.children if child.type == "visibility_modifier"), None)
        left = existing.start_byte if existing else node.start_byte
        right = existing.end_byte if existing else left
        while right < node.end_byte and source[right:right + 1] in (b" ", b"\t"):
            right += 1
        visibility = {"private": b"", "parent": b"pub(super) ", "crate": b"pub(crate) ",
                      "public": b"pub "}[args.visibility]
        item = source[begin:left] + visibility + source[right:end]
    if args.replace:
        spans = list(replacement_spans(parser, item))
        edits = [select_edit(item, spans, before.encode(), after.encode()) for before, after in args.replace]
        item = apply_edits(item, edits)
    if in_place:
        updated = source[:begin] + item + source[end:]
        if updated == source:
            raise ValueError("No changes to apply.")
        if parser is None:
            check_assembly(updated)
        else:
            parse(parser, updated, args.source)
        return [(args.source, source, updated)]
    allowed = {
        "rust": ({"use_declaration", "mod_item"}, {"use_declaration"}),
        "c": ({"preproc_include", "declaration"}, {"preproc_include"}),
        "javascript": ({"import_statement", "export_statement"}, {"import_statement"}),
    }.get(language, (set(), set()))
    src_extra = statements(parser, args.source_add, newline, allowed[0])
    dst_extra = statements(parser, args.dest_use, newline, allowed[1])
    if language == "assembly":
        dst_extra = b".text" + newline
    prior = dest or b""
    separator = newline if prior.endswith(b"\n") else newline * 2 if prior else b""
    src_after = source[:begin] + src_extra + source[end:]
    dst_after = prior + separator + dst_extra + item
    if parser is None:
        check_assembly(src_after)
        check_assembly(dst_after)
    else:
        parse(parser, src_after, args.source)
        parse(parser, dst_after, args.destination)
    return [(args.source, source, src_after), (args.destination, dest, dst_after)]


def patch_bytes(files):
    patch = []
    for path, before, after in files:
        if before is None:
            patch.extend([f"diff --git a/{path} b/{path}\n", "new file mode 100644\n"])
        lines = difflib.unified_diff(
            (before or b"").decode().splitlines(keepends=True), after.decode().splitlines(keepends=True),
            "/dev/null" if before is None else f"a/{path}", f"b/{path}",
        )
        for line in lines:
            patch.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    return "".join(patch).encode()


def inventory(root, cargo_args):
    output = run(root, "cargo", "test", *cargo_args, "--", "--list")
    return sorted(line for line in output.splitlines() if line.endswith((b": test", b": benchmark")))


def graph_boundary(root, command, path, symbol, first=None, last=None):
    from cobol_lineage.structural import read_index

    run(root, command, "sync", str(root))
    return boundary(read_index(root), path, symbol, first, last)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source")
    parser.add_argument("first", type=int)
    parser.add_argument("last", type=int)
    parser.add_argument("symbol")
    parser.add_argument("destination")
    parser.add_argument("--source-add", action="append", default=[], help="Explicit external mod or use declaration")
    parser.add_argument("--dest-use", action="append", default=[], help="Explicit use declaration at destination")
    parser.add_argument("--replace", nargs=2, action="append", default=[], metavar=("OLD", "NEW"),
                        help="Replace one exact occurrence within the moved block")
    parser.add_argument("--visibility", choices=("private", "parent", "crate", "public"))
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--risk-report", action="store_true", help="Show CodeGraph integration edges")
    parser.add_argument("--codegraph", default="codegraph", help="CodeGraph executable for --risk-report")
    parser.add_argument("--verify-tests", action="store_true")
    parser.add_argument("--cargo-arg", action="append", default=[], help="Cargo test option, e.g. --cargo-arg=--workspace")
    args = parser.parse_args()
    if args.verify_tests and not args.apply:
        parser.error("--verify-tests requires --apply")
    try:
        root = Path(run(Path.cwd(), "git", "rev-parse", "--show-toplevel").decode().strip())
        files = changes(root, args)
        patch = patch_bytes(files)
        before_edges = None
        language = LANGUAGES[Path(args.source).suffix]
        if args.risk_report and language in {"html", "css", "assembly"}:
            print(f"CodeGraph integration edges unavailable for {language} in this version.")
        elif args.risk_report:
            before_edges = graph_boundary(root, args.codegraph, args.source, args.symbol, args.first, args.last)
            print(report(before_edges, "Indexed connections before move"))
        if args.apply:
            baseline = inventory(root, args.cargo_arg) if args.verify_tests else None
            for name, before, _ in files:
                path = root / name
                current = path.read_bytes() if path.exists() else None
                if current != before:
                    raise ValueError(f"{name} changed while preparing the move.")
            run(root, "git", "apply", "--whitespace=nowarn", "-", data=patch)
            try:
                if baseline is not None and inventory(root, args.cargo_arg) != baseline:
                    raise ValueError("Cargo test inventory changed.")
                if before_edges is not None:
                    after_edges = graph_boundary(root, args.codegraph, args.destination, args.symbol)
                    print(report(before_edges - after_edges, "Indexed connections removed"))
                    print(report(after_edges - before_edges, "Indexed connections added"))
            except (ValueError, OSError, sqlite3.Error) as failure:
                try:
                    run(root, "git", "apply", "--reverse", "--whitespace=nowarn", "-", data=patch)
                except (ValueError, OSError) as rollback:
                    raise ValueError(f"{failure}\nRollback failed: {rollback}") from rollback
                if before_edges is not None:
                    try:
                        run(root, args.codegraph, "sync", str(root))
                    except (ValueError, OSError) as sync_error:
                        raise ValueError(f"{failure}\nMove reverted. Index refresh failed: {sync_error}") from sync_error
                raise ValueError(f"{failure}\nMove reverted.") from failure
        action = "Edited" if args.source == args.destination else "Moved"
        print(f"{action if args.apply else 'Preview'} {args.symbol}: "
              f"{args.source}:{args.first}-{args.last} -> {args.destination}")
        if args.verify_tests:
            print(f"Cargo inventory unchanged ({len(baseline)} tests and benchmarks).")
    except (ValueError, OSError, sqlite3.Error) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
