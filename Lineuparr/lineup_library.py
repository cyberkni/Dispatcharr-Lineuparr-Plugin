"""Uploaded lineups: where they live, how they are checked, and how a setting finds one.

Dispatcharr 0.34 gives a plugin a ``file`` settings field. Choosing a file posts
it to Dispatcharr, which writes it to ``<data_dir>/_uploads/<field id>/`` and
puts that path in the setting. That folder belongs to Dispatcharr and holds one
file per field (every upload deletes the one before it), so it is only a staging
area. Importing copies the file into this plugin's own library,
``<data_dir>/lineups/``, which survives plugin updates and never mixes with the
lineups shipped in the code folder.

The Lineup File setting tells the two apart by value: a shipped lineup is its
bare filename, as it always was, and an uploaded one is ``user/<filename>``. A
``/`` never occurs in a shipped value, so a shipped and an uploaded lineup with
the same filename are both selectable and never confused.

The filename is enforced, not repaired: ``{CC}_{Provider}_lineup.json`` with
exactly two capital letters for the country, because the country code in the
name is what the country filter and the logo lookup read. A name the runtime
parser would not read as a country would import cleanly and then run with no
country filter at all.

Stdlib only and free of Dispatcharr imports, so CI's static validator loads it
by path and checks shipped lineups with the same rules uploads get.
"""
from __future__ import annotations

import json
import os
import re
import tempfile

USER_PREFIX = "user/"
LIBRARY_SUBDIR = "lineups"
UPLOAD_FIELD_ID = "lineup_upload"
UPLOADS_SUBDIR = "_uploads"

# Measured 2026-12: the largest shipped lineup is 141 KB and 508 channels, and
# the longest channel or category name is 45 characters.
MAX_BYTES = 2 * 1024 * 1024
MAX_CHANNELS = 5000
MAX_NAME_CHARS = 200
MAX_FILENAME_CHARS = 120

# Exactly two capital letters, then a provider part that is safe as a filename.
# Underscores are allowed in the provider part because shipped lineups use them
# (UK_SkyTV_ENG_full_lineup.json).
NAME_RE = re.compile(r"^([A-Z]{2})_([A-Za-z0-9][A-Za-z0-9._-]*)_lineup\.json$")

NAMING_HELP = (
    "Lineup files must be named {CC}_{Provider}_lineup.json, for example "
    "US_MyProvider_lineup.json: a two-letter country code in capitals, an "
    "underscore, the provider name (letters, digits, hyphens, dots and "
    "underscores), then _lineup.json. The country code is what keeps streams "
    "from other countries off these channels. Rename the file and upload it again."
)

# BOM and zero-width characters that survive str.strip() and break json.loads.
_INVISIBLE_CHARS = "\ufeff\u200b\u200c\u200d\u2060"


class LineupError(ValueError):
    """A lineup could not be imported, resolved or deleted. The text is for the user."""


# --------------------------------------------------------------------------- #
# Setting values
# --------------------------------------------------------------------------- #
def is_user_value(value):
    return isinstance(value, str) and value.startswith(USER_PREFIX)


def user_value(filename):
    return USER_PREFIX + filename


def basename(value):
    """The lineup's filename, without the ``user/`` prefix an uploaded one carries."""
    value = value or ""
    return value[len(USER_PREFIX):] if is_user_value(value) else value


# --------------------------------------------------------------------------- #
# Directories
# --------------------------------------------------------------------------- #
def library_dir(data_dir):
    return os.path.join(data_dir, LIBRARY_SUBDIR)


def staging_dir(data_dir):
    """Where Dispatcharr writes an upload for the lineup_upload field."""
    return os.path.join(data_dir, UPLOADS_SUBDIR, UPLOAD_FIELD_ID)


def _inside(path, root):
    """True when the real path of ``path`` is strictly inside the real ``root``."""
    real_root = os.path.realpath(root)
    real = os.path.realpath(path)
    return real != real_root and real.startswith(real_root + os.sep)


def _safe_library(data_dir, create=False):
    """The library folder, refusing a symlink in its place."""
    lib = library_dir(data_dir)
    if os.path.islink(lib):
        raise LineupError(f"The lineup library {lib} is a symlink, which is not allowed.")
    if create:
        os.makedirs(lib, mode=0o755, exist_ok=True)
    return lib


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #
def validate_name(filename):
    """None when ``filename`` is an acceptable lineup name, else the reason."""
    if not isinstance(filename, str) or not filename:
        return "The file has no name. " + NAMING_HELP
    if len(filename) > MAX_FILENAME_CHARS:
        return f"'{filename}' is longer than {MAX_FILENAME_CHARS} characters."
    if not NAME_RE.match(filename):
        return f"'{filename}' is not a valid lineup filename. " + NAMING_HELP
    return None


def validate_data(data, limits=True):
    """Check a parsed lineup. Returns ``(errors, warnings)``, each a list of strings.

    The structural rules are the ones CI applies to shipped lineups: a non-empty
    ``categories`` object of lists, every channel an object with a ``name`` and a
    ``number``, and no name twice in one category. ``limits`` adds the bounds an
    upload gets: channel count, name lengths and value types.
    """
    errors, warnings = [], []
    if not isinstance(data, dict):
        return ["The file must hold a JSON object, with a 'categories' key."], warnings
    cats = data.get("categories")
    if not isinstance(cats, dict) or not cats:
        return ["missing or empty 'categories' object"], warnings

    total = 0
    for cat_name, channels in cats.items():
        if limits and len(cat_name) > MAX_NAME_CHARS:
            errors.append(f"category name longer than {MAX_NAME_CHARS} characters: {cat_name[:40]!r}...")
        if not isinstance(channels, list):
            errors.append(f"category '{cat_name}' must be a list")
            continue
        if not channels:
            warnings.append(f"category '{cat_name}' has no channels")
        seen = {}
        for i, ch in enumerate(channels):
            total += 1
            if not isinstance(ch, dict):
                errors.append(f"{cat_name}[{i}] is not an object")
                continue
            name = ch.get("name")
            if not name:
                errors.append(f"{cat_name}[{i}] missing 'name'")
            elif limits and not isinstance(name, str):
                errors.append(f"{cat_name}[{i}] 'name' must be text")
            elif limits and len(name) > MAX_NAME_CHARS:
                errors.append(f"{cat_name}[{i}] name longer than {MAX_NAME_CHARS} characters")
            if "number" not in ch:
                errors.append(f"channel '{name}' in '{cat_name}' missing 'number'")
            elif limits:
                number = ch["number"]
                if isinstance(number, bool) or not isinstance(number, (int, str, type(None))):
                    errors.append(f"channel '{name}' in '{cat_name}': 'number' must be a whole number, text or null")
            if limits and "aliases" in ch:
                aliases = ch["aliases"]
                ok = isinstance(aliases, str) or (
                    isinstance(aliases, list) and all(isinstance(a, str) for a in aliases))
                if not ok:
                    errors.append(f"channel '{name}' in '{cat_name}': 'aliases' must be text or a list of text")
            if isinstance(name, str) and name:
                seen[name] = seen.get(name, 0) + 1
        dups = [f"{n!r} x{c}" for n, c in seen.items() if c > 1]
        if dups:
            errors.append(f"duplicate names in '{cat_name}': {', '.join(dups)}")

    if limits and total > MAX_CHANNELS:
        errors.append(f"{total} channels is more than the limit of {MAX_CHANNELS}")
    if total == 0:
        errors.append("the lineup has no channels")
    if limits:
        for key in ("package", "date", "description", "source"):
            if key in data and not isinstance(data[key], str):
                errors.append(f"'{key}' must be text")
    return errors, warnings


def parse_bytes(raw):
    """Decode and parse an uploaded lineup. Raises LineupError with a readable reason."""
    if len(raw) > MAX_BYTES:
        raise LineupError(f"The file is {len(raw)} bytes; the limit is {MAX_BYTES}.")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise LineupError(f"The file is not UTF-8 text: {exc}") from None
    text = text.strip().strip(_INVISIBLE_CHARS).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise LineupError(f"The file is not valid JSON: {exc}") from None


def summarize(data):
    cats = data.get("categories") or {}
    return {
        "package": data.get("package", ""),
        "date": data.get("date", ""),
        "categories": len(cats),
        "channels": sum(len(v) for v in cats.values() if isinstance(v, list)),
    }


# --------------------------------------------------------------------------- #
# Listing and resolving
# --------------------------------------------------------------------------- #
def list_user_lineups(data_dir):
    """``[(filename, path)]`` for every valid-named lineup in the library, sorted."""
    if not data_dir:
        return []
    lib = library_dir(data_dir)
    if os.path.islink(lib) or not os.path.isdir(lib):
        return []
    out = []
    for name in sorted(os.listdir(lib)):
        path = os.path.join(lib, name)
        if NAME_RE.match(name) and os.path.isfile(path) and not os.path.islink(path):
            out.append((name, path))
    return out


def resolve(value, code_dir, data_dir):
    """The file a Lineup File setting names. Raises LineupError if it cannot be named safely.

    A ``user/`` value resolves inside the library and anything else inside the
    code folder; either way the real path must stay inside its own root, so no
    value can reach a file outside them. The file need not exist.
    """
    if not value or not isinstance(value, str):
        raise LineupError("No lineup file is selected.")
    if is_user_value(value):
        if not data_dir:
            raise LineupError(
                f"'{value}' is an uploaded lineup, but the plugin data folder is not "
                "available (uploads need Dispatcharr 0.34 or newer).")
        name = basename(value)
        root = library_dir(data_dir)
    else:
        name = value
        root = code_dir
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        raise LineupError(f"Lineup file path escapes its folder: {value}")
    path = os.path.join(root, name)
    if not _inside(path, root):
        raise LineupError(f"Lineup file path escapes its folder: {value}")
    return path


# --------------------------------------------------------------------------- #
# Import and delete
# --------------------------------------------------------------------------- #
def _atomic_write(path, raw):
    directory = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(prefix=".import-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def import_upload(src_path, data_dir):
    """Check the staged upload at ``src_path`` and copy it into the library.

    Returns a dict: ``value`` (the setting value to pick), ``filename``,
    ``replaced`` (an earlier upload had this name), ``warnings`` and the
    ``summary`` counts. Raises LineupError, and writes nothing, when the file is
    refused.
    """
    if not data_dir:
        raise LineupError("Uploads need the plugin data folder, which Dispatcharr 0.34 or newer provides.")
    if not src_path or not isinstance(src_path, str):
        raise LineupError("No file has been uploaded. Choose a file in Upload Lineup File, press Save, then import.")
    stage = staging_dir(data_dir)
    if os.path.islink(src_path) or not _inside(src_path, stage):
        raise LineupError("The uploaded file is not in this plugin's upload folder. Upload it again.")
    if not os.path.isfile(src_path):
        raise LineupError("The uploaded file is no longer there. Upload it again and press Save.")

    filename = os.path.basename(src_path)
    problem = validate_name(filename)
    if problem:
        raise LineupError(problem)

    size = os.path.getsize(src_path)
    if size > MAX_BYTES:
        raise LineupError(f"The file is {size} bytes; the limit is {MAX_BYTES}.")
    with open(src_path, "rb") as handle:
        raw = handle.read(MAX_BYTES + 1)
    data = parse_bytes(raw)
    errors, warnings = validate_data(data)
    if errors:
        shown = errors[:10]
        more = f"\n...and {len(errors) - 10} more" if len(errors) > 10 else ""
        raise LineupError("The lineup was not imported:\n- " + "\n- ".join(shown) + more)

    lib = _safe_library(data_dir, create=True)
    dest = os.path.join(lib, filename)
    if os.path.islink(dest):
        raise LineupError(f"{dest} is a symlink, which is not allowed.")
    replaced = os.path.exists(dest)
    _atomic_write(dest, raw)
    return {
        "value": user_value(filename),
        "filename": filename,
        "path": dest,
        "replaced": replaced,
        "warnings": warnings,
        "summary": summarize(data),
    }


def delete_user_lineup(value, data_dir):
    """Delete the uploaded lineup a setting value names. Returns the deleted path."""
    if not is_user_value(value):
        raise LineupError(
            "The selected lineup is a shipped lineup, which cannot be deleted. "
            "Select an uploaded lineup (marked 'uploaded') first.")
    path = resolve(value, code_dir="", data_dir=data_dir)
    _safe_library(data_dir)
    if os.path.islink(path):
        raise LineupError(f"{path} is a symlink, which is not allowed.")
    if not os.path.isfile(path):
        raise LineupError(f"The uploaded lineup '{basename(value)}' does not exist.")
    os.remove(path)
    return path
