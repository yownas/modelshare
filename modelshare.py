#!/usr/bin/env python3
"""Share model files knowing only their SHA-256.

    pip install libtorrent pynacl
    python modelshare.py seed model.safetensors
    python modelshare.py get <sha256> [-o output-folder]
"""
import argparse
import hashlib
import os
import shutil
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
    return lt.torrent_info(lt.bencode(creator.generate()))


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


def seed(path):
    path = Path(path).resolve()
    print("Hashing...")
    sha256 = sha256_file(path)

    # The torrent names the file after its hash, so link it under that name.
    folder = CACHE / "seed"
    folder.mkdir(parents=True, exist_ok=True)
    link = folder / sha256
    link.unlink(missing_ok=True)
    link.symlink_to(path)

    info = make_torrent(folder, sha256)
    infohash = bytes.fromhex(str(info.info_hashes().v2))

    session = new_session()
    params = lt.add_torrent_params()
    params.ti = info
    params.save_path = str(folder)
    params.flags |= lt.torrent_flags.seed_mode
    params.flags &= ~(lt.torrent_flags.auto_managed | lt.torrent_flags.paused)
    handle = session.add_torrent(params)

    print(f"SHA-256:  {sha256}")
    print(f"Infohash: {infohash.hex()}")
    wait_for_dht(session)

    published_at = 0
    while True:
        if time.time() - published_at > REPUBLISH_SECONDS:
            publish(session, sha256, infohash)
            handle.force_dht_announce()
            published_at = time.time()
        session.wait_for_alert(1000)
        for alert in session.pop_alerts():
            if isinstance(alert, lt.dht_put_alert):
                print(f"\nRecord stored on {alert.num_success} DHT nodes")
        status = handle.status()
        print(f"\rpeers: {status.num_peers}  up: {status.upload_rate // 1024} KiB/s   ",
              end="", flush=True)


def get(sha256, output):
    sha256 = sha256.lower()
    if len(sha256) != 64 or any(c not in "0123456789abcdef" for c in sha256):
        raise SystemExit("Expected the full 64 character SHA-256.")

    session = new_session()
    wait_for_dht(session)
    print("Looking up the file...")
    infohash = lookup(session, sha256)
    print(f"Infohash: {infohash.hex()}")

    folder = CACHE / "download" / sha256
    folder.mkdir(parents=True, exist_ok=True)
    params = lt.parse_magnet_uri(f"magnet:?xt=urn:btmh:1220{infohash.hex()}")
    params.save_path = str(folder)
    params.flags &= ~(lt.torrent_flags.auto_managed | lt.torrent_flags.paused)
    handle = session.add_torrent(params)

    checked = False
    while True:
        status = handle.status()
        if status.errc.value():
            raise SystemExit(f"\nTorrent error: {status.errc.message()}")
        if not checked and status.has_metadata:
            # The record could be forged: refuse anything but the expected layout.
            files = handle.torrent_file().files()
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
    downloaded = folder / sha256
    if sha256_file(downloaded) != sha256:
        downloaded.unlink()
        raise SystemExit("Hash mismatch, file deleted.")
    target = Path(output) / f"{sha256}.safetensors"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(downloaded, target)
    print(f"Saved to {target}")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("seed").add_argument("file")
    get_parser = commands.add_parser("get")
    get_parser.add_argument("sha256")
    get_parser.add_argument("-o", "--output", default=".")
    args = parser.parse_args()
    try:
        if args.command == "seed":
            seed(args.file)
        else:
            get(args.sha256, args.output)
    except KeyboardInterrupt:
        print()


if __name__ == "__main__":
    main()
