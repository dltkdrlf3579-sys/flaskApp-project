"""Read saved messages/web archives as passive MIME data. Never open links or attachments."""
from __future__ import annotations

import base64
import binascii
from email import policy
from email.parser import BytesFeedParser
from html.parser import HTMLParser
import re
from urllib.parse import unquote, urljoin

from .run_store import file_progress


def has_mail_headers(head):
    head = head.removeprefix(b"\xef\xbb\xbf")
    return bool(re.match(rb"(?:From [^\r\n]+\r?\n)?[!-9;-~]+:", head)
                and re.search(rb"(?im)^(?:from|to|subject|date|received|return-path|dkim-signature|x-[\w-]+|"
                              rb"message-id|mime-version|content-type|snapshot-content-location):", head))


def _message(path):
    parser = BytesFeedParser(policy=policy.default)
    with path.open("rb") as stream:
        parser.feed(stream.read(65536).removeprefix(b"\xef\xbb\xbf"))
        while chunk := stream.read(65536):
            file_progress("extract")
            parser.feed(chunk)
    return parser.close()


def _parts(part):
    # walk() also descends into attached, independently authored messages.
    if part.get_content_maintype() == "multipart":
        if not part.is_attachment():
            for child in part.iter_parts():
                yield from _parts(child)
    elif part.get_content_maintype() != "message":
        yield part


def _decode(part):
    data = part.get_payload(decode=True) or b""
    meta = re.search(rb"""(?i)charset\s*=\s*["']?([\w.-]+)""", data[:4096])
    declared = part.get_content_charset() or (meta[1].decode("ascii") if meta else "")
    if declared.lower().replace("_", "-") in {"euc-kr", "ks-c-5601-1987", "windows-949", "x-windows-949"}:
        declared = "cp949"
    for encoding in (declared, "utf-8-sig", "cp949"):
        if encoding:
            try:
                return data.decode(encoding).lstrip("\ufeff")
            except (UnicodeError, LookupError):
                continue
    return data.decode("utf-8", errors="replace")


class _Body(HTMLParser):
    """Keep each approval-table row together and preserve cell boundaries."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.fragments = []
        self.images = []
        self.hidden = []
        self.cell = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        hidden = ("hidden" in attrs or re.search(
            r"(?i)(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)", attrs.get("style") or ""))
        if self.hidden or hidden or tag in {"script", "style", "noscript", "template", "object", "iframe"}:
            if tag not in {"area", "base", "br", "col", "embed", "hr", "img", "input", "link",
                           "meta", "param", "source", "track", "wbr"}:
                self.hidden.append(tag)
            return
        if tag in {"img", "v:imagedata"}:
            src = attrs.get("src")
            if src:
                self.images.append(src.strip())
        elif tag in {"td", "th"}:
            self.cell = True
            self.fragments.append(" | ")
        elif tag in {"p", "br", "li", "div", "tr", "table", "h1", "h2", "h3"}:
            self.fragments.append(" " if self.cell and tag != "tr" else "\n")

    def handle_endtag(self, tag):
        if self.hidden:
            if tag == self.hidden[-1]:
                self.hidden.pop()
            return
        if tag in {"td", "th"}:
            self.cell = False
        elif tag in {"p", "li", "div", "tr", "table", "title", "h1", "h2", "h3"}:
            self.fragments.append(" " if self.cell else "\n")

    def handle_data(self, data):
        if not self.hidden:
            self.fragments.append(re.sub(r"\s+", " ", data))

    def text(self):
        rows = (" ".join(line.split()).strip(" |") for line in "".join(self.fragments).splitlines())
        return "\n".join(row for row in rows if row)


def _image_parts(parts):
    images = {}
    for part in parts:
        if part.get_content_maintype() != "image" and part.get_content_type() != "application/octet-stream":
            continue
        cid = str(part.get("Content-ID", "")).strip("<> ")
        location = str(part.get("Content-Location", "")).strip()
        if cid:
            images["cid:" + cid] = part
        if location:
            images[unquote(location)] = part
        if part.get_filename():
            images.setdefault(part.get_filename(), part)
    return images


def _inline_images(refs, parts):
    # These strings are lookup keys only. No network, filesystem or browser access.
    images = _image_parts(parts)
    seen = set()
    for base, src in refs:
        file_progress("extract")
        if src.lower().startswith("data:image/"):
            prefix, _, encoded = src.partition(",")
            if not prefix.lower().endswith(";base64"):
                continue
            try:
                yield base64.b64decode(re.sub(r"\s+", "", encoded), validate=True)
            except (ValueError, binascii.Error):
                yield b""
            continue
        key = unquote(src)
        if key[:4].lower() == "cid:":
            key = "cid:" + key[4:].strip("<>")
        part = images.get(key)
        if part is None:
            try:
                part = images.get(urljoin(base, key))
            except ValueError:
                continue
        if part is None:
            if key.lower().startswith("cid:"):
                yield b""
            continue
        if id(part) not in seen:
            seen.add(id(part))
            yield part.get_payload(decode=True) or b""
    # Some simple mail clients emit inline image parts without an HTML img tag.
    for part in parts:
        if (part.get_content_maintype() == "image" and part.get_content_disposition() == "inline"
                and id(part) not in seen and not refs):
            yield part.get_payload(decode=True) or b""


def read_mail(path, extension):
    message = _message(path)
    if message.get_content_maintype() == "multipart" and not message.is_multipart():
        raise ValueError("메일 본문과 첨부의 구분 정보를 읽을 수 없습니다.")
    parts = list(_parts(message))
    bodies, refs = [], []
    if extension == "eml":
        # multipart/alternative carries two representations of the same body.
        html = [message.get_body(preferencelist=("html",))]
    else:
        # Web archives may have several HTML frames.
        html = [part for part in parts if part.get_content_type() == "text/html" and not part.is_attachment()]
    for part in html:
        if part is None:
            continue
        body = _Body()
        body.feed(_decode(part))
        body.close()
        text = body.text()
        if text and text not in bodies:
            bodies.append(text)
        base = str(part.get("Content-Location") or message.get("Snapshot-Content-Location") or "")
        refs.extend((base, src) for src in body.images)
    if not bodies:
        plain = message.get_body(preferencelist=("plain",))
        if plain is not None:
            bodies.append(_decode(plain).strip())
    headers = []
    fields = [("Subject", "제목")]
    if extension == "eml":
        fields.extend([("From", "발신자"), ("Date", "발신일")])
    else:
        # The browser that saved an MHTML file is not the approver.
        fields.append(("Date", "보관일"))
    for key, label in fields:
        value = " ".join(str(message.get(key, "")).split())
        if value:
            headers.append(f"{label} · {value}")
    body = "\n".join(bodies).replace("\x00", "").strip()
    return "\n".join(headers).replace("\x00", ""), body, _inline_images(refs, parts)
