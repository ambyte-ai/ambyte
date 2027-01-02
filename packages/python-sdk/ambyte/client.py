import logging
import os
import sys
from datetime import datetime, timezone
from typing import Any, Optional
from uuid import uuid4

import httpx
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

from ambyte.config import AmbyteMode, get_config
from ambyte.context import get_current_actor, get_current_run_id, get_extra_context
from ambyte.exceptions import AmbyteConnectionError, AmbyteRequestRejected

# Setup SDK Logger
logger = logging.getLogger('ambyte')

MISSING_KEY = 'No Ambyte API key found. Set AMBYTE_API_KEY or run `ambyte login`.'


def _is_outage(e: BaseException) -> bool:
	"""
	True if the Control Plane is unreachable or failing, as opposed to refusing our request.
	"""
	if isinstance(e, httpx.HTTPStatusError):
		# 408 and 429 are temporary too: a timeout or rate limit, usually from a proxy
		return e.response.status_code >= 500 or e.response.status_code in (408, 429)

	# These two are raised before anything is sent, e.g. if the key contains a line break
	never_sent = (httpx.LocalProtocolError, httpx.UnsupportedProtocol)
	return isinstance(e, httpx.TransportError) and not isinstance(e, never_sent)


def describe_failed_upload(e: Exception) -> str:
	"""
	A short reason for the log. Never the error's own text, which could quote the key.
	"""
	if isinstance(e, AmbyteRequestRejected):
		return str(e)  # Our own text
	if not isinstance(e, httpx.HTTPStatusError):
		return type(e).__name__

	status = e.response.status_code
	if status in (401, 403):
		return f'API key rejected ({status}), check AMBYTE_API_KEY or run `ambyte login`'
	return f'HTTP {status}'


def _is_retryable(e: BaseException) -> bool:
	return isinstance(e, httpx.HTTPStatusError) and _is_outage(e)


class AmbyteClient:
	"""
	The main entry point for interacting with the Ambyte Control Plane.
	Maintains persistent HTTP connections and handles fail-over logic.
	"""

	_instance: Optional['AmbyteClient'] = None

	def __init__(self):
		self.settings = get_config()

		if self.settings.is_remote and not self.settings.api_key_value:
			logger.warning(MISSING_KEY)

		# Headers for all requests
		self._headers = {
			'X-Ambyte-Service': self.settings.service_name,
			'User-Agent': 'ambyte-python-sdk/0.3.0',
		}
		if self.settings.api_key_value:
			self._headers['Authorization'] = f'Bearer {self.settings.api_key_value}'

		# Sync Client (for standard blocking code)
		self._client = httpx.Client(
			base_url=str(self.settings.control_plane_url),
			headers=self._headers,
			timeout=5.0,  # Strict timeout to avoid blocking pipelines
		)

		# Async Client (for async/await code)
		self._async_client = httpx.AsyncClient(
			base_url=str(self.settings.control_plane_url), headers=self._headers, timeout=5.0
		)

	@classmethod
	def get_instance(cls) -> 'AmbyteClient':
		"""Singleton Accessor"""
		if cls._instance is None:
			cls._instance = AmbyteClient()
		return cls._instance

	def close(self):
		"""Cleanup resources."""
		self._client.close()
		# Async client needs await to close properly, strictly speaking,
		# but for clean shutdown scripts we can attempt synchronous close or rely on GC.
		try:
			import asyncio

			asyncio.create_task(self._async_client.aclose())
		except Exception as e:
			logger.warning(f'Failed to close async HTTP client cleanly: {e}')  # pylint: disable=logging-fstring-interpolation

	# ==========================================================================
	# INTERNAL HELPERS
	# ==========================================================================

	def _should_bypass(self) -> bool:
		"""
		Check if we should skip the network call entirely.
		"""
		if self.settings.mode == AmbyteMode.OFF:
			return True
		return False

	def _require_api_key(self):
		if 'Authorization' not in self._headers:
			raise AmbyteRequestRejected(MISSING_KEY)

	def _handle_request_error(self, e: httpx.HTTPError) -> bool:
		"""
		Decides whether to raise an exception or fail-open (return True).
		Only outages can fail open. A refused request always raises.
		"""
		if not _is_outage(e):
			raise AmbyteRequestRejected(self._describe_rejection(e)) from e

		msg = f'Failed to connect to Ambyte Control Plane: {str(e)}'

		if self.settings.fail_open:
			logger.warning(f'{msg} - FAILING OPEN (Access Allowed).')  # pylint: disable=logging-fstring-interpolation
			return True
		logger.error(f'{msg} - FAILING CLOSED (Access Denied).')  # pylint: disable=logging-fstring-interpolation
		raise AmbyteConnectionError(msg) from e

	def _describe_rejection(self, e: httpx.HTTPError) -> str:
		if not isinstance(e, httpx.HTTPStatusError):
			# Not the error's own text, which could quote the key
			return f'Could not send the request to Ambyte ({type(e).__name__}). Check the API key for line breaks.'

		try:
			detail = e.response.json()['detail']
		except (ValueError, KeyError, TypeError):
			detail = e.response.reason_phrase

		msg = f'Ambyte rejected the request ({e.response.status_code}): {detail}.'
		if e.response.status_code in (401, 403):
			return f'{msg} Check AMBYTE_API_KEY or run `ambyte login`.'
		return f'{msg} Check AMBYTE_CONTROL_PLANE_URL ({self.settings.control_plane_url}) and the request.'

	def _build_check_payload(
		self,
		resource_urn: str,
		action: str,
		actor_id: str | None,
		context: dict[str, Any] | None,
	) -> dict[str, Any]:
		"""
		Constructs the request payload by merging explicit arguments
		with implicit ContextVars.
		"""
		# 1. Resolve Actor ID
		final_actor_id = actor_id
		if not final_actor_id:
			ctx_actor = get_current_actor()
			if ctx_actor:
				final_actor_id = ctx_actor.id

		# Default to anonymous if neither arg nor context is present
		if not final_actor_id:
			final_actor_id = 'anonymous'

		# 2. Resolve Context Attributes
		# Start with extras from ContextVars
		final_context = get_extra_context().copy()
		# Overlay explicit argument context
		if context:
			final_context.update(context)

		# 3. Add Run ID automatically (useful for temporal policy logic)
		run_id = get_current_run_id()
		if run_id:
			final_context['run_id'] = run_id

		return {
			'resource_urn': resource_urn,
			'action': action,
			'actor_id': final_actor_id,
			'context': final_context,
		}

	@retry(
		retry=retry_if_exception(_is_retryable),
		stop=stop_after_attempt(3),
		wait=wait_exponential(multiplier=1, min=2, max=10),
		reraise=True,
	)
	def _send_check_request(self, payload: dict[str, Any]) -> httpx.Response:
		"""
		Internal wrapper to perform the request with retry logic.
		"""
		response = self._client.post('/v1/check/', json=payload)
		response.raise_for_status()
		return response

	@retry(
		retry=retry_if_exception(_is_retryable),
		stop=stop_after_attempt(3),
		wait=wait_exponential(multiplier=1, min=2, max=10),
		reraise=True,
	)
	async def _send_check_request_async(self, payload: dict[str, Any]) -> httpx.Response:
		"""
		Internal wrapper to perform the async request with retry logic.
		"""
		response = await self._async_client.post('/v1/check/', json=payload)
		response.raise_for_status()
		return response

	def list_obligations(self, enforcement_level: str | None = None, query: str | None = None) -> list[dict[str, Any]]:
		"""
		Fetch all active obligations for the current project.
		"""
		self._require_api_key()
		params = {}
		if enforcement_level:
			params['enforcement_level'] = enforcement_level
		if query:
			params['query'] = query

		try:
			response = self._client.get('/v1/obligations/', params=params)
			response.raise_for_status()
			return response.json()
		except httpx.HTTPError as e:
			self._handle_request_error(e)
			return []

	async def list_obligations_async(
		self, enforcement_level: str | None = None, query: str | None = None
	) -> list[dict[str, Any]]:
		"""
		Asynchronously fetch all active obligations for the current project.
		"""
		self._require_api_key()
		params = {}
		if enforcement_level:
			params['enforcement_level'] = enforcement_level
		if query:
			params['query'] = query

		try:
			response = await self._async_client.get('/v1/obligations/', params=params)
			response.raise_for_status()
			return response.json()
		except httpx.HTTPError as e:
			self._handle_request_error(e)
			return []

	def list_inventory_page(self, page: int = 1, size: int = 100) -> dict[str, Any]:
		"""
		Fetch a single page of inventory resources.
		Returns the raw PaginatedResponse dict (items, total, page, pages).
		"""
		self._require_api_key()
		params = {'page': page, 'size': size}
		try:
			response = self._client.get('/v1/resources/', params=params)
			response.raise_for_status()
			return response.json()
		except httpx.HTTPError as e:
			self._handle_request_error(e)
			return {'items': [], 'total': 0, 'page': page, 'size': size, 'pages': 0}

	def iter_inventory(self, batch_size: int = 100):
		"""
		Generator that yields resources one by one, handling pagination automatically.
		Useful for iterating over large catalogs without loading everything into RAM.

		Usage:
			for resource in client.iter_inventory():
				print(resource['urn'])
		"""
		current_page = 1
		while True:
			data = self.list_inventory_page(page=current_page, size=batch_size)
			items = data.get('items', [])

			if not items:
				break

			yield from items

			# Check if we have reached the last page
			total_pages = data.get('pages', 0)
			if current_page >= total_pages:
				break

			current_page += 1

	async def list_inventory_page_async(self, page: int = 1, size: int = 100) -> dict[str, Any]:
		self._require_api_key()
		params = {'page': page, 'size': size}
		try:
			response = await self._async_client.get('/v1/resources/', params=params)
			response.raise_for_status()
			return response.json()
		except httpx.HTTPError as e:
			self._handle_request_error(e)
			return {'items': [], 'total': 0, 'page': page, 'size': size, 'pages': 0}

	# ==========================================================================
	# PERMISSION CHECKS (SYNC)
	# ==========================================================================

	def check_permission(
		self,
		resource_urn: str,
		action: str,
		actor_id: str | None = None,
		context: dict[str, Any] | None = None,
	) -> bool:
		"""
		Blocking call to check if an action is allowed.
		Autofills actor_id and context from ambyte.context if not provided.
		"""
		if self._should_bypass():
			return True
		self._require_api_key()

		payload = self._build_check_payload(resource_urn, action, actor_id, context)

		try:
			# Delegate to internal method that handles retries
			response = self._send_check_request(payload)

			# API format: {"allowed": true, "reason": "..."}
			data = response.json()
			return data.get('allowed') is True

		except httpx.HTTPError as e:
			# Outages (after any retries) and refused requests
			return self._handle_request_error(e)

	# ==========================================================================
	# PERMISSION CHECKS (ASYNC)
	# ==========================================================================

	async def check_permission_async(
		self, resource_urn: str, action: str, actor_id: str | None = None, context: dict[str, Any] | None = None
	) -> bool:
		"""
		Non-blocking (Async/Await) permission check.
		"""
		if self._should_bypass():
			return True
		self._require_api_key()

		payload = {
			'resource_urn': resource_urn,
			'action': action,
			'actor_id': actor_id or 'anonymous',
			'context': context or {},
		}

		try:
			response = await self._send_check_request_async(payload)
			data = response.json()
			return data.get('allowed') is True

		except httpx.HTTPError as e:
			return self._handle_request_error(e)

	# ==========================================================================
	# AUDIT LOGGING
	# ==========================================================================

	def log_access(self, resource_urn: str, action: str, allowed: bool, actor_id: str | None = None):
		"""
		Log an access attempt for audit purposes.
		Defaults to using a background thread for batching unless configured otherwise.
		"""
		if self.settings.mode == AmbyteMode.OFF:
			return

		payload = {
			# Lets the server recognize a log that is sent twice, e.g. if its first answer got lost
			'id': str(uuid4()),
			'timestamp': datetime.now(timezone.utc).isoformat(),
			'resource_urn': resource_urn,
			'action': action,
			'decision': 'ALLOW' if allowed else 'DENY',
			'actor_id': actor_id or 'anonymous',
		}

		try:
			from ambyte.tracking.manager import get_tracker

			get_tracker().enqueue('audit', payload)
		except Exception as e:
			# Never fail an application because logging failed
			logger.error('Lost 1 audit log: %s', describe_failed_upload(e))


def _after_fork():
	# Two processes sharing a connection could receive each other's answers
	AmbyteClient._instance = None


if sys.platform != 'win32':
	os.register_at_fork(after_in_child=_after_fork)


# Helper for external usage
def get_client() -> AmbyteClient:
	return AmbyteClient.get_instance()
