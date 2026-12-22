# What's new in Exhume

## Unreleased

- **Title 3D can come across as ordinary titles.** On the sequence screen, leave Title 3D as Final Cut wrote it, or turn each one into editable text for Resolve, editable text for Premiere, or a transparent PNG. The PNG is a picture of the words, so they are not editable. The default is unchanged, and that export stays byte for byte what it was.
- **Title 3D can be a Photoshop file.** Each title is one transparent PSD with a text layer per line, plus the picture Resolve displays on import. Open the file in Photoshop to change the words. The font has to be installed there for the face to stay.
- **A size change in a title is kept.** When part of a Title 3D is a different point size from the rest, the PNG, the Photoshop file, and the Premiere title keep each size. Resolve's text title has one size, so that export uses the largest.
- **Photoshop titles sit on the same line as their picture.** The editable text was starting high, because Photoshop measures the baseline from a shorter part of the font than the picture uses.

## 2.1.3 — 2026-10-19

- **Sequences that use deleted master clips import into Final Cut Pro 7.** Some sequences named master clips the converted file didn't contain, and Final Cut Pro refused to import them.
- **Projects saved by Final Cut Pro 6 and earlier come out closer to Final Cut Pro 7's own export:** links to master clips, reversed clips one frame shorter as Final Cut Pro 7 makes them, marker colours, and the order of a sequence and a bin with the same name.
- Clips whose media file has no location are written as missing media, as Final Cut Pro writes them, and Motion project clips keep their codec name.

## 2.1.2 — 2026-10-17

- **Leaner app, same results.** The old project reader and XML writer, unused since 2.0.0, are removed. Conversions are identical to 2.1.1's, byte for byte, on every test project.

## 2.1.1 — 2026-10-13

- **Every sequence is listed.** A sequence nested inside an earlier sequence used to be left out of the list (one test project showed 46 of its 55 sequences). It now appears and converts like any other.

## 2.1.0 — 2026-10-13

- **Exhume is a desktop app** for macOS (Apple Silicon and Intel), Windows and Linux. No Python or Terminal needed: download it from the releases page, open it, drag in a project.
  - macOS and Windows: Exhume opens in its own window.
  - Linux: Exhume opens in your browser, with a small window to quit from.
- Quitting stops any conversion that is still running and deletes Exhume's temporary files.
- Converted files are saved rather than opened in the page.
- Running from source now needs Python 3.9 or newer (it was 3.8).
- The apps aren't code-signed yet: the README shows how to open them the first time.

## 2.0.0 — 2026-10-08

- **Renamed from Final Crack Pro to Exhume.** Old links redirect.
- **XML written the way Final Cut Pro 7 writes it.** The converter was rebuilt from a written description of Final Cut's own XML exporter; on the projects used to check it, its output is identical to Final Cut's export.
- A new project reader for Intel and PowerPC-era files alike: about three times faster, using a third less memory.
- Each project is read once, and every selected sequence is converted from that one reading.
- A hosted edition lives at [exhume.app](https://exhume.app).

## 1.5.0 — 2026-07-20

- Opens projects saved on PowerPC Macs around 2005 (Final Cut Pro 5 era).
- The version number is shown when Exhume starts.

## 1.4.0 — 2026-07-18

- Fixed audio clips being cut short in some projects (Intel-era projects, and projects with effects on their audio).

## 1.2.0 — 2026-07-17

- Opens projects saved on PowerPC Macs around 2007.
- Motion keyframes (position, scale and rotation changing over time) come across exactly.
