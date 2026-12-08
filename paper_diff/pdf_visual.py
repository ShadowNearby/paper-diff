"""PDF geometry parsing, layout/page-budget auditing, 300-DPI smart crops, and side-by-side rendering."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET

from .config import BASE_ENV

try:
    from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageOps

    HAS_PIL = True
except ImportError:
    HAS_PIL = False

SP_TO_BP = (1.0 / 65536.0) * (72.0 / 72.27)

REF_HEADING_RE = re.compile(
    r"^(?:\d+(?:\.\d+)*\s+)?(?:references|bibliography|works\s+cited|参考文献)\.?$",
    re.IGNORECASE,
)

SECTION_HEADING_RE = re.compile(
    r"^(?:"
    r"(?:[1-9]\d?(?:\.\d+)*|[A-Z](?:\.\d+)+)\s+(?:[A-Z][A-Za-z]|[\u4e00-\u9fff])[A-Za-z0-9\u4e00-\u9fff\s\-:/()&']{1,52}$"
    r"|(?:Abstract|Introduction|Conclusion|Conclusions|Acknowledgments?|References|Bibliography|Works\s+Cited|摘要|参考文献|Appendix(?:\s+[A-Z0-9].{0,40})?)$"
    r"|(?:Finding|Theorem|Proposition|Lemma|Corollary|Definition|Observation)\s+\d+(?:[:.].{0,45})?$"
    r")",
)


@dataclass
class TextLine:
    x0: float
    y0: float
    x1: float
    y1: float
    text: str

    @property
    def width(self) -> float:
        return self.x1 - self.x0

    @property
    def center_x(self) -> float:
        return 0.5 * (self.x0 + self.x1)


@dataclass
class PageBBox:
    page: int
    width: float
    height: float
    lines: list[TextLine]


@dataclass
class LayoutMetrics:
    total_pages: int
    body_end_page: int
    body_end_col: str
    body_end_y_pt: float
    ref_start_page: int | None
    lines_before_ref_on_ref_page: int
    total_body_lines: int


@dataclass
class DiffMark:
    kind: str  # ADD_S, ADD_E, DEL_S, DEL_E
    pair_id: int
    page: int
    x_sp: int
    y_sp: int
    pdfpageh_sp: int = 0
    paperh_sp: int = 0
    engine_tag: str = "pdf"


@dataclass
class CropItem:
    index: int
    page: int
    column: str  # left | right | full
    section_hint: str
    png_path: str
    bbox_pt: tuple[float, float, float, float]


def pdf_page_count(pdf_path: Path) -> int:
    info = subprocess.check_output(["pdfinfo", str(pdf_path)], text=True, env=BASE_ENV)
    m = re.search(r"^Pages:\s+(\d+)", info, re.MULTILINE)
    return int(m.group(1)) if m else 0


def parse_pdf_pages_bbox(
    pdf_path: Path,
    first_page: int | None = None,
    last_page: int | None = None,
) -> dict[int, PageBBox]:
    cmd = ["pdftotext", "-bbox-layout"]
    if first_page is not None:
        cmd.extend(["-f", str(first_page)])
    if last_page is not None:
        cmd.extend(["-l", str(last_page)])
    cmd.extend([str(pdf_path), "-"])
    xml_str = subprocess.check_output(cmd, text=True, env=BASE_ENV)
    root = ET.fromstring(xml_str)
    ns = {"x": "http://www.w3.org/1999/xhtml"}
    pages_out: dict[int, PageBBox] = {}
    start_num = first_page or 1
    for idx, pg in enumerate(root.findall(".//x:page", ns)):
        pno = start_num + idx
        pw = float(pg.attrib["width"])
        ph = float(pg.attrib["height"])
        lines: list[TextLine] = []
        for ln in pg.findall(".//x:line", ns):
            x0 = float(ln.attrib["xMin"])
            y0 = float(ln.attrib["yMin"])
            x1 = float(ln.attrib["xMax"])
            y1 = float(ln.attrib["yMax"])
            # Filter rotated vertical plot axis labels (tall & very narrow)
            if (y1 - y0) > 24.0 and (x1 - x0) < 22.0:
                continue
            words = [w.text or "" for w in ln.findall(".//x:word", ns)]
            txt = " ".join(words).strip()
            if txt:
                lines.append(TextLine(x0=x0, y0=y0, x1=x1, y1=y1, text=txt))
        pages_out[pno] = PageBBox(page=pno, width=pw, height=ph, lines=lines)
    return pages_out


def parse_pdf_page_bbox(pdf_path: Path, page: int) -> PageBBox:
    res = parse_pdf_pages_bbox(pdf_path, first_page=page, last_page=page)
    if page not in res:
        raise RuntimeError(f"Could not parse page {page} bbox from {pdf_path}")
    return res[page]


def is_two_column_page(pb: PageBBox) -> bool:
    """Detect whether a page uses a two-column layout based on line geometry."""
    content = [ln for ln in pb.lines if ln.y0 < pb.height - 50.0]
    left_col = [ln for ln in content if ln.x1 <= pb.width * 0.52 and ln.width >= 24.0]
    right_col = [ln for ln in content if ln.x0 >= pb.width * 0.48 and ln.width >= 24.0]
    spanning = [ln for ln in content if ln.x0 < pb.width * 0.42 and ln.x1 > pb.width * 0.58]

    if len(spanning) > (len(left_col) + len(right_col)) and len(spanning) >= 2:
        return False
    if len(left_col) >= 2 and len(right_col) >= 2:
        return True
    # Handle 2-column page with a populated left column and a 1-line overflow into the right column
    if len(left_col) >= 5 and len(right_col) >= 1 and len(spanning) <= 2:
        return True
    return False


def classify_column(x_pt: float, y_top: float, pb: PageBBox) -> str:
    """Classify a point on page pb as 'left', 'right', or 'full'."""
    if not is_two_column_page(pb):
        return "full"

    spanning_lines = [ln for ln in pb.lines if ln.x0 < pb.width * 0.42 and ln.x1 > pb.width * 0.58]
    for ln in spanning_lines:
        if ln.y0 - 6.0 <= y_top <= ln.y1 + 6.0:
            return "full"

    return "left" if x_pt < pb.width * 0.5 else "right"


def lines_for_column(pb: PageBBox, col: str) -> list[TextLine]:
    content = [ln for ln in pb.lines if ln.y0 < pb.height - 50.0]
    if col == "full":
        return sorted(content, key=lambda l: l.y0)
    if col == "left":
        return sorted([ln for ln in content if ln.x1 <= pb.width * 0.53], key=lambda l: l.y0)
    return sorted([ln for ln in content if ln.x0 >= pb.width * 0.47], key=lambda l: l.y0)


def analyze_pdf_layout(pdf_path: Path) -> LayoutMetrics:
    all_pages = parse_pdf_pages_bbox(pdf_path)
    pages = len(all_pages)
    ref_page: int | None = None
    lines_before_ref = 0
    total_body_lines = 0
    last_body_page = 1
    last_body_col = "full"
    last_body_y = 0.0

    for p in range(1, pages + 1):
        pb = all_pages[p]
        content_lines = [ln for ln in pb.lines if ln.y0 < pb.height - 52.0]
        if ref_page is None:
            ref_idx = None
            for idx, ln in enumerate(content_lines):
                if REF_HEADING_RE.match(ln.text.strip()):
                    ref_idx = idx
                    break
            body_slice = content_lines[:ref_idx] if ref_idx is not None else content_lines
            prose_lines = [ln for ln in body_slice if (ln.y1 - ln.y0) >= 7.5 or ln.width >= 35.0]
            total_body_lines += len(prose_lines)
            if prose_lines:
                last_ln = prose_lines[-1]
                last_body_page = p
                last_body_col = classify_column(last_ln.center_x, last_ln.y0, pb)
                last_body_y = round(last_ln.y1, 1)
            if ref_idx is not None:
                ref_page = p
                lines_before_ref = len(prose_lines)

    return LayoutMetrics(
        total_pages=pages,
        body_end_page=last_body_page if ref_page is not None else pages,
        body_end_col=last_body_col,
        body_end_y_pt=last_body_y,
        ref_start_page=ref_page,
        lines_before_ref_on_ref_page=lines_before_ref,
        total_body_lines=total_body_lines,
    )


def parse_diffloc(diffloc_path: Path) -> list[DiffMark]:
    marks: list[DiffMark] = []
    if not diffloc_path.is_file():
        return marks
    for raw in diffloc_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        parts = raw.strip().split("|")
        if len(parts) < 5:
            continue
        try:
            kind, pid, pg, x_sp, y_sp = parts[0], int(parts[1]), int(parts[2]), int(parts[3]), int(parts[4])
            pdfpageh_sp = int(parts[5]) if len(parts) >= 6 else 0
            paperh_sp = int(parts[6]) if len(parts) >= 7 else 0
            eng = parts[7] if len(parts) >= 8 else "pdf"
            marks.append(
                DiffMark(
                    kind=kind,
                    pair_id=pid,
                    page=pg,
                    x_sp=x_sp,
                    y_sp=y_sp,
                    pdfpageh_sp=pdfpageh_sp,
                    paperh_sp=paperh_sp,
                    engine_tag=eng,
                )
            )
        except ValueError:
            continue
    return marks


def mark_to_bp(mark: DiffMark, pb: PageBBox) -> tuple[float, float]:
    """Convert a DiffMark's TeX scaled-point coordinates to PDF top-left bp coordinates."""
    x_bp = mark.x_sp * SP_TO_BP
    y_from_bottom = mark.y_sp * SP_TO_BP
    if mark.engine_tag == "xe" and mark.pdfpageh_sp == 0 and mark.paperh_sp > 0:
        # Bare XeLaTeX without \pdfpageheight set (no geometry package)
        y_top = (mark.paperh_sp * SP_TO_BP) - y_from_bottom - 18.0
    elif mark.pdfpageh_sp > 0:
        y_top = (mark.pdfpageh_sp * SP_TO_BP) - y_from_bottom
    else:
        y_top = pb.height - y_from_bottom
    return x_bp, max(0.0, min(pb.height, y_top))


def find_section_hint(col_lines: list[TextLine], top_idx: int) -> str:
    for i in range(top_idx, -1, -1):
        txt = col_lines[i].text.strip()
        if txt.endswith((".", ",")):
            continue
        if SECTION_HEADING_RE.match(txt):
            return txt[:64]
    return ""


def generate_diff_crops(
    diff_pdf: Path,
    diffloc_path: Path,
    crops_dir: Path,
    dpi: int = 300,
    context_lines: int = 3,
) -> list[CropItem]:
    crops_dir.mkdir(parents=True, exist_ok=True)
    marks = parse_diffloc(diffloc_path)
    if not marks:
        return []

    pages_needed = sorted({m.page for m in marks})
    page_bboxes: dict[int, PageBBox] = {p: parse_pdf_page_bbox(diff_pdf, p) for p in pages_needed}

    starts: dict[int, DiffMark] = {}
    ends: dict[int, DiffMark] = {}
    for m in marks:
        if m.kind.endswith("_S"):
            starts[m.pair_id] = m
        elif m.kind.endswith("_E"):
            ends[m.pair_id - 1] = m

    col_intervals: dict[tuple[int, str], list[tuple[float, float]]] = {}

    def add_interval(pg: int, col: str, y0: float, y1: float) -> None:
        col_intervals.setdefault((pg, col), []).append((min(y0, y1), max(y0, y1)))

    for sid, sm in sorted(starts.items()):
        pb_s = page_bboxes[sm.page]
        sx, sy = mark_to_bp(sm, pb_s)
        scol = classify_column(sx, sy, pb_s)

        em = ends.get(sid)
        if em is None:
            add_interval(sm.page, scol, sy - 9.0, sy + 3.0)
            continue

        if em.page not in page_bboxes:
            page_bboxes[em.page] = parse_pdf_page_bbox(diff_pdf, em.page)
        pb_e = page_bboxes[em.page]
        ex, ey = mark_to_bp(em, pb_e)
        ecol = classify_column(ex, ey, pb_e)

        if sm.page == em.page and scol == ecol:
            add_interval(sm.page, scol, min(sy, ey) - 9.0, max(sy, ey) + 3.0)
        else:
            s_lines = lines_for_column(pb_s, scol)
            e_lines = lines_for_column(pb_e, ecol)
            s_bot = s_lines[-1].y1 if s_lines else pb_s.height - 60.0
            e_top = e_lines[0].y0 if e_lines else 60.0
            add_interval(sm.page, scol, sy - 9.0, s_bot)
            add_interval(em.page, ecol, e_top, ey + 3.0)

    col_order = {"full": 0, "left": 1, "right": 2}
    crop_specs: list[tuple[int, str, str, tuple[float, float, float, float]]] = []

    for (pg, col) in sorted(col_intervals.keys(), key=lambda k: (k[0], col_order.get(k[1], 9))):
        pb = page_bboxes[pg]
        raw_ivs = sorted(col_intervals[(pg, col)])
        merged: list[tuple[float, float]] = []
        for y0, y1 in raw_ivs:
            if merged and y0 - merged[-1][1] <= 48.0:
                merged[-1] = (merged[-1][0], max(merged[-1][1], y1))
            else:
                merged.append((y0, y1))

        col_lns = lines_for_column(pb, col)
        for y0, y1 in merged:
            hit_indices = [
                i for i, ln in enumerate(col_lns) if ln.y1 >= y0 - 4.0 and ln.y0 <= y1 + 4.0
            ]
            if not hit_indices and col_lns:
                # Snap to nearest line if slightly offset (e.g., bare XeLaTeX without geometry)
                mid_y = 0.5 * (y0 + y1)
                nearest = min(range(len(col_lns)), key=lambda i: abs(0.5 * (col_lns[i].y0 + col_lns[i].y1) - mid_y))
                if abs(0.5 * (col_lns[nearest].y0 + col_lns[nearest].y1) - mid_y) <= 24.0:
                    hit_indices = [nearest]

            if hit_indices:
                i_top = hit_indices[0]
                i_bot = hit_indices[-1]
                for _ in range(context_lines):
                    if i_top > 0 and (col_lns[i_top].y0 - col_lns[i_top - 1].y1) <= 26.0:
                        i_top -= 1
                    else:
                        break
                if i_top > 0 and (col_lns[i_top].y0 - col_lns[i_top - 1].y1) <= 18.0:
                    if SECTION_HEADING_RE.match(col_lns[i_top - 1].text.strip()):
                        i_top -= 1
                for _ in range(context_lines):
                    if i_bot + 1 < len(col_lns) and (col_lns[i_bot + 1].y0 - col_lns[i_bot].y1) <= 26.0:
                        i_bot += 1
                    else:
                        break

                sel = col_lns[i_top : i_bot + 1]
                hint = find_section_hint(col_lns, i_top)
                sel_x0 = min(l.x0 for l in sel)
                sel_x1 = max(l.x1 for l in sel)
                if col == "left":
                    col_min_x = min((l.x0 for l in col_lns if l.x0 < pb.width * 0.45), default=sel_x0)
                    col_max_x = max((l.x1 for l in col_lns if l.x1 <= pb.width * 0.505), default=sel_x1)
                    bx0 = max(0.0, min(sel_x0, col_min_x) - 10.0)
                    bx1 = min(pb.width * 0.5, max(sel_x1, col_max_x) + 10.0)
                elif col == "right":
                    col_min_x = min((l.x0 for l in col_lns if l.x0 >= pb.width * 0.495), default=sel_x0)
                    col_max_x = max((l.x1 for l in col_lns if l.x1 > pb.width * 0.55), default=sel_x1)
                    bx0 = max(pb.width * 0.5, min(sel_x0, col_min_x) - 10.0)
                    bx1 = min(pb.width, max(sel_x1, col_max_x) + 10.0)
                else:
                    bx0 = max(0.0, sel_x0 - 10.0)
                    bx1 = min(pb.width, sel_x1 + 10.0)
                by0 = max(0.0, min(sel[0].y0, y0) - 8.0)
                by1 = min(pb.height, max(sel[-1].y1, y1) + 8.0)
            else:
                hint = ""
                if col == "left":
                    bx0, bx1 = 36.0, pb.width * 0.51
                elif col == "right":
                    bx0, bx1 = pb.width * 0.49, pb.width - 36.0
                else:
                    bx0, bx1 = 36.0, pb.width - 36.0
                by0 = max(0.0, y0 - 24.0)
                by1 = min(pb.height, y1 + 24.0)

            crop_specs.append((pg, col, hint, (bx0, by0, bx1, by1)))

    scale = dpi / 72.0

    def render_one(idx_spec: tuple[int, tuple[int, str, str, tuple[float, float, float, float]]]) -> CropItem:
        idx, (pg, col, hint, (bx0, by0, bx1, by1)) = idx_spec
        px = int(bx0 * scale)
        py = int(by0 * scale)
        pw = max(40, int((bx1 - bx0) * scale))
        ph = max(30, int((by1 - by0) * scale))
        col_slug = {"left": "col1", "right": "col2", "full": "full"}[col]
        stem = crops_dir / f"crop-{idx:02d}-p{pg:02d}-{col_slug}"
        subprocess.run(
            [
                "pdftoppm",
                "-png",
                "-r",
                str(dpi),
                "-f",
                str(pg),
                "-l",
                str(pg),
                "-singlefile",
                "-x",
                str(px),
                "-y",
                str(py),
                "-W",
                str(pw),
                "-H",
                str(ph),
                str(diff_pdf),
                str(stem),
            ],
            check=True,
            env=BASE_ENV,
        )
        png_file = Path(f"{stem}.png")
        if HAS_PIL:
            with Image.open(png_file) as im:
                framed = ImageOps.expand(im.convert("RGB"), border=1, fill=(220, 226, 235))
                framed.save(png_file)
        return CropItem(
            index=idx,
            page=pg,
            column=col,
            section_hint=hint,
            png_path=str(png_file),
            bbox_pt=(round(bx0, 1), round(by0, 1), round(bx1, 1), round(by1, 1)),
        )

    with ThreadPoolExecutor(max_workers=min(8, max(1, len(crop_specs)))) as pool:
        return list(pool.map(render_one, enumerate(crop_specs, start=1)))


def _load_banner_font(size: int = 20):
    candidates = (
        "/System/Library/Fonts/Helvetica.ttc",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/Library/Fonts/Arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
    )
    for path in candidates:
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def generate_side_by_side_pages(
    base_pdf: Path,
    prop_pdf: Path,
    crops_dir: Path,
    pages: list[int] | None = None,
    dpi: int = 180,
) -> list[str]:
    """Render Before | Proposed side-by-side page comparison PNGs (requires Pillow)."""
    if not HAS_PIL:
        return []

    crops_dir.mkdir(parents=True, exist_ok=True)
    n_base = pdf_page_count(base_pdf)
    n_prop = pdf_page_count(prop_pdf)

    if pages is None:
        tmp_scan = crops_dir / "_scan"
        shutil.rmtree(tmp_scan, ignore_errors=True)
        tmp_scan.mkdir(parents=True)
        with ThreadPoolExecutor(max_workers=2) as pool:
            fb = pool.submit(
                subprocess.run,
                ["pdftoppm", "-png", "-r", "72", str(base_pdf), str(tmp_scan / "b")],
                check=True,
                env=BASE_ENV,
            )
            fp = pool.submit(
                subprocess.run,
                ["pdftoppm", "-png", "-r", "72", str(prop_pdf), str(tmp_scan / "p")],
                check=True,
                env=BASE_ENV,
            )
            fb.result()
            fp.result()
        b_imgs = sorted(tmp_scan.glob("b-*.png"))
        p_imgs = sorted(tmp_scan.glob("p-*.png"))
        changed_pages: list[int] = []
        for idx in range(min(len(b_imgs), len(p_imgs))):
            with Image.open(b_imgs[idx]) as ib, Image.open(p_imgs[idx]) as ip:
                if ImageChops.difference(ib.convert("RGB"), ip.convert("RGB")).getbbox() is not None:
                    changed_pages.append(idx + 1)
        shutil.rmtree(tmp_scan, ignore_errors=True)
        pages = changed_pages[:3]

    font = _load_banner_font(20)
    out_paths: list[str] = []
    for pg in pages:
        if pg > max(n_base, n_prop):
            continue
        b_stem = crops_dir / f"_tmp_b_{pg}"
        p_stem = crops_dir / f"_tmp_p_{pg}"
        with ThreadPoolExecutor(max_workers=2) as pool:
            fb = (
                pool.submit(
                    subprocess.run,
                    ["pdftoppm", "-png", "-r", str(dpi), "-f", str(pg), "-l", str(pg), "-singlefile", str(base_pdf), str(b_stem)],
                    check=True,
                    env=BASE_ENV,
                )
                if pg <= n_base
                else None
            )
            fp = (
                pool.submit(
                    subprocess.run,
                    ["pdftoppm", "-png", "-r", str(dpi), "-f", str(pg), "-l", str(pg), "-singlefile", str(prop_pdf), str(p_stem)],
                    check=True,
                    env=BASE_ENV,
                )
                if pg <= n_prop
                else None
            )
            if fb:
                fb.result()
            if fp:
                fp.result()

        b_png = Path(f"{b_stem}.png")
        p_png = Path(f"{p_stem}.png")
        im_b = Image.open(b_png).convert("RGB") if b_png.is_file() else Image.new("RGB", (800, 1000), "white")
        im_p = Image.open(p_png).convert("RGB") if p_png.is_file() else Image.new("RGB", (800, 1000), "white")
        b_png.unlink(missing_ok=True)
        p_png.unlink(missing_ok=True)

        header_h = 42
        gap = 16
        pad = 12
        w = im_b.width + im_p.width + gap + pad * 2
        h = max(im_b.height, im_p.height) + header_h + pad * 2
        canvas = Image.new("RGB", (w, h), (246, 248, 250))
        draw = ImageDraw.Draw(canvas)
        draw.text((pad + 10, 10), f"Before (p.{pg})", fill=(175, 28, 28), font=font)
        draw.text((pad + im_b.width + gap + 10, 10), f"Proposed (p.{pg})", fill=(0, 70, 195), font=font)
        canvas.paste(ImageOps.expand(im_b, border=1, fill=(210, 215, 222)), (pad, header_h + pad - 4))
        canvas.paste(ImageOps.expand(im_p, border=1, fill=(210, 215, 222)), (pad + im_b.width + gap, header_h + pad - 4))

        out_file = crops_dir / f"sbs-p{pg:02d}.png"
        canvas.save(out_file)
        out_paths.append(str(out_file))
    return out_paths
