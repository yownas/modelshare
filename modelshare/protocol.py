"""Everything two peers must agree on: the torrent layout and the DHT record."""
import hashlib
import warnings
from pathlib import Path

import libtorrent as lt
from nacl.signing import SigningKey

warnings.filterwarnings("ignore", category=DeprecationWarning)

# Changing any of these changes the infohash or the record, and splits the swarm.
PIECE_SIZE = 16 * 1024 * 1024
KEY_DOMAIN = b"modelshare v1:"
SALT = b"infohash"


def check_sha256(value):
    value = value.lower()
    if len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
        raise ValueError("Expected the full 64 character SHA-256.")
    return value


def record_keys(sha256):
    """The DHT key pair (private, public) that everyone derives from the hash."""
    seed = hashlib.sha256(KEY_DOMAIN + bytes.fromhex(sha256)).digest()
    public = bytes(SigningKey(seed).verify_key)
    # libtorrent wants the expanded ed25519 private key.
    private = bytearray(hashlib.sha512(seed).digest())
    private[0] &= 248
    private[31] &= 63
    private[31] |= 64
    return bytes(private), public


def make_torrent(folder: Path, name: str) -> bytes:
    """Deterministic v2 torrent: the same content always gives the same infohash."""
    files = lt.file_storage()
    files.add_file(name, (folder / name).stat().st_size)
    creator = lt.create_torrent(files, PIECE_SIZE, lt.create_torrent.v2_only)
    lt.set_piece_hashes(creator, str(folder))
    return lt.bencode(creator.generate())


def infohash_of(info) -> bytes:
    return bytes.fromhex(str(info.info_hashes().v2))


def has_expected_layout(info, sha256):
    """A torrent from a DHT record must hold exactly one file, named by its hash."""
    files = info.files()
    names = [files.file_path(i) for i in range(files.num_files())
             if not files.file_flags(i) & lt.file_storage.flag_pad_file]
    return names == [sha256]
