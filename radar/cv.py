"""Text extraction from uploaded CVs (PDF / DOCX / TXT)."""
from __future__ import annotations

import io
import re

MAX_BYTES = 5 * 1024 * 1024


def extract_text(filename: str, data: bytes) -> str:
    if len(data) > MAX_BYTES:
        raise ValueError("El archivo supera 5 MB")
    name = filename.lower()
    if name.endswith(".pdf") or data[:4] == b"%PDF":
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        text = "\n".join((p.extract_text() or "") for p in reader.pages)
    elif name.endswith(".docx"):
        import docx

        d = docx.Document(io.BytesIO(data))
        parts = [p.text for p in d.paragraphs]
        for t in d.tables:
            for row in t.rows:
                parts.append(" | ".join(c.text for c in row.cells))
        text = "\n".join(parts)
    elif name.endswith((".txt", ".md")):
        text = data.decode("utf-8", errors="replace")
    else:
        raise ValueError("Formato no soportado: sube PDF, DOCX o TXT")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(text) < 200:
        raise ValueError("No se pudo leer texto del CV (¿es un PDF escaneado como imagen?)")
    return text


_ES_WORDS = re.compile(r"\b(?:de|la|el|en|y|con|para|los|las|del|experiencia|empresa|requisitos|ofrecemos)\b", re.I)
_EN_WORDS = re.compile(r"\b(?:the|and|with|for|you|our|experience|requirements|team|will|we)\b", re.I)


def detect_lang(text: str) -> str:
    sample = (text or "")[:3000]
    return "es" if len(_ES_WORDS.findall(sample)) > len(_EN_WORDS.findall(sample)) else "en"
