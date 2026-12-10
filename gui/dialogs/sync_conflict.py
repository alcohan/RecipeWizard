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
        lines.append("Combine keeps theirs and adds what only you have; your edits to items "
                     "you both have aren't kept. Combine and Take theirs back up your library first.")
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


def not_kept(report, changes):
    '''{kind: names} edited, archived or restored here but also in
    theirs, so theirs was kept and the change is only in the backup.'''
    if not changes:
        return {}
    lost = {}
    for kind, edited in (('recipes', changes.recipes), ('ingredients', changes.ingredients)):
        mine = set(edited) | set(changes.archived.get(kind) or []) | set(changes.restored.get(kind) or [])
        names = sorted(mine & set(report.kept.get(kind) or []), key=str.casefold)
        if names:
            lost[kind] = names
    return lost


def combine_details(report, saved, lost=None):
    lines = []
    for key, label in backup.MergeReport.KINDS:
        if report.added[key]:
            lines.append(f'{label} added from yours ({len(report.added[key])}):')
            lines.extend(f'    {n}' for n in report.added[key])
    for kind, names in (lost or {}).items():
        lines.append(f'Your changes not kept, {kind} ({len(names)}):')
        lines.extend(f'    {n}' for n in names)
    lines += ['', f'Your library before combining: {saved}']
    return '\n'.join(lines)


def confirm_combined(parent, library, report, saved, changes=None):
    '''After a Combine: publish it now? True for Publish. `changes` is
    what was changed here before combining.'''
    added = added_text(report)
    lost = not_kept(report, changes)
    box = QMessageBox(QMessageBox.Question, 'Publish Shared Library',
                      f'Combined. Publish to {library}?', parent=parent)
    text = f'Added from yours: {added}.' if added else 'Nothing of yours was missing from theirs.'
    if lost:
        n = sum(len(v) for v in lost.values())
        text += (f"\n\nYour changes to {n} item{'s' if n != 1 else ''} they also have weren't kept "
                 '(see Show Details); they are in your backup.')
    else:
        text += '\n\nWhere both had the same name, the published one was kept.'
    box.setInformativeText(text)
    box.setDetailedText(combine_details(report, saved, lost))
    publish = box.addButton('Publish', QMessageBox.AcceptRole)
    later = box.addButton('Not now', QMessageBox.RejectRole)
    box.setDefaultButton(later)
    box.setEscapeButton(later)
    box.exec()
    return box.clickedButton() is publish
