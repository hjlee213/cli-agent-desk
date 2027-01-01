"""Whether a conversation CLI's input box holds unsent text, read from a captured pane.

The centre pane is captured with ``tmux capture-pane -p -e`` so escape sequences (dim and colour) are kept. Only Claude
Code's layout is read: its input sits between two horizontal rules, after a prompt glyph, and the placeholder is drawn
dim. Any other CLI, and any screen without that layout, is unknown. ``input_box_empty`` answers True only when the box
is seen and holds nothing but blanks and dim text; the caller keeps the pane in every other case.
"""

from __future__ import annotations

import re

PROMPTS = (">", "❯")  # the prompt glyph before the input
FRAME = "│"  # the side of a boxed input; it is not text
RULE = re.compile(r"[\s╭╮╰╯]*─{10,}[\s╭╮╰╯─]*")  # a full-width rule, optionally with box corners
ESCAPE = re.compile(r"\x1b\[([0-9;:?]*)[ -/]*([@-~])")  # a CSI sequence; an SGR one ends in "m"
EMPTY_PROVIDERS = ("claude",)  # the only CLI whose input box is read
MAX_BODY_LINES = 12  # a longer region between the rules is not an input box
COLOUR_CODES = ("38", "48", "58")  # foreground, background and underline colour: their operands are not attributes


def _dim_after(params: str, dim: bool) -> bool:
    """The dim state after one SGR sequence's parameters, read in order: a standalone 2 sets it, 0 and 22 clear it.

    The operands of a colour are skipped, so the 2 in ``38;2;r;g;b`` and ``38;5;n`` is not dim. A colon form
    (``38:2:r:g:b``) is one parameter whose first field is the code.
    """
    codes = params.split(";")
    index = 0
    while index < len(codes):
        code = codes[index]
        if ":" in code:
            code = code.split(":", 1)[0]  # one parameter: its subparameters follow the code in the same field
        elif code in COLOUR_CODES:
            kind = codes[index + 1] if index + 1 < len(codes) else ""
            index += 1 + {"5": 2, "2": 4}.get(kind, 0)  # 5;n or 2;r;g;b
            continue
        if code in ("", "0", "22"):
            dim = False
        elif code == "2":
            dim = True
        index += 1
    return dim


def _cells(line: str) -> list[tuple[str, bool]]:
    """The visible characters of one captured line, each with whether it is drawn dim (see ``_dim_after``)."""
    cells: list[tuple[str, bool]] = []
    dim = False
    pos = 0
    for match in ESCAPE.finditer(line):
        cells += [(ch, dim) for ch in line[pos:match.start()]]
        pos = match.end()
        if match.group(2) == "m":
            dim = _dim_after(match.group(1), dim)
    cells += [(ch, dim) for ch in line[pos:]]
    return cells


def _plain(cells: list[tuple[str, bool]]) -> str:
    return "".join(ch for ch, _dim in cells)


def _content(cells: list[tuple[str, bool]]) -> list[tuple[str, bool]]:
    """The cells without the frame glyph and without the blanks before the first character."""
    kept = [(ch, dim) for ch, dim in cells if ch != FRAME]
    start = 0
    while start < len(kept) and kept[start][0] == " ":
        start += 1
    return kept[start:]


def input_box_empty(screen: str, provider: str) -> bool:
    """True only when ``provider``'s input box is seen on ``screen`` and holds no unsent text.

    ``screen`` is the pane as ``capture-pane -p -e`` prints it. The text after the prompt counts only when it is not dim;
    dim text is the placeholder. Another provider, a screen without two rules around a prompt, or a region longer than
    MAX_BODY_LINES gives False.
    """
    if provider not in EMPTY_PROVIDERS:
        return False
    lines = [_cells(line) for line in screen.split("\n")]
    rules = [index for index, cells in enumerate(lines) if RULE.fullmatch(_plain(cells))]
    if len(rules) < 2:
        return False
    top, bottom = rules[-2], rules[-1]
    body = lines[top + 1:bottom]
    if not body or len(body) > MAX_BODY_LINES:
        return False
    first = _content(body[0])
    if not first or first[0][0] not in PROMPTS:
        return False
    text = first[1:]
    for cells in body[1:]:
        text += _content(cells)
    return all(ch.isspace() or dim for ch, dim in text)
