import ast
import sys
import unittest
from pathlib import Path


class DependencyBoundaryTests(unittest.TestCase):
    def test_contracts_and_engine_have_no_external_or_application_imports(self):
        root = Path(__file__).parents[2] / "kontur"
        for package in ("contracts", "engine", "agents"):
            for path in (root / package).glob("*.py"):
                tree = ast.parse(path.read_text(encoding="utf-8"))
                for item in ast.walk(tree):
                    modules = []
                    if isinstance(item, ast.Import):
                        modules = [alias.name for alias in item.names]
                    elif isinstance(item, ast.ImportFrom) and item.level == 0:
                        modules = [item.module]
                    for module in modules:
                        with self.subTest(path=path.name, module=module):
                            self.assertTrue(
                                module.split(".")[0] in sys.stdlib_module_names
                                or module.startswith("kontur.contracts")
                                or (package == "agents" and module == "httpx"),
                                f"Unexpected dependency in {package}: {module}",
                            )
