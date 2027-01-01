"""The network side: one BitTorrent session that seeds and downloads."""
import logging
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import libtorrent as lt

from .errors import Cancelled, ModelShareError, NotFound
from .library import Library, Model, sha256_file
from .protocol import (SALT, check_sha256, has_expected_layout, infohash_of,
                       record_keys)

log = logging.getLogger(__name__)

REPUBLISH_SECONDS = 15 * 60


@dataclass(frozen=True)
class Progress:
    fraction: float
    peers: int
    bytes_per_second: int


@dataclass(frozen=True)
class Share:
    model: Model
    published: bool
    peers: int
    upload_bytes_per_second: int


@dataclass
class _Seed:
    model: Model
    handle: object
    infohash: bytes
    published_at: float = 0
    stored: bool = False


class Node:
    """Thread safe. A background thread publishes records and handles replies."""

    def __init__(self, library: Library | None = None, settings: dict | None = None):
        self.library = library or Library()
        options = {
            "listen_interfaces": "0.0.0.0:6881,[::]:6881",
            "alert_mask": lt.alert.category_t.dht_notification
            | lt.alert.category_t.error_notification
            | lt.alert.category_t.storage_notification,
            "enable_dht": True,
            "enable_upnp": True,
            "enable_natpmp": True,
        }
        options.update(settings or {})
        self.session = lt.session(options)
        self._lock = threading.RLock()
        self._seeds = {}      # sha256 -> _Seed
        self._records = {}    # public key -> infohash
        self._flushed = []    # handles whose data is on disk
        self._downloading = set()
        self._ready_at = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        self._stop.set()
        self._thread.join()
        self._seeds.clear()
        self.session = None

    # Seeding

    def seed(self, model: Model):
        with self._lock:
            if model.sha256 in self._seeds:
                return
            params = lt.add_torrent_params()
            params.ti = lt.torrent_info(str(model.torrent))
            params.save_path = str(model.link.parent)
            params.flags |= lt.torrent_flags.seed_mode
            params.flags &= ~(lt.torrent_flags.auto_managed | lt.torrent_flags.paused)
            handle = self.session.add_torrent(params)
            self._seeds[model.sha256] = _Seed(model, handle, infohash_of(params.ti))

    def unshare(self, sha256):
        """Stop seeding a model, also after a restart."""
        with self._lock:
            seed = self._seeds.pop(sha256, None)
            if seed:
                self.session.remove_torrent(seed.handle)
        self.library.remove(sha256)

    def seed_library(self):
        """Seed everything in the library. Returns the models."""
        models = list(self.library.models())
        for model in models:
            self.seed(model)
        return models

    def status(self):
        """(models published, models seeded, connected peers, upload bytes/s)."""
        with self._lock:
            seeds = list(self._seeds.values())
        states = [seed.handle.status() for seed in seeds]
        return (sum(seed.stored for seed in seeds), len(seeds),
                sum(s.num_peers for s in states), sum(s.upload_rate for s in states))

    def shares(self):
        """The state of every seeded model."""
        with self._lock:
            seeds = list(self._seeds.values())
        result = []
        for seed in seeds:
            state = seed.handle.status()
            result.append(Share(seed.model, seed.stored, state.num_peers, state.upload_rate))
        return result

    # Downloading

    def lookup(self, sha256, timeout=120, cancel=None):
        """Return the infohash that seeders published for this file."""
        sha256 = check_sha256(sha256)
        _, public = record_keys(sha256)
        cancel = cancel or threading.Event()
        deadline = time.monotonic() + timeout
        ask_at = 0
        while time.monotonic() < deadline:
            with self._lock:
                if public in self._records:
                    return self._records.pop(public)
            if self._ready() and time.monotonic() >= ask_at:
                self.session.dht_get_mutable_item(public, SALT)
                ask_at = time.monotonic() + 10
            if cancel.wait(0.2):
                raise Cancelled("Lookup cancelled.")
        if not self._ready():
            raise ModelShareError("Cannot reach the DHT. Is UDP blocked?")
        raise NotFound("Nobody is sharing this file.")

    def download(self, sha256, target, on_progress=None, cancel=None) -> Model:
        """Download to target, verify it, add it to the library and seed it.

        Blocks until done. Set the `cancel` event to stop from another thread;
        the .part file is kept, so that the download can be resumed.
        """
        sha256 = check_sha256(sha256)
        target = Path(target).resolve()
        if target.exists():
            raise FileExistsError(f"{target} already exists.")
        with self._lock:
            if sha256 in self._downloading or sha256 in self._seeds:
                raise ModelShareError("This file is already being downloaded or seeded.")
            self._downloading.add(sha256)
        try:
            cancel = cancel or threading.Event()
            infohash = self.lookup(sha256, cancel=cancel)
            part = target.with_name(f"{target.name}.part")
            self._fetch(sha256, infohash, part, on_progress, cancel)
            if sha256_file(part) != sha256:
                part.unlink()
                raise ModelShareError("Hash mismatch, file deleted.")
            part.replace(target)
            model = self.library.add(target, sha256)
            self.seed(model)
            return model
        finally:
            with self._lock:
                self._downloading.discard(sha256)

    def _fetch(self, sha256, infohash, part, on_progress, cancel):
        part.parent.mkdir(parents=True, exist_ok=True)
        params = lt.parse_magnet_uri(f"magnet:?xt=urn:btmh:1220{infohash.hex()}")
        params.save_path = str(part.parent)
        params.renamed_files = {0: part.name}
        params.flags &= ~(lt.torrent_flags.auto_managed | lt.torrent_flags.paused)
        handle = self.session.add_torrent(params)
        try:
            checked = False
            while True:
                status = handle.status()
                if status.errc.value():
                    raise ModelShareError(f"Torrent error: {status.errc.message()}")
                if not checked and status.has_metadata:
                    if not has_expected_layout(handle.torrent_file(), sha256):
                        raise ModelShareError("The record points to the wrong torrent.")
                    checked = True
                if checked and status.is_seeding:
                    break
                if on_progress:
                    on_progress(Progress(status.progress, status.num_peers,
                                         status.download_rate))
                if cancel.wait(1):
                    raise Cancelled("Download cancelled.")
            self._flush(handle)
        finally:
            self.session.remove_torrent(handle)

    def _flush(self, handle, timeout=120):
        handle.flush_cache()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                if handle in self._flushed:
                    self._flushed.remove(handle)
                    return
            time.sleep(0.1)
        raise ModelShareError("Timed out writing the file to disk.")

    # Background thread

    def _ready(self):
        """True a few seconds after joining the DHT, once it knows more nodes."""
        return self._ready_at is not None and time.monotonic() >= self._ready_at

    def _run(self):
        while not self._stop.is_set():
            if self._ready_at is None and self.session.status().dht_nodes > 0:
                self._ready_at = time.monotonic() + 3
            self.session.wait_for_alert(200)
            for alert in self.session.pop_alerts():
                self._handle(alert)
            if self._ready():
                self._publish_due()

    def _handle(self, alert):
        # Alerts are only valid until the next pop_alerts, so copy what we need.
        with self._lock:
            if isinstance(alert, lt.dht_mutable_item_alert):
                value = alert.item
                if isinstance(value, dict):
                    value = value.get("value")
                if isinstance(value, bytes) and len(value) == 32:
                    self._records[bytes(alert.key)] = value
            elif isinstance(alert, lt.cache_flushed_alert):
                self._flushed.append(alert.handle)
            elif isinstance(alert, lt.dht_put_alert) and alert.num_success:
                public = bytes(alert.public_key)
                for sha256, seed in self._seeds.items():
                    if record_keys(sha256)[1] == public:
                        seed.stored = True

    def _publish_due(self):
        with self._lock:
            now = time.monotonic()
            for sha256, seed in self._seeds.items():
                if seed.published_at and now - seed.published_at < REPUBLISH_SECONDS:
                    continue
                private, public = record_keys(sha256)
                self.session.dht_put_mutable_item(private, public, seed.infohash, SALT)
                seed.handle.force_dht_announce()
                seed.published_at = now
