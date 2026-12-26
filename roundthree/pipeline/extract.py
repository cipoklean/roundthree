from __future__ import annotations

import re
from dataclasses import dataclass
from email.utils import parseaddr
from html.parser import HTMLParser


class TextHTMLParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in {"br", "p", "div", "li", "tr"}:
            self.parts.append("\n")


def html_to_text(value: str) -> str:
    parser = TextHTMLParser()
    parser.feed(value or "")
    return "".join(parser.parts)


@dataclass
class Forwarded:
    from_email: str
    from_name: str
    date: str | None
    subject: str | None
    body: str


def parse_forwarded(body: str) -> Forwarded | None:
    gmail = re.search(r"-{5,}\s*Forwarded message\s*-{5,}\s*\n(?P<headers>(?:.*\n)*?)(?:\n|\Z)", body, re.I)
    if gmail:
        fields = {key.lower(): value for key, value in re.findall(r"^(From|Date|Subject):\s*(.+)$", gmail.group("headers"), re.I | re.M)}
        if "from" in fields:
            name, address = parseaddr(fields["from"])
            return Forwarded(address.lower(), name, fields.get("date"), fields.get("subject"), body[gmail.end():].strip())
    outlook = re.search(r"(?:^|\n)From:\s*(?P<from>.+)\n(?:Sent|Date):\s*(?P<date>.+)\nTo:\s*.+\nSubject:\s*(?P<subject>.+)\n", body, re.I)
    if outlook:
        name, address = parseaddr(outlook.group("from"))
        return Forwarded(address.lower(), name, outlook.group("date"), outlook.group("subject"), body[outlook.end():].strip())
    return None


def strip_signature(body: str) -> str:
    lines = body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    kept: list[str] = []
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith(">"):
            continue
        if stripped in {"--", "-- "} or re.match(r"^Sent from my (iPhone|iPad|Samsung|Galaxy)", stripped, re.I):
            break
        if re.match(r"^(Best|Best regards|Regards|Thanks|Thank you|Cheers),?$", stripped, re.I):
            remaining = [item for item in lines[index + 1:] if item.strip()]
            if len(remaining) <= 4 and all(len(item) < 100 for item in remaining):
                break
        kept.append(line.rstrip())
    return "\n".join(kept).strip()


def clean_message(message: dict) -> tuple[str, str]:
    raw = message.get("extracted_text") or message.get("text") or html_to_text(message.get("html") or "")
    return strip_signature(raw), raw
