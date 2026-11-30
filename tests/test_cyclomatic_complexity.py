import ast
import unittest
from pathlib import Path


class BranchCounter(ast.NodeVisitor):
    def __init__(self):
        self.count = 1

    def visit_If(self, node):
        self.count += 1
        self.generic_visit(node)

    def visit_For(self, node):
        self.count += 1
        self.generic_visit(node)

    def visit_AsyncFor(self, node):
        self.count += 1
        self.generic_visit(node)

    def visit_While(self, node):
        self.count += 1
        self.generic_visit(node)

    def visit_IfExp(self, node):
        self.count += 1
        self.generic_visit(node)

    def visit_ExceptHandler(self, node):
        self.count += 1
        self.generic_visit(node)

    def visit_BoolOp(self, node):
        self.count += max(0, len(node.values) - 1)
        self.generic_visit(node)

    def visit_comprehension(self, node):
        self.count += 1 + len(node.ifs)
        self.generic_visit(node)

    def visit_FunctionDef(self, node):
        return

    def visit_AsyncFunctionDef(self, node):
        return

    def visit_Lambda(self, node):
        return


def complexity(function):
    counter = BranchCounter()
    for statement in function.body:
        counter.visit(statement)
    return counter.count


class ComplexityTests(unittest.TestCase):
    def test_new_upload_functions_stay_under_ten(self):
        root = Path(__file__).resolve().parent
        if not (root / "upload_assistant_auto_upload.py").is_file():
            root = root.parent
        script = root / "upload_assistant_auto_upload.py"
        tree = ast.parse(script.read_text(encoding="utf-8"))
        over = {
            node.name: complexity(node)
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and complexity(node) > 10
        }
        self.assertEqual(over, {})


if __name__ == "__main__":
    unittest.main()
