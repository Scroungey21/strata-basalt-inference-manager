# FILE: tools/check_discipline.py
# WHAT: Checks every source file against architecture-rules.json and ARCHITECTURE.md; prints ERROR/WARN lines.
# ROLE: tools
# TALKS TO: nothing
"""Usage: python tools/check_discipline.py [--map]

Exit code 1 when any ERROR is found. --map prints one "path  WHAT" line per file.
Limits: Python files are parsed with ast; ui/index.html is checked for its
header only (its script functions are not measured). Roles come from the
"files" table because this project keeps a flat layout (see DECISIONS.md).
"""
from __future__ import annotations

# ===== 1. SETUP: imports, settings, connections, tools =====
import ast
import fnmatch
import json
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
RULES = json.loads((ROOT / "architecture-rules.json").read_text(encoding="utf-8"))
BANNERS = ["# ===== 1. SETUP", "# ===== 2. FUNCTIONS", "# ===== 3. RUN"]
HEADER_FIELDS = ("FILE", "WHAT", "ROLE", "TALKS TO")
SKIPPED_PREFIX = "_"  # one-off scratch scripts are not part of the project


# ===== 2. FUNCTIONS: reusable pieces, called by this file or others =====
def role_of(relative: str) -> str | None:
    for pattern, role in RULES["files"].items():
        if fnmatch.fnmatch(relative, pattern):
            return role
    return None


def read_header(lines: list[str]) -> dict[str, str]:
    header: dict[str, str] = {}
    for line in lines[:15]:
        match = re.match(r"\s*(?:#|<!--|//)\s*([A-Z][A-Z ]+):\s*(.*?)\s*(?:-->)?$", line)
        if match:
            header[match.group(1).strip()] = match.group(2)
    return header


def local_imports(tree: ast.AST, modules: set[str]) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in modules:
            found.add(node.module)
        elif isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names if alias.name in modules}
    return found


def check_python(path: pathlib.Path, relative: str, role: str, header: dict[str, str], modules: dict[str, str], report) -> None:
    source = path.read_text(encoding="utf-8")
    lines = source.splitlines()
    tree = ast.parse(source)
    declared = {x.strip().removesuffix(".py") for x in re.split(r"[,(]", header.get("TALKS TO", "")) if x.strip().endswith(".py")}
    actual = local_imports(tree, set(modules))
    if declared != actual:
        report("ERROR", relative, 1, f"TALKS TO lists {sorted(declared)} but the file imports {sorted(actual)}")
    for module in sorted(actual):
        if modules[module] not in RULES["roles"][role]["may_import"] and not RULES["roles"][role].get("relaxed"):
            report("ERROR", relative, 1, f"role '{role}' may not import {module} (role '{modules[module]}')")
    if RULES["roles"][role].get("relaxed"):
        return
    positions = [next((i for i, line in enumerate(lines) if line.startswith(banner)), -1) for banner in BANNERS]
    if -1 in positions or positions != sorted(positions):
        report("ERROR", relative, 1, "the three banners (SETUP, FUNCTIONS, RUN) are missing or out of order")
    if len(lines) > RULES["limits"]["file_lines"] and "WHY LONG" not in header:
        report("WARN", relative, 1, f"{len(lines)} lines, over the {RULES['limits']['file_lines']}-line cap without WHY LONG")
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            length = (node.end_lineno or node.lineno) - node.lineno
            above = lines[node.lineno - 2] if node.lineno > 1 else ""
            if length > RULES["limits"]["function_lines"] and "WHY LONG" not in above and "SPLIT" not in above:
                report("WARN", relative, node.lineno, f"{node.name} is {length} lines (cap {RULES['limits']['function_lines']})")


def check_map(sources: list[str], report) -> None:
    architecture = ROOT / "ARCHITECTURE.md"
    if not architecture.is_file():
        report("ERROR", "ARCHITECTURE.md", 1, "missing")
        return
    text = architecture.read_text(encoding="utf-8")
    for relative in sources:
        if f"`{relative}`" not in text:
            report("ERROR", "ARCHITECTURE.md", 1, f"does not list `{relative}`")
    for named in re.findall(r"`([\w./-]+\.(?:py|html|bat|json|md))`", text):
        if "<" not in named and not (ROOT / named).exists():
            report("ERROR", "ARCHITECTURE.md", 1, f"names `{named}`, which does not exist")


def main() -> int:
    findings: list[tuple[str, str, int, str]] = []
    report = lambda level, where, line, message: findings.append((level, where, line, message))
    files = [p for p in sorted(ROOT.rglob("*")) if p.suffix in {".py", ".html"} and p.is_file()
             and not p.name.startswith(SKIPPED_PREFIX) and "__pycache__" not in p.parts]
    modules = {p.stem: role_of(p.relative_to(ROOT).as_posix()) for p in files if p.suffix == ".py" and p.parent == ROOT}
    sources, rows = [], []
    for path in files:
        relative = path.relative_to(ROOT).as_posix()
        role = role_of(relative)
        if role is None:
            report("ERROR", relative, 1, "not assigned to a role in architecture-rules.json")
            continue
        sources.append(relative)
        header = read_header(path.read_text(encoding="utf-8").splitlines())
        rows.append(f"{relative:34} {header.get('WHAT', '(no WHAT)')}")
        for field in HEADER_FIELDS:
            if field not in header:
                report("ERROR", relative, 1, f"header lacks {field}")
        if header.get("ROLE") and header["ROLE"] != role:
            report("ERROR", relative, 1, f"header ROLE '{header['ROLE']}' differs from contract role '{role}'")
        words = re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])", path.stem)
        banned = [w for w in words if w.lower() in RULES["names"]["banned_words"]]
        if banned:
            report("ERROR", relative, 1, f"file name uses banned word(s) {banned}")
        if path.suffix == ".py":
            check_python(path, relative, role, header, modules, report)
    check_map(sources, report)
    if "--map" in sys.argv:
        print("\n".join(rows))
    for level, where, line, message in findings:
        print(f"{level} {where}:{line} {message}")
    errors = sum(1 for f in findings if f[0] == "ERROR")
    print(f"{errors} error(s), {len(findings) - errors} warning(s)")
    return 1 if errors else 0


# ===== 3. RUN: what executes when this file is used =====
if __name__ == "__main__":
    raise SystemExit(main())
