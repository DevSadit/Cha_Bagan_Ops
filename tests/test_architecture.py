"""Architecture test: the domain core imports only the standard library and itself (Section 19)."""
import ast
import sys
from pathlib import Path

CORE = Path(__file__).resolve().parent.parent / "chabagan" / "core"
FORBIDDEN_STDLIB = {"sqlite3", "urllib", "http", "socket", "subprocess"}   # I/O belongs in adapters


def _imports(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                yield a.name, 0
        elif isinstance(node, ast.ImportFrom):
            yield (node.module or ""), node.level


def test_core_imports_only_stdlib_and_core():
    bad = []
    for py in CORE.rglob("*.py"):
        for name, level in _imports(py):
            top = name.split(".")[0]
            if level > 0:
                if name.split(".")[0] in ("adapters", "api", "bootstrap"):
                    bad.append(f"{py.name}: relative import of {name}")
                continue
            if top == "chabagan":
                if not name.startswith("chabagan.core"):
                    bad.append(f"{py.name}: imports {name}")
            elif top not in sys.stdlib_module_names or top in FORBIDDEN_STDLIB:
                bad.append(f"{py.name}: imports {name}")
    assert not bad, "core must not import frameworks/adapters:\n" + "\n".join(bad)


def test_relative_imports_stay_inside_core():
    for py in CORE.rglob("*.py"):
        depth = len(py.relative_to(CORE).parts) - 1
        for name, level in _imports(py):
            assert level <= depth + 1, f"{py} climbs out of core with a level-{level} import of {name}"
