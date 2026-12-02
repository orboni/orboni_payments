"""The customer's side: the pay link opens Orboni's page, and Orboni's page sends the customer back.

The Payment Request's own payment link (its `payment_url`, in its email and behind the portal's Pay)
is an address on this site, not Orboni's page: the page is made, or the open one reused, only when
the customer clicks, from the Payment Request as it is then.
"""

import hmac
import time
from urllib.parse import quote, urlencode

import frappe
from frappe import _
from frappe.utils import cint, escape_html, get_url, validate_email_address

from orboni_payments import money
from orboni_payments import payments as orders
from orboni_payments.client import SESSION_ID, Client, OrboniError

PAY_METHOD = "/api/method/orboni_payments.api.pay"
BACK_METHOD = "/api/method/orboni_payments.api.back"
WEBHOOK_METHOD = "/api/method/orboni_payments.api.webhook"

# A page with less time left than this is not sent again: the customer could not finish on it.
REUSE_MIN_SECONDS = 300

DESCRIPTION_MAX = 250
DETAILS_MAX = 500


class Refused(Exception):
	def __init__(self, kind: str):
		super().__init__(kind)
		self.kind = kind


def pay_link(pr_name: str, token: str, base: str = "") -> str:
	return (base or get_url()).rstrip("/") + PAY_METHOD + "?" + urlencode({"pr": pr_name, "token": token})


def back_link(pr_name: str, token: str, action: str, base: str) -> str:
	# `{CHECKOUT_SESSION_ID}` as it is: Orboni puts the session's id in its place.
	return (
		base.rstrip("/")
		+ BACK_METHOD
		+ "?"
		+ urlencode({"pr": pr_name, "token": token, "action": action})
		+ "&session={CHECKOUT_SESSION_ID}"
	)


def webhook_address() -> str:
	return get_url(WEBHOOK_METHOD)


def token_ok(pr_name: str, token: str) -> frappe._dict | None:
	"""The Payment Request's row, when the link's token is its own."""
	if not isinstance(pr_name, str) or not isinstance(token, str) or not pr_name or not token:
		return None
	row = orders.record(pr_name)
	if not row or not row.token or not hmac.compare_digest(str(row.token).encode(), token.encode()):
		return None
	return row


# The pay link
# ------------


def payment_page(pr_name: str) -> tuple[str, str]:
	"""Where the pay link goes: `("redirect", Orboni's page)`, `("paid", "")` or a refusal's kind."""
	pr = frappe.get_doc("Payment Request", pr_name)
	if pr.payment_gateway != orders.GATEWAY:
		# Another gateway's: never an Orboni page, whatever row there is.
		return "invalid", ""
	if pr.docstatus == 1 and pr.status == "Paid":
		return "paid", ""
	if not orders.waiting(pr):
		return "closed", ""

	currency = (pr.currency or "").upper()
	if not money.supports(currency):
		return "currency", ""
	amount = money.minor(pr.grand_total, currency)
	if amount <= 0:
		return "amount", ""
	if currency == "USD" and amount < money.MIN_CENTS:
		return "minimum_usd", ""
	if not orders.secret_key():
		orders.log_error("No secret key in Orboni Settings: a customer could not pay.", pr_name=pr_name)
		orders._commit()
		return "unavailable", ""

	client = Client(orders.secret_key())
	row = orders.record(pr_name)

	# Opened again while a payment is on its way on the page open before, or paid there meanwhile:
	# the Payment Request follows that, never a second page. A page that cannot be read now may be
	# one of those: none is made then.
	current = None
	if row.session_id:
		try:
			current = client.get_session(row.session_id)
		except OrboniError as e:
			if not e.not_found:
				orders.log_error(
					f"Payment Request {pr_name}: could not read session {row.session_id}, so no new one is made: {e}",
					pr_name=pr_name,
				)
				orders._commit()
				return "unavailable", ""
	if orders.part_paid_closed(row) or (current and orders.state_of(current) == "expired:partially_paid"):
		# Part of it arrived before a page closed: the merchant settles that first.
		return "part_paid", ""
	if current and orders.money_moving_state(orders.state_of(current)):
		if current.get("status") == "open" and current.get("payment_status") == "partially_paid" and current.get("url"):
			# The rest is paid on the same page.
			return "redirect", str(current["url"])
		orders.sync(pr_name, str(current["id"]))
		if frappe.db.get_value("Payment Request", pr_name, "status") == "Paid":
			return "paid", ""
		return "moving", ""

	# Money on its way, held, or being recorded on an older page: read again, and no new page while so.
	_step, paid_by = orders.step_of(row)
	older = [sid for sid, state in orders.states(row).items() if sid != row.session_id and orders.on_its_way_state(state)]
	if orders.unfinished(row):
		older.append(paid_by)
	for sid in dict.fromkeys(older):
		status, session = orders.sync(pr_name, sid)
		if frappe.db.get_value("Payment Request", pr_name, "status") == "Paid":
			return "paid", ""
		if status in ("busy", "unavailable", "failed") or (
			status == "applied" and orders.on_its_way_state(orders.state_of(session))
		):
			return "moving", ""
		if orders.unfinished(orders.record(pr_name)):
			return "moving", ""

	orders._commit()
	try:
		if not orders._lock(pr_name):
			return "closed", ""
	except orders.Busy:
		return "busy", ""
	try:
		url = session_url(pr, client, amount, currency, current)
		orders._commit()
		return "redirect", url
	except Refused as r:
		frappe.db.rollback()
		return r.kind, ""
	except Exception:
		frappe.db.rollback()
		orders.log_error(f"Payment Request {pr_name}: the payment page could not be made.", frappe.get_traceback(), pr_name)
		orders._commit()
		return "unavailable", ""


def reusable(session: dict | None, amount: int, currency: str, row) -> bool:
	"""The open page, sent again: time left, the same amount, and it sends the customer back here."""
	return bool(
		session
		and session.get("status") == "open"
		and session.get("url")
		and cint(session.get("expires_at")) > int(time.time()) + REUSE_MIN_SECONDS
		and cint(session.get("amount_total")) == amount
		and str(session.get("currency") or "").upper() == currency
		and session.get("success_url") == back_link(row.name, row.token, "return", orders.row_base(row))
	)


def session_url(pr, client: Client, amount: int, currency: str, current: dict | None) -> str:
	"""The open page again while it has time left, else a new one. Under the Payment Request's lock."""
	pr_name = pr.name
	# As it is now, under the lock: paid or cancelled, or a page closed part paid, since it was read.
	pr.reload()
	if not orders.waiting(pr):
		raise Refused("paid" if pr.status == "Paid" else "closed")
	row = orders.record(pr_name)
	if orders.part_paid_closed(row):
		raise Refused("part_paid")
	if row.session_id and (not current or current.get("id") != row.session_id):
		# Another click made a page meanwhile.
		try:
			current = client.get_session(row.session_id)
		except OrboniError as e:
			if not e.not_found:
				raise Refused("unavailable") from e
			current = None
	if reusable(current, amount, currency, row):
		return str(current["url"])

	body = session_body(pr, amount, currency, row)
	attempt = cint(row.attempt) + 1
	known = orders.sessions(row)
	session = None
	for _try in range(3):
		key = f"erp-{orders.row_site(row)}-{pr_name[:180]}-{row.instance_key}-{amount}{currency.lower()}-{attempt}"
		try:
			made = client.create_session(body, key)
		except OrboniError as e:
			# The key was used with another body (the customer's language changed): the next one.
			if e.type == "idempotency_error" and e.status == 400 and _try < 2:
				attempt += 1
				continue
			raise Refused(refusal_of(pr_name, e)) from e
		if client.replayed:
			# Orboni answered with the page this key made before, as it was then: read as it is now.
			sid = str(made.get("id") or "")
			if SESSION_ID.match(sid) and sid not in known:
				known.append(sid)
			try:
				made = client.get_session(sid)
			except OrboniError as e:
				if not e.not_found:
					raise Refused("unavailable") from e
				made = None
			if not reusable(made, amount, currency, row):
				attempt += 1
				continue
		session = made
		break

	sid = str((session or {}).get("id") or "")
	if not SESSION_ID.match(sid) or not session.get("url"):
		orders.log_error(f"Payment Request {pr_name}: Orboni's answer had no session.", pr_name=pr_name)
		raise Refused("unavailable")

	new = sid not in orders.sessions(row)
	orders.save(
		pr_name,
		sessions=known if sid in known else [*known, sid],
		session_id=sid,
		amount=str(amount),
		currency=currency.lower(),
		attempt=attempt,
		expires_at=cint(session.get("expires_at")),
	)
	orders.schedule(pr_name, cint(session.get("expires_at")))
	if new:
		with orders.as_administrator():
			orders.comment(
				pr,
				_("Orboni payment page {0} opened for {1}.").format(sid, money.format_minor(amount, currency)),
			)
	orders.debug(f"Payment Request {pr_name}: session {sid} made (attempt {attempt}).")
	return str(session["url"])


def session_body(pr, amount: int, currency: str, row) -> dict:
	company = pr.company or frappe.db.get_value(pr.reference_doctype, pr.reference_name, "company") or ""
	base = orders.row_base(row)
	body = {
		"amount": amount,
		"currency": currency.lower(),
		"description": fit(pr.subject or _("Payment Request {0}").format(pr.name), DESCRIPTION_MAX),
		"details": fit(_("Payment Request {0} at {1}").format(pr.name, company), DETAILS_MAX),
		"client_reference_id": pr.name,
		"success_url": back_link(pr.name, row.token, "return", base),
		"cancel_url": back_link(pr.name, row.token, "cancel", base),
		"metadata": {"erpnext_payment_request": pr.name, "erpnext_site": orders.row_site(row)},
	}
	email = validate_email_address((pr.email_to or "").strip())
	if email and "," not in email:
		body["customer_email"] = email
	locale = str(frappe.local.lang or "").strip()
	if locale and len(locale) <= 35 and locale.replace("-", "").replace("_", "").isalnum():
		body["locale"] = locale
	return body


def fit(text: str, limit: int) -> str:
	text = " ".join(str(text or "").split())
	return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def refusal_of(pr_name: str, error: OrboniError) -> str:
	message = error.message.lower()
	if error.type == "amount_too_small":
		return "minimum"
	if error.param == "amount" and error.status < 500:
		return "maximum" if ("at most" in message or "greater than" in message) else "minimum"
	if error.param == "currency" and error.status < 500 and error.type != "rate_unavailable":
		return "currency"
	# Anything else (the day's rate not known yet, `rate_unavailable`, included) passes: tried again.
	if error.type == "authentication_error" or error.status == 401:
		orders.log_error(
			f"Orboni refused the secret key in Orboni Settings: customers cannot pay ({error.message}).",
			pr_name=pr_name,
		)
	else:
		orders.log_error(f"Payment Request {pr_name}: Orboni did not make a payment page: {error}", pr_name=pr_name)
	orders._commit()
	return "unavailable"


# Back from Orboni's page
# -----------------------


def on_return(pr_name: str, session_id: str, action: str) -> tuple[str, str]:
	"""The customer back from Orboni's page (`action` "return"), or from its back link ("cancel"):
	the page read back and applied, then where to send them."""
	row = orders.record(pr_name)
	known = orders.sessions(row)
	sid = session_id if session_id in known else str(row.session_id or "")
	if not sid:
		return route(pr_name, None)

	status, session = orders.sync(pr_name, sid)
	if (
		action == "cancel"
		and status == "applied"
		and session
		and session.get("status") == "open"
		and session.get("payment_status") == "unpaid"
	):
		# Left the page unpaid: it is closed, so nothing arrives on it later.
		try:
			Client(orders.secret_key()).expire_session(sid)
		except OrboniError as e:
			orders.debug(f"Payment Request {pr_name}: session {sid} could not be closed: {e}")
		status, session = orders.sync(pr_name, sid)

	if status == "busy" or (status == "failed" and session is None):
		# Another request has it now: where the customer goes is read, the rest is its.
		try:
			session = Client(orders.secret_key()).get_session(sid)
		except OrboniError:
			session = None
	if status in ("unavailable", "none") or session is None:
		if frappe.db.get_value("Payment Request", pr_name, "status") == "Paid":
			return "paid", ""
		return "checking", ""
	return route(pr_name, session, action)


def route(pr_name: str, session: dict | None, action: str = "return") -> tuple[str, str]:
	pr_status = frappe.db.get_value("Payment Request", pr_name, ["status", "docstatus"], as_dict=True)
	if not pr_status:
		return "closed", ""
	if pr_status.status == "Paid":
		return "paid", ""
	if session is None:
		return ("expired", "") if pr_status.status in orders.WAITING and pr_status.docstatus == 1 else ("closed", "")

	status = str(session.get("status") or "")
	payment = str(session.get("payment_status") or "")
	if payment == "paid":
		return "received", ""
	if payment in ("processing", "held"):
		return "moving", ""
	if status == "open":
		if action == "return" or payment == "partially_paid":
			return "redirect", str(session.get("url") or "")
		return "expired", ""
	if status == "expired" and payment == "partially_paid":
		return "part_paid", ""
	if pr_status.status in orders.WAITING and pr_status.docstatus == 1:
		return "expired", ""
	return "closed", ""


# Pages
# -----


def success_address(pr_name: str) -> str:
	"""Frappe's payment success page; on to the invoice or order in the portal for a customer who can see it."""
	query = {"doctype": "Payment Request", "docname": pr_name}
	base = orders.row_base(orders.record(pr_name))
	ref = frappe.db.get_value("Payment Request", pr_name, ["reference_doctype", "reference_name"], as_dict=True)
	portal = {"Sales Invoice": "/invoices/", "Sales Order": "/orders/"}
	if ref and frappe.session.user != "Guest" and ref.reference_doctype in portal:
		try:
			doc = frappe.get_doc(ref.reference_doctype, ref.reference_name)
			if frappe.has_website_permission(doc):
				query["redirect_to"] = portal[ref.reference_doctype] + quote(ref.reference_name)
		except frappe.PermissionError:
			pass
		frappe.clear_messages()
	return base + "/payment-success?" + urlencode(query)


def respond(kind: str, url: str, pr_name: str = "", token: str = "", session_id: str = "") -> None:
	"""The answer to the customer's browser: a redirect, or a short page in plain words."""
	if kind == "redirect" and url:
		frappe.local.response["type"] = "redirect"
		frappe.local.response["location"] = url
		return
	if kind == "paid":
		frappe.local.response["type"] = "redirect"
		frappe.local.response["location"] = success_address(pr_name)
		return

	company = ""
	currency = ""
	if pr_name and frappe.db.exists("Payment Request", pr_name):
		company, currency = frappe.db.get_value("Payment Request", pr_name, ["company", "currency"])
	seller = escape_html(company or _("the seller"))
	base = orders.row_base(orders.record(pr_name) if pr_name else None)
	pay = pay_link(pr_name, token, base) if pr_name and token else "/"
	check = (
		base + BACK_METHOD + "?" + urlencode({"pr": pr_name, "token": token, "action": "return", "session": session_id})
		if pr_name and token
		else "/"
	)

	pages = {
		"invalid": (_("Link not valid"), _("This payment link is not valid."), "/", _("Home"), 404),
		"closed": (_("Nothing to pay"), _("This payment request is no longer waiting for a payment."), "/", _("Home"), None),
		"amount": (_("Nothing to pay"), _("This payment request has nothing to pay."), "/", _("Home"), None),
		"currency": (
			_("Crypto payment not available"),
			_("Crypto payment is not available for {0}.").format(escape_html(currency or "")),
			"/",
			_("Home"),
			None,
		),
		"minimum_usd": (_("Crypto payment not available"), _("Crypto payments start at $1.00."), "/", _("Home"), None),
		"minimum": (
			_("Crypto payment not available"),
			_("This amount is below the least that can be paid in crypto."),
			"/",
			_("Home"),
			None,
		),
		"maximum": (
			_("Crypto payment not available"),
			_("This amount is more than can be paid in crypto at once. Please contact {0}.").format(seller),
			"/",
			_("Home"),
			None,
		),
		"unavailable": (
			_("Not available right now"),
			_("Crypto payment is not available right now. Please try again in a minute."),
			pay,
			_("Try again"),
			503,
		),
		"busy": (
			_("One moment"),
			_("This payment is being opened or checked right now. Please try again in a moment."),
			pay,
			_("Try again"),
			None,
		),
		"moving": (
			_("Payment on its way"),
			_(
				"Your payment reached {0} and is waiting for confirmations from the network, or for {0} to review it. Please do not pay again: {0} sees your payment and records it once it is final."
			).format(seller),
			"/",
			_("Home"),
			None,
		),
		"received": (
			_("Payment received"),
			_("Your payment arrived. {0} records it shortly: you do not need to pay again.").format(seller),
			"/",
			_("Home"),
			None,
		),
		"part_paid": (
			_("Part paid"),
			_(
				"Part of your payment arrived before the payment page closed. Please contact {0} about this payment before paying again: what you sent is not lost."
			).format(seller),
			"/",
			_("Home"),
			None,
		),
		"expired": (
			_("Not paid"),
			_("The payment page closed before a payment arrived. You can open a new one."),
			pay,
			_("Pay again"),
			None,
		),
		"checking": (
			_("Checking your payment"),
			_("Your payment could not be checked just now. Please try again in a minute."),
			check,
			_("Check again"),
			None,
		),
	}
	title, text, action, label, code = pages.get(kind, pages["unavailable"])
	frappe.respond_as_web_page(
		title,
		"<p>" + text + "</p>",
		success=kind in ("received", "moving"),
		http_status_code=code,
		primary_action=action,
		primary_label=label,
	)
