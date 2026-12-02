"""Orboni's API, as much of it as a Payment Request needs.

Make a checkout session, read one back, close one. `Authorization: Bearer sk_…`, JSON both ways.
"""

import json
import re
import time

import frappe
import requests

from orboni_payments import __version__

SESSION_ID = re.compile(r"^cs_(live|test)_[A-Za-z0-9]+$")
SECRET_KEY = re.compile(r"^sk_(live|test)_[A-Za-z0-9]+$")
WEBHOOK_SECRET = re.compile(r"^whsec_[A-Za-z0-9]+$")

# Seconds Orboni's own "updating, retry" answer may make a customer wait, once.
MAX_RETRY_AFTER = 5


class OrboniError(Exception):
	"""Orboni said no, or could not be reached (`status` 0)."""

	def __init__(self, message: str, error_type: str = "api_error", status: int = 0, param: str = ""):
		super().__init__(message)
		self.message = message
		self.type = error_type
		self.status = status
		self.param = param

	@property
	def not_found(self) -> bool:
		"""Orboni has no such session (another key's mode, a site moved): nothing can be paid on it."""
		return self.status == 404 or self.type == "bad_session_id"

	def __str__(self) -> str:
		return f"{self.type}: {self.message}"


def api_base() -> str:
	# A site's config, not a setting: only for trying the app against another Orboni.
	return (frappe.conf.get("orboni_api_url") or "https://orboni.com").rstrip("/")


class Client:
	def __init__(self, secret: str):
		self.secret = secret
		self.base = api_base()
		# The last answer was one Orboni had kept for its idempotency key: the session as it was then.
		self.replayed = False

	def create_session(self, body: dict, idempotency_key: str) -> dict:
		"""A new checkout session. The key makes a retry return the session the first try made."""
		return self._request("POST", "/v1/checkout/sessions", body, idempotency_key)

	def get_session(self, session_id: str) -> dict:
		self._check_id(session_id)
		return self._request("GET", "/v1/checkout/sessions/" + session_id)

	def expire_session(self, session_id: str) -> dict:
		"""Closes an open session's page, so nobody can pay it any more; Orboni answers with the session
		as it is then (paid meanwhile, it stays paid)."""
		self._check_id(session_id)
		return self._request("POST", "/v1/checkout/sessions/" + session_id + "/expire", {})

	def check_key(self) -> None:
		"""Raises when Orboni refuses the key (or cannot be reached)."""
		self._request("GET", "/v1/checkout/sessions?limit=1")

	@staticmethod
	def _check_id(session_id: str) -> None:
		if not isinstance(session_id, str) or not SESSION_ID.match(session_id):
			raise OrboniError("Not an Orboni checkout session id.", "bad_session_id")

	def _request(self, method: str, path: str, body: dict | None = None, idempotency_key: str | None = None) -> dict:
		headers = {
			"Authorization": "Bearer " + self.secret,
			"Accept": "application/json",
			"User-Agent": f"orboni-erpnext/{__version__}; Frappe/{frappe.__version__}",
		}
		if body is not None:
			headers["Content-Type"] = "application/json"
		if idempotency_key:
			headers["Idempotency-Key"] = idempotency_key
		# A GET, or a POST under an idempotency key, can be sent twice safely.
		retryable = method == "GET" or bool(idempotency_key)

		response = None
		for attempt in range(2):
			try:
				response = requests.request(
					method,
					self.base + path,
					headers=headers,
					data=json.dumps(body) if body is not None else None,
					timeout=(10, 20),
					allow_redirects=False,
				)
			except requests.RequestException as e:
				if retryable and attempt == 0:
					continue
				raise OrboniError(f"Orboni could not be reached ({type(e).__name__}).", "network_error") from e
			# Orboni's own deploy: a few seconds' "503, retry after".
			if response.status_code == 503 and retryable and attempt == 0:
				try:
					wait = int(response.headers.get("Retry-After") or 1)
				except ValueError:
					wait = 1
				time.sleep(min(max(wait, 1), MAX_RETRY_AFTER))
				continue
			break

		self.replayed = response.headers.get("Idempotent-Replayed") == "true"
		try:
			data = response.json()
		except ValueError:
			data = None
		if 200 <= response.status_code < 300 and isinstance(data, dict):
			return data

		error = data.get("error") if isinstance(data, dict) and isinstance(data.get("error"), dict) else {}
		raise OrboniError(
			str(error.get("message") or f"Orboni answered HTTP {response.status_code}."),
			str(error.get("type") or f"http_{response.status_code}"),
			response.status_code,
			str(error.get("param") or ""),
		)
