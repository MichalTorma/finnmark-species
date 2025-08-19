#!/usr/bin/env python3
"""
Download a few images (default 5) for each species listed in the CSV
`Cleaned_Extracted_Species_List.csv` from GBIF and save them into
per-species folders.

Usage:
  python download_gbif_images.py \
    --csv Cleaned_Extracted_Species_List.csv \
    --outdir species_images \
    --per-species 5

Notes:
- Images are fetched from GBIF's occurrence search API with mediaType=StillImage.
- The script saves up to N images per species (defaults to 5). If fewer are
  found, it downloads what is available.
"""

from __future__ import annotations

import argparse
import csv
import os
import re
import sys
import time
from pathlib import Path
from typing import Iterable, List, Optional, Set, Tuple

import requests


GBIF_OCCURRENCE_SEARCH = "https://api.gbif.org/v1/occurrence/search"


def sanitize_for_filesystem(name: str) -> str:
    """Return a filesystem-safe version of a name.

    Replaces path separators and reserved characters with underscores, trims
    whitespace, and collapses repeated underscores.
    """
    # Replace reserved/unsafe characters
    sanitized = re.sub(r"[\\/\0\n\r\t\f\v:*?\"<>|]", "_", name)
    sanitized = sanitized.strip().strip(".")
    # Collapse multiple underscores
    sanitized = re.sub(r"_+", "_", sanitized)
    return sanitized or "unnamed"


def ensure_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)


def pick_extension_from_content_type(content_type: Optional[str]) -> str:
    mapping = {
        "image/jpeg": ".jpg",
        "image/jpg": ".jpg",
        "image/png": ".png",
        "image/gif": ".gif",
        "image/webp": ".webp",
        "image/tiff": ".tif",
        "image/x-tiff": ".tif",
    }
    if not content_type:
        return ""
    content_type = content_type.split(";")[0].strip().lower()
    return mapping.get(content_type, "")


def infer_extension_from_url(url: str) -> str:
    lower_url = url.lower()
    for ext in (".jpg", ".jpeg", ".png", ".gif", ".webp", ".tif", ".tiff"):
        if lower_url.split("?")[0].endswith(ext):
            # Normalize .jpeg to .jpg for consistency
            return ".jpg" if ext == ".jpeg" else ext
    return ""


def extract_media_urls_from_result(result: dict) -> List[str]:
    urls: List[str] = []
    # Preferred: structured media field
    media_list = result.get("media") or []
    for media in media_list:
        # 'identifier' should be the direct URL
        identifier = media.get("identifier")
        if isinstance(identifier, str) and identifier.startswith(("http://", "https://")):
            urls.append(identifier)

    # Fallback: associatedMedia (semicolon-separated URLs)
    associated = result.get("associatedMedia")
    if isinstance(associated, str) and associated.strip():
        for part in associated.split(";"):
            url = part.strip()
            if url.startswith(("http://", "https://")):
                urls.append(url)

    # Deduplicate while preserving order
    seen: Set[str] = set()
    deduped: List[str] = []
    for u in urls:
        if u not in seen:
            seen.add(u)
            deduped.append(u)
    return deduped


def fetch_occurrence_media_urls(scientific_name: str, max_urls: int) -> List[str]:
    """Query GBIF for occurrences with StillImage media and return up to max_urls URLs."""
    urls: List[str] = []
    params = {
        "scientificName": scientific_name,
        "mediaType": "StillImage",
        "limit": 300,  # fetch a generous page to find enough media
    }
    headers = {"User-Agent": "finnmark-species-image-downloader/1.0 (contact: script)"}
    try:
        resp = requests.get(GBIF_OCCURRENCE_SEARCH, params=params, headers=headers, timeout=30)
        resp.raise_for_status()
    except requests.RequestException as exc:
        print(f"[WARN] GBIF request failed for {scientific_name}: {exc}")
        return urls

    data = resp.json()
    results = data.get("results") or []
    for result in results:
        media_urls = extract_media_urls_from_result(result)
        for url in media_urls:
            urls.append(url)
            if len(urls) >= max_urls:
                return urls
    return urls


def download_image(url: str, destination_path_without_ext: Path, session: requests.Session) -> Optional[Path]:
    headers = {"User-Agent": "finnmark-species-image-downloader/1.0 (contact: script)"}

    # Try to infer extension from URL first
    ext = infer_extension_from_url(url)

    try:
        with session.get(url, headers=headers, stream=True, timeout=45) as r:
            r.raise_for_status()
            content_type = r.headers.get("Content-Type", "").lower()

            if not ext:
                ext = pick_extension_from_content_type(content_type) or ".jpg"

            destination_path = destination_path_without_ext.with_suffix(ext)

            # Verify it's an image content-type
            if not content_type.startswith("image/") and ext not in {".jpg", ".png", ".gif", ".webp", ".tif"}:
                print(f"[WARN] Skipping non-image content from {url} (Content-Type: {content_type})")
                return None

            with open(destination_path, "wb") as f:
                for chunk in r.iter_content(chunk_size=8192):
                    if chunk:
                        f.write(chunk)
            return destination_path
    except requests.RequestException as exc:
        print(f"[WARN] Failed to download {url}: {exc}")
        return None


def process_species(
    norwegian_name: str,
    latin_name: str,
    outdir: Path,
    per_species: int,
) -> Tuple[str, int, int]:
    """Download up to per_species images for a single species. Returns stats tuple.

    Returns: (species_label, num_found_urls, num_downloaded)
    """
    species_label = f"{latin_name}__{norwegian_name}" if norwegian_name else latin_name
    species_dir = outdir / sanitize_for_filesystem(species_label)
    ensure_directory(species_dir)

    urls = fetch_occurrence_media_urls(latin_name, per_species * 3)  # fetch a bit extra in case of failures
    num_found = len(urls)
    downloaded = 0

    if not urls:
        return species_label, 0, 0

    with requests.Session() as session:
        for idx, url in enumerate(urls):
            if downloaded >= per_species:
                break
            target_stem = f"{idx+1:03d}"
            saved_path = download_image(url, species_dir / target_stem, session)
            if saved_path is not None:
                downloaded += 1
                # Be polite to remote servers
                time.sleep(0.15)

    return species_label, num_found, downloaded


def read_species_from_csv(csv_path: Path) -> List[Tuple[str, str]]:
    """Read rows as (norwegian_name, latin_name) from the given CSV."""
    species: List[Tuple[str, str]] = []
    with open(csv_path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        # Normalize possible header variations
        normalized_fieldnames = [name.strip().lower() for name in (reader.fieldnames or [])]
        # Expected columns
        try:
            no_idx = normalized_fieldnames.index("norwegian name")
            la_idx = normalized_fieldnames.index("latin name")
        except ValueError as exc:
            raise SystemExit(
                "CSV must have headers 'Norwegian name' and 'Latin name'"
            ) from exc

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


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Download species images from GBIF into per-species folders.")
    parser.add_argument("--csv", default="Cleaned_Extracted_Species_List.csv", help="Path to CSV with 'Norwegian name,Latin name' headers")
    parser.add_argument("--outdir", default="species_images", help="Output directory for downloaded images")
    parser.add_argument("--per-species", type=int, default=5, help="Max images to download per species (default: 5)")
    args = parser.parse_args(argv)

    csv_path = Path(args.csv).expanduser().resolve()
    outdir = Path(args.outdir).expanduser().resolve()
    ensure_directory(outdir)

    try:
        species_list = read_species_from_csv(csv_path)
    except Exception as exc:
        print(f"[ERROR] Failed to read CSV '{csv_path}': {exc}")
        return 1

    if not species_list:
        print("[WARN] No species found in CSV. Exiting.")
        return 0

    total_downloaded = 0
    for norwegian_name, latin_name in species_list:
        species_label, found, downloaded = process_species(
            norwegian_name=norwegian_name,
            latin_name=latin_name,
            outdir=outdir,
            per_species=args.per_species,
        )
        total_downloaded += downloaded
        print(f"{species_label}: found {found} image URLs, downloaded {downloaded}")

    print(f"Done. Total images downloaded: {total_downloaded}")
    print(f"Images saved under: {outdir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())


