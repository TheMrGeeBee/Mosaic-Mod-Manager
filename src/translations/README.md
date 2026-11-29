# Mosaic's UI translations

One file per language: `de.po`, `ja.po`, `pt_BR.po`, … These are plain-text
[gettext](https://www.gnu.org/software/gettext/manual/html_node/PO-Files.html)
files. Edit them in any text editor, or in a translation editor such as
[Poedit](https://poedit.net/) or KDE's Lokalize.

The app doesn't read the `.po` files directly. It reads the compiled
`mosaic_<code>.qm` files next to them, so rebuild those after editing (see
below). Both are committed.

`mosaic.pot` is the template: every string the UI shows, with no
translations. Don't edit it; it's regenerated from the code.

## What an entry looks like

```po
#: gui_qt/app_parts/app_updates.py
msgctxt "MainWindow"
msgid "Wabbajack list {0}: version {1} is in the gallery (you have {2})"
msgstr "Wabbajack-Liste {0}: Version {1} ist in der Galerie (installiert: {2})"
```

- `#:` is where in the code the string is used (under `src/`).
- `msgctxt` is the screen or window the string belongs to (its Qt class). The
  same English text can be translated differently in two places. Don't
  change it.
- `msgid` is the English text. Don't change it either; change the code if the
  English is wrong.
- `msgstr` is the translation. Leave it empty (`msgstr ""`) and the English
  shows instead.
- `{0}`, `{1}`, … are filled in by the program: a mod name, a number, a
  version. Keep every one, in whatever order the sentence needs. The tests
  check this.
- `\n` is a line break. Long texts are split over several `"…"` lines, which
  are joined together.
- `#, fuzzy` marks a translation that needs checking. It isn't used until
  the flag is removed.

Plural strings (none yet) have `msgid_plural` and one `msgstr[0]`,
`msgstr[1]`, … per plural form of the language, as the file's
`Plural-Forms` header describes. `%n` is the number.

## Commands

Run them from the repository root with the project's Python environment:

```sh
python tools/i18n.py compile              # after editing a .po: rebuild the .qm files
python tools/i18n.py todo de              # list German's untranslated strings
python tools/i18n.py update               # after changing UI text in the code
python tools/i18n.py new sv               # start a new language (Swedish)
```

`update` regenerates `mosaic.pot` and adds new strings to every `.po` (empty)
and drops strings the code no longer has.

## Adding a language

1. `python tools/i18n.py new <code>`, where `<code>` is a language code such
   as `sv`, `ko` or `pt_BR`. This creates `<code>.po` with every string empty.
   If the language has plural rules other than English's, set the
   `Plural-Forms` header (the
   [gettext manual](https://www.gnu.org/software/gettext/manual/html_node/Plural-forms.html)
   lists them).
2. Translate as much as you like; anything left empty shows in English.
3. `python tools/i18n.py compile`, then pick the language under Settings.
   Every compiled `mosaic_<code>.qm` here appears in the language list.

To try a translation without rebuilding the app, copy the compiled
`mosaic_<code>.qm` into `~/.config/MosaicModManager/languages/`. A file there
wins over the built-in one.

## Where these came from

The first versions of these files were imported from the translations of
Amethyst Mod Manager, which Mosaic was forked from (GPL-3, see
`ATTRIBUTION.md`), plus Mosaic's own additions.
