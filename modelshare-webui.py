#!/usr/bin/env python3
"""Web interface for modelshare.

    pip install gradio
    python modelshare-webui.py [-o download-folder]
"""
import argparse
import collections
import logging
import threading
import time
from pathlib import Path

import gradio as gr

from modelshare import Cancelled, Library, Node, check_sha256, find_models

SHARE_HEADERS = ["File", "SHA-256", "Published", "Peers", "Upload KiB/s"]
# Column widths; the last one is the button.
SHARE_WIDTHS = [3, 5, 2, 1, 2, 2]
DOWNLOAD_HEADERS = ["SHA-256", "Saved as", "Status", "Progress", "Peers", "Download KiB/s"]
DOWNLOAD_WIDTHS = [4, 3, 3, 2, 1, 2, 2]


class LogBuffer(logging.Handler):
    """Keeps the latest log messages for the live view."""

    def __init__(self):
        super().__init__(logging.INFO)
        self.lines = collections.deque(maxlen=20)
        self.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%H:%M:%S"))

    def emit(self, record):
        self.lines.append(self.format(record))


class App:
    def __init__(self, output):
        self.output = Path(output).resolve()
        self.log = LogBuffer()
        logger = logging.getLogger("modelshare")
        logger.setLevel(logging.INFO)
        logger.addHandler(self.log)
        self.node = Node(Library())
        self.adding = {}     # path -> status text
        self.downloads = {}  # sha256 -> row
        self.cancels = {}    # sha256 -> Event
        # Seeding what we already have happens in the background.
        threading.Thread(target=self.node.seed_library, daemon=True).start()

    def add(self, text):
        path = Path(text.strip()).expanduser()
        if not text.strip() or not path.exists():
            raise gr.Error("No such file or folder.")
        key = str(path.resolve())
        if self.adding.get(key) != "working":
            self.adding[key] = "working"
            threading.Thread(target=self._add, args=(path, key), daemon=True).start()
        return ""

    def _add(self, path, key):
        try:
            files = list(find_models(path)) if path.is_dir() else [path]
            for file in files:
                self.node.seed(self.node.library.add(file))
            self.adding[key] = f"added {len(files)} file(s)"
        except Exception as error:  # show it in the UI
            self.adding[key] = f"failed: {error}"

    def download(self, sha256, filename):
        try:
            sha256 = check_sha256(sha256.strip())
        except ValueError as error:
            raise gr.Error(str(error))
        filename = filename.strip() or sha256
        if Path(filename).name != filename:
            raise gr.Error("Enter a file name without folders.")
        if sha256 in self.cancels:
            raise gr.Error("Already downloading that file.")
        self.cancels[sha256] = threading.Event()
        self.downloads[sha256] = [sha256, filename, "searching", "0%", 0, 0]
        threading.Thread(target=self._download, args=(sha256, filename), daemon=True).start()
        return "", ""

    def _download(self, sha256, filename):
        row = self.downloads[sha256]

        def show(p):
            row[2:] = ["downloading", f"{p.fraction:.1%}", p.peers, p.bytes_per_second // 1024]

        try:
            self.node.download(sha256, self.output / filename, show, self.cancels[sha256])
            row[2:] = ["done", "100%", 0, 0]
        except Cancelled:
            row[2], row[5] = "cancelled", 0
        except Exception as error:  # show it in the UI
            row[2], row[5] = f"failed: {error}", 0
        finally:
            del self.cancels[sha256]

    def cancel(self, sha256):
        event = self.cancels.get(sha256.strip().lower())
        if not event:
            raise gr.Error("No active download with that SHA-256.")
        event.set()

    def unshare(self, sha256):
        self.node.unshare(sha256)
        logging.getLogger("modelshare").info("Stopped sharing %s", sha256[:12])

    def shared(self):
        """One list per seeded model, in the order of SHARE_HEADERS."""
        return sorted([s.model.path.name, s.model.sha256, "yes" if s.published else "not yet",
                       s.peers, s.upload_bytes_per_second // 1024] for s in self.node.shares())

    def live(self):
        published, total, peers, up = self.node.status()
        down = sum(row[5] for row in list(self.downloads.values()))
        summary = (f"{time.strftime('%H:%M:%S')}  published: {published}/{total}  "
                   f"peers: {peers}  up: {up // 1024} KiB/s  down: {down} KiB/s")
        return "\n".join([summary, "", *list(self.log.lines)])

    def state(self):
        adding = "\n".join(f"{path}: {status}" for path, status in list(self.adding.items()))
        # Copies, so that Gradio notices when a row has changed.
        return [list(row) for row in list(self.downloads.values())], adding


def row_list(state, headers, widths, key_column, label, action, empty, enabled=lambda row: True):
    """Draw the rows in `state`, each ending with a button that calls action(sha256)."""

    # show_progress="hidden" stops the border flashing on every update.
    @gr.render(inputs=state, show_progress="hidden")
    def draw(rows):
        if not rows:
            gr.Markdown(empty)
            return
        with gr.Row(equal_height=True, key="header"):
            for column, title in enumerate([*headers, ""]):
                with gr.Column(scale=widths[column], min_width=60, key=f"header-{column}"):
                    gr.Markdown(f"**{title}**" if title else "")
        for row in rows:
            sha256 = row[key_column]
            with gr.Row(equal_height=True, key=sha256):
                for column, value in enumerate(row):
                    # preserved_by_key=None lets the text change when redrawn.
                    gr.Textbox(str(value), show_label=False, container=False,
                               interactive=False, scale=widths[column], min_width=60,
                               key=f"{sha256}-{column}", preserved_by_key=None)
                button = gr.Button(label, size="sm", scale=widths[-1], min_width=60,
                                   interactive=enabled(row), key=f"{sha256}-button",
                                   preserved_by_key=None)
                button.click(lambda sha256=sha256: action(sha256), None, None)


def build(app):
    with gr.Blocks(title="modelshare") as ui:
        gr.Markdown("# modelshare")
        live = gr.Code(label="Live", language=None, interactive=False)

        gr.Markdown("## Share")
        path = gr.Textbox(label="File or folder on this computer")
        add = gr.Button("Share")
        adding = gr.Textbox(label="Added", interactive=False)
        shared = gr.State([])
        row_list(shared, SHARE_HEADERS, SHARE_WIDTHS, 1, "Unshare", app.unshare,
                 "Nothing is shared yet.")

        gr.Markdown(f"## Download\nSaved to `{app.output}`")
        sha256 = gr.Textbox(label="SHA-256")
        filename = gr.Textbox(label="File name (optional)")
        download = gr.Button("Download", variant="primary")
        downloads = gr.State([])
        row_list(downloads, DOWNLOAD_HEADERS, DOWNLOAD_WIDTHS, 0, "Cancel", app.cancel,
                 "No downloads yet.",
                 enabled=lambda row: row[2] in ("searching", "downloading"))

        add.click(app.add, path, path)
        download.click(app.download, [sha256, filename], [sha256, filename])
        outputs = [downloads, adding]
        gr.Timer(2).tick(app.state, None, outputs, show_progress="hidden")
        ui.load(app.state, None, outputs)
        gr.Timer(1).tick(app.live, None, live, show_progress="hidden")
        gr.Timer(2).tick(app.shared, None, shared, show_progress="hidden")
        ui.load(app.shared, None, shared)
    return ui


def main():
    parser = argparse.ArgumentParser(description="Web interface for modelshare.")
    parser.add_argument("-o", "--output", default="downloads", help="download folder")
    args = parser.parse_args()
    app = App(args.output)
    try:
        build(app).launch()  # only reachable from this computer
    finally:
        app.node.close()


if __name__ == "__main__":
    main()
