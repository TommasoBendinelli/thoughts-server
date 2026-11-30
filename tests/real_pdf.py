# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""A small PDF that opens: the server reads an imported PDF before it accepts it (29 Nov 2026)."""

from __future__ import annotations

from io import BytesIO


def real_pdf(label: str = "fixture", pages: int = 1) -> bytes:
    """Blank pages titled ``label``, so different labels give different bytes."""
    from pypdf import PdfWriter

    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=200, height=300)
    writer.add_metadata({"/Title": label})
    output = BytesIO()
    writer.write(output)
    return output.getvalue()
