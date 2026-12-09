"""Kindle-AO3 Translator local web application server."""

from __future__ import annotations

import email.parser
import email.policy
import json
import mimetypes
import os
import re
import shutil
import tempfile
import threading
import time
import unicodedata
import uuid
from dataclasses import asdict, dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional
from urllib.parse import parse_qs, quote, unquote, urlparse

from core.ao3_downloader import AO3Error, download_ao3_epub, fetch_work_metadata
from core.epub_processor import (
    EPUBError,
    convert_epub_to_pdf,
    convert_html_to_epub,
    convert_pdf_to_epub,
    translate_epub,
)
from core.translator import TranslationEngine, TranslationError


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
JOBS_ROOT = os.path.join(tempfile.gettempdir(), "kindle_ao3_jobs")
os.makedirs(JOBS_ROOT, exist_ok=True)


def _load_dotenv(env_path: str) -> None:
    """Load key=value pairs from .env without overriding existing environment variables."""
    if not os.path.isfile(env_path):
        return
    with open(env_path, "r", encoding="utf-8") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip()
            val = val.strip().strip("'\"")
            if key and key not in os.environ:
                os.environ[key] = val


_load_dotenv(os.path.join(BASE_DIR, ".env"))


def _resolve_engine_cfg(raw_cfg: dict[str, Any]) -> dict[str, Any]:
    engine = (raw_cfg.get("engine") or "google").strip().lower()
    api_key = (raw_cfg.get("api_key") or "").strip()
    if engine == "gemini" and not api_key:
        api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    return {
        "engine": engine,
        "source_lang": raw_cfg.get("source_lang", "auto"),
        "target_lang": raw_cfg.get("target_lang", "pt-BR"),
        "api_key": api_key,
        "model": raw_cfg.get("model", ""),
        "bilingual": bool(raw_cfg.get("bilingual", False)),
    }

MAX_UPLOAD_BYTES = 80 * 1024 * 1024  # 80 MB


@dataclass
class JobState:
    job_id: str
    status: str = "queued"  # queued | running | done | error
    progress: int = 0
    current_step: str = "Na fila..."
    title: str = ""
    author: str = ""
    error: str = ""
    output_format: str = "epub"  # epub | pdf
    output_path: str = ""
    pdf_path: str = ""
    download_filename: str = ""
    work_dir: str = ""
    created_at: float = field(default_factory=time.time)

    def to_public_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("output_path", None)
        data.pop("pdf_path", None)
        data.pop("work_dir", None)
        return data


JOBS: dict[str, JobState] = {}
JOBS_LOCK = threading.Lock()
PDF_GEN_LOCK = threading.Lock()


def sanitize_filename(name: str, suffix: str = "_PT-BR.epub") -> str:
    """Create a clean filename safe for Kindle and filesystems."""
    base = re.sub(r"[\\/:*?\"<>|\r\n]+", "_", (name or "fanfic").strip())
    base = re.sub(r"\s+", " ", base).strip(" ._")
    if not base:
        base = "fanfic"
    if len(base) > 90:
        base = base[:90].rstrip()
    return f"{base}{suffix}"


def ascii_fallback_filename(filename: str) -> str:
    normalized = unicodedata.normalize("NFKD", filename).encode("ascii", "ignore").decode("ascii")
    cleaned = re.sub(r"[^A-Za-z0-9._ -]+", "_", normalized).strip()
    return cleaned or "traduzido.epub"


def cleanup_old_jobs(max_age_seconds: int = 7200) -> None:
    now = time.time()
    to_remove: list[tuple[str, str]] = []
    with JOBS_LOCK:
        for jid, job in list(JOBS.items()):
            if now - job.created_at > max_age_seconds and job.status in ("done", "error"):
                to_remove.append((jid, job.work_dir))
                del JOBS[jid]
    for _, work_dir in to_remove:
        if work_dir and os.path.isdir(work_dir):
            shutil.rmtree(work_dir, ignore_errors=True)


def _update_job(job_id: str, **kwargs: Any) -> None:
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            return
        for key, value in kwargs.items():
            setattr(job, key, value)


def _finalize_job_outputs(
    job_id: str,
    out_epub: str,
    title: str,
    author: str,
    output_format: str,
    work_dir: str,
) -> None:
    fmt = "pdf" if output_format == "pdf" else "epub"
    pdf_path = ""
    if fmt == "pdf":
        _update_job(job_id, progress=99, current_step="Gerando PDF formatado para leitura...")
        pdf_path = os.path.join(work_dir, "translated.pdf")
        convert_epub_to_pdf(out_epub, pdf_path, title=title, author=author)

    dl_name = sanitize_filename(title, f"_PT-BR.{fmt}")
    _update_job(
        job_id,
        status="done",
        progress=100,
        title=title,
        author=author,
        current_step=f"Pronto para baixar ({fmt.upper()})!",
        output_format=fmt,
        output_path=out_epub,
        pdf_path=pdf_path,
        download_filename=dl_name,
    )


def _run_ao3_job(
    job_id: str,
    url: str,
    engine_cfg: dict[str, Any],
    output_format: str = "epub",
) -> None:
    with JOBS_LOCK:
        job = JOBS[job_id]
        work_dir = job.work_dir

    try:
        _update_job(job_id, status="running", progress=1, current_step="Conectando ao AO3...")
        translator = TranslationEngine(
            engine=engine_cfg.get("engine", "google"),
            source_lang=engine_cfg.get("source_lang", "auto"),
            target_lang=engine_cfg.get("target_lang", "pt-BR"),
            api_key=engine_cfg.get("api_key", ""),
            model=engine_cfg.get("model", ""),
            bilingual=bool(engine_cfg.get("bilingual", False)),
        )

        orig_epub = os.path.join(work_dir, "original.epub")
        out_epub = os.path.join(work_dir, "translated.epub")

        def progress_cb(done: int, total: int, message: str) -> None:
            pct = max(0, min(98, int((done / max(1, total)) * 98)))
            _update_job(job_id, progress=pct, current_step=message)

        meta = download_ao3_epub(url, orig_epub, progress_callback=progress_cb)
        _update_job(job_id, title=meta.title, author=meta.author)

        translate_epub(orig_epub, out_epub, translator, progress_callback=progress_cb)
        _finalize_job_outputs(job_id, out_epub, meta.title, meta.author, output_format, work_dir)
    except (AO3Error, EPUBError, TranslationError) as exc:
        _update_job(job_id, status="error", error=str(exc), current_step="Erro durante o processamento.")
    except Exception as exc:
        _update_job(
            job_id,
            status="error",
            error=f"Erro inesperado: {exc}",
            current_step="Erro inesperado.",
        )


def _run_upload_job(
    job_id: str,
    input_path: str,
    original_filename: str,
    engine_cfg: dict[str, Any],
    output_format: str = "epub",
) -> None:
    with JOBS_LOCK:
        job = JOBS[job_id]
        work_dir = job.work_dir

    try:
        _update_job(job_id, status="running", progress=2, current_step="Preparando arquivo enviado...")
        translator = TranslationEngine(
            engine=engine_cfg.get("engine", "google"),
            source_lang=engine_cfg.get("source_lang", "auto"),
            target_lang=engine_cfg.get("target_lang", "pt-BR"),
            api_key=engine_cfg.get("api_key", ""),
            model=engine_cfg.get("model", ""),
            bilingual=bool(engine_cfg.get("bilingual", False)),
        )

        ext = os.path.splitext(original_filename)[1].lower()
        base_name = os.path.splitext(original_filename)[0] or "Documento"
        epub_to_translate = input_path

        if ext == ".pdf":
            _update_job(job_id, progress=8, current_step="Extraindo texto do PDF e montando estrutura EPUB...")
            epub_to_translate = os.path.join(work_dir, "converted.epub")
            convert_pdf_to_epub(input_path, epub_to_translate, title=base_name)
        elif ext in (".html", ".htm"):
            _update_job(job_id, progress=8, current_step="Convertendo HTML do AO3 para estrutura EPUB...")
            epub_to_translate = os.path.join(work_dir, "converted.epub")
            convert_html_to_epub(input_path, epub_to_translate, title=base_name)
        elif ext != ".epub":
            raise EPUBError("Formato não suportado. Envie um arquivo .epub, .pdf ou .html.")

        out_epub = os.path.join(work_dir, "translated.epub")

        def progress_cb(done: int, total: int, message: str) -> None:
            pct = max(0, min(98, int((done / max(1, total)) * 98)))
            _update_job(job_id, progress=pct, current_step=message)

        title, author = translate_epub(
            epub_to_translate, out_epub, translator, progress_callback=progress_cb
        )
        final_title = title if title and title != "Livro Traduzido" else base_name
        _finalize_job_outputs(job_id, out_epub, final_title, author, output_format, work_dir)
    except (EPUBError, TranslationError) as exc:
        _update_job(job_id, status="error", error=str(exc), current_step="Erro durante o processamento.")
    except Exception as exc:
        _update_job(
            job_id,
            status="error",
            error=f"Erro inesperado: {exc}",
            current_step="Erro inesperado.",
        )


def parse_multipart_form(content_type: str, body: bytes) -> tuple[dict[str, str], Optional[tuple[str, bytes]]]:
    """Parse multipart/form-data cleanly using stdlib email.parser."""
    header_bytes = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8")
    msg = email.parser.BytesParser(policy=email.policy.default).parsebytes(header_bytes + body)

    fields: dict[str, str] = {}
    uploaded_file: Optional[tuple[str, bytes]] = None

    if not msg.is_multipart():
        return fields, uploaded_file

    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        filename = part.get_filename()
        payload = part.get_payload(decode=True) or b""
        if filename:
            uploaded_file = (os.path.basename(filename), payload)
        elif name:
            charset = part.get_content_charset() or "utf-8"
            fields[name] = payload.decode(charset, errors="replace")

    return fields, uploaded_file


class KindleAO3Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        # Keep terminal logs clean and concise
        print(f"[HTTP] {self.address_string()} - {format % args}")

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _read_body(self) -> bytes:
        length_hdr = self.headers.get("Content-Length")
        if not length_hdr:
            return b""
        length = int(length_hdr)
        if length > MAX_UPLOAD_BYTES:
            raise ValueError("Arquivo muito grande (limite de 80 MB).")
        return self.rfile.read(length)

    def _read_json_body(self) -> dict[str, Any]:
        raw = self._read_body()
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/api/config":
            has_gemini = bool(os.environ.get("GEMINI_API_KEY", "").strip())
            self._send_json(HTTPStatus.OK, {"has_gemini_key": has_gemini})
            return

        if path.startswith("/api/job/"):
            job_id = path[len("/api/job/") :].strip("/")
            with JOBS_LOCK:
                job = JOBS.get(job_id)
                data = job.to_public_dict() if job else None
            if not data:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Job não encontrado."})
                return
            self._send_json(HTTPStatus.OK, data)
            return

        if path.startswith("/api/download/"):
            job_id = path[len("/api/download/") :].strip("/")
            qs = parse_qs(parsed.query)
            req_fmt = (qs.get("format", [""])[0] or "").strip().lower()

            with JOBS_LOCK:
                job = JOBS.get(job_id)
                epub_path = job.output_path if job else ""
                pdf_path = job.pdf_path if job else ""
                default_fmt = job.output_format if job else "epub"
                title = job.title if job else "traduzido"
                author = job.author if job else ""
                work_dir = job.work_dir if job else ""
                status = job.status if job else ""

            if not job or status != "done" or not epub_path or not os.path.isfile(epub_path):
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Arquivo traduzido ainda não disponível."})
                return

            fmt = req_fmt if req_fmt in ("epub", "pdf") else default_fmt
            if fmt == "pdf":
                if not pdf_path or not os.path.isfile(pdf_path):
                    with PDF_GEN_LOCK:
                        with JOBS_LOCK:
                            pdf_path = job.pdf_path
                        if not pdf_path or not os.path.isfile(pdf_path):
                            pdf_path = os.path.join(work_dir, "translated.pdf")
                            convert_epub_to_pdf(epub_path, pdf_path, title=title, author=author)
                            _update_job(job_id, pdf_path=pdf_path)
                file_to_send = pdf_path
                content_type = "application/pdf"
                dl_name = sanitize_filename(title, "_PT-BR.pdf")
            else:
                file_to_send = epub_path
                content_type = "application/epub+zip"
                dl_name = sanitize_filename(title, "_PT-BR.epub")

            with open(file_to_send, "rb") as fh:
                content = fh.read()

            ascii_name = ascii_fallback_filename(dl_name)
            utf8_name = quote(dl_name)
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(content)))
            self.send_header(
                "Content-Disposition",
                f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{utf8_name}",
            )
            self.end_headers()
            self.wfile.write(content)
            return

        # Serve static frontend files
        rel_path = "index.html" if path == "/" else unquote(path.lstrip("/"))
        safe_path = os.path.normpath(os.path.join(STATIC_DIR, rel_path))
        if not safe_path.startswith(STATIC_DIR) or not os.path.isfile(safe_path):
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Recurso não encontrado."})
            return

        mime, _ = mimetypes.guess_type(safe_path)
        with open(safe_path, "rb") as fh:
            data = fh.read()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", f"{mime or 'application/octet-stream'}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self) -> None:
        cleanup_old_jobs()
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/api/preview-ao3":
            try:
                body = self._read_json_body()
                url = body.get("url", "")
                meta = fetch_work_metadata(url)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "work_id": meta.work_id,
                        "url": meta.url,
                        "title": meta.title,
                        "author": meta.author,
                        "fandoms": meta.fandoms,
                        "summary": meta.summary,
                        "words": meta.words,
                        "chapters": meta.chapters,
                        "language": meta.language,
                    },
                )
            except AO3Error as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
            return

        if path == "/api/translate/ao3":
            try:
                body = self._read_json_body()
                url = (body.get("url") or "").strip()
                if not url:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Informe o link da fanfic do AO3."})
                    return

                engine_cfg = _resolve_engine_cfg(body)

                output_format = (body.get("output_format") or "epub").strip().lower()
                if output_format not in ("epub", "pdf"):
                    output_format = "epub"

                # Validate engine configuration early
                TranslationEngine(**engine_cfg)

                job_id = uuid.uuid4().hex[:12]
                work_dir = os.path.join(JOBS_ROOT, job_id)
                os.makedirs(work_dir, exist_ok=True)

                with JOBS_LOCK:
                    JOBS[job_id] = JobState(
                        job_id=job_id, work_dir=work_dir, output_format=output_format
                    )

                t = threading.Thread(
                    target=_run_ao3_job,
                    args=(job_id, url, engine_cfg, output_format),
                    daemon=True,
                )
                t.start()
                self._send_json(HTTPStatus.ACCEPTED, {"job_id": job_id})
            except TranslationError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
            return

        if path == "/api/translate/upload":
            try:
                content_type = self.headers.get("Content-Type", "")
                raw_body = self._read_body()
                fields, uploaded = parse_multipart_form(content_type, raw_body)
                if not uploaded:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Nenhum arquivo EPUB ou PDF enviado."})
                    return

                filename, file_bytes = uploaded
                ext = os.path.splitext(filename)[1].lower()
                if ext not in (".epub", ".pdf", ".html", ".htm"):
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "Apenas arquivos .epub, .pdf ou .html são suportados."},
                    )
                    return

                engine_cfg = _resolve_engine_cfg(
                    {
                        "engine": fields.get("engine", "google"),
                        "source_lang": fields.get("source_lang", "auto"),
                        "target_lang": fields.get("target_lang", "pt-BR"),
                        "api_key": fields.get("api_key", ""),
                        "model": fields.get("model", ""),
                        "bilingual": fields.get("bilingual", "false").lower() in ("true", "1", "on"),
                    }
                )
                output_format = (fields.get("output_format") or "epub").strip().lower()
                if output_format not in ("epub", "pdf"):
                    output_format = "epub"

                TranslationEngine(**engine_cfg)

                job_id = uuid.uuid4().hex[:12]
                work_dir = os.path.join(JOBS_ROOT, job_id)
                os.makedirs(work_dir, exist_ok=True)
                input_path = os.path.join(work_dir, f"upload{ext}")
                with open(input_path, "wb") as fh:
                    fh.write(file_bytes)

                with JOBS_LOCK:
                    JOBS[job_id] = JobState(
                        job_id=job_id,
                        work_dir=work_dir,
                        title=os.path.splitext(filename)[0],
                        output_format=output_format,
                    )

                t = threading.Thread(
                    target=_run_upload_job,
                    args=(job_id, input_path, filename, engine_cfg, output_format),
                    daemon=True,
                )
                t.start()
                self._send_json(HTTPStatus.ACCEPTED, {"job_id": job_id})
            except ValueError as exc:
                self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": str(exc)})
            except TranslationError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Endpoint não encontrado."})


def create_server(host: str = "0.0.0.0", port: int = 8080) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), KindleAO3Handler)


def main() -> None:
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8080"))
    server = create_server(host, port)
    print(f"Kindle-AO3 Translator rodando em http://127.0.0.1:{port} (escutando em {host}:{port})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nEncerrando servidor...")
        server.server_close()


if __name__ == "__main__":
    main()

