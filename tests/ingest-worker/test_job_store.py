import asyncio
import logging

from ingest_worker.config import settings
from ingest_worker.services.job_store import JobStore


def test_redis_password_is_not_logged(monkeypatch, caplog):
	caplog.set_level(logging.DEBUG)
	monkeypatch.setattr(settings, 'REDIS_JOB_STORE_URL', 'redis://:s3cret@redis.example:6379/0')
	store = JobStore()
	asyncio.run(store.initialize())
	assert store._redis.connection_pool.connection_kwargs['password'] == 's3cret'
	assert 'redis.example' in caplog.text
	assert 's3cret' not in caplog.text
