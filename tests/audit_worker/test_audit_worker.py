"""The worker that moves audit logs from Redis to Postgres must not lose any if it crashes."""

import asyncio
import importlib.util
import json
import sys
import types
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from sqlalchemy.exc import IntegrityError, OperationalError

SOURCE = Path(__file__).parents[2] / 'apps' / 'audit-log' / 'src'
STREAM = 'audit:logs:p1'


def load(name):
	"""The worker's package is called `src`, like the control plane's, so it can't be imported normally."""
	spec = importlib.util.spec_from_file_location(f'audit_worker_{name}', SOURCE / f'{name}.py')
	module = importlib.util.module_from_spec(spec)
	spec.loader.exec_module(module)
	return module


@pytest.fixture
def config(monkeypatch):
	settings = types.SimpleNamespace(
		CONSUMER_GROUP_NAME='group', CONSUMER_NAME='worker', BATCH_SIZE=2, STREAM_DISCOVERY_INTERVAL=0.01
	)
	monkeypatch.setitem(sys.modules, 'src.config', types.SimpleNamespace(settings=settings))


class Redis:
	"""Streams with one consumer group."""

	def __init__(self):
		self.messages = {}  # stream -> [(id, fields)]
		self.groups = set()
		self.delivered = {}  # stream -> number of messages handed out
		self.pending = {}  # stream -> IDs that were handed out but not confirmed

	def add(self, stream, *logs):
		messages = self.messages.setdefault(stream, [])
		for log in logs:
			messages.append((len(messages) + 1, {b'data': json.dumps(log).encode()}))

	async def scan(self, cursor, match, count):
		return 0, [stream.encode() for stream in self.messages]

	async def xgroup_create(self, stream, group, id, mkstream):
		if stream in self.groups:
			raise Exception('BUSYGROUP Consumer Group name already exists')
		self.groups.add(stream)
		self.delivered[stream] = 0
		self.pending[stream] = []

	async def xreadgroup(self, group, consumer, streams, count, block):
		await asyncio.sleep(0.001)
		response = []
		for stream, position in streams.items():
			if stream not in self.groups:
				raise Exception('NOGROUP No such key or consumer group')
			if position == '>':
				start = self.delivered[stream]
				messages = self.messages[stream][start : start + count]
				self.delivered[stream] += len(messages)
				self.pending[stream] += [id for id, _ in messages]
				if not messages:
					continue
			else:
				after = int(position.split('-')[0])
				ids = [id for id in self.pending[stream] if id > after][:count]
				messages = [(id, dict(self.messages[stream])[id]) for id in ids]
			response.append([stream.encode(), [(f'{id}-0'.encode(), fields) for id, fields in messages]])
		return response

	async def xack(self, stream, group, *ids):
		for id in ids:
			self.pending[stream].remove(int(id.split('-')[0]))


def consume(redis, expected, confirm=True, before=None):
	"""Runs a new worker until it has received that many logs, plus a moment to see whether there are more."""
	module = load('consumer')
	sleep = asyncio.sleep

	async def _consume():
		consumer = module.StreamConsumer(redis)
		received = []

		async def read():
			async for stream, message_id, payload in consumer.consume():
				received.append(payload['id'])
				if confirm:
					await consumer.ack(stream, [message_id])
				if before and len(received) == 1:
					before()

		task = asyncio.create_task(read())
		for _ in range(500):
			if len(received) >= expected:
				break
			await sleep(0.01)
		await sleep(0.05)
		consumer.stop()
		task.cancel()
		await asyncio.gather(task, return_exceptions=True)
		return received

	# Don't wait a whole second for the first stream, or after an error
	with pytest.MonkeyPatch.context() as patch:
		patch.setattr(
			module, 'asyncio', types.SimpleNamespace(create_task=asyncio.create_task, sleep=lambda s: sleep(0.01))
		)
		return asyncio.run(_consume())


def logs(*ids):
	return [{'id': id} for id in ids]


def test_unconfirmed_logs_are_read_again_after_a_crash(config):
	redis = Redis()
	redis.add(STREAM, *logs(1, 2, 3, 4, 5))
	assert consume(redis, 5, confirm=False) == [1, 2, 3, 4, 5]
	redis.add(STREAM, *logs(6))
	assert consume(redis, 6) == [1, 2, 3, 4, 5, 6]
	assert consume(redis, 0) == []


def test_logs_are_read_once_while_running(config):
	redis = Redis()
	redis.add(STREAM, *logs(1, 2, 3))
	assert consume(redis, 4, confirm=False, before=lambda: redis.add(STREAM, *logs(4))) == [1, 2, 3, 4]


def test_log_that_redis_has_dropped_does_not_block_the_others(config):
	redis = Redis()
	redis.add(STREAM, *logs(1, 2, 3))
	consume(redis, 3, confirm=False)
	redis.messages[STREAM][0] = (1, None)
	assert consume(redis, 2) == [2, 3]
	assert redis.pending[STREAM] == []


def test_continues_if_redis_loses_its_data(config):
	redis = Redis()
	redis.add(STREAM, *logs(1))

	def reset():
		redis.groups.clear()
		redis.messages.clear()
		redis.add(STREAM, *logs(2))

	assert consume(redis, 2, confirm=False, before=reset) == [1, 2]


class Engine:
	def __init__(self, error=None):
		self.error = error
		self.stored = []

	@asynccontextmanager
	async def begin(self):
		yield self

	async def execute(self, statement):
		ids = [value for key, value in statement.compile().params.items() if key.startswith('id')]
		if self.error and (error := self.error(ids)):
			raise error
		self.stored += ids


def insert(engine, count):
	repository = load('repository').AuditRepository()
	repository.engine = engine
	rows = [{'id': f'log-{i}', 'action': 'read'} for i in range(count)]
	return asyncio.run(repository.insert_batch(rows))


def test_invalid_log_does_not_block_the_others(config, caplog):
	"""For example, if its project has been deleted in the meantime."""
	engine = Engine(lambda ids: IntegrityError('', {}, Exception('no such project')) if 'log-3' in ids else None)
	assert insert(engine, 10) == 9
	assert sorted(engine.stored) == [f'log-{i}' for i in range(10) if i != 3]
	assert 'log-3' in caplog.text


def test_outage_does_not_drop_logs(config):
	"""The worker then exits without confirming them, and reads them again after the restart."""
	with pytest.raises(OperationalError):
		insert(Engine(lambda ids: OperationalError('', {}, Exception('down'))), 3)
