import asyncio
import uuid

import pytest
from ambyte_schemas.models.inventory import ResourceCreate
from src.core.cache import cache
from src.services.inventory_service import InventoryService


class FakeRedis:
	def __init__(self):
		self.data = {}

	async def set(self, key, value):
		self.data[key] = value

	async def scan_iter(self, match):
		for key in []:
			yield key


class FakeDb:
	"""The inventory before the sync, as (urn, attributes) rows."""

	def __init__(self, rows):
		self.rows = rows

	async def execute(self, query):
		return self

	async def commit(self):
		pass

	def all(self):
		return self.rows

	def scalars(self):
		return self


TAGS = {'env': 'prod'}


@pytest.mark.parametrize(
	('before', 'synced', 'changed'),
	[
		([], {'tags': TAGS}, True),
		([], {}, True),  # A new resource can match a policy by its URN alone
		([('urn:a', {'tags': TAGS})], {'tags': TAGS}, False),
		([('urn:a', {'tags': TAGS, 'rows': 1})], {'tags': TAGS, 'rows': 2}, False),
		([('urn:a', {'tags': TAGS})], {'tags': {'env': 'dev'}}, True),
		([('urn:a', {'tags': TAGS})], {}, True),
		([('urn:a', None)], {'tags': {}}, False),
		([('urn:a', {})], {'ai_training_allowed': False}, True),
		([('urn:a', {'ai_training_allowed': False})], {'ai_training_allowed': False}, False),
		([('urn:a', {'ai_training_allowed': False})], {}, True),
		([('urn:a', {'risk_level': 'LOW'})], {'risk_level': 'HIGH'}, True),
		([('urn:a', {'sensitivity': 1})], {'sensitivity': 3}, True),
	],
)
def test_new_policy_version_only_if_decisions_change(monkeypatch, before, synced, changed):
	redis = FakeRedis()
	monkeypatch.setattr(cache, '_redis', redis)
	resource = ResourceCreate(urn='urn:a', platform='test', attributes=synced)

	project_id = uuid.uuid4()
	asyncio.run(InventoryService.upsert_batch(FakeDb(before), project_id, [resource]))

	assert (f'project_policy_version:{project_id}' in redis.data) == changed
