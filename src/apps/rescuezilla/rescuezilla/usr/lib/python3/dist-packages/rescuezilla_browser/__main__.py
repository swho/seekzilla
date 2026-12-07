"""程式進入點：python -m rescuezilla_browser。"""

from __future__ import annotations

import argparse
import logging
import sys
from typing import Optional, Sequence

from PyQt6.QtWidgets import QApplication

from .constants import APP_ID, APP_NAME, LOGS_DIR, ensure_user_dirs
from .gui.main_window import MainWindow


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="seekzilla-browser",
        description="SeekZilla Browser — 唯讀映像檔瀏覽與選擇性安全復原",
    )
    parser.add_argument(
        "--source-dir",
        default=None,
        help="預設開啟的映像來源目錄",
    )
    args, qt_args = parser.parse_known_args(list(argv) if argv is not None else None)

    ensure_user_dirs()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.FileHandler(LOGS_DIR / "app.log", encoding="utf-8"),
        ],
    )
    app = QApplication([sys.argv[0], *qt_args])
    app.setApplicationName(APP_NAME)
    app.setDesktopFileName(APP_ID)

    win = MainWindow(initial_source_dir=args.source_dir)
    win.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
