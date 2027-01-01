import logging
import threading
from typing import TYPE_CHECKING

import httpx
from ambyte.config import get_config

if TYPE_CHECKING:
	from ambyte.core.decision import DecisionEngine

logger = logging.getLogger('ambyte.core.watcher')

VERSION_HEADER = 'X-Ambyte-Policy-Version'


class PolicyWatcher:
	"""
	Polls the Control Plane for policy version changes.
	When a change is detected, invalidates the DecisionEngine cache.

	Uses a thread rather than an asyncio task, so that it also works in regular (sync) programs.
	"""

	def __init__(self, decision_engine: 'DecisionEngine'):
		self.decision_engine = decision_engine
		self.config = get_config()
		self._current_version: str | None = None  # None: unknown
		self._failing = False
		self._thread: threading.Thread | None = None
		self._stop_event = threading.Event()
		self._start_lock = threading.Lock()

	def start(self):
		"""
		Start polling in the background. Does nothing if that is already happening.

		Called on every check, because threads don't survive a fork (e.g. Gunicorn or Celery workers).
		"""
		if self._thread and self._thread.is_alive():
			return
		if not self.config.policy_poll_interval or not self.config.api_key_value:
			return
		if not self._start_lock.acquire(blocking=False):
			return  # Another thread is starting it

		try:
			if self._thread and self._thread.is_alive():
				return
			self._current_version = None
			self._stop_event = threading.Event()
			thread = threading.Thread(
				target=self._poll_loop, args=(self._stop_event,), name='Ambyte-PolicyWatcher', daemon=True
			)
			thread.start()
			self._thread = thread
			logger.debug('PolicyWatcher started (interval: %.1fs)', self.config.policy_poll_interval)
		except RuntimeError as e:
			# No new threads allowed, e.g. while Python is exiting. Cached decisions still expire.
			logger.debug('PolicyWatcher could not start: %s', e)
		finally:
			self._start_lock.release()

	def stop(self):
		"""Stop polling."""
		self._stop_event.set()
		self._thread = None

	def _poll_loop(self, stop_event: threading.Event):
		with httpx.Client(
			base_url=str(self.config.control_plane_url),
			headers={'Authorization': f'Bearer {self.config.api_key_value}'},
			timeout=5.0,
		) as client:
			while not stop_event.is_set():
				self._poll(client)
				stop_event.wait(self.config.policy_poll_interval)

	def _poll(self, client: httpx.Client):
		try:
			self._check_version(client)
			self._failing = False
		except Exception as e:
			# We may miss a change until this works again, so the next version we see counts as new.
			# That also drops the access that was allowed because of an outage (fail_open).
			self._current_version = None
			if not self._failing:
				# Not the error's own text, which could quote the key
				reason = e.response.status_code if isinstance(e, httpx.HTTPStatusError) else type(e).__name__
				logger.warning(
					'Could not check for policy changes (%s). Until this works, they apply after up to %ss.',
					reason,
					self.config.decision_cache_ttl_seconds,
				)
			self._failing = True

	def _check_version(self, client: httpx.Client):
		response = client.head('/v1/projects/me/status')

		if response.status_code in (401, 403):
			# The key was revoked: stop answering from the cache, so that checks start to fail
			self.decision_engine.invalidate_cache()
		response.raise_for_status()

		# Empty if no policies were ever pushed
		new_version = response.headers[VERSION_HEADER]
		if new_version != self._current_version:
			logger.info('Policy version: %s -> %s', self._current_version, new_version)
			self.decision_engine.invalidate_cache()
			self._current_version = new_version
