"""Turn Final Cut Pro 7 Title 3D generators into ordinary titles.

Title 3D keeps its words in a Boris Graffiti blob inside ``<privatestate>``.
The words, the font, the size and the colour come out of that blob. Where the
words sit in the frame is the generator's Basic Motion center (a fraction of
the frame, origin at the middle, positive vert downward), not a field in the
blob.

``rewrite`` replaces each Title 3D ``<generatoritem>`` and leaves every other
byte of the sequence alone, so an export that does not ask for this stays
identical to Final Cut's own XML.
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import struct
import tempfile
from collections import Counter
from dataclasses import dataclass
from urllib.parse import quote

try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError:  # source runs do not require Pillow; the desktop app does
    Image = ImageDraw = ImageFont = None

try:
    import photoshopapi as psapi
except (ImportError, OSError):  # source runs do not require it; the desktop app does
    psapi = None

MODES = ("original", "premiere", "resolve", "png", "psd")

# Boris sizes are points on a 360-line frame. A 1080-line sequence is x3.
_FRAME_REF = 360.0
# Resolve 21 draws an imported FCP Text generator at this many pixels when
# Basic Motion scale is 100, and the Size parameter does not change it.
# Measured on Studio 21.2.1: one credit line is 555px wide at scale 100
# and 1111px wide at scale 200, for both Size 36 and Size 60. A 60px face of
# that line is 721px wide, and 60 * 555/721 is 46.
_RESOLVE_TEXT_PX = 46.0


class TitleError(RuntimeError):
    """The requested title rewrite cannot be done."""


@dataclass(frozen=True)
class Face:
    size: int
    color: tuple  # red, green, blue, each 0-255
    font: str
    font_id: int = 0  # Boris face id. Synthetic faces leave this at 0.


@dataclass(frozen=True)
class LineStyle:
    text: str
    size: int  # Boris points
    font: str
    color: tuple


@dataclass(frozen=True)
class Title:
    text: str
    faces: tuple
    runs: tuple = ()  # (face index, exclusive end) across ``text``, or empty

    def lines(self):
        return self.text.split("\n")

    def styled_lines(self):
        """One tuple of pieces per line, left to right.

        A run list is how Boris records a size change, including one in the
        middle of a line. A line break can carry a face of its own; that face
        is not drawn. With no run list, one face per line is used when the
        counts match, and otherwise every line uses the most common size.
        A tie takes the larger size. A blank line keeps an empty piece so the
        stack still has a gap.
        """
        lines = self.lines()
        if not lines:
            return []
        if self.runs and self.faces:
            styled = _styled_from_runs(self.text, self.faces, self.runs)
            if styled:
                return styled
        if self.faces and len(self.faces) == len(lines):
            chosen = self.faces
        else:
            size = _modal_size(self.faces)
            font = _largest_font(self.faces)
            color = self.faces[0].color if self.faces else (235, 235, 235)
            chosen = tuple(Face(size, color, font) for _ in lines)
        return [(LineStyle(line, face.size, face.font, face.color),)
                for line, face in zip(lines, chosen)]

    def line_styles(self):
        """One style per line. A line of several pieces reports the longest."""
        styles = []
        for pieces in self.styled_lines():
            if len(pieces) == 1:
                styles.append(pieces[0])
                continue
            main = max(pieces, key=lambda piece: (len(piece.text), piece.size))
            styles.append(LineStyle(
                "".join(piece.text for piece in pieces),
                main.size, main.font, main.color))
        return styles

    def editable(self):
        """One font and one size.

        Resolve's Text generator has a single Size, so a card that mixes
        sizes uses the largest piece that is actually drawn. A face that only
        styles a line break does not count.
        """
        styles = [style for style in self.line_styles() if style.text]
        if not styles:
            styles = self.line_styles()
        if not styles:
            return self.text, 36, (235, 235, 235), "Helvetica"
        biggest = max(styles, key=lambda style: style.size)
        return self.text, biggest.size, styles[0].color, biggest.font


@dataclass(frozen=True)
class Motion:
    horiz: float = 0.0
    vert: float = 0.0
    scale: float = 100.0
    rotation: float = 0.0


def png_available():
    """True when this interpreter can draw the transparent title stills."""
    return Image is not None


def psd_available():
    """True when this interpreter can write Photoshop text layers."""
    return psapi is not None


def private_decode(text):
    """Inverse of ``xmeml_emit.private_encode`` (the ``H:`` uuencode-like form)."""
    cleaned = "".join(text.split())
    out = bytearray()
    i = 0
    nchars = len(cleaned)
    while i < nchars:
        n = ord(cleaned[i]) - 32
        i += 1
        if n <= 0 or n > 45:
            break
        groups = (n + 2) // 3
        chunk = cleaned[i:i + groups * 4]
        i += groups * 4
        raw = bytearray()
        for j in range(0, len(chunk) - 3, 4):
            vals = [0 if ch == "`" else ord(ch) - 32 for ch in chunk[j:j + 4]]
            a = ((vals[0] & 63) << 2) | ((vals[1] & 63) >> 4)
            b = ((vals[1] & 15) << 4) | ((vals[2] & 63) >> 2)
            c = ((vals[2] & 3) << 6) | (vals[3] & 63)
            raw.extend((a & 255, b & 255, c & 255))
        out.extend(raw[:n])
    return bytes(out)


def parse_title(blob):
    """Read the words and the front faces out of a Boris Graffiti blob.

    Returns None when the blob is not Title 3D, or when it has no words.
    """
    if b"BGrf" not in blob:
        return None
    texts = [text for _, text in _utf16_strings(blob) if _is_title_text(text)]
    if not texts:
        return None
    # The card's words are one length-prefixed string. Shorter hits are scraps
    # of the same record read on a bad alignment.
    text = max(texts, key=len)
    faces = tuple(_faces(blob))
    return Title(text, faces, _style_runs(blob, text, faces))


def rewrite(xml, mode, stem="sequence"):
    """Replace Title 3D items.

    ``mode`` is original, premiere, resolve, png or psd. Returns
    ``(xml_bytes, sidecars)``. Sidecars are ``(relative path, bytes)`` and are
    empty except in png and psd mode, where each card is
    ``{stem} titles/card-a.png`` or ``.psd`` beside the sequence XML.
    """
    if mode not in MODES:
        raise TitleError("unknown titles mode %r" % (mode,))
    if mode == "original" or b"<effectid>Title3D</effectid>" not in xml:
        return xml, []
    text = xml.decode("utf-8")
    width, height = _sequence_size(text)
    stem = _safe_stem(stem)
    parts = []
    sidecars = []
    last = 0
    number = 0
    for start, end in _iter_generatoritems(text):
        chunk = text[start:end]
        parts.append(text[last:start])
        if "<effectid>Title3D</effectid>" not in chunk:
            parts.append(chunk)
            last = end
            continue
        title = _title_of(chunk)
        if title is None:
            parts.append(chunk)
            last = end
            continue
        number += 1
        if mode == "png" and Image is None:
            raise TitleError(
                "Drawing transparent title stills needs Pillow, which the desktop "
                "app includes. Editable titles do not need it.")
        if mode == "psd" and psapi is None:
            raise TitleError(
                "Writing editable Photoshop titles needs the desktop app, "
                "which writes the Photoshop files.")
        rewritten, files = _convert_item(chunk, title, mode, stem, number, width, height)
        parts.append(rewritten)
        sidecars.extend(files)
        last = end
    if number == 0:
        return xml, []
    parts.append(text[last:])
    return "".join(parts).encode("utf-8"), sidecars


# --- Boris blob ----------------------------------------------------------------

def _is_title_text(text):
    if not text or not any(c.isalpha() for c in text):
        return False
    return all(c == "\n" or 32 <= ord(c) < 127 for c in text)


def _utf16_strings(data):
    found = []
    i = 0
    limit = len(data)
    while i + 4 <= limit:
        n = int.from_bytes(data[i:i + 2], "little")
        if 2 <= n <= 4000 and n % 2 == 0 and i + 2 + n <= limit:
            raw = data[i + 2:i + 2 + n]
            try:
                text = raw.decode("utf-16-le")
            except UnicodeDecodeError:
                i += 1
                continue
            if all(c == "\r" or (c.isprintable() and ord(c) >= 32) for c in text):
                found.append((i, text.replace("\r", "\n")))
                i += 2 + n
                continue
        i += 1
    return found


_FONT_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9 ._-]{2,63}$")


def _faces(data):
    found = []
    i = 0
    limit = len(data)
    while i + 16 < limit:
        if data[i:i + 2] == b"\x00\x04":
            font_id = int.from_bytes(data[i + 2:i + 4], "little")
            size = data[i + 6]
            red = int.from_bytes(data[i + 7:i + 9], "little")
            green = int.from_bytes(data[i + 9:i + 11], "little")
            blue = int.from_bytes(data[i + 11:i + 13], "little")
            namelen = data[i + 13]
            end = i + 14 + namelen
            if (4 <= size <= 400 and red <= 255 and green <= 255 and blue <= 255
                    and 3 <= namelen <= 64 and end <= limit):
                raw = data[i + 14:end]
                try:
                    name = raw.decode("ascii")
                except UnicodeDecodeError:
                    name = ""
                if _FONT_NAME.match(name):
                    found.append(Face(size, (red, green, blue), name, font_id))
                    i = end
                    continue
        i += 1
    return found


def _style_runs(data, text, faces):
    """``(face index, exclusive end)`` for the whole text, or ``()``.

    After the length-prefixed words, Boris stores one compact style per face
    and then the runs. A run is a face index and the character it stops
    before. The last run is a face index on its own and continues to the end.
    Ends count the line break. A break often has its own face, which is why
    the face list is not one entry per line.

    Nothing here is guessed into a title the records do not describe. A card
    this cannot read keeps the single-size fallback.
    """
    if not text or not faces:
        return ()
    stored = text.replace("\n", "\r").encode("utf-16-le")
    at = data.find(len(stored).to_bytes(2, "little") + stored)
    if at < 0:
        return ()
    pos = at + 2 + len(stored)
    if pos + 11 > len(data):
        return ()
    zero, nbytes, marker, count, count_again = struct.unpack_from("<HHHHH", data, pos)
    flag = data[pos + 10]
    count = int(count)
    if (zero != 0 or marker != 1 or flag != 1 or count != count_again
            or count != len(faces) or nbytes != 20 + 4 * count):
        return ()
    pos += 11
    for face in faces:
        if pos + 17 > len(data):
            return ()
        record = data[pos:pos + 17]
        font_id = int.from_bytes(record[6:8], "little")
        size = record[10]
        color = tuple(int.from_bytes(record[11 + 2 * channel:13 + 2 * channel], "little")
                      for channel in range(3))
        if (record[:6] != b"\x00\x01\x00\x0c\x00\x00" or record[8:10] != b"\x00\x00"
                or font_id != face.font_id or size != face.size or color != face.color):
            return ()
        pos += 17
    if data[pos:pos + 3] != b"\x00\x00\x00":
        return ()
    pos += 3
    runs = []
    cursor = 0
    limit = len(text)
    while cursor < limit:
        if pos + 2 > len(data):
            return ()
        style = int.from_bytes(data[pos:pos + 2], "little")
        if style >= count:
            return ()
        if pos + 4 <= len(data):
            end = int.from_bytes(data[pos + 2:pos + 4], "little")
            if cursor < end <= limit:
                runs.append((style, end))
                pos += 4
                cursor = end
                continue
        runs.append((style, limit))
        cursor = limit
        break
    if cursor != limit or not runs:
        return ()
    return tuple(runs)


def _span_face(spans, index, default):
    for start, end, face in spans:
        if start <= index < end:
            return face
    return default


def _styled_from_runs(text, faces, runs):
    spans = []
    start = 0
    for style, end in runs:
        if style >= len(faces) or end < start:
            return []
        spans.append((start, end, faces[style]))
        start = end
    lines = []
    pos = 0
    for line in text.split("\n"):
        end = pos + len(line)
        pieces = []
        for span_start, span_end, face in spans:
            lo = max(span_start, pos)
            hi = min(span_end, end)
            if lo >= hi:
                continue
            chunk = line[lo - pos:hi - pos]
            if (pieces and pieces[-1].size == face.size
                    and pieces[-1].font == face.font
                    and pieces[-1].color == face.color):
                previous = pieces[-1]
                pieces[-1] = LineStyle(previous.text + chunk, face.size, face.font, face.color)
            else:
                pieces.append(LineStyle(chunk, face.size, face.font, face.color))
        if not pieces:
            face = None
            for earlier in reversed(lines):
                for piece in reversed(earlier):
                    if piece.text:
                        face = piece
                        break
                if face is not None:
                    break
            if face is None:
                face = _span_face(spans, max(pos - 1, 0), faces[0])
            pieces.append(LineStyle("", face.size, face.font, face.color))
        lines.append(tuple(pieces))
        pos = end + 1
    return lines


def _modal_size(faces):
    if not faces:
        return 36
    counts = Counter(face.size for face in faces)
    most = max(counts.values())
    return max(size for size, count in counts.items() if count == most)


def _largest_font(faces):
    if not faces:
        return "Helvetica"
    return max(faces, key=lambda face: face.size).font


def _title_of(item):
    match = re.search(r"<!\[CDATA\[(.*?)\]\]>", item, re.S)
    if not match:
        return None
    return parse_title(private_decode(match.group(1)))


# --- XML splice ----------------------------------------------------------------

def _iter_generatoritems(text):
    token = "<generatoritem"
    close = "</generatoritem>"
    i = 0
    n = len(text)
    while True:
        start = text.find(token, i)
        if start < 0:
            return
        after = start + len(token)
        if after < n and text[after] not in " \t\r\n>/":
            i = after
            continue
        depth = 0
        k = start
        end = None
        while k < n:
            if text.startswith("<![CDATA[", k):
                stop = text.find("]]>", k)
                k = n if stop < 0 else stop + 3
                continue
            if (text.startswith(token, k)
                    and (k + len(token) >= n or text[k + len(token)] in " \t\r\n>/")):
                depth += 1
                k += len(token)
                continue
            if text.startswith(close, k):
                depth -= 1
                k += len(close)
                if depth == 0:
                    end = k
                    break
                continue
            k += 1
        if end is None:
            return
        yield start, end
        i = end


def _sequence_size(text):
    match = re.search(
        r"<format>\s*<samplecharacteristics>(.*?)</samplecharacteristics>", text, re.S)
    block = match.group(1) if match else ""
    width = _first_int(block, "width", 1920)
    height = _first_int(block, "height", 1080)
    return width, height


def _first_int(text, tag, default):
    match = re.search(r"<%s>(-?\d+)</%s>" % (tag, tag), text)
    return int(match.group(1)) if match else default


def _safe_stem(stem):
    cleaned = re.sub(r"[\\/]+", " ", stem or "").strip()
    return cleaned or "sequence"


def _xml_escape(text):
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _fcp_text(text):
    """Final Cut writes a line break as a character reference, not a raw newline."""
    return _xml_escape(text).replace("\n", "&#13;")


def _top_level(body):
    """Direct child elements of ``body``, as ``(tag, raw xml)``. CDATA is opaque."""
    elements = []
    i = 0
    n = len(body)
    while i < n:
        if body.startswith("<![CDATA[", i):
            stop = body.find("]]>", i)
            i = n if stop < 0 else stop + 3
            continue
        if body[i] != "<" or body.startswith("</", i) or body.startswith("<!", i):
            i += 1
            continue
        match = re.match(r"<([A-Za-z0-9]+)\b", body[i:])
        if not match:
            i += 1
            continue
        tag = match.group(1)
        gt = body.find(">", i)
        if gt < 0:
            break
        if body[gt - 1] == "/":
            elements.append((tag, body[i:gt + 1]))
            i = gt + 1
            continue
        close = "</%s>" % tag
        depth = 1
        p = gt + 1
        found = False
        while p < n and depth:
            if body.startswith("<![CDATA[", p):
                stop = body.find("]]>", p)
                p = n if stop < 0 else stop + 3
                continue
            if body.startswith(close, p):
                depth -= 1
                p += len(close)
                if depth == 0:
                    elements.append((tag, body[i:p]))
                    i = p
                    found = True
                    break
                continue
            opener = "<%s" % tag
            if (body.startswith(opener, p)
                    and (p + len(opener) >= n or body[p + len(opener)] in " \t\r\n>/")):
                depth += 1
                p += len(opener)
                continue
            p += 1
        if not found:
            break
    return elements


def _inner(item):
    start = item.find(">") + 1
    end = item.rfind("</generatoritem>")
    return item[start:end]


def _attr(item):
    match = re.match(r"<generatoritem(\b[^>]*)>", item)
    return match.group(1) if match else ' id="Title"'


def _enabled(block):
    return re.search(r"<enabled>\s*FALSE\s*</enabled>", block) is None


def _effect_id(block):
    match = re.search(r"<effectid>([^<]*)</effectid>", block)
    return match.group(1).strip() if match else ""


def _kept_filters(elements, skip_ids):
    kept = []
    for tag, raw in elements:
        if tag != "filter":
            continue
        if not _enabled(raw):
            continue
        if _effect_id(raw) in skip_ids:
            continue
        kept.append(raw)
    return kept


def _motion_of(elements):
    for tag, raw in elements:
        if tag == "filter" and _effect_id(raw) == "basic" and _enabled(raw):
            return _parse_motion(raw)
    return Motion()


def _param_value(block, pid):
    """The ``<value>`` of one ``<parameter>``. A looser search grabs the next
    parameter: ``</name>`` is not always followed by ``<value>``."""
    for match in re.finditer(r"<parameter\b[^>]*>.*?</parameter>", block, re.S):
        param = match.group(0)
        if re.search(r"<parameterid>\s*%s\s*</parameterid>" % re.escape(pid), param):
            val = re.search(r"<value>(.*?)</value>", param, re.S)
            return val.group(1) if val else ""
    return ""


def _parse_motion(block):
    def number(text, default):
        match = re.search(r"-?\d+(?:\.\d+)?", text or "")
        return float(match.group(0)) if match else default

    center = _param_value(block, "center")
    horiz = vert = 0.0
    horiz_m = re.search(r"<horiz>(.*?)</horiz>", center)
    vert_m = re.search(r"<vert>(.*?)</vert>", center)
    if horiz_m:
        horiz = number(horiz_m.group(1), 0.0)
    if vert_m:
        vert = number(vert_m.group(1), 0.0)
    return Motion(horiz, vert, number(_param_value(block, "scale"), 100.0),
                  number(_param_value(block, "rotation"), 0.0))


def _pick(elements, tag):
    for name, raw in elements:
        if name == tag:
            return raw
    return ""


def _convert_item(item, title, mode, stem, number, width, height):
    elements = _top_level(_inner(item))
    motion = _motion_of(elements)
    if mode == "resolve":
        return _as_text(item, title, height, motion), []
    if mode == "premiere":
        return _as_graphic(item, title, elements, motion, width, height, number), []
    if mode == "psd":
        name = _card_filename(number, "psd")
        rel = "%s titles/%s" % (stem, name)
        data = _render_psd(title, motion, width, height)
        clip = _as_still(item, title, elements, rel, width, height, number,
                         display_name=name, rotation=motion.rotation)
        return clip, [(rel, data)]
    rel = "%s titles/%s" % (stem, _card_filename(number))
    png = _render_png(title, motion, width, height)
    return _as_still(item, title, elements, rel, width, height, number), [(rel, png)]


def _font_pixels(boris_size, frame_height, scale=100.0):
    px = boris_size * (frame_height / _FRAME_REF) * (scale / 100.0)
    return max(1, int(round(px)))


def _card_filename(number, ext="png"):
    """``card-a.png``, ``card-b.png``, and so on.

    A digit anywhere in the name makes Resolve treat the still as one frame of
    an image sequence and look for the other frames.
    """
    chars = []
    n = number
    while n > 0:
        n, rem = divmod(n - 1, 26)
        chars.append(chr(ord("a") + rem))
    return "card-" + "".join(reversed(chars)) + "." + ext


def _format_num(value):
    return ("%.4f" % value).rstrip("0").rstrip(".")


def _apply_resolve_scale(item, scale):
    """Put the Boris size into Basic Motion scale.

    The Size parameter is still the real pixel size, for anything that reads
    it. Resolve's renderer does not: it draws ``_RESOLVE_TEXT_PX`` and then
    applies this scale. A title with no Basic Motion gets one.
    """
    text = _format_num(scale)
    match = re.search(r"<effectid>\s*basic\s*</effectid>", item)
    if match is None:
        filt = (
            "<filter><effect><name>Basic Motion</name><effectid>basic</effectid>"
            "<parameter><parameterid>scale</parameterid><name>Scale</name>"
            "<value>%s</value></parameter>"
            "<parameter><parameterid>center</parameterid><name>Center</name><value>"
            "<horiz>0</horiz><vert>0</vert></value></parameter>"
            "</effect></filter>" % text
        )
        return item.replace("</generatoritem>", filt + "</generatoritem>", 1)
    # The scale parameter belongs to the Basic Motion filter, which runs from
    # the effect id to the next filter or the end of the item.
    start = match.start()
    nxt = item.find("<filter", match.end())
    end = nxt if nxt >= 0 else len(item)
    block = item[start:end]
    changed, count = re.subn(
        r"(<parameterid>\s*scale\s*</parameterid>\s*(?:<name>.*?</name>\s*)?(?:<valuemin>.*?</valuemin>\s*)?(?:<valuemax>.*?</valuemax>\s*)?<value>)(.*?)(</value>)",
        lambda m: m.group(1) + text + m.group(3),
        block, count=1, flags=re.S)
    if count != 1:
        return item
    return item[:start] + changed + item[end:]


def _as_text(item, title, height, motion):
    """FCP Text generator. Basic Motion stays, so the editor places the words.

    Size is written in frame pixels. Resolve draws a fixed face and uses the
    Basic Motion scale for the real size, so that scale is multiplied by
    ``pixel size / _RESOLVE_TEXT_PX``. The original scale still applies on top.
    """
    words, size, color, font = title.editable()
    px = _font_pixels(size, height, 100.0)
    face_scale = motion.scale * (px / _RESOLVE_TEXT_PX)
    red, green, blue = color
    effect = (
        "<effect>\n"
        "\t\t\t\t\t\t<name>Text</name>\n"
        "\t\t\t\t\t\t<effectid>Text</effectid>\n"
        "\t\t\t\t\t\t<effectcategory>Text</effectcategory>\n"
        "\t\t\t\t\t\t<effecttype>generator</effecttype>\n"
        "\t\t\t\t\t\t<mediatype>video</mediatype>\n"
        "\t\t\t\t\t\t<parameter>\n"
        "\t\t\t\t\t\t\t<parameterid>str</parameterid>\n"
        "\t\t\t\t\t\t\t<name>Text</name>\n"
        "\t\t\t\t\t\t\t<value>%s</value>\n"
        "\t\t\t\t\t\t</parameter>\n"
        "\t\t\t\t\t\t<parameter>\n"
        "\t\t\t\t\t\t\t<parameterid>font</parameterid>\n"
        "\t\t\t\t\t\t\t<name>Font</name>\n"
        "\t\t\t\t\t\t\t<value>%s</value>\n"
        "\t\t\t\t\t\t</parameter>\n"
        "\t\t\t\t\t\t<parameter>\n"
        "\t\t\t\t\t\t\t<parameterid>style</parameterid>\n"
        "\t\t\t\t\t\t\t<name>Style</name>\n"
        "\t\t\t\t\t\t\t<valuemin>1</valuemin>\n"
        "\t\t\t\t\t\t\t<valuemax>4</valuemax>\n"
        "\t\t\t\t\t\t\t<valuelist>\n"
        "\t\t\t\t\t\t\t\t<valueentry><name>Plain</name><value>1</value></valueentry>\n"
        "\t\t\t\t\t\t\t\t<valueentry><name>Bold</name><value>2</value></valueentry>\n"
        "\t\t\t\t\t\t\t\t<valueentry><name>Italic</name><value>3</value></valueentry>\n"
        "\t\t\t\t\t\t\t\t<valueentry><name>Bold/Italic</name><value>4</value></valueentry>\n"
        "\t\t\t\t\t\t\t</valuelist>\n"
        "\t\t\t\t\t\t\t<value>%s</value>\n"
        "\t\t\t\t\t\t</parameter>\n"
        "\t\t\t\t\t\t<parameter>\n"
        "\t\t\t\t\t\t\t<parameterid>align</parameterid>\n"
        "\t\t\t\t\t\t\t<name>Alignment</name>\n"
        "\t\t\t\t\t\t\t<valuemin>1</valuemin>\n"
        "\t\t\t\t\t\t\t<valuemax>3</valuemax>\n"
        "\t\t\t\t\t\t\t<valuelist>\n"
        "\t\t\t\t\t\t\t\t<valueentry><name>Left</name><value>1</value></valueentry>\n"
        "\t\t\t\t\t\t\t\t<valueentry><name>Center</name><value>2</value></valueentry>\n"
        "\t\t\t\t\t\t\t\t<valueentry><name>Right</name><value>3</value></valueentry>\n"
        "\t\t\t\t\t\t\t</valuelist>\n"
        "\t\t\t\t\t\t\t<value>2</value>\n"
        "\t\t\t\t\t\t</parameter>\n"
        "\t\t\t\t\t\t<parameter>\n"
        "\t\t\t\t\t\t\t<parameterid>size</parameterid>\n"
        "\t\t\t\t\t\t\t<name>Size</name>\n"
        "\t\t\t\t\t\t\t<valuemin>0</valuemin>\n"
        "\t\t\t\t\t\t\t<valuemax>10000</valuemax>\n"
        "\t\t\t\t\t\t\t<value>%d</value>\n"
        "\t\t\t\t\t\t</parameter>\n"
        "\t\t\t\t\t\t<parameter>\n"
        "\t\t\t\t\t\t\t<parameterid>track</parameterid>\n"
        "\t\t\t\t\t\t\t<name>Tracking</name>\n"
        "\t\t\t\t\t\t\t<valuemin>-200</valuemin>\n"
        "\t\t\t\t\t\t\t<valuemax>200</valuemax>\n"
        "\t\t\t\t\t\t\t<value>0</value>\n"
        "\t\t\t\t\t\t</parameter>\n"
        "\t\t\t\t\t\t<parameter>\n"
        "\t\t\t\t\t\t\t<parameterid>lead</parameterid>\n"
        "\t\t\t\t\t\t\t<name>Leading</name>\n"
        "\t\t\t\t\t\t\t<valuemin>-200</valuemin>\n"
        "\t\t\t\t\t\t\t<valuemax>200</valuemax>\n"
        "\t\t\t\t\t\t\t<value>0</value>\n"
        "\t\t\t\t\t\t</parameter>\n"
        "\t\t\t\t\t\t<parameter>\n"
        "\t\t\t\t\t\t\t<parameterid>aspect</parameterid>\n"
        "\t\t\t\t\t\t\t<name>Aspect</name>\n"
        "\t\t\t\t\t\t\t<value>1</value>\n"
        "\t\t\t\t\t\t</parameter>\n"
        "\t\t\t\t\t\t<parameter>\n"
        "\t\t\t\t\t\t\t<parameterid>autokern</parameterid>\n"
        "\t\t\t\t\t\t\t<name>Auto Kerning</name>\n"
        "\t\t\t\t\t\t\t<value>TRUE</value>\n"
        "\t\t\t\t\t\t</parameter>\n"
        "\t\t\t\t\t\t<parameter>\n"
        "\t\t\t\t\t\t\t<parameterid>origin</parameterid>\n"
        "\t\t\t\t\t\t\t<name>Origin</name>\n"
        "\t\t\t\t\t\t\t<value>\n"
        "\t\t\t\t\t\t\t\t<horiz>0</horiz>\n"
        "\t\t\t\t\t\t\t\t<vert>0</vert>\n"
        "\t\t\t\t\t\t\t</value>\n"
        "\t\t\t\t\t\t</parameter>\n"
        "\t\t\t\t\t\t<parameter>\n"
        "\t\t\t\t\t\t\t<parameterid>fontcolor</parameterid>\n"
        "\t\t\t\t\t\t\t<name>Font Color</name>\n"
        "\t\t\t\t\t\t\t<value>\n"
        "\t\t\t\t\t\t\t\t<alpha>255</alpha>\n"
        "\t\t\t\t\t\t\t\t<red>%d</red>\n"
        "\t\t\t\t\t\t\t\t<green>%d</green>\n"
        "\t\t\t\t\t\t\t\t<blue>%d</blue>\n"
        "\t\t\t\t\t\t\t</value>\n"
        "\t\t\t\t\t\t</parameter>\n"
        "\t\t\t\t\t</effect>" % (
            _fcp_text(words), _xml_escape(font), _style_value(font), px, red, green, blue)
    )
    # The first <effect> is the generator. Filters come after it and stay.
    replaced = _replace_first_effect(item, effect)
    replaced = _drop_disabled_filters(replaced)
    replaced = re.sub(r"<alphatype>[^<]*</alphatype>", "<alphatype>black</alphatype>",
                      replaced, count=1)
    label = title.lines()[0]
    replaced = re.sub(
        r"(<generatoritem\b[^>]*>\s*<name>)(.*?)(</name>)",
        lambda m: m.group(1) + _xml_escape(label) + m.group(3),
        replaced, count=1, flags=re.S)
    return _apply_resolve_scale(replaced, face_scale)


def _style_value(font):
    name = font.lower()
    bold = "bold" in name
    italic = "italic" in name or "oblique" in name
    if bold and italic:
        return 4
    if italic:
        return 3
    if bold:
        return 2
    return 1


def _replace_first_effect(item, effect):
    """Swap the generator ``<effect>`` and leave later filter effects alone."""
    elements_at = []
    # Find the first top-level effect by scanning the inner XML, then splice
    # that span. Top-level offsets are relative to the inner string.
    open_end = item.find(">") + 1
    close_at = item.rfind("</generatoritem>")
    inner = item[open_end:close_at]
    offset = 0
    for tag, raw in _top_level(inner):
        at = inner.find(raw, offset)
        if tag == "effect":
            start = open_end + at
            end = start + len(raw)
            return item[:start] + effect + item[end:]
        offset = at + len(raw)
    return item


def _drop_disabled_filters(item):
    open_end = item.find(">") + 1
    close_at = item.rfind("</generatoritem>")
    inner = item[open_end:close_at]
    pieces = []
    offset = 0
    for tag, raw in _top_level(inner):
        at = inner.find(raw, offset)
        pieces.append(inner[offset:at])
        if tag == "filter" and not _enabled(raw):
            pass
        else:
            pieces.append(raw)
        offset = at + len(raw)
    pieces.append(inner[offset:])
    return item[:open_end] + "".join(pieces) + item[close_at:]


def _timing_lines(elements):
    """Duration, rate and the edit points, in Final Cut's order, copied raw."""
    order = ("duration", "rate", "in", "out", "start", "end", "enabled", "anamorphic")
    lines = []
    for tag in order:
        raw = _pick(elements, tag)
        if raw:
            lines.append("\t" + raw)
    return lines


def _meta_lines(elements):
    lines = []
    for tag in ("logginginfo", "labels", "comments"):
        raw = _pick(elements, tag)
        if raw:
            lines.append("\t" + raw)
    return lines


def _tail_lines(elements, filters):
    lines = []
    for raw in filters:
        lines.append("\t" + raw)
    for tag in ("sourcetrack", "itemhistory"):
        raw = _pick(elements, tag)
        if raw:
            lines.append("\t" + raw)
    return lines


def _style_segments(title, height, scale):
    """``(character index, font, pixels, color)`` for Premiere's style runs.

    A line break keeps the style before it, so a face that Boris stored only
    on the break does not become its own run.
    """
    segments = []
    index = 0
    lines = title.styled_lines()
    for line_index, pieces in enumerate(lines):
        for piece in pieces:
            if not piece.text:
                continue
            segments.append((
                index,
                piece.font or "Helvetica",
                _font_pixels(piece.size, height, scale),
                piece.color,
            ))
            index += len(piece.text)
        if line_index != len(lines) - 1:
            index += 1
    if not segments:
        segments.append((0, "Helvetica", _font_pixels(36, height, scale), (235, 235, 235)))
    if segments[0][0] != 0:
        _index, font, pixels, color = segments[0]
        segments[0] = (0, font, pixels, color)
    return segments


def _as_graphic(item, title, elements, motion, width, height, number):
    """Premiere's GraphicAndType record. Position is Premiere's 0-1 frame."""
    # Premiere's origin is the top-left. Final Cut's center is the middle.
    pos_x = 0.5 + motion.horiz
    pos_y = 0.5 + motion.vert
    value = _graphic_value(title.text, _style_segments(title, height, motion.scale))
    label = _xml_escape(title.lines()[0])
    file_id = "exhume-title-%02d" % number
    duration = _pick(elements, "duration") or "<duration>1</duration>"
    rate = _pick(elements, "rate") or "<rate><timebase>24</timebase><ntsc>TRUE</ntsc></rate>"
    lines = ["<clipitem%s>" % _attr(item), "\t<name>%s</name>" % label]
    lines.extend(_timing_lines(elements))
    lines.append("\t<alphatype>none</alphatype>")
    lines.extend(_meta_lines(elements))
    lines.append("\t<file id=\"%s\">" % file_id)
    lines.append("\t\t<name>Graphic</name>")
    lines.append("\t\t<mediaSource>GraphicAndType</mediaSource>")
    lines.append("\t\t" + rate)
    lines.append("\t\t" + duration)
    lines.append("\t\t<media><video><samplecharacteristics>")
    lines.append("\t\t\t<width>%d</width>" % width)
    lines.append("\t\t\t<height>%d</height>" % height)
    lines.append("\t\t\t<anamorphic>FALSE</anamorphic>")
    lines.append("\t\t\t<pixelaspectratio>square</pixelaspectratio>")
    lines.append("\t\t\t<fielddominance>none</fielddominance>")
    lines.append("\t\t</samplecharacteristics></video></media>")
    lines.append("\t</file>")
    lines.append("\t<filter><effect>")
    lines.append("\t\t<name>%s</name>" % label)
    lines.append("\t\t<effectid>GraphicAndType</effectid>")
    lines.append("\t\t<effectcategory>graphic</effectcategory>")
    lines.append("\t\t<effecttype>filter</effecttype>")
    lines.append("\t\t<mediatype>video</mediatype>")
    lines.append("\t\t<pproBypass>false</pproBypass>")
    lines.append("\t\t<parameter authoringApp=\"PremierePro\">")
    lines.append("\t\t\t<parameterid>1</parameterid>")
    lines.append("\t\t\t<name>Source Text</name>")
    lines.append("\t\t\t<value>%s</value>" % value)
    lines.append("\t\t</parameter>")
    lines.append("\t\t<parameter authoringApp=\"PremierePro\">")
    lines.append("\t\t\t<parameterid>3</parameterid>")
    lines.append("\t\t\t<name>Position</name>")
    lines.append("\t\t\t<IsTimeVarying>false</IsTimeVarying>")
    lines.append("\t\t\t<value>0,%s:%s,0,0,0,0,0,0,0,0,0,0,0,0</value>"
                 % (_num(pos_x), _num(pos_y)))
    lines.append("\t\t</parameter>")
    lines.append("\t</effect></filter>")
    # Basic Motion would place the words a second time. Other enabled filters
    # (an enabled drop shadow, crop, opacity) still apply to the graphic.
    lines.extend(_tail_lines(elements, _kept_filters(elements, {"basic"})))
    lines.append("</clipitem>")
    return "\n".join(lines)


def _num(value):
    text = ("%.8f" % value).rstrip("0").rstrip(".")
    return text or "0"


def _param_values(segments, pick, index_as_float):
    """One entry each time ``pick`` changes. The index is where that value starts."""
    values = []
    previous = None
    for index, font, pixels, color in segments:
        value = pick(font, pixels, color)
        if values and value == previous:
            continue
        number = float(index) if index_as_float else int(index)
        values.append([number, value])
        previous = value
    return values


def _packed_color(color):
    red, green, blue = color
    return float((red << 16) | (green << 8) | blue)


def _graphic_value(words, segments):
    """Base64 source text in the form Premiere's 2018-era graphics import reads.

    A short binary prefix, then UTF-16LE JSON. Newer Premiere builds use a
    different binary document; this is the form published importers still write.
    A second size is another ``mParamValues`` entry at the character it starts.
    """
    data = {
        "mTextParam": {
            "mAlignment": 2.0,
            "mBackFillColor": 0.0,
            "mBackFillOpacity": 0.0,
            "mBackFillSize": 0.0,
            "mBackFillVisible": False,
            "mDefaultRun": [],
            "mHeight": 0.0,
            "mHindiDigits": False,
            "mIndic": False,
            "mIsMask": False,
            "mIsMaskInverted": False,
            "mIsVerticalText": False,
            "mLeading": 0.0,
            "mLigatures": False,
            "mLineCapType": 0.0,
            "mLineJoinType": 0.0,
            "mMiterLimit": 0.0,
            "mNumStrokes": 0.0,
            "mRTL": False,
            "mShadowVisible": False,
            "mStyleSheet": {
                "mBaselineShift": {"mParamValues": [[0.0, 0.0]]},
                "mCapsOption": {"mParamValues": [[0.0, 0.0]]},
                "mFauxBold": {"mParamValues": [[0, False]]},
                "mFauxItalic": {"mParamValues": [[0, False]]},
                "mFillColor": {"mParamValues": _param_values(
                    segments, lambda font, pixels, color: _packed_color(color), True)},
                "mFillOverStroke": {"mParamValues": [[0, True]]},
                "mFillVisible": {"mParamValues": [[0, True]]},
                "mFontName": {"mParamValues": _param_values(
                    segments, lambda font, pixels, color: font, False)},
                "mFontSize": {"mParamValues": _param_values(
                    segments, lambda font, pixels, color: float(pixels), True)},
                "mKerning": {"mParamValues": [[0.0, 0.0]]},
                "mStrokeVisible": {"mParamValues": [[0, False]]},
                "mStrokeWidth": {"mParamValues": [[0.0, 0.0]]},
                "mText": words.replace("\n", "\r"),
                "mTracking": {"mParamValues": [[0.0, 0.0]]},
            },
            "mTabWidth": 400.0,
            "mVerticalAlignment": 0.0,
            "mWidth": 0.0,
        },
        "mUseLegacyTextBox": False,
        "mVersion": 1.0,
    }
    raw = json.dumps(data, ensure_ascii=False).encode("utf-16-le")
    return base64.b64encode(b"\x0f\x0f\x00\x00\x00\x00\x00\x00" + raw).decode("ascii")


def _rotation_filter(rotation):
    """Basic Motion that only turns the clip. The point size already includes scale."""
    return (
        "<filter><effect><name>Basic Motion</name><effectid>basic</effectid>"
        "<parameter><parameterid>scale</parameterid><name>Scale</name>"
        "<value>100</value></parameter>"
        "<parameter><parameterid>rotation</parameterid><name>Rotation</name>"
        "<value>%s</value></parameter>"
        "<parameter><parameterid>center</parameterid><name>Center</name><value>"
        "<horiz>0</horiz><vert>0</vert></value></parameter>"
        "</effect></filter>" % _format_num(rotation)
    )


def _as_still(item, title, elements, rel, width, height, number,
              display_name=None, rotation=0.0):
    """A full-frame straight-alpha clip.

    The PNG bakes placement into the pixels, so it passes no display name and
    no rotation and Basic Motion stays off. A PSD names the file without digits
    and, when the generator was turned, leaves that rotation on the clip.
    """
    label = _xml_escape(title.lines()[0])
    file_id = "exhume-title-%02d" % number
    filename = display_name or ("%02d.png" % number)
    duration = _pick(elements, "duration") or "<duration>1</duration>"
    rate = _pick(elements, "rate") or "<rate><timebase>24</timebase><ntsc>TRUE</ntsc></rate>"
    # file://localhost/<relative> is an absolute path at the disk root, so the
    # stills never link. file://./ is relative to the XML they travel beside.
    url = "file://./" + "/".join(quote(part, safe="") for part in rel.split("/"))
    lines = ["<clipitem%s>" % _attr(item), "\t<name>%s</name>" % label]
    lines.extend(_timing_lines(elements))
    lines.append("\t<alphatype>straight</alphatype>")
    lines.extend(_meta_lines(elements))
    lines.append("\t<file id=\"%s\">" % file_id)
    lines.append("\t\t<name>%s</name>" % filename)
    lines.append("\t\t<pathurl>%s</pathurl>" % url)
    lines.append("\t\t" + rate)
    lines.append("\t\t" + duration)
    lines.append("\t\t<media><video><samplecharacteristics>")
    lines.append("\t\t\t<width>%d</width>" % width)
    lines.append("\t\t\t<height>%d</height>" % height)
    lines.append("\t\t\t<anamorphic>FALSE</anamorphic>")
    lines.append("\t\t\t<pixelaspectratio>square</pixelaspectratio>")
    lines.append("\t\t\t<fielddominance>none</fielddominance>")
    lines.append("\t\t\t<alpha>straight</alpha>")
    lines.append("\t\t</samplecharacteristics></video></media>")
    lines.append("\t</file>")
    filters = _kept_filters(elements, {"basic"})
    if abs(rotation) > 0.01:
        filters.insert(0, _rotation_filter(rotation))
    lines.extend(_tail_lines(elements, filters))
    lines.append("</clipitem>")
    return "\n".join(lines)


# --- stills --------------------------------------------------------------------

_FONT_INDEX = None
_FONT_HITS = {}


def _font_dirs():
    windir = os.environ.get("WINDIR") or os.environ.get("SystemRoot")
    dirs = [
        "/System/Library/Fonts",
        "/Library/Fonts",
        os.path.expanduser("~/Library/Fonts"),
        "/usr/share/fonts",
        "/usr/local/share/fonts",
        os.path.expanduser("~/.local/share/fonts"),
    ]
    if windir:
        dirs.append(os.path.join(windir, "Fonts"))
    return dirs


def _norm_font(name):
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _font_index():
    global _FONT_INDEX
    if _FONT_INDEX is None:
        found = []
        for root in _font_dirs():
            if not os.path.isdir(root):
                continue
            for dirpath, _dirnames, filenames in os.walk(root):
                for filename in filenames:
                    if os.path.splitext(filename)[1].lower() in {".ttf", ".otf", ".ttc", ".otc"}:
                        found.append(os.path.join(dirpath, filename))
        _FONT_INDEX = found
    return _FONT_INDEX


def find_font(name):
    """``(path, face index)`` for a Boris face name, or None.

    ``DemocraticaRegular`` matches ``Democratica Regular.otf``. A TrueType
    collection uses face 0 unless the name asks for bold or italic.
    """
    if name in _FONT_HITS:
        return _FONT_HITS[name]
    want = _norm_font(name)
    want_bold = "bold" in want
    want_italic = "italic" in want or "oblique" in want
    best = None
    best_key = None
    for path in _font_index():
        stem = _norm_font(os.path.splitext(os.path.basename(path))[0])
        if not (want == stem or want in stem or stem in want):
            continue
        if want == stem:
            rank = 0
        elif stem.startswith(want) or want.startswith(stem):
            rank = 1
        else:
            rank = 2
        bold = "bold" in stem
        italic = "italic" in stem or "oblique" in stem
        style = (bold != want_bold) + (italic != want_italic)
        key = (rank, style, len(stem))
        if best_key is None or key < best_key:
            best_key = key
            best = path
    if best is None:
        _FONT_HITS[name] = None
        return None
    index = 0
    if best.lower().endswith((".ttc", ".otc")):
        if want_bold and want_italic:
            index = 3
        elif want_italic:
            index = 2
        elif want_bold:
            index = 1
    found = (best, index)
    _FONT_HITS[name] = found
    return found


def _load_font(name, pixels):
    found = find_font(name)
    if found is None:
        for fallback in ("Helvetica", "Arial", "Times New Roman", "DejaVu Sans", "Liberation Sans"):
            found = find_font(fallback)
            if found:
                break
    if found is not None:
        path, index = found
        try:
            return ImageFont.truetype(path, pixels, index=index)
        except Exception:
            try:
                return ImageFont.truetype(path, pixels)
            except Exception:
                pass
    try:
        return ImageFont.load_default(size=pixels)
    except TypeError:
        return ImageFont.load_default()


def _metrics(font):
    if hasattr(font, "getmetrics"):
        ascent, descent = font.getmetrics()
        return float(ascent), float(descent)
    box = font.getbbox("Hg")
    return float(box[3] - box[1]), 0.0


_EM_FRACTIONS = {}


def _em_fractions(font_name):
    """Hhea ascent, hhea descent and typographic ascent, as fractions of the em.

    Pillow draws from the hhea ascent. Photoshop's area text puts the baseline
    one typographic ascent below the top of the box, and for some faces that
    ascent is shorter, so a box lined up on the hhea top paints the words high.
    """
    cached = _EM_FRACTIONS.get(font_name)
    if cached is not None or font_name in _EM_FRACTIONS:
        return cached
    found = find_font(font_name)
    parsed = _read_em_fractions(found) if found else None
    _EM_FRACTIONS[font_name] = parsed
    return parsed


def _read_em_fractions(found):
    path, index = found
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError:
        return None
    if data[:4] == b"ttcf":
        count = struct.unpack_from(">I", data, 8)[0]
        if index < 0 or index >= count:
            return None
        origin = struct.unpack_from(">%dI" % count, data, 12)[index]
    else:
        origin = 0
    if origin + 12 > len(data):
        return None
    tables = {}
    count = struct.unpack_from(">H", data, origin + 4)[0]
    cursor = origin + 12
    for _ in range(count):
        if cursor + 16 > len(data):
            return None
        tag, _checksum, offset, _length = struct.unpack_from(">4sIII", data, cursor)
        tables[tag] = offset
        cursor += 16

    def short(offset, signed):
        if offset < 0 or offset + 2 > len(data):
            return None
        return struct.unpack_from(">h" if signed else ">H", data, offset)[0]

    head = tables.get(b"head")
    hhea = tables.get(b"hhea")
    os2 = tables.get(b"OS/2")
    if head is None or hhea is None:
        return None
    units = short(head + 18, False)
    hhea_ascent = short(hhea + 4, True)
    hhea_descent = short(hhea + 6, True)
    if not units or hhea_ascent is None or hhea_descent is None:
        return None
    typo = short(os2 + 68, True) if os2 is not None else None
    if not typo or typo <= 0:
        typo = hhea_ascent
    return (hhea_ascent / units, abs(hhea_descent) / units, typo / units)


def _typo_ascent(font_name, pixels):
    """Pixels from the top of a Photoshop text box down to the baseline."""
    fractions = _em_fractions(font_name)
    if not fractions:
        return float(pixels)
    return fractions[2] * float(pixels)


def _text_width(font, text):
    if not text:
        return 0.0
    if hasattr(font, "getlength"):
        return float(font.getlength(text))
    box = font.getbbox(text)
    return float(box[2] - box[0])


def _prepare_lines(title, motion, height):
    """Each line is its pieces, measured. Pieces on one line share a baseline."""
    prepared = []
    for pieces in title.styled_lines():
        drawn = []
        for style in pieces:
            pixels = _font_pixels(style.size, height, motion.scale)
            ascent, descent, ink = _line_metrics(style.font, pixels, style.text)
            drawn.append((style, pixels, ascent, descent, ink))
        prepared.append(drawn)
    return prepared


def _line_box(drawn):
    ascent = max(item[2] for item in drawn)
    descent = max(item[3] for item in drawn)
    ink = sum(item[4] for item in drawn)
    return ascent, descent, ink


def _draw_upright(title, motion, width, height):
    """The PNG's pixels before rotation, and one full-frame image per line.

    Rotation stays out of these pixels. The PNG turns the composite afterwards.
    A PSD keeps the words upright and leaves the turn on the clip. A line whose
    size changes mid-way is drawn as pieces on one baseline, centered together.
    """
    if Image is None:
        raise TitleError(
            "Drawing transparent title stills needs Pillow, which the desktop app includes.")
    cx = width / 2.0 + motion.horiz * width
    cy = height / 2.0 + motion.vert * height
    prepared = _prepare_lines(title, motion, height)
    boxes = [_line_box(drawn) for drawn in prepared]
    total = sum(ascent + descent for ascent, descent, _ink in boxes)
    top = cy - total / 2.0

    def paint(only):
        image = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(image)
        y = top
        for index, drawn in enumerate(prepared):
            ascent, descent, ink = boxes[index]
            if only is None or index == only:
                baseline = y + ascent
                x = cx - ink / 2.0
                for style, pixels, _ascent, _descent, text_width in drawn:
                    if not style.text:
                        continue
                    font = _load_font(style.font, pixels)
                    fill = (style.color[0], style.color[1], style.color[2], 255)
                    try:
                        draw.text((x, baseline), style.text, font=font, fill=fill, anchor="ls")
                    except TypeError:
                        draw.text((x, y), style.text, font=font, fill=fill)
                    x += text_width
            y += ascent + descent
        return image

    lines = [paint(index) for index, drawn in enumerate(prepared)
             if any(style.text for style, _pixels, _ascent, _descent, _ink in drawn)]
    return paint(None), lines, cx, cy


def _render_png(title, motion, width, height):
    image, _lines, cx, cy = _draw_upright(title, motion, width, height)
    if abs(motion.rotation) > 0.01:
        resample = getattr(getattr(Image, "Resampling", Image), "BICUBIC")
        image = image.rotate(-motion.rotation, resample=resample, center=(cx, cy))
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def _line_metrics(font_name, pixels, text):
    """Ascent, descent and ink width. The PNG stacks these em boxes.

    Without Pillow the box is the point size tall and a character wide per
    letter, which is enough that center justification does not wrap the line.
    """
    if Image is not None:
        font = _load_font(font_name, pixels)
        ascent, descent = _metrics(font)
        return ascent, descent, _text_width(font, text)
    return float(pixels), 0.0, float(len(text) * pixels)


def _packbits(row):
    """Pack one scanline. A row of a video frame stays well under 65535 bytes."""
    out = bytearray()
    index = 0
    length = len(row)
    while index < length:
        if index + 1 < length and row[index] == row[index + 1]:
            end = index + 1
            while end < length and end - index < 128 and row[end] == row[index]:
                end += 1
            run = end - index
            out.append((1 - run) & 0xFF)
            out.append(row[index])
            index = end
            continue
        end = index + 1
        while end < length and end - index < 128:
            if end + 1 < length and row[end] == row[end + 1]:
                break
            end += 1
        literal = end - index
        out.append(literal - 1)
        out.extend(row[index:end])
        index = end
    if len(out) > 65535:
        raise TitleError("The Photoshop preview could not be written.")
    return bytes(out)


def _rle_plane(plane, width, height):
    """One channel: compression, then this channel's row sizes, then the rows."""
    counts = []
    packed = bytearray()
    for y in range(height):
        blob = _packbits(plane[y * width:(y + 1) * width])
        counts.append(len(blob))
        packed.extend(blob)
    header = struct.pack(">H", 1)
    sizes = b"".join(struct.pack(">H", count) for count in counts)
    return header + sizes + packed


def _rle_merged(planes, width, height):
    """The flat picture: every row size first, then the rows. Order is R, G, B, A."""
    counts = []
    packed = bytearray()
    for plane in planes:
        for y in range(height):
            blob = _packbits(plane[y * width:(y + 1) * width])
            counts.append(len(blob))
            packed.extend(blob)
    header = struct.pack(">H", 1)
    sizes = b"".join(struct.pack(">H", count) for count in counts)
    return header + sizes + packed


def _write_psd(doc, path):
    """The library prints the path it wrote. The export does not need that line."""
    saved_out = os.dup(1)
    saved_err = os.dup(2)
    try:
        with open(os.devnull, "w") as sink:
            os.dup2(sink.fileno(), 1)
            os.dup2(sink.fileno(), 2)
            doc.write(path)
    finally:
        os.dup2(saved_out, 1)
        os.dup2(saved_err, 2)
        os.close(saved_out)
        os.close(saved_err)


def _image_planes(image):
    if image.mode != "RGBA":
        image = image.convert("RGBA")
    return [band.tobytes() for band in image.split()]


def _psd_slice(data, offset, size):
    if offset < 0 or size < 0 or offset + size > len(data):
        raise TitleError("The Photoshop preview could not be written.")
    return data[offset:offset + size]


def _read_layers(data):
    """Header size plus each layer record. Channel pixels follow the records."""
    if len(data) < 26 or data[:4] != b"8BPS" or struct.unpack_from(">H", data, 4)[0] != 1:
        raise TitleError("The Photoshop preview could not be written.")
    _channels, height, width, depth, _mode = struct.unpack_from(">HIIHH", data, 12)
    if depth != 8 or width < 1 or height < 1:
        raise TitleError("The Photoshop preview could not be written.")
    offset = 26
    color_len = struct.unpack_from(">I", data, offset)[0]
    offset += 4 + color_len
    resource_len = struct.unpack_from(">I", data, offset)[0]
    offset += 4 + resource_len
    section_at = offset
    section_len = struct.unpack_from(">I", data, offset)[0]
    offset += 4
    section_end = offset + section_len
    _psd_slice(data, section_at, 4 + section_len)
    info_len = struct.unpack_from(">I", data, offset)[0]
    offset += 4
    info_end = offset + info_len
    if info_end > section_end:
        raise TitleError("The Photoshop preview could not be written.")
    layers = []
    count = 0
    if info_len >= 2:
        count = struct.unpack_from(">h", data, offset)[0]
        offset += 2
        for _index in range(abs(count)):
            _psd_slice(data, offset, 18)
            _top, _left, _bottom, _right, nch = struct.unpack_from(">iiiiH", data, offset)
            chan_at = offset + 18
            _psd_slice(data, chan_at, 6 * nch)
            channels_here = []
            for chan in range(nch):
                cid, clen = struct.unpack_from(">hI", data, chan_at + 6 * chan)
                channels_here.append((cid, clen))
            tail_at = chan_at + 6 * nch
            _psd_slice(data, tail_at, 16)
            if data[tail_at:tail_at + 4] != b"8BIM":
                raise TitleError("The Photoshop preview could not be written.")
            extra = struct.unpack_from(">I", data, tail_at + 12)[0]
            record_end = tail_at + 16 + extra
            layers.append({
                "channels": channels_here,
                "tail": _psd_slice(data, tail_at, record_end - tail_at),
                "record": _psd_slice(data, offset, record_end - offset),
            })
            offset = record_end
        for layer in layers:
            blobs = []
            for _cid, clen in layer["channels"]:
                blobs.append(_psd_slice(data, offset, clen))
                offset += clen
            layer["blobs"] = blobs
        if offset > info_end:
            raise TitleError("The Photoshop preview could not be written.")
    return {
        "height": height,
        "width": width,
        "section_at": section_at,
        "count": count,
        "layers": layers,
        "after": data[info_end:section_end],
    }


# Photoshop's save stores -1 here. A text layer left at 1, with no pixels of
# its own, is a file Resolve will not open.
_TEXT_INDEX_LIVE = b"TextIndexlong\x00\x00\x00\x01"
_TEXT_INDEX_SAVED = b"TextIndexlong\xff\xff\xff\xff"


def _attach_preview(data, composite, line_images):
    """Put a picture on each text layer, and the whole card in the merged image.

    Resolve displays the merged image. It reports a text layer with an empty
    box as media offline, which is why a Photoshop save used to be required:
    that save rasters each line and writes the flat picture. Each layer gets
    only its own line, so Photoshop does not stack copies of the whole card.
    """
    parsed = _read_layers(data)
    width = parsed["width"]
    height = parsed["height"]
    if composite.size != (width, height):
        raise TitleError("The Photoshop preview could not be written.")
    for image in line_images:
        if image.size != (width, height):
            raise TitleError("The Photoshop preview could not be written.")
    empty = [layer for layer in parsed["layers"] if not layer["channels"]]
    chosen = line_images if len(line_images) == len(empty) else [composite] * len(empty)
    assigned = {id(layer): image for layer, image in zip(empty, chosen)}
    records = []
    blobs = []
    for layer in parsed["layers"]:
        image = assigned.get(id(layer))
        if image is None:
            records.append(layer["record"])
            blobs.extend(layer["blobs"])
            continue
        red, green, blue, alpha = _image_planes(image)
        # Layer channels are alpha, red, green, blue. -1 is the alpha id.
        planes = (alpha, red, green, blue)
        ids = (-1, 0, 1, 2)
        encoded = [_rle_plane(plane, width, height) for plane in planes]
        info = b"".join(struct.pack(">hI", cid, len(blob)) for cid, blob in zip(ids, encoded))
        tail = layer["tail"].replace(_TEXT_INDEX_LIVE, _TEXT_INDEX_SAVED)
        records.append(struct.pack(">iiiiH", 0, 0, height, width, 4) + info + tail)
        blobs.extend(encoded)
    if parsed["layers"]:
        body = struct.pack(">h", parsed["count"]) + b"".join(records) + b"".join(blobs)
        if len(body) % 2:
            body += b"\x00"
    else:
        body = b""
    layer_info = struct.pack(">I", len(body)) + body
    section = layer_info + parsed["after"]
    merged = _rle_merged(_image_planes(composite), width, height)
    return (
        data[:12]
        + struct.pack(">H", 4)
        + data[14:parsed["section_at"]]
        + struct.pack(">I", len(section))
        + section
        + merged
    )


def _layer_name(text, used):
    base = text.replace("\x00", "").strip() or "Line"
    if len(base) > 250:
        base = base[:250]
    count = used.get(base, 0) + 1
    used[base] = count
    if count == 1:
        return base
    suffix = " %d" % count
    return base[:250 - len(suffix)] + suffix


def _fill_color(color):
    red, green, blue = color
    # Official channel order is alpha, red, green, blue.
    return [1.0, red / 255.0, green / 255.0, blue / 255.0]


def _apply_piece_styles(layer, drawn):
    """Give one text layer a size, font and colour for each piece of the line.

    The library keeps a trailing mark past the last character, inside the last
    run. Styling that mark with the last piece leaves it one run. Offsets passed
    to ``split_style_run`` are relative to the run being split.
    """
    for index, (style, _pixels, _ascent, _descent, _ink) in enumerate(drawn[:-1]):
        layer.split_style_run(index, len(style.text))
    start = 0
    total = sum(layer.style_run_lengths() or [])
    visible = sum(len(style.text) for style, _pixels, _ascent, _descent, _ink in drawn)
    for style, pixels, _ascent, _descent, _ink in drawn:
        end = start + len(style.text)
        if end == start:
            continue
        if end == visible:
            end = total
        layer.style_range(start, end).set_font(style.font or "Helvetica").set_font_size(
            float(pixels)).set_fill_color(_fill_color(style.color))
        start += len(style.text)


def _render_psd(title, motion, width, height):
    """One transparent Photoshop document, one text layer per line.

    The stack matches the PNG: em boxes, no extra leading, centered on the
    Basic Motion point. Each box starts where Photoshop's baseline lands on
    the picture's baseline. The font value is the PostScript name Boris stored.
    72 dpi makes the point size the same number of pixels the PNG draws.
    A line whose size changes mid-way stays one layer, with a style run per
    piece, so the line still centers as a whole. Each layer also holds a
    picture of its own line, and the file holds the whole card, which is the
    picture Resolve displays.
    """
    if psapi is None:
        raise TitleError(
            "Writing editable Photoshop titles needs the desktop app, "
            "which writes the Photoshop files.")
    cx = width / 2.0 + motion.horiz * width
    cy = height / 2.0 + motion.vert * height
    prepared = _prepare_lines(title, motion, height)
    boxes = [_line_box(drawn) for drawn in prepared]
    total = sum(ascent + descent for ascent, descent, _ink in boxes)
    top = cy - total / 2.0
    doc = psapi.LayeredFile_8bit(psapi.enum.ColorMode.rgb, int(width), int(height))
    doc.dpi = 72.0
    y = top
    names = {}
    for drawn, (ascent, descent, ink) in zip(prepared, boxes):
        visible = [item for item in drawn if item[0].text]
        if visible:
            # A box only as wide as the ink clips the side bearings and can wrap
            # a center-justified line. A frame-wide box stays on the same center.
            pixels = max(item[1] for item in visible)
            box_w = max(float(width), ink + 2.0 * pixels)
            first, first_pixels, _ascent, _descent, _ink = visible[0]
            text = "".join(item[0].text for item in visible)
            # The picture's baseline is one hhea ascent below the em top.
            # Photoshop measures that same step with the typographic ascent.
            baseline = y + ascent
            typo = max(_typo_ascent(item[0].font, item[1]) for item in visible)
            position_y = baseline - typo
            box_h = max(1.0, baseline + descent - position_y)
            layer = psapi.TextLayer_8bit(
                layer_name=_layer_name(text, names),
                text=text,
                font=first.font or "Helvetica",
                font_size=float(first_pixels),
                fill_color=_fill_color(first.color),
                position_x=cx - box_w / 2.0,
                position_y=position_y,
                box_width=box_w,
                box_height=box_h,
            )
            if len(visible) > 1:
                _apply_piece_styles(layer, visible)
            layer.style_all().set_auto_leading(False).set_leading(box_h)
            layer.paragraph_all().set_justification(psapi.enum.Justification.Center)
            # Photoshop's layer Fill is a separate slider from the text colour.
            # A new text layer comes back at 0, which hides the words.
            layer.fill = 1.0
            doc.add_layer(layer)
        # The next line keeps the picture's em box, which is taller than the
        # Photoshop box on faces whose typographic ascent is the shorter one.
        y += ascent + descent
    fd, path = tempfile.mkstemp(suffix=".psd")
    os.close(fd)
    os.remove(path)
    try:
        _write_psd(doc, path)
        with open(path, "rb") as fh:
            data = fh.read()
    finally:
        if os.path.exists(path):
            os.remove(path)
    if not data.startswith(b"8BPS"):
        raise TitleError("The Photoshop file was not written.")
    if Image is None:
        return data
    composite, lines, _cx, _cy = _draw_upright(title, motion, width, height)
    try:
        return _attach_preview(data, composite, lines)
    except (struct.error, ValueError, IndexError) as exc:
        raise TitleError("The Photoshop preview could not be written.") from exc
