"""HTML to PDF rendering via headless Chrome/Chromium with graceful fallback."""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from app.config import Settings, get_settings


@dataclass(frozen=True)
class PdfRenderResult:
    ok: bool
    pdf_path: Path | None
    message: str
    page_count: int = 0


def count_pdf_pages(pdf_path: Path) -> int:
    """Return the PDF page count using pdfinfo when available, otherwise raw PDF markers."""
    if not pdf_path.exists() or pdf_path.stat().st_size <= 0:
        return 0
    try:
        proc = subprocess.run(["pdfinfo", str(pdf_path)], capture_output=True, text=True, check=False)
        if proc.returncode == 0:
            match = re.search(r"Pages:\s+(\d+)", proc.stdout)
            if match:
                return int(match.group(1))
    except FileNotFoundError:
        pass
    raw = pdf_path.read_bytes()
    return len(re.findall(rb"/Type\s*/Page\b(?!s)", raw))


def render_html_to_pdf(
    html_path: Path,
    pdf_path: Path,
    settings: Settings | None = None,
    timeout: int = 30,
) -> PdfRenderResult:
    """Render an HTML file to print-ready A4 PDF using headless Chrome/Chromium."""
    s = settings or get_settings()
    chrome = Path(s.chrome_path) if s.chrome_path else Path("")
    if not chrome.exists():
        return PdfRenderResult(
            ok=False,
            pdf_path=None,
            message="Headless Chrome/Chromium binary is not available on this host. Use the generated HTML file and print to PDF in your browser.",
        )

    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    file_url = html_path.resolve().as_uri()
    cmd = [
        str(chrome),
        "--headless=new",
        "--no-sandbox",
        "--disable-gpu",
        "--disable-dev-shm-usage",
        "--no-pdf-header-footer",
        "--print-to-pdf-no-header",
        f"--print-to-pdf={pdf_path.resolve()}",
        file_url,
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if proc.returncode == 0 and pdf_path.exists() and pdf_path.stat().st_size > 0:
            pages = count_pdf_pages(pdf_path)
            return PdfRenderResult(
                ok=True,
                pdf_path=pdf_path,
                message="PDF generated via headless Chrome.",
                page_count=pages,
            )
        err_tail = (proc.stderr or proc.stdout or "").strip()[-300:]
        return PdfRenderResult(
            ok=False,
            pdf_path=None,
            message=f"Headless Chrome returned code {proc.returncode}. HTML export is still available. {err_tail}",
        )
    except Exception as exc:
        return PdfRenderResult(
            ok=False,
            pdf_path=None,
            message=f"PDF rendering failed ({type(exc).__name__}): {exc}. HTML export is still available.",
        )
