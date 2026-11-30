import asyncio
import os
from pathlib import Path
import shutil
import tempfile
import unittest

from mcp_proxy.lsp_client import AsyncLSPClient


@unittest.skipUnless(shutil.which("cargo") and shutil.which("rust-analyzer"), "Rust toolchain required")
class DaemonTest(unittest.IsolatedAsyncioTestCase):
    async def test_multiplex_restart_and_shutdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Cargo.toml").write_text('[package]\nname="demo"\nversion="0.1.0"\n')
            (root / "src").mkdir()
            source = root / "src/lib.rs"
            source.write_text("pub fn café() {}\n")
            client = AsyncLSPClient(os.getenv("HYBRID_RUST_ANALYZER", "rust-analyzer"), root)
            try:
                await client.start()
                original = client.process
                await client.start()
                self.assertIs(original, client.process)
                symbols, edits = await asyncio.gather(
                    client.request("textDocument/documentSymbol", {"textDocument": {"uri": source.as_uri()}}),
                    client.request_rename(source, 0, 8, "renové"))
                self.assertEqual(symbols[0]["name"], "café")
                self.assertIn("renové", str(edits))
                original.kill()
                await client._reader
                await client._recovery
                replacement = client.process
                self.assertIsNot(replacement, original)
                self.assertTrue(await client.request_rename(source, 0, 8, "renamed"))
            finally:
                await client.shutdown()
            self.assertEqual(replacement.returncode, 0)
