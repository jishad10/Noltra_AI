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


# ---------------------------------------------------------------------------
# Meeting / call summaries: a short paragraph plus organized bullet points
# ---------------------------------------------------------------------------

_MAX_SUMMARY_POINTS = 15
_MAX_POINT_CHARS = 500
_MAX_TEXT_SUMMARY_CHARS = 2_000
_LEADING_MARK = re.compile(r"^\s*(?:[-•*·▪●]+|\d{1,3}[.)])\s*")
# A sentence ends at . ! or ? followed by space and a capital letter or quote - not
# before a digit ("Sept. 16") and not after a title or common abbreviation ("Mr. Rahman").
_SENTENCE_END = re.compile(
    r"(?<!\bMr\.)(?<!\bMrs\.)(?<!\bMs\.)(?<!\bDr\.)(?<!\bSt\.)(?<!\bvs\.)(?<!\bNo\.)(?<!\be\.g\.)(?<!\bi\.e\.)"
    r"(?<=[.!?])\s+(?=[A-Z\"'“(])"
)


def _point(text: str) -> str:
    text = " ".join(_LEADING_MARK.sub("", text).split())
    return text if len(text) <= _MAX_POINT_CHARS else text[: _MAX_POINT_CHARS - 1].rstrip() + "…"


def summary_points(value: object) -> list[str]:
    """A meeting or call summary as a clean list of bullet points.

    `value` is the model's list of points; a plain string (an older-style
    paragraph) is split into one point per line, or per sentence. Leading
    dashes/numbers, empty and duplicate points are dropped; at most 15 points."""
    if isinstance(value, str):
        lines = [line for line in value.splitlines() if line.strip()]
        if len(lines) == 1:
            lines = _SENTENCE_END.split(lines[0])
        raw = lines
    elif isinstance(value, (list, tuple)):
        raw = [item for item in value if isinstance(item, str)]
    else:
        raw = []
    points: list[str] = []
    for item in raw:
        point = _point(item)
        if point and point.lower() not in (p.lower() for p in points):
            points.append(point)
        if len(points) == _MAX_SUMMARY_POINTS:
            break
    return points


def structured_summary(text_summary: object, points: object) -> dict[str, object] | None:
    """`{"text_summary": str, "bullet_point": [str, ...]}` for a call/meeting summary.

    Either half fills in for the other when the model left one out: a missing
    paragraph is the points joined into sentences, and missing points are the
    paragraph split per sentence. Returns None when there is nothing to say."""
    text = " ".join(_LEADING_MARK.sub("", text_summary).split()) if isinstance(text_summary, str) else ""
    bullets = summary_points(points) or summary_points(text)
    if not text and bullets:
        text = " ".join(p if p[-1] in ".!?…" else p + "." for p in bullets)
    if not text:
        return None
    if len(text) > _MAX_TEXT_SUMMARY_CHARS:
        text = text[: _MAX_TEXT_SUMMARY_CHARS - 1].rstrip() + "…"
    return {"text_summary": text, "bullet_point": bullets}
