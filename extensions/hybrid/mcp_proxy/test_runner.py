"""Execute graph-selected tests with fixed argument vectors and bounded logs."""

import asyncio
import os
import re
import signal
import sys
from pathlib import Path


async def capture(stream, limit):
    head, tail = b"", b""
    half = limit // 2
    omitted = False
    while chunk := await stream.read(8192):
        take = max(0, half - len(head))
        head += chunk[:take]
        tail += chunk[take:]
        omitted |= len(tail) > half
        tail = tail[-half:]
    marker = b"\n[... log truncado ...]\n" if omitted else b""
    return (head + marker + tail).decode("utf-8", errors="replace")


class GraphTestRunner:
    def __init__(self, root, timeout=45):
        self.root = Path(root).resolve()
        self.timeout = timeout

    async def run_command(self, args, log_limit=1600):
        process = await asyncio.create_subprocess_exec(
            *args, cwd=self.root, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            start_new_session=os.name == "posix",
        )
        output = asyncio.create_task(capture(process.stdout, log_limit))
        try:
            async with asyncio.timeout(self.timeout):
                return await process.wait(), await output
        except (TimeoutError, asyncio.CancelledError):
            try:
                if os.name == "posix":
                    os.killpg(process.pid, signal.SIGKILL)
                elif process.returncode is None:
                    process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
            await asyncio.gather(output, return_exceptions=True)
            raise

    def selector(self, node, language):
        path = (self.root / node["path"]).resolve()
        name = node["name"]
        suffix = ".rs" if language == "rust" else ".py"
        if not path.is_relative_to(self.root) or path.suffix != suffix or not path.is_file() or not name.isidentifier():
            raise ValueError("Seletor de teste inválido no índice.")
        if language == "python":
            qualified = (node.get("qualified_name") or name).split(".")
            parent = qualified[-2:-1]
            parts = [*parent, name] if parent and parent[0].startswith("Test") else [name]
            return [sys.executable, "-m", "pytest", "-q", "--", str(path) + "::" + "::".join(parts)], False
        manifest = next((parent / "Cargo.toml" for parent in path.parents
                         if parent.is_relative_to(self.root) and (parent / "Cargo.toml").is_file()), None)
        if manifest is None:
            raise ValueError("Cargo.toml não encontrado para o teste.")
        args = ["cargo", "test", "--manifest-path", str(manifest)]
        relative = path.relative_to(manifest.parent)
        if relative.parts[0] == "tests":
            args += ["--test", Path(relative.parts[1]).stem]
        return args, True

    async def run(self, tests):
        count = sum(map(len, tests.values()))
        if not count:
            return ["Nenhum teste mapeado no grafo atinge este código"]
        passed, failed = [], []
        inventories = {}
        for language, nodes in tests.items():
            for node in nodes:
                label = f'{node["path"]}::{node["name"]}'
                try:
                    args, rust = self.selector(node, language)
                    if rust:
                        key = tuple(args)
                        if key not in inventories:
                            inventories[key] = await self.run_command([*args, "--", "--list"], 262144)
                        code, log = inventories[key]
                        if code:
                            failed.append(f"{label}\n{log[-1600:]}")
                            continue
                        qualified = (node.get("qualified_name") or node["name"]).replace(".", "::")
                        matches = [line.removesuffix(": test") for line in log.splitlines()
                                   if line.endswith(": test") and line.removesuffix(": test").split("::")[-1] == node["name"]]
                        exact = [name for name in matches if qualified == name or qualified.endswith("::" + name)]
                        choices = exact or matches
                        if len(choices) != 1 or "[... log truncado ...]" in log:
                            raise ValueError("Cargo não identificou um teste exato e único.")
                        args += [choices[0], "--", "--exact"]
                    code, log = await self.run_command(args)
                    if code or (rust and not re.search(r"(?m)^test result: ok\. 1 passed;", log)):
                        failed.append(f"{label}\n{log}")
                    else:
                        passed.append(label)
                except TimeoutError:
                    failed.append(f"{label} — tempo limite de {self.timeout}s")
                except (OSError, ValueError) as error:
                    failed.append(f"{label} — {error}")
        return [f"{count} encontrados | {len(passed)} passaram | {len(failed)} falharam ou não executaram",
                *("FALHA " + entry for entry in failed), *("OK " + label for label in passed)]
