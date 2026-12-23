"""Every name a module uses exists in it. Branches for another system never run here, so nothing else would tell."""

import builtins
from pathlib import Path
import symtable
import unittest

ROOT = Path(__file__).resolve().parents[1]
GIVEN = {*dir(builtins), "__file__", "__path__"}


def tables(table):
    yield table
    for child in table.get_children():
        yield from tables(child)


def undefined(source, name="<source>"):
    every = list(tables(symtable.symtable(source, name, "exec")))
    known = {symbol.get_name() for symbol in every[0].get_symbols()
             if symbol.is_assigned() or symbol.is_imported() or symbol.is_namespace()}
    known |= {symbol.get_name() for table in every for symbol in table.get_symbols()
              if symbol.is_declared_global() and symbol.is_assigned()}
    return sorted({symbol.get_name() for table in every for symbol in table.get_symbols()
                   if symbol.is_referenced() and symbol.is_global()} - known - GIVEN)


class NamesTest(unittest.TestCase):
    def test_every_name_exists(self):
        files = [path for pattern in ("studioworkflow/**/*.py", "tests/*.py", "tc/*/*.py")
                 for path in ROOT.glob(pattern)]
        self.assertGreater(len(files), 100)
        for path in files:
            with self.subTest(path=path.relative_to(ROOT).as_posix()):
                self.assertEqual(undefined(path.read_text(encoding="utf-8"), str(path)), [])

    def test_an_import_moved_into_one_function_is_missed_in_another(self):
        self.assertEqual(undefined("def one():\n    import platform\n    return platform.machine()\n"
                                   "def two():\n    return platform.libc_ver()\n"), ["platform"])

    def test_names_of_other_scopes(self):
        self.assertEqual(undefined("""
import os
class A:
    size = 1
    def f(self):
        return __class__, os.name
def g(x):
    global late
    late = x
    return [y for y in x], lambda z: z + x
def h():
    try:
        return late
    except ValueError as error:
        return error
"""), [])


if __name__ == "__main__":
    unittest.main()
