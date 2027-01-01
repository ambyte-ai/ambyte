class AmbyteError(Exception):
	"""Base exception for all Ambyte SDK errors."""

	pass


class AmbyteConnectionError(AmbyteError):
	"""Raised when the SDK cannot connect to the Control Plane and fail_open is False."""

	pass


class AmbyteRequestRejected(AmbyteError):
	"""
	Raised when the API key is missing, or when the Control Plane refuses a request (e.g. an invalid key).
	The fail_open setting does not apply: waiting won't fix this, unlike an outage.
	"""

	pass


class AmbyteAccessDenied(AmbyteError):
	"""Raised by decorators/guards when a policy denies access."""

	pass
