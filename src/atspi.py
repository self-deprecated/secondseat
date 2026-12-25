"""Role and state names of the accessibility protocol, by number (atspi-constants.h).

The protocol only ever appends to these lists. Loading libatspi for them took 12 MB per broker.
"""
from enum import IntEnum

ROLES = [" ".join(name.split()) for name in """
    invalid, accelerator label, alert, animation, arrow, calendar, canvas, check box, check menu item, color
    chooser, column header, combo box, date editor, desktop icon, desktop frame, dial, dialog, directory
    pane, drawing area, file chooser, filler, focus traversable, font chooser, frame, glass pane, html
    container, icon, image, internal frame, label, layered pane, list, list item, menu, menu bar, menu item,
    option pane, page tab, page tab list, panel, password text, popup menu, progress bar, button, radio
    button, radio menu item, root pane, row header, scroll bar, scroll pane, separator, slider, spin button,
    split pane, status bar, table, table cell, table column header, table row header, tearoff menu item,
    terminal, text, toggle button, tool bar, tool tip, tree, tree table, unknown, viewport, window,
    extended, header, footer, paragraph, ruler, application, autocomplete, editbar, embedded, entry, chart,
    caption, document frame, heading, page, section, redundant object, form, link, input method window,
    table row, tree item, document spreadsheet, document presentation, document text, document web, document
    email, comment, list box, grouping, image map, notification, info bar, level bar, title bar, block
    quote, audio, video, definition, article, landmark, log, marquee, math, rating, timer, static, math
    fraction, math root, subscript, superscript, description list, description term, description value,
    footnote, content deletion, content insertion, mark, suggestion, push button menu, switch
""".split(",")]

STATES = [" ".join(name.split()) for name in """
    invalid, active, armed, busy, checked, collapsed, defunct, editable, enabled, expandable, expanded,
    focusable, focused, has-tooltip, horizontal, iconified, modal, multi-line, multiselectable, opaque,
    pressed, resizable, selectable, selected, sensitive, showing, single-line, stale, transient, vertical,
    visible, manages-descendants, indeterminate, required, truncated, animated, invalid-entry, supports-
    autocompletion, selectable-text, is-default, visited, checkable, has-popup, read-only
""".split(",")]

State = IntEnum("State", [(name.upper().replace("-", "_"), i) for i, name in enumerate(STATES)])


def role_name(number):
    return ROLES[number] if number < len(ROLES) else "unknown"
