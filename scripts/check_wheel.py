"""Check that both the web UI and the source rules ship in the wheel."""
from pathlib import Path
import sys
from tarfile import open as open_tar
from zipfile import ZipFile


def check_wheel(directory):
    root = Path(__file__).resolve().parents[1]
    wheels = list(Path(directory).glob("novel_tracker-*.whl"))
    if len(wheels) != 1:
        raise ValueError(f"Expected one NovelTracker wheel, got {len(wheels)}")
    assets = {path.relative_to(root).as_posix(): path for pattern in (
        "core/dashboard/*.html", "core/dashboard/*.css", "core/dashboard/*.js", "sources/rules/*.json"
    ) for path in root.glob(pattern)}
    assets["core/dashboard/novel_relay.user.js"] = root / "scripts/novel_relay.user.js"
    with ZipFile(wheels[0]) as wheel:
        for filename, source in assets.items():
            if wheel.read(filename) != source.read_bytes():
                raise ValueError(f"Stale resource: {filename}")
        for name in wheel.namelist():
            if name.startswith(("downloads/", "storage/")) or Path(name).name in {
                "watchlist.json", "config.json", "source_cache.json"
            }:
                raise ValueError(f"Unexpected local data: {name}")
    print(f"Verified {len(assets)} assets in {wheels[0].name}")
    for source in Path(directory).glob("novel_tracker-*.tar.gz"):
        with open_tar(source) as archive:
            members = {name.partition("/")[2] for name in archive.getnames()}
            required = {f"scripts/{name}.py" for name in (
                "book_health_auditor", "gap_filler", "incremental_updater", "check_wheel"
            )}
            missing = required - members
            if missing:
                raise ValueError(f"Missing source archive tools: {sorted(missing)}")
            if any(name.startswith(("downloads/", "storage/")) or Path(name).name in {
                "watchlist.json", "source_cache.json", "config.json"
            } for name in members):
                raise ValueError(f"Unexpected local data in {source.name}")
        print(f"Verified source archive tools in {source.name}")


if __name__ == "__main__":
    check_wheel(sys.argv[1] if len(sys.argv) > 1 else "dist")
