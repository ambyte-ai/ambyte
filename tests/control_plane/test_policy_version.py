import uuid

import pytest
from fastapi.testclient import TestClient
from src.api.deps import get_current_project, get_current_user_project
from src.core.cache import cache
from src.db.models.tenancy import Project
from src.main import app

PROJECT = Project(id=uuid.uuid4(), name='Test')


class FakeRedis:
	def __init__(self):
		self.data = {}

	async def get(self, key):
		return self.data.get(key)


@pytest.fixture
def redis(monkeypatch):
	redis = FakeRedis()
	monkeypatch.setattr(cache, '_redis', redis)
	monkeypatch.setitem(app.dependency_overrides, get_current_project, lambda: PROJECT)
	monkeypatch.setitem(app.dependency_overrides, get_current_user_project, lambda: PROJECT)
	return redis


@pytest.mark.parametrize('project', ['me', str(PROJECT.id)])
def test_version_is_in_the_header(redis, project):
	client = TestClient(app)  # Without `with`, so that it doesn't connect to Redis
	url = f'/v1/projects/{project}/status'

	response = client.head(url)
	assert response.status_code == 200
	assert response.headers['X-Ambyte-Policy-Version'] == ''

	redis.data[f'project_policy_version:{PROJECT.id}'] = 'v1'
	assert client.head(url).headers['X-Ambyte-Policy-Version'] == 'v1'
