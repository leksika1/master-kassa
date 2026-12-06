"""Let pytest request an ordinary Python shutdown from a Windows subprocess."""

import os

if os.environ.get("E2E_WINDOWS_STOP_STDIN") == "1":
    import _thread
    import sys
    import threading

    stopping = threading.Event()
    original_hook = sys.excepthook

    def report_exception(kind, value, traceback):
        if kind is not KeyboardInterrupt or not stopping.is_set():
            original_hook(kind, value, traceback)

    def stop_when_requested():
        if os.read(0, 5) == b"stop\n":
            stopping.set()
            _thread.interrupt_main()

    sys.excepthook = report_exception
    threading.Thread(target=stop_when_requested, daemon=True).start()
