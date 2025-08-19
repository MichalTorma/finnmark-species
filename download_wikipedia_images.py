#!/usr/bin/env python3
"""
Download a few images from Wikipedia for each species listed in the CSV and
save them into per-species folders under `species_images/`.

We try to fetch the lead/original image and then the first few page images.

Usage:
  python download_wikipedia_images.py \
    --csv Cleaned_Extracted_Species_List.csv \
    --outdir species_images \
    --per-species 2
"""

from __future__ import annotations

import argparse
import csv
import os
import re
import time
from pathlib import Path
from typing import List, Optional, Tuple

import requests

WIKIPEDIA_API = "https://en.wikipedia.org/w/api.php"


def sanitize_for_filesystem(name: str) -> str:
    sanitized = re.sub(r"[\\/\0\n\r\t\f\v:*?\"<>|]", "_", name)
    sanitized = sanitized.strip().strip(".")
    sanitized = re.sub(r"_+", "_", sanitized)
    return sanitized or "unnamed"


def ensure_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)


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


def wikipedia_query_pageid_by_title(title: str) -> Optional[int]:
    params = {
        "action": "query",
        "format": "json",
        "redirects": 1,
        "prop": "info",
        "titles": title,
    }
    try:
        r = requests.get(WIKIPEDIA_API, params=params, timeout=30)
        r.raise_for_status()
        data = r.json()
        pages = data.get("query", {}).get("pages", {})
        for pageid, page in pages.items():
            if int(pageid) < 0:
                continue
            return int(pageid)
    except requests.RequestException:
        return None
    return None


def wikipedia_search_first_title(query: str) -> Optional[str]:
    params = {
        "action": "query",
        "list": "search",
        "srsearch": query,
        "format": "json",
        "srlimit": 1,
    }
    try:
        r = requests.get(WIKIPEDIA_API, params=params, timeout=30)
        r.raise_for_status()
        data = r.json()
        results = data.get("query", {}).get("search", [])
        if not results:
            return None
        return results[0].get("title")
    except requests.RequestException:
        return None


def wikipedia_resolve_title(latin_name: str) -> Optional[str]:
    # Try exact title
    pageid = wikipedia_query_pageid_by_title(latin_name)
    if pageid:
        return latin_name
    # Fallback to search
    return wikipedia_search_first_title(latin_name)


def wikipedia_lead_image_url(title: str) -> Optional[str]:
    # Use pageimages with original
    params = {
        "action": "query",
        "format": "json",
        "prop": "pageimages",
        "piprop": "original",
        "titles": title,
        "redirects": 1,
    }
    try:
        r = requests.get(WIKIPEDIA_API, params=params, timeout=30)
        r.raise_for_status()
        data = r.json()
        pages = data.get("query", {}).get("pages", {})
        for page in pages.values():
            original = page.get("original")
            if original and isinstance(original.get("source"), str):
                url = original["source"]
                # skip svg
                if not url.lower().endswith(".svg"):
                    return url
    except requests.RequestException:
        return None
    return None


def wikipedia_additional_image_urls(title: str, max_count: int) -> List[str]:
    urls: List[str] = []
    # Get image file titles
    params = {
        "action": "query",
        "format": "json",
        "prop": "images",
        "titles": title,
        "imlimit": 10,
        "redirects": 1,
    }
    try:
        r = requests.get(WIKIPEDIA_API, params=params, timeout=30)
        r.raise_for_status()
        data = r.json()
        pages = data.get("query", {}).get("pages", {})
        file_titles: List[str] = []
        for page in pages.values():
            for im in page.get("images", []) or []:
                file_title = im.get("title")
                if isinstance(file_title, str) and file_title.startswith("File:"):
                    file_titles.append(file_title)
        # Fetch URLs for files
        if not file_titles:
            return urls
        # chunk titles to avoid long URL
        chunk = 10
        for i in range(0, len(file_titles), chunk):
            titles_chunk = "|".join(file_titles[i : i + chunk])
            q = {
                "action": "query",
                "format": "json",
                "prop": "imageinfo",
                "titles": titles_chunk,
                "iiprop": "url",
            }
            try:
                rr = requests.get(WIKIPEDIA_API, params=q, timeout=30)
                rr.raise_for_status()
                d2 = rr.json()
                for page in d2.get("query", {}).get("pages", {}).values():
                    infos = page.get("imageinfo") or []
                    for info in infos:
                        url = info.get("url")
                        if isinstance(url, str) and not url.lower().endswith(".svg"):
                            urls.append(url)
                            if len(urls) >= max_count:
                                return urls
            except requests.RequestException:
                continue
    except requests.RequestException:
        return urls
    return urls


def download_image(url: str, destination: Path) -> bool:
    headers = {"User-Agent": "finnmark-species-wikipedia-downloader/1.0"}
    try:
        with requests.get(url, headers=headers, stream=True, timeout=45) as r:
            r.raise_for_status()
            with open(destination, "wb") as f:
                for chunk in r.iter_content(chunk_size=8192):
                    if chunk:
                        f.write(chunk)
        return True
    except requests.RequestException:
        return False


def process_species(norwegian_name: str, latin_name: str, outdir: Path, per_species: int) -> Tuple[str, int]:
    title = wikipedia_resolve_title(latin_name)
    if not title:
        return latin_name, 0

    species_dir = outdir / build_species_folder_name(norwegian_name, latin_name)
    ensure_directory(species_dir)

    urls: List[str] = []
    lead = wikipedia_lead_image_url(title)
    if lead:
        urls.append(lead)
    if len(urls) < per_species:
        urls.extend(wikipedia_additional_image_urls(title, max_count=per_species - len(urls)))

    if not urls:
        return latin_name, 0

    saved = 0
    for idx, url in enumerate(urls, start=1):
        ext = os.path.splitext(url.split("?")[0])[1].lower()
        if ext not in {".jpg", ".jpeg", ".png", ".gif", ".webp", ".tif", ".tiff"}:
            ext = ".jpg"
        dest = species_dir / f"wiki_{idx:03d}{ext}"
        if download_image(url, dest):
            saved += 1
            time.sleep(0.15)
    return latin_name, saved


def main() -> int:
    parser = argparse.ArgumentParser(description="Download a few Wikipedia images per species into species_images.")
    parser.add_argument("--csv", default="Cleaned_Extracted_Species_List.csv", help="CSV with 'Norwegian name,Latin name'")
    parser.add_argument("--outdir", default="species_images", help="Output directory for images")
    parser.add_argument("--per-species", type=int, default=2, help="Max Wikipedia images per species (default: 2)")
    args = parser.parse_args()

    csv_path = Path(args.csv).expanduser().resolve()
    outdir = Path(args.outdir).expanduser().resolve()
    ensure_directory(outdir)

    species_list = read_species_from_csv(csv_path)
    total_saved = 0
    for norwegian_name, latin_name in species_list:
        latin, saved = process_species(norwegian_name, latin_name, outdir, args.per_species)
        total_saved += saved
        print(f"{latin}: saved {saved} Wikipedia images")

    print(f"Done. Total Wikipedia images saved: {total_saved}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


