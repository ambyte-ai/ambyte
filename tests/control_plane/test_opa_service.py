import asyncio
import io
import tarfile
import uuid

from src.core.cache import cache
from src.services.opa_service import OpaService


class FakeRedis:
	"""Returns text, like the real client (decode_responses=True)."""

	def __init__(self):
		self.data = {}

	async def get(self, key):
		return self.data.get(key)

	async def set(self, key, value, ex):
		self.data[key] = value.decode() if isinstance(value, bytes) else value


class EmptyDb:
	async def execute(self, query):
		return self

	def scalars(self):
		return self

	def all(self):
		return []


def test_bundle_contains_the_rego_policies(monkeypatch):
	monkeypatch.delenv('AMBYTE_TEMPLATES_PATH', raising=False)
	monkeypatch.setattr(cache, '_redis', FakeRedis())

	project_id = uuid.uuid4()
	bundle = asyncio.run(OpaService.get_or_generate_bundle(EmptyDb(), project_id))

	with tarfile.open(fileobj=io.BytesIO(bundle)) as tar:
		names = tar.getnames()
	assert 'data.json' in names
	assert any(name.endswith('main.rego') for name in names)

	# The second request is served from the cache
	assert asyncio.run(OpaService.get_or_generate_bundle(EmptyDb(), project_id)) == bundle
