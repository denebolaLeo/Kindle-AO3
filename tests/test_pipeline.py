"""Automated tests for Kindle-AO3 Translator."""

from __future__ import annotations

import io
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile

import requests
from bs4 import BeautifulSoup

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

import app as web_app
from core import ao3_downloader
from core.ao3_downloader import AO3Error, download_ao3_epub, extract_metadata_from_epub, extract_work_id
from core.epub_processor import (
    build_epub,
    convert_epub_to_pdf,
    convert_html_to_epub,
    convert_pdf_to_epub,
    translate_epub,
)
from core.translator import (
    TranslationEngine,
    TranslationError,
    decode_inline_html,
    encode_inline_html,
)


def make_minimal_text_pdf(lines: list[str]) -> bytes:
    """Create a valid minimal PDF containing extractable text for pdftotext."""
    escaped_ops = ["BT", "/F1 12 Tf", "72 740 Td", "16 TL"]
    for idx, line in enumerate(lines):
        safe = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        if idx == 0:
            escaped_ops.append(f"({safe}) Tj")
        else:
            escaped_ops.append(f"T* ({safe}) Tj")
    escaped_ops.append("ET")
    stream_data = "\n".join(escaped_ops).encode("latin-1")

    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>\nendobj\n",
        (
            f"4 0 obj\n<< /Length {len(stream_data)} >>\nstream\n".encode("ascii")
            + stream_data
            + b"\nendstream\nendobj\n"
        ),
        b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
    ]

    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(out))
        out.extend(obj)

    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))

    out.extend(
        (
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref_pos}\n%%EOF\n"
        ).encode("ascii")
    )
    return bytes(out)


class TestKindleAO3Pipeline(unittest.TestCase):
    def test_extract_work_id(self) -> None:
        self.assertEqual(extract_work_id("https://archiveofourown.org/works/12345678"), "12345678")
        self.assertEqual(
            extract_work_id("https://archiveofourown.org/works/998877/chapters/112233?view_adult=true"),
            "998877",
        )
        self.assertEqual(
            extract_work_id("https://archiveofourown.org/collections/favorites/works/54321"),
            "54321",
        )
        self.assertEqual(extract_work_id("424242"), "424242")
        with self.assertRaises(AO3Error):
            extract_work_id("https://example.com/not-ao3")

    def test_inline_html_preservation(self) -> None:
        soup = BeautifulSoup(
            '<p>She whispered <em>softly</em> and held <strong>his hand</strong>.</p>',
            "lxml",
        )
        p_tag = soup.find("p")
        encoded, tokens = encode_inline_html(p_tag)
        self.assertIn("⟪0⟫softly⟪/0⟫", encoded)
        self.assertIn("⟪1⟫his hand⟪/1⟫", encoded)

        simulated_pt = encoded.replace("She whispered", "Ela sussurrou").replace("softly", "suavemente").replace(
            "and held", "e segurou"
        ).replace("his hand", "a mão dele")
        restored = decode_inline_html(simulated_pt, tokens)
        self.assertIn("<em>suavemente</em>", restored)
        self.assertIn("<strong>a mão dele</strong>", restored)

    def test_epub_build_and_translate_monolingual_and_bilingual(self) -> None:
        def mock_translate(items: list[str]) -> list[str]:
            return [f"[PT] {item}" for item in items]

        with tempfile.TemporaryDirectory() as tmpdir:
            src_epub = os.path.join(tmpdir, "src.epub")
            out_epub = os.path.join(tmpdir, "out.epub")
            out_bi = os.path.join(tmpdir, "out_bi.epub")

            chapters = [
                {
                    "title": "Chapter 1: The Beginning",
                    "html": (
                        '<p>It was a <em>dark</em> and stormy night.</p>'
                        '<blockquote>"Stay here," he said.</blockquote>'
                        "<p>* * *</p>"
                        "<p>Morning came <strong>fast</strong>.</p>"
                    ),
                }
            ]
            build_epub(
                output_path=src_epub,
                title="Test Fanfic",
                author="Author Name",
                language="en",
                chapters=chapters,
                summary="A short summary.",
            )

            engine = TranslationEngine(
                engine="google",
                target_lang="pt-BR",
                bilingual=False,
                custom_translator=mock_translate,
            )
            title, author = translate_epub(src_epub, out_epub, engine)
            self.assertEqual(title, "Test Fanfic")
            self.assertEqual(author, "Author Name")

            with zipfile.ZipFile(out_epub, "r") as zf:
                infos = zf.infolist()
                self.assertEqual(infos[0].filename, "mimetype")
                self.assertEqual(infos[0].compress_type, zipfile.ZIP_STORED)

                opf_text = zf.read("OEBPS/content.opf").decode("utf-8")
                self.assertIn("<dc:language>pt-BR</dc:language>", opf_text)

                ch_text = zf.read("OEBPS/chapter_001.xhtml").decode("utf-8")
                self.assertIn("[PT] It was a <em>dark</em>", ch_text)
                self.assertIn("<strong>fast</strong>", ch_text)
                self.assertIn("<p>* * *</p>", ch_text)

                ncx_text = zf.read("OEBPS/toc.ncx").decode("utf-8")
                self.assertIn("[PT] Chapter 1: The Beginning", ncx_text)

            # Bilingual mode check
            bi_engine = TranslationEngine(
                engine="google",
                target_lang="pt-BR",
                bilingual=True,
                custom_translator=mock_translate,
            )
            translate_epub(src_epub, out_bi, bi_engine)
            with zipfile.ZipFile(out_bi, "r") as zf:
                ch_bi = zf.read("OEBPS/chapter_001.xhtml").decode("utf-8")
                self.assertIn("kindle-ao3-original", ch_bi)
                self.assertIn("[PT] It was a <em>dark</em>", ch_bi)

    def test_pdf_to_translated_epub(self) -> None:
        def mock_translate(items: list[str]) -> list[str]:
            return [f"[PT] {item}" for item in items]

        with tempfile.TemporaryDirectory() as tmpdir:
            pdf_path = os.path.join(tmpdir, "story.pdf")
            mid_epub = os.path.join(tmpdir, "mid.epub")
            out_epub = os.path.join(tmpdir, "out.epub")

            pdf_bytes = make_minimal_text_pdf(
                [
                    "Chapter 1",
                    "Hello world from a PDF document.",
                    "This is the second line of the story.",
                ]
            )
            with open(pdf_path, "wb") as fh:
                fh.write(pdf_bytes)

            convert_pdf_to_epub(pdf_path, mid_epub, title="PDF Story")
            self.assertTrue(zipfile.is_zipfile(mid_epub))

            engine = TranslationEngine(
                engine="google",
                target_lang="pt-BR",
                custom_translator=mock_translate,
            )
            translate_epub(mid_epub, out_epub, engine)
            with zipfile.ZipFile(out_epub, "r") as zf:
                ch = zf.read("OEBPS/chapter_001.xhtml").decode("utf-8")
                self.assertIn("[PT]", ch)
                self.assertIn("Hello world from a PDF document.", ch)

    def test_extract_metadata_from_epub_and_429_html_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            sample_epub = os.path.join(tmpdir, "work.epub")
            build_epub(
                output_path=sample_epub,
                title="Mirror Test Fic",
                author="FicAuthor",
                language="en",
                chapters=[{"title": "Ch 1", "html": "<p>Words: 1,234 Chapters: 2/2</p><p>Story.</p>"}],
                summary="Summary from EPUB.",
            )
            with open(sample_epub, "rb") as fh:
                epub_bytes = fh.read()

            meta = extract_metadata_from_epub(epub_bytes, work_id="777888")
            self.assertEqual(meta.title, "Mirror Test Fic")
            self.assertEqual(meta.author, "FicAuthor")
            self.assertEqual(meta.work_id, "777888")

            ao3_html = (
                "<html><body>"
                "<h2 class='title heading'>Mirror Test Fic</h2>"
                "<h3 class='byline heading'><a rel='author'>FicAuthor</a></h3>"
                "<ul class='download'><li><a href='/downloads/777888/Mirror_Test_Fic.epub'>EPUB</a></li></ul>"
                "<div id='chapters'><div class='chapter'>"
                "<h3 class='title'>Chapter 1</h3>"
                "<div class='userstuff module'><p>Story from HTML fallback.</p></div>"
                "</div></div>"
                "</body></html>"
            ).encode("utf-8")

            class FakeResp:
                def __init__(self, status_code: int, content: bytes = b"") -> None:
                    self.status_code = status_code
                    self.content = content
                    self.headers = {}

            class FakeSession:
                def __init__(self) -> None:
                    self.calls: list[str] = []
                    self.headers = {}
                    self.cookies = requests.cookies.RequestsCookieJar()

                def get(self, url: str, **_kwargs):
                    self.calls.append(url)
                    if url.endswith(".epub"):
                        return FakeResp(503)  # Simulate AO3 EPUB download down
                    if "archiveofourown.org" in url:
                        return FakeResp(429)
                    return FakeResp(200, content=ao3_html)

            ao3_downloader._EPUB_CACHE.clear()
            ao3_downloader._HTML_CACHE.clear()
            ao3_downloader._METADATA_CACHE.clear()
            fake_sess = FakeSession()
            try:
                dest = os.path.join(tmpdir, "downloaded.epub")
                dl_meta = download_ao3_epub(
                    "https://archiveofourown.org/works/777888", dest, session=fake_sess
                )
                self.assertEqual(dl_meta.title, "Mirror Test Fic")
                self.assertTrue(any("archiveofourown.gay" in c for c in fake_sess.calls))
                self.assertTrue(zipfile.is_zipfile(dest))
                with zipfile.ZipFile(dest, "r") as zf:
                    ch1 = zf.read("OEBPS/chapter_001.xhtml").decode("utf-8")
                    self.assertIn("Story from HTML fallback.", ch1)
            finally:
                ao3_downloader._EPUB_CACHE.clear()
                ao3_downloader._HTML_CACHE.clear()
                ao3_downloader._METADATA_CACHE.clear()

    def test_html_upload_conversion_and_translation(self) -> None:
        def mock_translate(items: list[str]) -> list[str]:
            return [f"[PT] {item}" for item in items]

        ao3_download_html = """<!DOCTYPE html>
<html>
<head><title>AO3 Download HTML</title></head>
<body>
<div id="preface">
  <h1>Ocean Winds</h1>
  <div class="byline">by <a>SeaWriter</a></div>
  <blockquote class="userstuff"><p>Summary text.</p></blockquote>
</div>
<div id="chapters">
  <h2>Chapter 1: Departure</h2>
  <div class="userstuff"><p>The ship sailed at <em>dawn</em>.</p></div>
  <h2>Chapter 2: Arrival</h2>
  <div class="userstuff"><p>Land appeared ahead.</p></div>
</div>
</body>
</html>"""
        with tempfile.TemporaryDirectory() as tmpdir:
            html_path = os.path.join(tmpdir, "Ocean_Winds.html")
            mid_epub = os.path.join(tmpdir, "mid.epub")
            out_epub = os.path.join(tmpdir, "out.epub")
            with open(html_path, "w", encoding="utf-8") as fh:
                fh.write(ao3_download_html)

            title, author = convert_html_to_epub(html_path, mid_epub)
            self.assertEqual(title, "Ocean Winds")
            self.assertEqual(author, "SeaWriter")

            engine = TranslationEngine(
                engine="google",
                target_lang="pt-BR",
                custom_translator=mock_translate,
            )
            translate_epub(mid_epub, out_epub, engine)
            with zipfile.ZipFile(out_epub, "r") as zf:
                ch1 = zf.read("OEBPS/chapter_001.xhtml").decode("utf-8")
                ch2 = zf.read("OEBPS/chapter_002.xhtml").decode("utf-8")
                self.assertIn("<em>dawn</em>", ch1)
                self.assertIn("[PT]", ch1)
                self.assertIn("Land appeared ahead.", ch2)

    def test_google_batch_numeric_markers_and_endpoint_rotation_on_429(self) -> None:
        engine = TranslationEngine(engine="google", target_lang="pt-BR")

        class FakeGoogleResp:
            def __init__(self, status_code: int, payload=None, text: str = "") -> None:
                self.status_code = status_code
                self._payload = payload
                self.text = text

            def json(self):
                return self._payload

            def raise_for_status(self) -> None:
                if self.status_code >= 400:
                    raise requests.HTTPError(f"HTTP {self.status_code}")

        called_urls: list[str] = []

        class FakeGoogleSession:
            def get(self, url: str, params=None, timeout=25):
                called_urls.append(url)
                if "translate.google.com/m" in url:
                    return FakeGoogleResp(429)
                q = params["q"]
                translated = (
                    q.replace("First sentence.", "Primeira frase.")
                    .replace("Second sentence.", "Segunda frase.")
                    .replace("Third sentence.", "Terceira frase.")
                )
                return FakeGoogleResp(200, text=f'<div class="result-container">{translated}</div>')

            def post(self, url: str, params=None, data=None, timeout=25):
                called_urls.append(url)
                return FakeGoogleResp(429)

        fake_sess = FakeGoogleSession()
        engine._get_session = lambda: fake_sess
        engine._channel_cursor = 0
        out = engine.translate_texts(["First sentence.", "Second sentence.", "Third sentence."])
        self.assertEqual(out, ["Primeira frase.", "Segunda frase.", "Terceira frase."])
        self.assertTrue(any("translate.google.com/m" in u for u in called_urls))
        self.assertTrue(any("translate.google.com.br/m" in u for u in called_urls))
        self.assertIn("mobile_com", engine._channel_cooldown_until)

    def test_google_batch_zero_network_recursion_when_marker_dropped(self) -> None:
        engine = TranslationEngine(engine="google", target_lang="pt-BR")
        request_count = 0

        class FakeResp:
            status_code = 200
            text = (
                '<div class="result-container">'
                '(1000) Primeira linha.\n\nSegunda linha sem marcador.\n\n(1002) Terceira linha.'
                "</div>"
            )

            def raise_for_status(self) -> None:
                pass

        class FakeSess:
            def get(self, url: str, params=None, timeout=25):
                nonlocal request_count
                request_count += 1
                return FakeResp()

            def post(self, url: str, params=None, data=None, timeout=25):
                nonlocal request_count
                request_count += 1
                return FakeResp()

        engine._get_session = lambda: FakeSess()
        out = engine.translate_texts(["First line.", "Second line.", "Third line."])
        self.assertEqual(request_count, 1)
        self.assertEqual(out, ["Primeira linha.", "Segunda linha sem marcador.", "Terceira linha."])

    def test_epub_to_pdf_conversion(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            epub_path = os.path.join(tmpdir, "fic.epub")
            pdf_path = os.path.join(tmpdir, "fic.pdf")
            build_epub(
                output_path=epub_path,
                title="História em Português",
                author="Autora",
                language="pt-BR",
                chapters=[
                    {
                        "title": "Capítulo 1: O Começo",
                        "html": (
                            "<p>Era uma <em>noite</em> chuvosa &amp; tranquila.</p>"
                            "<blockquote>Uma citação especial.</blockquote>"
                        ),
                    }
                ],
            )
            convert_epub_to_pdf(epub_path, pdf_path, title="História em Português", author="Autora")
            self.assertTrue(os.path.isfile(pdf_path))
            with open(pdf_path, "rb") as fh:
                self.assertTrue(fh.read(5).startswith(b"%PDF-"))
            extracted = subprocess.check_output(["pdftotext", pdf_path, "-"], text=True)
            self.assertIn("História em Português", extracted)
            self.assertIn("Capítulo 1: O Começo", extracted)
            self.assertIn("Era uma noite chuvosa & tranquila.", extracted)

    def test_gemini_key_formats_and_removed_openai(self) -> None:
        with self.assertRaises(TranslationError):
            TranslationEngine(engine="openai", api_key="sk-test")

        aq_engine = TranslationEngine(engine="gemini", api_key="AQ.testkey123")
        aq_urls = aq_engine._gemini_endpoint_urls("gemini-2.5-flash")
        self.assertTrue(aq_urls[0].startswith("https://aiplatform.googleapis.com/"))

        aiza_engine = TranslationEngine(engine="gemini", api_key="AIzaSyTest123")
        aiza_urls = aiza_engine._gemini_endpoint_urls("gemini-2.5-flash")
        self.assertTrue(aiza_urls[0].startswith("https://generativelanguage.googleapis.com/"))

    def test_http_server_endpoints(self) -> None:
        server = web_app.create_server("127.0.0.1", 0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        orig_translate_texts = TranslationEngine.translate_texts
        TranslationEngine.translate_texts = lambda self, texts, progress_callback=None: [
            f"[PT] {t}" for t in texts
        ]

        try:
            base = f"http://127.0.0.1:{port}"
            r_home = requests.get(f"{base}/", timeout=5)
            self.assertEqual(r_home.status_code, 200)
            self.assertIn("Archive of Our Own", r_home.text)
            self.assertIn("output-format", r_home.text)
            self.assertNotIn("OpenAI", r_home.text)

            r_cfg = requests.get(f"{base}/api/config", timeout=5)
            self.assertEqual(r_cfg.status_code, 200)
            self.assertTrue(r_cfg.json().get("has_gemini_key"))

            r_css = requests.get(f"{base}/styles.css", timeout=5)
            self.assertEqual(r_css.status_code, 200)

            with tempfile.TemporaryDirectory() as tmpdir:
                sample_epub = os.path.join(tmpdir, "sample.epub")
                build_epub(
                    output_path=sample_epub,
                    title="HTTP Test Fic",
                    author="Tester",
                    language="en",
                    chapters=[{"title": "One", "html": "<p>First paragraph.</p>"}],
                )
                with open(sample_epub, "rb") as fh:
                    r_up = requests.post(
                        f"{base}/api/translate/upload",
                        files={"file": ("sample.epub", fh, "application/epub+zip")},
                        data={"engine": "google", "target_lang": "pt-BR"},
                        timeout=10,
                    )
                self.assertEqual(r_up.status_code, 202)
                job_id = r_up.json()["job_id"]

                status_data = {}
                for _ in range(30):
                    r_job = requests.get(f"{base}/api/job/{job_id}", timeout=5)
                    self.assertEqual(r_job.status_code, 200)
                    status_data = r_job.json()
                    if status_data["status"] in ("done", "error"):
                        break
                    time.sleep(0.1)

                self.assertEqual(status_data.get("status"), "done")
                r_dl = requests.get(f"{base}/api/download/{job_id}", timeout=10)
                self.assertEqual(r_dl.status_code, 200)
                self.assertEqual(r_dl.headers.get("Content-Type"), "application/epub+zip")
                with zipfile.ZipFile(io.BytesIO(r_dl.content), "r") as zf:
                    ch_html = zf.read("OEBPS/chapter_001.xhtml").decode("utf-8")
                    self.assertIn("[PT] First paragraph.", ch_html)

                # Test PDF upload through HTTP endpoint
                sample_pdf = os.path.join(tmpdir, "upload.pdf")
                with open(sample_pdf, "wb") as fh:
                    fh.write(make_minimal_text_pdf(["Chapter 1", "Uploaded PDF story line."]))
                with open(sample_pdf, "rb") as fh:
                    r_pdf = requests.post(
                        f"{base}/api/translate/upload",
                        files={"file": ("upload.pdf", fh, "application/pdf")},
                        data={"engine": "google", "target_lang": "pt-BR"},
                        timeout=10,
                    )
                self.assertEqual(r_pdf.status_code, 202)
                pdf_job_id = r_pdf.json()["job_id"]
                pdf_status = {}
                for _ in range(30):
                    pdf_status = requests.get(f"{base}/api/job/{pdf_job_id}", timeout=5).json()
                    if pdf_status["status"] in ("done", "error"):
                        break
                    time.sleep(0.1)
                self.assertEqual(pdf_status.get("status"), "done")

                # Test HTML upload through HTTP endpoint
                sample_html = os.path.join(tmpdir, "upload.html")
                with open(sample_html, "w", encoding="utf-8") as fh:
                    fh.write("<html><body><h1>Title</h1><div id='chapters'><div class='userstuff'><p>HTML line.</p></div></div></body></html>")
                with open(sample_html, "rb") as fh:
                    r_html = requests.post(
                        f"{base}/api/translate/upload",
                        files={"file": ("upload.html", fh, "text/html")},
                        data={"engine": "google", "target_lang": "pt-BR", "output_format": "pdf"},
                        timeout=10,
                    )
                self.assertEqual(r_html.status_code, 202)
                html_job_id = r_html.json()["job_id"]
                html_status = {}
                for _ in range(30):
                    html_status = requests.get(f"{base}/api/job/{html_job_id}", timeout=5).json()
                    if html_status["status"] in ("done", "error"):
                        break
                    time.sleep(0.1)
                self.assertEqual(html_status.get("status"), "done")
                self.assertEqual(html_status.get("output_format"), "pdf")

                r_dl_pdf = requests.get(f"{base}/api/download/{html_job_id}?format=pdf", timeout=10)
                self.assertEqual(r_dl_pdf.status_code, 200)
                self.assertEqual(r_dl_pdf.headers.get("Content-Type"), "application/pdf")
                self.assertTrue(r_dl_pdf.content.startswith(b"%PDF-"))

                r_dl_alt_epub = requests.get(f"{base}/api/download/{html_job_id}?format=epub", timeout=10)
                self.assertEqual(r_dl_alt_epub.status_code, 200)
                self.assertEqual(r_dl_alt_epub.headers.get("Content-Type"), "application/epub+zip")
                self.assertTrue(zipfile.is_zipfile(io.BytesIO(r_dl_alt_epub.content)))
        finally:
            TranslationEngine.translate_texts = orig_translate_texts
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)

