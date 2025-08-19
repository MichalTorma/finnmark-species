#!/usr/bin/env python3
"""
Generate field-identification descriptions (info.md) for species folders that
already contain images under `species_images/`.

This script:
- Reads species from `Cleaned_Extracted_Species_List.csv` (Norwegian & Latin names)
- For each species that already has images downloaded, fetches Wikipedia content
  (using the Latin name; falls back to a search if the exact page is missing)
- Sends a prompt to the `simplellm` library (model: gpt-5) to generate a
  concise, field-usable description
- Writes the result into `<species_folder>/info.md`

Usage:
  python generate_info_md.py \
    --csv Cleaned_Extracted_Species_List.csv \
    --images-dir species_images \
    --overwrite

Environment:
- If the `simplellm` library requires credentials, ensure they are configured
  (e.g., environment variables or library-specific config).
"""

from __future__ import annotations

import argparse
import csv
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

import requests

try:
    # simplellm expected public API, adjust if your local install differs
    from simplellm import SimpleLLM
except Exception:
    SimpleLLM = None  # type: ignore

# Optional OpenAI provider
try:
    from openai import OpenAI  # type: ignore
except Exception:
    OpenAI = None  # type: ignore


WIKIPEDIA_API = "https://en.wikipedia.org/w/api.php"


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


def wikipedia_query_extract_by_title(title: str, timeout: int = 30) -> Optional[str]:
    """Try to fetch plain-text extract for an exact page title."""
    params = {
        "action": "query",
        "format": "json",
        "redirects": 1,
        "prop": "extracts",
        "explaintext": 1,
        "exsectionformat": "plain",
        "titles": title,
    }
    try:
        r = requests.get(WIKIPEDIA_API, params=params, timeout=timeout)
        r.raise_for_status()
        data = r.json()
        pages = data.get("query", {}).get("pages", {})
        for pageid, page in pages.items():
            if int(pageid) < 0:
                continue
            extract = page.get("extract")
            if extract:
                return extract
        return None
    except requests.RequestException:
        return None


def wikipedia_search_and_extract(query: str, timeout: int = 30) -> Optional[str]:
    """Search for the best matching page and return its extract."""
    search_params = {
        "action": "query",
        "list": "search",
        "srsearch": query,
        "format": "json",
        "srlimit": 1,
    }
    try:
        r = requests.get(WIKIPEDIA_API, params=search_params, timeout=timeout)
        r.raise_for_status()
        data = r.json()
        results = data.get("query", {}).get("search", [])
        if not results:
            return None
        best_title = results[0].get("title")
        if not best_title:
            return None
        return wikipedia_query_extract_by_title(best_title, timeout=timeout)
    except requests.RequestException:
        return None


def fetch_wikipedia_text_for_species(latin_name: str) -> Optional[str]:
    # First try exact title by Latin name
    text = wikipedia_query_extract_by_title(latin_name)
    if text:
        return text
    # Fallback: search
    return wikipedia_search_and_extract(latin_name)


def truncate_for_prompt(text: str, max_chars: int = 6000) -> str:
    if len(text) <= max_chars:
        return text
    return text[:max_chars]


def build_prompt(norwegian_name: str, latin_name: str, wikipedia_text: str) -> str:
    return (
        "You are a field botany assistant. Using the Wikipedia content below, write a concise, practical description to help a non-expert identify the species in the field.\n"
        "Keep it under ~200 words, in clear bullet points, and focus on visible traits.\n"
        "Include: growth form/size, key leaves/stems traits, flowers/fruit (seasonal), habitat/elevation, distinguishing features from similar species.\n"
        "Avoid trivia, taxonomy history, or cultivation details.\n\n"
        f"Species: {latin_name} ({norwegian_name})\n\n"
        "Wikipedia content:\n" + truncate_for_prompt(wikipedia_text)
    )


def generate_description_with_simplellm(prompt: str, model: str = "gpt-5") -> Optional[str]:
    if SimpleLLM is None:
        print("[ERROR] simplellm is not installed or failed to import.")
        return None
    try:
        llm = SimpleLLM(model=model)
        response = llm.generate(prompt)
        if isinstance(response, str):
            return response.strip()
        # Some libraries return dict-like
        if hasattr(response, "get"):
            text = response.get("text") or response.get("content")
            if isinstance(text, str):
                return text.strip()
        # Fallback to str()
        return str(response).strip()
    except Exception as exc:
        print(f"[ERROR] LLM generation failed: {exc}")
        return None


def generate_description_with_openai(prompt: str, model: str = "gpt-5") -> Optional[str]:
    if OpenAI is None:
        print("[ERROR] openai package is not installed.")
        return None
    try:
        client = OpenAI()
        completion = client.chat.completions.create(
            model=model,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "You are a field botany assistant. Write concise, practical species identification guidance."
                    ),
                },
                {"role": "user", "content": prompt},
            ],
        )
        text = completion.choices[0].message.content if completion.choices else None
        return text.strip() if isinstance(text, str) else None
    except Exception as exc:
        print(f"[ERROR] OpenAI generation failed: {exc}")
        return None


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Generate field ID descriptions into info.md per species with images.")
    parser.add_argument("--csv", default="Cleaned_Extracted_Species_List.csv", help="CSV path with 'Norwegian name,Latin name'")
    parser.add_argument("--images-dir", default="species_images", help="Directory containing per-species image folders")
    parser.add_argument("--overwrite", action="store_true", help="Overwrite existing info.md if present")
    parser.add_argument("--model", default="gpt-5", help="LLM model name (default: gpt-5)")
    parser.add_argument("--provider", choices=["simplellm", "openai"], default="simplellm", help="LLM provider")
    args = parser.parse_args(argv)

    csv_path = Path(args.csv).expanduser().resolve()
    images_dir = Path(args.images_dir).expanduser().resolve()
    if not images_dir.exists():
        print(f"[ERROR] Images directory not found: {images_dir}")
        return 1

    species_list = read_species_from_csv(csv_path)
    if not species_list:
        print("[WARN] No species found in CSV. Exiting.")
        return 0

    processed = 0
    skipped_no_images = 0
    skipped_existing = 0
    failed = 0

    for norwegian_name, latin_name in species_list:
        folder_name = build_species_folder_name(norwegian_name, latin_name)
        species_folder = images_dir / folder_name
        if not species_folder.exists():
            # No folder (likely no images)
            skipped_no_images += 1
            continue

        # Check if there are image files
        has_images = any(p.suffix.lower() in {".jpg", ".jpeg", ".png", ".gif", ".webp", ".tif", ".tiff"} for p in species_folder.iterdir() if p.is_file())
        if not has_images:
            skipped_no_images += 1
            continue

        info_md = species_folder / "info.md"
        if info_md.exists() and not args.overwrite:
            skipped_existing += 1
            continue

        wiki_text = fetch_wikipedia_text_for_species(latin_name)
        if not wiki_text:
            print(f"[WARN] Wikipedia content not found for: {latin_name}")
            failed += 1
            continue

        prompt = build_prompt(norwegian_name, latin_name, wiki_text)
        if args.provider == "openai":
            description = generate_description_with_openai(prompt, model=args.model)
        else:
            description = generate_description_with_simplellm(prompt, model=args.model)
        if not description:
            print(f"[WARN] Generation failed for: {latin_name}")
            failed += 1
            continue

        # Write markdown
        content = f"# {latin_name} ({norwegian_name})\n\n{description}\n"
        info_md.write_text(content, encoding="utf-8")
        processed += 1
        # Friendly pacing to avoid hitting API limits
        time.sleep(0.2)

    print(
        f"Done. Created/updated info.md for {processed} species. Skipped no-images: {skipped_no_images}, skipped existing: {skipped_existing}, failed: {failed}."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())


