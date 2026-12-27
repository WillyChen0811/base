"""bizcore 能脱离 websubmit / XXYI 单独导入；pybase 与 bizcore 的依赖方向。"""

import ast
import importlib
from pathlib import Path

PY = Path(__file__).resolve().parents[1]


def _imported(path):
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            yield from (a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and not node.level:
            yield node.module.split(".")[0]


def test_every_bizcore_module_imports_alone():
    for path in (PY / "bizcore").rglob("*.py"):
        parts = path.relative_to(PY).with_suffix("").parts
        importlib.import_module(".".join(p for p in parts if p != "__init__"))


def test_dependency_direction():
    for path in (PY / "bizcore").rglob("*.py"):
        assert not {"shared", "filecore", "doclib", "xxyi_work"} & set(_imported(path)), path
    for path in (PY / "pybase").rglob("*.py"):
        if "_vendor" not in path.parts:
            assert "bizcore" not in set(_imported(path)), path
