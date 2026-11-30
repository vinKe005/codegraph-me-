import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("move_item.py").resolve()
SOURCE = """pub struct Input(pub u32);

/// Evaluate the input.
#[inline]
fn evaluate(input: Input) -> u32 {
    input.0 + 1
}

#[test]
fn test_evaluate() {
    assert_eq!(evaluate(Input(2)), 3);
}
"""


class MoveItemTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        (self.root / "src").mkdir()
        self.source = self.root / "src/lib.rs"
        self.source.write_text(SOURCE)
        self.destination = self.root / "src/evaluation.rs"
        (self.root / "Cargo.toml").write_text(
            '[package]\nname = "move-fixture"\nversion = "0.1.0"\nedition = "2021"\n'
        )

    def move(self, *options):
        return subprocess.run(
            [sys.executable, str(SCRIPT), "src/lib.rs", "5", "7", "evaluate", "src/evaluation.rs",
             "--source-add", "mod evaluation;", "--source-add", "use evaluation::evaluate;",
             "--dest-use", "use crate::Input;", "--visibility", "parent", *options],
            cwd=self.root, capture_output=True, text=True,
        )

    def test_preview_and_move_preserve_the_body_and_attributes(self):
        preview = self.move()
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertNotIn("input.0", preview.stdout)
        self.assertEqual(self.source.read_text(), SOURCE)
        self.assertFalse(self.destination.exists())
        result = self.move("--apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("fn evaluate", self.source.read_text())
        self.assertIn("/// Evaluate the input.\n#[inline]\npub(super) fn evaluate", self.destination.read_text())
        self.assertIn("    input.0 + 1\n", self.destination.read_text())

    def test_move_and_edit_additional_languages(self):
        fixtures = {
            "c": ("int count(void) { return 2; }\n", "count", "return 2", "return 3"),
            "js": ("export function count() { return 2; }\n", "count", "return 2", "return 3"),
            "html": ('<div id="count">2</div>\n', "#count", ">2<", ">3<"),
            "css": (".count { margin: 2px; }\n", ".count", "2px", "3px"),
        }
        if shutil.which("as"):
            fixtures["s"] = (".globl count\n.type count, @function\ncount:\n"
                             "    mov $2, %eax\n    ret\n.size count, .-count\n",
                             "count", "$2", "$3")
        for suffix, (code, symbol, old, new) in fixtures.items():
            with self.subTest(language=suffix):
                source = f"src/original.{suffix}"
                target = f"src/moved.{suffix}"
                (self.root / source).write_text(code)
                command = [sys.executable, str(SCRIPT), source, "1", str(len(code.splitlines())), symbol]
                edit = subprocess.run([*command, source, "--replace", old, new, "--apply"],
                                      cwd=self.root, capture_output=True, text=True)
                self.assertEqual(edit.returncode, 0, edit.stderr)
                move = subprocess.run([*command, target, "--apply"], cwd=self.root, capture_output=True, text=True)
                self.assertEqual(move.returncode, 0, move.stderr)
                self.assertIn(code.replace(old, new), (self.root / target).read_text())
                self.assertEqual((self.root / source).read_text(), "")

    @unittest.skipUnless(os.environ.get("HYBRID_CODEGRAPH_BIN"), "CodeGraph CLI unavailable")
    def test_native_graph_reports_neighbors_without_source(self):
        binary = os.environ["HYBRID_CODEGRAPH_BIN"]
        subprocess.run([binary, "init", "--yes", "--local-only", str(self.root)], cwd=self.root,
                       check=True, capture_output=True)
        preview = self.move("--risk-report", "--codegraph", binary)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertIn("incoming calls: src/lib.rs :: test_evaluate", preview.stdout)
        self.assertNotIn("input.0", preview.stdout)
        self.assertFalse(self.destination.exists())
        applied = self.move("--apply", "--risk-report", "--codegraph", binary)
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertIn("Indexed connections removed:", applied.stdout)
        self.assertIn("Indexed connections added:", applied.stdout)

    @unittest.skipUnless(shutil.which("cargo"), "Cargo unavailable")
    def test_cargo_inventory_and_failed_validation_rollback(self):
        result = self.move("--apply", "--verify-tests", "--dest-use", "use crate::Missing;")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Move reverted", result.stderr)
        self.assertEqual(self.source.read_text(), SOURCE)
        self.assertFalse(self.destination.exists())
        result = self.move("--apply", "--verify-tests")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("inventory unchanged (1 tests", result.stdout)
        subprocess.run(["cargo", "test", "--quiet"], cwd=self.root, check=True, capture_output=True)


if __name__ == "__main__":
    unittest.main()
