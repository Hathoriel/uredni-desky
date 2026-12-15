"""Upload a snapshot to the hosted server: `uredni-desky publish` runs it.

Usage: uvx --with modal python deploy/push_index.py SNAPSHOT_DIR

The server runs on Modal next to czech-data-agent (its deploy/modal_app.py mounts this volume).
The files go into a new version folder of the `uredni-desky-index` volume, then CURRENT is
pointed at it; a server container reads the version that was current when it started.
"""

import io
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import modal

VOLUME = "uredni-desky-index"
BATCH_BYTES = 50_000_000
ATTEMPTS = 5
VERSIONS_KEPT = 2  # the newest and the one before, for a container that started just before


def _groups(files: list[Path]) -> list[list[Path]]:
    groups: list[list[Path]] = [[]]
    size = 0
    for path in files:
        if groups[-1] and size + path.stat().st_size > BATCH_BYTES:
            groups.append([])
            size = 0
        groups[-1].append(path)
        size += path.stat().st_size
    return groups


def _upload(volume: modal.Volume, group: list[Path], data: Path, name: str) -> None:
    for attempt in range(1, ATTEMPTS + 1):
        try:
            with volume.batch_upload(force=True) as batch:  # force: a retry rewrites a part
                for path in group:
                    batch.put_file(str(path), f"/{name}/{path.relative_to(data)}")
            return
        except Exception as e:  # Modal raises grpclib and its own errors for a lost link
            if attempt == ATTEMPTS:
                raise
            print(f"Upload of {len(group)} files failed ({type(e).__name__}), retrying")
            time.sleep(10 * attempt)


def main(data: Path) -> None:
    if not (data / "desky.sqlite").exists() or not (data / "index" / "meta.json").exists():
        sys.exit(f"{data} holds no snapshot")
    volume = modal.Volume.from_name(VOLUME, create_if_missing=True)
    name = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    files = [p for p in sorted(data.rglob("*")) if p.is_file()]
    for group in _groups(files):
        _upload(volume, group, data, name)
    with volume.batch_upload(force=True) as batch:  # the version is complete before CURRENT
        batch.put_file(io.BytesIO(name.encode()), "/CURRENT")
    versions = sorted(
        e.path for e in volume.listdir("/") if e.type == modal.volume.FileEntryType.DIRECTORY
    )
    for old in versions[:-VERSIONS_KEPT]:
        volume.remove_file(old, recursive=True)
    size = sum(p.stat().st_size for p in files) / 1e6
    print(f"Pushed {name}: {len(files)} files, {size:.0f} MB")


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve())
