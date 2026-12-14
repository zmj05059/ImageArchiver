# Both slots share the analysis and runtime. Each has a single program entry script.
import json
import os
from pathlib import Path

from PyInstaller.utils.hooks import copy_metadata

config = json.loads(Path(os.environ["IA_SOURCE_BUILD_CONFIG"]).read_text(encoding="utf-8"))
root = Path(config["root"])
packaging = root / "packaging"
cli_entry = root / "image_archiver_cli.py"
gui_entry = root / "image_archiver_gui.py"
a = Analysis(
    [str(cli_entry), str(gui_entry)],
    pathex=[str(root / "src")],
    binaries=[tuple(item) for item in config["binaries"]],
    datas=[tuple(item) for item in config["data"]] + copy_metadata("Pillow"),
    hiddenimports=["image_archiver.gui", "image_archiver.cli", "image_archiver.cpu_monitor",
                   "image_archiver.recognizable", "image_archiver.user_data"],
    hookspath=[str(packaging / "hooks")],
    runtime_hooks=[],
    excludes=[],
    optimize=0,
)
pyz = PYZ(a.pure)


def scripts_for(selected, other):
    rows = [row for row in a.scripts if Path(row[1]).resolve() != other.resolve()]
    if sum(Path(row[1]).resolve() == selected.resolve() for row in rows) != 1:
        raise ValueError(f"Expected one entry script for {selected.name}")
    return rows


cli = EXE(
    pyz, scripts_for(cli_entry, gui_entry), [], exclude_binaries=True,
    name="ImageArchiver", console=True, upx=False, strip=False,
    version=str(packaging / "version_info.txt"), icon=config["icon"],
    uac_admin=False, uac_uiaccess=False,
)
gui = EXE(
    pyz, scripts_for(gui_entry, cli_entry), [], exclude_binaries=True,
    name="ImageArchiverGUI", console=False, upx=False, strip=False,
    version=str(packaging / "version_info_gui.txt"), icon=config["icon"],
    uac_admin=False, uac_uiaccess=False,
)
coll = COLLECT(cli, gui, a.binaries, a.datas, upx=False, strip=False,
               name=f"ImageArchiver-{config['version']}")
