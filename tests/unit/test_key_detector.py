"""Tests for KeyDetector and the detected_key database layer."""

import sqlite3
import threading
import time

import pytest

from pikaraoke.lib.events import EventSystem
from pikaraoke.lib.karaoke_database import KaraokeDatabase
from pikaraoke.lib.key_detector import KeyDetector

SONG = "/songs/Artist - Song---abc12345678.mp4"


@pytest.fixture
def db(tmp_path):
    return KaraokeDatabase(str(tmp_path / "test.db"))


@pytest.fixture
def db_with_song(db):
    db.insert_songs([{"file_path": SONG, "youtube_id": "abc12345678", "format": "mp4"}])
    return db


def make_command(tmp_path, script: str) -> str:
    path = tmp_path / "detect.sh"
    path.write_text(f"#!/bin/sh\n{script}\n")
    path.chmod(0o755)
    return str(path)


class TestDetectedKeyStorage:
    def test_get_unset_key_returns_none(self, db_with_song):
        assert db_with_song.get_detected_key(SONG) is None

    def test_set_and_get_key(self, db_with_song):
        db_with_song.set_detected_key(SONG, "Bb")
        assert db_with_song.get_detected_key(SONG) == "Bb"

    def test_unknown_path_returns_none(self, db):
        assert db.get_detected_key("/nope.mp4") is None

    def test_paths_without_key(self, db_with_song):
        assert db_with_song.get_paths_without_key() == [SONG]
        db_with_song.set_detected_key(SONG, "F#m")
        assert db_with_song.get_paths_without_key() == []

    def test_key_survives_rename(self, db_with_song):
        db_with_song.set_detected_key(SONG, "Bb")
        db_with_song.update_path(SONG, "/songs/renamed.mp4")
        assert db_with_song.get_detected_key("/songs/renamed.mp4") == "Bb"


class TestMigration:
    def test_v1_database_gains_key_column(self, tmp_path):
        # simulate a database created before detected_key existed
        db_path = str(tmp_path / "old.db")
        conn = sqlite3.connect(db_path)
        conn.executescript(
            """
            CREATE TABLE songs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_path TEXT UNIQUE NOT NULL,
                youtube_id TEXT,
                format TEXT NOT NULL,
                artist TEXT,
                title TEXT,
                variant TEXT,
                year INTEGER,
                genre TEXT,
                metadata_status TEXT DEFAULT 'pending',
                enrichment_attempts INTEGER DEFAULT 0,
                last_enrichment_attempt TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            PRAGMA user_version = 1;
            """
        )
        conn.execute(
            "INSERT INTO songs (file_path, youtube_id, format) VALUES (?, ?, ?)",
            (SONG, "abc12345678", "mp4"),
        )
        conn.commit()
        conn.close()

        db = KaraokeDatabase(db_path)
        assert db._conn.execute("PRAGMA user_version").fetchone()[0] == 2
        assert db.get_detected_key(SONG) is None
        db.set_detected_key(SONG, "Bb")
        assert db.get_detected_key(SONG) == "Bb"


class TestKeyDetector:
    def wait_for_key(self, events) -> threading.Event:
        detected = threading.Event()
        events.on("key_detected", lambda path, key: detected.set())
        return detected

    def test_disabled_without_command(self, db_with_song):
        detector = KeyDetector(command="", db=db_with_song, events=EventSystem())
        assert not detector.enabled
        detector.start()
        detector.analyze(SONG)  # no worker; must not raise or block

    def test_detects_and_caches_key(self, tmp_path, db_with_song):
        events = EventSystem()
        detected = self.wait_for_key(events)
        command = make_command(tmp_path, 'echo "Bb"')
        detector = KeyDetector(command=command, db=db_with_song, events=events)
        detector.start()
        detector.analyze(SONG)
        assert detected.wait(timeout=5)
        assert db_with_song.get_detected_key(SONG) == "Bb"

    def test_skips_already_detected(self, tmp_path, db_with_song):
        counter = tmp_path / "runs"
        events = EventSystem()
        detected = self.wait_for_key(events)
        command = make_command(tmp_path, f'echo run >> "{counter}"; echo "Bb"')
        detector = KeyDetector(command=command, db=db_with_song, events=events)
        detector.start()
        detector.analyze(SONG)
        assert detected.wait(timeout=5)
        detector.analyze(SONG)
        time.sleep(0.5)
        assert counter.read_text().count("run") == 1

    def test_failing_command_leaves_no_key(self, tmp_path, db_with_song):
        command = make_command(tmp_path, "exit 1")
        events = EventSystem()
        detector = KeyDetector(command=command, db=db_with_song, events=events)
        detector.start()
        detector.analyze(SONG)
        # worker must swallow the failure; wait briefly then confirm no key
        time.sleep(0.5)
        assert db_with_song.get_detected_key(SONG) is None

    def test_backfill_on_start(self, tmp_path, db_with_song):
        events = EventSystem()
        detected = self.wait_for_key(events)
        command = make_command(tmp_path, 'echo "Am"')
        detector = KeyDetector(command=command, db=db_with_song, events=events)
        detector.start()  # backfill queues the song with no key
        assert detected.wait(timeout=5)
        assert db_with_song.get_detected_key(SONG) == "Am"
