"""The browser app: add videos, check captions next to a video preview, make the Shorts.

Runs on this PC only (127.0.0.1), standard library only. The clip folders the pipeline writes are the only state,
so clips made from the sheet or the command line show up here too, and the other way round."""

from __future__ import annotations

import json
import mimetypes
import queue
import re
import threading
import time
import webbrowser
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import captions, sheet
from .config import load_config
from .pipeline import Reporter, make, render_clip
from .util import ClipperError

PAGE = Path(__file__).with_name("web_index.html")
FILES = {"clip.mp4", "clip_nomusic.mp4", "preview.jpg", "thumb.jpg"}


class WebReporter(Reporter):
    def __init__(self, log: list[str]):
        self.log = log

    @contextmanager
    def step(self, text: str):
        started = time.monotonic()
        self.log.append(f"… {text}")
        yield
        self.log.append(f"✓ {text} ({time.monotonic() - started:.1f}s)")

    def info(self, text: str) -> None:
        self.log.append(f"  {text}")

    def warn(self, text: str) -> None:
        self.log.append(f"! {text}")


class App:
    """The work queue: one job at a time (the speech model and the GPU are shared), in a background thread."""

    def __init__(self, config: Path | None):
        self.config = config
        self.jobs: queue.Queue = queue.Queue()
        self.busy = ""
        self.log: list[str] = []
        threading.Thread(target=self._work, daemon=True).start()

    def cfg(self):
        return load_config(self.config)  # read each time: edits to config.yaml apply without a restart

    def _work(self) -> None:
        while True:
            label, run = self.jobs.get()
            self.busy = label
            self.log.append(f"--- {label}")
            try:
                run(self.cfg(), WebReporter(self.log))
                self.log.append(f"✓ Finished: {label}")
            except Exception as exc:  # noqa: BLE001 - shown to the user; the worker must keep running
                message = str(exc).strip() or type(exc).__name__
                self.log.append(f"✗ {message if isinstance(exc, ClipperError) else type(exc).__name__ + ': ' + message}")
            finally:
                del self.log[:-400]
                self.busy = ""
                self.jobs.task_done()  # pending counts a job until here: no moment where it looks idle

    def add(self, label: str, run) -> None:
        self.jobs.put((label, run))

    def folder(self, clip_id: str) -> Path:
        cfg = self.cfg()
        root = cfg.path(cfg.output_dir).resolve()
        folder = (root / clip_id).resolve()
        if root not in folder.parents or not (folder / "job.json").is_file():
            raise FileNotFoundError(clip_id)
        return folder

    def clips(self) -> list[dict]:
        cfg = self.cfg()
        root = cfg.path(cfg.output_dir)
        found = []
        for job_file in root.glob("*/*/job.json"):
            folder = job_file.parent
            try:
                job = json.loads(job_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            found.append({
                "id": folder.relative_to(root).as_posix(),
                "video": job.get("video", {}).get("title", folder.parent.name),
                "name": folder.name,
                "done": (folder / "clip.mp4").exists(),
                "hook": _read(folder / "hook.txt").strip(),
                "picture": next((n for n in ("preview.jpg", "thumb.jpg") if (folder / n).exists()), ""),
                "time": job_file.stat().st_mtime,
            })
        return sorted(found, key=lambda c: -c["time"])


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig") if path.exists() else ""


def vtt(folder: Path, offset: float) -> str:
    """captions.srt as WebVTT on the downloaded part's timeline, for the browser's video player."""
    def stamp(t: float) -> str:
        return captions._srt_time(t + offset).replace(",", ".")

    blocks = ["WEBVTT", ""]
    for start, end, words in captions.read_srt(folder / "captions.srt"):
        blocks += [f"{stamp(start)} --> {stamp(end)}", words, ""]
    return "\n".join(blocks)


class Handler(BaseHTTPRequestHandler):
    app: App  # set by serve()

    def log_message(self, *args) -> None:  # the terminal shows the work log instead
        pass

    # ---------- safety: this PC only, no other website can drive it ----------
    def _allowed(self) -> bool:
        host = self.headers.get("Host", "")
        port = self.server.server_address[1]
        if host not in (f"127.0.0.1:{port}", f"localhost:{port}"):  # blocks DNS-rebinding pages
            return False
        if self.command == "POST":
            origin = self.headers.get("Origin")
            # JSON can't be posted cross-site without a CORS check, which this server never passes
            return self.headers.get("Content-Type", "").startswith("application/json") and (
                origin is None or origin in (f"http://127.0.0.1:{port}", f"http://localhost:{port}"))
        return True

    def _send(self, status: int, body: bytes | str | dict | list, ctype: str = "application/json") -> None:
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False)
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", ctype if ctype != "application/json" else "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _file(self, path: Path) -> None:
        """Send a file, honouring Range requests so the video player can seek."""
        size = path.stat().st_size
        start, end, status = 0, size - 1, 200
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        if m and (m[1] or m[2]):
            start, end = (int(m[1]), int(m[2]) if m[2] else size - 1) if m[1] else (max(0, size - int(m[2])), size - 1)
            end = min(end, size - 1)
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            status = 206
        self.send_response(status)
        self.send_header("Content-Type", mimetypes.guess_type(path.name)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        try:
            with path.open("rb") as fh:
                fh.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = fh.read(min(1 << 16, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):  # the player jumped elsewhere
            pass

    def _json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        data = json.loads(self.rfile.read(length) or b"{}")
        if not isinstance(data, dict):
            raise ValueError("expected a JSON object")
        return data

    # ---------- requests ----------
    def do_GET(self) -> None:
        if not self._allowed():
            return self._send(403, {"error": "forbidden"})
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        app = self.app
        try:
            if url.path == "/":
                return self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            if url.path == "/api/columns":
                return self._send(200, [{"key": c.key, "header": c.header, "help": c.help, "choices": c.choices}
                                        for c in sheet.COLUMNS if not c.output and c.key != "status"])
            if url.path == "/api/state":
                return self._send(200, {"busy": app.busy, "pending": app.jobs.unfinished_tasks, "log": app.log[-200:]})
            if url.path == "/api/clips":
                return self._send(200, app.clips())
            if url.path == "/api/clip":
                folder = app.folder(q.get("id", ""))
                job = json.loads((folder / "job.json").read_text(encoding="utf-8"))
                return self._send(200, {
                    "captions": _read(folder / "captions.srt"), "hook": _read(folder / "hook.txt"),
                    "post": _read(folder / "post.txt"), "done": (folder / "clip.mp4").exists(),
                    "start": job.get("clip_start", 0), "end": job.get("clip_end", 0),
                    "picture": next((n for n in ("preview.jpg", "thumb.jpg") if (folder / n).exists()), ""),
                    "folder": str(folder),
                })
            if url.path == "/file":
                folder, name = app.folder(q.get("id", "")), q.get("name", "")
                if name == "captions.vtt":
                    job = json.loads((folder / "job.json").read_text(encoding="utf-8"))
                    return self._send(200, vtt(folder, job.get("clip_start", 0)), "text/vtt; charset=utf-8")
                if name == "source":  # the downloaded part of the video, from the cache
                    cfg = app.cfg()
                    cache = cfg.path(cfg.cache_dir).resolve()
                    path = Path(json.loads((folder / "job.json").read_text(encoding="utf-8"))["segment"]).resolve()
                    if cache not in path.parents or not path.is_file():
                        raise FileNotFoundError(name)
                    return self._file(path)
                if name in FILES and (folder / name).is_file():
                    return self._file(folder / name)
            return self._send(404, {"error": "not found"})
        except FileNotFoundError:
            return self._send(404, {"error": "not found"})
        except ClipperError as exc:
            return self._send(400, {"error": str(exc)})

    def do_POST(self) -> None:
        if not self._allowed():
            return self._send(403, {"error": "forbidden"})
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        app = self.app
        try:
            data = self._json()
            if url.path == "/api/make":
                cells = {k: str(v) for k, v in (data.get("cells") or {}).items() if v not in (None, "")}
                job = sheet.parse_row(0, cells, app.cfg())  # same checks and messages as the Excel sheet
                if not job.link:
                    raise ClipperError("Paste a YouTube link (or the path of a video file) first.")
                app.add(f"Make clips: {job.link}", lambda cfg, rep: make(job.link, job.options(), cfg, rep))
                return self._send(202, {"pending": app.jobs.unfinished_tasks})
            if url.path == "/api/save":
                folder = app.folder(q.get("id", ""))
                new = folder / "captions.srt.new"
                new.write_text(str(data.get("captions", "")), encoding="utf-8")
                try:
                    captions.read_srt(new)  # never replace good captions with ones that can't be read
                except ClipperError as exc:
                    new.unlink(missing_ok=True)
                    raise ClipperError(str(exc).replace("captions.srt.new", "captions")) from None
                new.replace(folder / "captions.srt")
                (folder / "hook.txt").write_text(str(data.get("hook", "")).strip() + "\n", encoding="utf-8")
                return self._send(200, {"saved": True})
            if url.path == "/api/render":
                folder = app.folder(q.get("id", ""))
                app.add(f"Make the video: {folder.parent.name} / {folder.name}",
                        lambda cfg, rep: render_clip(folder, cfg, rep))
                return self._send(202, {"pending": app.jobs.unfinished_tasks})
            return self._send(404, {"error": "not found"})
        except FileNotFoundError:
            return self._send(404, {"error": "not found"})
        except (ClipperError, ValueError) as exc:
            return self._send(400, {"error": str(exc)})


def serve(config: Path | None = None, port: int = 8765, open_browser: bool = True) -> ThreadingHTTPServer:
    """Start the app on the first free port from `port`. Returns the server (call serve_forever on it)."""
    handler = type("BoundHandler", (Handler,), {"app": App(config)})
    for candidate in range(port, port + 20):
        try:
            server = ThreadingHTTPServer(("127.0.0.1", candidate), handler)
            break
        except OSError:
            continue
    else:
        raise ClipperError(f"No free port between {port} and {port + 19} for the browser app.")
    if open_browser:
        webbrowser.open(f"http://127.0.0.1:{server.server_address[1]}/")
    return server
