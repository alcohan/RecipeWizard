'''Local changes and a newer shared version: what to do.

ask() returns THEIRS, KEEP_MINE, COMBINE or None (not now). Viewers
only get the new version or wait. combine_summary() is the publish
prompt after a Combine.
'''
from PySide6.QtWidgets import QMessageBox

from utilities import backup

THEIRS, KEEP_MINE, COMBINE = 'theirs', 'keep_mine', 'combine'


def _when(iso):
    from gui.tabs.shared_library_page import when
    return when(iso)


def ask(parent, status, editing, changes):
    pub = status.published or {}
    who = pub.get('published_by') or 'Someone'
    box = QMessageBox(QMessageBox.Question, 'Shared Library',
                      f'{who} published a newer version ({_when(pub.get("published_at"))}).', parent=parent)
    mine = changes.summary() if changes else ''
    lines = [f'Your changes here: {mine}.' if mine else 'You have changes here.']
    if editing:
        lines.append('Combine keeps theirs and adds what only you have. '
                     'Combine and Take theirs back up your library first.')
    else:
        lines.append('Your library is backed up first.')
    box.setInformativeText('\n\n'.join(lines))
    buttons = {}
    if editing:
        buttons[box.addButton('Combine', QMessageBox.AcceptRole)] = COMBINE
        buttons[box.addButton('Take theirs', QMessageBox.DestructiveRole)] = THEIRS
        buttons[box.addButton('Keep mine', QMessageBox.DestructiveRole)] = KEEP_MINE
    else:
        buttons[box.addButton('Get the new version', QMessageBox.AcceptRole)] = THEIRS
    later = box.addButton('Not now', QMessageBox.RejectRole)
    box.setDefaultButton(later)
    box.setEscapeButton(later)
    box.exec()
    return buttons.get(box.clickedButton())


def added_text(report):
    '''"Recipes (2), Ingredients (1)" added from mine, or ''.'''
    return ', '.join(f'{label} ({len(report.added[key])})'
                     for key, label in backup.MergeReport.KINDS if report.added[key])


def combine_details(report, saved):
    lines = []
    for key, label in backup.MergeReport.KINDS:
        if report.added[key]:
            lines.append(f'{label} added from yours ({len(report.added[key])}):')
            lines.extend(f'    {n}' for n in report.added[key])
    lines += ['', f'Your library before combining: {saved}']
    return '\n'.join(lines)


def confirm_combined(parent, library, report, saved):
    '''After a Combine: publish it now? True for Publish.'''
    added = added_text(report)
    box = QMessageBox(QMessageBox.Question, 'Publish Shared Library',
                      f'Combined. Publish to {library}?', parent=parent)
    box.setInformativeText(
        (f'Added from yours: {added}.' if added else 'Nothing of yours was missing from theirs.')
        + '\n\nWhere both had the same name, the published one was kept.')
    box.setDetailedText(combine_details(report, saved))
    publish = box.addButton('Publish', QMessageBox.AcceptRole)
    later = box.addButton('Not now', QMessageBox.RejectRole)
    box.setDefaultButton(later)
    box.setEscapeButton(later)
    box.exec()
    return box.clickedButton() is publish
