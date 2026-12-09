"""EPUB translation, packaging, and PDF-to-EPUB conversion."""

from __future__ import annotations

import html
import io
import os
import posixpath
import re
import subprocess
import uuid
import xml.etree.ElementTree as ET
import zipfile
from typing import Callable, Optional

from bs4 import BeautifulSoup, NavigableString, Tag
from PIL import Image, ImageDraw, ImageFont

try:
    import cairo
    import gi

    gi.require_version("Pango", "1.0")
    gi.require_version("PangoCairo", "1.0")
    from gi.repository import Pango, PangoCairo

    HAS_PANGOCAIRO = True
except Exception:
    HAS_PANGOCAIRO = False

from core.translator import (
    TranslationEngine,
    decode_inline_html,
    encode_inline_html,
)


BLOCK_TAG_NAMES = ("p", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "li", "dt", "dd")
SKIP_ANCESTOR_TAGS = {"script", "style", "head", "svg", "math", "code", "pre"}


class EPUBError(Exception):
    """Raised when an EPUB or PDF file cannot be processed."""


def _is_leaf_translatable_div(tag: Tag) -> bool:
    """Return True if a div/span-like block directly holds prose rather than nested block tags."""
    if tag.name != "div":
        return False
    if tag.find(list(BLOCK_TAG_NAMES) + ["div", "table", "ul", "ol"]):
        return False
    text = tag.get_text(strip=True)
    return bool(text)


def _collect_translatable_blocks(soup: BeautifulSoup) -> list[Tag]:
    """Collect block elements that hold translatable prose without nesting duplicates."""
    body = soup.body or soup
    candidates: list[Tag] = []

    for el in body.find_all(list(BLOCK_TAG_NAMES) + ["div"]):
        if any(parent.name in SKIP_ANCESTOR_TAGS for parent in el.parents):
            continue
        if el.name == "div" and not _is_leaf_translatable_div(el):
            continue
        # Skip block elements that contain nested block elements (translate inner leaves instead)
        if el.name in BLOCK_TAG_NAMES and el.find(list(BLOCK_TAG_NAMES)):
            continue
        text = el.get_text(strip=True)
        if not text:
            continue
        # Skip pure decorative dividers such as "* * *" or "---"
        if re.fullmatch(r"[\s\*\-_=~•·.]+", text):
            continue
        candidates.append(el)

    return candidates


def _apply_translated_html(
    soup: BeautifulSoup,
    tag: Tag,
    translated_html_fragment: str,
    bilingual: bool,
) -> None:
    """Replace or augment a block tag's contents with translated HTML."""
    frag_soup = BeautifulSoup(f"<div>{translated_html_fragment}</div>", "lxml")
    frag_root = frag_soup.div

    if bilingual:
        orig_clone = BeautifulSoup(str(tag), "lxml").find(tag.name)
        if orig_clone:
            existing_classes = orig_clone.get("class") or []
            if isinstance(existing_classes, str):
                existing_classes = existing_classes.split()
            orig_clone["class"] = existing_classes + ["kindle-ao3-original"]
            orig_clone["style"] = "opacity: 0.68; font-size: 0.88em; margin-bottom: 0.25em;"
            tag.insert_before(orig_clone)

    tag.clear()
    if frag_root:
        for child in list(frag_root.contents):
            tag.append(child)
    else:
        tag.append(NavigableString(translated_html_fragment))


def _translate_xhtml_bytes(
    raw_bytes: bytes,
    translator: TranslationEngine,
    progress_slice_cb: Optional[Callable[[int, int], None]] = None,
) -> bytes:
    """Parse an XHTML/HTML document, translate its text blocks, and preserve structure."""
    decoded = raw_bytes.decode("utf-8", errors="replace")
    is_xml = decoded.lstrip().startswith("<?xml")
    parser = "xml" if is_xml and "<html" in decoded[:500] else "lxml"
    soup = BeautifulSoup(decoded, parser)

    # Update html lang attribute if present
    html_el = soup.find("html")
    if html_el:
        html_el["lang"] = translator.target_lang
        if html_el.has_attr("xml:lang"):
            html_el["xml:lang"] = translator.target_lang

    blocks = _collect_translatable_blocks(soup)
    title_el = soup.find("title")
    has_title = bool(title_el and title_el.get_text(strip=True))

    encoded_inputs: list[str] = []
    tokens_list: list[dict] = []

    if has_title and title_el is not None:
        encoded_inputs.append(title_el.get_text(strip=True))
        tokens_list.append({})

    for block in blocks:
        encoded, tokens = encode_inline_html(block)
        encoded_inputs.append(encoded)
        tokens_list.append(tokens)

    if not encoded_inputs:
        if progress_slice_cb:
            progress_slice_cb(1, 1)
        return raw_bytes

    translated_list = translator.translate_texts(encoded_inputs, progress_callback=progress_slice_cb)

    cursor = 0
    if has_title and title_el is not None:
        title_el.string = translated_list[0]
        cursor = 1

    for block, translated_str, tokens in zip(
        blocks, translated_list[cursor:], tokens_list[cursor:]
    ):
        restored = decode_inline_html(translated_str, tokens)
        _apply_translated_html(soup, block, restored, bilingual=translator.bilingual)

    # Inject minimal helper style for bilingual mode if needed
    if translator.bilingual and soup.head and not soup.head.find("style", attrs={"data-kindle-ao3": "1"}):
        style_tag = soup.new_tag("style", **{"data-kindle-ao3": "1"})
        style_tag.string = ".kindle-ao3-original { opacity: 0.7; font-size: 0.88em; margin-bottom: 0.25em; }"
        soup.head.append(style_tag)

    output = str(soup)
    if is_xml and not output.lstrip().startswith("<?xml"):
        output = '<?xml version="1.0" encoding="utf-8"?>\n' + output
    return output.encode("utf-8")


def _translate_ncx_bytes(raw_bytes: bytes, translator: TranslationEngine) -> bytes:
    """Translate chapter labels inside toc.ncx."""
    soup = BeautifulSoup(raw_bytes.decode("utf-8", errors="replace"), "xml")
    text_nodes = [
        el for el in soup.find_all("text")
        if el.get_text(strip=True) and el.parent and el.parent.name in ("navLabel", "docTitle")
    ]
    if not text_nodes:
        return raw_bytes

    originals = [el.get_text(strip=True) for el in text_nodes]
    translated = translator.translate_texts(originals)
    for el, new_txt in zip(text_nodes, translated):
        el.string = new_txt

    return str(soup).encode("utf-8")


def _find_opf_path(zf: zipfile.ZipFile) -> Optional[str]:
    names = set(zf.namelist())
    if "META-INF/container.xml" in names:
        container = ET.fromstring(zf.read("META-INF/container.xml"))
        for rootfile in container.iter():
            if rootfile.tag.endswith("rootfile") and "full-path" in rootfile.attrib:
                return rootfile.attrib["full-path"]
    for name in names:
        if name.lower().endswith(".opf"):
            return name
    return None


def _update_opf_metadata(raw_bytes: bytes, target_lang: str) -> tuple[bytes, str, str, list[str]]:
    """Update dc:language in .opf and extract title, author, and ordered spine hrefs."""
    text = raw_bytes.decode("utf-8", errors="replace")
    soup = BeautifulSoup(text, "xml")

    title_tag = soup.find(re.compile(r"^(?:dc:)?title$", re.I))
    title = title_tag.get_text(strip=True) if title_tag else "EPUB Traduzido"

    author_tag = soup.find(re.compile(r"^(?:dc:)?creator$", re.I))
    author = author_tag.get_text(strip=True) if author_tag else "Desconhecido"

    lang_tag = soup.find(re.compile(r"^(?:dc:)?language$", re.I))
    if lang_tag:
        lang_tag.string = target_lang

    # Collect manifest items so we know content ordering
    manifest: dict[str, tuple[str, str]] = {}
    for item in soup.find_all("item"):
        item_id = item.get("id")
        href = item.get("href")
        media_type = item.get("media-type", "")
        if item_id and href:
            manifest[item_id] = (href, media_type)

    ordered_hrefs: list[str] = []
    for itemref in soup.find_all("itemref"):
        idref = itemref.get("idref")
        if idref and idref in manifest:
            href, _ = manifest[idref]
            ordered_hrefs.append(href)

    # Also include nav/html items not explicitly in spine
    for href, media_type in manifest.values():
        if ("html" in media_type or href.lower().endswith((".xhtml", ".html", ".htm"))) and href not in ordered_hrefs:
            ordered_hrefs.append(href)

    return str(soup).encode("utf-8"), title, author, ordered_hrefs


def translate_epub(
    input_epub_path: str,
    output_epub_path: str,
    translator: TranslationEngine,
    progress_callback: Optional[Callable[[int, int, str], None]] = None,
) -> tuple[str, str]:
    """Translate an existing EPUB file and write a valid Kindle-compatible EPUB."""
    if not zipfile.is_zipfile(input_epub_path):
        raise EPUBError("O arquivo enviado não é um EPUB válido.")

    with zipfile.ZipFile(input_epub_path, "r") as zin:
        all_files = {info.filename: zin.read(info.filename) for info in zin.infolist() if not info.is_dir()}
        opf_path = _find_opf_path(zin)

    title = "Livro Traduzido"
    author = "Desconhecido"
    content_paths: list[str] = []

    if opf_path and opf_path in all_files:
        opf_dir = posixpath.dirname(opf_path)
        updated_opf, title, author, ordered_hrefs = _update_opf_metadata(
            all_files[opf_path], translator.target_lang
        )
        all_files[opf_path] = updated_opf
        for href in ordered_hrefs:
            full_path = posixpath.normpath(posixpath.join(opf_dir, href)) if opf_dir else href
            if full_path in all_files and full_path not in content_paths:
                content_paths.append(full_path)

    # Catch any remaining HTML/XHTML files in the archive
    for name in sorted(all_files.keys()):
        if name.lower().endswith((".xhtml", ".html", ".htm")) and name not in content_paths:
            content_paths.append(name)

    ncx_paths = [name for name in all_files if name.lower().endswith(".ncx")]
    total_files = max(1, len(content_paths) + len(ncx_paths))

    for idx, content_path in enumerate(content_paths):
        base_pct = 15 + int((idx / total_files) * 80)
        next_pct = 15 + int(((idx + 1) / total_files) * 80)

        def _slice_cb(done: int, total: int, _b=base_pct, _n=next_pct, _i=idx + 1, _t=len(content_paths)) -> None:
            if progress_callback and total > 0:
                pct = _b + int((done / total) * max(1, _n - _b))
                progress_callback(pct, 100, f"Traduzindo capítulo/seção {_i} de {_t}...")

        if progress_callback:
            progress_callback(base_pct, 100, f"Traduzindo capítulo/seção {idx + 1} de {len(content_paths)}...")

        all_files[content_path] = _translate_xhtml_bytes(
            all_files[content_path],
            translator,
            progress_slice_cb=_slice_cb,
        )

    for ncx_path in ncx_paths:
        if progress_callback:
            progress_callback(96, 100, "Traduzindo sumário (TOC)...")
        all_files[ncx_path] = _translate_ncx_bytes(all_files[ncx_path], translator)

    if progress_callback:
        progress_callback(98, 100, "Empacotando arquivo EPUB para o Kindle...")

    _write_valid_epub_zip(output_epub_path, all_files)

    if progress_callback:
        progress_callback(100, 100, "Tradução concluída!")

    return title, author


def _write_valid_epub_zip(output_path: str, file_map: dict[str, bytes]) -> None:
    """Write an EPUB ZIP ensuring 'mimetype' is first and stored uncompressed."""
    with zipfile.ZipFile(output_path, "w") as zout:
        mimetype_bytes = file_map.get("mimetype", b"application/epub+zip")
        zout.writestr("mimetype", mimetype_bytes, compress_type=zipfile.ZIP_STORED)

        for name, data in file_map.items():
            if name == "mimetype":
                continue
            zout.writestr(name, data, compress_type=zipfile.ZIP_DEFLATED)


def _generate_cover_png(title: str, author: str) -> bytes:
    """Generate a clean Kindle-friendly cover image using Pillow."""
    width, height = 800, 1200
    img = Image.new("RGB", (width, height), color=(26, 20, 24))
    draw = ImageDraw.Draw(img)

    # Subtle burgundy frame inspired by AO3
    draw.rectangle([36, 36, width - 36, height - 36], outline=(153, 0, 0), width=4)
    draw.rectangle([52, 52, width - 52, height - 52], outline=(90, 40, 48), width=1)

    font_title = ImageFont.load_default(size=44) if hasattr(ImageFont, "load_default") else ImageFont.load_default()
    font_author = ImageFont.load_default(size=28) if hasattr(ImageFont, "load_default") else ImageFont.load_default()

    # Word-wrap title manually
    words = (title or "Kindle-AO3").split()
    lines: list[str] = []
    cur = ""
    for w in words:
        candidate = f"{cur} {w}".strip()
        if len(candidate) > 22 and cur:
            lines.append(cur)
            cur = w
        else:
            cur = candidate
    if cur:
        lines.append(cur)

    y = 320
    for line in lines[:8]:
        bbox = draw.textbbox((0, 0), line, font=font_title)
        text_w = bbox[2] - bbox[0]
        draw.text(((width - text_w) / 2, y), line, fill=(245, 240, 235), font=font_title)
        y += 62

    author_line = f"por {author or 'Autor Desconhecido'}"
    bbox_a = draw.textbbox((0, 0), author_line, font=font_author)
    author_w = bbox_a[2] - bbox_a[0]
    draw.text(((width - author_w) / 2, y + 60), author_line, fill=(205, 175, 175), font=font_author)

    badge = "KINDLE-AO3 TRANSLATOR (PT-BR)"
    bbox_b = draw.textbbox((0, 0), badge, font=font_author)
    badge_w = bbox_b[2] - bbox_b[0]
    draw.text(((width - badge_w) / 2, height - 130), badge, fill=(180, 60, 60), font=font_author)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def build_epub(
    output_path: str,
    title: str,
    author: str,
    language: str,
    chapters: list[dict],
    summary: str = "",
    generate_cover: bool = True,
) -> None:
    """Create a valid EPUB 2/3 archive from a list of {title, html} chapter dicts."""
    book_uuid = str(uuid.uuid4())
    safe_title = html.escape(title or "Fanfic")
    safe_author = html.escape(author or "Desconhecido")
    safe_lang = html.escape(language or "en")

    files: dict[str, bytes] = {}
    files["mimetype"] = b"application/epub+zip"
    files["META-INF/container.xml"] = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
        "  <rootfiles>\n"
        '    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>\n'
        "  </rootfiles>\n"
        "</container>\n"
    ).encode("utf-8")

    files["OEBPS/styles.css"] = (
        "body { font-family: Georgia, serif; line-height: 1.65; margin: 1.2em; color: #111; }\n"
        "h1, h2, h3 { font-family: sans-serif; line-height: 1.25; margin-top: 1.2em; }\n"
        "p { margin: 0.7em 0; text-indent: 1.2em; }\n"
        "blockquote { margin: 1em 1.5em; font-style: italic; }\n"
        ".summary-box { border-left: 3px solid #990000; padding-left: 0.9em; margin: 1em 0; }\n"
    ).encode("utf-8")

    manifest_items = [
        '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
        '<item id="css" href="styles.css" media-type="text/css"/>',
    ]
    spine_items: list[str] = []
    nav_points: list[str] = []

    if generate_cover:
        files["OEBPS/cover.png"] = _generate_cover_png(title, author)
        manifest_items.append('<item id="cover-image" href="cover.png" media-type="image/png" properties="cover-image"/>')
        files["OEBPS/cover.xhtml"] = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<!DOCTYPE html>\n'
            '<html xmlns="http://www.w3.org/1999/xhtml" lang="' + safe_lang + '">\n'
            '<head><title>' + safe_title + '</title><link rel="stylesheet" href="styles.css" type="text/css"/></head>\n'
            '<body style="text-align:center;margin:0;padding:0;">\n'
            '<div><img src="cover.png" alt="Capa" style="max-width:100%;max-height:100vh;"/></div>\n'
            "</body></html>\n"
        ).encode("utf-8")
        manifest_items.append('<item id="cover" href="cover.xhtml" media-type="application/xhtml+xml"/>')
        spine_items.append('<itemref idref="cover"/>')

    if summary:
        summary_paras = "".join(
            f"<p>{html.escape(p.strip())}</p>" for p in summary.splitlines() if p.strip()
        )
        files["OEBPS/titlepage.xhtml"] = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<!DOCTYPE html>\n'
            f'<html xmlns="http://www.w3.org/1999/xhtml" lang="{safe_lang}">\n'
            f'<head><title>{safe_title}</title><link rel="stylesheet" href="styles.css" type="text/css"/></head>\n'
            "<body>\n"
            f"<h1>{safe_title}</h1>\n"
            f"<p><strong>{safe_author}</strong></p>\n"
            f'<div class="summary-box">{summary_paras}</div>\n'
            "</body></html>\n"
        ).encode("utf-8")
        manifest_items.append('<item id="titlepage" href="titlepage.xhtml" media-type="application/xhtml+xml"/>')
        spine_items.append('<itemref idref="titlepage"/>')

    for idx, ch in enumerate(chapters, start=1):
        ch_id = f"chapter_{idx:03d}"
        ch_file = f"{ch_id}.xhtml"
        ch_title = html.escape(ch.get("title") or f"Capítulo {idx}")
        ch_html = ch.get("html") or ""

        files[f"OEBPS/{ch_file}"] = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<!DOCTYPE html>\n'
            f'<html xmlns="http://www.w3.org/1999/xhtml" lang="{safe_lang}">\n'
            f'<head><title>{ch_title}</title><link rel="stylesheet" href="styles.css" type="text/css"/></head>\n'
            "<body>\n"
            f"<h2>{ch_title}</h2>\n"
            f"{ch_html}\n"
            "</body></html>\n"
        ).encode("utf-8")

        manifest_items.append(f'<item id="{ch_id}" href="{ch_file}" media-type="application/xhtml+xml"/>')
        spine_items.append(f'<itemref idref="{ch_id}"/>')
        nav_points.append(
            f'    <navPoint id="navPoint-{idx}" playOrder="{idx}">\n'
            f"      <navLabel><text>{ch_title}</text></navLabel>\n"
            f'      <content src="{ch_file}"/>\n'
            "    </navPoint>"
        )

    files["OEBPS/toc.ncx"] = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">\n'
        "  <head>\n"
        f'    <meta name="dtb:uid" content="urn:uuid:{book_uuid}"/>\n'
        '    <meta name="dtb:depth" content="1"/>\n'
        "  </head>\n"
        f"  <docTitle><text>{safe_title}</text></docTitle>\n"
        "  <navMap>\n"
        + "\n".join(nav_points)
        + "\n  </navMap>\n</ncx>\n"
    ).encode("utf-8")

    files["OEBPS/content.opf"] = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="BookId" version="2.0">\n'
        '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf">\n'
        f'    <dc:identifier id="BookId">urn:uuid:{book_uuid}</dc:identifier>\n'
        f"    <dc:title>{safe_title}</dc:title>\n"
        f'    <dc:creator opf:role="aut">{safe_author}</dc:creator>\n'
        f"    <dc:language>{safe_lang}</dc:language>\n"
        '    <meta name="cover" content="cover-image"/>\n'
        "  </metadata>\n"
        "  <manifest>\n    "
        + "\n    ".join(manifest_items)
        + "\n  </manifest>\n"
        '  <spine toc="ncx">\n    '
        + "\n    ".join(spine_items)
        + "\n  </spine>\n"
        "</package>\n"
    ).encode("utf-8")

    _write_valid_epub_zip(output_path, files)


def _split_pdf_text_into_chapters(raw_text: str, fallback_title: str) -> list[dict]:
    """Reconstruct readable paragraphs from raw pdftotext output and split chapters."""
    # Remove form feed characters and normalize line endings
    cleaned = raw_text.replace("\r\n", "\n").replace("\r", "\n").replace("\x0c", "\n\n")
    lines = cleaned.splitlines()

    paragraphs: list[str] = []
    buffer: list[str] = []

    def flush_buffer() -> None:
        if buffer:
            joined = " ".join(buffer).strip()
            joined = re.sub(r"\s{2,}", " ", joined)
            if joined:
                paragraphs.append(joined)
            buffer.clear()

    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            flush_buffer()
            continue
        # Skip standalone page numbers
        if re.fullmatch(r"[-–—]?\s*\d{1,4}\s*[-–—]?", line):
            continue

        # Handle hyphenated word split at line end
        if buffer and buffer[-1].endswith("-") and not buffer[-1].endswith("--"):
            buffer[-1] = buffer[-1][:-1] + line
        else:
            buffer.append(line)

        # Start new paragraph if line ends with terminal punctuation and looks short
        if re.search(r'[.!?…"”\']$', line) and len(line) < 62:
            flush_buffer()

    flush_buffer()

    if not paragraphs:
        raise EPUBError("Nenhum texto legível foi encontrado no PDF (pode ser um PDF digitalizado como imagem).")

    chapter_heading_re = re.compile(
        r"^(?:chapter|cap[íi]tulo|part|parte|prologue|pr[óo]logo|epilogue|ep[íi]logo)\b.*$",
        re.IGNORECASE,
    )

    chapters: list[dict] = []
    current_title = fallback_title
    current_paras: list[str] = []

    for para in paragraphs:
        if len(para) <= 80 and chapter_heading_re.match(para):
            if current_paras:
                chapters.append(
                    {
                        "title": current_title,
                        "html": "\n".join(f"<p>{html.escape(p)}</p>" for p in current_paras),
                    }
                )
                current_paras = []
            current_title = para
        else:
            current_paras.append(para)

    if current_paras:
        chapters.append(
            {
                "title": current_title,
                "html": "\n".join(f"<p>{html.escape(p)}</p>" for p in current_paras),
            }
        )

    # If no headings were found and the document is long, chunk into ~35-paragraph sections for Kindle comfort
    if len(chapters) == 1 and len(paragraphs) > 45:
        chunk_size = 35
        chunked: list[dict] = []
        for idx in range(0, len(paragraphs), chunk_size):
            part_num = (idx // chunk_size) + 1
            part_paras = paragraphs[idx : idx + chunk_size]
            chunked.append(
                {
                    "title": f"{fallback_title} — Parte {part_num}",
                    "html": "\n".join(f"<p>{html.escape(p)}</p>" for p in part_paras),
                }
            )
        return chunked

    return chapters


def convert_pdf_to_epub(
    pdf_path: str,
    epub_path: str,
    title: Optional[str] = None,
    author: str = "Documento PDF",
) -> None:
    """Convert a text-based PDF to an intermediate EPUB using pdftotext (auto-detecting HTML)."""
    with open(pdf_path, "rb") as fh:
        head = fh.read(512).lstrip()
    if head.lower().startswith((b"<!doctype html", b"<html", b"<div", b"<?xml")):
        convert_html_to_epub(pdf_path, epub_path, title=title)
        return

    try:
        proc = subprocess.run(
            ["pdftotext", "-enc", "UTF-8", pdf_path, "-"],
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )
    except FileNotFoundError as exc:
        raise EPUBError("Utilitário 'pdftotext' não encontrado no sistema.") from exc
    except subprocess.CalledProcessError as exc:
        raise EPUBError(f"Erro ao extrair texto do PDF: {exc.stderr.strip()}") from exc

    doc_title = title or os.path.splitext(os.path.basename(pdf_path))[0]
    chapters = _split_pdf_text_into_chapters(proc.stdout, doc_title)
    build_epub(
        output_path=epub_path,
        title=doc_title,
        author=author,
        language="en",
        chapters=chapters,
        generate_cover=True,
    )


def convert_html_to_epub(
    html_path: str,
    epub_path: str,
    title: Optional[str] = None,
) -> tuple[str, str]:
    """Convert a downloaded AO3 .html (or generic .html) file into an EPUB (auto-detecting PDF)."""
    with open(html_path, "rb") as fh:
        raw_bytes = fh.read()

    if raw_bytes.lstrip().startswith(b"%PDF-"):
        doc_title = title or os.path.splitext(os.path.basename(html_path))[0]
        convert_pdf_to_epub(html_path, epub_path, title=doc_title)
        return doc_title, "Documento PDF"

    html_text = raw_bytes.decode("utf-8", errors="replace")
    fallback_title = title or os.path.splitext(os.path.basename(html_path))[0] or "Fanfic"

    from core.ao3_downloader import parse_ao3_html_content

    meta, chapters = parse_ao3_html_content(html_text, work_id="local", fallback_title=fallback_title)
    if not chapters:
        raise EPUBError("Não foi possível extrair conteúdo legível do arquivo HTML enviado.")

    build_epub(
        output_path=epub_path,
        title=meta.title,
        author=meta.author,
        language="en",
        chapters=chapters,
        summary=meta.summary,
        generate_cover=True,
    )
    return meta.title, meta.author


def _node_to_pango_markup(node) -> str:
    """Recursively convert inline HTML tags into safe Pango markup."""
    if isinstance(node, NavigableString):
        return html.escape(str(node), quote=False)
    name = getattr(node, "name", None)
    if not name:
        return ""
    lname = name.lower()
    if lname == "br":
        return "\n"
    inner = "".join(_node_to_pango_markup(c) for c in node.contents)
    if lname in ("em", "i"):
        return f"<i>{inner}</i>"
    if lname in ("strong", "b"):
        return f"<b>{inner}</b>"
    if lname == "u":
        return f"<u>{inner}</u>"
    if lname in ("s", "del", "strike"):
        return f"<s>{inner}</s>"
    return inner


def convert_epub_to_pdf(
    epub_path: str,
    pdf_path: str,
    title: Optional[str] = None,
    author: Optional[str] = None,
) -> None:
    """Render a translated EPUB into a clean, AO3-styled printable PDF using PangoCairo."""
    if not HAS_PANGOCAIRO:
        raise EPUBError("Biblioteca PangoCairo não disponível para gerar PDF.")
    if not zipfile.is_zipfile(epub_path):
        raise EPUBError("Arquivo EPUB inválido para conversão em PDF.")

    with zipfile.ZipFile(epub_path, "r") as zf:
        all_files = {info.filename: zf.read(info.filename) for info in zf.infolist() if not info.is_dir()}
        opf_path = _find_opf_path(zf)

    book_title = title or "Fanfic Traduzida"
    book_author = author or "Desconhecido"
    content_paths: list[str] = []

    if opf_path and opf_path in all_files:
        opf_dir = posixpath.dirname(opf_path)
        _, opf_title, opf_author, ordered_hrefs = _update_opf_metadata(all_files[opf_path], "pt-BR")
        if not title and opf_title:
            book_title = opf_title
        if not author and opf_author:
            book_author = opf_author
        for href in ordered_hrefs:
            full_path = posixpath.normpath(posixpath.join(opf_dir, href)) if opf_dir else href
            if full_path in all_files and full_path not in content_paths:
                content_paths.append(full_path)

    for name in sorted(all_files.keys()):
        if name.lower().endswith((".xhtml", ".html", ".htm")) and name not in content_paths:
            content_paths.append(name)

    # Collect structured blocks: (kind, markup_text, plain_text)
    story_blocks: list[tuple[str, str, str]] = []
    story_blocks.append(("book_title", f"<b>{html.escape(book_title)}</b>", book_title))
    story_blocks.append(("book_author", f"<i>por {html.escape(book_author)}</i>", f"por {book_author}"))

    for cpath in content_paths:
        if os.path.basename(cpath).lower().startswith("cover"):
            continue
        soup = BeautifulSoup(all_files[cpath].decode("utf-8", errors="replace"), "lxml")
        blocks = _collect_translatable_blocks(soup)
        if not blocks:
            continue
        if len(story_blocks) > 2:
            story_blocks.append(("page_break", "", ""))
        for el in blocks:
            plain = el.get_text(" ", strip=True)
            if not plain:
                continue
            markup = _node_to_pango_markup(el).strip()
            if el.name in ("h1", "h2"):
                story_blocks.append(("h2", f"<b>{markup}</b>", plain))
            elif el.name in ("h3", "h4", "h5", "h6"):
                story_blocks.append(("h3", f"<b>{markup}</b>", plain))
            elif el.name == "blockquote":
                story_blocks.append(("quote", f"<i>{markup}</i>", plain))
            elif "kindle-ao3-original" in (el.get("class") or []):
                story_blocks.append(("orig", markup, plain))
            else:
                story_blocks.append(("p", markup, plain))

    # A4 dimensions in PostScript points (72 dpi)
    page_w, page_h = 595.0, 842.0
    margin_x = 54.0
    margin_top = 56.0
    margin_bottom = 52.0
    content_w = page_w - (2 * margin_x)

    surface = cairo.PDFSurface(pdf_path, page_w, page_h)
    ctx = cairo.Context(surface)
    page_num = 1
    y = margin_top

    def draw_header_footer(pnum: int) -> None:
        if pnum > 1:
            hdr = PangoCairo.create_layout(ctx)
            hdr.set_font_description(Pango.FontDescription("Sans 8.5"))
            hdr.set_width(int(content_w * Pango.SCALE))
            hdr.set_ellipsize(Pango.EllipsizeMode.END)
            hdr.set_text(f"{book_title} — {book_author}", -1)
            ctx.set_source_rgb(0.45, 0.45, 0.45)
            ctx.move_to(margin_x, 26.0)
            PangoCairo.show_layout(ctx, hdr)

        ftr = PangoCairo.create_layout(ctx)
        ftr.set_font_description(Pango.FontDescription("Sans 8.5"))
        ftr.set_width(int(content_w * Pango.SCALE))
        ftr.set_alignment(Pango.Alignment.RIGHT)
        ftr.set_text(f"Página {pnum}", -1)
        ctx.set_source_rgb(0.45, 0.45, 0.45)
        ctx.move_to(margin_x, page_h - 34.0)
        PangoCairo.show_layout(ctx, ftr)

    def new_page() -> None:
        nonlocal page_num, y
        draw_header_footer(page_num)
        ctx.show_page()
        page_num += 1
        y = margin_top

    fonts = {
        "book_title": Pango.FontDescription("Georgia Serif Bold 20"),
        "book_author": Pango.FontDescription("Georgia Serif 12"),
        "h2": Pango.FontDescription("Georgia Serif Bold 15"),
        "h3": Pango.FontDescription("Georgia Serif Bold 12.5"),
        "p": Pango.FontDescription("Georgia Serif 11"),
        "quote": Pango.FontDescription("Georgia Serif 10.5"),
        "orig": Pango.FontDescription("Georgia Serif 9.5"),
    }

    for kind, markup_txt, plain_txt in story_blocks:
        if kind == "page_break":
            if y > margin_top + 10:
                new_page()
            continue

        indent_x = 18.0 if kind == "quote" else 0.0
        layout = PangoCairo.create_layout(ctx)
        layout.set_font_description(fonts.get(kind, fonts["p"]))
        layout.set_width(int((content_w - indent_x) * Pango.SCALE))
        layout.set_wrap(Pango.WrapMode.WORD_CHAR)
        layout.set_spacing(int(3.2 * Pango.SCALE))

        if kind in ("book_title", "book_author", "h2"):
            layout.set_alignment(Pango.Alignment.CENTER)
        else:
            layout.set_alignment(Pango.Alignment.LEFT)

        try:
            Pango.parse_markup(markup_txt, -1, "\x00")
            layout.set_markup(markup_txt, -1)
        except Exception:
            layout.set_text(plain_txt, -1)

        if kind == "book_title":
            ctx.set_source_rgb(0.55, 0.0, 0.0)
        elif kind in ("book_author", "orig"):
            ctx.set_source_rgb(0.35, 0.35, 0.35)
        else:
            ctx.set_source_rgb(0.12, 0.12, 0.12)

        it = layout.get_iter()
        first_line = True
        while True:
            _, logical = it.get_line_extents()
            line_h = logical.height / Pango.SCALE
            if y + line_h > page_h - margin_bottom:
                new_page()
                if kind == "book_title":
                    ctx.set_source_rgb(0.55, 0.0, 0.0)
                elif kind in ("book_author", "orig"):
                    ctx.set_source_rgb(0.35, 0.35, 0.35)
                else:
                    ctx.set_source_rgb(0.12, 0.12, 0.12)

            if kind == "quote" and first_line:
                first_line = False

            line_obj = it.get_line_readonly()
            baseline_offset = it.get_baseline() / Pango.SCALE
            line_y_offset = logical.y / Pango.SCALE

            # Draw subtle AO3 burgundy left bar for blockquotes
            if kind == "quote":
                ctx.save()
                ctx.set_source_rgb(0.6, 0.0, 0.0)
                ctx.rectangle(margin_x + 6.0, y, 2.5, line_h + 2.0)
                ctx.fill()
                ctx.restore()

            ctx.move_to(margin_x + indent_x, y + (baseline_offset - line_y_offset))
            PangoCairo.show_layout_line(ctx, line_obj)
            y += line_h + 3.2

            if not it.next_line():
                break

        if kind == "book_title":
            y += 6.0
        elif kind == "book_author":
            # Horizontal rule below book header
            ctx.save()
            ctx.set_source_rgb(0.75, 0.75, 0.75)
            ctx.set_line_width(0.8)
            ctx.move_to(margin_x, y + 6.0)
            ctx.line_to(page_w - margin_x, y + 6.0)
            ctx.stroke()
            ctx.restore()
            y += 22.0
        elif kind in ("h2", "h3"):
            y += 10.0
        else:
            y += 7.0

    draw_header_footer(page_num)
    surface.finish()



