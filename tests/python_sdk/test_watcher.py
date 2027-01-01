import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import httpx
import pytest
from ambyte.client import AmbyteClient
from ambyte.config import reset_config
from ambyte.core.decision import DecisionEngine
from ambyte.core.watcher import VERSION_HEADER, PolicyWatcher


@pytest.fixture(autouse=True)
def clean_state():
	"""Reset singleton state before each test."""
	reset_config()
	DecisionEngine._instance = None
	yield
	DecisionEngine._instance = None
	reset_config()


@pytest.fixture
def watcher():
	return PolicyWatcher(mock.MagicMock())


def invalidations(watcher, answers):
	"""Polls once per answer (a version, status code or error). Returns how often each dropped the cache."""
	queue = iter(answers)

	def handler(request):
		answer = next(queue)
		if isinstance(answer, Exception):
			raise answer
		if isinstance(answer, int):
			return httpx.Response(answer)
		return httpx.Response(200, headers={VERSION_HEADER: answer})

	counts = []
	with httpx.Client(transport=httpx.MockTransport(handler), base_url='http://test') as client:
		for _ in answers:
			watcher.decision_engine.reset_mock()
			watcher._poll(client)
			counts.append(watcher.decision_engine.invalidate_cache.call_count)
	return counts


def wait_until(condition):
	deadline = time.monotonic() + 5
	while not condition():
		assert time.monotonic() < deadline, 'Timed out'
		time.sleep(0.02)


class TestPolicyWatcher:
	"""Tests for the PolicyWatcher class."""

	def test_watcher_initialized_in_remote_mode(self):
		"""Verify PolicyWatcher is created when mode is REMOTE."""
		with mock.patch.dict(os.environ, {'AMBYTE_MODE': 'REMOTE'}):
			engine = DecisionEngine.get_instance()
			assert engine._watcher is not None

	def test_watcher_not_initialized_in_local_mode(self, tmp_path):
		"""Verify PolicyWatcher is NOT created when mode is LOCAL."""
		# Create a minimal policy file
		policy_file = tmp_path / 'policy.json'
		policy_file.write_text('{"metadata": {"compiler_version": "test"}, "policies": {}, "schema_version": "1.0.0"}')

		env_vars = {'AMBYTE_MODE': 'LOCAL', 'AMBYTE_LOCAL_POLICY_PATH': str(policy_file)}
		with mock.patch.dict(os.environ, env_vars):
			engine = DecisionEngine.get_instance()
			assert engine._watcher is None

	def test_watcher_not_initialized_in_off_mode(self):
		"""Verify PolicyWatcher is NOT created when mode is OFF."""
		with mock.patch.dict(os.environ, {'AMBYTE_MODE': 'OFF'}):
			engine = DecisionEngine.get_instance()
			assert engine._watcher is None

	def test_checks_the_version_with_the_api_key(self, watcher):
		requests = []

		def handler(request):
			requests.append(request)
			return httpx.Response(200, headers={VERSION_HEADER: 'v1'})

		with httpx.Client(transport=httpx.MockTransport(handler), base_url='http://test') as client:
			watcher._poll(client)

		assert requests[0].method == 'HEAD'
		assert requests[0].url.path == '/v1/projects/me/status'

	def test_drops_cached_decisions_only_when_the_version_changes(self, watcher):
		# The first version counts as a change: earlier decisions may be based on an older one
		assert invalidations(watcher, ['', '', 'v1', 'v1', 'v2']) == [1, 0, 1, 0, 1]

	def test_recovering_from_an_outage_drops_decisions(self, watcher, caplog):
		"""Access that was allowed because of the outage must not outlive it, even if no policy changed."""
		assert invalidations(watcher, ['v1', 503, httpx.ConnectError('down'), 'v1', 'v1']) == [1, 0, 0, 1, 0]
		assert caplog.text.count('Could not check for policy changes') == 1

	@pytest.mark.parametrize('status', [401, 403])
	def test_revoked_key_drops_decisions(self, watcher, status):
		assert invalidations(watcher, ['v1', status]) == [1, 1]

	def test_older_server_without_the_endpoint(self, watcher):
		assert invalidations(watcher, [422, 422]) == [0, 0]

	def test_warning_does_not_show_the_key(self, watcher, caplog):
		"""httpx quotes a key that contains a line break."""
		invalidations(watcher, [httpx.LocalProtocolError("Illegal header value b'Bearer sk_live_secret'")])
		assert 'LocalProtocolError' in caplog.text
		assert 'sk_live_secret' not in caplog.text

	def test_runs_in_sync_programs(self, monkeypatch):
		"""The whole path: a real server, no event loop, and a policy change that reaches `check_access`."""
		state = {'version': 'v1', 'allowed': True, 'keys': set()}

		class Handler(BaseHTTPRequestHandler):
			def do_HEAD(self):
				state['keys'].add(self.headers['Authorization'])
				self.send_response(200)
				self.send_header(VERSION_HEADER, state['version'])
				self.end_headers()

			def do_POST(self):
				self.rfile.read(int(self.headers['Content-Length']))
				body = json.dumps({'allowed': state['allowed']}).encode()
				self.send_response(200)
				self.send_header('Content-Length', str(len(body)))
				self.end_headers()
				self.wfile.write(body)

			def log_message(self, *args):
				pass

		server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
		threading.Thread(target=server.serve_forever, daemon=True).start()
		monkeypatch.setenv('AMBYTE_CONTROL_PLANE_URL', f'http://127.0.0.1:{server.server_port}')
		monkeypatch.setenv('AMBYTE_POLICY_POLL_INTERVAL', '0.05')
		monkeypatch.setattr(AmbyteClient, '_instance', None)
		reset_config()

		engine = DecisionEngine()
		try:
			assert engine.check_access('urn:test', 'read') is True
			thread = engine._watcher._thread
			wait_until(lambda: engine._watcher._current_version == 'v1')
			assert engine.check_access('urn:test', 'read') is True

			state['allowed'] = False
			assert engine.check_access('urn:test', 'read') is True  # Still cached
			state['version'] = 'v2'
			wait_until(lambda: engine.check_access('urn:test', 'read') is False)

			assert engine._watcher._thread is thread  # Not one thread per check
			assert state['keys'] == {'Bearer sk_test_mock_key'}
		finally:
			engine._watcher.stop()
			server.shutdown()
			server.server_close()
		thread.join(timeout=2)
		assert not thread.is_alive()

	def test_restarts_if_its_thread_is_gone(self, watcher, monkeypatch):
		"""As happens in the worker processes of Gunicorn and Celery, which are forked."""
		watcher.config.policy_poll_interval = 60
		monkeypatch.setattr(watcher, '_poll', lambda client: None)
		watcher.start()
		first = watcher._thread
		watcher._stop_event.set()
		first.join(timeout=2)

		watcher.start()
		assert watcher._thread is not first
		assert watcher._thread.is_alive()
		watcher.stop()

	def test_interval_of_zero_turns_it_off(self, watcher):
		watcher.start()
		assert watcher._thread is None


class TestDecisionEngineInvalidateCache:
	"""Tests for DecisionEngine.invalidate_cache method."""

	def test_invalidate_cache_clears_cache(self):
		"""Verify invalidate_cache clears all cached decisions."""
		with mock.patch.dict(os.environ, {'AMBYTE_MODE': 'OFF'}):
			engine = DecisionEngine.get_instance()

			# Populate cache
			engine._cache['key1'] = True
			engine._cache['key2'] = False
			assert len(engine._cache) == 2

			# Invalidate
			engine.invalidate_cache()

			assert len(engine._cache) == 0

	def test_invalidate_cache_allows_fresh_decisions(self):
		"""Verify that after invalidation, new decisions are fetched."""
		engine = DecisionEngine.get_instance()

		with mock.patch('ambyte.core.decision.get_client') as mock_get_client:
			mock_client = mock_get_client.return_value
			mock_client.check_permission.return_value = True

			# First call - hits network
			engine.check_access('urn:test', 'read')
			assert mock_client.check_permission.call_count == 1

			# Second call - cache hit
			engine.check_access('urn:test', 'read')
			assert mock_client.check_permission.call_count == 1

			# Invalidate cache
			engine.invalidate_cache()

			# Third call - hits network again
			engine.check_access('urn:test', 'read')
			assert mock_client.check_permission.call_count == 2

	def test_answer_that_was_under_way_is_not_cached(self):
		"""The policies change while the server is still answering: that answer may be outdated."""
		engine = DecisionEngine.get_instance()

		def outdated(**kwargs):
			engine.invalidate_cache()
			return True

		with mock.patch('ambyte.core.decision.get_client') as mock_get_client:
			check = mock_get_client.return_value.check_permission
			check.side_effect = outdated
			assert engine.check_access('urn:test', 'read') is True

			check.side_effect = None
			check.return_value = False
			assert engine.check_access('urn:test', 'read') is False
