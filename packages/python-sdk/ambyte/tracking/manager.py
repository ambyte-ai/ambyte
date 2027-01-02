import atexit
import logging
import os
import queue
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from multiprocessing import util as multiprocessing_util
from pathlib import Path
from typing import Any, Literal, NamedTuple

import httpx
from ambyte.client import describe_failed_upload, get_client
from ambyte.config import get_config
from ambyte.exceptions import AmbyteRequestRejected
from ambyte.tracking.store import Event, EventStore

logger = logging.getLogger('ambyte.tracking')

EventType = Literal['audit', 'lineage_run', 'lineage_event']

URLS = {'audit': '/v1/audit/', 'lineage_run': '/v1/lineage/run', 'lineage_event': '/v1/lineage/event'}
MAX_BATCH_SIZE = 500
MAX_WAIT_FOR_RUN = 24 * 60 * 60  # Seconds


class Delivery(NamedTuple):
	"""What is left after trying to send some events."""

	unsent: list[Event]  # Try again later
	error: Exception | None  # Why
	refused: list[Event]  # Invalid: trying again won't help
	refusal: Exception | None  # Why
	try_others_first: bool  # The problem may be with these events only


def _category(event: Event) -> str:
	"""API keys may be limited to one of these."""
	return 'audit' if event[0] == 'audit' else 'lineage'


def _status(e: Exception | None) -> int | None:
	return e.response.status_code if isinstance(e, httpx.HTTPStatusError) else None


def _time_limit(seconds: float) -> Callable[[], bool]:
	"""
	Starts counting when first asked. So, a slow connection can't use up the time before the
	first of the older events, which would then never be sent if the program only runs briefly.
	"""
	deadline = None

	def is_over() -> bool:
		nonlocal deadline
		if deadline is None:
			deadline = time.monotonic() + seconds
		return time.monotonic() > deadline

	return is_over


class TrackingManager:
	"""
	Asynchronous background worker that batches Audit Logs and Lineage Events.
	Ensures that logging IO never blocks the main execution thread.

	Events are saved to disk before they are sent, and deleted once the Control Plane has accepted them.
	So, they survive outages, rejected API keys and crashes, and are sent as soon as that is possible,
	even if that is the next time that the application runs.
	"""

	_instance = None

	def __init__(self):
		self.config = get_config()
		self.client = get_client()
		self._store = EventStore.from_config(self.config)
		self._failing = False

		self._queue: queue.Queue[Event] = queue.Queue(maxsize=10000)

		self._pid = os.getpid()
		self._stop_event = threading.Event()
		self._worker_thread = threading.Thread(target=self._worker_loop, name='Ambyte-Tracker', daemon=True)

		if self.config.is_enabled:
			if self.config.enable_background_sync:
				self._worker_thread.start()
			atexit.register(self.shutdown)
			# Processes started with multiprocessing don't run atexit functions
			multiprocessing_util.Finalize(None, self.shutdown, exitpriority=100)

	@classmethod
	def get_instance(cls):
		if cls._instance is None:
			cls._instance = TrackingManager()
		return cls._instance

	def enqueue(self, event_type: EventType, payload: dict[str, Any]):
		"""
		Hands an event to the background thread, or sends it right away if there is none.
		"""
		if not self.config.is_enabled:
			return
		if not self.config.enable_background_sync:
			return self._send_now(event_type, payload)

		event = (event_type, payload)
		try:
			try:
				self._queue.put_nowait(event)
			except queue.Full:
				if not self._store:
					raise
				# Events come in faster than the thread picks them up. Saving is much quicker than sending.
				self._save_queue()
				self._queue.put_nowait(event)
		except queue.Full:
			logger.error('Ambyte Tracking Queue is full! Dropping event to prevent blocking.')

	def _send_now(self, event_type: EventType, payload: dict[str, Any]):
		self._save([(event_type, payload)])
		# Don't block the application for long if there are many older events
		self._send_saved(_time_limit(1))

	def shutdown(self):
		"""
		Called on application exit. Attempts to flush remaining events.
		"""
		if self._stop_event.is_set() or self._pid != os.getpid():
			return

		logger.debug('Ambyte SDK shutting down. Flushing events...')
		self._stop_event.set()

		if self._worker_thread.is_alive():
			# It may be waiting for the server. What it is sending is on disk, unless we couldn't save it.
			self._worker_thread.join(timeout=2.0 if self._store else 10.0)

		try:
			self._save_queue()
			self._send_saved(_time_limit(2), ours_first=True, wait=2)
		except Exception as e:
			logger.warning('Could not send the last events: %s', type(e).__name__)

	def _worker_loop(self):
		"""
		The background thread loop.
		"""
		while not self._stop_event.wait(timeout=self.config.batch_upload_interval_seconds):
			try:
				self._flush_batch()
			except Exception as e:
				# Keep the thread alive
				logger.warning('Could not send events: %s', type(e).__name__)

	def _flush_batch(self):
		self._save_queue()
		self._send_saved(self._stop_event.is_set)

	# ==========================================================================
	# SAVING
	# ==========================================================================

	def _save_queue(self):
		while events := self._take_from_queue():
			self._save(events)

	def _take_from_queue(self) -> list[Event]:
		events: list[Event] = []
		while len(events) < MAX_BATCH_SIZE:
			try:
				events.append(self._queue.get_nowait())
			except queue.Empty:
				break
		return events

	def _save(self, events: list[Event]):
		problem = None
		if self._store:
			try:
				owner = self._store.key_owner(self.config) or self._store.app_owner(self.config)
				self._store.add(events, owner)
				return
			except OSError as e:
				problem = e

		# This is the only chance to send them
		delivery = self._deliver(events)
		lost = len(delivery.unsent) + len(delivery.refused)
		if lost:
			reason = describe_failed_upload(delivery.error or delivery.refusal or Exception())
			saving = f' (and could not save them: {problem})' if problem else ''
			logger.error('Lost %d audit logs or lineage events: %s%s', lost, reason, saving)

	# ==========================================================================
	# SENDING
	# ==========================================================================

	def _send_saved(self, should_stop: Callable[[], bool], ours_first: bool = False, wait: float = 0):
		"""
		Sends what is on disk, oldest first, until done or until there is a problem.
		With ours_first, events from this process are sent first, and regardless of should_stop.
		"""
		if not self._store:
			return

		with self._store.lock(wait) as locked:
			if not locked:
				return  # Another process is sending, including what we saved

			key_owner = self._store.key_owner(self.config)
			app_owner = self._store.app_owner(self.config)
			files = self._store.files({app_owner, key_owner} if key_owner else {app_owner})
			if ours_first:
				files.sort(key=lambda path: not EventStore.is_ours(path))

			denied: set[str] = set()
			for path in files:
				stop = (lambda: False) if ours_first and EventStore.is_ours(path) else should_stop
				if stop():
					return

				error = self._send_file(path, stop, denied)
				if error:
					self._report_problem(error)
					if len(denied) == 2 or _status(error) not in (401, 403):
						break
			else:
				if files and not denied:
					self._report_success()

			if denied and key_owner:
				# This key won't work anymore. Leave the events to whatever key this application gets next.
				self._store.hand_over(key_owner, app_owner)

	def _report_success(self):
		if self._failing:
			logger.info('The saved audit logs and lineage events have been sent.')
			self._failing = False

	def _send_file(self, path: Path, should_stop: Callable[[], bool], denied: set[str]) -> Exception | None:
		"""Returns why it could not be sent for now, if so."""
		assert self._store
		try:
			events = self._store.read(path)
		except ValueError:
			logger.error('Ignoring damaged file with audit logs: %s', self._store.set_aside(path))
			return None

		# Its run has had plenty of time to arrive. It may have been refused, for example.
		run_is_missing = self._store.age(path) > MAX_WAIT_FOR_RUN
		delivery = self._deliver(events, should_stop, denied, refuse_without_run=run_is_missing)

		if delivery.refused:
			owner = path.name.split('.')[1]
			kept = self._store.add(delivery.refused, owner, suffix='refused')
			logger.error(
				'The Control Plane refused %d audit logs or lineage events: %s. They are kept in %s',
				len(delivery.refused),
				describe_failed_upload(delivery.refusal or Exception()),
				kept,
			)

		if not delivery.unsent:
			path.unlink()
			return None

		if len(delivery.unsent) < len(events):
			self._store.replace(path, delivery.unsent)
		if delivery.try_others_first:
			self._store.move_to_back(path)
		return delivery.error

	def _deliver(
		self,
		events: list[Event],
		should_stop: Callable[[], bool] = lambda: False,
		denied: set[str] | None = None,
		refuse_without_run: bool = False,
	) -> Delivery:
		"""
		Never raises. Audit logs are sent in one request and lineage events in one request each.
		Skips the categories in `denied`, and adds those that the API key turns out not to be allowed to send.
		"""
		denied = set() if denied is None else denied
		audits = [event for event in events if event[0] == 'audit']
		requests = deque([audits] if audits else [])
		requests.extend([event] for event in events if event[0] != 'audit')
		unsent: list[Event] = []
		refused: list[Event] = []
		error = refusal = None
		try_others_first = False

		while requests and not should_stop():
			batch = requests.popleft()
			if _category(batch[0]) in denied:
				unsent += batch
				continue
			try:
				self._post(batch)
			except Exception as e:
				if _status(e) in (413, 422):  # Invalid, or too large
					if len(batch) > 1:
						# Find out which ones
						middle = len(batch) // 2
						requests.extendleft([batch[middle:], batch[:middle]])
					else:
						refused += batch
						refusal = e
				elif _status(e) == 409:  # Depends on a run that the server doesn't know yet
					(refused if refuse_without_run else unsent).extend(batch)
					refusal = e
				else:
					unsent += batch
					error = e
					if _status(e) not in (401, 403):
						try_others_first = _status(e) == 500
						break
					denied.add(_category(batch[0]))

		unsent += [event for batch in requests for event in batch]
		return Delivery(unsent, error, refused, refusal, try_others_first)

	def _post(self, batch: list[Event]):
		if not self.config.api_key_value:
			raise AmbyteRequestRejected('no API key, set AMBYTE_API_KEY or run `ambyte login`')
		kind, payload = batch[0]
		body = {'logs': [event[1] for event in batch]} if kind == 'audit' else payload
		self.client._client.post(URLS[kind], json=body).raise_for_status()

	def _report_problem(self, error: Exception):
		if not self._failing:
			assert self._store
			logger.warning(
				'Could not send audit logs or lineage events: %s. Keeping them in %s until this works.',
				describe_failed_upload(error),
				self._store.folder,
			)
		self._failing = True


def _after_fork():
	# The thread doesn't exist in the new process, and the queue is a copy: the original process sends those events
	TrackingManager._instance = None


if sys.platform != 'win32':
	os.register_at_fork(after_in_child=_after_fork)


# Global Accessor
def get_tracker() -> TrackingManager:
	return TrackingManager.get_instance()
