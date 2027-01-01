#!/usr/bin/env python3
"""Share model files knowing only their SHA-256.

    python modelshare-cli.py seed <file|folder> ...    # add and seed
    python modelshare-cli.py seed                      # seed everything added before
    python modelshare-cli.py get <sha256> [filename] [-o output-folder]
"""
import argparse
import logging
import time
from pathlib import Path

from modelshare import Library, ModelShareError, Node, find_models


def seed(paths):
    library = Library()
    for path in map(Path, paths):
        for file in find_models(path) if path.is_dir() else [path]:
            library.add(file)

    with Node(library) as node:
        models = node.seed_library()
        if not models:
            raise ModelShareError("Nothing to seed. Add a file or folder: seed <path>")
        for model in models:
            print(f"{model.sha256}  {model.path.name}")
        while True:
            published, total, peers, up = node.status()
            print(f"\rpublished: {published}/{total}  peers: {peers}  "
                  f"up: {up // 1024} KiB/s   ", end="", flush=True)
            time.sleep(1)


def get(sha256, output, filename):
    def show(p):
        print(f"\r{p.fraction:6.1%}  peers: {p.peers}  "
              f"down: {p.bytes_per_second // 1024} KiB/s   ", end="", flush=True)

    with Node() as node:
        model = node.download(sha256, Path(output) / (filename or sha256.lower()), show)
    print(f"\nSaved to {model.path}")


def main():
    parser = argparse.ArgumentParser(description="Share model files by SHA-256.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("seed").add_argument("paths", nargs="*")
    get_parser = commands.add_parser("get")
    get_parser.add_argument("sha256")
    get_parser.add_argument("filename", nargs="?", help="default: the SHA-256")
    get_parser.add_argument("-o", "--output", default=".")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        if args.command == "seed":
            seed(args.paths)
        else:
            get(args.sha256, args.output, args.filename)
    except (ModelShareError, OSError, ValueError) as error:
        raise SystemExit(f"\n{error}")
    except KeyboardInterrupt:
        print()


if __name__ == "__main__":
    main()
