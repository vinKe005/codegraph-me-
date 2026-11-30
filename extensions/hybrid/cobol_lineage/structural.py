"""Export a consistent read transaction from the upstream CodeGraph index."""

import sqlite3
from contextlib import closing


def read_index(root):
    path = root / ".codegraph" / "codegraph.db"
    if not path.is_file():
        raise ValueError("CodeGraph index missing. Run codegraph init -i in the project.")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        nodes = [
            dict(row) for row in db.execute("""
                SELECT id, name, qualified_name, file_path AS path, language, kind,
                       start_line AS line, end_line, signature,
                       CASE WHEN language = 'rust' THEN (
                           SELECT content_hash FROM files WHERE path = nodes.file_path
                       ) END AS source_hash
                  FROM nodes ORDER BY id
            """)
        ]
        edges = [
            dict(row) for row in db.execute("""
                SELECT source, target, kind, line, provenance FROM edges
                ORDER BY source, target, kind, line, id
            """)
        ]
    return {"nodes": nodes, "edges": edges}
