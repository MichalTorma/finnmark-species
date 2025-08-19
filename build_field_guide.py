#!/usr/bin/env python3
"""
Build a single PDF field guide with one page per species that has images
under `species_images/`. Each page contains:
- Title: Norwegian name with Latin in brackets
- Image panel: up to N images
- Description: contents of info.md if present

Usage:
  python build_field_guide.py \
    --csv Cleaned_Extracted_Species_List.csv \
    --images-dir species_images \
    --output field_guide.pdf \
    --max-images 4
"""

from __future__ import annotations

import argparse
import csv
import os
import re
from pathlib import Path
from typing import List, Optional, Tuple

import requests
from urllib.parse import quote_plus
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.lib.utils import ImageReader
from reportlab.platypus import (
    Image,
    PageBreak,
    Paragraph,
    ListFlowable,
    ListItem,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
    KeepInFrame,
)

from PIL import Image as PILImage


def sanitize_for_filesystem(name: str) -> str:
    sanitized = re.sub(r"[\\/\0\n\r\t\f\v:*?\"<>|]", "_", name)
    sanitized = sanitized.strip().strip(".")
    sanitized = re.sub(r"_+", "_", sanitized)
    return sanitized or "unnamed"


def read_species_from_csv(csv_path: Path) -> List[Tuple[str, str]]:
    species: List[Tuple[str, str]] = []
    with open(csv_path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        normalized_fieldnames = [name.strip().lower() for name in (reader.fieldnames or [])]
        try:
            no_idx = normalized_fieldnames.index("norwegian name")
            la_idx = normalized_fieldnames.index("latin name")
        except ValueError as exc:
            raise SystemExit("CSV must have headers 'Norwegian name' and 'Latin name'") from exc

        for row in reader:
            if not row:
                continue
            values = list(row.values())
            try:
                norwegian = (values[no_idx] or "").strip()
                latin = (values[la_idx] or "").strip()
            except IndexError:
                continue
            if not latin:
                continue
            species.append((norwegian, latin))
    return species


def build_species_folder_name(norwegian_name: str, latin_name: str) -> str:
    label = f"{latin_name}__{norwegian_name}" if norwegian_name else latin_name
    return sanitize_for_filesystem(label)


RESIZE_MAX_LONG_SIDE_PX = 1200
JPEG_QUALITY = 78


def list_image_paths(folder: Path, max_images: int) -> List[Path]:
    allowed = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".tif", ".tiff"}
    images = [p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in allowed]
    # Prefer Wikipedia images (prefixed wiki_*) first, then others
    def sort_key(p: Path):
        name = p.name.lower()
        return (0 if name.startswith("wiki_") else 1, name)
    images.sort(key=sort_key)
    return images[:max_images]


def ensure_cache_dir(folder: Path) -> Path:
    cache = folder / ".pdf_cache"
    cache.mkdir(parents=True, exist_ok=True)
    return cache


def resize_image_to_cache(original_path: Path, cache_dir: Path) -> Path:
    """Resize image to a reasonable size and store in cache; return cached path.

    - Converts to RGB and flattens alpha onto white background
    - Resizes so the long side <= RESIZE_MAX_LONG_SIDE_PX
    - Saves as JPEG with moderate quality to reduce PDF size
    """
    stem = original_path.stem
    cached = cache_dir / f"{stem}_max{RESIZE_MAX_LONG_SIDE_PX}.jpg"
    if cached.exists():
        return cached

    try:
        with PILImage.open(original_path) as im:
            im = im.convert("RGBA")
            # Flatten alpha
            background = PILImage.new("RGBA", im.size, (255, 255, 255, 255))
            background.paste(im, mask=im.split()[3])
            rgb = background.convert("RGB")
            # Resize preserving aspect
            w, h = rgb.size
            long_side = max(w, h)
            if long_side > RESIZE_MAX_LONG_SIDE_PX:
                scale = RESIZE_MAX_LONG_SIDE_PX / float(long_side)
                new_size = (int(w * scale), int(h * scale))
                rgb = rgb.resize(new_size, PILImage.LANCZOS)
            rgb.save(cached, format="JPEG", quality=JPEG_QUALITY, optimize=True, progressive=True)
            return cached
    except Exception:
        # Fallback to original if resize fails
        return original_path


def create_image_table(image_paths: List[Path], page_width: float, max_panel_height: float) -> Optional[Table]:
    if not image_paths:
        return None

    # Decide grid: up to 3 in one row; if 4 then 2x2
    if len(image_paths) == 4:
        cols = 2
    else:
        cols = min(len(image_paths), 3)

    # Margins inside the table
    h_gap = 6
    v_gap = 6

    col_width = (page_width - (cols - 1) * h_gap) / cols

    rows: List[List[Image]] = []
    row: List[Image] = []
    for idx, img_path in enumerate(image_paths, start=1):
        try:
            # Use cached resized image to reduce PDF weight
            cache_dir = ensure_cache_dir(img_path.parent)
            cached_path = resize_image_to_cache(img_path, cache_dir)
            iw, ih = ImageReader(str(cached_path)).getSize()
        except Exception:
            # Skip unreadable image
            continue

        # Scale to fit col_width and max_panel_height (maintain aspect)
        scale = min(col_width / iw, max_panel_height / ih)
        draw_w = iw * scale
        draw_h = ih * scale

        img = Image(str(cached_path), width=draw_w, height=draw_h)
        row.append(img)
        if len(row) == cols:
            rows.append(row)
            row = []
    if row:
        # Pad remaining cells with empty Spacers to keep layout consistent
        while len(row) < cols:
            row.append(Spacer(col_width, 1))
        rows.append(row)

    tbl = Table(rows, colWidths=[col_width] * cols, hAlign="CENTER")
    tbl.setStyle(
        TableStyle(
            [
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
                ("GRID", (0, 0), (-1, -1), 0, colors.white),
                ("INNERGRID", (0, 0), (-1, -1), 0, colors.white),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ]
        )
    )
    return tbl


def build_pdf(
    species_list: List[Tuple[str, str]],
    images_dir: Path,
    output_pdf: Path,
    page_size_name: str,
    max_images: int,
) -> None:
    page_size = A4 if page_size_name.lower() == "a4" else letter
    doc = SimpleDocTemplate(
        str(output_pdf),
        pagesize=page_size,
        leftMargin=0.5 * inch,
        rightMargin=0.5 * inch,
        topMargin=0.5 * inch,
        bottomMargin=0.5 * inch,
    )
    story: List[object] = []

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        name="Title",
        parent=styles["Heading1"],
        alignment=1,  # center
        spaceAfter=12,
    )
    body_style = ParagraphStyle(
        name="Body",
        parent=styles["Normal"],
        leading=14,
        spaceBefore=8,
    )
    bullet_style = ParagraphStyle(
        name="Bullet",
        parent=body_style,
        leftIndent=14,
        bulletIndent=6,
    )
    link_style = ParagraphStyle(
        name="Link",
        parent=styles["Normal"],
        textColor=colors.blue,
        leading=12,
        spaceBefore=6,
    )

    usable_width = page_size[0] - doc.leftMargin - doc.rightMargin
    max_image_panel_height = (page_size[1] - doc.topMargin - doc.bottomMargin) * 0.45

    pages_added = 0

    for norwegian_name, latin_name in species_list:
        folder_name = build_species_folder_name(norwegian_name, latin_name)
        species_folder = images_dir / folder_name
        if not species_folder.exists():
            continue

        image_paths = list_image_paths(species_folder, max_images=max_images)
        if not image_paths:
            continue

        info_md = species_folder / "info.md"
        description_text = ""
        if info_md.exists():
            try:
                description_text = info_md.read_text(encoding="utf-8").strip()
            except Exception:
                description_text = ""

        # Title
        title_text = f"{norwegian_name} ({latin_name})"
        story.append(Paragraph(title_text, title_style))

        # Images grid
        img_table = create_image_table(image_paths, page_width=usable_width, max_panel_height=max_image_panel_height)
        if img_table is not None:
            story.append(img_table)

        # Description (wrapped paragraphs and bullets)
        if description_text:
            story.append(Spacer(1, 10))
            safe_text = normalize_text_for_pdf(description_text)
            story.extend(parse_markdown_description(safe_text, body_style, bullet_style))

        # GBIF link
        gbif_url = resolve_gbif_species_url(latin_name)
        if gbif_url:
            story.append(Spacer(1, 6))
            story.append(Paragraph(f'GBIF: <link href="{gbif_url}">{gbif_url}</link>', link_style))

        # Page break after each species
        story.append(PageBreak())
        pages_added += 1

    if pages_added == 0:
        print("No species with images found; nothing to write.")
        return

    doc.build(story)
    print(f"Wrote PDF: {output_pdf}")


def resolve_gbif_species_url(latin_name: str) -> Optional[str]:
    # Try species match to obtain usageKey
    try:
        resp = requests.get(
            "https://api.gbif.org/v1/species/match",
            params={"name": latin_name},
            timeout=20,
            headers={"User-Agent": "finnmark-field-guide/1.0"},
        )
        resp.raise_for_status()
        data = resp.json()
        usage_key = data.get("usageKey") or data.get("acceptedUsageKey") or data.get("speciesKey")
        if isinstance(usage_key, int):
            return f"https://www.gbif.org/species/{usage_key}"
    except Exception:
        pass
    # Fallback: GBIF species search query
    return f"https://www.gbif.org/species/search?q={quote_plus(latin_name)}"


def parse_markdown_description(text: str, body_style: ParagraphStyle, bullet_style: ParagraphStyle) -> List[object]:
    lines = [ln.rstrip() for ln in text.splitlines()]
    flow: List[object] = []

    # Drop leading markdown H1 if present
    if lines and lines[0].lstrip().startswith("#"):
        # remove the first heading line
        lines = lines[1:]
        # also drop an immediate blank line
        while lines and not lines[0].strip():
            lines.pop(0)

    def flush_paragraph(buf: List[str]):
        if not buf:
            return
        paragraph_text = " ".join(s.strip() for s in buf).strip()
        if paragraph_text:
            flow.append(Paragraph(paragraph_text, body_style))
        buf.clear()

    def flush_bullets(bullets: List[str]):
        if not bullets:
            return
        items = [ListItem(Paragraph(b, body_style)) for b in bullets]
        flow.append(ListFlowable(items, bulletType='bullet', leftIndent=14))
        bullets.clear()

    para_buf: List[str] = []
    bullet_buf: List[str] = []
    for ln in lines:
        if not ln.strip():
            flush_paragraph(para_buf)
            flush_bullets(bullet_buf)
            continue
        striped = ln.lstrip()
        if striped.startswith("- ") or striped.startswith("* "):
            flush_paragraph(para_buf)
            bullet_buf.append(striped[2:].strip())
        else:
            # regular paragraph content
            flush_bullets(bullet_buf)
            para_buf.append(ln)

    flush_paragraph(para_buf)
    flush_bullets(bullet_buf)
    return flow


def normalize_text_for_pdf(s: str) -> str:
    """Normalize common Unicode chars to PDF-safe ASCII to avoid missing glyphs.

    - Convert en/em/figure/minus dashes and non-breaking hyphen to '-'
    - Convert non-breaking space to regular space
    - Convert bullet '•' to '-'
    - Convert smart quotes to straight quotes
    - Remove zero-width and BOM characters
    """
    replacements = {
        "\u2010": "-",  # hyphen
        "\u2011": "-",  # non-breaking hyphen
        "\u2012": "-",  # figure dash
        "\u2013": "-",  # en dash
        "\u2014": "-",  # em dash
        "\u2212": "-",  # minus sign
        "\u00A0": " ",  # nbsp
        "\u2022": "-",  # bullet
        "\u2018": "'",  # left single quote
        "\u2019": "'",  # right single quote
        "\u201C": '"',  # left double quote
        "\u201D": '"',  # right double quote
        "\u200B": "",   # zero-width space
        "\u200C": "",   # zero-width non-joiner
        "\u200D": "",   # zero-width joiner
        "\uFEFF": "",   # BOM
    }
    # Use translate with a mapping dict of ordinals
    trans = {ord(k): v for k, v in replacements.items()}
    return s.translate(trans)


def main() -> int:
    parser = argparse.ArgumentParser(description="Build a one-page-per-species PDF field guide.")
    parser.add_argument("--csv", default="Cleaned_Extracted_Species_List.csv", help="CSV with 'Norwegian name,Latin name'")
    parser.add_argument("--images-dir", default="species_images", help="Directory with per-species folders")
    parser.add_argument("--output", default="field_guide.pdf", help="Output PDF path")
    parser.add_argument("--page-size", choices=["A4", "Letter"], default="A4", help="Page size")
    parser.add_argument("--max-images", type=int, default=4, help="Max images per species page")
    args = parser.parse_args()

    csv_path = Path(args.csv).expanduser().resolve()
    images_dir = Path(args.images_dir).expanduser().resolve()
    output_pdf = Path(args.output).expanduser().resolve()

    species_list = read_species_from_csv(csv_path)
    build_pdf(species_list, images_dir, output_pdf, args.page_size, args.max_images)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


