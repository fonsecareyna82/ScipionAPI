"""List the places in Scipion plugins that use a Set's file instead of the Set itself.

A Set's getFileName() makes the web runtime write a file copy of the whole Set; an image's or
movie's getFileName() is only the path of its data and is fine. Python has no types here, so each
call is classified by its receiver and its use:

  set      the receiver looks like a Set (input pointer of a plural, a name ending in Set, ...)
  item     it looks like one image, movie, volume, ... (a path: nothing to change)
  unsure   to read by hand

  reopen   the path opens a Set again (SetOfX(filename=...), loadSetFromDb, ...)
  text     the path goes into a command line, a file or a string
  report   inside a summary/methods/validate or a log line
  other    anything else

Sets opened from a path that does not come from getFileName() (SetOfX(filename=self._getPath(...)))
are listed too, as "open-by-path".

Usage: python scripts/find_set_filename_calls.py PLUGIN_DIR [PLUGIN_DIR ...] [--details OUT.tsv]
"""
from __future__ import annotations

import argparse
import ast
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

SET_NAME = re.compile(
    r"(?i)(set|movies|micrographs|mics|particles|parts|coords|coordinates|ctfs|volumes|vols|classes|"
    r"averages|avgs|tiltseries|tomograms|tomos|subtomograms|subtomos|images|imgs|landmarks|meshes|"
    r"models|sets)$")
ITEM_NAME = re.compile(
    r"(?i)(movie|mic|micrograph|img|image|particle|part|volume|vol|item|obj|ctf|coord|tomo|tomogram|"
    r"subtomo|ts|ti|tiltimage|mask|reference|ref|map|average|avg|half\d?|frame|gain|dark|"
    r"defects|model|cls|class\w*|rep|representative|mrc)\d*$")
SET_FACTORIES = re.compile(r"(SetOf\w+|^EMSet$|^Set$|\w*Set$|^setClass$|^SetClass$|^cls$|loadSetFromDb|"
                           r"^createSetObject$|^_loadSetFromDb$|readSetOf\w+)")
REPORT_FUNCTIONS = {"_summary", "_methods", "_validate", "_warnings", "_citations", "_summaryNormal",
                    "_summaryStreaming", "summary", "methods"}
LOG_CALLS = re.compile(r"^(print|info|debug|warning|error|_log\w*|log\w*|append)$")


def _lastName(node) -> str:
    """The identifier that names the receiver: self.inputMovies.get() -> inputMovies."""
    while True:
        if isinstance(node, ast.Call):
            node = node.func
            if isinstance(node, ast.Attribute) and node.attr in ("get", "getOutput", "getInput"):
                node = node.value
                continue
        if isinstance(node, ast.Attribute):
            if node.attr in ("get", "_getMapper"):
                node = node.value
                continue
            return node.attr
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Subscript):
            node = node.value
            continue
        return ""


def _callName(func) -> str:
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ""


ITEM_HINT = re.compile(r"(?i)(^(mic|mov|img|im|part|vol|ti|tilt|atom|as|pdb|struct|coord|ctf|tomo|subtomo|seq|file|m|v|p)"
                       r"[A-Z0-9_]?[a-z0-9]*$|struct|pdb|cif|atom)")
SET_CLASS = re.compile(r"(Set|Classes|^Class\dD$|^Class\w*$)")


def setness(receiver, className="") -> str:
    name = _lastName(receiver)
    if isinstance(receiver, ast.Name) and receiver.id == "self":
        return "set" if SET_CLASS.search(className) else ("item" if className else "unsure")
    bare = re.sub(r"^(self\.)?_?(input|output|in|out|new|old|my|the|all|selected|sub|full)", "", name,
                  flags=re.I) or name
    if SET_NAME.search(name) or SET_NAME.search(bare):
        return "set"
    if ITEM_NAME.search(bare) or ITEM_NAME.search(name) or ITEM_HINT.search(bare) or ITEM_HINT.search(name):
        return "item"
    return "unsure"


class Finder(ast.NodeVisitor):
    def __init__(self, path: Path, source: str):
        self.path = path
        self.source = source
        self.lines = source.splitlines()
        self.parents = {}
        self.functions = []
        self.classes = []
        self.found = []
        self.pathVariables = [{}]  # per function: variable -> index in found of the getFileName it holds

    def visit(self, node):
        for child in ast.iter_child_nodes(node):
            self.parents[child] = node
        return super().visit(node)

    def visit_FunctionDef(self, node):
        self.functions.append(node.name)
        self.pathVariables.append({})
        self.generic_visit(node)
        self.pathVariables.pop()
        self.functions.pop()

    def visit_ClassDef(self, node):
        self.classes.append(node.name)
        self.generic_visit(node)
        self.classes.pop()

    def visit_Assign(self, node):
        before = len(self.found)
        self.generic_visit(node)
        value = node.value
        if (len(node.targets) == 1 and isinstance(node.targets[0], ast.Name) and isinstance(value, ast.Call)
                and isinstance(value.func, ast.Attribute) and value.func.attr == "getFileName"):
            for index in range(before, len(self.found)):
                if self.found[index][0] == value.lineno and self.found[index][1] == "getFileName":
                    self.pathVariables[-1][node.targets[0].id] = index

    visit_AsyncFunctionDef = visit_FunctionDef

    def _line(self, node) -> str:
        return self.lines[node.lineno - 1].strip() if node.lineno <= len(self.lines) else ""

    def _use(self, call) -> str:
        if any(name in REPORT_FUNCTIONS for name in self.functions):
            return "report"
        node = call
        for _ in range(6):
            parent = self.parents.get(node)
            if parent is None:
                break
            if isinstance(parent, ast.keyword):
                owner = self.parents.get(parent)
                if parent.arg == "filename" or (isinstance(owner, ast.Call)
                                                and SET_FACTORIES.search(_callName(owner.func))):
                    return "reopen"
            if isinstance(parent, ast.Call):
                name = _callName(parent.func)
                if SET_FACTORIES.search(name) and node in parent.args:
                    return "reopen"
                if LOG_CALLS.match(name) and name != "append":
                    return "report"
                if name in ("format", "join", "replaceExt", "removeExt", "replaceBaseExt", "basename",
                            "dirname", "abspath", "relpath", "exists", "copyFile", "createLink",
                            "createAbsLink", "write", "runJob", "runProgram", "_runProgram"):
                    return "text"
            if isinstance(parent, (ast.JoinedStr, ast.FormattedValue)) or (
                    isinstance(parent, ast.BinOp) and isinstance(parent.op, (ast.Mod, ast.Add))):
                return "text"
            if isinstance(parent, (ast.stmt,)):
                break
            node = parent
        return "other"

    def visit_Call(self, node):
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "getFileName" and not node.args:
            receiver = func.value
            text = ast.get_source_segment(self.source, receiver) or _lastName(receiver)
            self.found.append((node.lineno, "getFileName", setness(receiver, self.classes[-1] if self.classes else ""),
                               self._use(node), text, self._line(node)))
        elif SET_FACTORIES.search(_callName(func)) and _callName(func) not in ("cls", "setClass"):
            for keyword in node.keywords:
                if keyword.arg != "filename":
                    continue
                held = (self.pathVariables[-1].get(keyword.value.id)
                        if isinstance(keyword.value, ast.Name) else None)
                if held is not None:
                    # fn = inputSet.getFileName(); SetOfX(filename=fn): one place, a reopen
                    row = self.found[held]
                    self.found[held] = row[:2] + ("set", "reopen") + row[4:]
                elif "getFileName" not in (ast.get_source_segment(self.source, keyword.value) or ""):
                    self.found.append((node.lineno, "open-by-path", "set", "reopen", _callName(func),
                                       self._line(node)))
        self.generic_visit(node)


def scan(pluginDir: Path):
    for path in sorted(pluginDir.rglob("*.py")):
        relative = path.relative_to(pluginDir)
        if any(part in ("tests", "test", "build", ".git", "site-packages") for part in relative.parts):
            continue
        source = path.read_text(encoding="utf-8", errors="replace")
        try:
            tree = ast.parse(source)
        except SyntaxError:
            continue
        finder = Finder(path, source)
        finder.visit(tree)
        for row in finder.found:
            yield (pluginDir.name, str(relative)) + row


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("plugins", nargs="+", type=Path)
    parser.add_argument("--details", type=Path, help="write every row here (tab separated)")
    args = parser.parse_args(argv)

    rows = [row for plugin in args.plugins for row in scan(plugin)]
    counts = defaultdict(Counter)
    for plugin, _, _, kind, isSet, use, _, _ in rows:
        if kind == "open-by-path":
            counts[plugin]["open-by-path"] += 1
        else:
            counts[plugin][isSet] += 1
            if isSet == "set":
                counts[plugin]["set:" + use] += 1

    columns = ["set", "set:reopen", "set:text", "set:report", "set:other", "open-by-path", "unsure", "item"]
    print("%-28s" % "plugin" + "".join("%13s" % column for column in columns))
    for plugin in sorted(counts, key=lambda name: -counts[name]["set"] - counts[name]["open-by-path"]):
        print("%-28s" % plugin + "".join("%13d" % counts[plugin][column] for column in columns))

    if args.details:
        with args.details.open("w", encoding="utf-8") as out:
            out.write("plugin\tfile:line\tkind\tset?\tuse\treceiver\tcode\n")
            for plugin, fileName, line, kind, isSet, use, receiver, code in rows:
                out.write("%s\t%s:%d\t%s\t%s\t%s\t%s\t%s\n"
                          % (plugin, fileName, line, kind, isSet, use, receiver.replace("\t", " "), code))
    return 0


if __name__ == "__main__":
    sys.exit(main())
