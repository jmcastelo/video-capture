import signal
import sys

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from .main_window import MainWindow


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("VHS Capture")
    signal.signal(signal.SIGINT, lambda *_: win.close())
    win = MainWindow()
    app.aboutToQuit.connect(win.engine.stop)  # never leave the pipeline PLAYING
    win.show()
    # let Python see Ctrl+C while Qt's event loop runs
    tick = QTimer(interval=200, timeout=lambda: None)
    tick.start()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
