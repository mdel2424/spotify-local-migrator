"""Loopback-only browser interface for the local-file repair workflow."""

import json
import logging
import secrets
import webbrowser
from contextlib import contextmanager
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock, Timer
from time import monotonic
from urllib.parse import urlsplit

import httpx
from pydantic import ValidationError
from typer import BadParameter

from .cli import parse_playlist_argument
from .config import Settings
from .errors import AuthenticationError, MigratorError, StateError
from .local_repair import AudioMatcher, index_audio, select_occurrences, stage_replacements
from .migration.scanner import PlaylistScanner, playlist_summary
from .migration.state import CaptureStore
from .models import PlaylistCapture
from .spotify.auth import SpotifyAuth, TokenStore
from .spotify.client import SpotifyClient

ASSETS = {
    "/": ("index.html", "text/html"),
    "/app.js": ("app.js", "text/javascript"),
    "/style.css": ("style.css", "text/css"),
}
MAX_BODY = 32 * 1024 * 1024
logger = logging.getLogger(__name__)


class Workbench:
    def __init__(self, settings: Settings, origin: str):
        # A cooldown should be actionable in the UI, not leave a fetch waiting for hours.
        self.settings = settings.model_copy(
            update={
                "redirect_uri": origin + "/callback",
                "wait_for_rate_limits": False,
            }
        )
        self.origin = origin
        self.mutex = Lock()
        self.oauth = None
        self.login_message = None
        self.capture = None
        self.generation = None
        self.rows = {}
        self.cached_index = None

    @contextmanager
    def services(self):
        self.settings.require_client_id()
        with httpx.Client(timeout=self.settings.http_timeout, follow_redirects=False) as transport:
            auth = SpotifyAuth(self.settings, transport)
            yield auth, SpotifyClient(self.settings, auth, transport)

    def status(self):
        try:
            token = TokenStore(self.settings.token_path).load()
            connected = token.client_id == self.settings.client_id
        except AuthenticationError:
            connected = False
        message, self.login_message = self.login_message, None
        return {
            "connected": connected,
            "configured": bool(self.settings.client_id),
            "redirect_uri": self.settings.redirect_uri,
            "login_message": message,
        }

    def start_login(self, data):
        client_id = str(data.get("client_id") or "").strip()
        if client_id:
            if len(client_id) > 100 or not client_id.isascii() or not client_id.isalnum():
                raise StateError("Enter the Client ID from your Spotify developer app.")
            self.settings = self.settings.model_copy(update={"client_id": client_id})
        with self.services() as (auth, _):
            request = auth.begin_login()
        self.oauth = (request, monotonic() + 300)
        return {"url": request.url}

    def finish_login(self, path: str) -> None:
        try:
            if self.oauth is None or self.oauth[1] < monotonic():
                raise AuthenticationError("Login expired. Try Connect Spotify again.")
            request = self.oauth[0]
            callback = self.origin + path
            request.callback_code(callback)
            self.oauth = None
            with self.services() as (auth, _):
                auth.finish_login(request, callback)
            self.login_message = "Connected to Spotify with read-only playlist access."
        except MigratorError as exc:
            self.login_message = str(exc)

    def load(self, data):
        if "capture" in data:
            try:
                capture = PlaylistCapture.model_validate(data["capture"])
            except ValidationError as exc:
                raise StateError(
                    "Not a valid playlist capture. Choose a saved original.json."
                ) from exc
            if capture.schema_version != 1 or any(
                entry.playlist_position != position
                or (
                    entry.local_track is not None
                    and entry.local_track.playlist_position != position
                )
                for position, entry in enumerate(capture.entries)
            ):
                raise StateError("The capture has an unsupported version or invalid positions.")
        else:
            playlist = parse_playlist_argument(str(data.get("playlist") or "").strip())
            with self.services() as (_, client):
                capture = PlaylistScanner(client, attempts=self.settings.scan_attempts).scan(
                    playlist
                )
            CaptureStore(self.settings.data_dir).save(capture)
        self.capture = capture
        self.generation = None
        self.rows = {}
        self.capture_id = secrets.token_urlsafe(16)
        return {
            "id": self.capture_id,
            "name": capture.playlist.name,
            "total": len(capture.entries),
            "local": sum(entry.is_local for entry in capture.entries),
            "missing": len(select_occurrences(capture)),
        }

    def scan(self, data):
        if self.capture is None or data.get("capture_id") != self.capture_id:
            raise StateError("Load the playlist again before scanning files.")
        roots = data.get("roots")
        if (
            not isinstance(roots, list)
            or not roots
            or not all(isinstance(root, str) and root.strip() for root in roots)
        ):
            raise StateError("Enter at least one music folder, one per line.")
        mode = data.get("mode")
        positions = data.get("positions", [])
        if (
            mode not in ("missing", "all", "positions")
            or not isinstance(positions, list)
            or (
                mode == "positions"
                and (not positions or any(type(p) is not int for p in positions))
            )
        ):
            raise StateError("Choose a scan mode and enter valid playlist positions if needed.")
        tracks = select_occurrences(
            self.capture,
            positions=positions if mode == "positions" else None,
            all_local=mode == "all",
        )
        rows = {}
        index_summary = None
        if tracks:
            paths = tuple(dict.fromkeys(Path(root).expanduser().resolve() for root in roots))
            if self.cached_index is None or paths != self.cached_index[0] or data.get("refresh"):
                index = index_audio(list(paths))
                self.cached_index = (paths, index, AudioMatcher(index.files))
            _, index, matcher = self.cached_index
            rows = {
                track.playlist_position + 1: (track, matcher.candidates(track)) for track in tracks
            }
            index_summary = {
                "files": len(index.files),
                "unreadable_files": index.unreadable_files,
                "unreadable_directories": index.unreadable_directories,
            }
        self.rows = rows
        self.generation = secrets.token_urlsafe(16)
        return {
            "generation": self.generation,
            "index": index_summary,
            "rows": [
                {
                    "position": position,
                    "title": track.title,
                    "artists": track.artists,
                    "album": track.album,
                    "duration_ms": track.duration_ms,
                    "candidates": [
                        {
                            "path": str(match.audio.path),
                            "title": match.audio.title or match.audio.path.stem,
                            "artists": match.audio.artists,
                            "album": match.audio.album,
                            "duration_ms": match.audio.duration_ms,
                            "source": match.title_source,
                        }
                        for match in matches
                    ],
                }
                for position, (track, matches) in rows.items()
            ],
        }

    def stage(self, data):
        if (
            self.capture is None
            or self.generation is None
            or data.get("generation") != self.generation
        ):
            raise StateError("These results are no longer current. Scan files again.")
        directory = data.get("directory")
        choices = data.get("choices")
        if not isinstance(directory, str) or not directory.strip() or not isinstance(choices, dict):
            raise StateError("Enter a new staging folder and select at least one candidate.")
        selections = []
        for position, (track, candidates) in self.rows.items():
            if str(position) not in choices:
                continue
            choice = choices[str(position)]
            if type(choice) is not int or not 0 <= choice < len(candidates):
                raise StateError("Invalid selection. Review the current results and try again.")
            selections.append((track, candidates[choice].audio))
        if not selections or len(selections) != len(choices):
            raise StateError("Select at least one valid candidate from the current results.")
        path = Path(directory.strip()).expanduser().absolute()
        if not path.parent.is_dir():
            raise StateError("The parent of the staging folder must already exist.")
        stage_replacements(path, self.capture, selections)
        return {
            "directory": str(path),
            "occurrences": len(selections),
            "files": len({audio.path for _, audio in selections}),
        }

    def dispatch(self, path, data):
        if path == "/api/login":
            return self.start_login(data)
        if path == "/api/playlists":
            with self.services() as (_, client):
                playlists = [playlist_summary(raw) for raw in client.playlists()]
            return [{"id": playlist.playlist_id, "name": playlist.name} for playlist in playlists]
        if path == "/api/load":
            return self.load(data)
        if path == "/api/scan":
            return self.scan(data)
        if path == "/api/stage":
            return self.stage(data)
        raise StateError("Unknown workbench action.")


class WorkbenchServer(ThreadingHTTPServer):
    def __init__(self, settings: Settings, port: int):
        super().__init__(("127.0.0.1", port), Handler)
        self.authority = f"127.0.0.1:{self.server_port}"
        self.app = Workbench(settings, f"http://{self.authority}")


class Handler(BaseHTTPRequestHandler):
    server: WorkbenchServer

    def log_message(self, *args):
        # OAuth callback URLs, music paths and playlist info aren't logged.
        pass

    def reply(self, status, content=b"", content_type="application/json", *, location=None):
        self.send_response(status)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; object-src 'none'; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
        )
        if location:
            self.send_header("Location", location)
        self.end_headers()
        if content:
            self.wfile.write(content)

    def json(self, result, status=HTTPStatus.OK):
        self.reply(status, json.dumps(result).encode())

    def allowed_host(self):
        return self.headers.get_all("Host") == [self.server.authority]

    def do_GET(self):
        if not self.allowed_host():
            self.json({"error": "Use the exact loopback URL shown by the workbench."}, 403)
            return
        app = self.server.app
        path = self.path.partition("?")[0]
        if path in ASSETS:
            filename, mime = ASSETS[path]
            self.reply(200, (Path(__file__).with_name("web") / filename).read_bytes(), mime)
        elif path == "/api/status":
            with app.mutex:
                result = app.status()
            self.json(result)
        elif path == "/callback":
            with app.mutex:
                app.finish_login(self.path)
            self.reply(303, location="/")
        else:
            self.json({"error": "Not found."}, 404)

    def do_POST(self):
        app = self.server.app
        if (
            not self.allowed_host()
            or self.headers.get("Origin") != app.origin
            or (self.headers.get("X-Repair-Request") != "workbench")
        ):
            self.json({"error": "Only this loopback workbench may submit actions."}, 403)
            return
        if self.headers.get_content_type() != "application/json":
            self.json({"error": "Expected JSON."}, 415)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_BODY:
                self.json({"error": "The request is empty or exceeds 32 MB."}, 413)
                return
            self.connection.settimeout(20)
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError
        except (ValueError, UnicodeError, TimeoutError, RecursionError):
            self.json({"error": "Could not read the request."}, 400)
            return
        try:
            with app.mutex:
                result = app.dispatch(self.path, data)
        except (MigratorError, BadParameter) as exc:
            self.json({"error": str(exc)}, 400)
        except (OSError, RuntimeError, ValueError):
            logger.debug("Workbench action failed", exc_info=True)
            self.json(
                {
                    "error": "Could not access the selected files or Spotify. Check the paths "
                    "and your connection."
                },
                400,
            )
        else:
            self.json(result)


def run_gui(settings: Settings, *, port: int | None, open_browser: bool) -> None:
    default_port = urlsplit(settings.redirect_uri).port or 8765
    try:
        server = WorkbenchServer(settings, port if port is not None else default_port)
    except OSError as exc:
        raise StateError(
            "Could not open the GUI port. Close the other process or use --port."
        ) from exc
    with server:
        url = server.app.origin + "/"
        print(f"Spotify Local Repair Workbench: {url}\nPress Ctrl+C to stop.", flush=True)
        if open_browser:
            launcher = Timer(0.15, webbrowser.open, args=(url,))
            launcher.daemon = True
            launcher.start()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
