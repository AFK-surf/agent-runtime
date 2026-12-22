"""Package release binaries without inheriting host metadata."""
import gzip
from pathlib import Path
import sys
import tarfile
import zipfile

archive, *inputs = map(Path, sys.argv[1:])
for path in inputs:
    if path.is_symlink() or not path.is_file():
        sys.exit(f"Expected a regular file: {path}")

if archive.suffix == ".zip":
    with zipfile.ZipFile(archive, "w") as out:
        for path in sorted(inputs, key=lambda p: p.name):
            entry = zipfile.ZipInfo(path.name)  # ZIP epoch, 1980-01-01
            entry.create_system = 3
            entry.external_attr = 0o100755 << 16
            out.writestr(entry, path.read_bytes(), compress_type=zipfile.ZIP_DEFLATED)
else:
    with archive.open("wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.USTAR_FORMAT) as out:
            for path in sorted(inputs, key=lambda p: p.name):
                entry = tarfile.TarInfo(path.name)
                entry.mode = 0o755
                entry.size = path.stat().st_size
                with path.open("rb") as source:
                    out.addfile(entry, source)
