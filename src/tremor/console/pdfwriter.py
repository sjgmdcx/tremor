"""Write a small PDF: text, lines and boxes on A4 pages. Standard library only.

The runner image carries no fonts and no native libraries beyond Python's, so a report is
drawn with the fonts every PDF reader has (Helvetica and Courier), which are named in the
file rather than embedded. Those cover Windows-1252: other letters lose their accents, or
become a question mark. ``report.md`` and ``report.json`` keep the original text.

The same calls always give the same bytes.
"""

from __future__ import annotations

import unicodedata
import zlib
from datetime import datetime, timezone

PAGE_WIDTH, PAGE_HEIGHT = 595.28, 841.89

FONTS = {"Helvetica": "F1", "Helvetica-Bold": "F2", "Courier": "F3"}

Colour = str  # "#rrggbb"

#: Advance widths of characters 32 to 255 in Windows-1252, in thousandths of the font
#: size, from Adobe's published metrics for the standard fonts. Courier is 600 throughout.
_HELVETICA = """
    278 278 355 556 556 889 667 191 333 333 389 584 278 333 278 278 556 556 556 556 556 556 556
    556 556 556 278 278 584 584 584 556 1015 667 667 722 722 667 611 778 722 278 500 667 556
    833 722 778 667 778 722 667 611 722 667 944 667 667 611 278 278 278 469 556 333 556 556 500
    556 556 278 556 556 222 222 500 222 833 556 556 556 556 333 500 278 556 500 722 500 500 500
    334 260 334 584 350 556 350 222 556 333 1000 556 556 333 1000 667 333 1000 350 611 350 350
    222 222 333 333 350 556 1000 333 1000 500 333 944 350 500 667 278 333 556 556 556 556 260
    556 333 737 370 556 584 333 737 333 400 584 333 333 333 556 537 278 333 333 365 556 834 834
    834 611 667 667 667 667 667 667 1000 722 667 667 667 667 278 278 278 278 722 722 778 778
    778 778 778 584 778 722 722 722 722 667 667 611 556 556 556 556 556 556 889 500 556 556 556
    556 278 278 278 278 556 556 556 556 556 556 556 584 611 556 556 556 556 500 556 500
"""
_HELVETICA_BOLD = """
    278 333 474 556 556 889 722 238 333 333 389 584 278 333 278 278 556 556 556 556 556 556 556
    556 556 556 333 333 584 584 584 611 975 722 722 722 722 667 611 778 722 278 556 722 611 833
    722 778 667 778 722 667 611 722 667 944 667 667 611 333 278 333 584 556 333 556 611 556 611
    556 333 611 611 278 278 556 278 889 611 611 611 611 389 556 333 611 556 778 556 556 500 389
    280 389 584 350 556 350 278 556 500 1000 556 556 333 1000 667 333 1000 350 611 350 350 278
    278 500 500 350 556 1000 333 1000 556 333 944 350 500 667 278 333 556 556 556 556 280 556
    333 737 370 556 584 333 737 333 400 584 333 333 333 611 556 278 333 333 365 556 834 834 834
    611 722 722 722 722 722 722 1000 722 667 667 667 667 278 278 278 278 722 722 778 778 778
    778 778 584 778 722 722 722 722 667 667 611 556 556 556 556 556 556 889 556 556 556 556 556
    278 278 278 278 611 611 611 611 611 611 611 584 611 611 611 611 611 556 611 556
"""
_WIDTHS = {
    "Helvetica": [int(w) for w in _HELVETICA.split()],
    "Helvetica-Bold": [int(w) for w in _HELVETICA_BOLD.split()],
}


def encode(text: str) -> bytes:
    """``text`` in Windows-1252, dropping an accent it lacks and marking the rest ``?``."""
    out = bytearray()
    for char in text:
        if char in "\n\r\t":
            char = " "
        if ord(char) < 32 or 127 <= ord(char) < 160:
            continue
        try:
            out += char.encode("cp1252")
        except UnicodeEncodeError:
            plain = unicodedata.normalize("NFKD", char).encode("ascii", "ignore")
            out += plain or b"?"
    return bytes(out)


def _literal(text: str) -> bytes:
    raw = encode(text)
    return b"(" + raw.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)") + b")"


def _rgb(colour: Colour) -> str:
    parts = (int(colour[i : i + 2], 16) / 255 for i in (1, 3, 5))
    return " ".join(f"{p:.3f}" for p in parts)


class Document:
    """Pages drawn top to bottom: ``y`` is the distance from the top of the page."""

    def __init__(self, *, title: str, created: datetime) -> None:
        self._title = title
        self._created = created
        self._pages: list[list[str | bytes]] = []

    @property
    def page_count(self) -> int:
        return len(self._pages)

    @staticmethod
    def width(text: str, font: str, size: float) -> float:
        raw = encode(text)
        if font == "Courier":
            return len(raw) * 0.6 * size
        return sum(_WIDTHS[font][b - 32] for b in raw) * size / 1000

    def add_page(self) -> None:
        self._pages.append([])

    def _draw(self, operation: str | bytes, page: int | None = None) -> None:
        self._pages[-1 if page is None else page].append(operation)

    def text(
        self,
        x: float,
        y: float,
        text: str,
        *,
        font: str = "Helvetica",
        size: float = 9.5,
        colour: Colour = "#191c21",
        page: int | None = None,
    ) -> None:
        """Draw one line with its baseline at ``y``. ``page`` counts from 0."""
        start = (
            f"BT {_rgb(colour)} rg /{FONTS[font]} {size:g} Tf "
            f"1 0 0 1 {x:.2f} {PAGE_HEIGHT - y:.2f} Tm "
        )
        self._draw(start.encode() + _literal(text) + b" Tj ET", page)

    def box(self, x: float, y: float, width: float, height: float, colour: Colour) -> None:
        """A filled rectangle with its top left corner at ``x``, ``y``."""
        bottom = PAGE_HEIGHT - y - height
        self._draw(f"{_rgb(colour)} rg {x:.2f} {bottom:.2f} {width:.2f} {height:.2f} re f")

    def line(
        self, x1: float, y1: float, x2: float, y2: float, colour: Colour, width: float = 0.7
    ) -> None:
        self._draw(
            f"{_rgb(colour)} RG {width:g} w {x1:.2f} {PAGE_HEIGHT - y1:.2f} m "
            f"{x2:.2f} {PAGE_HEIGHT - y2:.2f} l S"
        )

    def render(self) -> bytes:
        fonts = " ".join(f"/{alias} {3 + i} 0 R" for i, alias in enumerate(FONTS.values()))
        first_page = 3 + len(FONTS)
        kids = " ".join(f"{first_page + 2 * i} 0 R" for i in range(len(self._pages)))
        info = first_page + 2 * len(self._pages)
        objects: list[bytes] = [
            b"<< /Type /Catalog /Pages 2 0 R /Lang (en-GB) "
            b"/ViewerPreferences << /DisplayDocTitle true >> >>",
            f"<< /Type /Pages /Kids [{kids}] /Count {len(self._pages)} >>".encode(),
        ]
        objects += [
            (
                f"<< /Type /Font /Subtype /Type1 /BaseFont /{name} /Encoding /WinAnsiEncoding >>"
            ).encode()
            for name in FONTS
        ]
        for number, operations in enumerate(self._pages):
            content = first_page + 2 * number + 1
            objects.append(
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {PAGE_WIDTH} {PAGE_HEIGHT}] "
                f"/Resources << /Font << {fonts} >> >> /Contents {content} 0 R >>".encode()
            )
            drawn = b"\n".join(o if isinstance(o, bytes) else o.encode() for o in operations)
            packed = zlib.compress(drawn, 9)
            head = f"<< /Length {len(packed)} /Filter /FlateDecode >>\nstream\n".encode()
            objects.append(head + packed + b"\nendstream")
        stamp = self._created.astimezone(timezone.utc).strftime("D:%Y%m%d%H%M%SZ")
        objects.append(
            b"<< /Title " + _literal(self._title) + f" /CreationDate ({stamp}) >>".encode()
        )

        out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets = []
        for number, body in enumerate(objects, start=1):
            offsets.append(len(out))
            out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
        table = len(out)
        out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
        out += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
        out += (
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R /Info {info} 0 R >>\n"
            f"startxref\n{table}\n%%EOF\n"
        ).encode()
        return bytes(out)


def _break_word(word: str, font: str, size: float, room: float) -> list[str]:
    pieces = [""]
    for char in word:
        if pieces[-1] and Document.width(pieces[-1] + char, font, size) > room:
            pieces.append("")
        pieces[-1] += char
    return pieces


def wrap(text: str, font: str, size: float, room: float) -> list[str]:
    """Break ``text`` into lines no wider than ``room``, inside a word only if it must."""
    lines: list[str] = []
    line = ""
    for word in text.split():
        candidate = f"{line} {word}" if line else word
        if Document.width(candidate, font, size) <= room:
            line = candidate
            continue
        if line:
            lines.append(line)
        *full, line = _break_word(word, font, size, room)
        lines += full
    return [*lines, line] if line or not lines else lines
