#!/usr/bin/env python3
"""Share model files knowing only their SHA-256.

    pip install libtorrent pynacl
    python modelshare.py seed model.safetensors models/   # add and seed
    python modelshare.py seed                             # seed everything added before
    python modelshare.py get <sha256> [filename] [-o output-folder]
"""
import argparse
import hashlib
import json
import os
import time
import warnings
from pathlib import Path

import libtorrent as lt
from nacl.signing import SigningKey

warnings.filterwarnings("ignore", category=DeprecationWarning)

# Changing any of these changes the infohash or the record, and splits the swarm.
PIECE_SIZE = 16 * 1024 * 1024
KEY_DOMAIN = b"modelshare v1:"
SALT = b"infohash"

CACHE = Path(os.environ.get("MODELSHARE_CACHE", Path.home() / ".cache" / "modelshare"))
REPUBLISH_SECONDS = 15 * 60


def sha256_file(path):
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def record_keys(sha256):
    """Everyone who knows the file hash derives the same DHT key pair."""
    seed = hashlib.sha256(KEY_DOMAIN + bytes.fromhex(sha256)).digest()
    public = bytes(SigningKey(seed).verify_key)
    # libtorrent wants the expanded ed25519 private key.
    private = bytearray(hashlib.sha512(seed).digest())
    private[0] &= 248
    private[31] &= 63
    private[31] |= 64
    return bytes(private), public


def make_torrent(folder, name):
    """Deterministic v2 torrent: the same content always gives the same infohash."""
    files = lt.file_storage()
    files.add_file(name, (folder / name).stat().st_size)
    creator = lt.create_torrent(files, PIECE_SIZE, lt.create_torrent.v2_only)
    lt.set_piece_hashes(creator, str(folder))
    return lt.bencode(creator.generate())


def new_session(extra=None):
    settings = {
        "listen_interfaces": "0.0.0.0:6881,[::]:6881",
        "alert_mask": lt.alert.category_t.dht_notification
        | lt.alert.category_t.error_notification,
        "enable_dht": True,
        "enable_upnp": True,
        "enable_natpmp": True,
    }
    settings.update(extra or {})
    return lt.session(settings)


def wait_for_dht(session, timeout=60):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if session.status().dht_nodes > 0:
            time.sleep(3)  # let the routing table fill up
            return
        time.sleep(0.5)
    raise SystemExit("Cannot reach the DHT. Is UDP blocked?")


def publish(session, sha256, infohash):
    private, public = record_keys(sha256)
    session.dht_put_mutable_item(private, public, infohash, SALT)


def lookup(session, sha256, timeout=120):
    """Return the infohash that seeders published for this file."""
    _, public = record_keys(sha256)
    deadline = time.time() + timeout
    while time.time() < deadline:
        session.dht_get_mutable_item(public, SALT)
        retry_at = time.time() + 10
        while time.time() < retry_at:
            session.wait_for_alert(500)
            for alert in session.pop_alerts():
                if isinstance(alert, lt.dht_mutable_item_alert) and alert.key == public:
                    value = alert.item
                    if isinstance(value, dict):
                        value = value.get("value")
                    if isinstance(value, bytes) and len(value) == 32:
                        return value
    raise SystemExit("Nobody is sharing this file.")


def is_current(link, torrent):
    """True if the file still exists and hasn't changed since we hashed it."""
    if not link.is_file() or not torrent.is_file():
        return False
    size = lt.torrent_info(str(torrent)).files().file_size(0)
    return link.stat().st_size == size and link.stat().st_mtime <= torrent.stat().st_mtime


def remember(path, sha256=None):
    """Save a link to the file and its .torrent, so later runs can skip hashing."""
    path = Path(path).resolve()
    links, torrents = CACHE / "seed", CACHE / "torrents"
    links.mkdir(parents=True, exist_ok=True)
    torrents.mkdir(parents=True, exist_ok=True)

    # Every path hashed so far, including copies that no link points to.
    index_file = CACHE / "hashes.json"
    index = json.loads(index_file.read_text()) if index_file.exists() else {}
    stat = path.stat()
    stamp = {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns}
    # Convert entries saved in the old [size, mtime_ns, sha256] form.
    index = {name: dict(zip(("size", "mtime_ns", "sha256"), e)) if isinstance(e, list) else e
             for name, e in index.items()}

    def save(sha256):
        index[str(path)] = {**stamp, "sha256": sha256}
        index_file.write_text(json.dumps(index, indent=1))

    def point_link(sha256):
        link = links / sha256
        link.unlink(missing_ok=True)
        link.symlink_to(path)
        return link

    entry = index.get(str(path))
    if entry and all(entry[key] == value for key, value in stamp.items()):
        torrent = torrents / f"{entry['sha256']}.torrent"
        if torrent.is_file():
            # If the linked copy is gone or changed, link this one instead.
            if not is_current(links / entry["sha256"], torrent):
                point_link(entry["sha256"])
                torrent.touch()
            save(entry["sha256"])
            return

    # A link from before hashes.json existed.
    for link in links.iterdir():
        if link.resolve() == path and is_current(link, torrents / f"{link.name}.torrent"):
            save(link.name)
            return

    print(f"Hashing {path.name}...")
    sha256 = sha256 or sha256_file(path)
    point_link(sha256)
    # The torrent names the file after its hash, which is the link's name.
    (torrents / f"{sha256}.torrent").write_bytes(make_torrent(links, sha256))
    save(sha256)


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


def seed(paths):
    for path in map(Path, paths):
        for file in find_models(path) if path.is_dir() else [path]:
            remember(file)

    session = new_session()
    models = {}  # sha256 -> (handle, infohash)
    for torrent in sorted((CACHE / "torrents").glob("*.torrent")):
        sha256 = torrent.stem
        link = CACHE / "seed" / sha256
        if not is_current(link, torrent):
            print(f"Skipping {link.resolve()}: missing or changed")
            continue
        params = lt.add_torrent_params()
        params.ti = lt.torrent_info(str(torrent))
        params.save_path = str(link.parent)
        params.flags |= lt.torrent_flags.seed_mode
        params.flags &= ~(lt.torrent_flags.auto_managed | lt.torrent_flags.paused)
        handle = session.add_torrent(params)
        infohash = bytes.fromhex(str(params.ti.info_hashes().v2))
        models[sha256] = (handle, infohash)
        print(f"{sha256}  {link.resolve().name}")
    if not models:
        raise SystemExit("Nothing to seed. Add a file or folder: seed <path>")

    wait_for_dht(session)
    published_at = 0
    stored = set()
    while True:
        if time.time() - published_at > REPUBLISH_SECONDS:
            stored.clear()
            for sha256, (handle, infohash) in models.items():
                publish(session, sha256, infohash)
                handle.force_dht_announce()
            published_at = time.time()
        session.wait_for_alert(1000)
        for alert in session.pop_alerts():
            if isinstance(alert, lt.dht_put_alert) and alert.num_success:
                stored.add(bytes(alert.public_key))
        status = [handle.status() for handle, _ in models.values()]
        print(f"\rpublished: {len(stored)}/{len(models)}  "
              f"peers: {sum(s.num_peers for s in status)}  "
              f"up: {sum(s.upload_rate for s in status) // 1024} KiB/s   ",
              end="", flush=True)


def get(sha256, output, filename=None):
    sha256 = sha256.lower()
    if len(sha256) != 64 or any(c not in "0123456789abcdef" for c in sha256):
        raise SystemExit("Expected the full 64 character SHA-256.")

    target = Path(output).resolve() / (filename or sha256)
    if target.exists():
        raise SystemExit(f"{target} already exists.")
    folder = target.parent
    part = folder / f"{target.name}.part"

    session = new_session()
    wait_for_dht(session)
    print("Looking up the file...")
    infohash = lookup(session, sha256)
    print(f"Infohash: {infohash.hex()}")

    folder.mkdir(parents=True, exist_ok=True)
    params = lt.parse_magnet_uri(f"magnet:?xt=urn:btmh:1220{infohash.hex()}")
    params.save_path = str(folder)
    # Keep the .part suffix until the file is complete and verified.
    params.renamed_files = {0: part.name}
    params.flags &= ~(lt.torrent_flags.auto_managed | lt.torrent_flags.paused)
    handle = session.add_torrent(params)

    checked = False
    while True:
        status = handle.status()
        if status.errc.value():
            raise SystemExit(f"\nTorrent error: {status.errc.message()}")
        if not checked and status.has_metadata:
            # The record could be forged: refuse anything but the expected layout.
            files = handle.torrent_file().files()  # original names
            # libtorrent may add padding entries; only look at real files.
            names = [files.file_path(i) for i in range(files.num_files())
                     if not files.file_flags(i) & lt.file_storage.flag_pad_file]
            if names != [sha256]:
                raise SystemExit("\nThe record points to the wrong torrent.")
            checked = True
        if checked and status.is_seeding:
            break
        print(f"\r{status.progress:6.1%}  peers: {status.num_peers}  "
              f"down: {status.download_rate // 1024} KiB/s   ", end="", flush=True)
        time.sleep(1)

    # Closing the session flushes everything to disk.
    del handle
    del session

    print("\nVerifying...")
    if sha256_file(part) != sha256:
        part.unlink()
        raise SystemExit("Hash mismatch, file deleted.")
    part.replace(target)
    remember(target, sha256)
    print(f"Saved to {target}")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("seed").add_argument("paths", nargs="*")
    get_parser = commands.add_parser("get")
    get_parser.add_argument("sha256")
    get_parser.add_argument("filename", nargs="?", help="default: the SHA-256")
    get_parser.add_argument("-o", "--output", default=".")
    args = parser.parse_args()
    try:
        if args.command == "seed":
            seed(args.paths)
        else:
            get(args.sha256, args.output, args.filename)
    except KeyboardInterrupt:
        print()


if __name__ == "__main__":
    main()
