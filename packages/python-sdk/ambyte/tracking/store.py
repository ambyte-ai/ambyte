"""Keeps audit logs and lineage events on disk until the Control Plane has accepted them."""

import hashlib
import json
import os
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Any

from ambyte.config import AmbyteSettings

Event = tuple[str, dict[str, Any]]  # (type, payload)

DEFAULT_SERVICE_NAME = AmbyteSettings.model_fields['service_name'].default


class EventStore:
	"""
	A folder with one file per batch: <time>-<process>-<random>.<owner>.json

	The owner says who may send a file. Otherwise, programs that share this folder could send each
	other's events, which would then end up in the wrong project:
	- The key's owner ID: anyone with that same API key.
	- The application's owner ID: this application, with whatever key it has now. Used if the key is
	missing or was rejected, since the events must be sent once that has been fixed.
	"""

	def __init__(self, folder: Path, max_bytes: int):
		self.folder = folder
		self.max_bytes = max_bytes

	@classmethod
	def from_config(cls, config: AmbyteSettings) -> 'EventStore | None':
		# LOCAL mode is meant for testing. Its events must not be sent to a real server later.
		if not config.is_remote or not config.unsent_events_max_mb:
			return None
		try:
			folder = Path(config.unsent_events_path or Path.home() / '.ambyte' / 'unsent')
		except RuntimeError:
			return None  # No home directory
		return cls(folder, config.unsent_events_max_mb * 1024 * 1024)

	# ==========================================================================
	# OWNERS
	# ==========================================================================

	@staticmethod
	def key_owner(config: AmbyteSettings) -> str | None:
		return _owner('key', config.control_plane_url, config.api_key_value) if config.api_key_value else None

	@staticmethod
	def app_owner(config: AmbyteSettings) -> str:
		name = config.service_name
		return _owner('app', config.control_plane_url, os.getcwd() if name == DEFAULT_SERVICE_NAME else name)

	def hand_over(self, old_owner: str, new_owner: str):
		for path in self.files({old_owner}):
			path.rename(path.with_name(path.name.replace(old_owner, new_owner)))

	# ==========================================================================
	# FILES
	# ==========================================================================

	def add(self, events: list[Event], owner: str, suffix: str = 'json') -> Path:
		"""Raises OSError if the events can't be saved."""
		self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
		content = _serialize(events)
		if suffix == 'json' and self._used_bytes() + len(content) > self.max_bytes:
			raise OSError(f'{self.folder} has reached its maximum size')

		path = self.folder / f'{_file_id()}.{owner}.{suffix}'
		self._write(path, content)
		return path

	def _used_bytes(self) -> int:
		used = 0
		for entry in os.scandir(self.folder):
			try:
				used += entry.stat().st_size
			except FileNotFoundError:
				pass  # Another process has just sent it
		return used

	def files(self, owners: set[str]) -> list[Path]:
		"""Oldest first."""
		if not self.folder.is_dir():
			return []
		return sorted(path for path in self.folder.glob('*.json') if path.name.split('.')[1] in owners)

	def read(self, path: Path) -> list[Event]:
		"""Raises ValueError if the file is damaged."""
		return [(kind, payload) for kind, payload in json.loads(path.read_text(encoding='utf-8'))]

	def replace(self, path: Path, events: list[Event]):
		self._write(path, _serialize(events))

	def move_to_back(self, path: Path):
		owner = path.name.split('.')[1]
		path.rename(path.with_name(f'{_file_id()}.{owner}.json'))

	def set_aside(self, path: Path) -> Path:
		"""Keeps a file, but never tries to send it again."""
		return path.rename(path.with_suffix('.refused'))

	@staticmethod
	def age(path: Path) -> float:
		"""In seconds."""
		return time.time() - int(path.name.split('-')[0]) / 1e9

	@staticmethod
	def is_ours(path: Path) -> bool:
		"""Whether this process created the file."""
		return path.name.split('-')[1] == str(os.getpid())

	@staticmethod
	def _write(path: Path, content: bytes):
		# Renaming is atomic, so nobody ever sees half a file
		temporary = path.with_suffix(f'.{uuid.uuid4().hex[:8]}.tmp')
		try:
			with open(temporary, 'xb', opener=lambda name, flags: os.open(name, flags, 0o600)) as file:
				file.write(content)
				file.flush()
				os.fsync(file.fileno())
			temporary.replace(path)
		except OSError:
			temporary.unlink(missing_ok=True)
			raise

	# ==========================================================================
	# LOCK
	# ==========================================================================

	@contextmanager
	def lock(self, wait: float = 0) -> Iterator[bool]:
		"""
		Only one process or thread at a time may send. Yields whether that's us.
		The operating system releases the lock if the process crashes.
		"""
		try:
			file = open(self.folder / '.lock', 'a+b')
		except OSError:
			yield False  # Nothing was ever saved, or we may not change anything
			return

		with file:
			deadline = time.monotonic() + wait
			while not (locked := _try_lock(file)) and time.monotonic() < deadline:
				time.sleep(0.05)
			try:
				yield locked
			finally:
				if locked:
					_unlock(file)


def _owner(kind: str, *parts: Any) -> str:
	# Hashed, as this includes the API key
	return f'{kind}_{hashlib.sha256(json.dumps([str(part) for part in parts]).encode()).hexdigest()[:32]}'


def _file_id() -> str:
	return f'{time.time_ns():020d}-{os.getpid()}-{uuid.uuid4().hex[:8]}'


def _serialize(events: list[Event]) -> bytes:
	return json.dumps([_clean(event) for event in events], default=str).encode('utf-8')


def _clean(value: Any) -> Any:
	"""Replaces characters that can't be stored in Postgres, or that aren't valid Unicode."""
	if isinstance(value, str):
		return value.encode('utf-8', 'replace').decode('utf-8').replace('\0', '\ufffd')
	if isinstance(value, dict):
		return {_clean(k): _clean(v) for k, v in value.items()}
	if isinstance(value, (list, tuple)):
		return [_clean(v) for v in value]
	return value


if os.name == 'nt':
	import msvcrt

	def _try_lock(file: IO[bytes]) -> bool:
		try:
			file.seek(0)
			msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
			return True
		except OSError:
			return False

	def _unlock(file: IO[bytes]):
		file.seek(0)
		msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)

else:
	import fcntl

	def _try_lock(file: IO[bytes]) -> bool:
		try:
			fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
			return True
		except BlockingIOError:
			return False
		except OSError:
			# Not supported by this (network) drive. At worst, events are sent twice, and the server ignores copies.
			return True

	def _unlock(file: IO[bytes]):
		try:
			fcntl.flock(file, fcntl.LOCK_UN)
		except OSError:
			pass
