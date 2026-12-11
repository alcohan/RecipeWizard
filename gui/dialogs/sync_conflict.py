'''Local changes and a newer shared version: what to do.

ask() returns MERGE, THEIRS or None (not now), for editors and viewers
alike. pick_conflicts() asks which side wins where both changed the
same item; merged() reports the result (and, for the editor, offers to
publish it).
'''
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QLabel, QListWidget, QListWidgetItem, QMessageBox, QVBoxLayout,
)

from utilities import backup

MERGE, THEIRS = 'merge', 'theirs'

_KIND = {'recipes': 'Recipe', 'ingredients': 'Ingredient'}


def _when(iso):
    from gui.tabs.shared_library_page import when
    return when(iso)


def _who(published):
    return (published or {}).get('published_by') or 'Someone'


def ask(parent, status, changes):
    pub = status.published or {}
    box = QMessageBox(QMessageBox.Question, 'Shared Library',
                      f'{_who(pub)} published a newer version ({_when(pub.get("published_at"))}).',
                      parent=parent)
    mine = changes.summary() if changes else ''
    box.setInformativeText('\n\n'.join([
        f'Your changes here: {mine}.' if mine else 'You have changes here.',
        'Merge keeps both, and asks where you both changed the same item. '
        'Replace mine takes theirs and drops your changes. Your library is backed up first.',
    ]))
    merge = box.addButton('Merge', QMessageBox.AcceptRole)
    theirs = box.addButton('Replace mine', QMessageBox.DestructiveRole)
    later = box.addButton('Not now', QMessageBox.RejectRole)
    box.setDefaultButton(later)
    box.setEscapeButton(later)
    box.exec()
    return {merge: MERGE, theirs: THEIRS}.get(box.clickedButton())


def _label(kind, name, plan):
    text = f'{_KIND[kind]}: {name}'
    if (kind, name) in plan.deleted_there:
        text += ' (deleted in theirs)'
    return text


class ConflictDialog(QDialog):
    '''Items changed both here and in the newer version: checked keeps
    mine, unchecked keeps theirs.'''

    def __init__(self, plan, parent=None):
        super().__init__(parent)
        self.setWindowTitle('Merge')
        self.resize(460, 360)
        who = _who(plan.pointer)
        n = len(plan.conflicts)
        intro = QLabel(f"{n} item{'s' if n != 1 else ''} changed both here and in {who}'s version. "
                       'Check the ones to keep yours; the rest keep theirs.')
        intro.setWordWrap(True)
        layout = QVBoxLayout(self)
        layout.addWidget(intro)
        if not plan.base_known:
            note = QLabel("The version you started from is gone, so everything you changed is listed.")
            note.setWordWrap(True)
            layout.addWidget(note)
        self.list = QListWidget()
        for kind, name in plan.conflicts:
            item = QListWidgetItem(_label(kind, name, plan))
            item.setData(Qt.UserRole, (kind, name))
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Unchecked)
            self.list.addItem(item)
        layout.addWidget(self.list)
        buttons = QDialogButtonBox()
        buttons.addButton('Merge', QDialogButtonBox.AcceptRole)
        buttons.addButton(QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def mine(self):
        return [self.list.item(i).data(Qt.UserRole) for i in range(self.list.count())
                if self.list.item(i).checkState() == Qt.Checked]


def pick_conflicts(parent, plan):
    '''[(kind, name)] to keep mine, or None to cancel. No conflicts: [].'''
    if not plan.conflicts:
        return []
    dialog = ConflictDialog(plan, parent)
    if dialog.exec() != QDialog.Accepted:
        return None
    return dialog.mine()


def _names(pairs, kind):
    return sorted((n for k, n in pairs if k == kind), key=str.casefold)


def merge_details(plan, report, use_mine, saved):
    '''Show Details: what came from where.'''
    theirs_kept = [c for c in plan.conflicts if c not in set(use_mine)]
    groups = [('Added from yours', {k: report.added.get(k) or [] for k in backup.ITEM_KINDS}),
              ('Yours kept', {k: report.replaced.get(k) or [] for k in backup.ITEM_KINDS}),
              ('Theirs kept', {k: _names(theirs_kept, k) for k in backup.ITEM_KINDS}),
              ('Deleted in theirs', {k: report.skipped.get(k) or [] for k in backup.ITEM_KINDS}),
              ('Deleted here, still in theirs', {k: _names(plan.deleted_here, k) for k in backup.ITEM_KINDS})]
    lines = []
    for title, by_kind in groups:
        for kind in backup.ITEM_KINDS:
            names = by_kind[kind]
            if names:
                lines.append(f'{title}, {kind} ({len(names)}):')
                lines.extend(f'    {n}' for n in names)
    other = [f'{label} ({len(report.added[key])})' for key, label in backup.MergeReport.KINDS
             if key not in backup.ITEM_KINDS and report.added[key]]
    if other:
        lines.append(f'Also added from yours: {", ".join(other)}')
    lines += ['', f'Your library before merging: {saved}']
    return '\n'.join(lines)


def merge_summary(plan, report, use_mine):
    '''One or two short lines on what came from mine.'''
    from_mine = sum(len(report.added.get(k) or []) + len(report.replaced.get(k) or [])
                    for k in backup.ITEM_KINDS)
    theirs_kept = len([c for c in plan.conflicts if c not in set(use_mine)])
    lines = [f"Your changes kept: {from_mine} item{'s' if from_mine != 1 else ''}."
             if from_mine else 'Nothing of yours needed adding.']
    if theirs_kept:
        lines.append(f"Theirs kept where you both changed {theirs_kept} item{'s' if theirs_kept != 1 else ''}; "
                     'yours are in the backup.')
    return '\n\n'.join(lines)


def merged(parent, library, plan, report, use_mine, saved, editing):
    '''After a merge. The editor is asked to publish it: True for
    Publish. Viewers are told their changes stay on this computer.'''
    box = QMessageBox(QMessageBox.Question if editing else QMessageBox.Information, 'Shared Library',
                      f'Merged. Publish to {library}?' if editing else 'Merged.', parent=parent)
    text = merge_summary(plan, report, use_mine)
    if not editing:
        text += '\n\nYour changes stay on this computer.'
    box.setInformativeText(text)
    box.setDetailedText(merge_details(plan, report, use_mine, saved))
    if not editing:
        box.addButton(QMessageBox.Ok)
        box.exec()
        return False
    publish = box.addButton('Publish', QMessageBox.AcceptRole)
    later = box.addButton('Not now', QMessageBox.RejectRole)
    box.setDefaultButton(later)
    box.setEscapeButton(later)
    box.exec()
    return box.clickedButton() is publish
