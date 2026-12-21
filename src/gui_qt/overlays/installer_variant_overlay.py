"""In-window overlay asking which variant of an installer .exe to install (the
VTMB Unofficial Patch: Plus or Basic). A dimmed child overlay (see
gui_qt/overlay_base.py).

`on_done(result)` is called with the chosen variant, or None to cancel.
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QWidget

from gui_qt.overlay_base import OverlayBase
from gui_qt.theme.theme_qt import _c, active_palette


class InstallerVariantOverlay(OverlayBase):
    CARD_W = 480
    CARD_H = 200
    MIN_W = 340
    MIN_H = 180
    ESC_RESULT = None

    def __init__(self, host: QWidget, mod_name: str, variants: "list[str]", on_done):
        super().__init__(host, on_done=on_done)
        p = active_palette()

        _card, v = self._make_card("InstallerVariantCard")

        title = QLabel(self.tr("Choose a Version"))
        title.setStyleSheet(
            f"color:{_c(p,'TEXT_MAIN')}; font-weight:600; font-size:16px;")
        v.addWidget(title)

        body = QLabel(self.tr(
            "The installer for '{0}' contains several versions of the mod. "
            "Which one do you want to install?").format(mod_name))
        body.setStyleSheet(f"color:{_c(p,'TEXT_DIM')}; font-size:13px;")
        body.setWordWrap(True)
        v.addWidget(body)
        v.addStretch(1)

        bar = QHBoxLayout()
        bar.addStretch(1)
        cancel = QPushButton(self.tr("Cancel"))
        cancel.setObjectName("FormButton")
        cancel.setCursor(Qt.PointingHandCursor)
        cancel.clicked.connect(lambda: self._finish(None))
        bar.addWidget(cancel)
        # The default variant is first in the list, and the rightmost button.
        for variant in reversed(variants):
            button = QPushButton(variant)
            button.setObjectName(
                "PrimaryButton" if variant == variants[0] else "FormButton")
            button.setCursor(Qt.PointingHandCursor)
            button.clicked.connect(lambda _=False, chosen=variant: self._finish(chosen))
            bar.addWidget(button)
        v.addLayout(bar)

        self._present()

    @classmethod
    def show_over(cls, host, mod_name, variants, on_done):
        top = host.window() if host is not None else None
        return cls(top or host, mod_name, variants, on_done)
