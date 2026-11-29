"""``core`` must import and run on a machine without Home Assistant."""

import ast
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CORE = ROOT / "custom_components" / "heat_habits" / "core"

# Runs in a fresh interpreter with every ``homeassistant`` import blocked, so the
# check also holds in the CI job where Home Assistant is installed.
BLOCKED_IMPORT = """
import importlib, pkgutil, sys

class Block:
    def find_spec(self, name, path=None, target=None):
        if name == "homeassistant" or name.startswith("homeassistant."):
            raise ImportError("blocked: " + name)
        return None

sys.meta_path.insert(0, Block())
import custom_components.heat_habits.core as core
for mod in pkgutil.walk_packages(core.__path__, core.__name__ + "."):
    importlib.import_module(mod.name)
"""


def test_core_imports_without_home_assistant():
    result = subprocess.run([sys.executable, "-c", BLOCKED_IMPORT], cwd=ROOT,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_core_source_never_imports_home_assistant():
    offenders = []
    for path in CORE.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                names = [node.module]
            offenders += [f"{path.name}:{node.lineno} {n}" for n in names
                          if n == "homeassistant" or n.startswith("homeassistant.")]
    assert not offenders, offenders
