from __future__ import annotations

import sys
import os
import tkinter as tk
import pytest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


@pytest.fixture(scope="session")
def gui_app(tmp_path_factory):
    # A Tk runtime is process-wide on Windows; avoid repeated interpreter teardown.
    from image_archiver.gui import ImageArchiverApp
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("image_archiver.gui._load_settings", lambda: {})
        patch.setattr("image_archiver.gui._settings_path", lambda: tmp_path_factory.getbasetemp() / 'gui-settings' / 'settings.json')
        try:
            app = ImageArchiverApp(start_monitor=False)
        except tk.TclError as exc:
            if os.name == "nt":
                raise
            pytest.skip(str(exc))
        app.withdraw()
        yield app
        app.destroy()
