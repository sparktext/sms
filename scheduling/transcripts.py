"""Call transcripts: pasted text, or read from an uploaded .txt / .md / .vtt / .srt / .docx / .pdf (only the text is
kept)."""
import html
import io
import re
import zipfile

MAX_UPLOAD_BYTES = 2 * 1024 * 1024          # a transcript file
MAX_DOCX_XML_BYTES = 20 * 1024 * 1024       # the text inside a .docx, unpacked
MAX_TRANSCRIPT_CHARS = 200_000
TEXT_TYPES = (".txt", ".md", ".vtt", ".srt")
ALLOWED = TEXT_TYPES + (".docx", ".pdf")
MAX_PDF_PAGES = 200

_CUE_TIME = re.compile(r"^\s*\d{1,2}:\d{2}(:\d{2})?[.,]\d{1,3}\s*-->\s*\d{1,2}:\d{2}(:\d{2})?[.,]\d{1,3}.*$")


class TranscriptError(ValueError):
    pass


def _decode(raw: bytes) -> str:
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _subtitle_text(text: str) -> str:
    """A .vtt / .srt without the WEBVTT header, cue numbers and timestamps: just what was said."""
    lines = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped == "WEBVTT" or stripped.isdigit() or _CUE_TIME.match(stripped):
            continue
        if stripped.startswith(("NOTE", "STYLE", "REGION")):
            continue
        lines.append(stripped)
    return "\n".join(lines)


def _docx_text(raw: bytes) -> str:
    """The paragraphs of a Word file (word/document.xml), read with plain text matching: no XML parser runs on it."""
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            info = z.getinfo("word/document.xml")
            if info.file_size > MAX_DOCX_XML_BYTES:
                raise TranscriptError("That Word file is too big.")
            xml = z.read(info).decode("utf-8", errors="replace")
    except (KeyError, zipfile.BadZipFile):
        raise TranscriptError("That doesn't look like a Word (.docx) file.") from None
    paragraphs = []
    for para in re.findall(r"<w:p[ >].*?</w:p>", xml, flags=re.S):
        parts = re.findall(r"<w:t(?:\s[^>]*)?>(.*?)</w:t>", para, flags=re.S)
        paragraphs.append(html.unescape("".join(parts)))
    return "\n".join(p for p in paragraphs if p.strip())


_ENDS_A_LINE = re.compile(r"[.!?:;)\]]$")


def _join_wrapped_lines(text: str) -> str:
    """A PDF breaks lines where the page ran out of width ("…using Pacific Haven as our calling" / "partner. Our…"):
    join a line onto the one before when that one doesn't end a sentence and this one starts in lower case. Bullets,
    headings and new sentences stay on their own lines."""
    out: list[str] = []
    for line in text.splitlines():
        line = line.rstrip()
        if out and out[-1] and line and not _ENDS_A_LINE.search(out[-1]) and re.match(r"^[a-z(]", line.lstrip()):
            out[-1] = out[-1] + " " + line.lstrip()
        else:
            out.append(line)
    return "\n".join(out)


def _pdf_text(raw: bytes) -> str:
    """The text of a PDF's pages (up to MAX_PDF_PAGES). A scanned PDF (only pictures of text) has none."""
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError
    try:
        reader = PdfReader(io.BytesIO(raw))
        if reader.is_encrypted:
            raise TranscriptError("That PDF is password-protected. Save it without a password, or paste the text.")
        pages = [_join_wrapped_lines((page.extract_text() or "").strip()) for page in reader.pages[:MAX_PDF_PAGES]]
    except TranscriptError:
        raise
    except (PdfReadError, ValueError, KeyError, TypeError, OSError):
        raise TranscriptError("That PDF couldn't be read. Try saving it again, or paste the text.") from None
    text = "\n\n".join(p for p in pages if p)
    if not text.strip():
        raise TranscriptError("That PDF has no text in it (it may be a scan). Paste the text instead.")
    return text


def read_upload(upload) -> str:
    """The transcript text from an uploaded file, or TranscriptError with a message for the agent."""
    name = (getattr(upload, "name", "") or "").lower()
    if not name.endswith(ALLOWED):
        raise TranscriptError("Upload a .txt, .vtt, .srt, .md, .docx or .pdf file.")
    if getattr(upload, "size", 0) > MAX_UPLOAD_BYTES:
        raise TranscriptError("That file is over 2 MB.")
    raw = upload.read(MAX_UPLOAD_BYTES + 1)
    if name.endswith(".docx"):
        text = _docx_text(raw)
    elif name.endswith(".pdf"):
        text = _pdf_text(raw)
    else:
        text = _decode(raw)
        if name.endswith((".vtt", ".srt")):
            text = _subtitle_text(text)
    text = text.strip()
    if not text:
        raise TranscriptError("That file has no text in it.")
    return text[:MAX_TRANSCRIPT_CHARS]
