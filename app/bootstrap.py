"""Seed a disposable read-only catalogue on cold start. User data stays in Postgres."""

from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.request import urlopen

from app.seed_catalogue import seed_catalogue

URL = "https://d2ufls9ug2ki79.cloudfront.net/uploaded/1797832421911-twiggy_genie_v1.zip"
DIGEST = "c05d33d4d9099778d618b759b38c6c995690047e83b50cb12ba56ad35ce5c68f"


def ensure_catalogue(path: Path):
    if path.is_file():
        return
    with urlopen(URL, timeout=15) as source:
        content = source.read(8000000)
    if sha256(content).hexdigest() != DIGEST:
        raise RuntimeError("Unexpected organizer dataset")
    with NamedTemporaryFile(suffix=".zip", delete=False) as archive:
        archive.write(content)
    try:
        seed_catalogue(Path(archive.name), path)
    finally:
        Path(archive.name).unlink(missing_ok=True)
