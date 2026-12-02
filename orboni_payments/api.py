"""The addresses Orboni and the customer reach: the pay link, the way back from Orboni's page, the webhook.

All three are open to guests: the customer pays without an account, and Orboni has none. The pay link
and the way back carry the Payment Request's own random token; the webhook is signed. None of them
takes an amount, a currency or a state from the request: those are read from the Payment Request
and from Orboni's API.
"""

import json

import frappe

from orboni_payments import checkout
from orboni_payments import payments as orders
from orboni_payments.client import SESSION_ID
from orboni_payments.signature import HEADER, verify


def _commit_answers() -> None:
	# A GET's writes are rolled back when it ends unless asked; the steps commit their own, this is
	# for what is written after the last of them (a log line).
	frappe.local.flags.commit = True


@frappe.whitelist(allow_guest=True, methods=["GET"])
def pay(pr: str = "", token: str = "") -> None:
	"""The Payment Request's payment link: on to Orboni's page, made now or the open one again."""
	_commit_answers()
	if not checkout.token_ok(pr, token):
		checkout.respond("invalid", "")
		return
	kind, url = checkout.payment_page(pr)
	checkout.respond(kind, url, pr, token)


@frappe.whitelist(allow_guest=True, methods=["GET"])
def back(pr: str = "", token: str = "", action: str = "return", session: str = "") -> None:
	"""Back from Orboni's page: `action` "return" once paid (or to pay later), "cancel" from its back link."""
	_commit_answers()
	if not checkout.token_ok(pr, token):
		checkout.respond("invalid", "")
		return
	session_id = session if isinstance(session, str) and SESSION_ID.match(session) else ""
	kind, url = checkout.on_return(pr, session_id, "cancel" if action == "cancel" else "return")
	checkout.respond(kind, url, pr, token, session_id)


@frappe.whitelist(allow_guest=True, methods=["POST"])
def webhook() -> dict:
	"""Orboni's webhook: the event names a session, which is read back from Orboni and applied.

	200 when taken (`received`, `duplicate`, `ignored`); 400 for a bad signature or body; 503 when it
	could not be applied now (busy, Orboni not answering, a step that failed), so Orboni sends it again.
	"""
	_commit_answers()
	secret = orders.webhook_secret()
	if not secret:
		orders.log_error("A webhook arrived, but Orboni Settings has no webhook signing secret: it was not read.")
		return _answer(503, "not_configured")

	body = frappe.request.get_data(cache=True, as_text=False) or b""
	if not verify(secret, body, frappe.get_request_header(HEADER)):
		return _answer(400, "bad_signature")

	try:
		event = json.loads(body)
	except ValueError:
		return _answer(400, "bad_body")
	data = event.get("data") if isinstance(event, dict) else None
	session = data.get("object") if isinstance(data, dict) else None
	if not isinstance(session, dict) or not isinstance(event.get("type"), str) or not isinstance(event.get("id"), str):
		return _answer(400, "bad_body")

	event_type = event["type"]
	sid = session.get("id")
	if not event_type.startswith("checkout.session.") or not isinstance(sid, str) or not SESSION_ID.match(sid):
		return _answer(200, "ignored")

	metadata = session.get("metadata") if isinstance(session.get("metadata"), dict) else {}
	pr_name = session.get("client_reference_id")
	row = orders.record(pr_name) if isinstance(pr_name, str) and pr_name else None
	if not row or str(metadata.get("erpnext_site") or "") != orders.row_site(row):
		# Another site's, or not made by this app: several may share one Orboni project. A page knows
		# the site it was made by, under the name the site had then.
		orders.debug(f"Webhook {event['id']}: session {sid} is not this site's; ignored.")
		return _answer(200, "ignored")
	if metadata.get("erpnext_payment_request") != pr_name or sid not in orders.sessions(row):
		orders.log_error(f"Webhook {event['id']}: session {sid} is not one of payment request {pr_name}'s; ignored.")
		return _answer(200, "ignored")

	status, _session = orders.sync(pr_name, sid, event_type, event["id"])
	if status == "applied":
		return _answer(200, "received")
	if status == "duplicate":
		return _answer(200, "duplicate")
	if status in ("none", "gone"):
		return _answer(200, "ignored")
	return _answer(503, status)


def _answer(code: int, status: str) -> dict:
	frappe.local.response["http_status_code"] = code
	return {"status": status}
