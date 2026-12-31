import logging
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Security
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.ext.asyncio import AsyncSession
from src.api.deps import VerifyScope, get_current_project, reusable_oauth2
from src.core.scopes import Scope
from src.db.models.tenancy import Project
from src.db.session import get_db
from src.schemas.ingest import IngestAccess, IngestJobRead
from src.services.ingest_service import IngestService

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get(
	'/access',
	response_model=IngestAccess,
	summary='Authorize Ingest API Request',
	description='Confirms that the credentials grant a scope, and which project they apply to.',
)
async def check_ingest_access(
	scope: Literal['policy:read', 'policy:write'],
	token_creds: Annotated[HTTPAuthorizationCredentials, Security(reusable_oauth2)],
	project: Annotated[Project, Depends(get_current_project)],
	db: Annotated[AsyncSession, Depends(get_db)],
):
	"""
	Called by the Ingest API, which has no user database of its own, with its caller's credentials.
	"""
	await VerifyScope(scope)(token_creds, db)
	return IngestAccess(project_id=project.id)


@router.get(
	'/jobs',
	response_model=list[IngestJobRead],
	summary='List Ingestion Jobs',
	description='Returns the status of recent background document processing tasks.',
	# We use POLICY_READ scope because these jobs result in policy creation
	dependencies=[Depends(VerifyScope(Scope.POLICY_READ))],
)
async def list_ingest_jobs(
	project: Annotated[Project, Depends(get_current_project)],
	limit: int = Query(50, ge=1, le=100, description='Max jobs to return'),
):
	"""
	Fetches the active ingestion queue from the shared state store (Redis).
	This allows the UI to show progress bars for PDF parsing and extraction.
	"""
	return await IngestService.get_recent_jobs(project.id, limit=limit)
