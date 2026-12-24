"""The teacher service is read-only: it never imports or calls execution/OMS."""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

TEACHER_DIR = Path(__file__).resolve().parents[1] / "src" / "olamyad_agent" / "teacher"

FORBIDDEN_MODULE_PARTS = (
    "execution",
    "order_intent",
    "position_manager",
    "broker",
    "sqlalchemy",
)
FORBIDDEN_CALL_NAMES = {
    "submit_intent",
    "create_order_intent",
    "approve",
    "override_order",
    "emergency_stop",
    "reconcile",
    "on_candle",
    "record_close",
}


def _teacher_files() -> list[Path]:
    return sorted(TEACHER_DIR.glob("*.py"))


class TestTeacherReadOnly(unittest.TestCase):
    def test_teacher_modules_exist(self) -> None:
        names = {p.name for p in _teacher_files()}
        self.assertIn("provider.py", names)
        self.assertIn("explanation.py", names)
        self.assertIn("curriculum.py", names)
        self.assertIn("chart_review.py", names)

    def test_no_execution_or_database_imports(self) -> None:
        for path in _teacher_files():
            tree = ast.parse(path.read_text(), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    modules = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    modules = [node.module or ""]
                else:
                    continue
                for module in modules:
                    lowered = module.lower()
                    for part in FORBIDDEN_MODULE_PARTS:
                        with self.subTest(file=path.name, module=module):
                            self.assertNotIn(part, lowered)

    def test_no_oms_or_order_functions_called(self) -> None:
        for path in _teacher_files():
            tree = ast.parse(path.read_text(), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute):
                    with self.subTest(file=path.name, attr=node.attr):
                        self.assertNotIn(node.attr, FORBIDDEN_CALL_NAMES)
                if isinstance(node, ast.FunctionDef):
                    with self.subTest(file=path.name, fn=node.name):
                        self.assertNotIn(node.name, FORBIDDEN_CALL_NAMES)

    def test_teacher_has_no_session_parameter(self) -> None:
        for path in _teacher_files():
            tree = ast.parse(path.read_text(), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    arg_names = [a.arg for a in node.args.args + node.args.kwonlyargs]
                    with self.subTest(file=path.name, fn=node.name):
                        self.assertFalse(
                            any("session" in name.lower() for name in arg_names),
                            f"{path.name}:{node.name} takes a session",
                        )


if __name__ == "__main__":
    unittest.main()
