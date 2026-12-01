"""Registro de linguagens do proxy: uma fonte de verdade por node["language"] do índice."""

import os
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Unsupported:
    reason: str


@dataclass(frozen=True)
class LspBackend:
    """Servidor LSP que renomeia/edita declarações da linguagem."""
    command_env: str
    default_command: str
    language_id: str

    def command(self):
        return os.environ.get(self.command_env, self.default_command)


def _python_test(node, patterns):
    if not node["name"].startswith("test_"):
        return False
    if node["kind"] == "function":
        return True
    parent = (node.get("qualified_name") or node["name"]).split(".")[-2:-1]
    return node["kind"] == "method" and bool(parent) and parent[0].startswith("Test")


def _rust_test(node, patterns):
    return "#[test]" in (node.get("signature") or "") or _path_matches(node, patterns)


def _go_test(node, patterns):
    # Convenção oficial do Go: Test/Benchmark/Example e, depois do prefixo, nada de letra minúscula.
    if node["kind"] != "function" or not _path_matches(node, patterns):
        return False
    for prefix in ("Test", "Benchmark", "Example"):
        if node["name"].startswith(prefix):
            return not node["name"][len(prefix):][:1].islower()
    return False


def _path_matches(node, patterns):
    return any(Path(node["path"]).match(pattern) for pattern in patterns)


def _python_command(node, root):
    path = (Path(root).resolve() / node["path"]).resolve()
    name = node["name"]
    qualified = (node.get("qualified_name") or name).split(".")
    parent = qualified[-2:-1]
    parts = [*parent, name] if parent and parent[0].startswith("Test") else [name]
    return [sys.executable, "-m", "pytest", "-q", "--", str(path) + "::" + "::".join(parts)]


def _rust_command(node, root):
    root = Path(root).resolve()
    path = (root / node["path"]).resolve()
    manifest = next((parent / "Cargo.toml" for parent in path.parents
                     if parent.is_relative_to(root) and (parent / "Cargo.toml").is_file()), None)
    if manifest is None:
        raise ValueError("Cargo.toml não encontrado para o teste.")
    args = ["cargo", "test", "--manifest-path", str(manifest)]
    relative = path.relative_to(manifest.parent)
    if relative.parts[0] == "tests":
        stem = Path(relative.parts[1]).stem
        if stem.startswith("-"):
            raise ValueError("Nome de arquivo de teste inválido para o cargo.")
        args += ["--test", stem]
    return args


def clean_test_patterns(value):
    """Valida `test_patterns` da config: (lista, None), ([], None) se vazia ou (None, aviso) se inválida."""
    if not isinstance(value, list) or any(
            not isinstance(item, str) or not any(char.isalnum() for char in item) for item in value):
        return None, ("test_patterns ignorado: deve ser uma lista de padrões de arquivo não vazios "
                      "(com ao menos uma letra ou dígito); usando os padrões padrão.")
    return value, None


@dataclass(frozen=True)
class LanguageAdapter:
    name: str
    source_suffixes: tuple = ()
    test_patterns: tuple = ()      # detecta teste pelo caminho (somado a load_config()["test_patterns"])
    scope_patterns: tuple = ()     # padrão padrão de suggest_test_scope
    detect_test: object = None     # (node, patterns) -> bool
    build_command: object = None   # (node, root) -> argv
    inventory: bool = False        # o executor lista os testes antes (cargo)
    rename_backend: LspBackend = None
    delete_backend: LspBackend = None

    def is_test(self, node, patterns=None):
        patterns = (*self.test_patterns, *(patterns or ()))
        if self.detect_test:
            return self.detect_test(node, patterns)
        return _path_matches(node, patterns)

    def test_command(self, node, root):
        if self.build_command is None:
            return Unsupported(f"sem executor de testes para {self.name}")
        return self.build_command(node, root)

    def capabilities(self):
        found = [("testes", self.build_command), ("rename", self.rename_backend),
                 ("delete", self.delete_backend)]
        return [label for label, value in found if value] or ["nenhuma"]


RUST_LSP = LspBackend("HYBRID_RUST_ANALYZER", "rust-analyzer", "rust")

ADAPTERS = {adapter.name: adapter for adapter in (
    LanguageAdapter("rust", (".rs",), ("tests/*.rs", "tests.rs", "test_*.rs", "*_test.rs"),
                    detect_test=_rust_test, build_command=_rust_command, inventory=True,
                    rename_backend=RUST_LSP, delete_backend=RUST_LSP),
    LanguageAdapter("python", (".py",), scope_patterns=("test_*.py", "*_test.py"),
                    detect_test=_python_test, build_command=_python_command),
    LanguageAdapter("r", (".R", ".r"), test_patterns=("test-*.R", "tests/*.R", "tests/testthat/*.R"),
                    scope_patterns=("test-*.R", "tests/*.R", "tests/testthat/*.R")),
    LanguageAdapter("go", (".go",), ("*_test.go",), detect_test=_go_test),
    LanguageAdapter("typescript", (".ts", ".tsx"), ("*.test.ts", "*.spec.ts", "*.test.tsx", "*.spec.tsx")),
    LanguageAdapter("javascript", (".js", ".jsx"), ("*.test.js", "*.spec.js", "*.test.jsx", "*.spec.jsx")),
)}


def adapter_for(language):
    return ADAPTERS.get(language) if isinstance(language, str) else None


def default_scope_patterns():
    return [pattern for adapter in ADAPTERS.values() for pattern in adapter.scope_patterns]


def test_command(node, root):
    adapter = adapter_for(node.get("language"))
    if adapter is None:
        return Unsupported(f'linguagem não suportada: {node.get("language") or "desconhecida"}')
    return adapter.test_command(node, root)
