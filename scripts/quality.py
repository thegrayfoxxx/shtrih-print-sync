"""Информационный отчёт по Python-коду. Запускать из корня проекта."""

import argparse
import ast
import io
import json
import subprocess
import tarfile
import tokenize
from pathlib import Path

LIMITS = {"lines": 80, "depth": 4, "complexity": 12}
WINDOW = 15
FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef)
BRANCH = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.IfExp, ast.ExceptHandler)


def sources(revision):
    if revision is None:
        for folder in ("src", "tests"):
            for path in sorted(Path(folder).rglob("*.py")):
                yield path.as_posix(), path.read_text(encoding="utf-8-sig")
        return
    commit = subprocess.check_output(
        ["git", "rev-parse", "--verify", "--end-of-options", revision + "^{commit}"],
        text=True,
    ).strip()
    archive = subprocess.check_output(["git", "archive", commit, "src", "tests"])
    with tarfile.open(fileobj=io.BytesIO(archive)) as files:
        for entry in files:
            if entry.isfile() and entry.name.endswith(".py"):
                stream = files.extractfile(entry)
                assert stream is not None
                yield entry.name, stream.read().decode("utf-8-sig")


def logic(node, depth=0):
    """Вернуть число развилок и максимальную глубину без вложенных функций."""
    if isinstance(node, (*FUNCTION, ast.ClassDef, ast.Lambda)):
        return 0, depth
    branches = 0
    if isinstance(node, BRANCH):
        branches = 1
        depth += 1
    elif isinstance(node, ast.Match):
        branches = len(node.cases) - 1
        depth += 1
    elif isinstance(node, ast.BoolOp):
        branches = len(node.values) - 1
    elif isinstance(node, ast.comprehension):
        branches = 1 + len(node.ifs)
    maximum = depth
    for child in ast.iter_child_nodes(node):
        # elif находится на том же уровне, что и if.
        same_level = (
            isinstance(node, ast.If)
            and isinstance(child, ast.If)
            and child.col_offset == node.col_offset
        )
        count, level = logic(child, depth - int(same_level))
        branches += count
        maximum = max(maximum, level)
    return branches, maximum


def functions(tree, scope=""):
    for node in ast.iter_child_nodes(tree):
        name = scope
        if isinstance(node, (*FUNCTION, ast.ClassDef)):
            name = f"{scope}.{node.name}" if scope else node.name
            if isinstance(node, FUNCTION):
                yield name, node
        yield from functions(node, name)


def kind(node):
    for decorator in node.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        if ast.unparse(target) in {"fixture", "pytest.fixture"}:
            return "fixture"
    if any(
        isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and call.func.attr in {"addWidget", "addLayout", "addRow"}
        for call in ast.walk(node)
    ):
        return "form"
    return "code"


def content(text):
    """Физические строки с кодом; комментарии и одиночные скобки не участвуют."""
    lines = {}
    for token in tokenize.generate_tokens(io.StringIO(text).readline):
        if token.type in (tokenize.NAME, tokenize.NUMBER, tokenize.STRING, tokenize.OP):
            lines.setdefault(token.start[0], []).append(token.string)
    return {
        number: tuple(tokens)
        for number, tokens in lines.items()
        if any(value not in "(){}[],:" for value in tokens)
        and not all(value.startswith(("'", '"')) for value in tokens)
    }


def duplicates(blocks):
    seen = {}
    for symbol, block in blocks:
        values = list(block.values())
        numbers = list(block)
        start = 0
        while start + WINDOW <= len(values):
            key = tuple(values[start : start + WINDOW])
            previous = seen.setdefault(key, (symbol, values, numbers, start))
            other, old, positions, index = previous
            if old is values and start - index < WINDOW:
                start += 1
                continue
            size = WINDOW
            while (
                index + size < len(old)
                and start + size < len(values)
                and (old is not values or index + size < start)
                and old[index + size] == values[start + size]
            ):
                size += 1
            yield {
                "first": f"{other}:{positions[index]}",
                "second": f"{symbol}:{numbers[start]}",
                "lines": size,
            }
            start += size


def measure(files):
    result = {}
    blocks = []
    for path, text in sorted(files):
        lines = text.splitlines()
        tokens = content(text)
        owners = {}
        for name, node in functions(ast.parse(text, filename=path)):
            symbol = f"{path}:{name}"
            start, end = node.lineno, node.end_lineno
            if symbol in result:
                symbol += f"@{start}"
            decisions = [logic(statement) for statement in node.body]
            result[symbol] = {
                "line": start,
                "kind": kind(node),
                "lines": sum(bool(line.strip()) for line in lines[start - 1 : end]),
                "complexity": 1 + sum(count for count, _ in decisions),
                "depth": max(level for _, level in decisions),
            }
            for number in range(start, end + 1):
                owners[number] = symbol
        previous = None
        for number, value in tokens.items():
            owner = owners.get(number, f"{path}:<module>")
            if owner != previous:
                blocks.append((owner, {}))
                previous = owner
            blocks[-1][1][number] = value
    return {"functions": result, "duplicates": list(duplicates(blocks))}


def report(revision):
    files = list(sources(revision))
    return {
        group: measure(
            (path, text)
            for path, text in files
            if path.startswith(group + "/")
            and not path.endswith(("_rc.py", "_generated.py"))
        )
        for group in ("src", "tests")
    }


def summary(group, current, base):
    functions = current["functions"]
    old = base["functions"] if base else {}
    print(
        f"\n{group}: {len(old)} -> {len(functions)} functions"
        if base
        else f"\n{group}: {len(functions)} functions"
    )
    for metric, limit in LIMITS.items():
        high = {key: item for key, item in functions.items() if item[metric] > limit}
        before = sum(item[metric] > limit for item in old.values())
        print(
            f"{metric} > {limit}: {before} -> {len(high)}"
            if base
            else f"{metric} > {limit}: {len(high)}"
        )
        for symbol, item in sorted(high.items(), key=lambda pair: -pair[1][metric]):
            prior = old.get(symbol, {}).get(metric, 0)
            if item[metric] > prior:
                print(
                    f"  {item['kind']} {symbol}:{item['line']} {prior or '-'} -> {item[metric]}"
                )
    copies = current["duplicates"]
    count = len(base["duplicates"]) if base else 0
    print(
        f"duplicates: {count} -> {len(copies)}"
        if base
        else f"duplicates: {len(copies)}"
    )
    for match in copies:
        print(f"  {match['lines']} lines: {match['first']} / {match['second']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", help="Базовый коммит Git")
    parser.add_argument("--json", action="store_true", help="Все функции и совпадения")
    args = parser.parse_args()
    current = report(None)
    base = report(args.base) if args.base else None
    if args.json:
        print(
            json.dumps(
                {"base": base, "current": current} if base else current, sort_keys=True
            )
        )
    else:
        for group, data in current.items():
            summary(group, data, base[group] if base else None)


if __name__ == "__main__":
    main()
