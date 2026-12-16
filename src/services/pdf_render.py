"""Render an HTML file to A4 PDF with Qt in its own process (Qt text needs a GUI-thread app)."""
import os
import sys
from pathlib import Path


def run_render(html_path: str, out_path: str) -> int:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QMarginsF
    from PySide6.QtGui import QGuiApplication, QPageSize, QPdfWriter, QTextDocument

    app = QGuiApplication.instance() or QGuiApplication(sys.argv[:1])
    writer = QPdfWriter(out_path)
    writer.setPageSize(QPageSize(QPageSize.A4))
    writer.setPageMargins(QMarginsF(15, 15, 15, 15))
    document = QTextDocument()
    document.setHtml(Path(html_path).read_text(encoding="utf-8"))
    document.print_(writer)
    del app
    return 0
