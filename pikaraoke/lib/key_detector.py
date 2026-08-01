"""Musical key detection for songs via an external command."""

import logging
import queue
import subprocess
import threading

from pikaraoke.lib.events import EventSystem
from pikaraoke.lib.karaoke_database import KaraokeDatabase


class KeyDetector:
    """Detects the musical key of songs using an external command.

    The command is invoked with the song path as its only argument and must
    print the detected key (e.g. "Bb", "F#m") to stdout. Results are cached
    in the songs database and a "key_detected" event is emitted on success.

    Detection runs on a dedicated worker thread: song_downloaded handlers run
    inside the download greenlet, and gevent would stall the whole app on any
    CPU-bound work there. A subprocess plus a plain thread keeps it off the
    event loop entirely.
    """

    # generous cap: detection is ~2s but the file may need audio extraction
    COMMAND_TIMEOUT = 300

    def __init__(self, command: str | None, db: KaraokeDatabase, events: EventSystem) -> None:
        self._command = command or ""
        self._db = db
        self._events = events
        self._queue: queue.Queue[str] = queue.Queue()

    @property
    def enabled(self) -> bool:
        return bool(self._command)

    def start(self) -> None:
        """Start the worker thread and queue a backfill of undetected songs."""
        if not self.enabled:
            return
        threading.Thread(target=self._worker, daemon=True, name="KeyDetector").start()
        for path in self._db.get_paths_without_key():
            self._queue.put(path)

    def analyze(self, song_path: str) -> None:
        """Queue a song for key detection. Safe to call from event handlers."""
        if not self.enabled:
            return
        try:
            if self._db.get_detected_key(song_path) is not None:
                return
            self._queue.put(song_path)
        except Exception:
            # never propagate into the song_downloaded emit chain: EventSystem
            # has no error isolation and a raise here would abort the download
            # manager's post-download work
            logging.exception(f"Failed to queue key detection for {song_path}")

    def _worker(self) -> None:
        while True:
            path = self._queue.get()
            try:
                self._detect(path)
            except Exception:
                logging.exception(f"Key detection failed for {path}")

    def _detect(self, path: str) -> None:
        # re-check at detection time: backfill and analyze() can both enqueue
        # the same path before the worker gets to it
        if self._db.get_detected_key(path) is not None:
            return
        result = subprocess.run(
            [self._command, path],
            capture_output=True,
            text=True,
            timeout=self.COMMAND_TIMEOUT,
        )
        if result.returncode != 0:
            logging.warning(f"Key detection command failed for {path}: {result.stderr.strip()}")
            return
        key = result.stdout.strip()
        if not key:
            logging.warning(f"Key detection returned no output for {path}")
            return
        self._db.set_detected_key(path, key)
        logging.info(f"Detected key {key} for {path}")
        self._events.emit("key_detected", path, key)
