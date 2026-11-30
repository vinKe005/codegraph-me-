"""Read fixed- or free-format copybook declarations without decoding data files."""

import re
from dataclasses import dataclass, field

ENTRY = re.compile(r"^\s*(0[1-9]|[1-4][0-9])\s+([\w-]+)\b(.*)", re.I)
OTHER_LEVEL = re.compile(r"^\s*(66|77|88)\s")
PICTURE = re.compile(r"\bPIC(?:TURE)?\s+(?:IS\s+)?([AX9SV()0-9]+)(?=\s|\.|$)")
USAGE = re.compile(r"(?<![\w-])(COMP-3|PACKED-DECIMAL|COMP-4|COMP-5|BINARY|COMP|DISPLAY)(?![\w-])")


@dataclass
class Item:
    level: int
    name: str
    clause: str
    line: int
    children: list = field(default_factory=list)


def source_areas(text):
    fixed = None
    for number, line in enumerate(text.splitlines(), 1):
        directive = re.search(r">>\s*SOURCE\s+(?:FORMAT\s+)?(?:IS\s+)?(FREE|FIXED)", line, re.I)
        if directive:
            fixed = directive[1].upper() == "FIXED"
            continue
        conventional = len(line) >= 7 and (
            line[:7] == "       " or (line[:6].isdigit() and line[6] in " */-")
        )
        use_fixed = fixed if fixed is not None else conventional
        if use_fixed and (len(line) < 7 or line[6] in "*/"):
            continue
        if not use_fixed and re.match(r"^ {6}[*\/]", line):
            continue
        start = 7 if use_fixed else 0
        area = line[start:72] if use_fixed else line
        yield number, area, start


def source_lines(text):
    for number, area, _ in source_areas(text):
        yield number, area.split("*>", 1)[0]


def layout(text):
    roots, stack = [], []
    current = None
    for number, line in source_lines(text):
        match = ENTRY.match(line)
        if match:
            level = int(match[1])
            while stack and stack[-1].level >= level:
                stack.pop()
            siblings = stack[-1].children if stack else roots
            current = Item(level, match[2].upper(), match[3].upper(), number)
            siblings.append(current)
            stack.append(current)
        elif OTHER_LEVEL.match(line):
            current = None
        elif current and not current.clause.rstrip().endswith("."):
            current.clause += " " + line.strip().upper()

    rows = []

    def place(items, prefix, base, inherited_usage="DISPLAY", parent_repeats=False, starts=None):
        end = base
        starts = {} if starts is None else starts
        for item in items:
            clause = item.clause
            name = f"{prefix}.{item.name}" if prefix else item.name
            alias = re.search(r"\bREDEFINES\s+([\w-]+)", clause)
            if alias and alias[1] not in starts:
                raise ValueError(f"line {item.line}: unresolved REDEFINES {alias[1]}")
            offset = starts[alias[1]] if alias else end
            starts[item.name] = offset
            occurs = re.search(r"\bOCCURS\s+(\d+)", clause)
            count = int(occurs[1]) if occurs else 1
            if re.search(r"\b(SYNC(?:HRONIZED)?|DEPENDING\s+ON|COPY)\b", clause):
                raise ValueError(f"line {item.line}: unsupported variable, aligned, or nested layout")
            usage_match = USAGE.search(clause)
            usage = usage_match[1] if usage_match else inherited_usage
            if re.search(r"\bUSAGE\b", clause) and not usage_match:
                raise ValueError(f"line {item.line}: unsupported USAGE")
            pic = PICTURE.search(clause)
            scale = 0
            if item.children:
                size = place(item.children, name, offset, usage, parent_repeats or count > 1) - offset
            elif pic:
                def repeat(match):
                    count = int(match[2])
                    if not 1 <= count <= 32768:
                        raise ValueError(f"line {item.line}: unsupported PICTURE repetition")
                    return match[1] * count

                expanded = re.sub(r"([AX9])\((\d+)\)", repeat, pic[1])
                if not re.fullmatch(r"(?:S?9+(?:V9+)?|S?V9+|[AX9]+)", expanded):
                    raise ValueError(f"line {item.line}: unsupported PICTURE")
                scale = len(expanded.partition("V")[2])
                width = len(expanded.replace("S", "").replace("V", ""))
                if usage in {"COMP-3", "PACKED-DECIMAL"}:
                    size = (width + 2) // 2
                elif usage in {"BINARY", "COMP", "COMP-4", "COMP-5"}:
                    if width > 18:
                        raise ValueError(f"line {item.line}: unsupported binary precision")
                    size = 2 if width <= 4 else 4 if width <= 9 else 8
                else:
                    size = width + int(bool(re.search(r"\bSEPARATE\b", clause)))
            else:
                raise ValueError(f"line {item.line}: missing or unsupported PICTURE for {name}")
            rows.append(dict(name=item.name, qualified_name=name, line=item.line, level=item.level,
                             offset=offset, size=size * count, element_size=size, occurs=count,
                             repeated=parent_repeats or count > 1, usage=usage, scale=scale,
                             picture=pic[1] if pic else None, redefines=alias[1] if alias else None))
            end = max(end, offset + size * count)
        return end

    # Each level-01 record describes its own layout.
    records = {}
    for record in roots:
        place([record], "", 0, starts=records)
    return sorted(rows, key=lambda row: row["line"])
