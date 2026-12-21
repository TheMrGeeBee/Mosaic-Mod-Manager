"""In-window overlay shown when installing a mod whose folder already exists.
Qt equivalent of the Tk ``_ReplaceModDialog`` — a dimmed child overlay (see
gui_qt/overlay_base.py).

`on_done(result)` is called with:
    "replace"        — wipe the existing folder + reinstall (keep its position)
    "rename:<name>"  — install as a NEW mod under <name>
    "cancel"         — abort the install
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QWidget,
)

from gui_qt.overlay_base import OverlayBase
from gui_qt.theme.theme_qt import _c, active_palette


class ModExistsOverlay(OverlayBase):
    CARD_W = 460
    CARD_H = 240
    MIN_W = 320
    MIN_H = 180
    ESC_RESULT = "cancel"

    def __init__(self, host: QWidget, mod_name: str, conflict: bool, on_done,
                variant_of: "str | None" = None, shown_name: "str | None" = None):
        """*shown_name*: what the text calls the mod, when that isn't its name."""
        super().__init__(host, on_done=on_done)
        p = active_palette()

        _card, v = self._make_card("ExistsCard")

        if variant_of:
            title_text = self.tr("Same Nexus Mod Page, Different File")
        else:
            title_text = self.tr("Mod Already Exists")
        title = QLabel(title_text)
        title.setStyleSheet(
            f"color:{_c(p,'TEXT_MAIN')}; font-weight:600; font-size:16px;")
        v.addWidget(title)

        if variant_of:
            # There's no reliable way to tell "this is an update for the
            # installed file" apart from "this is an unrelated alternate
            # file from the same mod page" (e.g. a Male/Female variant) —
            # so always ask rather than silently merging either way.
            body_text = self.tr(
                "'{0}' comes from the same Nexus mod page as your "
                "already-installed '{1}', but is a different file.\n\n"
                "Replace '{1}' with it, or keep them as two separate "
                "mods?").format(mod_name, variant_of)
        elif conflict:
            body_text = self.tr(
                "'{0}' is also already installed.\n"
                "Pick a different name, or choose another option.").format(mod_name)
        else:
            body_text = self.tr(
                "'{0}' is already installed.\n"
                "How would you like to handle the existing mod?").format(shown_name or mod_name)
        body = QLabel(body_text)
        body.setStyleSheet(f"color:{_c(p,'TEXT_DIM')}; font-size:13px;")
        body.setWordWrap(True)
        v.addWidget(body)

        # Inline rename field (hidden until "Rename…" is pressed).
        self._rename_row = QWidget()
        rr = QHBoxLayout(self._rename_row)
        rr.setContentsMargins(0, 0, 0, 0); rr.setSpacing(6)
        self._entry = QLineEdit()
        self._entry.setPlaceholderText(self.tr("New mod name…"))
        self._entry.setText(mod_name)
        self._entry.returnPressed.connect(self._confirm_rename)
        rr.addWidget(self._entry, 1)
        confirm = QPushButton(self.tr("OK"))
        confirm.setObjectName("PrimaryButton")
        confirm.setCursor(Qt.PointingHandCursor)
        confirm.clicked.connect(self._confirm_rename)
        rr.addWidget(confirm)
        self._rename_row.setVisible(False)
        v.addWidget(self._rename_row)

        v.addStretch(1)

        bar = QHBoxLayout()
        bar.addStretch(1)
        cancel = QPushButton(self.tr("Cancel"))
        cancel.setObjectName("FormButton")       # neutral, like other buttons
        cancel.setCursor(Qt.PointingHandCursor)
        cancel.clicked.connect(lambda: self._finish("cancel"))
        bar.addWidget(cancel)
        rename = QPushButton(self.tr("Keep Separate…") if variant_of
                            else self.tr("Rename…"))
        rename.setObjectName("FormButton")
        rename.setCursor(Qt.PointingHandCursor)
        rename.clicked.connect(self._show_rename)
        bar.addWidget(rename)
        replace = QPushButton(self.tr("Replace All"))
        replace.setObjectName("PrimaryButton")   # accent primary action
        replace.setCursor(Qt.PointingHandCursor)
        replace.clicked.connect(lambda: self._finish("replace"))
        bar.addWidget(replace)
        v.addLayout(bar)

        self._present()

    @classmethod
    def show_over(cls, host, mod_name, conflict, on_done, variant_of=None,
                  shown_name=None):
        top = host.window() if host is not None else None
        return cls(top or host, mod_name, conflict, on_done, variant_of=variant_of,
                   shown_name=shown_name)

    # -- internals ----------------------------------------------------------
    def _show_rename(self):
        self._rename_row.setVisible(True)
        self._entry.setFocus()
        self._entry.selectAll()

    def _confirm_rename(self):
        from Utils.mods.mod_name_utils import sanitize_mod_folder_name
        name = sanitize_mod_folder_name(self._entry.text().strip())
        if not name:
            return
        self._finish(f"rename:{name}")
