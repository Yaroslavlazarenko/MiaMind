"""The core must stay independent of chat apps, tools and model services."""
import ast
import pathlib

ROOT = pathlib.Path(__file__).parent.parent
FORBIDDEN = {
    "core": {"aiogram", "discord", "google", "openai", "anthropic", "mcp", "clients", "connectors", "providers"},
    "connectors": {"aiogram", "discord", "google", "openai", "anthropic", "clients", "providers"},
    "clients": {"google", "openai", "anthropic", "mcp", "connectors", "providers"},
    "providers": {"aiogram", "discord", "mcp", "clients", "connectors"},
}


def imports(path):
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            yield from (n.name.split(".")[0] for n in node.names)
        elif isinstance(node, ast.ImportFrom):
            yield (node.module or "").split(".")[0]


def test_layers_do_not_import_each_other():
    wrong = [f"{p.relative_to(ROOT)} imports {name}" for layer, names in FORBIDDEN.items()
             for p in (ROOT / layer).rglob("*.py") for name in imports(p) if name in names]
    assert not wrong
