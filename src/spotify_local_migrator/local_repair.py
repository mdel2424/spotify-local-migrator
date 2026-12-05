"""Find current on-disk candidates for old Spotify local-file occurrences."""

import math
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

import mutagen
from rapidfuzz.fuzz import ratio

from .errors import StateError
from .matching.normalize import EXTENSION, artist_title_prefixes, normalize
from .migration.scanner import positive_duration
from .migration.state import atomic_write_json
from .models import LocalTrack, PlaylistCapture, PlaylistEntry

AUDIO_EXTENSIONS = {
    ".aac",
    ".aif",
    ".aiff",
    ".alac",
    ".flac",
    ".m4a",
    ".mp3",
    ".mp4",
    ".ogg",
    ".opus",
    ".wav",
    ".wma",
}


@dataclass(frozen=True)
class AudioFile:
    path: Path
    title: str | None
    artists: tuple[str, ...]
    album: str | None
    duration_ms: int


@dataclass(frozen=True)
class LocalCandidate:
    audio: AudioFile
    score: float
    title_source: str


@dataclass(frozen=True)
class AudioIndex:
    files: list[AudioFile]
    unreadable_files: int
    unreadable_directories: int


def missing_item_duration(entry: PlaylistEntry) -> bool:
    raw = entry.raw or {}
    item = raw.get("item", raw.get("track"))
    # The scanner can recover a useful runtime from the URI even if the item
    # runtime is missing. Use the original data to select potential breakage.
    return not isinstance(item, dict) or positive_duration(item.get("duration_ms")) is None


def select_occurrences(
    capture: PlaylistCapture, *, positions: list[int] | None = None, all_local: bool = False
) -> list[LocalTrack]:
    if positions and all_local:
        raise StateError("Choose --all-local or --position, not both.")
    lookup = {entry.playlist_position + 1: entry for entry in capture.entries if entry.is_local}
    wanted = set(positions or ())
    invalid = sorted(wanted - lookup.keys())
    if invalid:
        raise StateError(f"Not local-file playlist positions: {', '.join(map(str, invalid))}.")
    return [
        entry.local_track or LocalTrack(playlist_position=entry.playlist_position, uri=entry.uri)
        for position, entry in sorted(lookup.items())
        if (position in wanted if wanted else all_local or missing_item_duration(entry))
    ]


def _tag_values(audio: mutagen.FileType, easy: str, id3: str) -> tuple[str, ...]:
    tags = audio.tags
    if tags is None:
        return ()
    # Easy tags are common but WAV/AIFF can expose raw ID3 frames.
    values = tags.get(easy) or getattr(tags.get(id3), "text", ())
    if isinstance(values, str):
        values = [values]
    return tuple(value.strip() for value in values if isinstance(value, str) and value.strip())


def probe_audio(path: Path) -> AudioFile | None:
    try:
        audio = mutagen.File(path, easy=True)
        length = getattr(audio.info, "length", None) if audio is not None else None
        if audio is None or length is None or not math.isfinite(length) or length <= 0:
            return None
        return AudioFile(
            path=path,
            title=next(iter(_tag_values(audio, "title", "TIT2")), None),
            artists=_tag_values(audio, "artist", "TPE1"),
            album=next(iter(_tag_values(audio, "album", "TALB")), None),
            duration_ms=max(1, round(length * 1000)),
        )
    except (OSError, mutagen.MutagenError, ValueError, OverflowError):
        return None


def index_audio(roots: list[Path]) -> AudioIndex:
    files: list[AudioFile] = []
    seen: set[Path] = set()
    unreadable_files = unreadable_directories = 0

    def count_walk_error(_: OSError) -> None:
        nonlocal unreadable_directories
        unreadable_directories += 1

    for root in dict.fromkeys(path.expanduser().resolve() for path in roots):
        if not root.is_dir():
            raise StateError(f"Music folder does not exist or is not a directory: {root}")
        for directory, _, filenames in root.walk(on_error=count_walk_error):
            for filename in filenames:
                path = directory / filename
                if path in seen or path.suffix.lower() not in AUDIO_EXTENSIONS:
                    continue
                seen.add(path)
                try:
                    if path.is_symlink() or not path.is_file():
                        continue
                    audio = probe_audio(path)
                except OSError:
                    audio = None
                if audio is None:
                    unreadable_files += 1
                else:
                    files.append(audio)
    return AudioIndex(files, unreadable_files, unreadable_directories)


def _title_key(title: str | None) -> str:
    return normalize(EXTENSION.sub("", (title or "").strip()))


def _artist_keys(artists: tuple[str, ...] | list[str]) -> set[str]:
    return {key for artist in artists if (key := normalize(artist))}


def _title_forms(title: str | None, source: str) -> list[tuple[str, str, set[str]]]:
    if not title:
        return []
    forms = [(_title_key(title), source, set())]
    # A hyphenated title is not automatically an Artist - Title pair. Try the
    # shorter form only if artist tags on one side corroborate the prefix.
    for artists, suffix, _ in artist_title_prefixes(title):
        forms.append((_title_key(suffix), source, _artist_keys(artists)))
    return [form for form in forms if form[0]]


class AudioMatcher:
    def __init__(self, files: list[AudioFile]):
        self._files = []
        for audio in files:
            stem = audio.path.stem
            filename = re.sub(r"^\d{1,3}[\s._-]+", "", stem)
            forms = _title_forms(audio.title, "title tag") + _title_forms(stem, "filename")
            if filename and stem != filename:
                forms += _title_forms(filename, "filename")
            self._files.append((audio, forms, _artist_keys(audio.artists), normalize(audio.album)))

    def candidates(self, track: LocalTrack, *, limit: int = 5) -> list[LocalCandidate]:
        uri = track.uri_metadata
        artists = _artist_keys(track.artists)
        if uri and uri.artist:
            artists.update(_artist_keys([uri.artist]))
        albums = {normalize(track.album), normalize(uri.album if uri else None)} - {""}
        old_runtime = track.duration_ms or (uri.duration_ms if uri else None)
        old_forms = _title_forms(track.title, "item")
        if uri and uri.title != track.title:
            old_forms += _title_forms(uri.title, "URI")
        if not old_forms:
            return []

        matches = []
        for audio, forms, file_artists, album in self._files:
            best_title, source, embedded_artist = 0.0, "", False
            known_artists = artists | file_artists
            for old_key, _, old_prefix in old_forms:
                if old_prefix and not old_prefix & known_artists:
                    continue
                for key, key_source, prefix in forms:
                    if prefix and not prefix & known_artists:
                        continue
                    # Require meaningful title evidence; duration alone can collide.
                    score = (
                        ratio(old_key, key, score_cutoff=76)
                        if min(len(old_key), len(key)) >= 5
                        else (100.0 if old_key == key else 0.0)
                    )
                    if score > best_title:
                        best_title, source = score, key_source
                        embedded_artist = bool((prefix & artists) or (old_prefix & file_artists))
            if not best_title:
                continue
            artist_score = (
                1.0
                if embedded_artist or artists & file_artists
                else 0.0
                if artists and file_artists
                else 0.5
            )
            runtime_score = (
                max(0.0, 1 - abs(audio.duration_ms - old_runtime) / 15_000)
                if old_runtime is not None
                else 0.5
            )
            album_score = float(album in albums) if album and albums else 0.5
            score = 0.74 * best_title + 15 * artist_score + 9 * runtime_score + 2 * album_score
            matches.append(LocalCandidate(audio, score, source))
        return sorted(matches, key=lambda match: (-match.score, str(match.audio.path)))[:limit]


def stage_replacements(
    directory: Path, capture: PlaylistCapture, selections: list[tuple[LocalTrack, AudioFile]]
) -> None:
    """Copy approved files once each, retaining every occurrence in a manifest."""
    if not selections:
        return
    directory = directory.expanduser()
    try:
        directory.mkdir(mode=0o700)
    except FileExistsError as exc:
        raise StateError("The staging folder already exists; choose a new folder.") from exc

    names = {"manifest.json"}
    copied: dict[Path, str] = {}
    entries = []
    try:
        for track, audio in sorted(selections, key=lambda pair: pair[0].playlist_position):
            if audio.path not in copied:
                name = audio.path.name
                number = 2
                while name.casefold() in names:
                    name = f"{audio.path.stem} ({number}){audio.path.suffix}"
                    number += 1
                names.add(name.casefold())
                copied[audio.path] = name
                shutil.copyfile(audio.path, directory / name)
            entries.append(
                {
                    "position": track.playlist_position + 1,
                    "old_title": track.title,
                    "old_artists": track.artists,
                    "old_uri": track.uri,
                    "source": str(audio.path),
                    "staged_file": copied[audio.path],
                    "current_title": audio.title,
                    "current_artists": audio.artists,
                    "current_duration_ms": audio.duration_ms,
                }
            )
        atomic_write_json(
            directory / "manifest.json",
            {
                "playlist_id": capture.playlist.playlist_id,
                "playlist_name": capture.playlist.name,
                "snapshot_id": capture.snapshot_id,
                "captured_at": capture.captured_at.isoformat(),
                "replacements": entries,
            },
        )
    except OSError as exc:
        for name in [*copied.values(), "manifest.json"]:
            (directory / name).unlink(missing_ok=True)
        directory.rmdir()
        raise StateError("Could not stage the selected files; check paths and disk space.") from exc
