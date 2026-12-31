import asyncio
import json
import uuid

from src.core.cache import cache
from src.services.ingest_service import IngestService


class FakeRedis:
	def __init__(self, data):
		self.data = data

	async def scan_iter(self, match, count):
		for key in self.data:
			yield key

	async def mget(self, keys):
		return [self.data[key] for key in keys]


def test_recent_jobs_only_include_the_requested_project(monkeypatch):
	mine, other = uuid.uuid4(), uuid.uuid4()

	def job(job_id, **extra):
		return json.dumps({'job_id': job_id, 'status': 'COMPLETED', 'stats': {'obligations': ['secret']}, **extra})

	# Other projects' jobs come first and outnumber the limit, so they must not crowd ours out
	data = {f'ambyte:jobs:o{i}': job(f'o{i}', project_id=str(other)) for i in range(10)}
	data['ambyte:jobs:unowned'] = job('unowned')
	data['ambyte:jobs:mine'] = job('mine', project_id=str(mine))
	monkeypatch.setattr(cache, '_redis', FakeRedis(data))

	jobs = asyncio.run(IngestService.get_recent_jobs(mine, limit=2))

	assert [j.job_id for j in jobs] == ['mine']
