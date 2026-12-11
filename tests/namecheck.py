#!/usr/bin/env -S python3 -IB
"""Name check for the windarr package (or the folder given), from the standard library only and
without importing anything: undefined global names in each module (what pyflakes would catch), and
`sibling.name` references to a windarr module that doesn't define `name`. Without a folder, the
example scripts that stand alone (examples/*.py) too. Exit code 1 when it finds any.
  tests/namecheck.py [PACKAGE_DIR]"""
import ast, builtins, os, symtable, sys
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
root = sys.argv[1] if len(sys.argv) > 1 else os.path.join(REPO, "src", "windarr")
files = {}
for dp, _, fs in os.walk(root):
    for f in fs:
        if f.endswith(".py"):
            rel = os.path.relpath(os.path.join(dp, f), root)[:-3].replace(os.sep, ".")
            files[rel.removesuffix(".__init__").removesuffix("__init__") or "."] = os.path.join(dp, f)
if len(sys.argv) <= 1:                 # (the stand-alone example scripts: no package around them)
    ex = os.path.join(REPO, "examples")
    for f in sorted(os.listdir(ex)) if os.path.isdir(ex) else []:
        if f.endswith(".py"):
            files["examples:" + f[:-3]] = os.path.join(ex, f)


def top_names(tree):
    out = set()
    for n in tree.body:
        if isinstance(n, (ast.FunctionDef, ast.ClassDef)):
            out.add(n.name)
        elif isinstance(n, (ast.Assign, ast.AnnAssign)):
            out |= {t.id for t in (n.targets if isinstance(n, ast.Assign) else [n.target]) if isinstance(t, ast.Name)}
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            out |= {(x.asname or x.name).split(".")[0] for x in n.names}
    return out


trees = {m: ast.parse(open(p).read()) for m, p in files.items()}
tops = {m: top_names(t) for m, t in trees.items()}
MODULE_NAMES = {"__file__", "__cached__", "__loader__", "__package__", "__path__", "__spec__"}   # set at import
problems = []
for mod, path in sorted(files.items()):
    src = open(path).read()
    top = symtable.symtable(src, path, "exec")
    defined = {s.get_name() for s in top.get_symbols() if s.is_assigned() or s.is_imported() or s.is_namespace()}

    def walk(t):
        for s in t.get_symbols():
            if s.is_referenced() and (s.is_global() and not s.is_declared_global() or (t is top and not s.is_assigned())):
                n = s.get_name()
                if n not in defined and n not in MODULE_NAMES and not hasattr(builtins, n):
                    problems.append(f"{path}: undefined {n!r} in {t.get_name()} (line {t.get_lineno()})")
        for c in t.get_children():
            walk(c)
    walk(top)
    # `from . import x` / `from .. import x`: x is a windarr module; each x.name must exist in it
    here = mod.rsplit(".", 1)[0] if "." in mod and not path.endswith("__init__.py") else (mod if path.endswith("__init__.py") and mod != "." else "")
    sibs = {}
    for n in ast.walk(trees[mod]):
        if isinstance(n, ast.ImportFrom) and n.level:
            pkg = here
            for _ in range(n.level - 1):
                pkg = pkg.rsplit(".", 1)[0] if "." in pkg else ""
            for x in n.names:
                target = ".".join(p for p in (pkg, n.module, x.name) if p)
                if target in tops:
                    sibs[x.asname or x.name] = target
    for n in ast.walk(trees[mod]):
        if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id in sibs:
            if n.attr not in tops[sibs[n.value.id]]:
                problems.append(f"{path}:{n.lineno}: {n.value.id}.{n.attr} isn't defined in {sibs[n.value.id]}")
print("\n".join(problems) or "no undefined names")
sys.exit(1 if problems else 0)
