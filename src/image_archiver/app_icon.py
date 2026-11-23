"""The same user-supplied ICO is used by executable resources and Tk windows."""
from __future__ import annotations

import os
from pathlib import Path
import tkinter as tk

from .tools import resource_root


IS_WINDOWS = os.name == "nt"


def application_icon_path() -> Path:
    # PyInstaller adds the asset at this same relative location under _MEIPASS.
    return resource_root() / "packaging" / "assets" / "ImageArchiver.ico"


def apply_window_icon(window) -> bool:
    """Set the root/descendant default without making appearance fatal to startup."""
    if not IS_WINDOWS:
        return False
    try:
        icon = application_icon_path()
        if not icon.is_file():
            return False
        window.iconbitmap(default=str(icon))
    except (OSError, tk.TclError):
        return False
    return True
