"""POST /v1/audit/ must only accept logs that it has stored, and must recognize logs that are sent again."""

import json
import types
import uuid

import pytest
from fastapi.testclient import TestClient
from src.api import deps
from src.core.cache import cache
from src.db.models.tenancy import Project
from src.db.session import get_db
from src.main import app

LOG = {'actor_id': 'a', 'resource_urn': 'urn:a', 'action': 'read', 'decision': 'ALLOW'}


class Redis:
	def __init__(self):
		self.entries = []
		self.working = True

	def pipeline(self, transaction):
		return self

	async def __aenter__(self):
		return self

	async def __aexit__(self, *args):
		pass

	def xadd(self, stream, fields, **kwargs):
		self.entries.append((stream, json.loads(fields['data'])))

	async def execute(self):
		if not self.working:
			raise ConnectionError('down')
		return ['1-0'] * len(self.entries)


@pytest.fixture
def redis(monkeypatch):
	redis = Redis()
	monkeypatch.setattr(cache, '_redis', redis)
	return redis


@pytest.fixture
def send(redis, monkeypatch):
	async def find_key(token, db):
		return types.SimpleNamespace(scopes=['audit:write'])

	monkeypatch.setattr(deps, 'get_current_api_key', find_key)
	app.dependency_overrides[get_db] = lambda: None
	client = TestClient(app, headers={'Authorization': 'Bearer sk_test_1'})

	def _send(*logs, project=uuid.UUID(int=1)):
		app.dependency_overrides[deps.get_current_project] = lambda: Project(id=project)
		redis.entries.clear()
		response = client.post('/v1/audit/', json={'logs': [{**LOG, **log} for log in logs]})
		return response.status_code, [entry['id'] for _, entry in redis.entries]

	yield _send
	app.dependency_overrides.clear()


def test_same_id_when_sent_again(send):
	log = {'id': str(uuid.uuid4())}
	status, first = send(log)
	assert status == 202
	assert send(log) == (202, first)
	assert send({'id': str(uuid.uuid4())})[1] != first


def test_projects_cannot_take_each_others_ids(send):
	"""The worker ignores IDs that exist, so a project could otherwise suppress another one's logs."""
	log = {'id': str(uuid.uuid4())}
	assert send(log)[1] != send(log, project=uuid.UUID(int=2))[1]


def test_older_clients_send_no_id(send):
	status, ids = send({}, {})
	assert status == 202
	assert len(set(ids)) == 2


def test_not_accepted_if_redis_is_down(send, redis):
	"""The client deletes its copy if we accept the logs."""
	redis.working = False
	assert send({})[0] == 503


def test_nul_characters_are_replaced(send, redis):
	"""Postgres can't store them, which would stop the worker."""
	assert send({'resource_urn': 'a\0b', 'request_context': {'k\0': ['\0']}})[0] == 202
	assert '\\u0000' not in json.dumps(redis.entries)
