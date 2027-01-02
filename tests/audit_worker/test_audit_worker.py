"""The worker that moves audit logs from Redis to Postgres, and seals them, must cope with crashes and outages."""

import asyncio
import importlib.util
import json
import logging
import sys
import types
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from redis.exceptions import LockError
from sqlalchemy.exc import IntegrityError, OperationalError

SOURCE = Path(__file__).parents[2] / 'apps' / 'audit-log' / 'src'
STREAM = 'audit:logs:p1'


def load(name):
	"""The worker's package is called `src`, like the control plane's, so it can't be imported normally."""
	spec = importlib.util.spec_from_file_location(f'audit_worker_{name.replace("/", "_")}', SOURCE / f'{name}.py')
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


# ==============================================================================
# SEALING
# ==============================================================================


class JobRedis:
	"""What the sealer uses: one stream with one consumer group, and keys that can expire."""

	def __init__(self):
		self.now = 0
		self.wipe()

	def wipe(self):
		self.keys = {}  # name -> (value, expires at)
		self.jobs = {}
		self.unread = None  # There is no consumer group
		self.last_id = 0

	def copy(self):
		copy = JobRedis()
		copy.now, copy.keys, copy.jobs = self.now, dict(self.keys), dict(self.jobs)
		copy.unread, copy.last_id = list(self.unread), self.last_id
		return copy

	def run(self, command, *args, **kwargs):
		return getattr(self, f'_{command}')(*args, **kwargs)

	def _set(self, key, value, nx=False, ex=None):
		if nx and self._get(key):
			return None
		self.keys[key] = (value, self.now + ex)
		return True

	def _get(self, key):
		value, expires_at = self.keys.get(key, (None, 0))
		return value if expires_at > self.now else None

	def _delete(self, key):
		self.keys.pop(key, None)

	def _xadd(self, stream, fields):
		self.last_id += 1
		message_id = f'{self.last_id}-0'
		self.jobs[message_id] = {key.encode(): value.encode() for key, value in fields.items()}
		if self.unread is not None:
			self.unread.append(message_id)

	def _xack(self, stream, group, message_id):
		pass

	def _xdel(self, stream, message_id):
		self.jobs.pop(message_id, None)

	async def set(self, *args, **kwargs):
		return self._set(*args, **kwargs)

	async def get(self, key):
		value = self._get(key)
		return value and value.encode()

	async def expire(self, key, seconds):
		self.keys[key] = (self.keys[key][0], self.now + seconds)

	async def xgroup_create(self, stream, group, id, mkstream):
		if self.unread is not None:
			raise Exception('BUSYGROUP Consumer Group name already exists')
		self.unread = list(self.jobs)

	async def xreadgroup(self, group, consumer, streams, count, block):
		await asyncio.sleep(0.001)
		if self.unread is None:
			raise Exception("NOGROUP No such key 'audit:jobs:seal' or consumer group")
		if not self.unread:
			return []
		message_id = self.unread.pop(0)
		return [[b'audit:jobs:seal', [(message_id.encode(), self.jobs[message_id])]]]

	def pipeline(self, transaction):
		return Pipeline(self)

	@asynccontextmanager
	async def lock(self, key, timeout, blocking):
		if not self._set(key, 'locked', nx=True, ex=timeout):
			raise LockError('Unable to acquire lock within the time specified')
		try:
			yield types.SimpleNamespace(locked=self.is_locked)
		finally:
			self._delete(key)

	async def is_locked(self):
		return True


class Pipeline:
	def __init__(self, redis):
		self.redis = redis
		self.commands = []

	async def __aenter__(self):
		return self

	async def __aexit__(self, *args):
		pass

	def __getattr__(self, command):
		return lambda *args, **kwargs: self.commands.append((command, args, kwargs))

	async def execute(self):
		return [self.redis.run(command, *args, **kwargs) for command, args, kwargs in self.commands]


class Projects:
	"""Stands in for the database. Contains the projects with unsealed logs."""

	def __init__(self, *projects):
		self.unsealed = {str(project) for project in projects}
		self.engine = self

	@asynccontextmanager
	async def begin(self):
		yield self

	async def execute(self, statement):
		return self

	def scalars(self):
		return self

	def all(self):
		return sorted(self.unsealed)


PROJECT = '00000000-0000-0000-0000-000000000001'


@pytest.fixture
def start_sealer(config, monkeypatch):
	"""Returns a function that starts a sealer. `attempts` records its attempts, and `on_attempt` may fail or wait."""
	settings = sys.modules['src.config'].settings
	settings.SEAL_MIN_LOGS, settings.SEAL_MAX_TIME_WINDOW = 1, 1
	settings.SYSTEM_PRIVATE_KEY = '01' * 32
	monkeypatch.setitem(sys.modules, 'src.repository', load('repository'))
	monkeypatch.setitem(sys.modules, 'src.crypto', types.ModuleType('src.crypto'))
	for name in ('merkle', 'signer'):
		monkeypatch.setitem(sys.modules, f'src.crypto.{name}', load(f'crypto/{name}'))
	module = load('sealer')
	sleep = asyncio.sleep
	# The sealer waits a second after an error
	monkeypatch.setattr(
		module, 'asyncio', types.SimpleNamespace(gather=asyncio.gather, sleep=lambda s: sleep(min(s, 0.005)))
	)

	def _start(redis, projects, on_attempt=None):
		sealer = module.SealerService(projects, redis)
		sealer.attempts = []

		async def seal(project_id):
			sealer.attempts.append(str(project_id))
			if on_attempt:
				await on_attempt(len(sealer.attempts))
			projects.unsealed.discard(str(project_id))

		sealer._process_project_logic = seal
		sealer.task = asyncio.create_task(sealer.start())
		return sealer

	return _start


async def until(condition, seconds=3):
	for _ in range(seconds * 200):
		if condition():
			return True
		await asyncio.sleep(0.005)
	return False


async def stop(sealer):
	sealer.task.cancel()
	await asyncio.gather(sealer.task, return_exceptions=True)


def test_projects_are_sealed_once(start_sealer):
	async def scenario():
		redis, projects = JobRedis(), Projects(PROJECT, PROJECT.replace('1', '2'))
		sealer = start_sealer(redis, projects)
		assert await until(lambda: not projects.unsealed)
		await asyncio.sleep(0.05)
		assert len(sealer.attempts) == 2
		assert not redis.jobs  # Redis would otherwise fill up with old jobs
		projects.unsealed.add(PROJECT)  # New logs
		assert await until(lambda: not projects.unsealed)
		await stop(sealer)

	asyncio.run(scenario())


def test_waiting_project_is_not_queued_again(start_sealer):
	async def scenario():
		redis, projects = JobRedis(), Projects(PROJECT)
		sealer = start_sealer(redis, projects, on_attempt=lambda n: asyncio.sleep(0.1))
		assert await until(lambda: sealer.attempts)
		await asyncio.sleep(0.05)  # The scheduler runs several times
		assert len(redis.jobs) == 1
		await stop(sealer)

	asyncio.run(scenario())


def test_failed_attempt_is_repeated(start_sealer):
	"""For example, if the database is down for a moment. The project used to be skipped from then on."""

	async def fail_twice(attempt):
		if attempt <= 2:
			raise ConnectionError('database is down')

	async def scenario():
		projects = Projects(PROJECT)
		sealer = start_sealer(JobRedis(), projects, on_attempt=fail_twice)
		assert await until(lambda: not projects.unsealed)
		assert len(sealer.attempts) == 3
		await stop(sealer)

	asyncio.run(scenario())


def test_crash_while_sealing(start_sealer):
	"""A killed process can't clean up, so its project stays marked as queued, and locked."""

	async def scenario():
		redis, projects = JobRedis(), Projects(PROJECT)
		sealer = start_sealer(redis, projects, on_attempt=lambda n: asyncio.sleep(60))
		assert await until(lambda: sealer.attempts)
		after_crash = redis.copy()
		await stop(sealer)

		sealer = start_sealer(after_crash, projects)
		await asyncio.sleep(0.05)
		assert projects.unsealed
		after_crash.now += 301
		assert await until(lambda: not projects.unsealed)
		await stop(sealer)

	asyncio.run(scenario())


def test_shutdown_while_sealing(start_sealer):
	"""The next process must not have to wait."""

	async def scenario():
		redis, projects = JobRedis(), Projects(PROJECT)
		sealer = start_sealer(redis, projects, on_attempt=lambda n: asyncio.sleep(60))
		assert await until(lambda: sealer.attempts)
		await stop(sealer)
		redis.now += 16  # Another process can become the leader

		sealer = start_sealer(redis, projects)
		assert await until(lambda: not projects.unsealed)
		await stop(sealer)

	asyncio.run(scenario())


def test_sealing_continues_if_redis_loses_its_data(start_sealer):
	async def scenario():
		redis, projects = JobRedis(), Projects(PROJECT)
		sealer = start_sealer(redis, projects)
		assert await until(lambda: not projects.unsealed)
		redis.wipe()
		projects.unsealed.add(PROJECT)
		assert await until(lambda: not projects.unsealed)
		await stop(sealer)

	asyncio.run(scenario())


def test_sealing_starts_even_if_redis_was_down_at_first(start_sealer, monkeypatch):
	async def scenario():
		redis, projects = JobRedis(), Projects(PROJECT)
		create = redis.xgroup_create
		errors = [ConnectionError('down')]

		async def fail_once(*args, **kwargs):
			if errors:
				raise errors.pop()
			await create(*args, **kwargs)

		redis.xgroup_create = fail_once
		sealer = start_sealer(redis, projects)
		assert await until(lambda: not projects.unsealed)
		await stop(sealer)

	asyncio.run(scenario())


# ==============================================================================
# LOGGING
# ==============================================================================


@pytest.mark.parametrize(
	'url',
	[
		'postgresql+psycopg://user:s3cret@db.example:5432/ambyte',
		'postgresql+psycopg://user@db.example/ambyte?password=s3cret',
	],
)
def test_database_password_is_not_logged(config, caplog, url):
	caplog.set_level(logging.DEBUG)
	sys.modules['src.config'].settings.DATABASE_URL = url

	async def connect():
		repository = load('repository').AuditRepository()
		await repository.connect()
		assert repository.engine.url.host == 'db.example'
		await repository.close()

	asyncio.run(connect())
	assert 'Connecting to database: db.example/ambyte' in caplog.text
	assert 's3cret' not in caplog.text
