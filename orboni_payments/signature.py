"""Orboni's webhook signature.

`Webhook-Signature: t=<unix>,v1=<hex HMAC-SHA256 of "<t>.<body>">`, the scheme Stripe uses. After a
secret is rolled Orboni signs with both for a while, so any `v1` may match.
"""

import hashlib
import hmac
import time

HEADER = "Webhook-Signature"

# Seconds a signature stays good: an old event replayed later is refused.
TOLERANCE = 300


def verify(secret: str, body: bytes, header: str | None, now: int | None = None) -> bool:
	if not secret or not header:
		return False

	parts: dict[str, list[str]] = {}
	for pair in header.split(","):
		key, sep, value = pair.strip(" \t").partition("=")
		if sep:
			parts.setdefault(key, []).append(value)

	try:
		timestamp = int(parts.get("t", [""])[0])
	except ValueError:
		return False
	now = int(time.time()) if now is None else int(now)
	if timestamp <= 0 or abs(now - timestamp) > TOLERANCE:
		return False

	expected = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest().encode()
	# As bytes: a header may carry any character, which compare_digest refuses in a str.
	return any(hmac.compare_digest(expected, candidate.encode()) for candidate in parts.get("v1", []))
