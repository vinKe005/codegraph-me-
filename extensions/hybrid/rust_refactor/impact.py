"""Summarize structural edges crossing the boundary of a moved item."""

from collections import Counter

DEPENDENCIES = {"calls", "references", "imports", "type_of", "implements",
                "extends", "instantiates", "overrides", "decorates"}


def boundary(index, path, symbol, first=None, last=None):
    nodes = {node["id"]: node for node in index["nodes"]}
    items = [node for node in nodes.values()
             if node["path"] == path and node["name"] == symbol and node["language"] == "rust"
             and (first is None or first <= node["line"] <= node["end_line"] <= last)]
    if len(items) != 1:
        raise ValueError(f"Expected one indexed Rust item {symbol!r} in {path}, found {len(items)}.")
    item = items[0]
    inside = {node["id"] for node in nodes.values()
              if node["path"] == path and item["line"] <= node["line"] <= node["end_line"] <= item["end_line"]}
    result = Counter()
    for edge in index["edges"]:
        source, target = edge["source"], edge["target"]
        if edge["kind"] not in DEPENDENCIES or (source in inside) == (target in inside):
            continue
        direction, outside = ("outgoing", target) if source in inside else ("incoming", source)
        neighbor = nodes.get(outside)
        if neighbor is not None:
            result[(direction, edge["kind"], neighbor["path"], neighbor["qualified_name"])] += 1
    return result


def report(edges, label):
    lines = [f"{label}: {sum(edges.values())} graph edges, "
             f"{len({key[2] for key in edges})} neighboring files."]
    for (direction, kind, path, symbol), count in sorted(edges.items())[:12]:
        lines.append(f"  {direction} {kind}: {path} :: {symbol} ({count})")
    if len(edges) > 12:
        lines.append(f"  {len(edges) - 12} additional relationships.")
    return "\n".join(lines)
