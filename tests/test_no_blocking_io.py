"""No file I/O written directly in a coroutine: it blocks Home Assistant's event loop.

Home Assistant flags it, and the HACS review rejects it. Such a call goes through
an executor: ``await loop.run_in_executor(None, os.unlink, path)``. Only the calls
in the body of an ``async def`` are seen, not those inside a plain function it calls.
"""
import ast
from pathlib import Path

COMPONENT = Path(__file__).resolve().parents[1] / "custom_components" / "vimar_intercom"
OS_CALLS = {"chmod", "fsync", "link", "listdir", "makedirs", "mkdir", "open", "remove", "rename", "replace",
            "rmdir", "scandir", "stat", "symlink", "truncate", "unlink", "utime", "walk"}
MODULES = {"requests", "shutil", "sqlite3", "subprocess", "tempfile", "zipfile"}
METHODS = {"iterdir", "read_bytes", "read_text", "rmdir", "unlink", "write_bytes", "write_text"}


def _blocking(call: ast.Call) -> str | None:
    name = ast.unparse(call.func)
    module, _, attr = name.rpartition(".")
    if (name in {"open", "io.open", "time.sleep"} or (module == "os" and attr in OS_CALLS)
            or module in MODULES or (module and attr in METHODS)):
        return name
    return None


def _found(source: str) -> list[tuple[int, str]]:
    found = []

    def visit(node: ast.AST, in_coroutine: bool) -> None:
        if isinstance(node, ast.AsyncFunctionDef):
            in_coroutine = True
        elif isinstance(node, (ast.FunctionDef, ast.Lambda)):
            in_coroutine = False  # what an executor runs
        elif in_coroutine and isinstance(node, ast.Call) and (name := _blocking(node)):
            found.append((node.lineno, name))
        for child in ast.iter_child_nodes(node):
            visit(child, in_coroutine)

    visit(ast.parse(source), False)
    return found


def test_no_coroutine_does_file_io_directly():
    found = [f"{path.name}:{line} {name}" for path in sorted(COMPONENT.glob("*.py"))
             for line, name in _found(path.read_text(encoding="utf-8"))]
    assert found == []


def test_the_check_sees_a_direct_call_and_not_an_executor_one():
    direct = "import os\nasync def f(p):\n    os.unlink(p)\n    open(p)\n"
    assert _found(direct) == [(3, "os.unlink"), (4, "open")]
    in_executor = "import os\nasync def f(loop, p):\n    await loop.run_in_executor(None, os.unlink, p)\n"
    assert _found(in_executor) == []
