"""The tab shown after picking a ``.wabbajack`` file: what the modlist is,
where its downloads come from, and the preflight result. A modlist that
ships several MO2 profiles (e.g. GOG and Steam variants, or the 17 versions
the VtMB list "Fashionista - Steam" ships) shows a checkable profile list
with nothing preselected: tick as many as you want and each becomes its own
Mosaic profile, sharing one copy of the mods. Install is only enabled when no
check blocks and, if there's a list, a profile is ticked; a LoversLab login is offered in place when
preflight asks for one (the controller re-runs preflight afterwards via
:meth:`set_checks`).
"""

from __future__ import annotations

from collections import Counter

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from gui_qt.theme.theme_qt import _c, active_palette
from Utils.collections.collection_manifest import fmt_size
from Utils.collections.collection_preflight import blocking_failures
from Utils.wabbajack.wabbajack_manifest import (
    ManualState,
    ModList,
    UnknownState,
    mosaic_game_for,
)
from Utils.wabbajack.wabbajack_preflight import FIX_LOVERSLAB_LOGIN

_SOURCE_LABELS = {
    "NexusState": "Nexus Mods", "HttpState": "Direct link", "WabbajackCDNState": "Wabbajack CDN",
    "GoogleDriveState": "Google Drive", "MediaFireState": "MediaFire", "MegaState": "Mega",
    "LoversLabState": "LoversLab", "ManualState": "Manual download",
    "GameFileSourceState": "Game files",
}


def source_breakdown(modlist: ModList, used: "set[str] | None" = None) -> str:
    """Archives per source, for the archives the install reads (*used*; None =
    every archive in the list)."""
    counts = Counter(
        (a.state.type_name.split(",")[0] or "Unknown") if isinstance(a.state, UnknownState)
        else _SOURCE_LABELS.get(type(a.state).__name__, type(a.state).__name__)
        for a in modlist.archives if used is None or a.hash in used)
    return " · ".join(f"{label}: {n}" for label, n in counts.most_common())


def download_summary(modlist: ModList, used: "set[str] | None", cache_dir) -> str:
    """The header line: what the install reads and what's left to download."""
    from Utils.wabbajack.wabbajack_install import download_status
    st = download_status(modlist, used, cache_dir)
    parts = [f"{st.archives} archives"]
    if st.to_fetch:
        parts.append(f"{st.to_fetch} to download ({fmt_size(st.to_fetch_bytes)})")
    else:
        parts.append("nothing to download")
    if st.cached:
        parts.append(f"{st.cached} already downloaded ({fmt_size(st.cached_bytes)})")
    if st.game_files:
        parts.append(f"{st.game_files} from the game's own files")
    parts.append(f"about {fmt_size(modlist.total_install_size)} installed")
    return " · ".join(parts)


class WabbajackImportView(QWidget):
    def __init__(self, modlist: ModList, checks, *, on_install, on_login,
                 profiles=(), repair_profiles=(), preselect=(), on_repair=None,
                 update_profiles=(), update_from="", on_update=None,
                 on_verify=None, on_manual=None, on_checks_changed=None,
                 download_cache=None, used_archives=None, fresh_archives=None, parent=None):
        """``on_install(profiles)`` gets the ticked profile names, or ``[]``
        when the modlist has at most one profile (``profiles``).
        ``repair_profiles`` names existing Mosaic profiles installed from this
        same modlist and ``preselect`` the MO2 profiles they came from;
        ``on_repair()`` then builds only their missing files, and
        ``on_verify()`` checks their files against the modlist.
        ``update_profiles`` names existing profiles installed from the older
        version ``update_from`` of this modlist; ``on_update()`` updates them
        in place."""
        super().__init__(parent)
        self._blocked = False
        self._installing = False
        self._modlist = modlist
        self._on_manual = on_manual
        self._on_checks_changed = on_checks_changed
        # The game's download cache, where an earlier install keeps the manual
        # archives it found (see ManualDownloadQueue).
        self._download_cache = download_cache
        # Hashes of the archives the install reads (None = all of them).
        self._existing_archives = used_archives
        self._fresh_archives = fresh_archives
        self.used_archives = used_archives
        # Built on first use and kept alive across set_checks() rebuilds: it
        # owns a running folder watch and a hash cache worth keeping.
        self._manual_panes = {}
        self._manual_pane = None
        self._target = None
        self._new_profile = not (repair_profiles or update_profiles)
        self._profile_picker = None
        self._update_note = None
        self._on_repair = on_repair
        self._repair_btn = None
        self._update_btn = None
        self._verify_btn = None
        self._profile_list = None
        self._on_install = on_install
        self._on_login = on_login
        p = active_palette()
        self._p = p

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        outer.addWidget(scroll)
        body = QWidget()
        scroll.setWidget(body)
        v = QVBoxLayout(body)
        v.setContentsMargins(24, 20, 24, 20)
        v.setSpacing(10)

        title = QLabel(modlist.name or self.tr("Untitled modlist"))
        title.setStyleSheet(f"color:{_c(p,'TEXT_MAIN')}; font-weight:600; font-size:20px;")
        title.setWordWrap(True)
        v.addWidget(title)

        game = mosaic_game_for(modlist.game_type) or modlist.game_type or self.tr("unknown game")
        facts = [self.tr("by {0}").format(modlist.author) if modlist.author else "",
                 self.tr("version {0}").format(modlist.version) if modlist.version else "",
                 game]
        sub = QLabel(" · ".join(f for f in facts if f))
        sub.setStyleSheet(f"color:{_c(p,'TEXT_DIM')}; font-size:13px;")
        v.addWidget(sub)

        if not self._new_profile:
            self._target = QComboBox()
            self._target.setAccessibleName(self.tr("Installation target"))
            self._target.addItems([self.tr("Existing profiles"), self.tr("New profile")])
            v.addWidget(self._target, alignment=Qt.AlignLeft)

        self._sizes = QLabel()
        self._sizes.setToolTip(self.tr(
            "Counts the archives the install reads. A file counts as downloaded "
            "when the download cache has it under its name at the right size; "
            "the install checks each one before using it."))
        self._sizes.setStyleSheet(f"color:{_c(p,'TEXT_MAIN')}; font-size:13px;")
        v.addWidget(self._sizes)
        self._sources = QLabel()
        self._sources.setWordWrap(True)
        self._sources.setStyleSheet(f"color:{_c(p,'TEXT_DIM')}; font-size:12px;")
        v.addWidget(self._sources)
        self._refresh_header()

        if update_profiles:
            self._update_note = QLabel(self.tr(
                "The update may need a few more downloads after it checks the installed files."))
            self._update_note.setWordWrap(True)
            self._update_note.setStyleSheet(f"color:{_c(p,'TEXT_DIM')}; font-size:13px;")
            v.addWidget(self._update_note)

        if modlist.description:
            desc = QLabel(modlist.description)
            desc.setWordWrap(True)
            desc.setTextFormat(Qt.PlainText)
            desc.setStyleSheet(f"color:{_c(p,'TEXT_MAIN')}; font-size:13px; margin-top:6px;")
            v.addWidget(desc)

        if len(profiles) > 1:
            self._profile_picker = QWidget()
            picker = QVBoxLayout(self._profile_picker)
            picker.setContentsMargins(0, 0, 0, 0)
            v.addWidget(self._profile_picker)
            pick_title = QLabel(self.tr("Profile"))
            pick_title.setStyleSheet(
                f"color:{_c(p,'TEXT_MAIN')}; font-weight:600; font-size:14px; margin-top:10px;")
            picker.addWidget(pick_title)
            pick_note = QLabel(self.tr(
                "This modlist comes in several versions with different mods and load "
                "orders. Tick the ones you want: each becomes its own profile in "
                "Mosaic, and they share one copy of the mods."))
            pick_note.setWordWrap(True)
            pick_note.setStyleSheet(f"color:{_c(p,'TEXT_DIM')}; font-size:13px;")
            picker.addWidget(pick_note)
            self._profile_list = QListWidget()
            self._profile_list.setMaximumHeight(220)
            self._profile_list.setSelectionMode(QListWidget.NoSelection)
            preselected = {str(s) for s in preselect}
            for name in profiles:
                item = QListWidgetItem(name, self._profile_list)
                item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
                item.setCheckState(Qt.Checked if name in preselected else Qt.Unchecked)
            self._profile_list.itemChanged.connect(lambda _i: self._refresh_install())
            picker.addWidget(self._profile_list)
            picks = QHBoxLayout()
            for label, state in ((self.tr("Select all"), Qt.Checked),
                                 (self.tr("Select none"), Qt.Unchecked)):
                btn = QPushButton(label)
                btn.setObjectName("FormButton")
                btn.setCursor(Qt.PointingHandCursor)
                btn.clicked.connect(lambda _c=False, s=state: self._set_all(s))
                picks.addWidget(btn)
            picks.addStretch(1)
            picker.addLayout(picks)

        checks_title = QLabel(self.tr("Before installing"))
        checks_title.setStyleSheet(
            f"color:{_c(p,'TEXT_MAIN')}; font-weight:600; font-size:14px; margin-top:10px;")
        v.addWidget(checks_title)
        self._checks_box = QVBoxLayout()
        self._checks_box.setSpacing(6)
        v.addLayout(self._checks_box)
        v.addStretch(1)

        bar = QHBoxLayout()
        bar.setContentsMargins(24, 8, 24, 16)
        self._login_btn = QPushButton(self.tr("Log in to LoversLab…"))
        self._login_btn.setObjectName("FormButton")
        self._login_btn.setCursor(Qt.PointingHandCursor)
        self._login_btn.clicked.connect(lambda: self._on_login())
        bar.addWidget(self._login_btn)
        bar.addStretch(1)
        if repair_profiles and on_repair is not None:
            self._repair_btn = QPushButton(
                self.tr("Repair '{0}'").format(repair_profiles[0]) if len(repair_profiles) == 1
                else self.tr("Repair {0} profiles").format(len(repair_profiles)))
            self._repair_btn.setObjectName("FormButton")
            self._repair_btn.setCursor(Qt.PointingHandCursor)
            self._repair_btn.setToolTip(self.tr(
                "Keep the files already built in this profile and build only what is missing."))
            self._repair_btn.clicked.connect(
                lambda: self._on_repair())
            bar.addWidget(self._repair_btn)
        if repair_profiles and on_verify is not None:
            self._verify_btn = QPushButton(self.tr("Check files"))
            self._verify_btn.setObjectName("FormButton")
            self._verify_btn.setCursor(Qt.PointingHandCursor)
            self._verify_btn.setToolTip(self.tr(
                "Check every mod file of the installed profile against the modlist "
                "(size and contents), and list the ones that don't match."))
            self._verify_btn.clicked.connect(lambda: on_verify())
            bar.insertWidget(bar.indexOf(self._repair_btn), self._verify_btn)
        updating = bool(update_profiles and on_update is not None)
        if updating:
            self._update_btn = QPushButton(
                self.tr("Update '{0}' from {1}").format(update_profiles[0], update_from)
                if len(update_profiles) == 1
                else self.tr("Update {0} profiles from {1}").format(
                    len(update_profiles), update_from))
            self._update_btn.setObjectName("PrimaryButton")
            self._update_btn.setCursor(Qt.PointingHandCursor)
            self._update_btn.setToolTip(self.tr(
                "Update the installed profile to this version: files that changed are "
                "rebuilt, mods the list dropped are moved to a backup folder, and mods "
                "you added yourself are kept. Saves stay with the profile."))
            self._update_btn.clicked.connect(lambda: on_update())
            bar.addWidget(self._update_btn)
        self._install_btn = QPushButton(self.tr("Install as new profile"))
        self._install_btn.setObjectName("FormButton" if updating else "PrimaryButton")
        self._install_btn.setCursor(Qt.PointingHandCursor)
        self._install_btn.clicked.connect(lambda: self._on_install(self.selected_profiles()))
        bar.addWidget(self._install_btn)
        outer.addLayout(bar)

        self.set_checks(checks)
        if self._target is not None:
            self._target.currentIndexChanged.connect(self._change_target)

    def _refresh_header(self) -> None:
        self._sizes.setText(download_summary(
            self._modlist, self.used_archives, self._download_cache))
        self._sources.setText(source_breakdown(self._modlist, self.used_archives))

    def _change_target(self, index: int) -> None:
        self.stop_manual_queue()
        self._detach_manual_queue()
        self._new_profile = bool(index)
        self.used_archives = self._fresh_archives if index else self._existing_archives
        self._manual_pane = self._manual_panes.get(self._new_profile)
        pane = self._manual_queue()
        other_pane = self._manual_panes.get(not self._new_profile)
        if pane is not None and other_pane is not None:
            pane.restore_resolved(other_pane.resolved())
        self._refresh_header()
        if self._on_checks_changed is not None:
            self._on_checks_changed()
        else:
            self._refresh_install()
        if pane is not None:
            pane.resume()

    def _detach_manual_queue(self) -> None:
        if self._manual_pane is not None:
            self._manual_pane.hide()
            self._manual_pane.setParent(self)

    def set_checks(self, checks) -> None:
        # Lift the queue pane clear of the teardown below: it is mounted inside
        # a check row, and deleting that row would take the pane's live folder
        # watch with it on every re-check.
        self._detach_manual_queue()
        while self._checks_box.count():
            old = self._checks_box.takeAt(0).widget()
            if old is not None:
                # Detach now: deleteLater alone leaves the old row painting
                # (overlapping the new one) until the deferred delete runs.
                old.hide()
                old.setParent(None)
                old.deleteLater()
        for check in checks:
            body = self._manual_queue() if check.key == "manual" else None
            self._checks_box.addWidget(self._check_row(check, body))
        self._login_btn.setVisible(any(c.fix == FIX_LOVERSLAB_LOGIN and not c.ok for c in checks))
        self._blocked = bool(blocking_failures(checks))
        self._refresh_install()

    def _manual_queue(self):
        """The manual-download queue, or None when nothing needs one.

        Matches ``check_sources``' own counting (exactly ``ManualState``, so
        LoversLab archives it handles separately are not double-counted).
        """
        if self._manual_pane is not None:
            return self._manual_pane
        used = self.used_archives
        archives = [a for a in self._modlist.archives if type(a.state) is ManualState
                    and (used is None or a.hash in used)]
        if not archives:
            return None
        from gui_qt.wabbajack.manual_download_queue import ManualDownloadQueue
        self._manual_pane = ManualDownloadQueue(
            archives,
            on_resolved=(lambda h, p: self._on_manual(h, p)) if self._on_manual else None,
            on_changed=self._on_checks_changed,
            cache_dir=self._download_cache,
            others=self._modlist.archives)
        self._manual_panes[self._new_profile] = self._manual_pane
        return self._manual_pane

    def manual_skipped(self) -> int:
        """How many manual archives the user skipped, so preflight can stop
        blocking once nothing is left unanswered."""
        return self._manual_pane.skipped_count() if self._manual_pane is not None else 0

    def stop_manual_queue(self) -> None:
        """Stop watching download folders (the install is starting)."""
        if self._manual_pane is not None:
            self._manual_pane.stop()

    def selected_profiles(self) -> "list[str]":
        if self._profile_list is None:
            return []
        return [self._profile_list.item(i).text()
                for i in range(self._profile_list.count())
                if self._profile_list.item(i).checkState() == Qt.Checked]

    def _set_all(self, state) -> None:
        lst = self._profile_list
        if lst is None:
            return
        lst.blockSignals(True)
        for i in range(lst.count()):
            lst.item(i).setCheckState(state)
        lst.blockSignals(False)
        self._refresh_install()

    def set_installing(self, installing: bool) -> None:
        self._installing = installing
        # The install stopped the queue (it scans the download folders
        # itself); once it ends, the screen is back in use, so watch again.
        if not installing and self._manual_pane is not None:
            self._manual_pane.resume()
        self._refresh_install()

    def _refresh_install(self) -> None:
        chosen = self.selected_profiles()
        needs_profile = self._profile_list is not None and not chosen
        enabled = not (self._blocked or needs_profile or self._installing)
        self._install_btn.setText(
            self.tr("Install as {0} new profiles").format(len(chosen)) if len(chosen) > 1
            else self.tr("Install as new profile"))
        self._install_btn.setEnabled(enabled)
        self._install_btn.setVisible(self._new_profile)
        if self._target is not None:
            self._target.setEnabled(not self._installing)
        if self._profile_picker is not None:
            self._profile_picker.setVisible(self._new_profile)
        if self._update_note is not None:
            self._update_note.setVisible(not self._new_profile)
        if self._repair_btn is not None:
            self._repair_btn.setVisible(not self._new_profile)
            self._repair_btn.setEnabled(not (self._blocked or self._installing))
        if self._update_btn is not None:
            self._update_btn.setVisible(not self._new_profile)
            self._update_btn.setEnabled(not (self._blocked or self._installing))
        if self._verify_btn is not None:
            self._verify_btn.setVisible(not self._new_profile)
            self._verify_btn.setEnabled(not self._installing)
        if self._blocked:
            tip = self.tr("Resolve the problems above first.")
        elif needs_profile:
            tip = self.tr("Tick at least one profile first.")
        else:
            tip = ""
        self._install_btn.setToolTip(tip)

    def _check_row(self, check, body=None) -> QWidget:
        p = self._p
        if check.ok:
            mark, key = "✓", "TEXT_OK_BRIGHT"
        elif check.blocking:
            mark, key = "✗", "TEXT_ERR_BRIGHT"
        else:
            mark, key = "!", "TEXT_WARN_BRIGHT"
        row = QWidget()
        h = QHBoxLayout(row)
        h.setContentsMargins(0, 0, 0, 0)
        h.setAlignment(Qt.AlignTop)
        icon = QLabel(mark)
        icon.setFixedWidth(18)
        icon.setAlignment(Qt.AlignTop | Qt.AlignHCenter)
        icon.setStyleSheet(f"color:{_c(p, key)}; font-weight:700; font-size:14px;")
        h.addWidget(icon)
        text = QLabel(f"<b>{_escape(check.title)}</b>"
                      + (f"<br><span style='color:{_c(p,'TEXT_DIM')}'>{_escape(check.detail)}</span>"
                         if check.detail else ""))
        text.setWordWrap(True)
        text.setTextFormat(Qt.RichText)
        text.setStyleSheet(f"color:{_c(p,'TEXT_MAIN')}; font-size:13px;")
        h.addWidget(text, 1)
        if body is None:
            return row
        # The row plus its expanded detail, indented under the status glyph.
        wrap = QWidget()
        wv = QVBoxLayout(wrap)
        wv.setContentsMargins(0, 0, 0, 0)
        wv.setSpacing(0)
        wv.addWidget(row)
        indent = QHBoxLayout()
        indent.setContentsMargins(18, 0, 0, 0)
        indent.addWidget(body)
        wv.addLayout(indent)
        body.setVisible(True)
        return wrap


def _escape(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
