"""Desktop application entrypoint: python -m assistant_desktop.app"""

from __future__ import annotations

import sys

from PySide6.QtWidgets import QApplication

from assistant_desktop.bridge import AsyncCoreBridge
from assistant_desktop.hotkeys import GlobalHotkeyManager
from assistant_desktop.main_window import MainWindow


def main() -> int:
    app = QApplication(sys.argv)
    bridge = AsyncCoreBridge()
    hotkeys = GlobalHotkeyManager()
    hotkeys.start()
    bridge.start()

    window = MainWindow(bridge=bridge, hotkeys=hotkeys)
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
