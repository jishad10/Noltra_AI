"""Chat replies as HTML for the frontend, and back to text for the model.

The chat engine writes plain text. At the response edge `to_html` turns it into
a small, safe HTML fragment: every character of the text is escaped first, and
only these tags are ever added - p, br, ul, ol, li, strong. Nothing from the
model, a CRM record or a file can inject markup.

Main Backend stores that HTML and sends it back as conversation history, so
`to_text` turns an earlier HTML reply back into plain text before the model,
or any check on what Laura already said, reads it.
"""

from __future__ import annotations

import html
import re
from html.parser import HTMLParser

_BULLET = re.compile(r"^\s*[-•*]\s+(.*)$")
_NUMBERED = re.compile(r"^\s*\d{1,3}[.)]\s+(.*)$")
_HEADING = re.compile(r"^\s*#{1,6}\s+(.*)$")
_BOLD = re.compile(r"\*\*(.+?)\*\*")
_OUR_TAGS = re.compile(r"</?(?:p|br|ul|ol|li|strong)\s*/?>", re.IGNORECASE)


def _inline(text: str) -> str:
    return _BOLD.sub(r"<strong>\1</strong>", html.escape(text.strip(), quote=True))


def to_html(text: str) -> str:
    """Plain text (with "- " / "1. " lists, **bold**, "# " headings and blank-line
    paragraphs) as an HTML fragment."""
    out: list[str] = []
    for block in re.split(r"\n\s*\n", text.strip()):
        lines = [line for line in block.split("\n") if line.strip()]
        paragraph: list[str] = []
        i = 0

        def flush() -> None:
            if paragraph:
                out.append("<p>" + "<br>".join(paragraph) + "</p>")
                paragraph.clear()

        while i < len(lines):
            for pattern, tag in ((_BULLET, "ul"), (_NUMBERED, "ol")):
                if pattern.match(lines[i]):
                    flush()
                    items = []
                    while i < len(lines) and (match := pattern.match(lines[i])):
                        items.append(f"<li>{_inline(match.group(1))}</li>")
                        i += 1
                    out.append(f"<{tag}>{''.join(items)}</{tag}>")
                    break
            else:
                heading = _HEADING.match(lines[i])
                paragraph.append(f"<strong>{_inline(heading.group(1))}</strong>" if heading else _inline(lines[i]))
                i += 1
        flush()
    return "".join(out) or "<p></p>"


class _TextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.lists: list[list[int | str]] = []  # [tag, next number]

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag == "br":
            self.parts.append("\n")
        elif tag in ("ul", "ol"):
            self.lists.append([tag, 1])
        elif tag == "li":
            if self.lists and self.lists[-1][0] == "ol":
                self.parts.append(f"{self.lists[-1][1]}. ")
                self.lists[-1][1] += 1  # type: ignore[operator]
            else:
                self.parts.append("- ")

    def handle_endtag(self, tag: str) -> None:
        if tag == "p":
            self.parts.append("\n\n")
        elif tag == "li":
            self.parts.append("\n")
        elif tag in ("ul", "ol"):
            if self.lists:
                self.lists.pop()
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def looks_like_html(text: str) -> bool:
    return bool(_OUR_TAGS.search(text or ""))


def to_text(fragment: str) -> str:
    """An HTML reply as plain text; text that is not HTML is returned unchanged."""
    if not looks_like_html(fragment):
        return fragment
    parser = _TextParser()
    parser.feed(fragment)
    parser.close()
    return re.sub(r"\n{3,}", "\n\n", "".join(parser.parts)).strip()
