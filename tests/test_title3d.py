"""Title 3D: decode the Boris blob, splice it out, and draw a still."""

import base64
import io
import re
import unittest
from pathlib import Path

from orchestrator import title3d
from orchestrator.xmeml_emit import private_encode

FIX = Path(__file__).resolve().parent / "fixtures"


def blob(name):
    return (FIX / name).read_bytes()


def generator(data, center=None, shadow=True, blur=True):
    filters = []
    if center is not None:
        horiz, vert = center
        filters.append(
            "<filter><effect><name>Basic Motion</name><effectid>basic</effectid>"
            "<parameter><parameterid>scale</parameterid><name>Scale</name>"
            "<valuemin>0</valuemin><valuemax>1000</valuemax><value>100</value></parameter>"
            "<parameter><parameterid>rotation</parameterid><name>Rotation</name>"
            "<value>0</value></parameter>"
            "<parameter><parameterid>center</parameterid><name>Center</name><value>"
            "<horiz>%s</horiz><vert>%s</vert></value></parameter>"
            "</effect></filter>" % (horiz, vert))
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
        # Four faces for two lines: the size used is the most common one.
        self.assertEqual([style.size for style in centered.line_styles()], [36, 36])
        words, size, color, font = centered.editable()
        self.assertEqual((words, size, font), ("CENTERED SAMPLES\nSUBTITLE", 36, "Cochin"))

        main = title3d.parse_title(blob("title3d_gen2.bin"))
        self.assertEqual(main.text, "SAMPLE O'TITLE\nSECOND LINE.")
        self.assertIn("DemocraticaRegular", [face.font for face in main.faces])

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
        for mode in ("resolve", "premiere", "png"):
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


if __name__ == "__main__":
    unittest.main()
