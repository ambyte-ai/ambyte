"""An outage may allow access (fail_open). A missing or rejected API key never does."""

import socket
from unittest import mock

import ambyte
import httpx
import pytest
from ambyte.client import AmbyteClient
from ambyte.config import reset_config
from ambyte.core.decision import DecisionEngine
from ambyte.exceptions import AmbyteAccessDenied, AmbyteConnectionError, AmbyteRequestRejected


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
	monkeypatch.setattr(AmbyteClient, '_instance', None)
	monkeypatch.setattr(DecisionEngine, '_instance', None)
	# Don't wait between retries
	monkeypatch.setattr(AmbyteClient._send_check_request.retry, 'sleep', lambda seconds: None)
	monkeypatch.setattr(AmbyteClient._send_check_request_async.retry, 'sleep', mock.AsyncMock())
	reset_config()
	yield
	reset_config()


@pytest.fixture
def server():
	"""Answers all requests with `server.answer`: a status code or an error."""

	class Server:
		answer: int | Exception = 200
		requests = 0

		def __call__(self, request):
			self.requests += 1
			if isinstance(self.answer, Exception):
				raise self.answer
			return httpx.Response(self.answer, json={'allowed': True, 'detail': 'Key Expired'})

	server = Server()
	client = AmbyteClient.get_instance()
	headers = client._headers
	client._client = httpx.Client(transport=httpx.MockTransport(server), base_url='http://test', headers=headers)
	client._async_client = httpx.AsyncClient(
		transport=httpx.MockTransport(server), base_url='http://test', headers=headers
	)
	return server


async def call_guarded(kind):
	calls = []
	if kind == 'sync':

		@ambyte.guard('urn:test', action='read')
		def read():
			calls.append(1)

		read()
	else:

		@ambyte.guard('urn:test', action='read')
		async def read_async():
			calls.append(1)

		await read_async()
	return len(calls) == 1


both = pytest.mark.parametrize('kind', ['sync', 'async'])


@both
@pytest.mark.parametrize('status', [301, 400, 401, 403, 404, 422])
@pytest.mark.asyncio
async def test_rejected_request_blocks(server, kind, status):
	server.answer = status
	with pytest.raises(AmbyteRequestRejected, match=str(status)):
		await call_guarded(kind)
	assert server.requests == 1  # Retrying would not help

	# Not cached: works as soon as the problem is fixed
	server.answer = 200
	assert await call_guarded(kind)


@both
@pytest.mark.parametrize('answer', [500, 502, 503, 408, 429, httpx.ConnectError('down'), httpx.ReadTimeout('slow')])
@pytest.mark.asyncio
async def test_outage_allows_or_blocks_depending_on_fail_open(server, kind, answer, monkeypatch):
	server.answer = answer
	assert await call_guarded(kind)
	assert server.requests == (3 if isinstance(answer, int) else 1)

	monkeypatch.setattr(DecisionEngine, '_instance', None)
	AmbyteClient.get_instance().settings.fail_open = False
	with pytest.raises(AmbyteConnectionError):
		await call_guarded(kind)


@both
@pytest.mark.parametrize('key', ['', None])
@pytest.mark.asyncio
async def test_missing_key_blocks_without_asking_the_server(kind, key, monkeypatch, tmp_path):
	monkeypatch.setattr('pathlib.Path.home', lambda: tmp_path)
	monkeypatch.chdir(tmp_path)
	if key is None:
		monkeypatch.delenv('AMBYTE_API_KEY')
	else:
		monkeypatch.setenv('AMBYTE_API_KEY', key)

	assert 'Authorization' not in AmbyteClient.get_instance()._headers
	with pytest.raises(AmbyteRequestRejected, match='ambyte login'):
		await call_guarded(kind)


@both
@pytest.mark.asyncio
async def test_key_with_a_line_break_blocks_and_is_not_shown(kind, monkeypatch, caplog):
	"""Common when a key is read from a file. httpx reports it like a network problem."""
	monkeypatch.setenv('AMBYTE_API_KEY', 'sk_live_secret\n')
	with socket.create_server(('127.0.0.1', 0)) as listener:
		monkeypatch.setenv('AMBYTE_CONTROL_PLANE_URL', f'http://127.0.0.1:{listener.getsockname()[1]}')
		with pytest.raises(AmbyteRequestRejected, match='line breaks') as error:
			await call_guarded(kind)
	assert 'sk_live_secret' not in str(error.value) + caplog.text


def test_message_explains_what_to_do(server):
	server.answer = 403
	with pytest.raises(AmbyteRequestRejected, match=r'\(403\): Key Expired\. Check AMBYTE_API_KEY'):
		AmbyteClient.get_instance().check_permission('urn:test', 'read')


def test_not_confused_with_a_policy_denial(server):
	assert not issubclass(AmbyteRequestRejected, AmbyteAccessDenied)


@pytest.mark.asyncio
async def test_lists_do_not_look_empty_when_rejected(server):
	server.answer = 403
	client = AmbyteClient.get_instance()
	with pytest.raises(AmbyteRequestRejected):
		client.list_obligations()
	with pytest.raises(AmbyteRequestRejected):
		list(client.iter_inventory())
	with pytest.raises(AmbyteRequestRejected):
		await client.list_obligations_async()
	with pytest.raises(AmbyteRequestRejected):
		await client.list_inventory_page_async()


def test_audit_never_interrupts_the_application(server, monkeypatch):
	AmbyteClient.get_instance().settings.enable_background_sync = False
	server.answer = 403

	@ambyte.audit('urn:test', action='read')
	def read():
		return 'data'

	assert read() == 'data'
