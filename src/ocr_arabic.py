"""OCR for scanned Arabic pages (photos / scanner PDFs such as CamScanner).

Uses Tesseract (through tesserocr) with the Arabic "best" model. Each scanned
page becomes text lines in the same form the rest of the tool uses for real
PDF text (position, size, bold, right-to-left), plus the picture areas of the
page (illustrations, logos, a cover photo) that should stay pictures.

By Beedo El-Omda.
"""
import math
import os
import re
import sys

DPI = 300
FONT = "Simplified Arabic"          # Windows font closest to typical Arabic book type
PROGRESS = None                     # optional callback(message) for long OCR runs
_API = {}


def tessdata_dir():
    here = os.path.dirname(os.path.abspath(__file__))
    for d in (os.environ.get("ARPDF_TESSDATA"), os.path.join(here, "tessdata"),
              os.path.join(os.path.dirname(sys.executable), "tessdata"),
              os.environ.get("TESSDATA_PREFIX")):
        if d and os.path.isfile(os.path.join(d, "ara.traineddata")):
            return d
    return None


def available():
    try:
        import tesserocr  # noqa: F401
    except Exception:
        return False
    return tessdata_dir() is not None


def _api():
    import tesserocr
    if "api" not in _API:
        path = tessdata_dir()
        langs = "ara+eng" if os.path.isfile(os.path.join(path, "eng.traineddata")) else "ara"
        _API["api"] = tesserocr.PyTessBaseAPI(path=path, lang=langs, psm=tesserocr.PSM.AUTO)
        _API["api"].SetVariable("preserve_interword_spaces", "1")
    return _API["api"]


def is_scanned(page):
    """A page that is (almost) only a picture of text: no real text on it and
    pictures covering most of it."""
    try:
        txt = page.get_text("text")
    except Exception:
        txt = ""
    if len(re.sub(r"\s", "", txt)) > 20:
        return False
    area = page.rect.get_area() or 1
    cover = 0.0
    try:
        import pymupdf
        for im in page.get_image_info():
            cover += (pymupdf.Rect(im["bbox"]) & page.rect).get_area() / area
    except Exception:
        return False
    return cover >= 0.5


def _page_arrays(page):
    """(grey, normalised grey, colour saturation) at DPI, as numpy arrays."""
    import numpy as np
    import cv2
    import pymupdf
    pix = page.get_pixmap(dpi=DPI, colorspace=pymupdf.csRGB, alpha=False)
    rgb = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, 3)
    grey = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    # even out uneven lighting / paper colour: divide by a blurred background
    bg = cv2.medianBlur(cv2.dilate(grey, np.ones((15, 15), np.uint8)), 31)
    norm = cv2.divide(grey, bg, scale=255)
    sat = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)[:, :, 1]
    return grey, norm, sat


_BIDI = re.compile("[‎‏‪-‮⁦-⁩]")
_ARABIC = re.compile("[؀-ۿ]")


def _clean(text):
    t = _BIDI.sub("", text).replace("\n", " ").strip()
    t = re.sub(r"\s+", " ", t)
    # list bullets read as an Arabic zero, a degree sign or a small "e"/"o"
    t = re.sub(r"^[٠°•·eo○●■▪◦]\s+", "• ", t)
    return t


def ocr_page(page):
    """Returns (lines, pictures).

    lines: dicts like docx_flow.make_line produces (runs, text, rtl, x0, x1, y,
    top, bottom, size) in PDF points; pictures: [(x0, y0, x1, y1)] in points.
    """
    import numpy as np
    import cv2
    import tesserocr
    from PIL import Image

    grey, norm, sat = _page_arrays(page)
    # real print is dark; text showing through from the back of the sheet is
    # light grey -- a fixed ceiling on the threshold keeps it out
    t, _ = cv2.threshold(norm, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    binar = np.where(norm < min(t, 155), 0, 255).astype(np.uint8)
    api = _api()
    api.SetImage(Image.fromarray(binar))
    tsv = api.GetTSVText(0)
    if tsv.count("\n5\t") < 3 and (binar < 128).mean() > 0.0005:
        # very little found (e.g. one big title on an empty page): look for
        # scattered text instead of a page layout
        import tesserocr
        api.SetPageSegMode(tesserocr.PSM.SPARSE_TEXT)
        api.SetImage(Image.fromarray(binar))
        tsv = api.GetTSVText(0)
        api.SetPageSegMode(tesserocr.PSM.AUTO)
    k = 72.0 / DPI
    groups = {}
    for row in tsv.splitlines():
        f = row.split("\t")
        if len(f) < 12 or f[0] != "5":
            continue
        try:
            key = (int(f[2]), int(f[3]), int(f[4]))
            x, y, w, h = (int(v) for v in f[6:10])
            conf = float(f[10])
        except ValueError:
            continue
        word = f[11]
        if not word.strip():
            continue
        groups.setdefault(key, []).append((word, x, y, w, h, conf))
    raw, junk = [], []
    for key in sorted(groups):
        ws = _good_words(groups[key])
        if not ws:
            continue
        conf = sum(c for *_, c in ws) / len(ws)
        t = _clean(" ".join(w for w, *_ in ws))
        x0 = min(x for _, x, *_ in ws)
        x1 = max(x + w for _, x, _, w, _, _ in ws)
        y0 = min(y for _, _, y, *_ in ws)
        y1 = max(y + h for _, _, y, _, h, _ in ws)
        if not t or _is_junk(t, conf, ws):
            # not readable text: part of a diagram/photo, or noise
            junk.append((x0, y0, x1, y1))
            continue
        x0 = min(x for _, x, *_ in ws)
        x1 = max(x + w for _, x, _, w, _, _ in ws)
        y0 = min(y for _, _, y, *_ in ws)
        y1 = max(y + h for _, _, y, _, h, _ in ws)
        # baseline: bottom of most words (descenders reach lower)
        bottoms = sorted(y + h for _, _, y, _, h, _ in ws)
        base = bottoms[len(bottoms) // 2]
        ink = float((binar[y0:y1, x0:x1] < 128).mean()) if y1 > y0 and x1 > x0 else 0.0
        raw.append({"t": t, "box": (x0, y0, x1, y1), "base": base, "ink": ink, "conf": conf})
    raw += _second_pass(api, binar, [r["box"] for r in raw])
    tables = _find_tables(norm)
    # a frame around another table is not a table itself
    tables = [t for t in tables if not any(o is not t and t.bx0 <= o.bx0 + 5 and o.bx1 <= t.bx1 + 5 and
                                           t.by0 <= o.by0 + 5 and o.by1 <= t.by1 + 5 for o in tables)]
    checked = []
    for t in tables:
        cells = _read_cells(api, binar, t)
        ncell = sum(len(r) for r in t.pix_rows)
        filled = len({(c["cellid"]) for c in cells})
        if ncell and filled >= 0.5 * ncell:      # mostly text in the cells: a real table
            t.read = cells
            checked.append(t)
    tables = checked
    if tables:
        # text inside a table is read cell by cell (a page-wide read runs across cells)
        inside = lambda b, t: (t.bx0 <= (b[0] + b[2]) / 2 <= t.bx1 and t.by0 <= (b[1] + b[3]) / 2 <= t.by1)
        raw = [r for r in raw if not any(inside(r["box"], t) for t in tables)]
        junk = [j for j in junk if not any(inside(j, t) for t in tables)]
        for t in tables:
            raw += t.read
    raw = _join_same_row(raw)
    # sizes: line box height -> point size (Arabic line boxes are ~1.45 em
    # tall), checked against the line's width per letter: a box made taller by
    # marks or a stain must not give a size that would no longer fit the line
    lines = []
    inks = sorted(r["ink"] for r in raw if len(r["t"]) > 15) or [0.1]
    ink_med = inks[len(inks) // 2]
    per = []
    for r in raw:
        x0, y0, x1, y1 = r["box"]
        r["hsize"] = (y1 - y0) * k / 1.45
        if len(r["t"]) > 25:
            per.append((r["hsize"], (x1 - x0) * k / len(r["t"])))
    em = None          # point size per (pt of width per character), from body lines
    if len(per) >= 3:
        ratios = sorted(h / w for h, w in per if w > 0)
        em = ratios[len(ratios) // 2]
    for r in raw:
        x0, y0, x1, y1 = r["box"]
        size = r["hsize"]
        if em and len(r["t"]) > 8:
            size = min(size, em * (x1 - x0) * k / len(r["t"]) * 1.08)
        size = max(8.0, min(40.0, round(size * 2) / 2))
        bold = r["ink"] > ink_med * 1.22 if len(r["t"]) > 3 else r["ink"] > ink_med * 1.35
        rtl = bool(_ARABIC.search(r["t"]))
        style = (FONT, size, bold, False, 0)
        lines.append({"runs": [[r["t"], style]], "text": r["t"], "rtl": rtl, "bad": False,
                      "x0": x0 * k, "x1": x1 * k, "y": r["base"] * k,
                      "top": y0 * k, "bottom": y1 * k, "size": size, "ocr": True,
                      "hsize": r["hsize"], "bold": bold})
    _even_sizes(lines)
    rules = _rules(binar, k)
    for t in tables:
        t.to_points(k)
    rules = [r for r in rules if not any(t.bbox[0] - 3 <= r[0] and r[2] <= t.bbox[2] + 3 and
                                         t.bbox[1] - 3 <= r[1] and r[3] <= t.bbox[3] + 3 for t in tables)]
    pictures = _picture_areas(norm, sat, [r["box"] for r in raw] +
                              [(int(t.bx0), int(t.by0), int(t.bx1), int(t.by1)) for t in tables], k)
    pictures = _merge_junk(pictures, junk, k)
    pictures = _merge_boxes(pictures, 25)
    # short labels around a picture (captions of a diagram) belong to it
    changed = True
    while changed and pictures:
        changed = False
        keep = []
        for l in lines:
            near = None
            if len(l["text"].split()) <= 4:
                for i, p in enumerate(pictures):
                    if (l["x0"] < p[2] + 30 and l["x1"] > p[0] - 30 and
                            l["top"] < p[3] + 30 and l["bottom"] > p[1] - 30):
                        near = i
                        break
            if near is None:
                keep.append(l)
            else:
                p = pictures[near]
                pictures[near] = (min(p[0], l["x0"] - 2), min(p[1], l["top"] - 2),
                                  max(p[2], l["x1"] + 2), max(p[3], l["bottom"] + 2))
                changed = True
        lines = keep
        pictures = _merge_boxes(pictures, 25)
    # text that sits inside a picture stays part of the picture
    lines = [l for l in lines if not any(p[0] <= (l["x0"] + l["x1"]) / 2 <= p[2] and
                                         p[1] <= (l["top"] + l["bottom"]) / 2 <= p[3] for p in pictures)]
    lines.sort(key=lambda l: (l["y"], -l["x1"]))
    rules = [r for r in rules if not any(p[0] - 2 <= r[0] and r[2] <= p[2] + 2 and p[1] - 2 <= r[1] and r[3] <= p[3] + 2
                                         for p in pictures)]
    return lines, pictures + [("rule",) + r for r in rules] + [("table", t) for t in tables]


_LATIN = re.compile(r"[A-Za-z]")
_NOISE = re.compile(r"^[|©¢¥~_{}\[\]<>=*+™\\^`¦§¤®°]+$")


def _good_words(ws):
    """Drop OCR scraps: unreadable words, stray symbols, and short Latin
    fragments inside an Arabic line (stains or show-through read as letters)."""
    arabic_line = sum(1 for w in ws if _ARABIC.search(w[0])) >= 0.5 * len(ws)
    out = []
    for w in ws:
        t, conf = w[0], w[5]
        if conf < 25 or _NOISE.match(t):
            continue
        if arabic_line and _LATIN.search(t) and not _ARABIC.search(t) and len(t) <= 5 and conf < 75:
            continue
        out.append(w)
    return out


def _is_junk(t, conf, ws):
    words = t.split()
    ar = sum(1 for w in words if _ARABIC.search(w))
    la = sum(1 for w in words if _LATIN.search(w) and not _ARABIC.search(w))
    odd = sum(1 for w in words if not _ARABIC.search(w) and not _LATIN.search(w) and not re.search(r"[0-9٠-٩]", w)
              and w not in ("•", "-", "–", ":", "(", ")", '"'))
    if conf < 40:
        return True
    if re.search(r"(\w)\1{3,}", t):
        return True          # "سسسسس": a rule or shadow read as letters
    short = sum(1 for w in words if len(re.sub(r"\W", "", w)) <= 2)
    if len(words) >= 2 and short >= 0.6 * len(words) and conf < 85:
        return True
    if ar and la >= 2 and la + odd > 0.25 * len(words) and conf < 80:
        return True          # Latin scraps inside Arabic: a picture read as text
    if odd > 0.4 * len(words) and conf < 75:
        return True
    if len(re.sub(r"\W", "", t)) <= 2 and conf < 85:
        return True          # a scrap: page edge, show-through, a mark
    return False


def _merge_junk(pictures, junk, k):
    """Unreadable lines that cluster together (labels inside a diagram, a
    photo) become a picture area; a lone one is noise and is dropped."""
    boxes = [(x0 * k, y0 * k, x1 * k, y1 * k) for x0, y0, x1, y1 in junk]
    pics = [list(p) for p in pictures]
    for b in boxes:
        for p in pics:
            if b[0] < p[2] + 20 and b[2] > p[0] - 20 and b[1] < p[3] + 20 and b[3] > p[1] - 20:
                p[0], p[1], p[2], p[3] = min(p[0], b[0]), min(p[1], b[1]), max(p[2], b[2]), max(p[3], b[3])
                break
        else:
            pics.append([b[0], b[1], b[2], b[3], "junk"])
    # junk-only groups: keep when two or more lines sit together
    out, used = [], set()
    for i, p in enumerate(pics):
        if len(p) == 4:
            out.append(tuple(p))
            continue
        if i in used:
            continue
        grp = [p]
        for j in range(i + 1, len(pics)):
            q = pics[j]
            if len(q) == 5 and j not in used and q[1] < grp[-1][3] + 25 and q[3] > grp[0][1] - 25:
                grp.append(q)
                used.add(j)
        if len(grp) >= 2:
            out.append((min(g[0] for g in grp), min(g[1] for g in grp), max(g[2] for g in grp), max(g[3] for g in grp)))
    return out


class _Row:
    def __init__(self, cells):
        self.cells = cells


class OcrTable:
    """A ruled table found in a scan, shaped like PyMuPDF's Table for the
    Word builder: bbox, rows[].cells (left to right), col_count."""

    def __init__(self, xs, ys, vsegs):
        self.xs, self.ys, self.vsegs = xs, ys, vsegs
        self.bx0, self.bx1, self.by0, self.by1 = xs[0], xs[-1], ys[0], ys[-1]
        self.pix_rows = []
        for r in range(len(ys) - 1):
            mid = (ys[r] + ys[r + 1]) / 2
            # a column edge counts in this row only where its printed line crosses it
            edges = [x for x in xs if x in (xs[0], xs[-1]) or
                     any(abs(vx - x) < 8 and vy0 <= mid <= vy1 for vx, vy0, vy1 in vsegs)]
            self.pix_rows.append([(edges[i], ys[r], edges[i + 1], ys[r + 1]) for i in range(len(edges) - 1)])
        self.col_count = max(len(r) for r in self.pix_rows)

    def to_points(self, k):
        self.bbox = (self.bx0 * k, self.by0 * k, self.bx1 * k, self.by1 * k)
        self.rows = [_Row([tuple(v * k for v in c) for c in r]) for r in self.pix_rows]
        self.row_count = len(self.rows)
        self.cells = [c for r in self.rows for c in r.cells]


def _cluster(vals, tol):
    vals = sorted(vals)
    out = []
    for v in vals:
        if out and v - out[-1][-1] <= tol:
            out[-1].append(v)
        else:
            out.append([v])
    return [sum(c) / len(c) for c in out]


def _find_tables(norm):
    """Ruled tables: at least 3 horizontal and 2 vertical printed lines that
    meet. Uses a lighter threshold than the text, as table rules are often
    printed in grey."""
    import numpy as np
    import cv2
    ink = (norm < 215).astype(np.uint8)
    H, W = ink.shape
    # short straight pieces first, then join them (photographed pages are a
    # little skewed and the grey rules have gaps)
    hm = cv2.morphologyEx(ink, cv2.MORPH_OPEN, np.ones((1, max(40, W // 30)), np.uint8))
    hm = cv2.morphologyEx(hm, cv2.MORPH_CLOSE, np.ones((5, 81), np.uint8))
    vm = cv2.morphologyEx(ink, cv2.MORPH_OPEN, np.ones((max(30, H // 70), 1), np.uint8))
    vm = cv2.morphologyEx(vm, cv2.MORPH_CLOSE, np.ones((81, 5), np.uint8))
    grid = cv2.dilate(hm | vm, np.ones((7, 7), np.uint8))
    n, lab, st, _ = cv2.connectedComponentsWithStats(grid, connectivity=8)
    tables = []
    for i in range(1, n):
        x, y, w, h, _ = (int(v) for v in st[i])
        if w < 0.25 * W or h < 0.04 * H or w > 0.98 * W:
            continue
        sub_h = hm[y:y + h, x:x + w]
        sub_v = vm[y:y + h, x:x + w]
        nh, _, sh, _ = cv2.connectedComponentsWithStats(sub_h, connectivity=8)
        nv, _, sv, _ = cv2.connectedComponentsWithStats(sub_v, connectivity=8)
        hl = [(int(s[1] + s[3] / 2) + y) for s in sh[1:] if s[2] > 0.5 * w]
        vl = [(int(s[0] + s[2] / 2) + x, int(s[1]) + y, int(s[1] + s[3]) + y) for s in sv[1:] if s[3] > 0.08 * h]
        ys = _cluster(hl, 10)
        xs = _cluster([v[0] for v in vl], 10)
        if len(ys) < 3 or len(xs) < 2:
            continue
        # outer frame: use the drawn extent when side borders are missing
        if xs[0] - x > 30:
            xs = [float(x)] + xs
        if x + w - xs[-1] > 30:
            xs = xs + [float(x + w)]
        t = OcrTable(xs, ys, vl)
        if t.col_count >= 2 and len(t.pix_rows) >= 2:
            tables.append(t)
    return tables


def _read_cells(api, binar, t):
    """OCR each table cell on its own; returns raw lines (page pixels)."""
    import cv2
    import tesserocr
    from PIL import Image
    out = []
    H, W = binar.shape
    for ri, row in enumerate(t.pix_rows):
        for ci, (x0, y0, x1, y1) in enumerate(row):
            x0, y0, x1, y1 = int(x0) + 6, int(y0) + 6, int(x1) - 6, int(y1) - 6
            if x1 - x0 < 15 or y1 - y0 < 12:
                continue
            crop = binar[max(0, y0):min(H, y1), max(0, x0):min(W, x1)]
            if (crop < 128).mean() < 0.004:
                continue
            crop = cv2.copyMakeBorder(crop, 15, 15, 15, 15, cv2.BORDER_CONSTANT, value=255)
            api.SetPageSegMode(tesserocr.PSM.SINGLE_BLOCK)
            api.SetImage(Image.fromarray(crop))
            tsv = api.GetTSVText(0)
            api.SetPageSegMode(tesserocr.PSM.AUTO)
            groups = {}
            for line in tsv.splitlines():
                f = line.split("\t")
                if len(f) >= 12 and f[0] == "5" and f[11].strip():
                    try:
                        bx, by, bw, bh = (int(v) for v in f[6:10])
                        groups.setdefault((f[2], f[3], f[4]), []).append(
                            (f[11], bx - 15 + x0, by - 15 + y0, bw, bh, float(f[10])))
                    except ValueError:
                        pass
            for key in sorted(groups):
                ws = _good_words(groups[key])
                if not ws:
                    continue
                conf = sum(w[5] for w in ws) / len(ws)
                txt = _clean(" ".join(w[0] for w in ws))
                if not txt or conf < 45 or _is_junk(txt, conf, ws) or not re.search(r"\w{3,}|\d", txt):
                    continue
                bx0 = min(w[1] for w in ws)
                bx1 = max(w[1] + w[3] for w in ws)
                by0 = min(w[2] for w in ws)
                by1 = max(w[2] + w[4] for w in ws)
                bottoms = sorted(w[2] + w[4] for w in ws)
                out.append({"t": txt, "box": (bx0, by0, bx1, by1), "base": bottoms[len(bottoms) // 2],
                            "ink": float((binar[by0:by1, bx0:bx1] < 128).mean()), "conf": conf,
                            "cell": True, "cellid": (ri, ci)})
    return out


def _join_same_row(raw):
    """Pieces of one printed line found separately are put back together
    (right-hand piece first for Arabic)."""
    raw = sorted(raw, key=lambda r: (r["base"], -r["box"][2]))
    out = []
    for r in raw:
        h = r["box"][3] - r["box"][1]
        for o in ([] if r.get("cell") else out):
            oh = o["box"][3] - o["box"][1]
            if o.get("cell") or abs(o["base"] - r["base"]) > 0.35 * max(h, oh):
                continue
            gap = max(o["box"][0] - r["box"][2], r["box"][0] - o["box"][2])
            if gap > 2.5 * max(h, oh):
                continue
            right, left = (o, r) if o["box"][2] >= r["box"][2] else (r, o)
            arabic = _ARABIC.search(right["t"] + left["t"])
            o["t"] = (right["t"] + " " + left["t"]) if arabic else (left["t"] + " " + right["t"])
            o["box"] = (min(o["box"][0], r["box"][0]), min(o["box"][1], r["box"][1]),
                        max(o["box"][2], r["box"][2]), max(o["box"][3], r["box"][3]))
            o["ink"] = max(o["ink"], r["ink"])
            break
        else:
            out.append(dict(r))
    return out


def _second_pass(api, binar, boxes):
    """Text Tesseract's page layout skipped (often a big bold heading taken for
    a picture): read each leftover patch of ink as a line of its own."""
    import numpy as np
    import cv2
    import tesserocr
    from PIL import Image
    ink = (binar < 128).astype(np.uint8)
    for x0, y0, x1, y1 in boxes:
        ink[max(0, y0 - 6):y1 + 6, max(0, x0 - 6):x1 + 6] = 0
    ink = cv2.morphologyEx(ink, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    blob = cv2.dilate(ink, np.ones((15, 91), np.uint8))
    n, _, st, _ = cv2.connectedComponentsWithStats(blob, connectivity=8)
    H, W = ink.shape
    out = []
    for i in range(1, n):
        x, y, w, h, _ = (int(v) for v in st[i])
        if h < 30 or h > 400 or w < 80 or w > 0.95 * W:
            continue
        dens = ink[y:y + h, x:x + w].mean()
        if dens < 0.06:
            continue
        cx0, cy0 = max(0, x - 8), max(0, y - 8)
        crop = binar[cy0:min(H, y + h + 8), cx0:min(W, x + w + 8)]
        # big type (headings) reads far better shrunk to normal text height
        sc = min(1.0, 55.0 / max(1, h - 8))
        if sc < 1.0:
            crop = cv2.resize(crop, None, fx=sc, fy=sc, interpolation=cv2.INTER_AREA)
        crop = cv2.copyMakeBorder(crop, 20, 20, 20, 20, cv2.BORDER_CONSTANT, value=255)
        api.SetPageSegMode(tesserocr.PSM.SINGLE_LINE if h < 140 or sc < 1.0 else tesserocr.PSM.SINGLE_BLOCK)
        api.SetImage(Image.fromarray(crop))
        tsv = api.GetTSVText(0)
        api.SetPageSegMode(tesserocr.PSM.AUTO)
        ws = []
        for row in tsv.splitlines():
            f = row.split("\t")
            if len(f) >= 12 and f[0] == "5" and f[11].strip():
                try:
                    bx, by, bw, bh = (int(v) for v in f[6:10])
                    ws.append((f[11], int((bx - 20) / sc) + cx0, int((by - 20) / sc) + cy0,
                               int(bw / sc), int(bh / sc), float(f[10])))
                except ValueError:
                    pass
        ws = _good_words(ws)
        if not ws:
            continue
        conf = sum(w[5] for w in ws) / len(ws)
        t = _clean(" ".join(w[0] for w in ws))
        if conf < 60 or not _ARABIC.search(t) or _is_junk(t, conf, ws):
            continue
        bx0 = min(w[1] for w in ws)
        bx1 = max(w[1] + w[3] for w in ws)
        by0 = min(w[2] for w in ws)
        by1 = max(w[2] + w[4] for w in ws)
        bottoms = sorted(w[2] + w[4] for w in ws)
        out.append({"t": t, "box": (bx0, by0, bx1, by1), "base": bottoms[len(bottoms) // 2],
                    "ink": float((binar[by0:by1, bx0:bx1] < 128).mean()), "conf": conf})
    return out


def _rules(binar, k):
    """Straight printed lines (under headings, frames, table borders):
    [(x0, y0, x1, y1)] in points, each a thin horizontal or vertical bar."""
    import numpy as np
    import cv2
    ink = (binar < 128).astype(np.uint8)
    h, w = ink.shape
    out = []
    for kern, horiz in (((max(40, w // 8), 1), True), ((1, max(40, h // 20)), False)):
        m = cv2.morphologyEx(ink, cv2.MORPH_OPEN, np.ones((kern[1], kern[0]), np.uint8))
        n, _, st, _ = cv2.connectedComponentsWithStats(m, connectivity=8)
        for i in range(1, n):
            x, y, bw, bh, area = (int(v) for v in st[i])
            thick = area / max(1, bw if horiz else bh)
            if thick > 0.02 * DPI:           # thicker than ~1.5 pt: a block, not a rule
                continue
            if horiz and (bh > 3 * max(2, thick) + 6):
                continue                     # slanted / curved (page edge)
            if not horiz and (bw > 3 * max(2, thick) + 6):
                continue
            t = max(1.0, thick) * k
            if horiz:
                yc = (y + bh / 2) * k
                out.append((x * k, yc - t / 2, (x + bw) * k, yc + t / 2))
            else:
                xc = (x + bw / 2) * k
                out.append((xc - t / 2, y * k, xc + t / 2, (y + bh) * k))
    return out


def _merge_boxes(boxes, gap):
    boxes = [list(b[:4]) for b in boxes]
    merged = True
    while merged:
        merged = False
        for i in range(len(boxes)):
            for j in range(i + 1, len(boxes)):
                a, b = boxes[i], boxes[j]
                if a[0] < b[2] + gap and a[2] > b[0] - gap and a[1] < b[3] + gap and a[3] > b[1] - gap:
                    boxes[i] = [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]
                    del boxes[j]
                    merged = True
                    break
            if merged:
                break
    return [tuple(b) for b in boxes]


def _even_sizes(lines):
    """Snap sizes that are close to the page's common body size onto it, so a
    paragraph doesn't jump between 13.5 and 14.5 pt."""
    from collections import Counter
    c = Counter(l["size"] for l in lines if len(l["text"]) > 25)
    if not c:
        return
    body = c.most_common(1)[0][0]
    for l in lines:
        if abs(l["size"] - body) <= 1.5 and not l["runs"][0][1][2]:
            l["size"] = body
            st = l["runs"][0][1]
            l["runs"][0][1] = (st[0], body, st[2], st[3], st[4])


def _picture_areas(norm, sat, text_boxes, k):
    """Areas of the page that are pictures rather than text: dark or coloured
    ink that no text line explains, grouped into blocks."""
    import numpy as np
    import cv2
    h, w = norm.shape
    ink = ((norm < 150) | (sat > 70)).astype(np.uint8)
    for x0, y0, x1, y1 in text_boxes:
        pad = max(4, (y1 - y0) // 4)
        ink[max(0, y0 - pad):y1 + pad, max(0, x0 - pad):x1 + pad] = 0
    # thin rules (header/footer lines, table borders) are not pictures
    ink = cv2.morphologyEx(ink, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
    ink = cv2.morphologyEx(ink, cv2.MORPH_CLOSE, np.ones((41, 41), np.uint8))
    n, _, stats, _ = cv2.connectedComponentsWithStats(ink, connectivity=8)
    out = []
    for i in range(1, n):
        x, y, bw, bh, area = (int(v) for v in stats[i])
        if bw * bh < 0.012 * w * h or bw < 0.06 * w or bh < 0.04 * h:
            continue
        if area < 0.15 * bw * bh:      # sparse speckle (bleed-through, dust)
            continue
        out.append((x * k, y * k, (x + bw) * k, (y + bh) * k))
    # a picture covering most of the page: the whole page is the picture (a cover)
    if any((p[2] - p[0]) * (p[3] - p[1]) > 0.55 * w * h * k * k for p in out):
        return [(0.0, 0.0, w * k, h * k)]
    return out


def clean_background(page, lines, pictures, dpi=150):
    """PNG of the page with the recognised text painted out (for slides: the
    text is put back as editable text boxes on top)."""
    import numpy as np
    import cv2
    import pymupdf
    pix = page.get_pixmap(dpi=dpi, colorspace=pymupdf.csRGB, alpha=False)
    img = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, 3).copy()
    s = dpi / 72.0
    mask = np.zeros(img.shape[:2], np.uint8)
    for l in lines:
        pad = 0.15 * l["size"]
        mask[int(max(0, (l["top"] - pad) * s)):int((l["bottom"] + pad) * s),
             int(max(0, (l["x0"] - pad) * s)):int((l["x1"] + pad) * s)] = 255
    if mask.any():
        img = cv2.inpaint(img, mask, 5, cv2.INPAINT_TELEA)
    ok, buf = cv2.imencode(".png", cv2.cvtColor(img, cv2.COLOR_RGB2BGR))
    return buf.tobytes() if ok else None


# ------------------------------------------------ sizes that fit the line ---
_FONT_CACHE = {}


def word_font():
    """(Word font name, regular file, bold file) used to size OCR text so each
    line takes the same width as in the scan."""
    if "f" in _FONT_CACHE:
        return _FONT_CACHE["f"]
    res = None
    env = os.environ.get("ARPDF_MEASURE_FONT")
    if env and os.path.isfile(env):
        res = (FONT, env, os.environ.get("ARPDF_MEASURE_FONT_BOLD") or env)
    else:
        fonts = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
        for name, reg, bold in (("Simplified Arabic", "simpo.ttf", "simpbdo.ttf"),
                                ("Arial", "arial.ttf", "arialbd.ttf")):
            r, b = os.path.join(fonts, reg), os.path.join(fonts, bold)
            if os.path.isfile(r):
                res = (name, r, b if os.path.isfile(b) else r)
                break
    _FONT_CACHE["f"] = res
    return res


def _hb_font(path):
    if path not in _FONT_CACHE:
        import uharfbuzz as hb
        with open(path, "rb") as fh:
            face = hb.Face(fh.read())
        font = hb.Font(face)
        _FONT_CACHE[path] = (font, face.upem)
    return _FONT_CACHE[path]


def text_em(text, path):
    """Width of text in em (at 1 pt) in the given font, shaped (joined Arabic)."""
    import uharfbuzz as hb
    font, upem = _hb_font(path)
    buf = hb.Buffer()
    buf.add_str(text)
    buf.guess_segment_properties()
    hb.shape(font, buf, {})
    return sum(p.x_advance for p in buf.glyph_positions) / float(upem)


def fit_sizes(pages):
    """Set each OCR line's font size so that, in the Word font, it is as wide
    as the printed line (lines keep their breaks, so too wide would wrap and
    push text onto an extra page). Body lines share one size; only lines that
    are printed taller (headings) may be bigger."""
    from collections import Counter
    wf = word_font()
    for ls in pages:
        for l in ls:
            fit = None
            if wf and len(l["text"]) >= 6:
                try:
                    em = text_em(l["text"], wf[2] if l.get("bold") else wf[1])
                except Exception:
                    em = 0
                if em > 0:
                    fit = (l["x1"] - l["x0"]) / em * 0.93
            l["fit"] = fit if fit else l["hsize"]
    longs = [l for ls in pages for l in ls if len(l["text"]) > 40]
    hb = sorted(l["hsize"] for l in longs)[len(longs) // 2] if longs else None
    c = Counter(math.floor(l["fit"] * 2) / 2 for l in longs)
    body = c.most_common(1)[0][0] if c else None
    for ls in pages:
        for l in ls:
            size = l["fit"]
            if body and hb and l["hsize"] <= 1.25 * hb:
                size = min(size, body)            # ordinary text: never above the body size
            else:
                size = min(size, 1.9 * l["hsize"])
            size = max(0.8 * l["hsize"], size) if not body else max(min(0.8 * body, size), size)
            l["size"] = max(7.0, min(40.0, math.floor(size * 2) / 2))
            fam = wf[0] if wf else FONT
            for r in l["runs"]:
                st = r[1]
                r[1] = (fam, l["size"], st[2], st[3], st[4])
