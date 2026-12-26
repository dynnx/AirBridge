"""Collect the texts of the app for translators.

    python scripts/extract_texts.py                 write airbridge/locales/template.json
    python scripts/extract_texts.py --update de     add new texts to de.json, drop unused ones
    python scripts/extract_texts.py --check         only report problems (exit code 1 if any)
"""
from __future__ import annotations

import argparse
import ast
import json
import sys
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from airbridge import text  # noqa: E402


def _constants(node: ast.AST) -> Optional[List[str]]:
    """The texts an argument can be, or None if it isn't written out in the code."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.IfExp):
        first, second = _constants(node.body), _constants(node.orelse)
        return None if first is None or second is None else first + second
    return None


def find(source: str) -> Iterator[Tuple[int, Optional[List[str]]]]:
    """(line, texts) of every tr(...) call; texts is None where they can't be collected."""
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
        if name == "tr":
            yield node.lineno, _constants(node.args[0])


def collect(folder: Path) -> Tuple[List[str], List[str]]:
    """(texts sorted, problems)"""
    texts, problems = set(), []
    for path in sorted(folder.rglob("*.py")):
        if path == folder / "text.py":
            continue
        for line, found in find(path.read_text(encoding="utf-8-sig")):
            if found is None:
                problems.append(f"{path.relative_to(folder.parent)}:{line}: tr() needs the text itself")
            else:
                texts.update(found)
    return sorted(texts), problems


def problems_of(translation: Dict[str, str]) -> List[str]:
    return [f"different {{placeholders}}: {english!r}" for english, other in translation.items()
            if other and text.placeholders(other) != text.placeholders(english)]


def write(path: Path, data: Dict[str, str]) -> None:
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--update", metavar="CODE")
    parser.add_argument("--check", action="store_true")
    options = parser.parse_args(argv)
    texts, problems = collect(ROOT / "airbridge")
    if options.update:
        path = text.LOCALES / f"{options.update}.json"
        old = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
        write(path, {key: old.get(key, "") for key in texts})
    elif not options.check:
        write(text.LOCALES / f"{text.TEMPLATE}.json", {key: "" for key in texts})
    for path in sorted(text.LOCALES.glob("*.json")):
        translation = json.loads(path.read_text(encoding="utf-8-sig"))
        problems += [f"{path.name}: {problem}" for problem in problems_of(translation)]
        if path.stem != text.TEMPLATE:
            done = sum(1 for key in texts if translation.get(key))
            print(f"{path.name}: {done} of {len(texts)} translated")
    print(f"{len(texts)} texts")
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
