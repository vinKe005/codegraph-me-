"""Execute graph-selected tests with fixed argument vectors and bounded logs."""

import asyncio
import os
import re
import signal
from pathlib import Path

from .languages import Unsupported, adapter_for

MAX_SKIPPED = 50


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
        adapter = adapter_for(language)
        if adapter is None or adapter.build_command is None:
            raise ValueError(f"Sem executor de testes para {language}.")
        if (not path.is_relative_to(self.root) or path.suffix not in adapter.source_suffixes
                or not path.is_file() or not name.isidentifier()):
            raise ValueError("Seletor de teste inválido no índice.")
        command = adapter.test_command(node, self.root)
        if isinstance(command, Unsupported):
            raise ValueError(command.reason)
        return command, adapter.inventory

    async def run(self, tests):
        # Sem executor: uma linha por arquivo (callbacks `it(...)` não inflam o relatório).
        skipped = [f'detectado, sem executor para {language}: {path} ({sum(n["path"] == path for n in nodes)} símbolos)'
                   for language, nodes in tests.items()
                   if (adapter_for(language) is None or adapter_for(language).build_command is None)
                   for path in dict.fromkeys(n["path"] for n in nodes)]
        if len(skipped) > MAX_SKIPPED:
            skipped = [*skipped[:MAX_SKIPPED], f"… e {len(skipped) - MAX_SKIPPED} outros"]
        tests = {language: nodes for language, nodes in tests.items()
                 if adapter_for(language) is not None and adapter_for(language).build_command is not None}
        count = sum(map(len, tests.values()))
        if not count:
            return skipped or ["Nenhum teste mapeado no grafo atinge este código"]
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
                *("FALHA " + entry for entry in failed), *("OK " + label for label in passed), *skipped]
