#!/usr/bin/env python3
"""Static validation of the committed Lineuparr plugin runtime.

Runs in CI (and is safe to run locally) against ONLY the committed files under
Lineuparr/ plus README.md. It does NOT need Django, Dispatcharr, pytest, or the
local test suite (which is intentionally not committed), so it catches a
shipped-broken file before a user installs the plugin from GitHub.

Checks:
  1. Every Lineuparr/*.py byte-compiles.
  2. Every Lineuparr/*_lineup.json passes the checks an uploaded lineup gets
     (Lineuparr/lineup_library.py): a {CC}_{Provider}_lineup.json name with a
     two-letter country, valid JSON, a non-empty categories dict of lists, no
     duplicate channel names within a category, channels carry name + number,
     and the size and type limits.
  3. plugin.json: valid JSON, fields == [] (settings live in Plugin.fields),
     actions present, manifest version matches PLUGIN_VERSION in plugin.py,
     manifest field labels use BMP-only emoji.
  4. No em dashes (U+2014) anywhere in the committed runtime tree or README.

Exit code 0 = all checks passed, 1 = one or more failures (each printed).
"""
from __future__ import annotations

import importlib.util
import json
import py_compile
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
PLUGIN_DIR = ROOT / "Lineuparr"
EM_DASH = "\u2014"
PY_VERSION_RE = re.compile(r'PLUGIN_VERSION\s*=\s*"([^"]+)"')

errors: list[str] = []


def err(msg: str) -> None:
    errors.append(msg)


def check_python_compiles() -> None:
    for py in sorted(PLUGIN_DIR.glob("*.py")):
        try:
            py_compile.compile(str(py), doraise=True)
        except py_compile.PyCompileError as e:
            err(f"py_compile failed: {py.name}: {e}")


def _lineup_library():
    """Load Lineuparr/lineup_library.py by path: stdlib only, so no Django needed.

    Uploaded lineups are checked by the same functions at import time, so a
    rule changed in one place cannot drift from the other.
    """
    spec = importlib.util.spec_from_file_location(
        "lineuparr_lineup_library", PLUGIN_DIR / "lineup_library.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def check_lineups() -> None:
    files = sorted(PLUGIN_DIR.glob("*_lineup.json"))
    if not files:
        err("no *_lineup.json files found")
        return
    library = _lineup_library()
    for path in files:
        problem = library.validate_name(path.name)
        if problem:
            err(f"{path.name}: {problem}")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            err(f"{path.name}: invalid JSON: {e}")
            continue
        errors, _warnings = library.validate_data(data)
        for message in errors:
            err(f"{path.name}: {message}")


def check_manifest() -> None:
    pj = PLUGIN_DIR / "plugin.json"
    ppy = PLUGIN_DIR / "plugin.py"
    try:
        manifest = json.loads(pj.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        err(f"plugin.json: invalid JSON: {e}")
        return
    if manifest.get("fields") != []:
        err("plugin.json: 'fields' must be [] (settings live in Plugin.fields)")
    if not manifest.get("actions"):
        err("plugin.json: 'actions' is missing or empty")
    m = PY_VERSION_RE.search(ppy.read_text(encoding="utf-8"))
    if not m:
        err("plugin.py: PLUGIN_VERSION not found")
    elif manifest.get("version") != m.group(1):
        err(f"version drift: plugin.json={manifest.get('version')} plugin.py={m.group(1)}")
    for field in manifest.get("fields", []):
        for key in ("label", "button_label"):
            for chr_ in field.get(key, ""):
                if ord(chr_) > 0xFFFF:
                    err(f"plugin.json field {field.get('id')!r} {key}: non-BMP char U+{ord(chr_):04X}")


# Files vendored byte-identically from the workspace _shared/ source of truth.
# They are exempt from the em-dash ban because they are not this repository's
# text to edit: each is sha256-pinned by its own parity gate, so changing one
# character here would fail that gate instead. An intended change goes into the
# shared source and is re-vendored into every plugin that carries a copy.
VENDORED = {"matching_core.py", "notify_client.py", "usage_client.py"}


def check_no_em_dashes() -> None:
    targets = [p for p in (list(PLUGIN_DIR.glob("*.py")) + list(PLUGIN_DIR.glob("*.json")))
               if p.name not in VENDORED]
    readme = ROOT / "README.md"
    if readme.exists():
        targets.append(readme)
    for path in targets:
        if EM_DASH in path.read_text(encoding="utf-8"):
            err(f"{path.relative_to(ROOT)}: contains an em dash (U+2014)")


def main() -> int:
    check_python_compiles()
    check_lineups()
    check_manifest()
    check_no_em_dashes()
    if errors:
        print(f"VALIDATION FAILED ({len(errors)} issue(s)):")
        for e in errors:
            print(f"  - {e}")
        return 1
    print("Plugin validation passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
