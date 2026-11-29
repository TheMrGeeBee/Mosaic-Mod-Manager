"""In-window overlay shown when updating a Wabbajack-built mod would delete
files the new archive doesn't contain (the list author may have built the mod
from several archives). A dimmed child overlay (see gui_qt/overlay_base.py).

`on_done(result)` is called with:
    "keep"     — install the new archive over the old files, keeping the rest
    "replace"  — replace the mod with the new archive only
    "cancel"   — abort the install, the mod stays as it was
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QWidget,
)

from gui_qt.overlay_base import OverlayBase
from gui_qt.theme.theme_qt import _c, active_palette

_SHOWN = 200  # files listed; the rest are counted


class FilesDroppedOverlay(OverlayBase):
    CARD_W = 560
    CARD_H = 380
    MIN_W = 360
    MIN_H = 260
    ESC_RESULT = "cancel"

    def __init__(self, host: QWidget, mod_name: str, files: "list[str]", on_done):
        super().__init__(host, on_done=on_done)
        p = active_palette()

        _card, v = self._make_card("FilesDroppedCard")

        title = QLabel(self.tr("Files Not in the New Archive"))
        title.setStyleSheet(
            f"color:{_c(p,'TEXT_MAIN')}; font-weight:600; font-size:16px;")
        v.addWidget(title)

        body = QLabel(self.tr(
            "'{0}' was built by a Wabbajack list and has {1} file(s) the new "
            "archive doesn't contain. The list author may have added them from "
            "other archives.\n\n"
            "Keep them (the new archive's files go on top), replace the mod "
            "with the new archive only, or cancel?").format(mod_name, len(files)))
        body.setStyleSheet(f"color:{_c(p,'TEXT_DIM')}; font-size:13px;")
        body.setWordWrap(True)
        v.addWidget(body)

        shown = files[:_SHOWN]
        text = "\n".join(shown)
        if len(files) > len(shown):
            text += "\n" + self.tr("… and {0} more").format(len(files) - len(shown))
        listing = QPlainTextEdit(text)
        listing.setReadOnly(True)
        listing.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        v.addWidget(listing, 1)

        bar = QHBoxLayout()
        bar.addStretch(1)
        cancel = QPushButton(self.tr("Cancel"))
        cancel.setObjectName("FormButton")
        cancel.setCursor(Qt.PointingHandCursor)
        cancel.clicked.connect(lambda: self._finish("cancel"))
        bar.addWidget(cancel)
        replace = QPushButton(self.tr("Replace Anyway"))
        replace.setObjectName("FormButton")
        replace.setCursor(Qt.PointingHandCursor)
        replace.clicked.connect(lambda: self._finish("replace"))
        bar.addWidget(replace)
        keep = QPushButton(self.tr("Keep Them"))
        keep.setObjectName("PrimaryButton")
        keep.setCursor(Qt.PointingHandCursor)
        keep.clicked.connect(lambda: self._finish("keep"))
        bar.addWidget(keep)
        v.addLayout(bar)

        self._present()

    @classmethod
    def show_over(cls, host, mod_name, files, on_done):
        top = host.window() if host is not None else None
        return cls(top or host, mod_name, files, on_done)
