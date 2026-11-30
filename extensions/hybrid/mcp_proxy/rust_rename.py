"""Request a semantic Rust rename and convert its LSP edits to verified byte spans."""

import hashlib
import json
import os
import subprocess
import time
from collections import defaultdict
from pathlib import Path
from queue import Empty, Queue
from threading import Thread
from urllib.parse import urlsplit
from urllib.request import url2pathname

from byte_edits import Edit, apply_edits

ENCODINGS = {"utf-8": ("utf-8", 1), "utf-16": ("utf-16-le", 2), "utf-32": ("utf-32-le", 4)}


class RustAnalyzer:
    def __init__(self, process, deadline):
        self.process = process
        self.deadline = deadline
        self.messages = Queue()
        self.request_id = 0
        self.ready = False
        Thread(target=self._read, daemon=True).start()

    def _read(self):
        stream = self.process.stdout
        try:
            while True:
                header = stream.readline()
                if not header:
                    return
                headers = {}
                while header.strip():
                    name, value = header.split(b":", 1)
                    headers[name.lower()] = value.strip()
                    header = stream.readline()
                self.messages.put(json.loads(stream.read(int(headers[b"content-length"]))))
        except (OSError, ValueError, KeyError) as error:
            self.messages.put(error)
        finally:
            self.messages.put(None)

    def send(self, **message):
        body = json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False).encode()
        self.process.stdin.write(f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
        self.process.stdin.flush()

    def receive(self):
        try:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise Empty
            message = self.messages.get(timeout=remaining)
        except Empty as error:
            raise ValueError("Timed out waiting for rust-analyzer to index the Cargo workspace.") from error
        if message is None or isinstance(message, Exception):
            raise ValueError("rust-analyzer closed its LSP connection before the rename completed.")
        if "method" in message and "id" in message:
            if message["method"] == "workspace/configuration":
                self.send(id=message["id"], result=[None] * len(message["params"]["items"]))
            else:
                self.send(id=message["id"], error={"code": -32601, "message": "Unsupported client request"})
        if message.get("method") == "experimental/serverStatus":
            self.ready = message["params"].get("quiescent", False)
        return message

    def request(self, method, params):
        self.request_id += 1
        self.send(id=self.request_id, method=method, params=params)
        while True:
            message = self.receive()
            if "method" not in message and message.get("id") == self.request_id:
                if "error" in message:
                    raise ValueError(message["error"]["message"])
                return message.get("result")


def position_offset(data, position, encoding):
    lines = data.split(b"\n")
    row, column = position["line"], position["character"]
    if not 0 <= row < len(lines) or column < 0:
        raise ValueError("Invalid rust-analyzer edit position.")
    line = lines[row].removesuffix(b"\r")
    codec, units = ENCODINGS[encoding]
    wire = line.decode().encode(codec)
    if column * units > len(wire):
        raise ValueError("rust-analyzer edit extends beyond its source line.")
    prefix = wire[:column * units].decode(codec).encode()
    return sum(len(line) + 1 for line in lines[:row]) + len(prefix)


def declaration_position(parser, data, node):
    tree = parser.parse(data)
    candidates = set()
    pending = [tree.root_node]
    while pending:
        item = pending.pop()
        if item.end_point.row < node["line"] - 1 or item.start_point.row >= node["end_line"]:
            continue
        name = item.child_by_field_name("name")
        if (name and name.text.decode() == node["name"] and item.start_point.row == node["line"] - 1
                and item.end_point.row == node["end_line"] - 1):
            candidates.add(name.start_byte)
        pending.extend(item.named_children)
    if len(candidates) != 1:
        raise ValueError("Could not identify a unique Rust declaration at the indexed span. Refresh the graph.")
    start = candidates.pop()
    line = data.count(b"\n", 0, start)
    prefix = data[data.rfind(b"\n", 0, start) + 1:start].decode()
    return line, prefix


def workspace_edits(result):
    groups = defaultdict(list)
    for uri, edits in (result.get("changes") or {}).items():
        groups[uri].extend(edits)
    for change in result.get("documentChanges") or ():
        if "textDocument" not in change or "edits" not in change:
            raise ValueError("Rust rename returned a file operation. Only edits to existing Rust files are supported.")
        groups[change["textDocument"]["uri"]].extend(change["edits"])
    return groups


def rename_files(root, source, node, new_name):
    try:
        from tree_sitter import Language, Parser
        import tree_sitter_rust
    except ImportError as error:
        raise ValueError("Rust renames require the tree-sitter-rust package.") from error

    parser = Parser(Language(tree_sitter_rust.language()))
    paths = subprocess.check_output(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", "*.rs"],
                                    cwd=root)
    versions = {}
    for entry in paths.split(b"\0"):
        if entry:
            path = root / os.fsdecode(entry)
            if path.resolve() == path and path.is_file():
                versions[path] = hashlib.sha256(path.read_bytes()).digest()
    if source not in versions:
        raise ValueError("The Rust source must be visible to Git in this workspace.")
    data = source.read_bytes()
    if hashlib.sha256(data).digest() != versions[source]:
        raise ValueError("Rust source changed while taking the rename snapshot.")
    if hashlib.sha256(data).hexdigest() != node.get("source_hash"):
        raise ValueError("Rust declaration is stale. Sync CodeGraph before renaming.")
    line, prefix = declaration_position(parser, data, node)

    workspace = next((parent for parent in source.parents
                      if parent.is_relative_to(root) and (parent / "Cargo.toml").is_file()), root)
    if (root / "Cargo.toml").is_file():
        workspace = root
    command = os.environ.get("HYBRID_RUST_ANALYZER", "rust-analyzer")
    with subprocess.Popen([command], cwd=workspace, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as process:
        try:
            analyzer = RustAnalyzer(process, time.monotonic() + 60)
            uri = workspace.as_uri()
            initialized = analyzer.request("initialize", {
                "processId": os.getpid(), "rootUri": uri,
                "workspaceFolders": [{"uri": uri, "name": workspace.name}],
                "capabilities": {
                    "general": {"positionEncodings": ["utf-8", "utf-16"]},
                    "workspace": {"workspaceEdit": {"documentChanges": True}},
                    "experimental": {"serverStatusNotification": True},
                },
            })
            capabilities = initialized["capabilities"]
            if not capabilities.get("renameProvider"):
                raise ValueError("rust-analyzer does not advertise textDocument/rename.")
            encoding = capabilities.get("positionEncoding", "utf-16")
            if encoding not in ENCODINGS:
                raise ValueError(f"Unsupported rust-analyzer position encoding: {encoding}")
            analyzer.send(method="initialized", params={})
            document = {"uri": source.as_uri()}
            analyzer.send(method="textDocument/didOpen", params={"textDocument": {
                **document, "version": 1, "languageId": "rust", "text": data.decode(),
            }})
            while not analyzer.ready:
                analyzer.receive()
            codec, width = ENCODINGS[encoding]
            result = analyzer.request("textDocument/rename", {
                "textDocument": document, "position": {"line": line, "character": len(prefix.encode(codec)) // width},
                "newName": new_name,
            })
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()

    files = {}
    for uri, edits in workspace_edits(result or {}).items():
        parsed = urlsplit(uri)
        if parsed.scheme != "file" or parsed.netloc not in {"", "localhost"} or parsed.query or parsed.fragment:
            raise ValueError(f"Unsupported Rust edit URI: {uri}")
        path = Path(url2pathname(parsed.path))
        if path not in versions or path.resolve() != path:
            raise ValueError(f"Rust rename would edit a file outside the workspace snapshot: {path}")
        before = path.read_bytes()
        if hashlib.sha256(before).digest() != versions[path]:
            raise ValueError(f"Rust source changed while planning the rename: {path.relative_to(root)}")
        changes = set()
        for edit in edits:
            start = position_offset(before, edit["range"]["start"], encoding)
            end = position_offset(before, edit["range"]["end"], encoding)
            if end < start:
                raise ValueError("Invalid rust-analyzer edit range.")
            replacement = edit["newText"]
            if b"\r\n" in before:
                replacement = replacement.replace("\r\n", "\n").replace("\n", "\r\n")
            changes.add(Edit(start, before[start:end], replacement.encode()))
        after = apply_edits(before, changes)
        if parser.parse(after).root_node.has_error:
            raise ValueError(f"Rust rename produced invalid syntax in {path.relative_to(root)}.")
        if before != after:
            files[path.relative_to(root).as_posix()] = before, after
    if source.relative_to(root).as_posix() not in files:
        raise ValueError("rust-analyzer did not return an edit for the selected declaration.")
    return files
