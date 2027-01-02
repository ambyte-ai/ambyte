import itertools
import json
import logging
import os
import queue
import subprocess
import sys
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import httpx
import pytest
from ambyte.client import AmbyteClient
from ambyte.config import reset_config
from ambyte.tracking.lineage import trace
from ambyte.tracking.manager import TrackingManager

AUDIT = '/v1/audit/'
RUN = '/v1/lineage/run'
EVENT = '/v1/lineage/event'


class Server:
	"""
	Records the events it accepts. `answer` is a status code, an error, or a function that takes the
	path, the payload and the API key and returns one of those.
	"""

	def __init__(self):
		self.answer = 200
		self.accepted = []  # (path, event, key)
		self.requests = 0

	def __call__(self, request):
		self.requests += 1
		payload = json.loads(request.read())
		key = request.headers['Authorization'].removeprefix('Bearer ')
		answer = self.answer(request.url.path, payload, key) if callable(self.answer) else self.answer
		if isinstance(answer, Exception):
			raise answer
		if answer < 300:
			events = payload['logs'] if request.url.path == AUDIT else [payload]
			self.accepted += [(request.url.path, event, key) for event in events]
		return httpx.Response(answer)

	@property
	def ids(self):
		return [event['id'] for _, event, _ in self.accepted]


class _WithHeaders:
	def __init__(self, client, headers):
		self.client = client
		self.headers = headers

	def post(self, url, **kwargs):
		return self.client.post(url, headers=self.headers, **kwargs)

	def close(self):
		pass


@pytest.fixture
def server():
	return Server()


@pytest.fixture
def folder(tmp_path, monkeypatch):
	folder = tmp_path / 'unsent'
	monkeypatch.setenv('AMBYTE_UNSENT_EVENTS_MAX_MB', '100')
	monkeypatch.setenv('AMBYTE_UNSENT_EVENTS_PATH', str(folder))
	return folder


@pytest.fixture
def start(server, monkeypatch):
	"""Starts an 'application'. Its background thread sleeps, so that tests decide when to send."""
	managers = []
	# Creating a real client is slow, as it loads the certificates
	client = httpx.Client(transport=httpx.MockTransport(server), base_url='http://test')
	monkeypatch.setattr('ambyte.client.httpx.Client', lambda **kwargs: _WithHeaders(client, kwargs['headers']))
	monkeypatch.setattr('ambyte.client.httpx.AsyncClient', mock.Mock())

	def _start(key='sk_test_1', app='app-1', url='http://test', **settings):
		monkeypatch.setenv('AMBYTE_API_KEY', key)
		monkeypatch.setenv('AMBYTE_SERVICE_NAME', app)
		monkeypatch.setenv('AMBYTE_CONTROL_PLANE_URL', url)
		monkeypatch.setenv('AMBYTE_BATCH_UPLOAD_INTERVAL_SECONDS', '3600')
		for name, value in settings.items():
			monkeypatch.setenv(f'AMBYTE_{name.upper()}', str(value))
		reset_config()
		monkeypatch.setattr(AmbyteClient, '_instance', None)
		manager = TrackingManager()
		monkeypatch.setattr(TrackingManager, '_instance', manager)
		managers.append(manager)
		return manager

	yield _start
	server.answer = 200
	for manager in managers:
		manager.shutdown()
	reset_config()


def saved(folder, pattern='*.json'):
	"""All events in the folder, oldest first."""
	return [event for path in sorted(folder.glob(pattern)) for event in json.loads(path.read_text())]


# ==============================================================================
# SENDING
# ==============================================================================


def test_each_kind_goes_to_its_endpoint(start, server, folder):
	manager = start()
	manager.enqueue('audit', {'id': 'A1'})
	manager.enqueue('lineage_run', {'id': 'R1'})
	manager.enqueue('lineage_event', {'id': 'E1'})
	manager.enqueue('audit', {'id': 'A2'})
	manager._flush_batch()

	assert [(path, event['id']) for path, event, _ in server.accepted] == [
		(AUDIT, 'A1'),
		(AUDIT, 'A2'),
		(RUN, 'R1'),
		(EVENT, 'E1'),
	]
	assert server.requests == 3  # Audit logs are sent together
	assert not saved(folder)


def test_events_are_on_disk_before_they_are_sent(start, server, folder):
	"""Otherwise, they would be lost if the program is killed while sending."""
	on_disk = []
	server.answer = lambda *args: on_disk.extend(saved(folder)) or 200
	manager = start()
	manager.enqueue('audit', {'id': 1})
	manager._flush_batch()
	assert on_disk == [['audit', {'id': 1}]]


def test_flush_sends_more_than_one_batch(start, server, folder):
	manager = start()
	for i in range(1200):
		manager.enqueue('audit', {'id': i})
	manager._flush_batch()
	assert server.ids == list(range(1200))


def test_burst_larger_than_the_queue_is_kept(start, server, folder, caplog):
	manager = start()
	manager._queue = queue.Queue(maxsize=3)
	for i in range(10):
		manager.enqueue('audit', {'id': i})
	manager._flush_batch()
	assert server.ids == list(range(10))
	assert not caplog.records


def test_background_thread_sends_by_itself(start, server, folder):
	accepted = threading.Event()
	server.answer = lambda *args: accepted.set() or 200
	manager = start(batch_upload_interval_seconds='0.05')
	manager.enqueue('audit', {'id': 1})
	assert accepted.wait(5)
	manager.shutdown()
	assert not manager._worker_thread.is_alive()
	assert server.ids == [1]


def test_shutdown_sends_what_is_left(start, server, folder):
	manager = start()
	manager.enqueue('audit', {'id': 1})
	manager.shutdown()
	assert server.ids == [1]
	assert not saved(folder)


def test_short_programs_make_progress_with_older_events_on_a_slow_connection(start, server, folder, monkeypatch):
	manager = start()
	for i in range(3):
		manager.enqueue('audit', {'id': f'old{i}'})
		manager._save_queue()
	monkeypatch.setattr('ambyte.tracking.store.EventStore.is_ours', lambda path: 'new' in path.read_text())

	clock = itertools.count()
	monkeypatch.setattr('ambyte.tracking.manager.time', mock.Mock(monotonic=lambda: next(clock)))

	def slow(*args):
		for _ in range(10):
			next(clock)
		return 200

	server.answer = slow
	for _ in range(2):
		manager.enqueue('audit', {'id': 'new0'})
		manager._save_queue()
	manager.shutdown()
	assert server.ids == ['new0', 'new0', 'old0']  # All of its own, and then until the time is up
	assert len(saved(folder)) == 2


# ==============================================================================
# PROBLEMS
# ==============================================================================


@pytest.mark.parametrize(
	'problem', [httpx.ConnectError('down'), httpx.ReadTimeout('slow'), 500, 502, 503, 429, 401, 403, 404, 301]
)
def test_events_survive_problems_and_restarts(start, server, folder, problem, caplog):
	server.answer = problem
	manager = start()
	manager.enqueue('audit', {'id': 1})
	manager.enqueue('lineage_run', {'id': 2})
	manager._flush_batch()
	manager.enqueue('audit', {'id': 3})
	manager._flush_batch()
	manager.shutdown()
	assert not server.accepted
	assert caplog.text.count('Could not send audit logs') == 1  # Not each time

	server.answer = 200
	start()._flush_batch()
	assert sorted(server.ids) == [1, 2, 3]
	assert not saved(folder)


def test_recovers_without_a_restart(start, server, folder, caplog):
	caplog.set_level(logging.INFO)
	server.answer = 503
	manager = start()
	manager.enqueue('audit', {'id': 1})
	manager._flush_batch()
	server.answer = 200
	manager._flush_batch()  # Nothing new
	assert server.ids == [1]
	assert 'have been sent' in caplog.text


def test_outage_costs_one_request_per_attempt(start, server, folder):
	"""Each of them could take seconds to time out."""
	server.answer = httpx.ConnectTimeout('slow')
	manager = start()
	for i in range(5):
		manager.enqueue('lineage_run', {'id': i})
		manager._save_queue()
	manager._flush_batch()
	assert server.requests == 1


def test_lineage_is_sent_in_its_original_order_after_an_outage(start, server, folder):
	"""An event refers to an earlier run."""
	manager = start()
	server.answer = lambda path, payload, key: 200 if payload['id'] < 3 else httpx.ConnectError('down')
	for i in range(6):
		manager.enqueue('lineage_run' if i % 2 else 'lineage_event', {'id': i})
	manager._flush_batch()
	manager.enqueue('lineage_event', {'id': 6})
	manager._flush_batch()
	assert [event[1]['id'] for event in saved(folder)] == [3, 4, 5, 6]

	server.answer = 200
	manager._flush_batch()
	assert server.ids == [0, 1, 2, 3, 4, 5, 6]


@pytest.mark.parametrize('status', [413, 422])
def test_invalid_event_does_not_hold_up_the_others(start, server, folder, caplog, status):
	def refuse_7(path, payload, key):
		events = payload.get('logs', [payload])
		return status if any(event['id'] == 7 for event in events) else 200

	server.answer = refuse_7
	manager = start()
	for i in range(20):
		manager.enqueue('audit', {'id': i})
	manager._flush_batch()

	assert sorted(server.ids) == [i for i in range(20) if i != 7]
	assert not saved(folder)
	assert saved(folder, '*.refused') == [['audit', {'id': 7}]]
	assert f'refused 1 audit logs or lineage events: HTTP {status}' in caplog.text

	requests = server.requests
	manager._flush_batch()
	assert server.requests == requests  # Not tried again


def test_event_that_breaks_the_server_does_not_hold_up_the_others(start, server, folder):
	server.answer = lambda path, payload, key: 500 if payload['id'] == 0 else 200
	manager = start()
	for i in range(3):
		manager.enqueue('lineage_run', {'id': i})
		manager._save_queue()
	manager._flush_batch()
	manager._flush_batch()
	assert server.ids == [1, 2]
	assert saved(folder) == [['lineage_run', {'id': 0}]]


def test_event_waits_for_its_run(start, server, folder):
	"""The run is still waiting to be sent by another process, for example."""
	server.answer = lambda path, payload, key: 409 if path == EVENT else 200
	manager = start()
	manager.enqueue('lineage_event', {'id': 1})
	manager.enqueue('lineage_run', {'id': 2})
	manager._flush_batch()
	assert server.ids == [2]
	server.answer = 200
	manager._flush_batch()
	assert server.ids == [2, 1]


def test_event_does_not_wait_forever_for_its_run(start, server, folder):
	server.answer = 409
	manager = start()
	manager.enqueue('lineage_event', {'id': 1})
	manager._flush_batch()
	path = next(folder.glob('*.json'))
	rest = path.name.split('-', 1)[1]
	path.rename(path.with_name(f'{time.time_ns() - 25 * 3600 * 10**9:020d}-{rest}'))
	manager._flush_batch()
	assert not saved(folder)
	assert saved(folder, '*.refused') == [['lineage_event', {'id': 1}]]


def test_damaged_file_is_set_aside(start, server, folder, caplog):
	manager = start()
	manager.enqueue('audit', {'id': 1})
	manager._save_queue()
	next(folder.glob('*.json')).write_text('[["audit"')
	manager.enqueue('audit', {'id': 2})
	manager._flush_batch()
	assert server.ids == [2]
	assert 'damaged' in caplog.text
	assert len(list(folder.glob('*.refused'))) == 1


# ==============================================================================
# WHICH KEY MAY SEND WHAT
# ==============================================================================


@pytest.mark.parametrize('first_key', ['sk_test_bad', ''])
def test_sent_with_the_next_key_if_the_first_was_rejected_or_missing(start, server, folder, first_key):
	server.answer = lambda path, payload, key: 403 if key == 'sk_test_bad' else 200
	manager = start(key=first_key) if first_key else start(key='')
	manager.enqueue('audit', {'id': 1})
	if first_key:
		manager._flush_batch()
	else:
		manager._save_queue()
	assert len(saved(folder)) == 1

	start(key='sk_test_good')._flush_batch()
	assert [(event['id'], key) for _, event, key in server.accepted] == [(1, 'sk_test_good')]


def test_missing_key_is_explained_without_asking_the_server(start, server, folder, caplog):
	manager = start(key='')
	manager.enqueue('audit', {'id': 1})
	manager._flush_batch()
	assert server.requests == 0
	assert 'ambyte login' in caplog.text


def test_another_application_does_not_take_the_events(start, server, folder):
	"""Its key may belong to another project."""
	server.answer = lambda path, payload, key: 403 if key == 'sk_test_bad' else 200
	manager = start(key='sk_test_bad', app='app-1')
	manager.enqueue('audit', {'id': 'rejected'})
	manager._flush_batch()
	server.answer = httpx.ConnectError('down')
	manager = start(key='sk_test_1', app='app-1')
	manager.enqueue('audit', {'id': 'outage'})
	manager._save_queue()

	server.answer = 200
	start(key='sk_test_2', app='app-2')._flush_batch()
	assert not server.accepted
	assert len(saved(folder)) == 2


def test_another_application_with_the_same_key_sends_them(start, server, folder):
	"""So, the events of a one-off script don't have to wait until someone runs it again."""
	manager = start(app='script')
	manager.enqueue('audit', {'id': 1})
	manager._save_queue()
	start(app='service')._flush_batch()
	assert server.ids == [1]


def test_events_stay_with_their_server(start, server, folder):
	manager = start(url='http://staging')
	manager.enqueue('audit', {'id': 1})
	manager._save_queue()
	start(url='http://production')._flush_batch()
	assert not server.accepted


def test_applications_without_a_name_are_told_apart_by_folder(start, server, folder, tmp_path, monkeypatch):
	(tmp_path / 'a').mkdir()
	(tmp_path / 'b').mkdir()
	monkeypatch.chdir(tmp_path / 'a')
	manager = start(key='', app='unknown-service')
	manager.enqueue('audit', {'id': 1})
	manager._save_queue()

	monkeypatch.chdir(tmp_path / 'b')
	start(key='sk_test_b', app='unknown-service')._flush_batch()
	assert not server.accepted

	monkeypatch.chdir(tmp_path / 'a')
	start(key='sk_test_a', app='unknown-service')._flush_batch()
	assert server.ids == [1]


@pytest.mark.parametrize(('denied', 'allowed'), [(RUN, AUDIT), (AUDIT, RUN)])
def test_key_that_may_send_only_one_kind(start, server, folder, denied, allowed):
	"""API keys have scopes. Audit logs must not pile up behind lineage, or the other way around."""
	server.answer = lambda path, payload, key: 403 if path == denied else 200
	manager = start()
	for i in range(3):
		manager.enqueue('audit', {'id': f'a{i}'})
		manager.enqueue('lineage_run', {'id': f'l{i}'})
		manager._save_queue()
	manager._flush_batch()
	manager._flush_batch()
	assert [path for path, _, _ in server.accepted] == [allowed] * 3
	assert len(saved(folder)) == 3


def test_neither_files_nor_logs_contain_the_key(start, server, folder, caplog):
	"""httpx quotes a key that contains a line break."""
	server.answer = httpx.LocalProtocolError("Illegal header value b'Bearer sk_live_secret'")
	manager = start(key='sk_live_secret')
	manager.enqueue('audit', {'id': 1})
	manager._flush_batch()
	assert 'LocalProtocolError' in caplog.text
	assert 'sk_live_secret' not in caplog.text
	for path in folder.iterdir():
		assert 'sk_live_secret' not in path.name
		assert b'sk_live_secret' not in path.read_bytes()


# ==============================================================================
# SAVING
# ==============================================================================


def test_only_one_sender_at_a_time(start, server, folder):
	manager = start()
	manager.enqueue('audit', {'id': 1})
	manager._save_queue()
	with manager._store.lock() as locked:
		assert locked
		manager._flush_batch()
		assert not server.accepted
	manager._flush_batch()
	assert server.ids == [1]


def test_lost_events_are_reported_if_the_folder_is_full(start, server, folder, caplog):
	manager = start()
	manager._store.max_bytes = 100
	server.answer = 503
	manager.enqueue('audit', {'id': 'x' * 200})
	manager._flush_batch()
	assert 'Lost 1 audit logs or lineage events: HTTP 503' in caplog.text
	assert 'maximum size' in caplog.text
	assert not saved(folder)


def test_sends_directly_if_saving_is_impossible(start, server, tmp_path, monkeypatch, caplog):
	(tmp_path / 'file').write_text('not a folder')
	monkeypatch.setenv('AMBYTE_UNSENT_EVENTS_MAX_MB', '100')
	manager = start(unsent_events_path=tmp_path / 'file')
	manager.enqueue('audit', {'id': 1})
	manager._flush_batch()
	assert server.ids == [1]
	assert not caplog.records


@pytest.mark.parametrize('settings', [{'unsent_events_max_mb': '0'}, {'mode': 'LOCAL'}])
def test_can_work_without_the_folder(start, server, folder, caplog, settings):
	"""LOCAL mode is for testing: its audit logs must not reach a real server later."""
	manager = start(**settings)
	manager.enqueue('audit', {'id': 1})
	manager._flush_batch()
	assert server.ids == [1]
	server.answer = 403
	manager.enqueue('audit', {'id': 2})
	manager._flush_batch()
	assert 'Lost 1 audit logs or lineage events: API key rejected (403)' in caplog.text
	assert not folder.exists()


def test_default_folder(start, tmp_path, monkeypatch):
	monkeypatch.setattr('pathlib.Path.home', lambda: tmp_path)
	monkeypatch.setenv('AMBYTE_UNSENT_EVENTS_MAX_MB', '100')
	assert start()._store.folder == tmp_path / '.ambyte' / 'unsent'


def test_characters_that_postgres_or_json_cannot_store(start, server, folder):
	manager = start()
	manager.enqueue('audit', {'id': 1, 'resource_urn': 'a\0b', 'nested': {'x': ['\ud800', 'ü']}})
	manager._flush_batch()
	event = server.accepted[0][1]
	assert event['resource_urn'] == 'a\ufffdb'
	assert event['nested'] == {'x': ['?', 'ü']}


@pytest.mark.skipif(os.name == 'nt', reason='Windows has no such permissions')
def test_other_users_cannot_read_the_files(start, folder):
	manager = start()
	manager.enqueue('audit', {'id': 1})
	manager._save_queue()
	assert folder.stat().st_mode & 0o077 == 0
	assert next(folder.glob('*.json')).stat().st_mode & 0o077 == 0


# ==============================================================================
# LOG_ACCESS
# ==============================================================================


def test_without_background_sync(start, server, folder):
	start(enable_background_sync='false')
	client = AmbyteClient.get_instance()
	server.answer = 503
	client.log_access('urn:1', 'read', True)
	assert len(saved(folder)) == 1
	server.answer = 200
	client.log_access('urn:2', 'read', False)
	assert [event['resource_urn'] for _, event, _ in server.accepted] == ['urn:1', 'urn:2']

	with trace(inputs=['a'], outputs=['b']):
		assert server.accepted[-1][0] == RUN
	assert [path for path, _, _ in server.accepted[2:]] == [RUN, RUN, EVENT]


def test_resent_log_keeps_its_id(start, server, folder):
	"""The server uses it to recognize a log it has already stored."""
	seen = []

	def lose_the_first_answer(path, payload, key):
		seen.append(payload['logs'][0]['id'])
		return httpx.ReadTimeout('slow') if len(seen) == 1 else 200

	server.answer = lose_the_first_answer
	manager = start()
	AmbyteClient.get_instance().log_access('urn:1', 'read', True)
	manager._flush_batch()
	manager._flush_batch()
	assert len(seen) == 2
	assert seen[0] == seen[1]


# ==============================================================================
# REAL PROCESSES
# ==============================================================================

PROGRAM = """
import os, sys
from ambyte import audit

@audit(sys.argv[1], action='read')
def read():
	pass

for _ in range(int(sys.argv[2])):
	read()
if sys.argv[3] == 'killed':
	from ambyte.tracking.manager import get_tracker
	get_tracker()._save_queue()
	os._exit(1)
"""


@pytest.fixture
def http_server():
	received = []

	class Handler(BaseHTTPRequestHandler):
		protocol_version = 'HTTP/1.1'

		def do_POST(self):
			received.extend(json.loads(self.rfile.read(int(self.headers['Content-Length'])))['logs'])
			self.send_response(202)
			self.send_header('Content-Length', '0')
			self.end_headers()

		def log_message(self, *args):
			pass

	server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
	threading.Thread(target=server.serve_forever, daemon=True).start()
	server.received = received
	yield server
	server.shutdown()
	server.server_close()


FORKING_PROGRAM = """
import multiprocessing, os, sys
from ambyte import audit

def log(name, times):
	@audit(name, action='read')
	def read():
		pass
	for _ in range(times):
		read()

log('parent', 2)
children = [multiprocessing.get_context('fork').Process(target=log, args=(f'child{i}', 3)) for i in range(3)]
for child in children:
	child.start()
if os.fork() == 0:
	log('os.fork', 3)
	sys.exit()
os.wait()
for child in children:
	child.join()
log('parent', 2)
"""


def run(folder, url, *args, program=PROGRAM):
	env = {**os.environ, 'AMBYTE_CONTROL_PLANE_URL': url, 'AMBYTE_UNSENT_EVENTS_PATH': str(folder)}
	env |= {'AMBYTE_UNSENT_EVENTS_MAX_MB': '100', 'AMBYTE_API_KEY': 'sk_test_1'}
	return subprocess.Popen([sys.executable, '-c', program, *args], env=env)


@pytest.mark.skipif(not hasattr(os, 'fork'), reason='Windows cannot fork')
def test_forked_processes(folder, http_server):
	"""Servers such as Gunicorn and Celery load the application, and then fork. Threads don't survive that."""
	assert run(folder, f'http://127.0.0.1:{http_server.server_port}', program=FORKING_PROGRAM).wait(60) == 0
	# Someone else may have been sending when the last process exited
	assert run(folder, f'http://127.0.0.1:{http_server.server_port}', 'last', '1', '').wait(30) == 0
	counts = Counter(log['resource_urn'] for log in http_server.received)
	assert counts == {'parent': 4, 'child0': 3, 'child1': 3, 'child2': 3, 'os.fork': 3, 'last': 1}
	assert not saved(folder)


def test_many_processes_send_everything_once(folder, http_server):
	"""Including what an earlier process left behind when it was killed."""
	url = f'http://127.0.0.1:{http_server.server_port}'
	assert run(folder, url, 'killed', '3', 'killed').wait(30) == 1
	assert len(saved(folder)) == 3

	processes = [run(folder, url, f'p{i}', '50', '') for i in range(4)]
	assert [process.wait(30) for process in processes] == [0] * 4

	# A process may exit while another one is sending, which then doesn't know about its last file
	assert run(folder, url, 'last', '1', '').wait(30) == 0
	counts = Counter(log['resource_urn'] for log in http_server.received)
	assert counts == {'killed': 3, 'p0': 50, 'p1': 50, 'p2': 50, 'p3': 50, 'last': 1}
	assert len({log['id'] for log in http_server.received}) == 204
	assert not saved(folder)
