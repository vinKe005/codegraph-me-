"""Request a semantic Rust rename and convert its LSP edits to verified byte spans."""

import json
import os
import subprocess
import time
from collections import defaultdict
from pathlib import Path
from queue import Empty, Queue
from threading import Thread


ENCODINGS = {"utf-8": ("utf-8", 1), "utf-16": ("utf-16-le", 2), "utf-32": ("utf-32-le", 4)}


class _Connection:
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


def position_to_byte_offset(file_path, line, character, encoding="utf-16", *, snapshot=None):
    data = Path(file_path).read_bytes() if snapshot is None else snapshot
    return position_offset(data, {"line": line, "character": character}, encoding)


def declaration_position(connection, document, node):
    symbols = connection.request("textDocument/documentSymbol", {"textDocument": document}) or []
    candidates = []
    while symbols:
        symbol = symbols.pop()
        symbols.extend(symbol.get("children", []))
        if symbol["name"] != node["name"]:
            continue
        if "selectionRange" not in symbol or "range" not in symbol:
            raise ValueError("LSP did not provide a declaration selection range.")
        span = symbol["range"]
        selected = symbol["selectionRange"]["start"]
        if (node["line"] - 1 <= selected["line"] < node["end_line"]
                and span["end"]["line"] == node["end_line"] - 1):
            candidates.append(selected)
    if len(candidates) != 1:
        raise ValueError("LSP could not uniquely identify the indexed Rust declaration.")
    return candidates[0]


def workspace_edits(result):
    groups = defaultdict(list)
    for uri, edits in (result.get("changes") or {}).items():
        groups[uri].extend(edits)
    for change in result.get("documentChanges") or ():
        if "textDocument" not in change or "edits" not in change:
            raise ValueError("Rust rename returned a file operation. Only edits to existing Rust files are supported.")
        groups[change["textDocument"]["uri"]].extend(change["edits"])
    return groups


class LSPClient:
    def __init__(self, command, root):
        self.command = command
        self.root = Path(root).resolve()

    def rename(self, source, node, new_name, data):
        root = self.root
        workspace = next((parent for parent in source.parents
                          if parent.is_relative_to(root) and (parent / "Cargo.toml").is_file()), root)
        if (root / "Cargo.toml").is_file():
            workspace = root
        command = self.command
        with subprocess.Popen([command], cwd=workspace, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL) as process:
            try:
                analyzer = _Connection(process, time.monotonic() + 60)
                uri = workspace.as_uri()
                initialized = analyzer.request("initialize", {
                    "processId": os.getpid(), "rootUri": uri,
                    "workspaceFolders": [{"uri": uri, "name": workspace.name}],
                    "capabilities": {
                        "textDocument": {"documentSymbol": {"hierarchicalDocumentSymbolSupport": True}},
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
                position = declaration_position(analyzer, document, node)
                result = analyzer.request("textDocument/rename", {
                    "textDocument": document, "position": position,
                    "newName": new_name,
                })
                analyzer.request("shutdown", None)
                analyzer.send(method="exit")
                process.wait(timeout=3)
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        process.kill()

        return result or {}, encoding
