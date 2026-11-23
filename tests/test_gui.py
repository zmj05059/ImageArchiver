from __future__ import annotations

import tkinter as tk
import gc

import pytest

from image_archiver.gui import ImageArchiverApp


def test_gui_constructs_and_effective_parameters_are_visible(gui_app):
    app = gui_app
    try:
        app.withdraw()
        app.cpu_threads_var.set(2)
        app.memory_mb_var.set(1024)
        app.dictionary_mb_var.set(32)
        app.volume_size_var.set("700m")
        app._refresh_effective_parameters()
        app.update_idletasks()
        values = [app.effective_tree.item(item, "values") for item in app.effective_tree.get_children()]
        text = "\n".join(" ".join(map(str, row)) for row in values)
        assert "-mmt=2" in text
        assert "-md=32m" in text
        assert "700.00 MiB" in text
        assert "内存策略范围" in text and "线程设置范围" in text
        assert "Memory policy scope" not in text
    finally:
        app.task_summary = None
