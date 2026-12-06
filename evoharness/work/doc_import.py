"""把上传的文件抽成 Markdown 文本，供资料库“导入”使用。

依赖在主机上可选：pypdf / python-docx / openpyxl / python-pptx 装了就用，
没装就返回 `import_unsupported`，绝不用空文档冒充成功。富文本类（html/markdown）
走纯文本路径，二进制不可解码的内容直接拒绝，不猜。
"""
from __future__ import annotations

import io
import re
from pathlib import Path

MAX_TEXT_CHARS = 400_000

TEXT_SUFFIXES = {".md", ".markdown", ".txt", ".csv", ".tsv", ".json", ".yaml", ".yml",
                 ".log", ".py", ".js", ".ts", ".tsx", ".jsx", ".css", ".html", ".htm",
                 ".sh", ".sql", ".toml", ".ini", ".conf", ".xml"}


class ImportError_(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _clean(text: str) -> str:
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"\n{4,}", "\n\n\n", text)
    return text.strip()[:MAX_TEXT_CHARS]


def _html_to_text(raw: bytes) -> str:
    try:
        from bs4 import BeautifulSoup
    except Exception:  # noqa: BLE001
        raise ImportError_("import_unsupported")
    soup = BeautifulSoup(raw.decode("utf-8", "replace"), "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    lines = [line.strip() for line in soup.get_text("\n").split("\n")]
    return _clean("\n".join(line for line in lines if line))


def _pdf_to_text(raw: bytes) -> str:
    try:
        from pypdf import PdfReader
    except Exception:  # noqa: BLE001
        raise ImportError_("import_unsupported")
    try:
        reader = PdfReader(io.BytesIO(raw))
        pages = [(page.extract_text() or "") for page in reader.pages]
    except Exception:  # noqa: BLE001
        raise ImportError_("import_unreadable")
    return _clean("\n\n".join(pages))


def _docx_to_text(raw: bytes) -> str:
    try:
        import docx
    except Exception:  # noqa: BLE001
        raise ImportError_("import_unsupported")
    try:
        document = docx.Document(io.BytesIO(raw))
    except Exception:  # noqa: BLE001
        raise ImportError_("import_unreadable")
    parts = [p.text for p in document.paragraphs]
    for table in document.tables:
        for row in table.rows:
            cells = [cell.text.strip() for cell in row.cells]
            if any(cells):
                parts.append("| " + " | ".join(cells) + " |")
    return _clean("\n".join(parts))


def _pptx_to_text(raw: bytes) -> str:
    try:
        from pptx import Presentation
    except Exception:  # noqa: BLE001
        raise ImportError_("import_unsupported")
    try:
        deck = Presentation(io.BytesIO(raw))
    except Exception:  # noqa: BLE001
        raise ImportError_("import_unreadable")
    parts = []
    for index, slide in enumerate(deck.slides, start=1):
        parts.append(f"## 第 {index} 页")
        for shape in slide.shapes:
            text = getattr(shape, "text", "")
            if text and text.strip():
                parts.append(text.strip())
    return _clean("\n\n".join(parts))


def _sheet_to_text(raw: bytes) -> str:
    try:
        import openpyxl
    except Exception:  # noqa: BLE001
        raise ImportError_("import_unsupported")
    try:
        book = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    except Exception:  # noqa: BLE001
        raise ImportError_("import_unreadable")
    parts = []
    for sheet in book.worksheets:
        parts.append(f"## {sheet.title}")
        for row in sheet.iter_rows(values_only=True):
            cells = ["" if value is None else str(value) for value in row]
            if any(cell.strip() for cell in cells):
                parts.append("| " + " | ".join(cells) + " |")
    return _clean("\n".join(parts))


def extract_text(name: str, raw: bytes) -> dict:
    """返回 {title, content, kind}；不支持/读不出时抛 ImportError_。"""
    if not raw:
        raise ImportError_("empty_file")
    suffix = Path(name or "").suffix.lower()
    if suffix == ".pdf":
        content, kind = _pdf_to_text(raw), "pdf"
    elif suffix == ".docx":
        content, kind = _docx_to_text(raw), "docx"
    elif suffix == ".pptx":
        content, kind = _pptx_to_text(raw), "pptx"
    elif suffix in {".xlsx", ".xlsm"}:
        content, kind = _sheet_to_text(raw), "spreadsheet"
    elif suffix in {".html", ".htm"}:
        content, kind = _html_to_text(raw), "html"
    elif suffix in TEXT_SUFFIXES or not suffix:
        try:
            content, kind = _clean(raw.decode("utf-8")), "text"
        except UnicodeDecodeError:
            try:
                content, kind = _clean(raw.decode("gbk")), "text"
            except UnicodeDecodeError:
                raise ImportError_("import_unreadable")
    else:
        raise ImportError_("import_unsupported")
    if not content.strip():
        # 空 PDF（扫描件）不该变成一篇空文档骗人。
        raise ImportError_("import_empty")
    title = Path(name or "").stem.strip() or "导入的文档"
    return {"title": title, "content": content, "kind": kind}
