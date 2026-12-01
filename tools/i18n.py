#!/usr/bin/env python3
"""Mosaic's UI translations: gettext ``.po`` files compiled to Qt ``.qm``.

The translations live in ``src/translations/`` as one ``<code>.po`` per
language (plain text, editable by hand or in Poedit / Lokalize / Weblate),
next to ``mosaic.pot``, the template with every string the UI shows. The app
loads the compiled ``mosaic_<code>.qm`` (see ``src/gui_qt/i18n.py``); both
the ``.po`` and the ``.qm`` are committed. See ``src/translations/README.md``.

How Qt's strings map onto ``.po``:

* ``msgctxt`` is the Qt context -- the class whose ``self.tr()`` shows the
  string. A disambiguation comment (``tr(text, comment)``) is appended
  after a ``|``: ``msgctxt "MainWindow|menu"``.
* ``msgid`` is the English text exactly as in the code, placeholders and
  all; ``{0}``, ``{1}``... must appear in the translation too (in any order).
* A plural string (``self.tr("%n mod(s)", "", n)``) has ``msgid_plural``
  and one ``msgstr[i]`` per plural form of the language (see the file's
  ``Plural-Forms`` header); ``%n`` is the number.
* An entry flagged ``#, fuzzy`` or with an empty ``msgstr`` isn't compiled:
  the English text shows instead.

Commands (run from the repo root with the venv's Python)::

    python tools/i18n.py update              # code changed: refresh .pot + every .po
    python tools/i18n.py compile             # .po edited: rebuild the .qm files
    python tools/i18n.py new sv              # start a new language from the template
    python tools/i18n.py todo de [--new-since v1.16.0]
    python tools/i18n.py seed seed.json      # {context: {source: {code: text}}}
    python tools/i18n.py import-amethyst     # one-off, see cmd_import_amethyst
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
import tarfile
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src"
TRANSLATIONS = SRC / "translations"
TEMPLATE = TRANSLATIONS / "mosaic.pot"
QM_PREFIX = "mosaic_"
AMETHYST = Path.home() / ".config" / "MosaicModManager" / "languages"

# gettext Plural-Forms per language. The number of forms must match Qt's own
# rule for the language (lrelease decides which form a number takes).
PLURAL_FORMS = {
    "cs": "nplurals=3; plural=(n==1) ? 0 : (n>=2 && n<=4) ? 1 : 2;",
    "fr": "nplurals=2; plural=(n > 1);",
    "pt_BR": "nplurals=2; plural=(n > 1);",
    "ja": "nplurals=1; plural=0;",
    "zh": "nplurals=1; plural=0;",
    "pl": "nplurals=3; plural=(n==1 ? 0 : n%10>=2 && n%10<=4 && (n%100<10 || n%100>=20) "
          "? 1 : 2);",
    "ru": "nplurals=3; plural=(n%10==1 && n%100!=11 ? 0 : n%10>=2 && n%10<=4 && "
          "(n%100<10 || n%100>=20) ? 1 : 2);",
}
DEFAULT_PLURAL = "nplurals=2; plural=(n != 1);"
# {0}, {1}…, with any format spec ({0:.1f}): the spec matters to .format() too.
PLACEHOLDER = re.compile(r"\{\d+(?::[^}]*)?\}")


@dataclass
class Entry:
    context: str
    msgid: str
    comment: str = ""                      # Qt disambiguation
    plural: "str | None" = None            # msgid_plural
    msgstr: "list[str]" = field(default_factory=lambda: [""])
    locations: "list[str]" = field(default_factory=list)
    flags: "set[str]" = field(default_factory=set)
    notes: "list[str]" = field(default_factory=list)   # "# " translator comments

    @property
    def key(self) -> "tuple[str, str, str]":
        return (self.context, self.msgid, self.comment)

    @property
    def translated(self) -> bool:
        return "fuzzy" not in self.flags and all(self.msgstr) and bool(self.msgstr)


def nplurals(code: str) -> int:
    return int(re.search(r"nplurals=(\d+)", PLURAL_FORMS.get(code, DEFAULT_PLURAL)).group(1))


# -- .po reading and writing ----------------------------------------------------------

def _unquote(s: str) -> str:
    s = s.strip()
    if not (s.startswith('"') and s.endswith('"')):
        raise ValueError(f"not a quoted string: {s!r}")
    out, i, body = [], 0, s[1:-1]
    while i < len(body):
        c = body[i]
        if c == "\\" and i + 1 < len(body):
            nxt = body[i + 1]
            out.append({"n": "\n", "t": "\t", '"': '"', "\\": "\\"}.get(nxt, nxt))
            i += 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _quote(keyword: str, text: str) -> str:
    def esc(s: str) -> str:
        return s.replace("\\", "\\\\").replace('"', '\\"').replace("\t", "\\t").replace("\n", "\\n")
    if "\n" not in text.rstrip("\n"):
        return f'{keyword} "{esc(text)}"'
    parts = text.split("\n")
    lines = [p + "\n" for p in parts[:-1]] + ([parts[-1]] if parts[-1] else [])
    return f'{keyword} ""\n' + "\n".join(f'"{esc(p)}"' for p in lines)


def read_po(path: Path) -> "tuple[dict[str, str], list[Entry]]":
    """``(header fields, entries)``; obsolete (``#~``) entries are skipped."""
    header: "dict[str, str]" = {}
    entries: "list[Entry]" = []
    cur: "dict" = {}
    last = None

    def flush():
        nonlocal cur, last
        if "msgid" in cur:
            ctx = cur.get("msgctxt", "")
            context, _, comment = ctx.partition("|")
            strs = [cur["msgstr"]] if "msgstr" in cur else \
                [cur.get(f"msgstr[{i}]", "") for i in range(len(cur.get("plurals", [])))]
            if cur["msgid"] == "" and not ctx:
                for line in (cur.get("msgstr") or "").splitlines():
                    k, _, v = line.partition(":")
                    if k.strip():
                        header[k.strip()] = v.strip()
            else:
                entries.append(Entry(context, cur["msgid"], comment, cur.get("msgid_plural"),
                                     strs or [""], cur.get("loc", []), cur.get("flags", set()),
                                     cur.get("notes", [])))
        cur, last = {}, None

    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line:
            flush()
            continue
        if line.startswith("#~"):
            continue
        if line.startswith("#:"):
            cur.setdefault("loc", []).extend(line[2:].split())
        elif line.startswith("#,"):
            cur.setdefault("flags", set()).update(
                f.strip() for f in line[2:].split(",") if f.strip())
        elif line.startswith("#.") or line.startswith("#|"):
            pass
        elif line.startswith("#"):
            cur.setdefault("notes", []).append(line[1:].strip())
        elif line.startswith('"'):
            if last is None:
                raise ValueError(f"{path}: continuation without a keyword: {raw!r}")
            cur[last] += _unquote(line)
        else:
            kw, _, rest = line.partition(" ")
            if kw in cur and kw in ("msgctxt", "msgid"):
                flush()
            if kw.startswith("msgstr["):
                cur.setdefault("plurals", []).append(kw)
            cur[kw] = _unquote(rest)
            last = kw
    flush()
    return header, entries


def header_for(code: str) -> "dict[str, str]":
    return {
        "Project-Id-Version": "Mosaic Mod Manager",
        "Language": code,
        "MIME-Version": "1.0",
        "Content-Type": "text/plain; charset=UTF-8",
        "Content-Transfer-Encoding": "8bit",
        "Plural-Forms": PLURAL_FORMS.get(code, DEFAULT_PLURAL),
    }


def write_po(path: Path, header: "dict[str, str]", entries: "list[Entry]",
             *, template: bool = False) -> None:
    out = ["# Mosaic Mod Manager UI translation. See README.md in this folder.",
           'msgid ""',
           'msgstr ""']
    out += [f'"{k}: {v}\\n"' for k, v in header.items()]
    for e in entries:
        out.append("")
        out += [f"# {n}" for n in e.notes]
        if e.locations:
            out.append("#: " + " ".join(e.locations))
        if e.flags:
            out.append("#, " + ", ".join(sorted(e.flags)))
        ctx = f"{e.context}|{e.comment}" if e.comment else e.context
        out.append(_quote("msgctxt", ctx))
        out.append(_quote("msgid", e.msgid))
        if e.plural is not None:
            out.append(_quote("msgid_plural", e.plural))
            for i, s in enumerate(e.msgstr):
                out.append(_quote(f"msgstr[{i}]", "" if template else s))
        else:
            out.append(_quote("msgstr", "" if template else e.msgstr[0]))
    path.write_text("\n".join(out) + "\n", encoding="utf-8")


# -- extraction ---------------------------------------------------------------------

def _tool(name: str) -> str:
    here = Path(sys.executable).parent / name
    return str(here) if here.exists() else name


def _wizard_messages(src: Path, *, allow_legacy: bool) -> Iterator[tuple[str, Path]]:
    """Read built-in wizard text without importing game handlers or plugins."""
    fields = {"label", "description", "category"}

    def literal(node: ast.expr, path: Path) -> str:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if allow_legacy:
            # Older revisions formatted xEdit strings before building the menu.
            return ""
        raise ValueError(f"{path}:{node.lineno}: use a wizard string template with separate arguments")

    for path in sorted((src / "Games").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_bytes(), filename=str(path))):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "WizardTool":
                for keyword in node.keywords:
                    if keyword.arg in fields:
                        yield literal(keyword.value, path), path

    path = src / "Utils/plugins/plugin_loader.py"
    if path.is_file():
        for node in ast.parse(path.read_bytes(), filename=str(path)).body:
            if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", None) == "BUILTIN_WIZARD_TOOLS":
                for tool in node.value.elts:
                    for key, value in zip(tool.keys, tool.values, strict=True):
                        if isinstance(key, ast.Constant) and key.value in fields:
                            yield literal(value, path), path
                break

    path = src / "Utils/wizard_support/wizard_catalog.py"
    if path.is_file():
        for node in ast.parse(path.read_bytes(), filename=str(path)).body:
            if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", None) == "CATEGORY_ORDER":
                for category in ast.literal_eval(node.value):
                    yield category, path
            elif isinstance(node, ast.AnnAssign) and getattr(node.target, "id", None) == "_CATEGORY_RULES":
                for _, category in ast.literal_eval(node.value):
                    yield category, path


def extract(src: Path = SRC, *, allow_legacy: bool = False) -> "list[Entry]":
    """Extract Qt UI text and built-in Wizard menu metadata under ``src``."""
    files = sorted(str(p) for p in src.rglob("*.py") if "LOOT" not in p.parts)
    with tempfile.TemporaryDirectory() as tmp:
        lst, ts = Path(tmp) / "files.txt", Path(tmp) / "all.ts"
        lst.write_text("\n".join(files), encoding="utf-8")
        subprocess.run([_tool("pyside6-lupdate"), "-locations", "absolute", f"@{lst}",
                        "-ts", str(ts)], check=True, capture_output=True, cwd=src)
        root_dir = src.resolve()
        out: "list[Entry]" = []
        for ctx in ET.parse(ts).getroot().iter("context"):
            name = ctx.findtext("name") or ""
            if not name:
                continue
            for m in ctx.iter("message"):
                locs = []
                for loc in m.iter("location"):
                    f = (ts.parent / (loc.get("filename") or "")).resolve()
                    try:
                        rel = f.relative_to(root_dir).as_posix()
                    except ValueError:
                        rel = f.name
                    if rel not in locs:
                        locs.append(rel)
                src_text = m.findtext("source") or ""
                plural = src_text if m.get("numerus") == "yes" else None
                out.append(Entry(name, src_text, m.findtext("comment") or "", plural,
                                 locations=locs))
    by_key = {entry.key: entry for entry in out}
    for text, path in _wizard_messages(src, allow_legacy=allow_legacy):
        if not text:
            continue
        key = ("MainWindow", text, "")
        entry = by_key.get(key)
        if entry is None:
            entry = by_key[key] = Entry("MainWindow", text)
            out.append(entry)
        location = path.relative_to(src).as_posix()
        if location not in entry.locations:
            entry.locations.append(location)
    return out


def extract_at(ref: str) -> "set[tuple[str, str, str]]":
    """Keys of :func:`extract` of ``src/`` as it was at git ``ref``."""
    data = subprocess.run(["git", "archive", ref, "src"], check=True,
                          capture_output=True, cwd=REPO).stdout
    with tempfile.TemporaryDirectory() as tmp:
        with tarfile.open(fileobj=BytesIO(data)) as tf:
            tf.extractall(tmp, filter="data")
        return {e.key for e in extract(Path(tmp) / "src", allow_legacy=True)}


# -- merging, compiling ------------------------------------------------------------------

def po_files() -> "list[Path]":
    return sorted(TRANSLATIONS.glob("*.po"))


def code_of(po: Path) -> str:
    return po.stem


def merge(template: "list[Entry]", existing: "list[Entry]", code: str) -> "list[Entry]":
    """``template`` with the translations of ``existing`` filled in. A string
    the code no longer has is dropped (git keeps the old file)."""
    have = {e.key: e for e in existing}
    n = nplurals(code)
    out = []
    for t in template:
        old = have.get(t.key)
        e = Entry(t.context, t.msgid, t.comment, t.plural, locations=list(t.locations))
        if t.plural is not None:
            e.msgstr = (list(old.msgstr) + [""] * n)[:n] if old else [""] * n
        else:
            e.msgstr = [old.msgstr[0]] if old else [""]
        if old:
            e.flags, e.notes = set(old.flags), list(old.notes)
        out.append(e)
    return out


def placeholders_ok(e: Entry) -> bool:
    want = set(PLACEHOLDER.findall(e.msgid))
    return all(set(PLACEHOLDER.findall(s)) == want for s in e.msgstr if s)


def compile_po(po: Path, qm: "Path | None" = None) -> int:
    """Compile ``po`` to ``mosaic_<code>.qm`` beside it; returns how many
    strings went in."""
    code = code_of(po)
    _, entries = read_po(po)
    root = ET.Element("TS", version="2.1", language=code, sourcelanguage="en")
    by_ctx: "dict[str, ET.Element]" = {}
    count = 0
    for e in entries:
        if not e.translated:
            continue
        c = by_ctx.get(e.context)
        if c is None:
            c = by_ctx[e.context] = ET.SubElement(root, "context")
            ET.SubElement(c, "name").text = e.context
        m = ET.SubElement(c, "message")
        ET.SubElement(m, "source").text = e.msgid
        if e.comment:
            ET.SubElement(m, "comment").text = e.comment
        tr = ET.SubElement(m, "translation")
        if e.plural is not None:
            m.set("numerus", "yes")
            for s in e.msgstr:
                ET.SubElement(tr, "numerusform").text = s
        else:
            tr.text = e.msgstr[0]
        count += 1
    qm = qm or po.with_name(f"{QM_PREFIX}{code}.qm")
    with tempfile.TemporaryDirectory() as tmp:
        ts = Path(tmp) / f"{code}.ts"
        ts.write_text('<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE TS>\n'
                      + ET.tostring(root, encoding="unicode"), encoding="utf-8")
        subprocess.run([_tool("pyside6-lrelease"), str(ts), "-qm", str(qm)],
                       check=True, capture_output=True)
    return count


# -- commands -----------------------------------------------------------------------------

def cmd_update(_args) -> int:
    template = extract()
    write_po(TEMPLATE, header_for(""), template, template=True)
    print(f"mosaic.pot: {len(template)} strings")
    for po in po_files():
        code = code_of(po)
        header, entries = read_po(po)
        merged = merge(template, entries, code)
        gone = len({e.key for e in entries} - {e.key for e in merged})
        write_po(po, {**header_for(code), **header}, merged)
        done = sum(e.translated for e in merged)
        print(f"{po.name}: {done}/{len(merged)} translated"
              + (f", {gone} no longer used (dropped)" if gone else ""))
    return 0


def cmd_compile(_args) -> int:
    for po in po_files():
        print(f"{po.name}: {compile_po(po)} strings -> {QM_PREFIX}{code_of(po)}.qm")
    return 0


def cmd_new(args) -> int:
    po = TRANSLATIONS / f"{args.code}.po"
    if po.exists():
        print(f"{po} already exists", file=sys.stderr)
        return 1
    _, template = read_po(TEMPLATE)
    write_po(po, header_for(args.code), merge(template, [], args.code))
    print(f"created {po}: translate it, then run: python tools/i18n.py compile")
    return 0


def cmd_todo(args) -> int:
    _, entries = read_po(TRANSLATIONS / f"{args.code}.po")
    old = extract_at(args.new_since) if args.new_since else None
    todo = [e for e in entries if not e.translated and (old is None or e.key not in old)]
    for e in todo:
        print(f"{e.context} | {e.msgid!r}")
    print(f"{args.code}: {len(todo)} untranslated", file=sys.stderr)
    return 0


def cmd_seed(args) -> int:
    """Fill untranslated entries from a JSON ``{context: {source: {code: text}}}``."""
    seed = json.loads(Path(args.file).read_text(encoding="utf-8"))
    for po in po_files():
        code = code_of(po)
        header, entries = read_po(po)
        n = 0
        for e in entries:
            text = seed.get(e.context, {}).get(e.msgid, {}).get(code)
            if text and e.plural is None and not e.translated:
                e.msgstr, n = [text], n + 1
                e.flags.discard("fuzzy")
        write_po(po, header, entries)
        print(f"{po.name}: {n} filled from the seed")
    return cmd_compile(args)


def cmd_import_amethyst(args) -> int:
    """One-off move off Amethyst: write ``<code>.po`` for every language
    Amethyst ships, with each current string's translation taken from (in
    order) Mosaic's overlay ``mosaic-overlay_<code>.ts``, the Amethyst file,
    or the Amethyst file under another context (the same text moved to
    another class). A translation whose ``{n}`` placeholders don't match
    the English is kept but flagged fuzzy, so it isn't used until fixed."""
    from PySide6.QtCore import QCoreApplication, QTranslator
    _app = QCoreApplication.instance() or QCoreApplication([])  # noqa: F841
    template = extract()
    write_po(TEMPLATE, header_for(""), template, template=True)
    contexts = sorted({e.context for e in template})
    codes = sorted(p.stem[len("amethyst_"):] for p in Path(args.amethyst).glob("amethyst_*.qm"))
    for code in (c for c in codes if c != "en"):
        base = QTranslator()
        base.load(str(Path(args.amethyst) / f"amethyst_{code}.qm"))
        overlay = {}
        ov = TRANSLATIONS / f"mosaic-overlay_{code}.ts"
        if ov.is_file():
            for ctx in ET.parse(ov).getroot().iter("context"):
                for m in ctx.iter("message"):
                    overlay[(ctx.findtext("name") or "", m.findtext("source") or "",
                             m.findtext("comment") or "")] = m.findtext("translation") or ""
        entries = merge(template, [], code)
        moved = flagged = 0
        for e in entries:
            if e.plural is not None:
                continue
            text = overlay.get(e.key) or base.translate(e.context, e.msgid, e.comment or None)
            if not text:
                text = next((t for o in contexts if o != e.context
                             for t in [base.translate(o, e.msgid, e.comment or None)] if t), "")
                moved += bool(text)
            e.msgstr = [text]
            if text and not placeholders_ok(e):
                e.flags.add("fuzzy")
                e.notes.append("placeholders don't match the English text; fix, then "
                               "remove the fuzzy flag")
                flagged += 1
        po = TRANSLATIONS / f"{code}.po"
        write_po(po, header_for(code), entries)
        done = sum(e.translated for e in entries)
        print(f"{po.name}: {done}/{len(entries)} translated ({moved} moved from another "
              f"context, {flagged} flagged fuzzy for placeholders)")
    return cmd_compile(args)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("update", help="refresh mosaic.pot and every .po from the code")
    sub.add_parser("compile", help="compile every .po to mosaic_<code>.qm")
    p = sub.add_parser("new", help="start a new language")
    p.add_argument("code", help="language code, e.g. sv or pt_BR")
    p = sub.add_parser("todo", help="list a language's untranslated strings")
    p.add_argument("code")
    p.add_argument("--new-since", metavar="REF", help="only strings added since git REF")
    p = sub.add_parser("seed", help="fill untranslated strings from a JSON file")
    p.add_argument("file")
    p = sub.add_parser("import-amethyst", help="one-off import of Amethyst's translations")
    p.add_argument("--amethyst", default=str(AMETHYST),
                   help="folder with the synced amethyst_<code>.qm files")
    args = ap.parse_args(argv)
    return {"update": cmd_update, "compile": cmd_compile, "new": cmd_new, "todo": cmd_todo,
            "seed": cmd_seed, "import-amethyst": cmd_import_amethyst}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
