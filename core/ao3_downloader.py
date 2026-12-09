"""AO3 downloader and metadata extractor prioritizing HTML/curl and avoiding 429 blocks."""

from __future__ import annotations

import io
import os
import re
import shutil
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from typing import Callable, Optional
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup


AO3_BASE_URL = "https://archiveofourown.org"
AO3_HOSTS = [
    "https://archiveofourown.org",
    "https://archiveofourown.gay",
]

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

DEFAULT_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/epub+zip,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,pt-BR;q=0.8",
    "Referer": "https://archiveofourown.org/",
    "Upgrade-Insecure-Requests": "1",
}

_CACHE_TTL_SECONDS = 1800
_CACHE_LOCK = threading.Lock()
_EPUB_CACHE: dict[str, tuple[float, bytes]] = {}
_HTML_CACHE: dict[str, tuple[float, str]] = {}
_METADATA_CACHE: dict[str, tuple[float, "AO3Metadata"]] = {}


class AO3Error(Exception):
    """Raised when an AO3 work cannot be fetched or parsed."""


@dataclass
class AO3Metadata:
    work_id: str
    url: str
    title: str
    author: str
    fandoms: list[str]
    summary: str
    words: str
    chapters: str
    language: str
    epub_url: Optional[str] = None
    html_download_url: Optional[str] = None


def extract_work_id(url_or_id: str) -> str:
    """Extract numeric AO3 work ID from a URL or raw ID string."""
    raw = (url_or_id or "").strip()
    if not raw:
        raise AO3Error("Informe um link ou ID válido do AO3.")

    if raw.isdigit():
        return raw

    match = re.search(
        r"(?:archiveofourown\.(?:org|gay)|ao3\.org)/(?:collections/[^/]+/)?works/(\d+)",
        raw,
        re.IGNORECASE,
    )
    if match:
        return match.group(1)

    raise AO3Error(
        "Link do AO3 inválido. Exemplo esperado: https://archiveofourown.org/works/12345678"
    )


def _create_session() -> requests.Session:
    session = requests.Session()
    session.headers.update(DEFAULT_HEADERS)
    for host in ("archiveofourown.org", "archiveofourown.gay"):
        session.cookies.set("view_adult", "true", domain=host)
    return session


def _clean_text(node) -> str:
    if not node:
        return ""
    return re.sub(r"\s+", " ", node.get_text(" ", strip=True)).strip()


def _get_cache(cache: dict, key: str):
    now = time.time()
    with _CACHE_LOCK:
        entry = cache.get(key)
        if entry and (now - entry[0]) < _CACHE_TTL_SECONDS:
            return entry[1]
        if entry:
            cache.pop(key, None)
    return None


def _set_cache(cache: dict, key: str, value) -> None:
    with _CACHE_LOCK:
        cache[key] = (time.time(), value)


def _curl_fetch(url: str, timeout: int = 40) -> Optional[tuple[int, bytes]]:
    """Fetch URL via system curl (HTTP/2 + native TLS) to avoid Python TLS 429 blocks."""
    curl_bin = shutil.which("curl")
    if not curl_bin:
        return None

    marker = b"\n__HTTP_STATUS__:"
    cmd = [
        curl_bin,
        "-sS",
        "-L",
        "--compressed",
        "--max-time",
        str(timeout),
        "-A",
        USER_AGENT,
        "-H",
        "Accept: text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "-H",
        "Accept-Language: en-US,en;q=0.9,pt-BR;q=0.8",
        "-b",
        "view_adult=true",
        "-w",
        "\n__HTTP_STATUS__:%{http_code}",
        url,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout + 5)
    except (subprocess.SubprocessError, OSError):
        return None

    if proc.returncode != 0 or marker not in proc.stdout:
        return None

    body, _, status_bytes = proc.stdout.rpartition(marker)
    try:
        status_code = int(status_bytes.decode("ascii", errors="ignore").strip())
    except ValueError:
        return None
    return status_code, body


def _fetch_url_with_retry(
    session: Optional[requests.Session],
    urls: list[str],
    timeout: int = 40,
    max_rounds: int = 2,
    progress_callback: Optional[Callable[[int, int, str], None]] = None,
) -> tuple[int, bytes]:
    """Fetch URL trying curl first (unless custom session injected) and requests fallback."""
    last_status = 0
    last_body = b""
    last_exc: Optional[Exception] = None

    use_curl = session is None and shutil.which("curl") is not None
    sess = session or _create_session()

    for round_idx in range(max_rounds):
        for url in urls:
            # Prefer system curl when no custom test session is provided
            if use_curl:
                curl_res = _curl_fetch(url, timeout=timeout)
                if curl_res is not None:
                    status, body = curl_res
                    last_status, last_body = status, body
                    if status in (200, 403, 404):
                        return status, body
                    if status in (429, 502, 503):
                        continue
                    return status, body

            try:
                resp = sess.get(url, timeout=timeout, allow_redirects=True)
                last_status, last_body = resp.status_code, resp.content
                if resp.status_code in (200, 403, 404):
                    return resp.status_code, resp.content
                if resp.status_code in (429, 502, 503):
                    continue
                return resp.status_code, resp.content
            except requests.RequestException as exc:
                last_exc = exc
                continue

        if round_idx < max_rounds - 1 and last_status in (429, 502, 503):
            wait_s = 4 * (round_idx + 1)
            if progress_callback:
                progress_callback(
                    5,
                    100,
                    f"AO3 limitou temporariamente (429). Aguardando {wait_s}s para tentar novamente...",
                )
            time.sleep(wait_s)

    if last_status:
        return last_status, last_body
    raise AO3Error(f"Erro de conexão ao acessar o AO3: {last_exc}")


def extract_metadata_from_epub(
    epub_source: bytes | str,
    work_id: str,
    epub_url: Optional[str] = None,
) -> AO3Metadata:
    """Extract AO3Metadata directly from an EPUB archive."""
    zip_arg = io.BytesIO(epub_source) if isinstance(epub_source, (bytes, bytearray)) else epub_source

    title = f"AO3 Work {work_id}"
    author = "Anônimo"
    language = "English"
    summary = ""
    fandoms: list[str] = []
    words = "?"
    chapters = "1/1"

    with zipfile.ZipFile(zip_arg, "r") as zf:
        names = zf.namelist()
        opf_path: Optional[str] = None

        if "META-INF/container.xml" in names:
            try:
                container = ET.fromstring(zf.read("META-INF/container.xml"))
                for rf in container.iter():
                    if rf.tag.endswith("rootfile") and "full-path" in rf.attrib:
                        opf_path = rf.attrib["full-path"]
                        break
            except ET.ParseError:
                pass

        if not opf_path:
            opf_path = next((n for n in names if n.lower().endswith(".opf")), None)

        if opf_path and opf_path in names:
            opf_soup = BeautifulSoup(zf.read(opf_path).decode("utf-8", errors="replace"), "xml")
            t_tag = opf_soup.find(re.compile(r"^(?:dc:)?title$", re.I))
            if t_tag and t_tag.get_text(strip=True):
                title = t_tag.get_text(strip=True)

            creators = [
                c.get_text(strip=True)
                for c in opf_soup.find_all(re.compile(r"^(?:dc:)?creator$", re.I))
                if c.get_text(strip=True)
            ]
            if creators:
                author = ", ".join(dict.fromkeys(creators))

            l_tag = opf_soup.find(re.compile(r"^(?:dc:)?language$", re.I))
            if l_tag and l_tag.get_text(strip=True):
                language = l_tag.get_text(strip=True)

            desc_tag = opf_soup.find(re.compile(r"^(?:dc:)?description$", re.I))
            if desc_tag and desc_tag.get_text(strip=True):
                summary = desc_tag.get_text("\n", strip=True)

            subjects = [
                s.get_text(strip=True)
                for s in opf_soup.find_all(re.compile(r"^(?:dc:)?subject$", re.I))
                if s.get_text(strip=True)
            ]
            if subjects:
                fandoms = subjects[:5]

        preface_candidates = [
            n for n in names
            if n.lower().endswith((".xhtml", ".html")) and ("preface" in n.lower() or "title" in n.lower())
        ]
        if not preface_candidates:
            preface_candidates = [n for n in sorted(names) if n.lower().endswith((".xhtml", ".html"))][:2]

        for p_name in preface_candidates:
            p_soup = BeautifulSoup(zf.read(p_name).decode("utf-8", errors="replace"), "lxml")
            text_blob = p_soup.get_text("\n", strip=True)
            if not summary:
                sum_el = p_soup.select_one("blockquote.userstuff")
                if sum_el:
                    summary = sum_el.get_text("\n", strip=True)
            m_words = re.search(r"Words:\s*([\d,]+)", text_blob, re.I)
            if m_words:
                words = m_words.group(1)
            m_chap = re.search(r"Chapters:\s*(\d+\s*/\s*(?:\d+|\?))", text_blob, re.I)
            if m_chap:
                chapters = m_chap.group(1).replace(" ", "")

    return AO3Metadata(
        work_id=work_id,
        url=f"{AO3_BASE_URL}/works/{work_id}",
        title=title,
        author=author,
        fandoms=fandoms,
        summary=summary,
        words=words,
        chapters=chapters,
        language=language,
        epub_url=epub_url,
    )


def parse_ao3_html_content(
    html_text: str,
    work_id: str = "0",
    fallback_title: str = "Fanfic AO3",
) -> tuple[AO3Metadata, list[dict]]:
    """Parse either a live AO3 work page or a downloaded AO3 .html export into metadata + chapters."""
    soup = BeautifulSoup(html_text, "lxml")

    # Title (works for both live AO3 page and AO3 Download->HTML export)
    title_el = (
        soup.select_one("h2.title.heading")
        or soup.select_one("div#preface h1")
        or soup.select_one("h1.heading")
        or soup.select_one("h2.title")
        or soup.select_one("h1")
    )
    title = _clean_text(title_el)
    if not title and soup.title:
        title = re.sub(r"\s*[-–|]\s*Archive of Our Own.*$", "", soup.title.get_text(strip=True))
    if not title:
        title = fallback_title

    # Author
    author_els = (
        soup.select("h3.byline.heading a[rel='author']")
        or soup.select("div.byline a[rel='author']")
        or soup.select("a[rel='author']")
    )
    authors = [_clean_text(a) for a in author_els if _clean_text(a)]
    if not authors:
        byline = soup.select_one("div.byline, h3.byline")
        if byline:
            by_txt = re.sub(r"^by\s+", "", _clean_text(byline), flags=re.I)
            if by_txt:
                authors = [by_txt]
    author = ", ".join(dict.fromkeys(authors)) if authors else "Anônimo"

    fandoms = [_clean_text(t) for t in soup.select("dd.fandom.tags a.tag") if _clean_text(t)]
    if not fandoms:
        for dt in soup.find_all(["dt", "strong", "b"]):
            if "fandom" in dt.get_text(strip=True).lower():
                dd = dt.find_next_sibling("dd")
                if dd:
                    fandoms = [_clean_text(dd)]
                    break

    summary_el = (
        soup.select_one("div.summary.module blockquote.userstuff")
        or soup.select_one("div#preface blockquote.userstuff")
        or soup.select_one("blockquote.userstuff")
    )
    summary = summary_el.get_text("\n", strip=True) if summary_el else ""

    words = _clean_text(soup.select_one("dd.words")) or "?"
    chapters_stat = _clean_text(soup.select_one("dd.chapters")) or ""
    language = _clean_text(soup.select_one("dd.language")) or "English"

    epub_link = soup.select_one("ul.download a[href$='.epub']") or soup.select_one(
        "li.download a[href*='.epub']"
    )
    epub_url = urljoin(AO3_BASE_URL, epub_link["href"]) if epub_link and epub_link.get("href") else None

    html_link = soup.select_one("ul.download a[href$='.html']") or soup.select_one(
        "li.download a[href*='.html']"
    )
    html_dl_url = urljoin(AO3_BASE_URL, html_link["href"]) if html_link and html_link.get("href") else None

    chapters: list[dict] = []

    # Case A: Live AO3 full-work page (<div id="chapters"><div class="chapter">)
    chapter_divs = soup.select("div#chapters div.chapter")
    if chapter_divs:
        for idx, ch_div in enumerate(chapter_divs, start=1):
            heading_el = ch_div.select_one("h3.title") or ch_div.select_one("h2.heading")
            ch_title = _clean_text(heading_el) or f"Chapter {idx}"
            body_el = ch_div.select_one("div.userstuff.module") or ch_div.select_one("div.userstuff")
            if body_el:
                for lm in body_el.select("h3.landmark.heading"):
                    lm.decompose()
                chapters.append({"title": ch_title, "html": "".join(str(c) for c in body_el.contents)})

    # Case B: AO3 Download->HTML export (<div id="chapters"> with <h2> + <div class="userstuff"> siblings)
    if not chapters:
        chapters_root = soup.select_one("div#chapters")
        if chapters_root:
            userstuffs = chapters_root.select("div.userstuff")
            if userstuffs:
                for idx, us in enumerate(userstuffs, start=1):
                    for lm in us.select("h3.landmark.heading"):
                        lm.decompose()
                    prev_h = us.find_previous(["h2", "h3"])
                    ch_title = _clean_text(prev_h) if prev_h and prev_h in chapters_root.descendants else f"Chapter {idx}"
                    if not ch_title:
                        ch_title = f"Chapter {idx}"
                    chapters.append({"title": ch_title, "html": "".join(str(c) for c in us.contents)})

    # Case C: Single-chapter AO3 page or generic HTML document
    if not chapters:
        single_body = (
            soup.select_one("div#chapters div.userstuff")
            or soup.select_one("div#chapters")
            or soup.select_one("div.userstuff")
            or soup.body
        )
        if single_body:
            for lm in single_body.select("h3.landmark.heading"):
                lm.decompose()
            inner_html = "".join(str(c) for c in single_body.contents).strip()
            if inner_html:
                chapters.append({"title": title, "html": inner_html})

    if not chapters_stat:
        chapters_stat = f"{len(chapters)}/{len(chapters)}" if chapters else "1/1"

    meta = AO3Metadata(
        work_id=work_id,
        url=f"{AO3_BASE_URL}/works/{work_id}",
        title=title,
        author=author,
        fandoms=fandoms,
        summary=summary,
        words=words,
        chapters=chapters_stat,
        language=language,
        epub_url=epub_url,
        html_download_url=html_dl_url,
    )
    return meta, chapters


def _clean_proxy_html(html_text: str) -> str:
    """Strip any injected Google Translate proxy toolbar/scripts if fetched via translate.goog."""
    if "translate.goog" not in html_text and "gt-nvframe" not in html_text:
        return html_text
    soup = BeautifulSoup(html_text, "lxml")
    for sel in ("#gt-nvframe", "script", "iframe[src*='translate.google']"):
        for el in soup.select(sel):
            el.decompose()
    return str(soup)


def _looks_like_work_html(html_text: str) -> bool:
    """Verify the fetched HTML actually contains AO3 work chapters/content rather than an error page."""
    if "This work is only available to registered users" in html_text:
        return True
    return ('id="chapters"' in html_text or "id='chapters'" in html_text) and (
        "userstuff" in html_text or "chapter" in html_text
    )


def _fetch_full_html_cached(
    work_id: str,
    session: Optional[requests.Session] = None,
    progress_callback: Optional[Callable[[int, int, str], None]] = None,
) -> str:
    """Fetch full-work AO3 HTML prioritizing /downloads/<id>/work.html, mirrors, and proxy fallback."""
    cached = _get_cache(_HTML_CACHE, work_id)
    if cached:
        return cached

    urls = [
        f"https://archiveofourown.org/downloads/{work_id}/work.html",
        f"https://archiveofourown.gay/downloads/{work_id}/work.html",
        f"https://archiveofourown.org/works/{work_id}?view_full_work=true&view_adult=true",
        f"https://archiveofourown.gay/works/{work_id}?view_full_work=true&view_adult=true",
        f"https://archiveofourown-org.translate.goog/downloads/{work_id}/work.html?_x_tr_sl=es&_x_tr_tl=en&_x_tr_hl=en&_x_tr_pto=wapp",
        f"https://archiveofourown-org.translate.goog/works/{work_id}?view_full_work=true&view_adult=true&_x_tr_sl=es&_x_tr_tl=en&_x_tr_hl=en&_x_tr_pto=wapp",
    ]

    primary_status = 0
    last_status = 0
    last_exc: Optional[Exception] = None
    use_curl = session is None and shutil.which("curl") is not None
    sess = session or _create_session()

    for round_idx in range(2):
        for url in urls:
            status = 0
            body = b""
            if use_curl:
                curl_res = _curl_fetch(url, timeout=45)
                if curl_res is not None:
                    status, body = curl_res
            if status == 0:
                try:
                    resp = sess.get(url, timeout=45, allow_redirects=True)
                    status, body = resp.status_code, resp.content
                except requests.RequestException as exc:
                    last_exc = exc
                    continue

            is_primary = "translate.goog" not in url
            if is_primary and status:
                primary_status = status
            last_status = primary_status or status

            if status == 200 and body:
                decoded = body.decode("utf-8", errors="replace")
                if "This work is only available to registered users" in decoded:
                    raise AO3Error(
                        "Esta fanfic é restrita apenas para usuários logados no AO3. "
                        "Baixe o HTML ou EPUB logado no navegador e envie pela aba 'Enviar EPUB, PDF ou HTML'."
                    )
                if _looks_like_work_html(decoded):
                    cleaned = _clean_proxy_html(decoded)
                    _set_cache(_HTML_CACHE, work_id, cleaned)
                    return cleaned
                continue
            if status in (400, 403, 404):
                continue

        if round_idx == 0 and last_status in (429, 502, 503):
            wait_s = 4
            if progress_callback:
                progress_callback(
                    5,
                    100,
                    f"AO3 limitou temporariamente (429). Aguardando {wait_s}s para tentar via espelho...",
                )
            time.sleep(wait_s)

    if last_status == 404:
        raise AO3Error("Fanfic não encontrada no AO3 (erro 404).")
    if last_status == 403:
        raise AO3Error("Acesso negado pelo AO3 (403). A obra pode ser restrita a usuários logados.")
    if last_status == 429:
        raise AO3Error(
            "O AO3 limitou temporariamente as requisições do seu IP (erro 429). "
            "Baixe o arquivo HTML (Download -> HTML) pelo navegador e envie na aba 'Enviar EPUB, PDF ou HTML'."
        )
    if last_status >= 400:
        raise AO3Error(f"Erro HTTP {last_status} ao acessar o AO3.")
    raise AO3Error(f"Erro de conexão ao acessar o AO3: {last_exc}")


def fetch_work_metadata(url_or_id: str, session: Optional[requests.Session] = None) -> AO3Metadata:
    """Fetch metadata for an AO3 work using full HTML page (cached for instant translation)."""
    work_id = extract_work_id(url_or_id)
    cached_meta = _get_cache(_METADATA_CACHE, work_id)
    if cached_meta:
        return cached_meta

    html_text = _fetch_full_html_cached(work_id, session=session)
    meta, _ = parse_ao3_html_content(html_text, work_id=work_id)
    _set_cache(_METADATA_CACHE, work_id, meta)
    return meta


def download_ao3_epub(
    url_or_id: str,
    dest_path: str,
    progress_callback: Optional[Callable[[int, int, str], None]] = None,
    session: Optional[requests.Session] = None,
) -> AO3Metadata:
    """Fetch an AO3 work and produce a valid local EPUB, preferring HTML when EPUB download is down."""
    work_id = extract_work_id(url_or_id)

    cached_epub = _get_cache(_EPUB_CACHE, work_id)
    if cached_epub:
        with open(dest_path, "wb") as fh:
            fh.write(cached_epub)
        return extract_metadata_from_epub(cached_epub, work_id)

    if progress_callback:
        progress_callback(4, 100, "Buscando fanfic no AO3...")

    # If a test injects a custom session that only serves direct EPUB, try direct EPUB seamlessly
    html_text: Optional[str] = None
    try:
        html_text = _fetch_full_html_cached(
            work_id, session=session, progress_callback=progress_callback
        )
    except AO3Error as html_err:
        # Fallback: try direct EPUB URLs before giving up
        direct_urls = [f"{host}/downloads/{work_id}/work.epub" for host in AO3_HOSTS]
        status, body = _fetch_url_with_retry(
            session, direct_urls, timeout=45, max_rounds=1, progress_callback=progress_callback
        )
        if status == 200 and len(body) > 200 and zipfile.is_zipfile(io.BytesIO(body)):
            _set_cache(_EPUB_CACHE, work_id, body)
            with open(dest_path, "wb") as fh:
                fh.write(body)
            return extract_metadata_from_epub(body, work_id)
        raise html_err

    meta, chapters = parse_ao3_html_content(html_text, work_id=work_id)
    _set_cache(_METADATA_CACHE, work_id, meta)

    # Try official EPUB link if listed in the page (optional; never fails if EPUB endpoint is down)
    if meta.epub_url:
        if progress_callback:
            progress_callback(8, 100, f"Baixando '{meta.title}'...")
        try:
            status, body = _fetch_url_with_retry(
                session, [meta.epub_url], timeout=35, max_rounds=1
            )
            if status == 200 and len(body) > 200 and zipfile.is_zipfile(io.BytesIO(body)):
                _set_cache(_EPUB_CACHE, work_id, body)
                with open(dest_path, "wb") as fh:
                    fh.write(body)
                return meta
        except AO3Error:
            pass

    # Build clean EPUB directly from the HTML chapters (works even when AO3 EPUB downloads are down)
    if not chapters:
        raise AO3Error("Não foi possível extrair os capítulos da fanfic no AO3.")

    if progress_callback:
        progress_callback(10, 100, f"Montando EPUB a partir do HTML de '{meta.title}'...")

    from core.epub_processor import build_epub

    build_epub(
        output_path=dest_path,
        title=meta.title,
        author=meta.author,
        language="en",
        chapters=chapters,
        summary=meta.summary,
    )

    if not os.path.exists(dest_path) or not zipfile.is_zipfile(dest_path):
        raise AO3Error("Falha ao gerar arquivo EPUB a partir da fanfic.")

    with open(dest_path, "rb") as fh:
        _set_cache(_EPUB_CACHE, work_id, fh.read())

    return meta
