"""One publication boundary for the web UI, OPDS and WebDAV."""
import os
import re
import stat
from pathlib import Path
from typing import Iterator


_FORMATS = {".txt", ".epub", ".json"}
_HIDDEN = (stat.FILE_ATTRIBUTE_HIDDEN | stat.FILE_ATTRIBUTE_SYSTEM
           | stat.FILE_ATTRIBUTE_REPARSE_POINT)
# Reject invalid XML/URL characters and separators that cannot round-trip
# through the single-filename download route on every supported platform.
_INVALID_NAME = re.compile(r"[\\\x00-\x1f\ud800-\udfff\ufffe\uffff]")


def _publishable(path, info):
    return (not path.name.startswith(".")
            and path.suffix.lower() in _FORMATS
            and not _INVALID_NAME.search(path.name)
            and stat.S_ISREG(info.st_mode)
            and not (getattr(info, "st_file_attributes", 0) & _HIDDEN))


def is_library_file(path) -> bool:
    """Check a direct child of the library before resolving any symlinks."""
    path = Path(path)
    try:
        return _publishable(path, path.lstat())
    except (OSError, ValueError):
        return False


def iter_library_files(directory) -> Iterator[Path]:
    """Yield published files, ignoring entries that disappear during a refresh."""
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                path = Path(entry.path)
                try:
                    if _publishable(path, entry.stat(follow_symlinks=False)):
                        yield path
                except OSError:
                    continue
    except (FileNotFoundError, NotADirectoryError):
        return
