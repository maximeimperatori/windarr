#!/usr/bin/env -S python3 -IB
"""Undefined global names in windarr (or the file given): what pyflakes would catch, from the
standard library only. A name set at runtime, like __file__, shows up too and is fine.
  tests/namecheck.py [FILE]"""
import builtins, os, symtable, sys
path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "windarr")
src = open(path).read()
top = symtable.symtable(src, path, "exec")
defined = {s.get_name() for s in top.get_symbols() if s.is_assigned() or s.is_imported() or s.is_namespace()}
bad = set()
def walk(t):
    for s in t.get_symbols():
        if s.is_referenced() and (s.is_global() and not s.is_declared_global() or (t is top and not s.is_assigned())):
            n = s.get_name()
            if n not in defined and not hasattr(builtins, n):
                bad.add((t.get_name(), t.get_lineno(), n))
    for c in t.get_children():
        walk(c)
walk(top)
print("\n".join(f"undefined {n!r} in {f} (line {l})" for f, l, n in sorted(bad)) or "no undefined names")
