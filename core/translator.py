"""Hybrid translation engine supporting Google Translate (multi-channel) and Google Gemini."""

from __future__ import annotations

import html
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Callable, Optional

import requests
from bs4 import BeautifulSoup


class TranslationError(Exception):
    """Raised when translation fails unrecoverably."""


LANGUAGE_NAMES = {
    "pt": "Português (Brasil)",
    "pt-BR": "Português (Brasil)",
    "en": "Inglês",
    "es": "Espanhol",
    "fr": "Francês",
    "de": "Alemão",
    "it": "Italiano",
    "ja": "Japonês",
    "ko": "Coreano",
    "zh-CN": "Chinês Simplificado",
    "auto": "Detectar Automaticamente",
}

_BATCH_TAG_REGEX = re.compile(r"(?:^|\n)\s*[\(\[（]\s*(1\d{3})\s*[\)\]）]\s*")
_STRIP_PREFIX_REGEX = re.compile(r"^\s*[\(\[（]\s*1\d{3}\s*[\)\]）]\s*")

# Channels use independent Google Translate rate-limit pools
GOOGLE_CHANNELS = [
    ("mobile_com", "https://translate.google.com/m", "mobile"),
    ("mobile_br", "https://translate.google.com.br/m", "mobile"),
    ("clients5", "https://clients5.google.com/translate_a/t", "dict-chrome-ex"),
    ("gtx_api", "https://translate.googleapis.com/translate_a/single", "gtx"),
    ("at_web", "https://translate.google.com/translate_a/single", "at"),
]


def normalize_lang_for_google(lang: str) -> str:
    """Normalize language codes for Google Translate endpoint."""
    if not lang:
        return "pt"
    lowered = lang.strip().lower()
    if lowered in ("pt-br", "pt_br", "pt"):
        return "pt"
    if lowered == "auto":
        return "auto"
    return lang.strip()


def _extract_google_response_text(data, fallback_text: str) -> str:
    """Parse JSON returned by either translate_a/single or translate_a/t endpoints."""
    if isinstance(data, list) and data:
        if isinstance(data[0], list):
            parts = []
            for seg in data[0]:
                if isinstance(seg, list) and seg and isinstance(seg[0], str):
                    parts.append(seg[0])
                elif isinstance(seg, str):
                    parts.append(seg)
            if parts:
                return "".join(parts)
        if all(isinstance(x, str) for x in data):
            return "".join(data)
    return fallback_text


def _split_proportionally(text: str, orig_items: list[str]) -> list[str]:
    """Split a single translated blob into len(orig_items) parts locally without extra network calls."""
    n = len(orig_items)
    if n <= 1:
        return [text]

    total_orig = sum(max(1, len(x)) for x in orig_items)
    clean_text = text.strip()
    if not clean_text:
        return list(orig_items)

    result: list[str] = []
    cursor = 0
    for i in range(n - 1):
        proportion = max(1, len(orig_items[i])) / total_orig
        target_end = cursor + max(1, int(len(clean_text) * proportion))
        target_end = min(len(clean_text), target_end)

        if target_end < len(clean_text):
            ws_pos = clean_text.find(" ", target_end)
            if ws_pos != -1 and (ws_pos - target_end) < 40:
                target_end = ws_pos

        chunk = clean_text[cursor:target_end].strip()
        result.append(chunk or orig_items[i])
        cursor = target_end

    tail = clean_text[cursor:].strip()
    result.append(tail or orig_items[-1])
    return result


def _reconstruct_batch(translated_text: str, orig_items: list[str]) -> list[str]:
    """Reconstruct per-paragraph translations locally from (1000) markers with zero extra requests."""
    n = len(orig_items)
    if n == 1:
        cleaned = _STRIP_PREFIX_REGEX.sub("", translated_text).strip()
        return [cleaned or orig_items[0]]

    matches = list(_BATCH_TAG_REGEX.finditer(translated_text))
    extracted: dict[int, str] = {}
    for pos, m in enumerate(matches):
        idx = int(m.group(1)) - 1000
        if 0 <= idx < n:
            start = m.end()
            end = matches[pos + 1].start() if pos + 1 < len(matches) else len(translated_text)
            seg = translated_text[start:end].strip()
            if seg:
                extracted[idx] = seg

    if len(extracted) == n:
        return [extracted[i] for i in range(n)]

    para_blocks = [
        _STRIP_PREFIX_REGEX.sub("", b).strip()
        for b in re.split(r"\n\s*\n", translated_text.strip())
        if b.strip()
    ]
    if len(para_blocks) == n:
        return para_blocks

    line_blocks = [
        _STRIP_PREFIX_REGEX.sub("", ln).strip()
        for ln in translated_text.strip().splitlines()
        if ln.strip()
    ]
    if len(line_blocks) == n:
        return line_blocks

    if extracted:
        output = []
        for i in range(n):
            if i in extracted:
                output.append(extracted[i])
            elif i < len(para_blocks):
                output.append(para_blocks[i])
            else:
                output.append(orig_items[i])
        return output

    cleaned_all = _STRIP_PREFIX_REGEX.sub("", translated_text).strip()
    return _split_proportionally(cleaned_all, orig_items)


class TranslationEngine:
    """Translates batches of text/HTML snippets using Google Translate or Google Gemini."""

    def __init__(
        self,
        engine: str = "google",
        source_lang: str = "auto",
        target_lang: str = "pt-BR",
        api_key: str = "",
        model: str = "",
        bilingual: bool = False,
        max_workers: int = 2,
        custom_translator: Optional[Callable[[list[str]], list[str]]] = None,
    ) -> None:
        self.engine = (engine or "google").strip().lower()
        self.source_lang = source_lang or "auto"
        self.target_lang = target_lang or "pt-BR"
        self.api_key = (api_key or "").strip()
        self.model = (model or "").strip()
        self.bilingual = bool(bilingual)
        self.max_workers = max(1, min(max_workers, 4))
        self.custom_translator = custom_translator
        self._thread_local = threading.local()
        self._rate_lock = threading.Lock()
        self._last_request_ts = 0.0
        self._channel_cursor = 0
        self._channel_cooldown_until: dict[str, float] = {}

        if self.engine not in ("google", "gemini"):
            raise TranslationError(
                f"Motor '{self.engine}' não suportado. Escolha 'google' ou 'gemini'."
            )

        if self.engine == "gemini" and not self.api_key and not self.custom_translator:
            raise TranslationError(
                "É necessário informar uma chave de API do Gemini (ou configurar GEMINI_API_KEY no servidor)."
            )

    def _get_session(self) -> requests.Session:
        sess = getattr(self._thread_local, "session", None)
        if sess is None:
            sess = requests.Session()
            sess.headers.update(
                {
                    "User-Agent": (
                        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
                    ),
                    "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
                }
            )
            self._thread_local.session = sess
        return sess

    def _pick_google_channel(self, exclude: Optional[set[str]] = None) -> tuple[str, str, str]:
        """Pick an available Google channel not currently in 429 cooldown."""
        excluded = exclude or set()
        with self._rate_lock:
            now_mono = time.monotonic()
            elapsed = now_mono - self._last_request_ts
            min_gap = 0.3
            if elapsed < min_gap:
                time.sleep(min_gap - elapsed)

            n = len(GOOGLE_CHANNELS)
            for offset in range(n):
                idx = (self._channel_cursor + offset) % n
                ch = GOOGLE_CHANNELS[idx]
                name = ch[0]
                if name in excluded:
                    continue
                if self._channel_cooldown_until.get(name, 0.0) <= time.monotonic():
                    self._channel_cursor = (idx + 1) % n
                    self._last_request_ts = time.monotonic()
                    return ch

            candidates = [ch for ch in GOOGLE_CHANNELS if ch[0] not in excluded] or GOOGLE_CHANNELS
            best = min(candidates, key=lambda ch: self._channel_cooldown_until.get(ch[0], 0.0))
            self._last_request_ts = time.monotonic()
            return best

    def _mark_channel_cooldown(self, name: str, seconds: float = 90.0) -> None:
        with self._rate_lock:
            self._channel_cooldown_until[name] = time.monotonic() + seconds

    def translate_texts(
        self,
        texts: list[str],
        progress_callback: Optional[Callable[[int, int], None]] = None,
    ) -> list[str]:
        """Translate a list of plain text or inline-marked strings preserving order."""
        if not texts:
            return []

        if self.custom_translator is not None:
            result = self.custom_translator(texts)
            if progress_callback:
                progress_callback(len(texts), len(texts))
            return result

        indexed_non_empty = [(i, t) for i, t in enumerate(texts) if t and t.strip()]
        results = list(texts)
        if not indexed_non_empty:
            if progress_callback:
                progress_callback(len(texts), len(texts))
            return results

        max_batch_chars = 1700 if self.engine == "google" else 5500
        max_batch_items = 25

        batches: list[list[tuple[int, str]]] = []
        current_batch: list[tuple[int, str]] = []
        current_chars = 0

        for idx, text in indexed_non_empty:
            text_len = len(text) + 10
            if current_batch and (
                current_chars + text_len > max_batch_chars or len(current_batch) >= max_batch_items
            ):
                batches.append(current_batch)
                current_batch = []
                current_chars = 0
            current_batch.append((idx, text))
            current_chars += text_len

        if current_batch:
            batches.append(current_batch)

        completed_items = 0
        total_items = len(indexed_non_empty)

        workers = min(self.max_workers, 2)

        with ThreadPoolExecutor(max_workers=workers) as executor:
            future_to_batch = {
                executor.submit(self._translate_batch_safe, [t for _, t in batch]): batch
                for batch in batches
            }
            for future in as_completed(future_to_batch):
                batch = future_to_batch[future]
                translated_batch = future.result()
                for (orig_idx, _), translated in zip(batch, translated_batch):
                    results[orig_idx] = translated
                completed_items += len(batch)
                if progress_callback:
                    progress_callback(completed_items, total_items)

        return results

    def _translate_batch_safe(self, items: list[str]) -> list[str]:
        """Translate a batch in 1 logical request with local reconstruction."""
        if len(items) == 1:
            return [self._translate_single_with_retry(items[0])]

        if self.engine == "gemini":
            try:
                return self._translate_gemini_json_batch(items)
            except TranslationError:
                raise
            except Exception:
                tagged_lines = [f"({1000 + i}) {item}" for i, item in enumerate(items)]
                translated_joined = self._translate_single_with_retry("\n\n".join(tagged_lines))
                return _reconstruct_batch(translated_joined, items)

        tagged_lines = [f"({1000 + i}) {item}" for i, item in enumerate(items)]
        joined = "\n\n".join(tagged_lines)
        translated_joined = self._translate_single_with_retry(joined)
        return _reconstruct_batch(translated_joined, items)

    def _translate_single_with_retry(self, text: str) -> str:
        if not text or not text.strip():
            return text

        if self.engine == "google":
            return self._google_translate_resilient(text)

        retry_waits = (2.0, 5.0, 10.0, 15.0)
        last_err: Optional[Exception] = None
        for attempt in range(4):
            try:
                return self._gemini_translate_single(text)
            except TranslationError:
                raise
            except Exception as exc:
                last_err = exc
                if attempt < 3:
                    time.sleep(retry_waits[attempt])

        raise TranslationError(f"Falha ao traduzir com Gemini após tentativas: {last_err}")

    def _google_translate_resilient(self, text: str) -> str:
        """Try all independent Google Translate channels before backing off."""
        sl = normalize_lang_for_google(self.source_lang)
        tl = normalize_lang_for_google(self.target_lang)
        sess = self._get_session()

        tried_in_round: set[str] = set()
        last_err: Optional[Exception] = None
        round_waits = (3.0, 8.0, 15.0)

        for round_idx in range(len(round_waits) + 1):
            tried_in_round.clear()
            for _ in range(len(GOOGLE_CHANNELS)):
                name, ep_url, mode = self._pick_google_channel(exclude=tried_in_round)
                tried_in_round.add(name)
                try:
                    return self._call_google_channel(sess, ep_url, mode, sl, tl, text)
                except Exception as exc:
                    last_err = exc
                    if "429" in str(exc):
                        self._mark_channel_cooldown(name, seconds=90.0)
                    else:
                        self._mark_channel_cooldown(name, seconds=20.0)
                    continue

            if round_idx < len(round_waits):
                time.sleep(round_waits[round_idx])

        raise TranslationError(
            f"Falha ao traduzir via Google Translate: {last_err}. "
            "Aguarde alguns minutos ou selecione Google Gemini AI."
        )

    def _call_google_channel(
        self,
        sess: requests.Session,
        ep_url: str,
        mode: str,
        sl: str,
        tl: str,
        text: str,
    ) -> str:
        if mode == "mobile":
            resp = sess.get(
                ep_url,
                params={"sl": sl, "tl": tl, "q": text, "hl": "pt-BR"},
                timeout=25,
            )
            if resp.status_code == 429:
                raise RuntimeError("Rate limit do Google Translate Mobile (429)")
            resp.raise_for_status()
            soup = BeautifulSoup(resp.text, "lxml")
            res_el = soup.select_one("div.result-container") or soup.select_one("div.t0")
            if not res_el:
                raise RuntimeError("Não foi possível extrair resposta do Google Translate Mobile")
            return res_el.get_text()

        params = {"client": mode, "sl": sl, "tl": tl, "dt": "t"}
        if "clients5.google.com" in ep_url:
            params = {"client": mode, "sl": sl, "tl": tl}

        resp = sess.post(ep_url, params=params, data={"q": text}, timeout=25)
        if resp.status_code == 429:
            raise RuntimeError("Rate limit do Google Translate (429)")
        resp.raise_for_status()
        return _extract_google_response_text(resp.json(), text)

    def _llm_system_prompt(self) -> str:
        target_name = LANGUAGE_NAMES.get(self.target_lang, self.target_lang)
        source_hint = (
            f"from {LANGUAGE_NAMES.get(self.source_lang, self.source_lang)} "
            if self.source_lang != "auto"
            else ""
        )
        return (
            f"You are an expert literary translator translating fanfiction {source_hint}"
            f"into natural, fluent, expressive {target_name}. "
            "Preserve tone, character voices, proper names, and any inline placeholder tokens "
            "(such as ⟪0⟫, ⟪/0⟫) exactly without dropping or altering them. "
            "Do not censor, summarize, or add commentary."
        )

    def _gemini_endpoint_urls(self, model: str) -> list[str]:
        """Return ordered Gemini API endpoints supporting both Vertex Express (AQ.*) and AI Studio (AIza*) keys."""
        ai_studio = (
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            f"?key={self.api_key}"
        )
        vertex_express = (
            f"https://aiplatform.googleapis.com/v1/publishers/google/models/{model}:generateContent"
            f"?key={self.api_key}"
        )
        if self.api_key.startswith("AQ."):
            return [vertex_express, ai_studio]
        return [ai_studio, vertex_express]

    def _post_gemini(self, payload: dict, timeout: int = 75) -> dict:
        model = self.model or "gemini-2.5-flash"
        sess = self._get_session()
        urls = self._gemini_endpoint_urls(model)

        last_err: Optional[Exception] = None
        for idx, url in enumerate(urls):
            resp = sess.post(url, json=payload, timeout=timeout)
            if resp.status_code == 200:
                return resp.json()
            if resp.status_code == 429:
                raise RuntimeError("Rate limit da API Gemini (429)")
            if resp.status_code in (401, 403):
                last_err = TranslationError(
                    f"Chave Gemini inválida ou sem permissão (HTTP {resp.status_code})."
                )
                continue
            if resp.status_code == 400 and idx < len(urls) - 1:
                last_err = RuntimeError(f"HTTP 400 em {url}: {resp.text[:200]}")
                continue
            if resp.status_code == 404 and idx < len(urls) - 1:
                last_err = RuntimeError(f"Modelo '{model}' não encontrado em {url}")
                continue
            try:
                err_msg = resp.json().get("error", {}).get("message", resp.text[:200])
            except Exception:
                err_msg = resp.text[:200]
            raise TranslationError(f"Erro na API Gemini ({resp.status_code}): {err_msg}")

        if isinstance(last_err, TranslationError):
            raise last_err
        raise RuntimeError(f"Erro ao chamar API Gemini: {last_err}")

    def _gemini_translate_single(self, text: str) -> str:
        payload = {
            "systemInstruction": {"parts": [{"text": self._llm_system_prompt()}]},
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {
                            "text": (
                                "Translate the following passage and return ONLY the translated text:\n\n"
                                f"{text}"
                            )
                        }
                    ],
                }
            ],
            "generationConfig": {"temperature": 0.3},
        }
        data = self._post_gemini(payload, timeout=60)
        candidates = data.get("candidates") or []
        if not candidates:
            raise RuntimeError("Resposta vazia da API Gemini")
        parts = candidates[0].get("content", {}).get("parts", [])
        return "".join(p.get("text", "") for p in parts).strip()

    def _translate_gemini_json_batch(self, items: list[str]) -> list[str]:
        """Send a JSON array of paragraphs to Gemini with retry on 429 and parse back the array."""
        prompt = (
            "Translate every string in the following JSON array in the exact same order. "
            "Return ONLY a valid JSON array of strings with the exact same length.\n\n"
            f"{json.dumps(items, ensure_ascii=False)}"
        )
        payload = {
            "systemInstruction": {"parts": [{"text": self._llm_system_prompt()}]},
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0.3,
                "responseMimeType": "application/json",
            },
        }

        retry_waits = (2.0, 5.0, 10.0)
        data = None
        for attempt in range(4):
            try:
                data = self._post_gemini(payload, timeout=90)
                break
            except TranslationError:
                raise
            except Exception:
                if attempt == 3:
                    raise
                time.sleep(retry_waits[attempt])

        candidates = (data or {}).get("candidates") or []
        if not candidates:
            raise ValueError("Empty Gemini candidates")
        raw_text = "".join(
            p.get("text", "") for p in candidates[0].get("content", {}).get("parts", [])
        ).strip()
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.DOTALL).strip()
        parsed = json.loads(cleaned)
        if not isinstance(parsed, list) or len(parsed) != len(items):
            raise ValueError("JSON array length mismatch")
        return [str(x) for x in parsed]


INLINE_ALLOWED_TAGS = {"em", "i", "strong", "b", "u", "s", "sup", "sub", "span", "a", "br"}


def encode_inline_html(tag) -> tuple[str, dict[str, tuple[str, dict]]]:
    """Convert inline formatting tags inside a block element into stable placeholders."""
    tokens: dict[str, tuple[str, dict]] = {}
    counter = 0

    def walk(node) -> str:
        nonlocal counter
        if isinstance(node, str):
            return str(node)

        name = getattr(node, "name", None)
        if not name:
            return ""

        lower_name = name.lower()
        if lower_name == "br":
            return "\n"

        inner = "".join(walk(child) for child in node.contents)
        if lower_name in INLINE_ALLOWED_TAGS and inner:
            idx = counter
            counter += 1
            open_tok = f"⟪{idx}⟫"
            close_tok = f"⟪/{idx}⟫"
            tokens[str(idx)] = (lower_name, dict(node.attrs))
            return f"{open_tok}{inner}{close_tok}"
        return inner

    encoded = "".join(walk(child) for child in tag.contents)
    return re.sub(r"[ \t]+", " ", encoded).strip(), tokens


def decode_inline_html(translated_text: str, tokens: dict[str, tuple[str, dict]]) -> str:
    """Restore inline HTML tags from placeholders safely without leaving broken XML."""
    escaped = html.escape(translated_text, quote=False)
    escaped = escaped.replace("\n", "<br/>")

    for idx_str, (tag_name, attrs) in tokens.items():
        open_pat = re.compile(rf"[⟪\[《\({{]\s*{idx_str}\s*[⟫\]》\)\}}]")
        close_pat = re.compile(rf"[⟪\[《\({{]\s*/\s*{idx_str}\s*[⟫\]》\)\}}]")

        has_open = bool(open_pat.search(escaped))
        has_close = bool(close_pat.search(escaped))

        if has_open and has_close:
            attr_str = ""
            if tag_name == "a" and "href" in attrs:
                href_val = html.escape(str(attrs["href"]), quote=True)
                attr_str = f' href="{href_val}"'
            elif "class" in attrs:
                cls_val = attrs["class"]
                if isinstance(cls_val, list):
                    cls_val = " ".join(cls_val)
                attr_str = f' class="{html.escape(str(cls_val), quote=True)}"'

            escaped = open_pat.sub(f"<{tag_name}{attr_str}>", escaped, count=1)
            escaped = close_pat.sub(f"</{tag_name}>", escaped, count=1)
        else:
            escaped = open_pat.sub("", escaped)
            escaped = close_pat.sub("", escaped)

    escaped = re.sub(r"⟪/?\s*\d+\s*⟫", "", escaped)
    return escaped
