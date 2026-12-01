"""Nexus Mods browser — a full detachable tab.

Qt port of the Tk overlay (gui/nexus_browser_overlay.py + browse/trending/
tracked/endorsed_mods_panel.py + mod_card.py). Layout:

  ┌───────────────────────────────────────────────────────────┐
  │ Browse Tracked Endorsed Trending   [Sort▾][Time▾] ☐Adult …│  toolbar (blue)
  ├──────────┬────────────────────────────────────────────────┤
  │ Categories│                card grid (pink)                │
  │ (green)   │                                                │
  ├──────────┴────────────────────────────────────────────────┤
  │ [search……] Search ✕   ◂ Prev  Next ▸  page [ ] / N   status│  footer (yellow)
  └───────────────────────────────────────────────────────────┘

All Nexus data + install logic comes from the toolkit-neutral Nexus/ layer; this
file is pure Qt UI + threading. Fetches run on worker threads and marshal results
back via signals. The active GAME determines the domain (game.nexus_game_domain).
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import QT_TRANSLATE_NOOP, QDate, QEvent, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QScrollArea,
    QSplitter,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from gui_qt.nexus.nexus_mod_card import CARD_W, NexusModCard, ThumbnailLoader
from gui_qt.safe_emit import safe_emit
from gui_qt.selector_button import SelectorButton
from gui_qt.theme.theme_qt import _c, active_palette, contrast_text
from gui_qt.worker import run_in_worker
from Utils.config_paths import get_download_cache_dir_for_game

# label → API value (verbatim from Tk browse_mods_panel.SORT_KEYS / TIME_RANGES).
# Labels are English msgids; the selectors show self.tr(label) and map the
# translated pick back through _sort_label_map / _time_label_map.
SORT_KEYS = [
    (QT_TRANSLATE_NOOP("NexusBrowserView", "Downloads"), "downloads"),
    (QT_TRANSLATE_NOOP("NexusBrowserView", "Date Published"), "createdAt"),
    (QT_TRANSLATE_NOOP("NexusBrowserView", "Endorsements"), "endorsements"),
    (QT_TRANSLATE_NOOP("NexusBrowserView", "Last Updated"), "updatedAt"),
]
TIME_RANGES = [
    (QT_TRANSLATE_NOOP("NexusBrowserView", "All time"), None),
    (QT_TRANSLATE_NOOP("NexusBrowserView", "24 hours"), 1),
    (QT_TRANSLATE_NOOP("NexusBrowserView", "7 days"), 7),
    (QT_TRANSLATE_NOOP("NexusBrowserView", "14 days"), 14),
    (QT_TRANSLATE_NOOP("NexusBrowserView", "28 days"), 28),
    (QT_TRANSLATE_NOOP("NexusBrowserView", "3 months"), 90),
    (QT_TRANSLATE_NOOP("NexusBrowserView", "6 months"), 180),
    (QT_TRANSLATE_NOOP("NexusBrowserView", "Year"), 365),
]
SECTIONS = [QT_TRANSLATE_NOOP("NexusBrowserView", "Browse"), QT_TRANSLATE_NOOP("NexusBrowserView", "Tracked"), QT_TRANSLATE_NOOP("NexusBrowserView", "Endorsed"), QT_TRANSLATE_NOOP("NexusBrowserView", "Trending")]
# Language Support filter — matches Nexus's own site search sidebar. There is
# no API to fetch this list (unlike categories, which come from
# get_game_categories); languageName's valid values were confirmed by
# querying the live search API directly (each of these returns real
# results), so this is a fixed list rather than a dynamic per-game one.
LANGUAGE_NAMES = [
    "Arabic", "Bulgarian", "Czech", "Danish", "Dutch", "English", "Finnish",
    "French", "German", "Greek", "Hungarian", "Italian", "Japanese",
    "Korean", "Norwegian", "Polish", "Portuguese (Brazil)",
    "Portuguese (Portugal)", "Romanian", "Russian", "Simplified Chinese",
    "Spanish", "Swedish", "Thai", "Traditional Chinese", "Turkish",
    "Ukrainian", "Vietnamese",
]
# Default "shown per page"; overridden by the footer dropdown (persisted).
PAGE_SIZE_BROWSE = 30
# User-selectable "shown per page" counts (footer dropdown).
PAGE_SIZE_CHOICES = [20, 30, 40, 50]


def separate_mod_names(entry, files) -> list[str]:
    """Mod folder names for several files of one Nexus mod installed as their
    own mods: each file's display name (made unique within the set)."""
    base = [(f.name or f.file_name or f"{entry.name or 'Mod'} {f.file_id}").strip()
            for f in files]
    out: list[str] = []
    for f, n in zip(files, base):
        if base.count(n) > 1:
            n = f"{n} {f.version}".strip() if f.version and \
                sum(1 for g, m in zip(files, base) if m == n and g.version == f.version) == 1 \
                else f"{n} ({f.file_id})"
        out.append(n)
    return out


class NexusBrowserView(QWidget):
    """Required: *api* (authed NexusAPI), *domain* (game.nexus_game_domain),
    *game*. Optional: *install_fn(list[str])* (defaults to a no-op), *log_fn*."""

    _results_ready = Signal(object, str, object)   # (entries, status, token)
    _cats_ready = Signal(object)                    # (list[NexusCategory])
    _premium_checked = Signal(object, object)       # (entry, is_premium|None)
    _files_ready = Signal(object, object)           # (entry, list[NexusModFile])
    _manual_files_ready = Signal(object, object)    # (entry, list[NexusModFile]|None)
    _manual_watch_ended = Signal(int, str)          # (mod_id, dl_key) — found or timed out
    _batch_ready = Signal(object, object, int)      # ([(entry, files|None)]|None, is_premium, token)
    _download_done = Signal(object, object, object)      # (archive_path|None, meta|None, dl_key)
    _download_progress = Signal(object, object, "qlonglong", "qlonglong")  # (dl_key, name, downloaded, total bytes; 64-bit: >2GB)

    def __init__(self, api, domain, game, install_fn=None, log_fn=None,
                 progress_fn=None, parent=None):
        super().__init__(parent)
        self._api = api
        self._domain = domain or ""
        self._game = game
        self._install_fn = install_fn or (lambda paths, metas=None, **_kw: None)
        self._log = log_fn or (lambda m: None)
        # progress_fn(key, name, downloaded, total) reports one download's
        # bytes to the host (which combines concurrent downloads into a single
        # progress card); total<0 means "this download finished". Defaults to
        # a no-op.
        self._progress_fn = progress_fn or (lambda key, name, d, t: None)
        self._dl_seq = 0                # unique progress-card key per download

        # state
        self._section = "Browse"
        self._page = 0
        self._sort_key = "downloads"
        self._time_days = None
        self._custom_time_label: str | None = None   # e.g. "Since 2026-03-01"
        self._custom_time_date: QDate | None = None   # the picked calendar date
        self._query = ""
        self._search_mode = "Name"      # "Name" | "Author" (Browse search bar)
        # When an author browse is launched from a card's right-click, we search
        # by the uploader's stable account id (reliable) rather than the typed
        # name. Non-zero id here → the Author-mode worker uses the id path.
        self._uploader_id = 0
        self._selected_categories: list[str] = []
        self._selected_languages: list[str] = []
        self._show_adult = self._load_show_adult()
        self._page_size_choice = self._load_page_size()
        self._entries = []
        self._cards: list[NexusModCard] = []
        self._cols = 0
        self._fetch_token = 0           # guards against stale async results
        self._cats_loaded = False

        self._thumbs = ThumbnailLoader(self)
        self._thumbs.loaded.connect(self._on_thumb)
        self._results_ready.connect(self._on_results)
        self._cats_ready.connect(self._on_cats)
        self._premium_checked.connect(self._on_premium_checked)
        self._files_ready.connect(self._on_files_ready)
        self._manual_files_ready.connect(self._on_manual_files_ready)
        # Bound method (NOT a lambda): slot connections to a QObject method are
        # dropped by Qt when the receiver is destroyed, so a watcher thread
        # finishing mid-teardown can't fire into a dead wrapper.
        self._manual_watch_ended.connect(self._on_manual_watch_ended)
        self._download_done.connect(self._on_download_done)
        self._download_progress.connect(self._on_download_progress)
        self._installing = False        # serialise the prep phase (premium
        #                                 check → file chooser) of one install;
        #                                 released once the download starts
        # mod_id → (ManualDownloadWatcher, dl_key): non-premium installs
        # waiting for a browser ("Slow") download to land in the download
        # folders. The destroyed hook must not touch self (C++ side is gone
        # by then), so it captures the dict + progress_fn directly.
        self._manual_watchers: dict = {}

        # "Download selected": mod_id → entry, in the order the user ticked
        # them. Survives paging/section switches (cards are rebuilt per page);
        # cleared on game switch and once a batch is confirmed.
        self._selected: dict = {}
        self._batch_busy = False        # file lists being fetched / chooser open
        self._batch_token = 0           # invalidates a batch prep on game switch
        self._batch_ready.connect(self._on_batch_ready)
        # Premium batch: dl_key → shared group dict for mods with more than one
        # file, so a mod's files install together in chooser order (main
        # before its optionals) rather than in download-completion order.
        self._batch_groups: dict = {}
        # dl_key -> mod folder name, for files that must install as their own
        # mod: several files picked from one Nexus page (e.g. a page bundling
        # unrelated tweaks as separate MAIN files). Without a name the second
        # one looks like an update of the first and asks Replace/Keep separate.
        self._separate_names: dict[str, str] = {}
        # Non-premium batch: files still to open, one browser page at a time.
        self._manual_batch: list = []   # pending (entry, file)
        self._manual_batch_total = 0
        self._manual_batch_key = ""     # dl_key of the file being watched now

        def _stop_watchers(*_, w=self._manual_watchers, pf=self._progress_fn):
            for watcher, key in list(w.values()):
                watcher.stop()
                try:
                    pf(key, "", 0, -1)
                except Exception:
                    pass
            w.clear()
        self.destroyed.connect(_stop_watchers)

        self._build()
        self._update_section_buttons()
        self._update_browse_controls_visibility()
        self._load_categories()
        self._reload()

    # -- construction -------------------------------------------------------
    @staticmethod
    def _filter_qss(p) -> str:
        """Match the modlist filter side-panel styling (same #Filter* QSS) so
        the categories panel's font, header and backgrounds look identical."""
        c = lambda k: _c(p, k)
        return f"""
        #FilterPanel {{ background: {c('BG_PANEL')}; }}
        #FilterHeader {{ background: {c('BG_HEADER')}; }}
        #FilterTitle {{ font-weight: bold; font-size: 14px; color: {c('TEXT_MAIN')}; }}
        #FilterRule {{ background: {c('BORDER')}; }}
        #FilterBody {{ background: {c('BG_PANEL')}; }}
        #FilterEmpty {{ color: {c('TEXT_DIM')}; font-style: italic; }}
        QScrollArea {{ background: {c('BG_PANEL')}; border: none; }}
        """

    @staticmethod
    def _load_show_adult() -> bool:
        try:
            from Utils.ui_config import load_nexus_show_adult
            return bool(load_nexus_show_adult())
        except Exception:
            return False

    @staticmethod
    def _load_page_size() -> int:
        try:
            from Utils.ui_config import load_nexus_page_size
            return int(load_nexus_page_size(PAGE_SIZE_BROWSE))
        except Exception:
            return PAGE_SIZE_BROWSE

    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        p = active_palette()

        # --- blue toolbar ---------------------------------------------------
        toolbar = QWidget()
        toolbar.setObjectName("HeaderBar")
        tb = QHBoxLayout(toolbar)
        tb.setContentsMargins(10, 6, 10, 6)
        tb.setSpacing(6)

        self._cat_toggle = QToolButton()
        self._cat_toggle.setText(self.tr("☰ Categories"))
        self._cat_toggle.setObjectName("ActionButton")
        self._cat_toggle.setCheckable(True)
        self._cat_toggle.setChecked(True)
        self._cat_toggle.setCursor(Qt.PointingHandCursor)
        self._cat_toggle.toggled.connect(self._toggle_categories)
        tb.addWidget(self._cat_toggle)

        self._section_btns: dict[str, QToolButton] = {}
        for name in SECTIONS:
            b = QToolButton()
            b.setText(self.tr(name))
            b.setObjectName("ActionButton")
            b.setCheckable(True)
            b.setCursor(Qt.PointingHandCursor)
            b.clicked.connect(lambda _=False, n=name: self._set_section(n))
            tb.addWidget(b)
            self._section_btns[name] = b

        tb.addStretch(1)

        self._sort_sel = SelectorButton(
            items=list(self._sort_label_map()), current=self.tr("Downloads"),
            prefix=self.tr("Sort: "), min_width=150, on_select=self._on_sort_changed)
        tb.addWidget(self._sort_sel)
        self._time_sel = SelectorButton(
            items=list(self._time_label_map()), current=self.tr("All time"),
            prefix=self.tr("Time: "), min_width=130, on_select=self._on_time_changed,
            actions=[(self.tr("Custom…"), self._pick_custom_time)])
        tb.addWidget(self._time_sel)

        self._adult_cb = QCheckBox(self.tr("Show adult"))
        self._adult_cb.setChecked(self._show_adult)
        self._adult_cb.toggled.connect(self._on_adult_toggled)
        tb.addWidget(self._adult_cb)

        refresh = QToolButton()
        refresh.setText(self.tr("Refresh"))
        refresh.setObjectName("ActionButton")
        refresh.setCursor(Qt.PointingHandCursor)
        refresh.clicked.connect(self._reload)
        tb.addWidget(refresh)

        outer.addWidget(toolbar)

        # --- body: categories (green) + card grid (pink) -------------------
        # A QSplitter lets the user drag the divider to resize the categories
        # panel; the toolbar's "Categories" toggle hides/shows it.
        self._body_split = QSplitter(Qt.Horizontal)
        self._body_split.setChildrenCollapsible(True)
        self._body_split.setHandleWidth(6)

        # categories panel (resizable, bounded). Default width fits 3 cards in
        # the grid at the 1280 min window width. Styled to match the modlist
        # filters side-panel (same #Filter* object names + QSS).
        self._cat_panel = QWidget()
        self._cat_panel.setObjectName("FilterPanel")
        self._cat_panel.setMinimumWidth(120)
        self._cat_panel.setMaximumWidth(460)
        cv = QVBoxLayout(self._cat_panel)
        cv.setContentsMargins(0, 0, 0, 0)
        cv.setSpacing(0)
        cat_header = QWidget()
        cat_header.setObjectName("FilterHeader")
        chl = QHBoxLayout(cat_header)
        chl.setContentsMargins(10, 6, 8, 6)
        cat_hdr = QLabel(self.tr("Categories"))
        cat_hdr.setObjectName("FilterTitle")
        chl.addWidget(cat_hdr)
        chl.addStretch(1)
        cv.addWidget(cat_header)
        cat_rule = QFrame()
        cat_rule.setObjectName("FilterRule")
        cat_rule.setFixedHeight(1)
        cv.addWidget(cat_rule)
        self._cat_scroll = QScrollArea()
        self._cat_scroll.setWidgetResizable(True)
        self._cat_scroll.setFrameShape(QFrame.NoFrame)
        self._cat_host = QWidget()
        self._cat_host.setObjectName("FilterBody")
        self._cat_layout = QVBoxLayout(self._cat_host)
        self._cat_layout.setContentsMargins(10, 8, 10, 12)
        self._cat_layout.setSpacing(3)
        self._cat_layout.setAlignment(Qt.AlignTop)
        self._cat_scroll.setWidget(self._cat_host)
        cv.addWidget(self._cat_scroll, 1)
        self._cat_checks: list[QCheckBox] = []
        self._cat_status = QLabel(self.tr("Loading…"))
        self._cat_status.setObjectName("FilterEmpty")
        self._cat_layout.addWidget(self._cat_status)

        # --- Languages section (same panel, stacked below Categories) ------
        # Fixed list (see LANGUAGE_NAMES) — no per-game reload needed, unlike
        # categories, so it's built once here rather than from a worker.
        lang_header = QWidget()
        lang_header.setObjectName("FilterHeader")
        lhl = QHBoxLayout(lang_header)
        lhl.setContentsMargins(10, 6, 8, 6)
        lang_hdr = QLabel(self.tr("Languages"))
        lang_hdr.setObjectName("FilterTitle")
        lhl.addWidget(lang_hdr)
        lhl.addStretch(1)
        cv.addWidget(lang_header)
        lang_rule = QFrame()
        lang_rule.setObjectName("FilterRule")
        lang_rule.setFixedHeight(1)
        cv.addWidget(lang_rule)
        self._lang_scroll = QScrollArea()
        self._lang_scroll.setWidgetResizable(True)
        self._lang_scroll.setFrameShape(QFrame.NoFrame)
        self._lang_host = QWidget()
        self._lang_host.setObjectName("FilterBody")
        self._lang_layout = QVBoxLayout(self._lang_host)
        self._lang_layout.setContentsMargins(10, 8, 10, 12)
        self._lang_layout.setSpacing(3)
        self._lang_layout.setAlignment(Qt.AlignTop)
        self._lang_scroll.setWidget(self._lang_host)
        cv.addWidget(self._lang_scroll, 1)
        self._lang_checks: list[QCheckBox] = []
        for name in LANGUAGE_NAMES:
            self._add_lang_check(name)

        self._cat_panel.setStyleSheet(self._filter_qss(p))
        self._body_split.addWidget(self._cat_panel)

        # card grid
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._grid_host = QWidget()
        self._grid = QGridLayout(self._grid_host)
        self._grid.setContentsMargins(16, 12, 16, 12)
        self._grid.setSpacing(12)
        self._grid.setAlignment(Qt.AlignTop)
        self._scroll.setWidget(self._grid_host)
        self._scroll.installEventFilter(self)
        from gui_qt.overlays.loading_overlay import LoadingOverlay
        self._loading_overlay = LoadingOverlay(self._scroll)
        self._body_split.addWidget(self._scroll)

        self._body_split.setStretchFactor(0, 0)
        self._body_split.setStretchFactor(1, 1)
        # ~260px categories: the grid then needs >=968px for 3 columns
        # ((3*CARD_W + 2*spacing + 32 margins)); at the 1280 min window the grid
        # gets ~1000px, so 3 cards fit. 300 was just over the threshold → 2.
        self._body_split.setSizes([260, 1020])
        outer.addWidget(self._body_split, 1)

        # --- selection bar (only while mods are selected / a batch runs) ----
        self._sel_bar = QWidget()
        self._sel_bar.setObjectName("HeaderBar")
        sl = QHBoxLayout(self._sel_bar)
        sl.setContentsMargins(10, 6, 10, 6)
        sl.setSpacing(6)
        self._sel_label = QLabel("")
        self._sel_label.setWordWrap(True)
        sl.addWidget(self._sel_label, 1)
        self._sel_clear_btn = QToolButton()
        self._sel_clear_btn.setText(self.tr("Clear selection"))
        self._sel_clear_btn.setCursor(Qt.PointingHandCursor)
        self._sel_clear_btn.clicked.connect(self._clear_selection)
        # Blue, like each card's own "View" button (GameAddBtn's colour, but
        # with real horizontal padding — that QSS class assumes a width-
        # stretched button, which this content-sized one isn't).
        _pal0 = active_palette()
        _accent = _c(_pal0, "ACCENT")
        _accent_hov = _c(_pal0, "ACCENT_HOV")
        self._sel_clear_btn.setStyleSheet(
            f"QToolButton{{background:{_accent}; color:{contrast_text(_accent)};"
            f" font-weight:600; border:none; border-radius:4px; padding:4px 10px;}}"
            f"QToolButton:hover{{background:{_accent_hov};}}")
        sl.addWidget(self._sel_clear_btn)
        self._sel_dl_btn = QToolButton()
        self._sel_dl_btn.setCursor(Qt.PointingHandCursor)
        self._sel_dl_btn.clicked.connect(self._on_selection_action)
        sl.addWidget(self._sel_dl_btn)
        self._sel_bar.setVisible(False)
        outer.addWidget(self._sel_bar)

        # --- yellow footer --------------------------------------------------
        footer = QWidget()
        footer.setObjectName("HeaderBar")
        ft = QHBoxLayout(footer)
        ft.setContentsMargins(10, 6, 10, 6)
        ft.setSpacing(6)

        # Search-field mode: the labels are translated for display, but we map
        # each back to a canonical English key ("Name"/"Author") so the worker's
        # comparisons don't break under translation.
        self._mode_label_name = self.tr("Name")
        self._mode_label_author = self.tr("Author")
        self._mode_sel = SelectorButton(
            items=[self._mode_label_name, self._mode_label_author],
            current=self._mode_label_name, min_width=110,
            on_select=self._on_search_mode_changed)
        ft.addWidget(self._mode_sel)

        self._search = QLineEdit()
        self._search.setPlaceholderText(self.tr("Search mods…"))
        self._search.setClearButtonEnabled(True)
        self._search.setFixedWidth(280)
        self._search.textChanged.connect(self._on_search_text)
        self._search.returnPressed.connect(self._do_search_now)
        ft.addWidget(self._search)
        sbtn = QToolButton()
        sbtn.setText(self.tr("Search"))
        sbtn.setObjectName("ActionButton")
        sbtn.setCursor(Qt.PointingHandCursor)
        sbtn.clicked.connect(self._do_search_now)
        ft.addWidget(sbtn)

        cbtn = QToolButton()
        cbtn.setText(self.tr("Clear"))
        cbtn.setObjectName("ActionButton")
        cbtn.setCursor(Qt.PointingHandCursor)
        cbtn.clicked.connect(self._clear_search)
        ft.addWidget(cbtn)

        ft.addStretch(1)

        self._perpage_sel = SelectorButton(
            items=[str(n) for n in PAGE_SIZE_CHOICES],
            current=str(self._page_size_choice),
            prefix=self.tr("Show: "), min_width=110,
            on_select=self._on_page_size_changed)
        ft.addWidget(self._perpage_sel)

        self._prev_btn = QToolButton()
        self._prev_btn.setText(self.tr("◂ Prev"))
        self._prev_btn.setObjectName("ActionButton")
        self._prev_btn.setCursor(Qt.PointingHandCursor)
        self._prev_btn.clicked.connect(self._prev_page)
        ft.addWidget(self._prev_btn)
        self._next_btn = QToolButton()
        self._next_btn.setText(self.tr("Next ▸"))
        self._next_btn.setObjectName("ActionButton")
        self._next_btn.setCursor(Qt.PointingHandCursor)
        self._next_btn.clicked.connect(self._next_page)
        ft.addWidget(self._next_btn)

        ft.addWidget(QLabel(self.tr("Page")))
        self._page_edit = QLineEdit()
        self._page_edit.setFixedWidth(48)
        self._page_edit.setAlignment(Qt.AlignCenter)
        self._page_edit.returnPressed.connect(self._jump_to_page)
        ft.addWidget(self._page_edit)

        self._status = QLabel("")
        self._status.setStyleSheet(f"color:{_c(p,'TEXT_DIM')};")
        ft.addWidget(self._status)

        outer.addWidget(footer)

    # -- section / control state -------------------------------------------
    def _set_section(self, name: str):
        if name == self._section:
            self._section_btns[name].setChecked(True)
            return
        self._section = name
        self._page = 0
        self._query = ""
        self._search.blockSignals(True)
        self._search.clear()
        self._search.blockSignals(False)
        self._reset_search_mode()
        self._update_section_buttons()
        self._update_browse_controls_visibility()
        self._reload()

    def _update_section_buttons(self):
        for n, b in self._section_btns.items():
            b.setChecked(n == self._section)

    def _update_browse_controls_visibility(self):
        browse = self._section == "Browse"
        paged = self._section in ("Browse", "Trending")
        self._sort_sel.setVisible(browse)
        self._time_sel.setVisible(browse)
        self._mode_sel.setVisible(browse)
        for w in (self._prev_btn, self._next_btn, self._page_edit,
                  self._perpage_sel):
            w.setVisible(paged)

    def _toggle_categories(self, on: bool):
        if on:
            self._cat_panel.setVisible(True)
            self._body_split.setSizes(
                [getattr(self, "_cat_width", 260), max(1, self._scroll.width())])
        else:
            # Remember the current width so we can restore it, then hide.
            sizes = self._body_split.sizes()
            if sizes and sizes[0] > 0:
                self._cat_width = sizes[0]
            self._cat_panel.setVisible(False)

    # -- categories ---------------------------------------------------------
    def _load_categories(self):
        if self._cats_loaded or not self._domain:
            return

        run_in_worker(lambda: self._api.get_game_categories(self._domain),
                      self._cats_ready, name="nexus-categories",
                      error_result=[])

    def _on_cats(self, cats):
        self._cats_loaded = True
        # clear existing (checks + any indent-wrapper rows + the status label)
        while self._cat_layout.count():
            it = self._cat_layout.takeAt(0)
            w = it.widget()
            if w is not None:
                w.deleteLater()
        self._cat_checks.clear()
        if not cats:
            self._cat_status = QLabel(self.tr("No categories"))
            self._cat_status.setStyleSheet(
                f"color:{_c(active_palette(),'TEXT_DIM')}; padding:2px;")
            self._cat_layout.addWidget(self._cat_status)
            return
        # parents first, then their children indented (Tk hierarchy).
        by_parent: dict = {}
        for c in cats:
            by_parent.setdefault(c.parent_category, []).append(c)
        tops = sorted(by_parent.get(None, []), key=lambda c: c.name.lower())
        for top in tops:
            self._add_cat_check(top.name, indent=0)
            for child in sorted(by_parent.get(top.category_id, []),
                                key=lambda c: c.name.lower()):
                self._add_cat_check(child.name, indent=1)

    def _add_cat_check(self, name: str, indent: int):
        # Use the SAME widget as the modlist filter panel (TriStateCheckBox) so
        # the rows look identical — two_state so it's plain on/off (no exclude).
        from gui_qt.tri_state_checkbox import TriStateCheckBox
        cb = TriStateCheckBox(name, two_state=True)
        cb.setToolTip(name)              # long names that clip still readable
        cb.stateChanged.connect(lambda _s: self._on_category_toggled())
        cb._cat_name = name
        if indent:
            row = QWidget()
            rl = QHBoxLayout(row)
            rl.setContentsMargins(indent * 14, 0, 0, 0)
            rl.setSpacing(0)
            rl.addWidget(cb)
            self._cat_layout.addWidget(row)
        else:
            self._cat_layout.addWidget(cb)
        self._cat_checks.append(cb)

    def _on_category_toggled(self):
        self._selected_categories = [
            cb._cat_name for cb in self._cat_checks if cb.state()]
        self._page = 0
        self._reload()

    def _add_lang_check(self, name: str):
        from gui_qt.tri_state_checkbox import TriStateCheckBox
        cb = TriStateCheckBox(name, two_state=True)
        cb.setToolTip(name)
        cb.stateChanged.connect(lambda _s: self._on_language_toggled())
        cb._lang_name = name
        self._lang_layout.addWidget(cb)
        self._lang_checks.append(cb)

    def _on_language_toggled(self):
        self._selected_languages = [
            cb._lang_name for cb in self._lang_checks if cb.state()]
        self._page = 0
        self._reload()

    # -- toolbar handlers ---------------------------------------------------
    def _sort_label_map(self) -> dict:
        """Translated sort label → API sort key, in display order."""
        return {self.tr(lbl): key for lbl, key in SORT_KEYS}

    def _time_label_map(self) -> dict:
        """Translated time-range label → day count (None = all time)."""
        return {self.tr(lbl): days for lbl, days in TIME_RANGES}

    def _on_sort_changed(self, label: str):
        self._sort_key = self._sort_label_map().get(label, "downloads")
        self._page = 0
        self._reload()

    def _on_time_changed(self, label: str):
        # A preset was chosen — drop any lingering custom range so it doesn't
        # stay pinned in the dropdown next to the presets.
        if self._custom_time_label and label != self._custom_time_label:
            self._custom_time_label = None
            self._time_sel.set_items(
                list(self._time_label_map()), current=label)
        self._time_days = self._time_label_map().get(label)
        self._page = 0
        self._reload()

    def _pick_custom_time(self):
        """Open a borderless calendar overlay (like the colour picker) and filter
        to mods uploaded since the picked date. The Nexus filter is one-ended
        ('createdAt >= cutoff'), so a single 'since' date is converted to a
        day-count and reuses the preset path."""
        from gui_qt.overlays.date_picker_overlay import DatePickerOverlay
        today = QDate.currentDate()
        initial = self._custom_time_date or today.addMonths(-3)
        DatePickerOverlay.show_over(
            self, self.tr("Uploaded since…"), initial, today,
            self._on_custom_time_picked)

    def _on_custom_time_picked(self, picked: "QDate | None"):
        if picked is None:               # cancelled / Esc / backdrop click
            return
        today = QDate.currentDate()
        if not picked.isValid() or picked > today:
            return
        days = picked.daysTo(today)          # 0 = today (still valid; > 0 path)
        self._custom_time_date = picked
        iso = picked.toString("yyyy-MM-dd")
        label = self.tr("Since {0}").format(iso)
        self._custom_time_label = label
        # Inject the custom label as a selectable item so the button can show it
        # (set_current only accepts known items), then make it current.
        items = list(self._time_label_map()) + [label]
        self._time_sel.set_items(items, current=label)
        # daysTo(today)==0 (today picked) would disable the filter in the API
        # (created_since_days>0 guard); clamp to 1 day so "today" still filters.
        self._time_days = max(days, 1)
        self._page = 0
        self._reload()

    def _on_adult_toggled(self, on: bool):
        self._show_adult = bool(on)
        try:
            from Utils.ui_config import save_nexus_show_adult
            save_nexus_show_adult(self._show_adult)
        except Exception:
            pass
        self._rebuild_cards()       # filter is applied at card-build time

    # -- search -------------------------------------------------------------
    def _on_search_mode_changed(self, label: str):
        # Map the (possibly translated) label back to a canonical key.
        mode = "Author" if label == self._mode_label_author else "Name"
        if mode == self._search_mode:
            return
        self._search_mode = mode
        # Switching mode is a fresh, name-based query — drop any pinned uploader
        # id from a prior right-click "Mods by this author".
        self._uploader_id = 0
        self._search.setPlaceholderText(
            self.tr("Search by author…") if mode == "Author"
            else self.tr("Search mods…"))
        # Re-run the current query under the new mode. _do_search_now would
        # short-circuit (query unchanged), so reload directly when there's text.
        q = self._search.text().strip()
        if q and (q.isdigit() or len(q) >= 2):
            self._query = q
            self._page = 0
            self._set_section_for_search()
            self._reload()

    def _clear_search(self):
        """Empty the search field, switch back to Name mode (if the dropdown was
        on Author), and — if a search was active — return to the default
        (unfiltered) listing for the current section."""
        self._search.blockSignals(True)
        self._search.clear()
        self._search.blockSignals(False)
        self._reset_search_mode()   # → Name mode + clears the pinned uploader id
        if self._query:
            self._query = ""
            self._page = 0
            self._reload()

    def _reset_search_mode(self):
        """Return the search bar to Name mode (used when switching sections)."""
        self._uploader_id = 0
        if self._search_mode != "Name":
            self._search_mode = "Name"
            self._search.setPlaceholderText(self.tr("Search mods…"))
        self._mode_sel.set_current(self._mode_label_name)

    def _on_search_text(self, text: str):
        t = getattr(self, "_search_timer", None)
        if t is None:
            t = QTimer(self)
            t.setSingleShot(True)
            t.setInterval(450)
            t.timeout.connect(self._do_search_now)
            self._search_timer = t
        t.start()

    def _do_search_now(self):
        q = self._search.text().strip()
        # Nexus' WILDCARD name filter rejects text terms shorter than 2 chars.
        # Numeric mod-id lookups use a separate path, so single digits are fine.
        if q and not q.isdigit() and len(q) < 2:
            return
        if q == self._query:
            return
        # A manually edited query is name-based — drop any pinned uploader id.
        self._uploader_id = 0
        self._query = q
        self._page = 0
        self._set_section_for_search()
        self._reload()

    def _set_section_for_search(self):
        # Searching only applies to Browse; switch there if elsewhere.
        if self._section != "Browse":
            self._section = "Browse"
            self._update_section_buttons()
            self._update_browse_controls_visibility()

    # -- pagination ---------------------------------------------------------
    def _page_size(self) -> int:
        return int(self._page_size_choice)

    def _on_page_size_changed(self, label: str):
        try:
            size = int(label)
        except (TypeError, ValueError):
            return
        if size == self._page_size_choice:
            return
        self._page_size_choice = size
        self._page = 0
        try:
            from Utils.ui_config import save_nexus_page_size
            save_nexus_page_size(size)
        except Exception:
            pass
        self._reload()

    def _prev_page(self):
        if self._page > 0:
            self._page -= 1
            self._reload()

    def _next_page(self):
        # Only allow next when the last page filled (more likely exist).
        if len(self._entries) >= self._page_size():
            self._page += 1
            self._reload()

    def _jump_to_page(self):
        txt = self._page_edit.text().strip()
        if txt.isdigit():
            self._page = max(0, int(txt) - 1)
            self._reload()

    # -- fetch --------------------------------------------------------------
    def set_game(self, game, domain):
        """Retarget this browser at a different game (game switched while the tab
        is open). Resets navigation + filters (categories differ per game) and
        re-fetches categories + the Browse grid for the new domain."""
        # Pending browser-download watches would install into the NEW game's
        # modlist — stop them (and their progress cards) instead. Stop the
        # browser-download batch first, or cancelling its current watch would
        # open the next file's page.
        self._stop_manual_batch(quiet=True)
        self._cancel_manual_watches()
        # A selection (or a batch still fetching file lists) belongs to the
        # old game's mods.
        self._batch_token += 1
        self._batch_busy = False
        self._selected.clear()
        self._update_selection_bar()
        self._game = game
        self._domain = domain or ""
        # Reset navigation + search + filter state to the new game's defaults.
        self._section = "Browse"
        self._page = 0
        self._query = ""
        self._selected_categories = []
        # Languages aren't per-game (fixed list, no reload needed) but the
        # selection itself resets with everything else on a game switch.
        # set_state's emit defaults to False, so this doesn't trigger a
        # reload per checkbox — _reload() below covers it once.
        self._selected_languages = []
        for cb in self._lang_checks:
            cb.set_state(0)
        self._time_days = None
        # Drop any custom "Since <date>" range and restore the preset list.
        if self._custom_time_label:
            self._custom_time_label = None
            self._custom_time_date = None
            self._time_sel.set_items(
                list(self._time_label_map()), current=self.tr("All time"))
        self._fetch_token += 1              # invalidate any in-flight fetch
        # Clear the search box without re-triggering a search.
        try:
            self._search.blockSignals(True)
            self._search.clear()
            self._search.blockSignals(False)
        except Exception:
            pass
        # Force categories to reload for the new game.
        self._cats_loaded = False
        while self._cat_layout.count():
            it = self._cat_layout.takeAt(0)
            w = it.widget()
            if w is not None:
                w.deleteLater()
        self._cat_checks.clear()
        self._update_section_buttons()
        self._update_browse_controls_visibility()
        self._load_categories()
        self._reload()

    def _reload(self):
        if not self._domain:
            self._status.setText(self.tr("No Nexus domain for this game."))
            return
        self._fetch_token += 1
        token = self._fetch_token
        self._set_loading(True)
        section = self._section
        page = self._page
        size = self._page_size()
        sort_key = self._sort_key
        time_days = self._time_days
        query = self._query
        mode = self._search_mode
        uploader_id = self._uploader_id
        cats = list(self._selected_categories) or None
        langs = list(self._selected_languages) or None
        domain = self._domain

        def worker():
            entries = []
            status = ""
            try:
                if section == "Browse" and query:
                    if mode == "Author":
                        if uploader_id:
                            # Right-click path: reliable stable-id lookup.
                            entries = self._api.search_mods_by_uploader_id(
                                domain, uploader_id, count=size,
                                offset=page * size, category_names=cats,
                                language_names=langs, sort_key=sort_key)
                        else:
                            # Typed author search: match uploader by name.
                            entries = self._api.search_mods_by_author(
                                domain, query, count=size, offset=page * size,
                                category_names=cats, language_names=langs,
                                sort_key=sort_key)
                        status = f"Mods by '{query}': page {page + 1} ({len(entries)} result(s))"
                    elif query.isdigit():
                        entries = self._api.search_mod_by_id(domain, int(query))
                        status = f"Search '{query}': page {page + 1} ({len(entries)} result(s))"
                    else:
                        entries = self._api.search_mods(
                            domain, query, count=size, offset=page * size,
                            category_names=cats, language_names=langs,
                            sort_key=sort_key)
                        status = f"Search '{query}': page {page + 1} ({len(entries)} result(s))"
                elif section == "Browse":
                    entries = self._api.get_top_mods(
                        domain, count=size, offset=page * size,
                        category_names=cats, language_names=langs,
                        created_since_days=time_days,
                        sort_key=sort_key)
                    status = self.tr("Browse: page {0}").format(page + 1)
                elif section == "Trending":
                    entries = self._api.get_trending_mods_graphql(
                        domain, count=size, offset=page * size,
                        category_names=cats, language_names=langs)
                    status = self.tr("Trending (7 days): page {0}").format(page + 1)
                elif section == "Tracked":
                    entries = self._fetch_user_mods(domain, self._api.get_tracked_mods)
                    status = self.tr("Tracked mods: {0}").format(len(entries))
                elif section == "Endorsed":
                    entries = self._fetch_user_mods(
                        domain, self._api.get_endorsements, only_status="Endorsed")
                    status = self.tr("Endorsed mods: {0}").format(len(entries))
            except Exception as exc:
                self._log(f"Nexus: fetch error: {exc}")
                status = self.tr("Error: {0}").format(exc)
                entries = []
            safe_emit(self._results_ready, entries, status, token)

        threading.Thread(target=worker, daemon=True).start()

    def _fetch_user_mods(self, domain, list_fn, only_status=None):
        """Tracked/Endorsed: list dicts → filter to this game → batch mod info."""
        rows = list_fn() or []
        ids = []
        for r in rows:
            if (r.get("domain_name", "") or "").lower() != domain.lower():
                continue
            if only_status and r.get("status", "") != only_status:
                continue
            mid = r.get("mod_id", 0)
            if mid:
                ids.append((domain, int(mid)))
        if not ids:
            return []
        info_map = self._api.graphql_mod_info_batch(ids)
        out = [info_map[mid] for _d, mid in ids if mid in info_map]
        return out

    def _on_results(self, entries, status, token):
        if token != self._fetch_token:
            return                       # stale
        self._entries = list(entries or [])
        self._status.setText(status)
        self._page_edit.setText(str(self._page + 1))
        self._set_loading(False)
        self._rebuild_cards()
        self._scroll.verticalScrollBar().setValue(0)
        self._update_page_buttons()

    def _set_loading(self, on: bool):
        for w in (self._prev_btn, self._next_btn, self._sort_sel, self._time_sel,
                  self._page_edit, self._perpage_sel):
            w.setEnabled(not on)
        if on:
            self._status.setText(self.tr("Loading…"))
            self._loading_overlay.show_over()
        else:
            self._loading_overlay.hide_overlay()

    def _update_page_buttons(self):
        paged = self._section in ("Browse", "Trending")
        self._prev_btn.setEnabled(paged and self._page > 0)
        self._next_btn.setEnabled(paged and len(self._entries) >= self._page_size())

    # -- cards / grid -------------------------------------------------------
    def _visible_entries(self):
        if self._show_adult:
            return self._entries
        return [e for e in self._entries
                if not getattr(e, "contains_adult_content", False)]

    def _installed_ids(self) -> set:
        """Nexus mod IDs already installed in the active profile's staging for
        this game's domain. Recomputed each card rebuild / profile change."""
        game = self._game
        if game is None or not getattr(game, "is_configured", lambda: False)():
            return set()
        try:
            from pathlib import Path

            from Nexus.nexus_meta import scan_installed_mods
            staging = game.get_effective_mod_staging_path()
            if not staging or not Path(staging).is_dir():
                return set()
            domain = (self._domain or "").lower()
            return {
                m.mod_id for m in scan_installed_mods(Path(staging))
                if m.mod_id > 0
                and (not domain or (m.game_domain or "").lower() == domain)
            }
        except Exception:
            return set()

    def _rebuild_cards(self):
        for c in self._cards:
            c.setParent(None)
        self._cards.clear()
        installed = self._installed_ids()
        for e in self._visible_entries():
            card = NexusModCard(e, self._on_view, self._on_install,
                                on_context=self._show_card_menu,
                                is_installed=e.mod_id in installed,
                                on_select=self._on_card_selected,
                                selected=e.mod_id in self._selected)
            if e.mod_id in self._manual_watchers:
                card.set_watching(True)
            self._cards.append(card)
            self._thumbs.request(e.mod_id, getattr(e, "picture_url", "") or "")
        self._cols = 0
        self._relayout()

    def refresh_installed(self):
        """Recompute installed IDs and flip card buttons. Call on profile change
        and after an install completes — the browser tab persists across both."""
        installed = self._installed_ids()
        for card in self._cards:
            card.set_installed(card.entry.mod_id in installed)

    def _cols_for_width(self) -> int:
        vp = self._scroll.viewport().width()
        slot = CARD_W + self._grid.spacing()
        return max(1, (vp - 32) // slot)

    def _relayout(self):
        cols = self._cols_for_width()
        while self._grid.count():
            self._grid.takeAt(0)
        # Center the row group: cards live in columns 1..cols, and equal-stretch
        # spacer columns on both sides (0 and cols+1) push the block to center.
        for i, card in enumerate(self._cards):
            self._grid.addWidget(card, i // cols, 1 + (i % cols),
                                 Qt.AlignTop | Qt.AlignHCenter)
            card.show()
        for c in range(self._grid.columnCount()):
            self._grid.setColumnStretch(c, 0)
        self._grid.setColumnStretch(0, 1)
        self._grid.setColumnStretch(cols + 1, 1)
        self._cols = cols

    def _on_thumb(self, mod_id, pm):
        for card in self._cards:
            if card.entry.mod_id == mod_id:
                card.set_thumbnail(pm)

    def eventFilter(self, obj, event):
        if obj is self._scroll and event.type() == QEvent.Resize:
            if self._cols_for_width() != self._cols:
                self._relayout()
        return super().eventFilter(obj, event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._cols_for_width() != self._cols:
            self._relayout()

    # -- card actions -------------------------------------------------------
    def _mod_url(self, entry) -> str:
        dom = getattr(entry, "domain_name", "") or self._domain
        return f"https://www.nexusmods.com/{dom}/mods/{entry.mod_id}"

    def _on_view(self, entry):
        from Utils.xdg import open_url
        open_url(self._mod_url(entry), log_fn=self._log)

    def _show_card_menu(self, entry, global_pos):
        menu = QMenu(self)
        menu.addAction(self.tr("Open on Nexus"), lambda: self._on_view(entry))
        # _on_install toggles: while a browser-download watch is pending for
        # this mod, the same action cancels it instead.
        menu.addAction(
            self.tr("Cancel download detection")
            if entry.mod_id in self._manual_watchers else self.tr("Install"),
            lambda: self._on_install(entry))
        # Browse by the uploader's stable account id (reliable — survives a
        # rename and can't be spoofed via the free-text `author` field). Fall
        # back to the display name / author only for a label when no id is
        # available (e.g. a REST-sourced entry without uploader.memberId).
        uploader_id = int(getattr(entry, "uploader_id", 0) or 0)
        uploader_name = (getattr(entry, "uploaded_by", "") or "").strip() \
            or (getattr(entry, "author", "") or "").strip()
        if uploader_id or uploader_name:
            menu.addAction(
                self.tr("Mods by this author"),
                lambda: self._browse_author(uploader_name, uploader_id))
        if self._section == "Tracked":
            menu.addAction(self.tr("Untrack"), lambda: self._user_action(
                "untrack", entry))
        else:
            menu.addAction(self.tr("Track Mod"), lambda: self._user_action(
                "track", entry))
        if self._section == "Endorsed":
            menu.addAction(self.tr("Abstain"), lambda: self._user_action(
                "abstain", entry))
        menu.exec(global_pos)

    def _browse_author(self, author: str, uploader_id: int = 0):
        """List all mods by an uploader in the Browse section. Triggered from a
        card's right-click menu. When *uploader_id* is given, search uses the
        stable account id; *author* is only the human-readable label shown in
        the search field."""
        author = (author or "").strip()
        uploader_id = int(uploader_id or 0)
        if not author and not uploader_id:
            return
        # Switch to Browse first — _set_section clears the query and resets the
        # mode (incl. the pinned uploader id), so do it before we set up below.
        if self._section != "Browse":
            self._set_section("Browse")
        # Enter Author mode and run the search. Pin the uploader id so the worker
        # takes the reliable id path rather than the typed-name path.
        self._search_mode = "Author"
        self._uploader_id = uploader_id
        self._mode_sel.set_current(self._mode_label_author)
        self._search.setPlaceholderText(self.tr("Search by author…"))
        self._search.blockSignals(True)
        self._search.setText(author)
        self._search.blockSignals(False)
        # Use a non-empty query so the worker enters the search branch even when
        # only an id is known (fall back to the id string as a last resort).
        self._query = author or str(uploader_id)
        self._page = 0
        self._reload()

    def _user_action(self, kind: str, entry):
        domain = getattr(entry, "domain_name", "") or self._domain
        mod_id = entry.mod_id

        def worker():
            try:
                if kind == "track":
                    self._api.track_mod(domain, mod_id)
                    self._log(f"Nexus: tracking {entry.name}")
                elif kind == "untrack":
                    self._api.untrack_mod(domain, mod_id)
                    self._log(f"Nexus: untracked {entry.name}")
                elif kind == "abstain":
                    self._api.abstain_mod(domain, mod_id,
                                          getattr(entry, "version", ""))
                    self._log(f"Nexus: abstained {entry.name}")
            except Exception as exc:
                self._log(f"Nexus: {kind} error: {exc}")

        threading.Thread(target=worker, daemon=True).start()

    # -- multi-select + "Download selected" -----------------------------------
    def _on_card_selected(self, entry, on: bool):
        if on:
            self._selected[entry.mod_id] = entry
        else:
            self._selected.pop(entry.mod_id, None)
        self._update_selection_bar()

    def _clear_selection(self):
        self._selected.clear()
        for card in self._cards:
            card.set_selected(False)
        self._update_selection_bar()

    def _update_selection_bar(self):
        n = len(self._selected)
        running = bool(self._manual_batch_key)
        parts = []
        if n:
            parts.append(self.tr("{0} mod(s) selected").format(n))
        if running:
            at = self._manual_batch_total - len(self._manual_batch)
            parts.append(self.tr(
                "Browser downloads: file {0} of {1}. Click Slow download on "
                "the Nexus page that opened; the next page opens once the "
                "file has arrived.").format(at, self._manual_batch_total))
        elif self._batch_busy:
            parts.append(self.tr("Preparing the download…"))
        self._sel_label.setText("   ·   ".join(parts))
        self._sel_clear_btn.setVisible(n > 0)
        pal = active_palette()
        if running:
            self._sel_dl_btn.setText(self.tr("Stop after this file"))
            self._sel_dl_btn.setEnabled(True)
            # Red — this button now stops the in-flight batch, same as a
            # card's own Install button turning into a red Cancel while
            # watching a browser download.
            danger = _c(pal, "BTN_DANGER")
            self._sel_dl_btn.setStyleSheet(
                f"QToolButton{{background:{danger}; color:{contrast_text(danger)};"
                f" font-weight:600; border:none; border-radius:4px; padding:4px 10px;}}"
                f"QToolButton:hover{{background:{danger};}}")
        else:
            self._sel_dl_btn.setText(self.tr("Download selected"))
            # Green — the primary action, same weight as a card's Install button.
            success = _c(pal, "BTN_SUCCESS")
            success_hov = _c(pal, "BTN_SUCCESS_HOV")
            grey = _c(pal, "BTN_GREY")
            self._sel_dl_btn.setStyleSheet(
                f"QToolButton{{background:{success}; color:{contrast_text(success)};"
                f" font-weight:600; border:none; border-radius:4px; padding:4px 10px;}}"
                f"QToolButton:hover{{background:{success_hov};}}"
                f"QToolButton:disabled{{background:{grey}; color:{_c(pal, 'TEXT_DIM')};}}")
            self._sel_dl_btn.setEnabled(n > 0 and not self._batch_busy)
        self._sel_bar.setVisible(bool(n or running or self._batch_busy))

    def _on_selection_action(self):
        if self._manual_batch_key:
            self._stop_manual_batch()
        else:
            self._download_selected()

    def _download_selected(self):
        """Fetch every selected mod's file list (and the premium status) on a
        worker, then open the batch chooser."""
        if self._batch_busy or not self._selected:
            return
        entries = list(self._selected.values())
        self._batch_busy = True
        self._batch_token += 1
        token = self._batch_token
        default_domain = self._domain
        self._update_selection_bar()
        self._log(f"Nexus: fetching file lists for {len(entries)} mod(s)…")

        def files_for(entry):
            dom = getattr(entry, "domain_name", "") or default_domain
            try:
                return list(self._api.get_mod_files(dom, entry.mod_id).files)
            except Exception as exc:
                self._log(f"Nexus: couldn't fetch files for "
                          f"{entry.name or entry.mod_id}: {exc}")
                return None

        def work():
            premium = self._resolve_premium()
            with ThreadPoolExecutor(max_workers=4) as pool:
                files = list(pool.map(files_for, entries))
            return (list(zip(entries, files)), premium, token)

        run_in_worker(work, self._batch_ready, name="nexus-batch-files",
                      unpack=True, error_result=(None, None, token))

    def _on_batch_ready(self, mods, premium, token):
        if token != self._batch_token:
            return                       # game switched meanwhile
        if mods is None:
            self._batch_busy = False
            self._log("Nexus: couldn't prepare the download.")
            self._update_selection_bar()
            return
        from gui_qt.nexus.nexus_batch_chooser import NexusBatchChooser

        def _done(plan):
            self._batch_busy = False
            if token != self._batch_token:
                self._update_selection_bar()
                return
            if not plan:
                self._log("Nexus: download selected cancelled.")
                self._update_selection_bar()
                return
            self._clear_selection()
            if premium:
                self._start_batch_downloads(plan)
            else:
                self._start_manual_batch(plan)
            self._update_selection_bar()

        NexusBatchChooser.show_over(self, mods, _done)

    def _start_batch_downloads(self, plan):
        """Premium: download every picked file, a few at a time (the
        collections' concurrency setting). A mod's files install together once
        all of them are in; single-file mods install as soon as they land."""
        try:
            from Utils.ui_config import load_collection_settings
            limit = max(1, int(load_collection_settings().get("max_concurrent", 8)))
        except Exception:
            limit = 4
        sem = threading.BoundedSemaphore(limit)
        n_files = sum(len(files) for _e, files in plan)
        self._log(f"Nexus: downloading {n_files} file(s) from {len(plan)} "
                  f"mod(s), up to {limit} at a time…")
        for entry, files in plan:
            keys = [self._start_download(entry, f, sem=sem) for f in files]
            if len(keys) > 1:
                self._separate_names.update(zip(keys, separate_mod_names(entry, files)))
                # Safe to register after starting: completions reach
                # _on_download_done through a queued signal, which can't run
                # until this UI-thread method returns.
                group = {"keys": keys, "results": {},
                         "name": entry.name or f"Mod {entry.mod_id}"}
                for k in keys:
                    self._batch_groups[k] = group

    def _start_manual_batch(self, plan):
        """Non-premium: Nexus needs a click on its site for every file, so open
        one file's download page at a time and move on once the folder watcher
        has picked it up (or it was cancelled / timed out)."""
        self._manual_batch = [(e, f) for e, files in plan for f in files]
        self._manual_batch_names = {
            (e.mod_id, f.file_id): n
            for e, files in plan if len(files) > 1
            for f, n in zip(files, separate_mod_names(e, files))}
        self._manual_batch_total = len(self._manual_batch)
        self._log(f"Nexus: {self._manual_batch_total} file(s) to download in "
                  f"your browser, one at a time.")
        self._advance_manual_batch()

    def _advance_manual_batch(self):
        self._manual_batch_key = ""
        if not self._manual_batch:
            if self._manual_batch_total:
                self._log("Nexus: browser download batch finished.")
            self._manual_batch_total = 0
            self._update_selection_bar()
            return
        entry, file = self._manual_batch.pop(0)
        # Set the key only after _open_manual_file: it cancels any older watch
        # for the same mod first, and that must not count as this file ending.
        key = self._open_manual_file(entry, file)
        name = getattr(self, "_manual_batch_names", {}).get((entry.mod_id, file.file_id))
        if key and name:
            self._separate_names[key] = name
        self._manual_batch_key = key or ""
        self._update_selection_bar()

    def _stop_manual_batch(self, quiet: bool = False):
        """Drop the files not yet opened. The current file's watch keeps
        running — its download may already be under way in the browser."""
        pending = len(self._manual_batch)
        was_running = bool(self._manual_batch_key)
        self._manual_batch = []
        self._manual_batch_total = 0
        self._manual_batch_key = ""
        if was_running and not quiet:
            self._log(f"Nexus: stopped the browser download batch "
                      f"({pending} file(s) not opened).")
        self._update_selection_bar()

    # -- install (premium check → file pick → download → install queue) ----
    def _on_install(self, entry):
        if entry.mod_id in self._manual_watchers:
            # Waiting for this mod's browser download — the click cancels the
            # watch (e.g. it can't recognise the file). Click again to retry.
            self.cancel_manual_watch(entry.mod_id)
            self._log(f"Nexus: cancelled download detection for "
                      f"{entry.name or entry.mod_id}.")
            return
        if self._installing:
            self._log("Nexus: an install is already in progress.")
            return
        self._installing = True
        mod_id = entry.mod_id
        name = entry.name or f"Mod {mod_id}"
        self._log(f"Nexus: preparing install for {name}…")

        run_in_worker(lambda: (entry, self._resolve_premium()),
                      self._premium_checked, name="nexus-premium-check",
                      unpack=True, error_result=(entry, None))

    def _resolve_premium(self) -> bool:
        """Worker thread: is this account premium (direct downloads)?"""
        from Utils.ui_config import load_nexus_last_premium, save_nexus_last_premium
        try:
            premium = bool(self._api.validate().is_premium)
            try:
                save_nexus_last_premium(premium)
            except Exception:
                pass
        except Exception as exc:
            # GH#278: a transient validate() failure (network hiccup, rate
            # limit — most likely to hit the very first Nexus call of a
            # session, racing _ensure_nexus_api()'s own startup validate())
            # must not silently demote a premium user to manual mode —
            # fall back to the last successfully-validated status.
            premium = bool(load_nexus_last_premium())
            self._log(f"Nexus: premium check failed: {exc} — using "
                      f"last-known status ({'premium' if premium else 'not premium'})")
        if premium:
            # [dev] force_manual_install = true → exercise the manual
            # browser-download flow (same switch the collections use).
            from Utils.ui_config import load_force_manual_install
            if load_force_manual_install():
                self._log("Nexus: [dev] force_manual_install — using the "
                          "manual browser-download flow.")
                premium = False
        return premium

    def _on_premium_checked(self, entry, is_premium):
        domain = getattr(entry, "domain_name", "") or self._domain
        mod_id = entry.mod_id
        if not is_premium:
            # Non-premium (or unknown): the user downloads on the site. Fetch
            # the file list first so a folder watcher can recognise the archive
            # and auto-install it when it lands (manual collection installer
            # parity); the files page opens once the list is in.
            run_in_worker(
                lambda: (entry, list(self._api.get_mod_files(domain, mod_id).files)),
                self._manual_files_ready, name="nexus-manual-files",
                unpack=True, error_result=(entry, None))
            return
        # Premium: fetch the file list on a worker → back to UI for the chooser.
        run_in_worker(
            lambda: (entry, list(self._api.get_mod_files(domain, mod_id).files)),
            self._files_ready, name="nexus-file-list",
            unpack=True, error_result=(entry, []))

    # -- non-premium: file chooser → file's download page + folder watch ----
    def _on_manual_files_ready(self, entry, files):
        """UI thread (non-premium install): pick the file (same chooser as the
        premium path), open ITS download page directly, and watch the download
        folders so the browser download auto-installs when it arrives.
        'Download with Mod Manager' still works too — that comes back as an
        nxm:// link, which cancels this watch (see app._handle_nxm)."""
        from gui_qt.nexus.nexus_file_chooser import NexusFileChooser, installable_files
        picks = installable_files(files or [])
        if not picks:
            # No file list (API error) or nothing installable: fall back to
            # the plain files page — no watch possible without expected files.
            from Utils.xdg import open_url
            self._installing = False
            open_url(f"{self._mod_url(entry)}?tab=files", log_fn=self._log)
            self._log("Nexus: premium required for direct download — opened "
                      "the files page (couldn't fetch the file list, so the "
                      "download won't auto-install; use 'Download with Mod "
                      "Manager' or the Downloads tab).")
            return
        if len(picks) > 1:
            def _picked(chosen):
                if not chosen:
                    self._log("Nexus: install cancelled.")
                    self._installing = False
                    return
                if len(chosen) == 1:
                    self._open_manual_file(entry, chosen[0])
                    return
                self._installing = False
                self._start_manual_batch([(entry, chosen)])

            NexusFileChooser.show_over(
                self, entry.name or f"Mod {entry.mod_id}", picks, _picked, multi=True)
        else:
            self._open_manual_file(entry, picks[0])

    def _open_manual_file(self, entry, file):
        """Install the chosen file via the shared start_manual_install flow:
        skip the browser when the archive is already downloaded, else open the
        file's download page (file_id deep-link) + watch the download folders."""
        from Nexus.manual_download_watch import start_manual_install
        from Utils.xdg import open_url
        self._installing = False
        domain = getattr(entry, "domain_name", "") or self._domain
        mod_id = entry.mod_id
        name = entry.name or f"Mod {mod_id}"
        self.cancel_manual_watch(mod_id)    # re-click → fresh watch
        self._dl_seq += 1
        dl_key = f"nxb-man-{self._dl_seq}"
        # Indeterminate card while waiting; switches to real bytes once the
        # watcher can see the in-flight browser download.
        self._progress_fn(dl_key, name, 0, 0)
        watchers = self._manual_watchers

        # All three callbacks run on the WATCHER thread — marshal via Signals.
        def _claim() -> bool:
            # Only the watch that still owns the slot may emit completion —
            # a watch cancelled or replaced by a re-click must stay silent
            # (double install / clobbering the new watch's progress card).
            t = watchers.pop(mod_id, None)
            if t is None:
                return False
            if t[1] != dl_key:
                watchers[mod_id] = t   # a newer watch owns the slot
                return False
            return True

        def on_archive(path, meta, _file):
            if not _claim():
                return
            safe_emit(self._download_done, str(path), meta, dl_key)
            safe_emit(self._manual_watch_ended, mod_id, dl_key)

        def on_progress(done, total):
            safe_emit(self._download_progress, dl_key, name, int(done), int(total))

        def on_timeout():
            if not _claim():
                return
            self._log(f"Nexus: stopped waiting for a browser download of "
                      f"{name} (nothing arrived — install it from the "
                      f"Downloads tab once downloaded).")
            safe_emit(self._download_done, None, None, dl_key)
            safe_emit(self._manual_watch_ended, mod_id, dl_key)

        watcher, _already = start_manual_install(
            api=self._api, game_domain=domain, mod_id=mod_id, files=[file],
            open_url_fn=lambda u: open_url(u, log_fn=self._log),
            log_fn=self._log, log_label=file.file_name,
            mod_info=entry,          # card entry IS the NexusModInfo — no fetch
            on_archive=on_archive, on_progress=on_progress,
            on_timeout=on_timeout,
            cache_dir=get_download_cache_dir_for_game(
                getattr(self._game, "name", "") or ""))
        watchers[mod_id] = (watcher, dl_key)
        self._set_card_watching(mod_id, True)
        return dl_key

    def cancel_manual_watch(self, mod_id: int):
        """Stop a pending browser-download watch (no-op if none). Called on
        re-click, and by the app when an nxm:// download for the same mod
        arrives — the nxm flow installs it, so the watch must not."""
        t = self._manual_watchers.pop(int(mod_id or 0), None)
        if t is not None:
            watcher, dl_key = t
            watcher.stop()
            self._progress_fn(dl_key, "", 0, -1)
            self._set_card_watching(int(mod_id or 0), False)
            # The batch's current file was cancelled (card Cancel, or its
            # nxm:// link arrived and that flow installs it) → next file.
            if dl_key and dl_key == self._manual_batch_key:
                self._advance_manual_batch()

    def _cancel_manual_watches(self):
        for mod_id in list(self._manual_watchers):
            self.cancel_manual_watch(mod_id)

    def _on_manual_watch_ended(self, mod_id: int, dl_key: str):
        self._set_card_watching(mod_id, False)
        if dl_key and dl_key == self._manual_batch_key:
            self._advance_manual_batch()

    def _set_card_watching(self, mod_id: int, watching: bool):
        for card in self._cards:
            if card.entry.mod_id == mod_id:
                card.set_watching(watching)

    def _on_files_ready(self, entry, files):
        """UI thread: pick the file to install. Main/optional/misc; >1 → chooser."""
        from gui_qt.nexus.nexus_file_chooser import NexusFileChooser, installable_files
        picks = installable_files(files)
        if not picks:
            self._log("Nexus: no downloadable files found.")
            self._installing = False
            return
        if len(picks) > 1:
            def _picked(chosen):
                if not chosen:
                    self._log("Nexus: install cancelled.")
                    self._installing = False
                    return
                if len(chosen) == 1:
                    self._begin_single_download(entry, chosen[0])
                    return
                self._installing = False
                self._start_batch_downloads([(entry, chosen)])

            NexusFileChooser.show_over(
                self, entry.name or f"Mod {entry.mod_id}", picks, _picked, multi=True)
        else:
            self._begin_single_download(entry, picks[0])

    def _begin_single_download(self, entry, file):
        self._start_download(entry, file)
        # The download is underway on its own thread with its own progress
        # card — release the guard so the user can queue up the next mod
        # while this one downloads/installs (installs serialise in the app's
        # pending-install queue).
        self._installing = False

    def _start_download(self, entry, file, sem=None) -> str:
        """Download *file* on a worker thread; returns its progress key. With
        *sem* (a batch's semaphore) the worker waits for a free slot first."""
        domain = getattr(entry, "domain_name", "") or self._domain
        name = entry.name or f"Mod {entry.mod_id}"
        dl_label = file.file_name or name
        self._dl_seq += 1
        dl_key = f"nxb-{self._dl_seq}"
        self._log(f"Nexus: downloading {dl_label}…")
        # Show the popup immediately (indeterminate) so there's feedback even
        # before the first progress callback arrives.
        self._progress_fn(dl_key, dl_label, 0, 0)

        def worker():
            archive = None
            meta = None
            if sem is not None:
                sem.acquire()
            try:
                from Nexus.nexus_download import NexusDownloader
                from Utils.config_paths import get_download_cache_dir_for_game
                # Download into the per-game CACHE folder (the Downloads tab
                # scans this), matching the Tk Nexus browser — NOT ~/Downloads.
                dest = get_download_cache_dir_for_game(
                    getattr(self._game, "name", "") or "")
                size = (file.size_in_bytes or 0) or (file.size_kb * 1024)
                result = NexusDownloader(self._api, download_dir=dest).download_file(
                    game_domain=domain, mod_id=entry.mod_id, file_id=file.file_id,
                    dest_dir=dest, known_file_name=file.file_name,
                    expected_size_bytes=size,
                    progress_cb=lambda d, t: safe_emit(
                        self._download_progress, dl_key, dl_label, int(d), int(t)))
                if result.success and result.file_path is not None:
                    archive = str(result.file_path)
                    # Build the meta from the KNOWN mod_id/file_id (the archive
                    # name can mis-parse), like the Tk browser — so the installed
                    # meta.ini records the right id and Reinstall detection works.
                    try:
                        from Nexus.nexus_meta import build_meta_from_download
                        meta = build_meta_from_download(
                            game_domain=domain, mod_id=entry.mod_id,
                            file_id=file.file_id, archive_name=result.file_name,
                            mod_info=entry, file_info=file)
                    except Exception:
                        meta = None
                else:
                    self._log(f"Nexus: download failed: "
                              f"{result.error or 'unknown error'}")
            except Exception as exc:
                self._log(f"Nexus: download error: {exc}")
            finally:
                if sem is not None:
                    sem.release()
            safe_emit(self._download_done, archive, meta, dl_key)

        threading.Thread(target=worker, daemon=True).start()
        return dl_key

    def _on_download_progress(self, key, name, downloaded, total):
        """UI thread: forward download bytes to this download's progress card."""
        self._progress_fn(key, name, downloaded, total)

    def _on_download_done(self, archive, meta, dl_key):
        """UI thread: hand the downloaded archive (+ its prebuilt meta) to the
        app's install queue."""
        # Hide this download's card (the install queue shows its own progress).
        self._progress_fn(dl_key, "", 0, -1)
        group = self._batch_groups.pop(dl_key, None)
        if group is not None:
            # One file of a multi-file batch mod: wait for its siblings, then
            # install them together in chooser order (main before optionals).
            group["results"][dl_key] = (archive, meta)
            if len(group["results"]) < len(group["keys"]):
                return
            paths, metas, names = [], {}, {}
            for k in group["keys"]:
                a, m = group["results"][k]
                name = self._separate_names.pop(k, None)
                if a:
                    paths.append(a)
                    if m is not None:
                        metas[a] = m
                    if name:
                        names[a] = name
            if paths:
                self._log(f"Nexus: downloaded {len(paths)} file(s) for "
                          f"{group['name']}; installing…")
                self._install_fn(paths, metas or None, preferred_names=names or None)
            return
        name = self._separate_names.pop(dl_key, None)
        if not archive:
            return
        self._log(f"Nexus: downloaded → {archive}; installing…")
        self._install_fn([archive], {archive: meta} if meta is not None else None,
                         preferred_names={archive: name} if name else None)
