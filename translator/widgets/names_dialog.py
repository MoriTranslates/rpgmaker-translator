"""Check the character names before the dialogue is translated with them."""

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QDialog, QDialogButtonBox, QHeaderView, QLabel, QTableWidget,
    QTableWidgetItem, QVBoxLayout,
)


class NamesDialog(QDialog):
    """Table of Japanese names with an editable English column."""

    def __init__(self, entries, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Check Names")
        self.resize(760, 520)
        self._entries = list(entries)
        layout = QVBoxLayout(self)
        intro = QLabel(
            "These names go into the glossary, and every line of dialogue "
            "will use them. Fix any that are wrong now.\n"
            "The same character can be listed twice, once in kanji and once "
            "in kana (\u52dd and \u307e\u3055\u308b). Give both the same "
            "English name.")
        intro.setWordWrap(True)
        layout.addWidget(intro)
        self.table = QTableWidget(len(self._entries), 3)
        self.table.setHorizontalHeaderLabels(["Japanese", "English", "Where it's used"])
        self.table.verticalHeader().setVisible(False)
        for row, e in enumerate(self._entries):
            about = (e.context or "").splitlines()
            for col, text in enumerate(
                    (e.original, e.translation, about[-1] if about else "")):
                item = QTableWidgetItem(text)
                if col != 1:
                    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                item.setToolTip(text)
                self.table.setItem(row, col, item)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.table.setColumnWidth(0, 150)
        self.table.setColumnWidth(1, 190)
        layout.addWidget(self.table)
        buttons = QDialogButtonBox()
        buttons.addButton("Use These Names", QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton("Skip", QDialogButtonBox.ButtonRole.RejectRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def names(self) -> dict:
        """Entry ID -> English name, without the rows left empty."""
        result = {}
        for row, e in enumerate(self._entries):
            text = " ".join(self.table.item(row, 1).text().split())
            if text:
                result[e.id] = text
        return result


def apply_names(project, names: dict) -> list:
    """Store checked names: entries, same-named definitions, glossary.

    Returns the entries that changed.  The names count as reviewed, so no
    later bulk pass rewrites them.
    """
    changed = []
    for entry_id, english in names.items():
        source = project.get_entry_by_id(entry_id)
        if source is None:
            continue
        for e in project.entries:
            same = e is source or (e.field == "jname" and e.status != "reviewed"
                                   and e.original == source.original)
            if same and (e.translation, e.status) != (english, "reviewed"):
                e.translation, e.status = english, "reviewed"
                changed.append(e)
        if english != source.original:
            project.glossary[source.original] = english
    return changed
