"""Request a semantic Rust rename and convert its LSP edits to verified byte spans."""

import asyncio
import json
import os
import subprocess
from collections import defaultdict
from pathlib import Path


ENCODINGS = {"utf-8": ("utf-8", 1), "utf-16": ("utf-16-le", 2), "utf-32": ("utf-32-le", 4)}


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


async def declaration_position(connection, document, node):
    symbols = await connection.request("textDocument/documentSymbol", {"textDocument": document}) or []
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


class AsyncLSPClient:
    def __init__(self, command, root):
        self.command = command
        self.root = Path(root).resolve()
        self.process = None
        self._pending_requests = {}
        self._next_id = 0
        self._lock = asyncio.Lock()
        self.operation = asyncio.Lock()
        self._reader = None
        self._recovery = None
        self._ready = asyncio.Event()
        self._initialized = False
        self._closing = False
        self.versions = {}

    async def send(self, **message):
        body = json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False).encode()
        if self.process is None:
            raise ConnectionError("LSP connection closed")
        stream = self.process.stdin
        stream.write(f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
        await stream.drain()

    async def request(self, method, params):
        self._next_id += 1
        key = self._next_id
        future = asyncio.get_running_loop().create_future()
        self._pending_requests[key] = future
        try:
            await self.send(id=key, method=method, params=params)
            return await asyncio.wait_for(future, 60)
        finally:
            self._pending_requests.pop(key, None)

    async def _read_loop(self, process):
        try:
            while True:
                header = await process.stdout.readuntil(b"\r\n\r\n")
                fields = dict(line.lower().split(b":", 1) for line in header.strip().split(b"\r\n"))
                size = int(fields[b"content-length"])
                if size < 0:
                    raise ValueError("Invalid LSP payload size")
                message = json.loads(await process.stdout.readexactly(size))
                method = message.get("method")
                if method == "experimental/serverStatus":
                    if message["params"].get("quiescent"):
                        self._ready.set()
                elif method and "id" in message:
                    if method == "workspace/configuration":
                        await self.send(id=message["id"], result=[None] * len(message["params"]["items"]))
                    else:
                        await self.send(id=message["id"], error={"code": -32601, "message": "Unsupported"})
                elif not method:
                    future = self._pending_requests.get(message.get("id"))
                    if future and not future.done():
                        if "error" in message:
                            future.set_exception(ValueError(message["error"]["message"]))
                        else:
                            future.set_result(message.get("result"))
        except (EOFError, OSError, ValueError, KeyError, asyncio.LimitOverrunError):
            pass
        finally:
            for future in self._pending_requests.values():
                if not future.done():
                    future.set_exception(ConnectionError("LSP connection closed"))
            self._ready.set()
            if process.returncode is None and not self._closing:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            await process.wait()
            restart = self._initialized and not self._closing
            self._initialized = False
            self.process = None
            if restart:
                self._recovery = asyncio.create_task(self._recover())

    async def _recover(self):
        try:
            async with self.operation:
                await self.start()
        except (ValueError, OSError):
            pass  # A later request may retry after a failed restart.

    async def start(self):
        async with self._lock:
            if self._closing:
                raise ConnectionError("LSP client is closing")
            if self._initialized:
                return
            self.versions.clear()
            self._ready.clear()
            process = await asyncio.create_subprocess_exec(
                self.command, cwd=self.root, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL)
            self.process = process
            self._reader = asyncio.create_task(self._read_loop(process))
            try:
                uri = self.root.as_uri()
                result = await self.request("initialize", {
                    "processId": os.getpid(), "rootUri": uri,
                    "workspaceFolders": [{"uri": uri, "name": self.root.name}],
                    "capabilities": {"general": {"positionEncodings": ["utf-16"]},
                                     "experimental": {"serverStatusNotification": True},
                                     "textDocument": {"documentSymbol": {"hierarchicalDocumentSymbolSupport": True}},
                                     "workspace": {"workspaceEdit": {"documentChanges": True}}}})
                caps = result["capabilities"]
                if not caps.get("renameProvider") or caps.get("positionEncoding", "utf-16") != "utf-16":
                    raise ValueError("LSP requires rename support and UTF-16 positions")
                await self.send(method="initialized", params={})
                await asyncio.wait_for(self._ready.wait(), 60)
                if process.returncode is not None or process is not self.process:
                    raise ConnectionError("LSP stopped during initialization")
                self._initialized = True
            except BaseException:
                if process.returncode is None:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
                await self._reader
                raise

    async def request_rename(self, file, line, char, new_name):
        return await self.request("textDocument/rename", {
            "textDocument": {"uri": file.as_uri()}, "position": {"line": line, "character": char},
            "newName": new_name})

    async def shutdown(self):
        self._closing = True
        async with self._lock:
            process = self.process
            if process:
                try:
                    await asyncio.wait_for(self.request("shutdown", None), 3)
                    await self.send(method="exit")
                    await asyncio.wait_for(process.wait(), 3)
                except (OSError, ValueError):
                    if process.returncode is None:
                        try:
                            process.kill()
                        except ProcessLookupError:
                            pass
                finally:
                    await self._reader
