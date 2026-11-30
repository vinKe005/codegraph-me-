"""Locate Python and R syntax spans in the original UTF-8 buffer."""

import os
import subprocess

import libcst as cst
from libcst.metadata import ByteSpanPositionProvider, MetadataWrapper, PositionProvider

R_SPANS = """
lines <- readLines(file("stdin"), warn=FALSE, encoding="UTF-8")
tree <- parse(text=lines, keep.source=TRUE, encoding="UTF-8")
data <- utils::getParseData(tree)
if (!is.null(data)) {
    spans <- data[data$token != "COMMENT", c("line1", "col1", "line2", "col2")]
    write.table(spans, sep="\t", row.names=FALSE, col.names=FALSE)
}
"""


def python_spans(source):
    # LibCST byte metadata is relative to the source after any UTF-8 BOM.
    if source.startswith(b"\xef\xbb\xbf"):
        raise ValueError("Python byte anchors require UTF-8 without a BOM.")
    source.decode("utf-8")
    try:
        module = MetadataWrapper(cst.parse_module(source))
    except cst.ParserSyntaxError as error:
        raise ValueError(str(error)) from error
    positions = module.resolve(PositionProvider)
    for node, span in module.resolve(ByteSpanPositionProvider).items():
        if isinstance(node, (cst.BaseExpression, cst.BaseStatement, cst.BaseSmallStatement)):
            position = positions[node]
            yield position.start.line, position.end.line, span.start, span.start + span.length


def r_spans(source, root):
    result = subprocess.run([os.environ.get("HYBRID_RSCRIPT", "Rscript"), "--vanilla", "-e", R_SPANS], cwd=root, input=source,
                            check=True, capture_output=True)
    columns = []
    offset = 0
    for raw in source.splitlines(keepends=True):
        line = raw.decode("utf-8")
        positions = {0: offset}
        column = 0
        for char in line.rstrip("\r\n"):
            offset += len(char.encode())
            column += 8 - column % 8 if char == "\t" else 1
            positions[column] = offset
        offset += len(line) - len(line.rstrip("\r\n"))
        columns.append(positions)
    for row in result.stdout.splitlines():
        first, start, last, end = map(int, row.split())
        left, right = columns[first - 1].get(start - 1), columns[last - 1].get(end)
        if left is not None and right is not None:
            yield first, last, left, right
