"""
The Ingest API must only serve callers the Control Plane vouches for, and only within their own project.
"""

import uuid
from functools import partial
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient
from ingest_worker import auth, main
from ingest_worker.schemas.ingest import IngestJobResponse, IngestStatus

PROJECT_A = str(uuid.uuid4())
PROJECT_B = str(uuid.uuid4())
JOB = str(uuid.uuid4())
PDF = b'%PDF-1.4 confidential'

# Token -> (project, granted scopes)
CREDENTIALS = {
	'member-a': (PROJECT_A, {'policy:read', 'policy:write'}),
	'member-b': (PROJECT_B, {'policy:read', 'policy:write'}),
	'reader-a': (PROJECT_A, {'policy:read'}),
}


def control_plane(request: httpx.Request) -> httpx.Response:
	assert request.url.path == '/v1/ingest/access'
	project, scopes = CREDENTIALS.get(request.headers['Authorization'].removeprefix('Bearer '), (None, set()))
	if project is None or request.url.params['scope'] not in scopes:
		return httpx.Response(403, json={'detail': 'Invalid Credentials'})
	return httpx.Response(200, json={'project_id': project})


@pytest.fixture
def use_control_plane(monkeypatch):
	real_client = httpx.AsyncClient

	def use(handler):
		monkeypatch.setattr(auth.httpx, 'AsyncClient', partial(real_client, transport=httpx.MockTransport(handler)))

	use(control_plane)
	return use


@pytest.fixture
def api(monkeypatch, use_control_plane):
	"""The real app, with storage, Redis and the queue replaced. Holds one document and job, owned by project A."""
	stored = {f'{PROJECT_A}/{JOB}.pdf': PDF}
	jobs = {JOB: IngestJobResponse(job_id=JOB, project_id=PROJECT_A, status=IngestStatus.COMPLETED)}

	async def open_file(key):
		return (iter([stored[key]]), len(stored[key])) if key in stored else None

	async def upload_stream(file_obj, key, content_type):
		stored[key] = file_obj.read()
		return f's3://ambyte-raw/{key}'

	async def create_job(job_id, project_id, filename):
		return IngestJobResponse(job_id=job_id, project_id=project_id, status=IngestStatus.QUEUED)

	monkeypatch.setattr(main.blob_storage, 'open_file', open_file)
	monkeypatch.setattr(main.blob_storage, 'upload_stream', upload_stream)
	monkeypatch.setattr(main.job_store, 'get_job', AsyncMock(side_effect=jobs.get))
	monkeypatch.setattr(main.job_store, 'create_job', create_job)
	monkeypatch.setattr(main, 'redis_pool', AsyncMock())

	client = TestClient(main.app)  # Not used as a context manager, so the lifespan (Redis, Qdrant) doesn't run
	client.stored = stored
	return client


def bearer(token):
	return {'Authorization': f'Bearer {token}'}


def upload(api, headers=None, **data):
	return api.post('/v1/ingest', files={'file': ('a.pdf', PDF, 'application/pdf')}, data=data, headers=headers)


def test_every_endpoint_except_health_requires_credentials(api):
	assert api.get('/health').status_code == 200

	for method, path in [
		('GET', f'/v1/documents/{PROJECT_A}/{JOB}.pdf'),
		('GET', f'/v1/ingest/{JOB}'),
		('POST', '/v1/ingest'),
		('POST', '/v1/ingest/preview'),
	]:
		assert api.request(method, path).status_code in (401, 403), path
		assert api.request(method, path, headers=bearer('forged')).status_code == 403, path


def test_member_can_download_document(api):
	response = api.get(f'/v1/documents/{PROJECT_A}/{JOB}.pdf', headers=bearer('member-a'))

	assert response.status_code == 200
	assert response.content == PDF
	assert response.headers['content-type'] == 'application/pdf'
	assert response.headers['x-content-type-options'] == 'nosniff'
	assert 'no-store' in response.headers['cache-control']


def test_other_projects_cannot_see_documents_or_jobs(api):
	for path in (f'/v1/documents/{PROJECT_A}/{JOB}.pdf', f'/v1/ingest/{JOB}'):
		assert api.get(path, headers=bearer('member-a')).status_code == 200
		assert api.get(path, headers=bearer('member-b')).status_code == 404


def test_upload_is_stored_and_queued_under_the_authorized_project(api):
	response = upload(api, bearer('member-b'), project_id=PROJECT_B)

	assert response.status_code == 202
	job_id = response.json()['job_id']
	assert f'{PROJECT_B}/{job_id}.pdf' in api.stored
	assert main.redis_pool.enqueue_job.await_args.kwargs['project_id'] == PROJECT_B


def test_upload_into_another_project_is_rejected(api):
	assert upload(api, bearer('member-b'), project_id=PROJECT_A).status_code == 403
	main.redis_pool.enqueue_job.assert_not_awaited()


def test_upload_requires_write_scope(api):
	assert upload(api, bearer('reader-a')).status_code == 403


def test_access_is_denied_when_control_plane_is_unavailable(api, use_control_plane):
	def unreachable(request):
		raise httpx.ConnectError('down')

	for handler in (unreachable, lambda request: httpx.Response(500)):
		use_control_plane(handler)
		response = api.get(f'/v1/documents/{PROJECT_A}/{JOB}.pdf', headers=bearer('member-a'))
		assert response.status_code == 503
