# CodeGraph Hybrid

This opt-in extension joins the local CodeGraph symbol index with COBOL record layouts, Python ETL columns, and R model inputs. The standard CodeGraph installation can keep its existing index and auto-sync. The extension reads the SQLite index in a read transaction and writes its own artifacts beneath the indexed project's `.codegraph/hybrid/`.

## Run locally

Prerequisites are CodeGraph, Git, Python 3.10 or later, and (for analytics) R with `igraph`, `jsonlite`, and `ggplot2`. Install or provision those dependencies before running offline. From this extension's directory:

```sh
python -m venv .venv
.venv/bin/python -m pip install -r requirements.txt

export DO_NOT_TRACK=1 CODEGRAPH_TELEMETRY=0
PROJECT=/absolute/path/to/project
codegraph init --yes "$PROJECT"  # first index only
.venv/bin/python -m cobol_lineage.build "$PROJECT" --analytics
```

Use `--watch` to refresh the lineage after saves, additions, and deletions of relevant files. Add `--analytics` to also refresh the risk artifacts on saves. With Git hooks, call `/absolute/path/to/graph_analytics/post-git-refresh` from your existing `post-commit` and `post-merge` hooks. Set `HYBRID_PYTHON` and `CODEGRAPH_BIN` in the hook if the configured executables are outside `PATH`. The hook syncs the upstream index before recomputing metrics. Watcher refreshes and hook refreshes serialize through a local SQLite lock.

The extension uses subprocesses and stdio locally. It never executes or imports the COBOL, Python, or R programs it analyzes. The downstream MCP client controls what it sends to its own model provider. Use a local model/client when source and derived metadata must stay entirely on the machine.

## Describe data boundaries

Place `codegraph-hybrid.json` at the analyzed repository root. For example:

```json
{
  "aliases": {
    "ACCT.SALES.DAILY": "sales.txt"
  },
  "contracts": [
    {
      "copybook": "copybooks/sales.cpy",
      "dataset": "sales.txt",
      "columns": {
        "SALES.AMOUNT": "amount",
        "SALES.REGION": "region"
      }
    }
  ],
  "critical_fields": ["copybooks/sales.cpy:SALES.AMOUNT"],
  "test_patterns": ["test_*.py", "*_test.py", "test-*.R", "tests/*.R"]
}
```

Dataset labels match literally unless mapped with an alias. For table names shared by several databases, use distinct aliases or source literals. A contract can replace automatic binding for the same copybook and dataset. Omit `columns` to use the COBOL field names as serialized column names. Each critical field must have a unique declaration and a downstream R model variable. Failed validation preserves the previous lineage snapshot.

The first implementation recognizes these static source patterns:

- COBOL copybooks with levels 01–49, common unedited DISPLAY, COMP-3 and binary pictures, fixed OCCURS, groups, and sibling REDEFINES. Offsets are zero-based and use 2/4/8-byte binary storage. Variable-sized, aligned and edited layouts require further dialect support. Repeated fields and FILLER are excluded from automatic dataset mapping.
- JCL with literal `EXEC PGM=` and `DD DSN=`, joined through COBOL `SELECT … ASSIGN`, `FD`, and `COPY`. Map dataset names to cache, CSV, Parquet or table names with aliases where appropriate. Cataloged procedures, symbol expansion and inline FD records require explicit contracts or additional analysis.
- Python top-level literal reader/writer calls for pandas, Polars, and PyArrow, common schema dictionaries, dataframe column assignments, and simple Polars `with_columns` expressions. Versioned dataframe columns record transforms and casts. R extraction recognizes literal arrow/CSV reads, `DBI::dbReadTable`, simple dplyr pipelines (`select` and `rename`), and single-line `lm`, `glm`, and `aov` formulas with explicit `data`.
- Field churn counts commits touching declaration lines of the same field name within a copybook. File churn uses up to 250 first-parent commits available locally. Co-change reports candidates with at least two co-occurrences and Jaccard affinity of at least 0.5, discounting bulk commits and direct static links. Shallow clones limit history.

The scanner uses tracked and unignored source files under the Git root. This is static inference. Dynamic file or SQL expressions, complex projections, runtime branches, and dataframe schemas that depend on live data are outside the covered patterns. Inspect `diagnostics` in the lineage artifact for rejected layouts and unresolved bindings.

## Connect an MCP client

Configure a stdio MCP server using the virtual environment's Python executable. Example for Codex:

```toml
[mcp_servers.codegraph]
command = "/absolute/path/to/extensions/hybrid/.venv/bin/python"
args = ["-m", "mcp_proxy.server", "/absolute/path/to/project"]
cwd = "/absolute/path/to/extensions/hybrid"
```

Use the same command, arguments, and working directory in other stdio MCP clients. Pass `--codegraph /absolute/path/to/codegraph` if the client cannot find the CLI on its PATH.

The proxy exposes the upstream CodeGraph tools and four additional tools:

- `trace_data_field(campo)` follows data flow from a COBOL field, returning byte layout, boundary evidence and precision alerts. Accepts a field name, qualified name, or `copybook:qualified-name`.
- `safe_blast_radius(simbolo)` combines upstream structural dependencies with downstream lineage, uses signatures as short context, and prioritizes alerts and branch changes relative to its merge base with main or master, plus local edits and untracked files. Set `diff_base` in the config for another base. It follows one, two or three hops for low, medium and critical risk respectively. A missing or mismatched risk snapshot uses three hops and is reported.
- `suggest_test_scope(diff)` takes a unified Git diff and uses a greedy coverage heuristic to suggest linked tests and R scripts. It reports changed paths without linked validation.

- `token_usage()` displays whether the last MCP tool response was high (`ALTO`) or normal (`NORMAL`), how much of its budget it used, and cumulative output since the proxy started. Responses at or above 80% of their budget and all truncated responses count as high. Change the threshold with `--high-usage PERCENT`. The meter covers native and hybrid responses and excludes its own readings.

`--budget` caps visible tool text, defaulting to 8192. The default unit is UTF-8 bytes, a conservative upper bound for byte-based tokenizers. For a tokenizer-specific cap, provision the Python `tokenizers` package and pass `--tokenizer /absolute/path/to/tokenizer.json`. The tokenizer loads directly from disk. The cap excludes MCP framing and accumulated session context. Enable `--metrics` to log response sizes before and after pruning, including the percentage used and the high or normal classification. Counts are in bytes unless a tokenizer is configured. The meter covers tool output only. Prompts, model completions, and provider billing are outside its scope.

## Local artifacts and validation

- `lineage_graph.json` contains field, column and model edges with evidence.
- `node_risk.parquet` contains weighted betweenness, PageRank, cross-stack fan-in/fan-out, churn and co-change metrics. Its generation ID ties it to a lineage snapshot.
- `cochange.json` and `hotspots.png` support human review.
- `budget_metrics.jsonl` records response sizes and classifications for native and hybrid calls when metrics are enabled.

From this directory run `.venv/bin/python -m unittest discover -s tests -v`. Set `HYBRID_CODEGRAPH_BIN` to a built CLI to include the native MCP integration test, and put `Rscript` on PATH or set `HYBRID_RSCRIPT` to include the analytics test.

## Preview and apply graph mutations

Add `--enable-mutations` to the proxy arguments for a writable local project. This starts
the proxy's native CodeGraph server with `--no-watch`. Use explicit sync and keep separate
background writers for that checkout idle during mutations.

1. Call `graph_mutation_targets(symbol)` to get exact IDs and source locations.
2. Call a mutation tool to prepare a transaction. The response includes the transaction ID,
   a unified diff and the highest available R score in the current three-hop impact neighborhood.
   Preview uses the current indexed graph. It requires a response budget large enough for the full diff.
3. Review the diff and call `graph_commit_transaction(tx_id, approved=True)`. All mutations require
   explicit approval, including scores above 0.75. The tool checks source snapshots before writing,
   runs CodeGraph sync and rebuilds lineage. Existing risk artifacts trigger an analytics rebuild.
4. Use `graph_rollback(tx_id)` to restore the previous files and refresh the graph. Rollback refuses
   to overwrite subsequent edits.

| Tool | Supported edits |
| --- | --- |
| `graph_rename_symbol(node_id, new_name, anchors, propagate=True)` | Rename a COPYBOOK data name, sibling REDEFINES, and matching downstream Python and R syntax nodes, or request a semantic Rust rename. Matching contract columns and critical-field paths follow the rename. Set `propagate=False` for explicit anchors only. |
| `graph_alter_field_type(field_id, new_pic, anchors)` | Replace a single-line COBOL PIC and recalculate layout. Supply consumer type changes or casts through `anchors`. |
| `graph_add_field(parent_record_id, name, picture)` | Insert an elementary field as the first child of a COPYBOOK group. |
| `graph_patch_node_logic(node_id, anchors)` | Apply exact source replacements within a Python node. |
| `graph_extract_node(node_id, line, new_func_name)` | Extract one simple Python return expression into a local helper. |
| `graph_disconnect_edge(source_id, target_id, fallback_value)` | Replace one indexed direct, single-line Python call with a supplied expression. |
| `graph_preview_mutation(operation, node_id, value, anchors, position)` | Generic entry point for `rename`, `alter_type`, `add_field` and `patch_logic`. |

An anchor has `node_id`, `line`, `expected` and `replacement`. A single preview can include
Python and R anchors on downstream lineage nodes. Each anchor must match a unique complete
syntax node starting on the given line and ending within the indexed span. Supply the complete
quoted literal to change a string. Python uses LibCST byte spans on UTF-8 source. R uses local
`Rscript` parse data and converts source columns to UTF-8 byte offsets. The patch checks the
original bytes and keeps surrounding formatting intact. Both languages also receive a syntax
check after editing.

The COBOL writer finds clause operands as tokens and preserves columns 1–7 and the
identification area from column 73. An edit that requires crossing column 72 is rejected.
Continuation generation requires dialect-specific validation.

The journal in `.codegraph/hybrid/mutations.db` contains before/after source snapshots and stays
on disk for rollback. Transactions coordinate through a local SQLite lock and use per-file atomic
replacement. After an interruption during application, use rollback with the original transaction
ID. External editors and independent watchers do not participate in this lock.

Rename propagation follows existing lineage and edits matching syntax nodes in indexed statements. Explicit anchors can override automatic edits. Set `HYBRID_RSCRIPT` when the R executable used by mutation parsing and validation is outside PATH. General semantic refactoring, COBOL procedure
rewrites, automatic cast/filler insertion, and GnuCOBOL/Ruff/mypy/lintr quality gates are beyond
the current implementation. Run the affected project tests before merging. The token meter
covers mutation tool responses. `--metrics` also records serialized tool argument sizes for comparison runs. The proposed
70–85% end-to-end reduction remains unmeasured.

## Move an item between Rust modules

Install the optional dependencies with `python -m pip install -r rust_refactor/requirements.txt`.
Run the script from the repository being refactored. Take the symbol name and inclusive line
interval from CodeGraph. The preview prints the source and destination without loading the
item body into the agent context. For example, to move `evaluate` from `src/lib.rs` into
a new child module:

```sh
python /path/to/hybrid/rust_refactor/move_item.py src/lib.rs 120 319 evaluate src/evaluation.rs \
  --source-add 'mod evaluation;' \
  --source-add 'use evaluation::evaluate;' \
  --dest-use 'use crate::Input;' \
  --visibility parent
```

Add `--apply` to perform the move. Attached doc comments and attributes travel with the
item. Supply imports, external module declarations and visibility explicitly for the actual
module layout. Use a `pub use` declaration when the old public path must remain available.
The script checks Rust syntax before and after planning and applies one patch to both paths.

Add `--verify-tests --cargo-arg=--workspace` to compare the Cargo test inventory before and
after applying and reverse the patch if the inventory changes or listing fails. This compiles
the selected tests and compares names and counts. Run the project gate to verify execution.
Inspect the move with `git diff -M --color=always --color-moved`. For a newly created destination,
use `git add -N -- src/evaluation.rs` before inspecting it in the working-tree diff.

For a Rust rename, use `graph_mutation_targets` to find the declaration and pass its ID to
`graph_rename_symbol`. The MCP starts a local rust-analyzer, waits for workspace indexing, and
requests LSP `textDocument/rename`. Install Cargo and rust-analyzer, or set
`HYBRID_RUST_ANALYZER` to the analyzer executable. The returned edits to existing workspace
Rust files are staged for the standard preview, commit, and rollback workflow. Rust renames
are semantic across the Cargo workspace and use no manual anchors. The `propagate` option
controls COBOL lineage renames. LSP file operations, such as renaming a module file, are
rejected. The move command leaves name resolution to the Rust compiler and your project gate.

Add `--risk-report` in an initialized CodeGraph project to refresh the index and show
incoming and outgoing structural dependencies of the selected Rust item, including
other items in the same file. The report gives edge and neighboring-file counts and
lists up to 12 relationships per section. With `--apply`, the script refreshes the
index again and reports relationships lost or gained at the destination. Use
`--codegraph /path/to/codegraph` if the executable is outside your PATH.

Treat removed relationships as review targets. A re-export can legitimately change
the shape of the graph, and a zero-edge report means the index found no connections.
Pair the report with `--verify-tests` and the project gate when evaluating integration.
If the post-move graph refresh or symbol lookup fails, the script reverses the patch
and attempts to refresh the restored source.

## Move or edit C, JavaScript, HTML, CSS and assembly blocks

Install the same optional dependencies from `rust_refactor/requirements.txt`. The existing
`move_item.py SOURCE FIRST LAST SYMBOL DESTINATION` command accepts inclusive line ranges
and previews by default. Add `--apply` to write the patch. Use the same path for source and
destination with `--replace OLD NEW` to edit the block in place. A replacement must match exactly
one complete syntax node within the selected block. Assembly requires a complete token.
Replacements also work when moving to a different file.

| Language | Block and symbol |
| --- | --- |
| C | Top-level function definition in `.c` or `.h`. Use its function name. |
| JavaScript | Top-level named function or class, including exported declarations, in `.js`, `.mjs` or `.cjs`. |
| HTML | Complete element in `.html` or `.htm` on its own lines. Use its tag name or `#id` when it has an ID. The destination append point is intended for HTML fragments. |
| CSS | Top-level style rule in `.css`. Use the full selector, quoted when needed. |
| Assembly | GNU x86-64 function in `.s` or `.asm` with `.type`, its label and `.size`. Include associated `.globl` in the range when applicable. GNU `as` is required. |

C and JavaScript accept explicit source declarations and destination includes or imports.
The `--dest-use` option takes the complete declaration. Rust, C, JavaScript, HTML and CSS
use Tree-sitter syntax checks. Assembly is assembled to a temporary object. Run the project's
build and tests to check linking, module loading, and browser behavior.

`--risk-report` supports Rust, C and JavaScript items that CodeGraph indexes. For HTML,
CSS and standalone assembly the command reports that graph coverage is unavailable.
