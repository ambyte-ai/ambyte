import logging
from typing import Annotated, Literal

import httpx
from fastapi import Header, HTTPException, Security, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from ingest_worker.config import settings

logger = logging.getLogger(__name__)

bearer_scheme = HTTPBearer(auto_error=True)


class ProjectAccess:
	"""
	FastAPI dependency that resolves the caller's project, or rejects the request.

	The Control Plane owns users, API keys and projects, so the caller's own credentials are forwarded
	to it. Always use the returned project ID rather than any ID supplied in the request.
	Fails closed: if the Control Plane is unreachable, access is denied.
	"""

	def __init__(self, scope: Literal['policy:read', 'policy:write']):
		self.scope = scope

	async def __call__(
		self,
		credentials: Annotated[HTTPAuthorizationCredentials, Security(bearer_scheme)],
		x_ambyte_project_id: Annotated[str | None, Header()] = None,
	) -> str:
		headers = {'Authorization': f'Bearer {credentials.credentials}'}
		if x_ambyte_project_id:
			headers['X-Ambyte-Project-Id'] = x_ambyte_project_id

		try:
			async with httpx.AsyncClient(base_url=settings.CONTROL_PLANE_URL.rstrip('/'), timeout=10.0) as client:
				response = await client.get('/v1/ingest/access', params={'scope': self.scope}, headers=headers)
		except httpx.HTTPError as e:
			logger.error(f'Could not reach the Control Plane to authorize a request: {e}')
			raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail='Authorization unavailable.') from e

		if response.status_code in (400, 401, 403, 404):
			raise HTTPException(response.status_code, detail=response.json().get('detail', 'Not authorized.'))
		if response.status_code != 200:
			logger.error(f'Unexpected authorization response from the Control Plane: {response.status_code}')
			raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail='Authorization unavailable.')

		return response.json()['project_id']
