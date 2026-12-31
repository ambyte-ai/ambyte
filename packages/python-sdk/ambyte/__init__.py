import warnings

from pydantic import SecretStr

from ambyte.client import AmbyteClient
from ambyte.config import AmbyteMode
from ambyte.context import context
from ambyte.decorators import audit, guard
from ambyte.integrations.databricks import databricks_init
from ambyte.tracking.lineage import trace


def init(api_key: str | None = None, mode: str | None = None):
	"""
	Deprecated: the SDK sets itself up on first use, so this call is no longer needed.

	Settings come from AMBYTE_* environment variables, a .env file, or `ambyte login`.
	"""
	warnings.warn(
		'ambyte.init() is no longer needed and will be removed. '
		'Use the AMBYTE_API_KEY and AMBYTE_MODE environment variables, or `ambyte login`, instead.',
		DeprecationWarning,
		stacklevel=2,
	)

	from ambyte.config import get_config

	cfg = get_config()
	if api_key:
		cfg.api_key = SecretStr(api_key)
	if mode:
		cfg.mode = AmbyteMode(mode)


__all__ = ['AmbyteClient', 'guard', 'audit', 'context', 'trace', 'databricks_init']
