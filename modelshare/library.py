"""The local cache: which files we have, their hashes and torrents."""
import hashlib
import json
import logging
import os
import threading
from dataclasses import dataclass
from pathlib import Path

import libtorrent as lt

from .protocol import make_torrent

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Model:
    sha256: str
    path: Path     # the file itself
    link: Path     # symlink named after the hash, used for seeding
    torrent: Path


def sha256_file(path):
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def find_models(folder):
    """All .safetensors files below folder, including in symlinked subfolders."""
    seen = set()
    for root, dirs, files in os.walk(folder, followlinks=True):
        real = os.path.realpath(root)
        if real in seen:  # guards against symlink loops
            dirs.clear()
            continue
        seen.add(real)
        dirs.sort()
        for name in sorted(files):
            file = Path(root) / name
            if name.endswith(".safetensors") and file.is_file():
                yield file


def _is_current(link, torrent):
    """True if the file still exists and hasn't changed since we hashed it."""
    if not link.is_file() or not torrent.is_file():
        return False
    size = lt.torrent_info(str(torrent)).files().file_size(0)
    return link.stat().st_size == size and link.stat().st_mtime <= torrent.stat().st_mtime


class Library:
    def __init__(self, cache_dir=None):
        default = os.environ.get("MODELSHARE_CACHE", Path.home() / ".cache" / "modelshare")
        self.cache = Path(cache_dir or default)
        self._links = self.cache / "seed"
        self._torrents = self.cache / "torrents"
        self._index = self.cache / "hashes.json"
        self._lock = threading.RLock()

    def _model(self, sha256):
        link = self._links / sha256
        return Model(sha256, link.resolve(), link, self._torrents / f"{sha256}.torrent")

    def get(self, sha256):
        """The model with this hash, or None if we don't have a current copy."""
        model = self._model(sha256)
        return model if _is_current(model.link, model.torrent) else None

    def remove(self, sha256):
        """Stop sharing a file. The file itself is not touched.

        The torrent is kept, so that adding the file again needs no hashing.
        """
        with self._lock:
            self._model(sha256).link.unlink(missing_ok=True)

    def models(self):
        """All models that can be seeded."""
        for torrent in sorted(self._torrents.glob("*.torrent")):
            if not self._model(torrent.stem).link.is_symlink():
                continue  # removed by the user
            model = self.get(torrent.stem)
            if model:
                yield model
            else:
                log.warning("Skipping %s: missing or changed", self._model(torrent.stem).path)

    def add(self, path, sha256=None):
        """Add a file and return its Model. Only hashes it if we haven't before.

        Pass sha256 only if you have already verified it for this file.
        """
        with self._lock:
            path = Path(path).resolve()
            self._links.mkdir(parents=True, exist_ok=True)
            self._torrents.mkdir(parents=True, exist_ok=True)
            index = self._load_index()
            stat = path.stat()
            stamp = {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns}

            entry = index.get(str(path))
            if entry and all(entry[key] == value for key, value in stamp.items()):
                known = entry["sha256"]
                model = self._model(known)
                if model.torrent.is_file():
                    # If the linked copy is gone or changed, link this one instead.
                    if not _is_current(model.link, model.torrent):
                        self._point_link(model.link, path)
                        model.torrent.touch()
                    self._save(index, path, stamp, known)
                    return self._model(known)

            # A link from before hashes.json existed.
            for link in self._links.iterdir():
                if link.resolve() == path and self.get(link.name):
                    self._save(index, path, stamp, link.name)
                    return self._model(link.name)

            log.info("Hashing %s", path.name)
            sha256 = sha256 or sha256_file(path)
            model = self._model(sha256)
            self._point_link(model.link, path)
            model.torrent.write_bytes(make_torrent(self._links, sha256))
            self._save(index, path, stamp, sha256)
            return self._model(sha256)

    @staticmethod
    def _point_link(link, path):
        link.unlink(missing_ok=True)
        link.symlink_to(path)

    def _load_index(self):
        if not self._index.exists():
            return {}
        index = json.loads(self._index.read_text())
        # Convert entries saved in the old [size, mtime_ns, sha256] form.
        return {name: dict(zip(("size", "mtime_ns", "sha256"), e)) if isinstance(e, list) else e
                for name, e in index.items()}

    def _save(self, index, path, stamp, sha256):
        index[str(path)] = {**stamp, "sha256": sha256}
        temporary = self._index.with_suffix(".tmp")
        temporary.write_text(json.dumps(index, indent=1))
        temporary.replace(self._index)
