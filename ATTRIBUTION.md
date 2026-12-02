# Attribution

Mosaic Mod Manager began as a fork of [Amethyst Mod
Manager](https://github.com/ChrisDKN/Amethyst-Mod-Manager) by ChrisDKN,
distributed under the GNU General Public License version 3 or any later
version (GPL-3.0-or-later). Amethyst added the GPLv3 license text in commit
[`703591a2`](https://github.com/ChrisDKN/Amethyst-Mod-Manager/commit/703591a20ae9a6494874012c9df882727fce0749)
and declared GPL-3.0-or-later in its AppStream metadata in commit
[`e14c2521`](https://github.com/ChrisDKN/Amethyst-Mod-Manager/commit/e14c252133d8865f1476ecdc3c4a49058d9c106f).

Modified by Mosaic Mod Manager. The project diverged from Amethyst on
2026-07-24 and has since been developed independently. See
[`Changelog.txt`](Changelog.txt) for subsequent changes.

Mosaic Mod Manager is free software under GPL-3.0-or-later. See
[`LICENSE`](LICENSE) for the license text.

Thank you to ChrisDKN and everyone who contributed to the original Amethyst Mod Manager for the foundation this project was built on.

## Translations

The UI translations in `src/translations/*.po` (Czech, German, Spanish,
French, Italian, Japanese, Dutch, Polish, Portuguese, Brazilian Portuguese,
Russian and Chinese) started as an import of Amethyst Mod Manager's
translations from its `Resources` branch (`Localisation/amethyst_<code>.qm`,
GPL-3.0), taken on 2026-11-29 for every string Mosaic still shares with it.
Thank you to their translators. Strings Mosaic added since, and fixes to a
few imported entries with broken placeholders, are Mosaic's own.

## Third-party data

- **Fallout 4 1.10.163 Steam depot manifests**
  (`src/Utils/steam/versions/377160.json`) come from
  [zerratar/fallout4-downgrader](https://github.com/zerratar/fallout4-downgrader)
  (FO4Down, GPL-3.0), `src/FO4Down/DepotManager.cs` at commit
  `9123b12ed8d1`. Only the depot→manifest id table is used, as data. The
  Game version (Steam) wizard's code is original. One entry (Nuka-World
  Russian, depot 393899) is left out because FO4Down lists it with the same
  manifest as Nuka-World French, which is almost certainly a copy error.
- **The DDS header written for BA2 textures during a Wabbajack install**
  (`src/Utils/wabbajack/wabbajack_dds.py`) follows
  [wabbajack-tools/wabbajack](https://github.com/wabbajack-tools/wabbajack)
  (GPL-3.0), `Wabbajack.Compression.BSA/BA2Archive/DX10Entry.cs` and
  `Wabbajack.Compression.BSA/DirectXTexUtil.cs` at commit `e35cdf469bf4`:
  the same pixel-format table, pitch rules and flags, reimplemented in
  Python, so that patches built against Wabbajack's extracted textures apply.
