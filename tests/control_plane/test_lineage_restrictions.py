"""
Restrictions such as "no AI training" also apply to data derived from a resource, and must do so immediately.
These tests run the actual queries, on SQLite.
"""

import asyncio
import uuid

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from src.core.cache import cache
from src.db.base import Base
from src.db.models.inventory import Resource
from src.db.models.lineage import LineageEdge, LineageRun
from src.schemas.check import CheckRequest
from src.schemas.lineage import LineageEventCreate, LineageRunCreate
from src.services.decision_service import DecisionService
from src.services.lineage_service import LineageService
from src.services.policy_service import PolicyService

PROJECT = uuid.uuid4()
OTHER_PROJECT = uuid.uuid4()


@compiles(JSONB, 'sqlite')
def _jsonb_on_sqlite(element, compiler, **kwargs):
	return 'JSON'


class Db:
	"""The parts of AsyncSession that we use, on top of a normal session."""

	def __init__(self, session):
		self.session = session
		self.queries = 0

	async def execute(self, query):
		self.queries += 1
		return self.session.execute(query)

	def add(self, item):
		self.session.add(item)

	def add_all(self, items):
		self.session.add_all(items)

	async def commit(self):
		self.session.commit()

	async def refresh(self, item):
		self.session.refresh(item)


class Redis:
	def __init__(self):
		self.data = {}
		self.error = None

	async def get(self, key):
		if self.error:
			raise self.error
		return self.data.get(key)

	async def set(self, key, value, ex=None):
		if self.error:
			raise self.error
		self.data[key] = value


@pytest.fixture
def db():
	tables = [Base.metadata.tables[name] for name in ('resources', 'lineage_runs', 'lineage_edges', 'obligations')]
	engine = create_engine('sqlite://')
	defaults = [(column, column.server_default) for table in tables for column in table.columns if column.name == 'id']
	for column, _ in defaults:
		column.server_default = None  # Postgres function. Python generates the IDs as well.
	try:
		Base.metadata.create_all(engine, tables=tables)
	finally:
		for column, default in defaults:
			column.server_default = default
	with Session(engine) as session:
		yield Db(session)
	engine.dispose()


@pytest.fixture(autouse=True)
def redis(monkeypatch):
	redis = Redis()
	monkeypatch.setattr(cache, '_redis', redis)
	return redis


def add_resource(db, urn, project=PROJECT, **attributes):
	db.add(Resource(project_id=project, urn=urn, platform='test', attributes=attributes))
	db.session.commit()


def report(db, *steps, run='run-1', project=PROJECT):
	"""Each step is 'source > target'."""
	run_payload = LineageRunCreate(external_run_id=run, started_at='2026-01-01T00:00:00')
	asyncio.run(LineageService.upsert_run(db, project, run_payload))
	created = 0
	for step in steps:
		sources, targets = (part.split(',') for part in step.replace(' ', '').split('>'))
		event = LineageEventCreate(external_run_id=run, inputs=sources, outputs=targets)
		created += asyncio.run(LineageService.create_events(db, project, event))
	return created


def check(db, urn, project=PROJECT, action='train_model'):
	request = CheckRequest(resource_urn=urn, actor_id='a', action=action)
	return asyncio.run(DecisionService.evaluate_access(db, project, request))


def state(db, urn, project=PROJECT):
	return asyncio.run(DecisionService._resolve_lineage_state(db, project, urn))


# ==============================================================================
# IMMEDIATE EFFECT
# ==============================================================================


def test_new_restriction_reaches_all_derived_data_at_once(db):
	add_resource(db, 'raw')
	report(db, 'raw > clean', 'clean > features', 'features > model')
	for urn in ('clean', 'features', 'model'):
		assert check(db, urn).allowed
	assert check(db, 'model').cache_hit

	db.session.scalars(select(Resource)).one().attributes = {'ai_training_allowed': False}
	db.session.commit()
	asyncio.run(PolicyService.mark_changed(PROJECT))  # By InventoryService, see test_inventory_version.py

	for urn in ('clean', 'features', 'model'):
		answer = check(db, urn)
		assert not answer.allowed
		assert 'raw' in answer.reason


def test_new_lineage_reaches_all_derived_data_at_once(db):
	"""Not just the direct target."""
	add_resource(db, 'restricted', ai_training_allowed=False)
	report(db, 'clean > features', 'features > model')
	assert check(db, 'model').allowed
	report(db, 'restricted > clean', run='run-2')
	assert not check(db, 'model').allowed


def test_answer_is_cached_until_something_changes(db, redis):
	report(db, 'raw > model')
	assert state(db, 'model')[1] is False
	queries = db.queries
	assert state(db, 'model')[1] is True
	assert db.queries == queries


def test_change_while_computing_is_not_missed(db, redis, monkeypatch):
	"""An answer based on old data must not be cached for the new version."""
	add_resource(db, 'raw')
	report(db, 'raw > model')
	execute = db.execute

	async def execute_then_change(query):
		result = await execute(query)
		monkeypatch.setattr(db, 'execute', execute)
		await PolicyService.mark_changed(PROJECT)
		return result

	monkeypatch.setattr(db, 'execute', execute_then_change)
	state(db, 'model')
	assert state(db, 'model')[1] is False


def test_lineage_still_applies_without_redis(db, redis):
	add_resource(db, 'raw', ai_training_allowed=False)
	report(db, 'raw > model')
	redis.error = ConnectionError('down')
	assert not check(db, 'model').allowed


@pytest.mark.parametrize(
	('action', 'allowed'),
	[
		('train_model', False),
		('ai_training', False),
		('fine_tune', False),
		('FineTuneModel', False),
		('ai_fine_tuning', False),
		('read', True),
		('ai_rag_query', True),
	],
)
def test_no_ai_training_includes_fine_tuning(db, action, allowed):
	add_resource(db, 'raw', ai_training_allowed=False)
	report(db, 'raw > features', 'features > model')
	assert check(db, 'model', action=action).allowed == allowed


# ==============================================================================
# GRAPH
# ==============================================================================


def test_projects_do_not_affect_each_other(db):
	"""Different projects may use the same URNs."""
	add_resource(db, 'raw', project=OTHER_PROJECT, ai_training_allowed=False, risk_level='HIGH')
	report(db, 'raw > model')
	report(db, 'raw > model', 'raw > other', project=OTHER_PROJECT)
	assert check(db, 'model').allowed
	assert state(db, 'model')[0].inherited_risk == 0
	assert check(db, 'other').allowed
	assert not check(db, 'model', project=OTHER_PROJECT).allowed


def test_data_that_flows_in_a_circle(db):
	add_resource(db, 'raw', ai_training_allowed=False)
	report(db, 'raw > a', 'a > b', 'b > a')
	assert not check(db, 'b').allowed


@pytest.mark.parametrize('level', ['HIGH', 'high', 3, '3'])
def test_levels_may_be_names_or_numbers(db, level):
	"""Names used to fail, which the SDK treats as an outage, and so as permission."""
	add_resource(db, 'raw', risk_level=level, sensitivity=level if level in (3, '3') else 'Confidential')
	report(db, 'raw > model')
	lineage, _ = state(db, 'model')
	assert lineage.inherited_risk == 3
	assert lineage.inherited_sensitivity == 3


@pytest.mark.parametrize('level', ['enormous', '', None, 99, ['HIGH']])
def test_unknown_level_does_not_break_the_check(db, level):
	add_resource(db, 'raw', risk_level=level, sensitivity=level, ai_training_allowed=False)
	report(db, 'raw > model')
	assert not check(db, 'model').allowed


def test_analysis(db):
	add_resource(db, 'raw', risk_level='HIGH', ai_training_allowed=False)
	report(db, 'raw > a', 'a > model')
	analysis = asyncio.run(LineageService.analyze_node(db, PROJECT, 'model'))
	assert analysis.inherited_risk == 'HIGH'
	assert analysis.poisoned_constraints == ['raw']
	assert sorted(analysis.upstream_path) == ['a', 'raw']


# ==============================================================================
# EVENTS
# ==============================================================================


def test_event_that_is_sent_again_is_stored_once(db):
	assert report(db, 'a,b > x,y') == 4
	assert report(db, 'a,b > x,y') == 0
	assert report(db, 'a,b > x,z') == 2
	assert len(db.session.scalars(select(LineageEdge)).all()) == 6


def test_repeated_job_keeps_the_cache(db, redis):
	"""Each new version makes all SDKs drop their cached decisions."""
	report(db, 'a > b')
	version = redis.data[f'project_policy_version:{PROJECT}']
	assert report(db, 'a > b', run='run-2') == 1
	assert redis.data[f'project_policy_version:{PROJECT}'] == version
	report(db, 'a > c', run='run-2')
	assert redis.data[f'project_policy_version:{PROJECT}'] != version


def test_large_job(db, monkeypatch):
	"""One query parameter per pair would exceed the database's limit if there are many inputs and outputs."""
	sizes = []
	execute = db.execute

	async def measure(query):
		values = query.compile().params.values()
		sizes.append(sum(len(value) if isinstance(value, list) else 1 for value in values))
		return await execute(query)

	monkeypatch.setattr(db, 'execute', measure)
	event = ' > '.join(','.join(f'{kind}{i}' for i in range(30)) for kind in 'st')
	assert report(db, event) == 900
	assert report(db, event) == 0
	assert max(sizes) < 100


def test_event_of_unknown_run_is_not_accepted(db):
	"""It can't be stored, and the client deletes its copy if we accept it."""
	event = LineageEventCreate(external_run_id='unknown', inputs=['a'], outputs=['b'])
	with pytest.raises(HTTPException) as error:
		asyncio.run(LineageService.create_events(db, PROJECT, event))
	assert error.value.status_code == 409


def test_run_is_marked_as_finished(db):
	start = LineageRunCreate(external_run_id='r', started_at='2026-01-01T00:00:00')
	end = LineageRunCreate(external_run_id='r', ended_at='2026-01-01T01:00:00', success=True)
	for payload in (start, end, start):  # The start is sent again
		asyncio.run(LineageService.upsert_run(db, PROJECT, payload))
	run = db.session.scalars(select(LineageRun)).one()
	assert run.ended_at is not None
	assert run.success
