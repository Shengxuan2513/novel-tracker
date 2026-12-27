"""Consistent data paths for source checkouts and installed packages."""
import os
from pathlib import Path


def data_dir():
    configured = os.environ.get("NOVEL_TRACKER_DATA_DIR")
    if configured:
        return Path(configured).expanduser().resolve()
    root = Path(__file__).resolve().parent.parent
    if (root / "setup.py").is_file():
        return root
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "NovelTracker"
    return Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "novel-tracker"


def downloads_dir():
    return str(data_dir() / "downloads")


def internal_path(path: Path) -> Path:
    """Allow generated lock and snapshot names to exceed Win32 MAX_PATH."""
    if os.name != "nt":
        return path
    name = os.path.abspath(path)
    # The legacy 260-unit limit includes a terminator. Emoji may use two units.
    units = len(name.encode("utf-16-le", "surrogatepass")) // 2
    if units < 260 or name.startswith(("\\\\?\\", "\\\\.\\")):
        return path
    if name.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + name[2:])
    return Path("\\\\?\\" + name)
