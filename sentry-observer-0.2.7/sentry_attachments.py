"""Extract bounded text from attachments without opening links or active content."""

import base64
import binascii
import io
import json
from pathlib import Path
import subprocess
import sys
from xml.etree import ElementTree
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile


MAX_FILE_BYTES = 1024 * 1024
MAX_LOCAL_PDF_BYTES = 8 * MAX_FILE_BYTES
MAX_TEXT_CHARS = 60_000
MAX_ATTACHMENTS = 4
TEXT_SUFFIXES = {".txt", ".md", ".csv", ".tsv", ".json", ".jsonl", ".html", ".htm", ".log"}
WORD_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def local_file_part(path: Path) -> dict:
    if not path.is_file():
        raise ValueError("Choose a local file.")
    with path.open("rb") as source:
        data = source.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        return {"type": "file", "file": {"filename": path.name, "size_bytes": len(data)}}
    return {"type": "file", "file": {
        "filename": path.name, "file_data": base64.b64encode(data).decode("ascii"),
    }}


def is_attachment(part) -> bool:
    return isinstance(part, dict) and part.get("type") in ("file", "image_url", "input_audio")


def word_text(data):
    with ZipFile(io.BytesIO(data)) as package:
        members = package.infolist()
        if len(members) > 256:
            return None, "package_limit"
        documents = [member for member in members if member.filename == "word/document.xml"]
        if (len(documents) != 1 or documents[0].file_size > MAX_FILE_BYTES
                or documents[0].compress_type not in (ZIP_STORED, ZIP_DEFLATED)):
            return None, "invalid_document_part"
        with package.open(documents[0]) as document:
            markup = document.read(MAX_FILE_BYTES + 1).decode("utf-8-sig")
        if len(markup) > MAX_FILE_BYTES or "<!DOCTYPE" in markup:
            return None, "invalid_document_part"
        tree = ElementTree.fromstring(markup)
        if tree.tag != WORD_NS + "document":
            return None, "invalid_document_part"
        spacing = {WORD_NS + name: value for name, value in (("p", "\n"), ("tab", "\t"), ("br", "\n"))}
        text = "".join((node.text or "") if node.tag == WORD_NS + "t" else spacing.get(node.tag, "")
                       for node in tree.iter())
        additional = any(member.filename.startswith((
            "word/media/", "word/embeddings/", "word/header", "word/footer", "word/comments",
            "word/footnotes", "word/endnotes",
        )) for member in members)
        extra_tags = {WORD_NS + name for name in ("drawing", "pict", "object", "altChunk", "del", "instrText")}
        if additional or any(node.tag in extra_tags for node in tree.iter()):
            return text, "additional_document_content"
        return text, None


def pdf_text(data, *, local=False, page_range=None):
    """Run PDF parsing outside the report worker with a wall-time limit."""
    command = [sys.executable, "-B", "-m", "sentry_attachments"]
    if local:
        command.append("--local-pdf")
        if page_range:
            command.extend(str(page) for page in page_range)
    try:
        process = subprocess.run(
            command, input=data,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=8,
        )
    except subprocess.TimeoutExpired:
        return None, "extractor_timeout"
    if process.returncode:
        return None, "extractor_failed"
    text, reason = json.loads(process.stdout)
    return text, reason


def extract_pdf(data, *, local=False, page_range=None):
    try:
        from pypdf import PdfReader, apply_configuration
    except ImportError:
        return None, "pdf_dependency_missing"

    with apply_configuration(
        maximum_declared_stream_length=4 * MAX_FILE_BYTES,
        zlib_maximum_output_length=4 * MAX_FILE_BYTES,
        stream_decoding_work_maximum_length=8 * MAX_FILE_BYTES,
        stream_parsing_work_maximum_count=100_000,
        page_tree_maximum_page_entries=1024 if local else 256,
        page_tree_maximum_depth=24,
        jbig2dec_binary=None,
    ):
        reader = PdfReader(io.BytesIO(data), strict=True, xref_stream_maximum_entries=16_384)
        if reader.is_encrypted:
            return None, "encrypted_document"
        pages = reader.pages
        page_limit = 64 if local else 32
        first, last = page_range or (1, len(pages))
        if page_range and not 1 <= first <= last <= len(pages):
            return None, "pages_outside_document"
        stop = min(last, first + page_limit - 1)
        reason = "page_limit" if stop < last else None
        sections = []
        remaining = MAX_TEXT_CHARS
        for page in pages[first - 1:stop]:
            inline_image = False

            def visit_operand(operator, *_):
                nonlocal inline_image
                inline_image |= operator == b"INLINE IMAGE"

            resources = page.get("/Resources")
            resources = resources.get_object() if resources is not None else {}
            section = page.extract_text(visitor_operand_before=visit_operand)
            if not section.strip() or inline_image or "/XObject" in resources or "/Annots" in page:
                reason = reason or "additional_document_content"
            sections.append(section[:remaining])
            remaining -= len(section) + 1
            if remaining <= 0:
                return "\n".join(sections), "text_limit"
        if "/AcroForm" in reader.root_object or "/Names" in reader.root_object:
            reason = reason or "additional_document_content"
        return "\n".join(sections), reason


def extract_attachment(part: dict, *, within_limit: bool) -> tuple[str | None, dict]:
    kind = part["type"]
    if kind != "file":
        reason = "ocr_required" if kind == "image_url" else "transcription_required"
        return None, {"format": "image" if kind == "image_url" else "audio",
                      "extraction_status": "unavailable", "reason": reason}

    file = part.get("file")
    file = file if isinstance(file, dict) else {}
    name = file.get("filename")
    name = name.replace("\\", "/").rsplit("/", 1)[-1][:255] if isinstance(name, str) else ""
    suffix = Path(name).suffix.lower()
    value = file.get("file_data")
    if isinstance(value, str) and value.startswith("data:"):
        media, _, value = value.partition(",")
        if not media.endswith(";base64"):
            value = None
        if media.lower() == "data:application/pdf;base64" and not suffix:
            suffix = ".pdf"
    info = {"filename": name or None, "format": suffix.removeprefix(".") or "unknown",
            "extraction_status": "unavailable", "reason": None}
    if not within_limit:
        info["reason"] = "attachment_count_limit"
        return None, info
    if not isinstance(value, str):
        size = file.get("size_bytes")
        info["reason"] = ("size_limit" if type(size) is int and size > MAX_FILE_BYTES else
                          "external_reference" if "file_id" in file or "file_url" in file else "missing_file_bytes")
        return None, info
    if suffix not in TEXT_SUFFIXES and suffix not in {".pdf", ".docx"}:
        info["reason"] = "unsupported_file_type"
        return None, info
    if len(value) > 4 * ((MAX_FILE_BYTES + 2) // 3):
        info["reason"] = "size_limit"
        return None, info

    try:
        data = base64.b64decode(value, validate=True)
        info["bytes_decoded"] = len(data)
        if len(data) > MAX_FILE_BYTES:
            info["reason"] = "size_limit"
            return None, info
        if suffix == ".pdf":
            text, reason = pdf_text(data)
        elif suffix == ".docx":
            text, reason = word_text(data)
        else:
            encoding = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
            text, reason = data.decode(encoding), None
            if any(ord(char) < 32 and char not in "\t\n\r\f" for char in text):
                text, reason = None, "binary_in_text_file"
    except binascii.Error:
        text, reason = None, "invalid_base64"
    except Exception:
        text, reason = None, "extractor_failed"

    return attachment_result(text, reason, info)


def read_local_pdf(path: Path, *, page_range=None) -> tuple[str | None, dict]:
    """Extract a PDF selected on disk without encoding it into an API message."""
    if not path.is_file():
        raise ValueError("Choose a local file.")
    info = {"filename": path.name, "format": "pdf", "extraction_status": "unavailable"}
    with path.open("rb") as source:
        data = source.read(MAX_LOCAL_PDF_BYTES + 1)
    if len(data) > MAX_LOCAL_PDF_BYTES:
        return attachment_result(None, "size_limit", info)
    info["bytes_read"] = len(data)
    if page_range:
        info["pages"] = f"{page_range[0]}-{page_range[1]}"
    text, reason = pdf_text(data, local=True, page_range=page_range)
    return attachment_result(text, reason, info)


def attachment_result(text, reason, info):
    if not text or not text.strip():
        info["reason"] = reason or "no_extractable_text"
        return None, info
    if len(text) > MAX_TEXT_CHARS:
        text, reason = text[:MAX_TEXT_CHARS], "text_limit"
    info.update(extraction_status="partial" if reason else "extracted", reason=reason,
                characters_extracted=len(text))
    return text, info


if __name__ == "__main__":
    local = sys.argv[1:2] == ["--local-pdf"]
    page_range = tuple(map(int, sys.argv[2:])) if local and len(sys.argv) == 4 else None
    limit = MAX_LOCAL_PDF_BYTES if local else MAX_FILE_BYTES
    data = sys.stdin.buffer.read(limit + 1)
    if len(data) > limit:
        raise SystemExit(2)
    print(json.dumps(extract_pdf(data, local=local, page_range=page_range), ensure_ascii=True))
