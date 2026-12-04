"""File Upload & Text Extraction Service for Case Study Materials.

Supports PDF, DOCX, PPTX, and TXT files up to 20 MB per project specification.
"""

import os
import uuid
from werkzeug.utils import secure_filename

ALLOWED_EXTENSIONS = {"pdf", "docx", "txt", "pptx"}
MAX_FILE_SIZE_BYTES = 20 * 1024 * 1024  # 20 MB


def is_allowed_file(filename: str) -> bool:
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def extract_text_from_file(file_storage, upload_dir: str):
    """Validates, stores, and extracts plain text from an uploaded document.

    Returns a tuple: (saved_file_name, saved_file_path, extracted_text, error_message)
    """
    if not file_storage or not file_storage.filename:
        return None, None, "", "No file was provided."

    original_name = secure_filename(file_storage.filename)
    if not is_allowed_file(original_name):
        return None, None, "", "Unsupported file type. Please upload a PDF, DOCX, PPTX, or TXT file."

    # Check size without corrupting stream position
    file_storage.stream.seek(0, os.SEEK_END)
    file_size = file_storage.stream.tell()
    file_storage.stream.seek(0)

    if file_size > MAX_FILE_SIZE_BYTES:
        return None, None, "", "File exceeds the 20 MB maximum size limit."

    os.makedirs(upload_dir, exist_ok=True)
    unique_name = f"{uuid.uuid4().hex}_{original_name}"
    saved_path = os.path.join(upload_dir, unique_name)
    file_storage.save(saved_path)

    ext = original_name.rsplit(".", 1)[1].lower()
    extracted = ""
    try:
        if ext == "txt":
            with open(saved_path, "r", encoding="utf-8", errors="replace") as f:
                extracted = f.read()
        elif ext == "pdf":
            from pypdf import PdfReader
            reader = PdfReader(saved_path)
            pages_text = [page.extract_text() or "" for page in reader.pages]
            extracted = "\n".join(pages_text)
        elif ext == "docx":
            from docx import Document
            doc = Document(saved_path)
            parts = [p.text for p in doc.paragraphs if p.text.strip()]
            for table in doc.tables:
                for row in table.rows:
                    row_text = " | ".join(cell.text.strip() for cell in row.cells if cell.text.strip())
                    if row_text:
                        parts.append(row_text)
            extracted = "\n".join(parts)
        elif ext == "pptx":
            from pptx import Presentation
            prs = Presentation(saved_path)
            parts = []
            for slide_idx, slide in enumerate(prs.slides, start=1):
                slide_parts = []
                for shape in slide.shapes:
                    if hasattr(shape, "text") and shape.text.strip():
                        slide_parts.append(shape.text.strip())
                    if getattr(shape, "has_table", False):
                        for row in shape.table.rows:
                            row_text = " | ".join(cell.text.strip() for cell in row.cells if cell.text.strip())
                            if row_text:
                                slide_parts.append(row_text)
                if slide_parts:
                    parts.append(f"[Slide {slide_idx}]\n" + "\n".join(slide_parts))
            extracted = "\n\n".join(parts)
    except Exception as exc:
        return original_name, saved_path, "", f"The file was uploaded, but text could not be extracted: {exc}"

    cleaned = "\n".join(line.strip() for line in extracted.splitlines() if line.strip())
    if not cleaned:
        return (
            original_name,
            saved_path,
            "",
            "File uploaded, but no readable text was found (it may be empty or scanned as an image).",
        )

    return original_name, saved_path, cleaned[:25000], None
