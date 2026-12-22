"""Title 3D: decode the Boris blob, splice it out, and draw a still or a PSD."""

import base64
import io
import json
import os
import re
import struct
import tempfile
import unittest
from pathlib import Path

from orchestrator import title3d
from orchestrator.xmeml_emit import private_encode

FIX = Path(__file__).resolve().parent / "fixtures"


def blob(name):
    return (FIX / name).read_bytes()


def generator(data, center=None, shadow=True, blur=True, rotation=None):
    filters = []
    if center is not None or rotation is not None:
        horiz, vert = center if center is not None else ("0", "0")
        filters.append(
            "<filter><effect><name>Basic Motion</name><effectid>basic</effectid>"
            "<parameter><parameterid>scale</parameterid><name>Scale</name>"
            "<valuemin>0</valuemin><valuemax>1000</valuemax><value>100</value></parameter>"
            "<parameter><parameterid>rotation</parameterid><name>Rotation</name>"
            "<value>%s</value></parameter>"
            "<parameter><parameterid>center</parameterid><name>Center</name><value>"
            "<horiz>%s</horiz><vert>%s</vert></value></parameter>"
            "</effect></filter>" % ("0" if rotation is None else rotation, horiz, vert))
    if shadow:
        filters.append(
            "<filter><enabled>TRUE</enabled><effect><name>Drop Shadow</name>"
            "<effectid>dropshadow</effectid></effect></filter>")
    if blur:
        filters.append(
            "<filter><enabled>FALSE</enabled><effect><name>Motion Blur</name>"
            "<effectid>motionblur</effectid></effect></filter>")
    return (
        '<generatoritem id="Title 3D">'
        "<name>Title 3D</name><duration>2880</duration>"
        "<rate><timebase>24</timebase><ntsc>TRUE</ntsc></rate>"
        "<in>1410</in><out>1483</out><start>-1</start><end>-1</end>"
        "<enabled>TRUE</enabled><anamorphic>FALSE</anamorphic>"
        "<alphatype>straight</alphatype>"
        "<effect><name>Title 3D</name><effectid>Title3D</effectid>"
        "<effecttype>generator</effecttype><mediatype>video</mediatype>"
        "<privatestate><![CDATA[%s]]></privatestate></effect>"
        "%s"
        "<itemhistory><uuid>ABC-KEEP</uuid></itemhistory>"
        "</generatoritem>" % (private_encode(data), "".join(filters)))


def document(body, width=1920, height=1080):
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<xmeml version="5"><sequence id="seq"><media><video>'
        "<clipitem><samplecharacteristics><width>320</width><height>240</height>"
        "</samplecharacteristics></clipitem>"
        "<format><samplecharacteristics><width>%d</width><height>%d</height>"
        "</samplecharacteristics></format>"
        "<track>BEFORE%sAFTER</track>"
        "<clipitem><samplecharacteristics><width>640</width><height>480</height>"
        "</samplecharacteristics></clipitem>"
        "</video></media></sequence></xmeml>" % (width, height, body))
    return xml.encode("utf-8")


class DecodeTests(unittest.TestCase):
    def test_roundtrip(self):
        data = bytes(range(256)) * 3 + b"BGrf tail"
        self.assertEqual(title3d.private_decode(private_encode(data)), data)

    def test_known_cards(self):
        centered = title3d.parse_title(blob("title3d_gen0.bin"))
        self.assertEqual(centered.text, "CENTERED SAMPLES\nSUBTITLE")
        self.assertEqual([face.size for face in centered.faces], [48, 30, 36, 36])
        self.assertEqual(centered.faces[0].font, "Cochin")
        self.assertEqual(centered.faces[0].color, (235, 235, 235))
        # The 48pt face styles only the line break. The lines are 36 and 30.
        self.assertEqual([style.size for style in centered.line_styles()], [36, 30])
        words, size, color, font = centered.editable()
        self.assertEqual((words, size, font), ("CENTERED SAMPLES\nSUBTITLE", 36, "Cochin"))

        main = title3d.parse_title(blob("title3d_gen2.bin"))
        self.assertEqual(main.text, "SAMPLE O'TITLE\nSECOND LINE.")
        self.assertEqual(
            [(style.size, style.font) for style in main.line_styles()],
            [(36, "Cochin"), (68, "DemocraticaRegular")])

        name = title3d.parse_title(blob("title3d_gen3.bin"))
        self.assertEqual(name.text, "OFFSET CREDIT LINE")
        self.assertEqual([style.size for style in name.line_styles()], [20])

        casting = title3d.parse_title(blob("title3d_gen10.bin"))
        self.assertIn("LABEL & CO PARTNERS", casting.text)
        self.assertIn("'", title3d.parse_title(blob("title3d_gen2.bin")).text)

    def test_per_line_when_counts_match(self):
        # The two-line card above has more faces than lines. One face per line keeps order.
        title = title3d.Title(
            "and\nLOWER LINE",
            (title3d.Face(20, (235, 235, 235), "Cochin"),
             title3d.Face(18, (235, 235, 235), "Cochin")))
        self.assertEqual([style.size for style in title.line_styles()], [20, 18])

    def test_tie_takes_the_larger_size(self):
        # Counts differ, so every line uses the modal size. 18 and 20 appear
        # once each; the tie takes the larger size. One face per line is a
        # different rule and is covered above.
        title = title3d.Title(
            "One\nTwo\nThree",
            (title3d.Face(18, (1, 1, 1), "Cochin"),
             title3d.Face(20, (1, 1, 1), "Cochin")))
        self.assertEqual([style.size for style in title.line_styles()], [20, 20, 20])


def _pack_style(face):
    return (
        b"\x00\x01\x00\x0c\x00\x00"
        + struct.pack("<H", face.font_id)
        + b"\x00\x00"
        + bytes([face.size])
        + b"".join(struct.pack("<H", channel) for channel in face.color))


def _pack_face(face):
    name = face.font.encode("ascii")
    return (
        b"\x00\x04"
        + struct.pack("<H", face.font_id)
        + b"\x00\x00"
        + bytes([face.size])
        + b"".join(struct.pack("<H", channel) for channel in face.color)
        + bytes([len(name)])
        + name)


def boris_blob(text, faces, runs):
    """A Title 3D blob whose run list is the one ``runs`` describes.

    ``runs`` is ``(face index, exclusive end)`` across ``text``. The last end
    is the length of the text and is stored as a face index on its own.
    """
    stored = text.replace("\n", "\r").encode("utf-16-le")
    count = len(faces)
    header = struct.pack("<HHHHH", 0, 20 + 4 * count, 1, count, count) + b"\x01"
    body = bytearray(b"\x00\x00\x00")
    for index, (style, end) in enumerate(runs):
        body += struct.pack("<H", style)
        if not (index == len(runs) - 1 and end == len(text)):
            body += struct.pack("<H", end)
    return (
        b"BGrf"
        + len(stored).to_bytes(2, "little")
        + stored
        + header
        + b"".join(_pack_style(face) for face in faces)
        + bytes(body)
        + b"".join(_pack_face(face) for face in faces))


class RunTests(unittest.TestCase):
    def test_a_size_change_survives_the_blob(self):
        grey = (235, 235, 235)
        faces = (
            title3d.Face(28, grey, "Cochin", 0x3B39),
            title3d.Face(22, grey, "Helvetica", 0x0001),
            title3d.Face(10, (10, 20, 30), "Helvetica", 0x0001),
        )
        text = "WIDE\nBIG tail"
        # 4 letters, the break, then BIG, then " tail".
        title = title3d.parse_title(boris_blob(text, faces, ((0, 5), (1, 8), (2, 13))))
        self.assertEqual(title.text, text)
        self.assertEqual(
            [[(piece.size, piece.font, piece.text) for piece in line] for line in title.styled_lines()],
            [[(28, "Cochin", "WIDE")], [(22, "Helvetica", "BIG"), (10, "Helvetica", " tail")]])
        self.assertEqual(title.styled_lines()[1][1].color, (10, 20, 30))
        # Resolve has one size, and it is the largest piece that is drawn.
        _words, size, _color, font = title.editable()
        self.assertEqual((size, font), (28, "Cochin"))

    def test_premiere_records_each_size(self):
        grey = (235, 235, 235)
        faces = (
            title3d.Face(28, grey, "Cochin", 0x3B39),
            title3d.Face(22, grey, "Helvetica", 0x0001),
            title3d.Face(10, (10, 20, 30), "Helvetica", 0x0001),
        )
        data = boris_blob("WIDE\nBIG tail", faces, ((0, 5), (1, 8), (2, 13)))
        out, _sides = title3d.rewrite(document(generator(data, shadow=False, blur=False)), "premiere", "Reel")
        text = out.decode("utf-8")
        values = re.findall(r"<value>([A-Za-z0-9+/=]{40,})</value>", text)
        sheet = json.loads(base64.b64decode(values[0])[8:].decode("utf-16-le"))["mTextParam"]["mStyleSheet"]
        # Points become pixels at 1080/360. BIG starts at 5, " tail" at 8.
        self.assertEqual(sheet["mFontSize"]["mParamValues"], [[0.0, 84.0], [5.0, 66.0], [8.0, 30.0]])
        self.assertEqual(sheet["mFontName"]["mParamValues"], [[0, "Cochin"], [5, "Helvetica"]])
        self.assertEqual(
            sheet["mFillColor"]["mParamValues"],
            [[0.0, float((235 << 16) | (235 << 8) | 235)], [8.0, float((10 << 16) | (20 << 8) | 30)]])


class SpliceTests(unittest.TestCase):
    def setUp(self):
        self.card = blob("title3d_gen10.bin")
        self.src = document(generator(self.card, center=("-0.201802", "0.366309")))

    def test_original_is_untouched(self):
        out, sides = title3d.rewrite(self.src, "original", "05 - Sony")
        self.assertEqual(out, self.src)
        self.assertEqual(sides, [])

    def test_no_title_is_untouched(self):
        src = document('<generatoritem id="Color"><effect><effectid>Color</effectid></effect></generatoritem>')
        out, sides = title3d.rewrite(src, "resolve", "05 - Sony")
        self.assertEqual(out, src)
        self.assertEqual(sides, [])

    def test_bytes_outside_the_generator_stay(self):
        modes = ["resolve", "premiere", "png"]
        if title3d.psd_available():
            modes.append("psd")
        for mode in modes:
            out, _sides = title3d.rewrite(self.src, mode, "05 - Sony")
            text = out.decode("utf-8")
            self.assertIn("BEFORE", text)
            self.assertIn("AFTER", text)
            self.assertIn("<width>320</width>", text)
            self.assertIn("<width>640</width>", text)
            self.assertNotIn("Title3D", text)
            # The decoy widths are the only bytes those tags had. The sequence
            # size is the format block, and it is still there.
            self.assertIn("<width>1920</width>", text)

    def test_resolve_keeps_timing_motion_and_escapes(self):
        out, sides = title3d.rewrite(self.src, "resolve", "05 - Sony")
        text = out.decode("utf-8")
        self.assertEqual(sides, [])
        self.assertIn("<effectid>Text</effectid>", text)
        self.assertIn("<start>-1</start>", text)
        self.assertIn("<end>-1</end>", text)
        self.assertIn("<in>1410</in>", text)
        self.assertIn("<uuid>ABC-KEEP</uuid>", text)
        self.assertIn("LABEL &amp; CO PARTNERS", text)
        self.assertIn("&#13;", text)
        self.assertIn("-0.201802", text)
        self.assertIn("dropshadow", text)
        self.assertNotIn("motionblur", text)
        self.assertIn("<alphatype>black</alphatype>", text)
        # 20pt on a 1080-line frame is 60 pixels. Resolve draws the face at
        # 46px, so the Basic Motion scale carries 100 * 60/46.
        self.assertIn("<value>60</value>", text)
        self.assertIn("<value>130.4348</value>", text)

    def test_premiere_graphic_and_apostrophe(self):
        src = document(generator(blob("title3d_gen2.bin"), center=("0", "0"), shadow=False, blur=False))
        out, _sides = title3d.rewrite(src, "premiere", "Reel")
        text = out.decode("utf-8")
        self.assertIn("<effectid>GraphicAndType</effectid>", text)
        self.assertIn("<mediaSource>GraphicAndType</mediaSource>", text)
        self.assertIn("<start>-1</start>", text)
        self.assertNotIn("<effectid>basic</effectid>", text)
        values = re.findall(r"<value>([A-Za-z0-9+/=]{40,})</value>", text)
        self.assertTrue(values)
        raw = base64.b64decode(values[0])
        decoded = raw[8:].decode("utf-16-le")
        self.assertIn("SAMPLE O'TITLE", decoded)
        self.assertIn("SECOND LINE.", decoded)
        sheet = json.loads(decoded)["mTextParam"]["mStyleSheet"]
        # 36pt and 68pt on a 1080-line frame. The second line starts at character 15.
        self.assertEqual(sheet["mFontSize"]["mParamValues"], [[0.0, 108.0], [15.0, 204.0]])
        self.assertEqual(
            sheet["mFontName"]["mParamValues"],
            [[0, "Cochin"], [15, "DemocraticaRegular"]])


class PngTests(unittest.TestCase):
    def setUp(self):
        if not title3d.png_available():
            self.skipTest("Pillow is not installed")

    def test_centered_and_offset(self):
        from PIL import Image
        centered = document(generator(blob("title3d_gen0.bin"), center=None, shadow=False, blur=False))
        offset = document(generator(
            blob("title3d_gen3.bin"), center=("-0.2", "0.25"), shadow=False, blur=False))
        out_c, sides_c = title3d.rewrite(centered, "png", "05 - Sony")
        out_o, sides_o = title3d.rewrite(offset, "png", "05 - Sony")
        self.assertEqual(len(sides_c), 1)
        self.assertEqual(sides_c[0][0], "05 - Sony titles/card-a.png")
        self.assertIn("<name>01.png</name>", out_c.decode("utf-8"))
        self.assertIn("file://./05%20-%20Sony%20titles/card-a.png", out_c.decode("utf-8"))
        self.assertNotIn("<effectid>basic</effectid>", out_o.decode("utf-8"))
        self.assertIn("<start>-1</start>", out_o.decode("utf-8"))
        self.assertIn("<alphatype>straight</alphatype>", out_o.decode("utf-8"))

        def ink(data):
            im = Image.open(io.BytesIO(data))
            self.assertEqual(im.size, (1920, 1080))
            self.assertEqual(im.mode, "RGBA")
            self.assertEqual(im.getpixel((0, 0))[3], 0)
            self.assertEqual(im.getpixel((1919, 1079))[3], 0)
            alpha = im.split()[-1]
            box = alpha.point(lambda p: 255 if p >= 16 else 0).getbbox()
            self.assertIsNotNone(box)
            pixels = alpha.get_flattened_data() if hasattr(alpha, "get_flattened_data") else alpha.getdata()
            self.assertGreater(max(pixels), 200)
            return box

        box = ink(sides_c[0][1])
        mid_x = (box[0] + box[2]) / 2
        mid_y = (box[1] + box[3]) / 2
        self.assertAlmostEqual(mid_x, 960, delta=40)
        self.assertAlmostEqual(mid_y, 540, delta=40)

        box = ink(sides_o[0][1])
        mid_x = (box[0] + box[2]) / 2
        mid_y = (box[1] + box[3]) / 2
        # center -0.2, +0.25 is left and down from the middle of the frame.
        self.assertLess(mid_x, 800)
        self.assertGreater(mid_y, 700)

    def test_a_size_change_inside_a_line_is_drawn(self):
        from PIL import Image
        grey = (255, 255, 255)
        title = title3d.Title(
            "LEFT RIGHT",
            (title3d.Face(72, grey, "Helvetica"),
             title3d.Face(12, grey, "Helvetica")),
            ((0, 5), (1, 10)))
        image = Image.open(io.BytesIO(title3d._render_png(title, title3d.Motion(), 640, 360)))
        alpha = image.split()[-1]
        columns = []
        for x in range(image.size[0]):
            ink = [y for y in range(image.size[1]) if alpha.getpixel((x, y)) >= 16]
            if ink:
                columns.append((x, ink[-1] - ink[0]))
        self.assertGreater(len(columns), 8)
        quarter = max(1, len(columns) // 4)
        left = max(height for _x, height in columns[:quarter])
        right = max(height for _x, height in columns[-quarter:])
        # 72pt against 12pt on a 360-line frame. The left word is the tall one.
        self.assertGreater(left, right + 30)


def psd_layers(data):
    """Read text layers back. Skips nothing: the caller already checked the library."""
    import photoshopapi as psapi
    fd, path = tempfile.mkstemp(suffix=".psd")
    os.close(fd)
    with open(path, "wb") as fh:
        fh.write(data)
    try:
        doc = psapi.LayeredFile.read(path)
        found = []
        for layer in list(doc.layers):
            count = layer.style_run_count
            font_idx = layer.style_run_font(0)
            fonts = []
            sizes = []
            fills = []
            for index in range(count):
                run_font = layer.style_run_font(index)
                fonts.append(None if run_font is None else layer.font_postscript_name(run_font))
                sizes.append(layer.style_run_font_size(index))
                fills.append(list(layer.style_run_fill_color(index) or []))
            found.append({
                "name": layer.name,
                "text": layer.text,
                "size": layer.style_run_font_size(0),
                "sizes": sizes,
                "fonts": fonts,
                "fills": fills,
                "lengths": list(layer.style_run_lengths() or []),
                "font": None if font_idx is None else layer.font_postscript_name(font_idx),
                "fill": list(layer.style_run_fill_color(0) or []),
                "layer_fill": layer.fill,
                "just": layer.paragraph_run_justification(0),
                "pos": tuple(layer.position()),
                "box": (layer.box_width(), layer.box_height()),
            })
        del doc
        return found
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


def _unpack_row(data, width):
    out = bytearray()
    index = 0
    while len(out) < width:
        if index >= len(data):
            raise AssertionError("packed row ended early")
        control = data[index]
        index += 1
        if control >= 128:
            control -= 256
        if control >= 0:
            out += data[index:index + control + 1]
            index += control + 1
        elif control != -128:
            out += bytes([data[index]]) * (1 - control)
            index += 1
    if len(out) != width:
        raise AssertionError("packed row has %d bytes" % len(out))
    return bytes(out), index


def _decode_plane(blob, width, height):
    compression = struct.unpack_from(">H", blob, 0)[0]
    if compression == 0:
        return blob[2:2 + width * height], 2 + width * height
    if compression != 1:
        raise AssertionError("compression %s" % compression)
    counts = struct.unpack_from(">%dH" % height, blob, 2)
    offset = 2 + 2 * height
    rows = []
    for count in counts:
        row, used = _unpack_row(blob[offset:offset + count], width)
        if used != count:
            raise AssertionError("row used %d of %d" % (used, count))
        rows.append(row)
        offset += count
    return b"".join(rows), offset


def _decode_psd(data):
    """Merged R, G, B, A and each layer's planes, in file order.

    The Photoshop library reads the words and does not return these pixels.
    """
    channels, height, width = struct.unpack_from(">HII", data, 12)[:3]
    offset = 26
    offset += 4 + struct.unpack_from(">I", data, offset)[0]
    offset += 4 + struct.unpack_from(">I", data, offset)[0]
    section_len = struct.unpack_from(">I", data, offset)[0]
    offset += 4
    section_end = offset + section_len
    info_len = struct.unpack_from(">I", data, offset)[0]
    offset += 4
    layers = []
    if info_len >= 2:
        count = abs(struct.unpack_from(">h", data, offset)[0])
        offset += 2
        records = []
        for _index in range(count):
            top, left, bottom, right, nch = struct.unpack_from(">iiiiH", data, offset)
            chan_at = offset + 18
            chans = []
            for chan in range(nch):
                cid, clen = struct.unpack_from(">hI", data, chan_at + 6 * chan)
                chans.append((cid, clen))
            extra = struct.unpack_from(">I", data, chan_at + 6 * nch + 12)[0]
            record_end = chan_at + 6 * nch + 16 + extra
            records.append({
                "bounds": (top, left, bottom, right),
                "channels": chans,
                "width": right - left,
                "height": bottom - top,
            })
            offset = record_end
        for record in records:
            planes = []
            for _cid, clen in record["channels"]:
                plane, used = _decode_plane(
                    data[offset:offset + clen], record["width"], record["height"])
                if used != clen:
                    raise AssertionError("channel used %d of %d" % (used, clen))
                planes.append(plane)
                offset += clen
            record["planes"] = planes
            layers.append(record)
    compression = struct.unpack_from(">H", data, section_end)[0]
    if compression != 1:
        raise AssertionError("merged compression %s" % compression)
    counts = struct.unpack_from(">%dH" % (channels * height), data, section_end + 2)
    cursor = section_end + 2 + 2 * channels * height
    merged = []
    for channel in range(channels):
        rows = []
        for y in range(height):
            count = counts[channel * height + y]
            row, used = _unpack_row(data[cursor:cursor + count], width)
            if used != count:
                raise AssertionError("merged row used %d of %d" % (used, count))
            rows.append(row)
            cursor += count
        merged.append(b"".join(rows))
    if cursor != len(data):
        raise AssertionError("merged ended at %d of %d" % (cursor, len(data)))
    return {"channels": channels, "size": (width, height), "layers": layers, "merged": merged}


def _ink_counts(red, green, blue, alpha):
    """Opaque pixels that are clearly red or clearly blue."""
    reds = blues = 0
    for index, cover in enumerate(alpha):
        if cover <= 200:
            continue
        if red[index] > 180 and blue[index] < 30 and green[index] < 30:
            reds += 1
        elif blue[index] > 180 and red[index] < 30 and green[index] < 30:
            blues += 1
    return reds, blues


def _layer_ink(layer):
    """A layer stores alpha, then red, green and blue."""
    alpha, red, green, blue = layer["planes"]
    return _ink_counts(red, green, blue, alpha)


class PsdTests(unittest.TestCase):
    def setUp(self):
        if not title3d.psd_available():
            self.skipTest("photoshopapi is not installed")

    def test_apostrophe_and_sidecar(self):
        src = document(generator(
            blob("title3d_gen2.bin"), center=("0", "0"), shadow=False, blur=False))
        out, sides = title3d.rewrite(src, "psd", "05 - Sony")
        text = out.decode("utf-8")
        self.assertEqual(len(sides), 1)
        self.assertEqual(sides[0][0], "05 - Sony titles/card-a.psd")
        self.assertTrue(sides[0][1].startswith(b"8BPS"))
        self.assertIn("file://./05%20-%20Sony%20titles/card-a.psd", text)
        self.assertIn("<name>card-a.psd</name>", text)
        self.assertNotRegex(text, r"<name>\d+\.psd</name>")
        self.assertIn("<start>-1</start>", text)
        self.assertIn("<in>1410</in>", text)
        self.assertNotIn("Title3D", text)
        self.assertNotIn("<effectid>basic</effectid>", text)
        self.assertIn("BEFORE", text)
        self.assertIn("AFTER", text)
        title = title3d.parse_title(blob("title3d_gen2.bin"))
        layers = psd_layers(sides[0][1])
        styles = [style for style in title.line_styles() if style.text]
        self.assertEqual([layer["text"] for layer in layers], [style.text for style in styles])
        self.assertEqual(layers[0]["text"], "SAMPLE O'TITLE")
        self.assertIn("'", layers[0]["text"])
        import photoshopapi as psapi
        for layer, style in zip(layers, styles):
            self.assertEqual(layer["name"], style.text)
            self.assertEqual(layer["font"], style.font)
            self.assertAlmostEqual(
                layer["size"], float(title3d._font_pixels(style.size, 1080, 100)), delta=0.01)
            self.assertEqual(layer["just"], psapi.enum.Justification.Center)
            self.assertGreaterEqual(len(layer["fill"]), 4)
            self.assertAlmostEqual(layer["fill"][0], 1.0, delta=0.01)
            self.assertAlmostEqual(layer["fill"][1], style.color[0] / 255.0, delta=0.01)
            self.assertAlmostEqual(layer["fill"][2], style.color[1] / 255.0, delta=0.01)
            self.assertAlmostEqual(layer["fill"][3], style.color[2] / 255.0, delta=0.01)
            self.assertAlmostEqual(layer["layer_fill"], 1.0, delta=0.001)

    def test_ampersand_one_layer_per_line(self):
        src = document(generator(blob("title3d_gen10.bin"), center=("0", "0"), shadow=True, blur=True))
        out, sides = title3d.rewrite(src, "psd", "Reel")
        text = out.decode("utf-8")
        self.assertIn("dropshadow", text)
        self.assertNotIn("motionblur", text)
        title = title3d.parse_title(blob("title3d_gen10.bin"))
        layers = psd_layers(sides[0][1])
        lines = [style.text for style in title.line_styles() if style.text]
        self.assertEqual([layer["text"] for layer in layers], lines)
        self.assertEqual([style.size for style in title.line_styles()], [18, 20, 20, 20])
        self.assertIn("LABEL & CO PARTNERS", layers[-1]["text"])
        self.assertEqual(len(layers[-1]["text"]), len("LABEL & CO PARTNERS"))
        for layer, style in zip(layers, title.line_styles()):
            self.assertAlmostEqual(
                layer["size"], float(title3d._font_pixels(style.size, 1080, 100)), delta=0.01)

    def test_a_size_change_inside_a_line_stays_in_the_layer(self):
        grey = (235, 235, 235)
        title = title3d.Title(
            "LEFT RIGHT\nlow",
            (title3d.Face(72, grey, "Helvetica"),
             title3d.Face(12, (10, 20, 30), "Cochin"),
             title3d.Face(18, grey, "Helvetica")),
            ((0, 5), (1, 11), (2, 14)))
        layers = psd_layers(title3d._render_psd(title, title3d.Motion(), 640, 360))
        self.assertEqual([layer["text"] for layer in layers], ["LEFT RIGHT", "low"])
        # The library keeps a trailing mark in the last run, so that run is one longer.
        self.assertEqual(layers[0]["lengths"][0], 5)
        self.assertGreaterEqual(layers[0]["lengths"][1], 5)
        self.assertEqual(layers[0]["sizes"], [72.0, 12.0])
        self.assertEqual(layers[0]["fonts"], ["Helvetica", "Cochin"])
        self.assertAlmostEqual(layers[0]["fills"][1][1], 10 / 255.0, delta=0.01)
        self.assertAlmostEqual(layers[0]["fills"][1][2], 20 / 255.0, delta=0.01)
        self.assertAlmostEqual(layers[0]["fills"][1][3], 30 / 255.0, delta=0.01)
        self.assertEqual(layers[1]["sizes"], [18.0])
        self.assertAlmostEqual(layers[0]["layer_fill"], 1.0, delta=0.001)
        import photoshopapi as psapi
        self.assertEqual(layers[0]["just"], psapi.enum.Justification.Center)
        # One wide box, so the two sizes still center as one line.
        x, _y = layers[0]["pos"]
        box_w, _box_h = layers[0]["box"]
        self.assertAlmostEqual(x + box_w / 2.0, 320, delta=1)

    def test_box_sits_on_the_png_point(self):
        src = document(generator(
            blob("title3d_gen3.bin"), center=("-0.2", "0.25"), shadow=False, blur=False))
        out, sides = title3d.rewrite(src, "psd", "Reel")
        text = out.decode("utf-8")
        self.assertNotIn("<effectid>basic</effectid>", text)
        self.assertNotIn("-0.2", text)
        layers = psd_layers(sides[0][1])
        self.assertEqual(len(layers), 1)
        self.assertEqual(layers[0]["text"], "OFFSET CREDIT LINE")
        x, y = layers[0]["pos"]
        box_w, box_h = layers[0]["box"]
        # Frame center plus horiz -0.2 and vert +0.25. +Y is down.
        self.assertAlmostEqual(x + box_w / 2.0, 960 + (-0.2 * 1920), delta=1)
        # Photoshop puts the baseline one typographic ascent below the box.
        # That is the same baseline the picture draws.
        asc, desc, _ink = title3d._line_metrics(
            layers[0]["font"], layers[0]["size"], layers[0]["text"])
        baseline = (540 + 0.25 * 1080) + (asc - desc) / 2.0
        self.assertAlmostEqual(
            y + title3d._typo_ascent(layers[0]["font"], layers[0]["size"]),
            baseline, delta=1.5)
        self.assertGreater(box_h, 1)

    def test_cochin_text_sits_on_the_picture(self):
        if not title3d.png_available():
            self.skipTest("Pillow is not installed")
        if title3d.find_font("Cochin") is None:
            self.skipTest("Cochin is not installed")
        title = title3d.Title(
            "HIGH\nLOW",
            (title3d.Face(36, (235, 235, 235), "Cochin"),
             title3d.Face(30, (235, 235, 235), "Cochin")))
        _image, lines, _cx, _cy = title3d._draw_upright(
            title, title3d.Motion(), 1920, 1080)
        layers = psd_layers(title3d._render_psd(title, title3d.Motion(), 1920, 1080))
        self.assertEqual([layer["text"] for layer in layers], ["HIGH", "LOW"])
        for layer, line in zip(layers, lines):
            alpha = line.split()[-1]
            bbox = alpha.point(lambda p: 255 if p >= 16 else 0).getbbox()
            self.assertIsNotNone(bbox)
            typo = title3d._typo_ascent(layer["font"], layer["size"])
            # Caps end on the baseline, and the box starts at the ink.
            self.assertAlmostEqual(layer["pos"][1] + typo, bbox[3], delta=3)
            self.assertLess(bbox[1] - layer["pos"][1], 12)

    def test_blank_line_keeps_the_gap(self):
        title = title3d.Title(
            "TOP\n\nBOTTOM",
            (title3d.Face(20, (235, 235, 235), "Cochin"),
             title3d.Face(20, (235, 235, 235), "Cochin"),
             title3d.Face(20, (235, 235, 235), "Cochin")))
        layers = psd_layers(title3d._render_psd(title, title3d.Motion(), 1920, 1080))
        self.assertEqual([layer["text"] for layer in layers], ["TOP", "BOTTOM"])
        self.assertGreater(layers[1]["pos"][1], layers[0]["pos"][1] + title3d._font_pixels(20, 1080))

    def test_resolve_sees_each_line_and_a_transparent_card(self):
        if not title3d.png_available():
            self.skipTest("Pillow is not installed")
        title = title3d.Title(
            "RED\nBLUE",
            (title3d.Face(48, (220, 0, 0), "Helvetica"),
             title3d.Face(48, (0, 0, 220), "Helvetica")))
        data = title3d._render_psd(title, title3d.Motion(), 640, 360)
        turned = title3d._render_psd(
            title, title3d.Motion(rotation=90), 640, 360)
        self.assertIn(b"TextIndexlong\xff\xff\xff\xff", data)
        self.assertNotIn(b"TextIndexlong\x00\x00\x00\x01", data)
        picture = _decode_psd(data)
        self.assertEqual(picture["channels"], 4)
        self.assertEqual(picture["size"], (640, 360))
        self.assertEqual(len(picture["layers"]), 2)
        self.assertEqual(picture["merged"][0][0], 0)
        self.assertEqual(picture["merged"][3][0], 0)
        self.assertEqual(picture["merged"][3][-1], 0)
        card_red, card_blue = _ink_counts(*picture["merged"])
        self.assertGreater(card_red, 20)
        self.assertGreater(card_blue, 20)
        for layer in picture["layers"]:
            self.assertEqual(layer["bounds"], (0, 0, 360, 640))
            self.assertEqual([cid for cid, _length in layer["channels"]], [-1, 0, 1, 2])
            self.assertEqual(layer["planes"][0][0], 0)
        first_red, first_blue = _layer_ink(picture["layers"][0])
        second_red, second_blue = _layer_ink(picture["layers"][1])
        self.assertGreater(first_red, 10)
        self.assertEqual(first_blue, 0)
        self.assertGreater(second_blue, 10)
        self.assertEqual(second_red, 0)
        self.assertEqual(_decode_psd(turned)["merged"], picture["merged"])
        layers = psd_layers(data)
        self.assertEqual([layer["text"] for layer in layers], ["RED", "BLUE"])
        self.assertAlmostEqual(layers[0]["layer_fill"], 1.0, delta=0.001)
        self.assertAlmostEqual(layers[1]["layer_fill"], 1.0, delta=0.001)

    def test_rotation_stays_on_the_clip(self):
        src = document(generator(
            blob("title3d_gen3.bin"), center=("-0.2", "0.25"), shadow=True, blur=False,
            rotation="12.5"))
        out, _sides = title3d.rewrite(src, "psd", "Reel")
        text = out.decode("utf-8")
        self.assertIn("<effectid>basic</effectid>", text)
        self.assertIn("<value>12.5</value>", text)
        self.assertIn("<value>100</value>", text)
        self.assertIn("<horiz>0</horiz>", text)
        self.assertIn("<vert>0</vert>", text)
        self.assertNotIn("-0.2", text)
        self.assertIn("dropshadow", text)


if __name__ == "__main__":
    unittest.main()
