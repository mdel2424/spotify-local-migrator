import json
import wave
from copy import deepcopy

import pytest
from mutagen.id3 import TIT2, TPE1
from mutagen.wave import WAVE

from spotify_local_migrator.errors import StateError
from spotify_local_migrator.local_repair import (
    AudioMatcher,
    index_audio,
    select_occurrences,
    stage_replacements,
)
from spotify_local_migrator.migration.scanner import parse_entry


def make_wav(path, seconds, *, title=None, artist=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as output:
        output.setparams((1, 1, 8_000, 0, "NONE", "not compressed"))
        output.writeframes(b"\x80" * (8_000 * seconds))
    if title or artist:
        audio = WAVE(path)
        audio.add_tags()
        if title:
            audio.tags.add(TIT2(encoding=3, text=title))
        if artist:
            audio.tags.add(TPE1(encoding=3, text=artist))
        audio.save()
    return path


def test_select_missing_duration_uses_raw_metadata_and_preserves_occurrences(capture, raw_local):
    expired = deepcopy(raw_local)
    expired["item"]["duration_ms"] = None
    capture.entries += [parse_entry(None, 1), parse_entry(expired, 2), parse_entry(expired, 3)]
    missing = select_occurrences(capture)
    assert [track.playlist_position for track in missing] == [2, 3]
    assert [track.duration_ms for track in missing] == [241_000, 241_000]
    assert [track.playlist_position for track in select_occurrences(capture, all_local=True)] == [
        0,
        2,
        3,
    ]
    assert [track.playlist_position for track in select_occurrences(capture, positions=[4, 1])] == [
        0,
        3,
    ]
    with pytest.raises(StateError, match="Not local-file playlist positions: 2"):
        select_occurrences(capture, positions=[2])


def test_scan_and_rank_by_tags_filename_and_duration(tmp_path, capture):
    root = tmp_path / "music"
    best = make_wav(root / "new-name.wav", 241, title="Elizabeth", artist="Westside Gunn")
    filename = make_wav(root / "album" / "12 - Westside Gunn - Elizabeth.wav", 240)
    wrong_version = make_wav(root / "other.wav", 160, title="Elizabeth", artist="Another Artist")
    make_wav(root / "unrelated.wav", 241, title="Not the track", artist="Westside Gunn")
    (root / "bad.mp3").write_bytes(b"broken")
    (root / "linked.wav").symlink_to(best)
    index = index_audio([root, root / "album"])
    assert len(index.files) == 4
    assert index.unreadable_files == 1
    matches = AudioMatcher(index.files).candidates(capture.local_tracks[0])
    assert [match.audio.path for match in matches] == [best, filename, wrong_version]
    assert [match.title_source for match in matches] == ["title tag", "filename", "title tag"]


def test_staging_keeps_duplicate_occurrences_and_refuses_existing_folder(tmp_path, capture):
    a, b = (
        make_wav(tmp_path / folder / "Elizabeth.wav", length)
        for folder, length in [("a", 1), ("b", 2)]
    )
    files = {file.path: file for file in index_audio([tmp_path]).files}
    track = capture.local_tracks[0]
    selections = [
        (track.model_copy(update={"playlist_position": pos}), files[path])
        for pos, path in [(0, a), (3, b), (4, a)]
    ]
    out = tmp_path / "new"
    stage_replacements(out, capture, selections)
    rows = json.loads((out / "manifest.json").read_text())["replacements"]
    assert [row["position"] for row in rows] == [1, 4, 5]
    assert [row["staged_file"] for row in rows] == [
        "Elizabeth.wav",
        "Elizabeth (2).wav",
        "Elizabeth.wav",
    ]
    assert (out / "Elizabeth.wav").read_bytes() == a.read_bytes()
    assert (out / "Elizabeth (2).wav").read_bytes() == b.read_bytes()
    with pytest.raises(StateError, match="already exists"):
        stage_replacements(out, capture, selections)
