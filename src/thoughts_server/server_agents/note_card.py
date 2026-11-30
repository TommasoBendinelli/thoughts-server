# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""The picture of a server agent's note: its text drawn on a phone-width card (Pillow).

The Mac and the Fedora connector render a note's Markdown with a browser (math with KaTeX); the server has
no browser, so a server agent's note is a plain text card instead: 1200 pixels wide (the phone's width at
2.5x, as theirs), a bold title, headings in bold, list items indented, ``**bold**``, ``__``, backticks and
link targets reduced to their text. Math stays as written. Drawing the same text gives the same bytes, so
a note sent again after a restart is the same note (its note_id is derived from the tool call).
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass
from pathlib import Path

WIDTH = 1200
MARGIN = 56
MAX_HEIGHT = 8000
TEXT_SIZE = 34
TITLE_SIZE = 46
HEADING_SIZE = 38
LINE_GAP = 12
FONTS = (
    (
        "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans.ttf",
        "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans-Bold.ttf",
    ),
    (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ),
    ("/usr/share/fonts/google-noto/NotoSans-Regular.ttf", "/usr/share/fonts/google-noto/NotoSans-Bold.ttf"),
    ("/System/Library/Fonts/Supplemental/Arial.ttf", "/System/Library/Fonts/Supplemental/Arial Bold.ttf"),
)
LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
EMPHASIS = re.compile(r"(\*\*|__|`)")
BULLET = re.compile(r"^(\s*)([-*+]|\d+[.)])\s+(.*)$")
HEADING = re.compile(r"^(#{1,6})\s+(.*)$")


@dataclass
class Card:
    png: bytes
    width: int
    height: int
    overflow: str  # text that did not fit (empty when all of it did)


def _fonts(size: int, bold_size: int):
    from PIL import ImageFont

    for regular, bold in FONTS:
        if Path(regular).exists() and Path(bold).exists():
            return ImageFont.truetype(regular, size), ImageFont.truetype(bold, bold_size)
    try:
        return ImageFont.load_default(size=size), ImageFont.load_default(size=bold_size)
    except TypeError:  # Pillow before 10.1
        default = ImageFont.load_default()
        return default, default


def plain(text: str) -> str:
    return EMPHASIS.sub("", LINK.sub(r"\1", text))


def _wrap(text: str, font, width: float) -> list[str]:
    words = text.split(" ")
    lines, line = [], ""
    for word in words:
        candidate = f"{line} {word}" if line else word
        if not line or font.getlength(candidate) <= width:
            line = candidate
            continue
        lines.append(line)
        line = word
        while font.getlength(line) > width and len(line) > 1:
            # A word wider than the card (a long formula or address): cut it.
            cut = len(line)
            while cut > 1 and font.getlength(line[:cut]) > width:
                cut -= 1
            lines.append(line[:cut])
            line = line[cut:]
    lines.append(line)
    return lines


def render(title: str, text: str) -> Card:
    from PIL import Image, ImageDraw

    regular, title_font = _fonts(TEXT_SIZE, TITLE_SIZE)
    _, heading_font = _fonts(TEXT_SIZE, HEADING_SIZE)
    usable = WIDTH - 2 * MARGIN
    rows: list[tuple[str, object, int, int]] = []  # (text, font, indent, source line index)
    for row in _wrap(plain(title), title_font, usable):
        rows.append((row, title_font, 0, -1))
    rows.append(("", regular, 0, -1))
    source_lines = text.replace("\r\n", "\n").split("\n")
    for index, raw in enumerate(source_lines):
        line = raw.rstrip()
        if not line.strip():
            rows.append(("", regular, 0, index))
            continue
        heading = HEADING.match(line.strip())
        bullet = BULLET.match(line)
        if heading:
            for row in _wrap(plain(heading.group(2)), heading_font, usable):
                rows.append((row, heading_font, 0, index))
        elif bullet:
            depth = min(3, len(bullet.group(1).expandtabs(4)) // 2)
            marker = "•" if not bullet.group(2)[0].isdigit() else bullet.group(2)
            indent = 36 + 36 * depth
            wrapped = _wrap(plain(bullet.group(3)), regular, usable - indent)
            for number, row in enumerate(wrapped):
                rows.append(
                    (
                        (f"{marker} " if number == 0 else "") + row,
                        regular,
                        indent - 36 if number == 0 else indent,
                        index,
                    )
                )
        else:
            for row in _wrap(plain(line.strip()), regular, usable):
                rows.append((row, regular, 0, index))
    heights = [(font.size if hasattr(font, "size") else TEXT_SIZE) + LINE_GAP for _row, font, _i, _s in rows]
    total = MARGIN
    kept = 0
    for height in heights:
        if total + height + MARGIN > MAX_HEIGHT:
            break
        total += height
        kept += 1
    overflow = ""
    if kept < len(rows):
        first_cut = next((source for _r, _f, _i, source in rows[kept:] if source >= 0), len(source_lines))
        overflow = "\n".join(source_lines[first_cut:]).strip()
    height = total + MARGIN
    image = Image.new("RGB", (WIDTH, height), "white")
    draw = ImageDraw.Draw(image)
    y = MARGIN
    for (row, font, indent, _source), row_height in zip(rows[:kept], heights[:kept], strict=True):
        if row:
            draw.text((MARGIN + indent, y), row, fill=(32, 33, 36), font=font)
        y += row_height
    out = io.BytesIO()
    image.save(out, "PNG", optimize=True)
    return Card(out.getvalue(), WIDTH, height, overflow)
