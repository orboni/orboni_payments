"""An Orboni checkout session, read back, onto its Payment Request.

The one place a Payment Request changes for a payment: the webhook, the customer's return, the page's
back link and the scheduled check all come here with the session as Orboni shows it now, so the
Payment Request follows the payment whatever arrives first, twice or out of order.

- complete + paid → ERPNext's own `on_payment_authorized("Completed")`, which submits a Payment
  Entry and marks the Payment Request Paid (and, for an order paid from the portal, makes its invoice);
  for an order invoiced already, a Payment Entry against its invoices that names the Payment Request;
- on its way (processing), short of the amount (partially_paid), held for the merchant's review
  (held), expired unpaid or expired part paid → a comment, the Payment Request still waiting;
- money that paid it left the chain → the Payment Entry this payment made is cancelled, so the
  Payment Request waits again and the invoice is outstanding again. The webhook says it
  (`payment_reversed`), and so does the session (`review_reason`), in case that was lost. Paid in full
  again → a new Payment Entry. Nothing else takes a paid Payment Request back;
- cancelled → its pages that can still be paid are closed at Orboni.

Each Payment Request submitted with the Orboni gateway has one row of "Orboni Payment", read-only to
users: its token, its pages, the last state applied to each, the step its payment reached and the
webhook events taken. The step ("paying cs_…", "paid cs_…", "reversing cs_…", "reversed cs_…",
"manual cs_…") is committed before ERPNext's step runs, so a step that fails (rolled back whole) is
finished by a later call, never done twice.
"""

import hashlib
import json
import logging
import time
import traceback
from contextlib import contextmanager

import frappe
from frappe import _
from frappe.utils import cint, escape_html, flt, get_url, nowdate
from frappe.utils.password import get_decrypted_password

from orboni_payments import money
from orboni_payments.client import SECRET_KEY, WEBHOOK_SECRET, Client, OrboniError

DOCTYPE = "Orboni Payment"
SETTINGS = "Orboni Settings"
GATEWAY = "Orboni"

REVERSED_EVENT = "checkout.session.payment_reversed"
EXTRA_EVENT = "checkout.session.extra_received"

# The webhook events kept as taken, so a retry or a replay adds nothing twice.
EVENTS_KEPT = 30

# An inward Payment Request waiting for its money. ERPNext sets it back to this when the Payment
# Entry that paid it is cancelled.
WAITING = ("Requested",)

PAYING = "paying"
PAID = "paid"
REVERSING = "reversing"
REVERSED = "reversed"
# The money arrived, but ERPNext cannot record it by itself: the accountant was told.
MANUAL = "manual"
STEPS = (PAYING, PAID, REVERSING, REVERSED, MANUAL)

# Minutes after a page is made, then after it expires, that it is read back. Orboni completes a
# payment that arrives up to a day after its page expired (`late_watch_hours`, 24).
CHECK_AFTER_CREATED = (10,)
CHECK_AFTER_EXPIRY = (2, 30, 65, 180, 480, 1440, 1500)
# Hours after a page expired that Orboni may still take a payment on it.
LATE_HOURS = 25
# Minutes after it is paid or taken back: its money may leave the chain, or come back.
CHECK_AFTER_PAID = (60, 360, 720, 1440, 2160, 2880)
# Minutes, at least, to the next read-back when one could not be done, and the days after the
# page's end they go on for.
CHECK_AGAIN = 15
CHECK_AGAIN_DAYS = 3
# A payment on its way or held for review is read back, further apart the longer ago its page ended
# (at most this many minutes), for as long as Orboni watches a transfer on its way (`pending_watch_days`).
WATCH_LONGEST = 720
WATCH_DAYS = 14
# The newest pages a check reads: a customer may have paid an older one.
PAGES_READ = 10
# Payment Requests a scheduled run reads, at most, and the seconds it starts new ones for: the job
# runs on the default queue, which stops it after 300.
CHECKS_PER_RUN = 100
CHECK_SECONDS = 180

# Orboni's network keys as people write them; a network added later reads as its key.
CHAIN_NAMES = {
	"tron": "TRON", "ethereum": "Ethereum", "bsc": "BNB Chain", "solana": "Solana", "ton": "TON",
	"polygon": "Polygon", "base": "Base", "arbitrum": "Arbitrum", "optimism": "Optimism",
	"avalanche": "Avalanche", "bitcoin": "Bitcoin", "litecoin": "Litecoin", "dogecoin": "Dogecoin",
	"bitcoincash": "Bitcoin Cash", "xrp": "XRP Ledger", "stellar": "Stellar",
}  # fmt: skip

FIELDS = (
	"name", "token", "instance_key", "session_id", "sessions", "amount", "currency", "attempt",
	"expires_at", "states", "step", "payment_entry", "events", "checks", "next_check", "said",
	"site_key", "base_url",
)  # fmt: skip


class Busy(Exception):
	"""Another request has the Payment Request now."""


class ReversalBlocked(Exception):
	"""ERPNext refused to cancel the Payment Entry a reversed payment made."""

	def __init__(self, entry: str, reason: str):
		super().__init__(f"Payment Entry {entry} could not be cancelled: {reason}")
		self.entry = entry
		self.reason = reason


class CannotRecord(Exception):
	"""ERPNext has nothing this payment can be booked against: the accountant records it."""


# Settings
# --------


def _password(field: str) -> str:
	try:
		value = get_decrypted_password(SETTINGS, SETTINGS, field, raise_exception=False)
	except Exception:
		value = None
	return (value or "").strip()


def secret_key() -> str:
	"""The saved secret key, or "" while it is missing or not one."""
	key = _password("secret_key")
	return key if SECRET_KEY.match(key) else ""


def webhook_secret() -> str:
	secret = _password("webhook_secret")
	return secret if WEBHOOK_SECRET.match(secret) else ""


def site_key() -> str:
	"""This site among others on the same Orboni project: in the idempotency key and the session's
	metadata, so two sites' payment request of the same name never meet. Kept on each row when it is
	made, so a site renamed later still knows its pages."""
	return hashlib.sha256(str(frappe.local.site).encode()).hexdigest()[:12]


def row_site(row) -> str:
	return str((row.site_key if row else "") or "") or site_key()


def row_base(row) -> str:
	"""The site's address the customer comes back to: the one it had when the Payment Request was
	submitted, never the Host of whichever request makes a page."""
	return (str((row.base_url if row else "") or "") or get_url()).rstrip("/")


def debug(message: str) -> None:
	"""A line of the debug log (logs/orboni_payments.log), when Orboni Settings asks for it. Keys never."""
	if cint(frappe.db.get_single_value(SETTINGS, "debug_log")):
		logger = frappe.logger("orboni_payments", allow_site=True, max_size=1_000_000, file_count=3)
		# Frappe's loggers write errors only, unless the bench says otherwise: this one, when asked, all.
		logger.setLevel(logging.INFO)
		logger.info(message)


def log_error(title: str, message: str | None = None, pr_name: str | None = None) -> None:
	"""Into the Error Log, where an administrator looks. Keys never."""
	frappe.log_error(
		title=("Orboni: " + title)[:140],
		message=message or title,
		reference_doctype="Payment Request" if pr_name else None,
		reference_name=pr_name,
	)
	debug(title)


# The app's row for a Payment Request
# -----------------------------------


def _json(value, default):
	try:
		parsed = json.loads(value) if value else default
	except (TypeError, ValueError):
		return default
	return parsed if isinstance(parsed, type(default)) else default


def record(pr_name: str) -> frappe._dict | None:
	return frappe.db.get_value(DOCTYPE, pr_name, list(FIELDS), as_dict=True)


def save(pr_name: str, **values) -> None:
	for field, value in values.items():
		if isinstance(value, list | dict):
			values[field] = json.dumps(value)
	frappe.db.set_value(DOCTYPE, pr_name, values)


def _ours_now(doc) -> bool:
	return (
		doc.payment_gateway == GATEWAY
		and doc.payment_request_type == "Inward"
		and doc.payment_channel != "Phone"
	)


def prepare(doc, method=None) -> None:
	"""A Payment Request being submitted with the Orboni gateway gets its row and token, here, before
	ERPNext asks for its payment link; nothing else makes one. Frappe validates before `before_submit`,
	where ERPNext asks."""
	if getattr(doc, "_action", None) != "submit" or not _ours_now(doc):
		return
	submitted = frappe.flags.orboni_submitted or set()
	if doc.name in submitted and frappe.db.exists(DOCTYPE, doc.name):
		return
	# A row for a Payment Request only now submitted is no one's: a fresh token.
	frappe.db.delete(DOCTYPE, {"name": doc.name})
	row = frappe.get_doc(
		{
			"doctype": DOCTYPE,
			"payment_request": doc.name,
			"token": frappe.generate_hash(length=32),
			"instance_key": frappe.generate_hash(length=10),
			"site_key": site_key(),
			"base_url": get_url().rstrip("/"),
			"sessions": "[]",
			"states": "{}",
			"events": "[]",
			"checks": "[]",
			"said": "[]",
			"attempt": 0,
			"next_check": 0,
		}
	)
	# Written by the app for whoever submits the Payment Request (a customer paying from the portal
	# has no right to this doctype), and before ERPNext has written a Payment Request inserted as
	# submitted: hence the link left unchecked. It is the Payment Request in hand, never a name sent.
	row.insert(ignore_permissions=True, ignore_links=True)
	frappe.flags.orboni_submitted = submitted | {doc.name}


def link_token(pr_name: str) -> str:
	"""The token of the payment link ERPNext asks for: in the request that submits the Payment Request
	(and ERPNext's portal Pay asks again in that request), or for someone who may read the Payment
	Request, which shows the link anyway. Never for a guest naming a Payment Request."""
	token = frappe.db.get_value(DOCTYPE, pr_name, "token")
	if not token:
		return ""
	if pr_name in (frappe.flags.orboni_submitted or set()):
		return token
	if (
		frappe.session.user != "Guest"
		and frappe.db.get_value("Payment Request", pr_name, "payment_gateway") == GATEWAY
		and frappe.has_permission("Payment Request", "read", doc=pr_name)
	):
		return token
	return ""


def sessions(row) -> list[str]:
	return [s for s in _json(row.sessions if row else None, []) if isinstance(s, str)]


def states(row) -> dict[str, str]:
	return _json(row.states if row else None, {})


def state_of(session: dict) -> str:
	return f"{session.get('status') or ''}:{session.get('payment_status') or ''}"


def set_state(pr_name: str, session: dict) -> None:
	known = states(record(pr_name))
	known[str(session.get("id"))] = state_of(session)
	save(pr_name, states=known)


def step_of(row) -> tuple[str, str]:
	"""How far the payment got, and the page that paid it; two empty strings while none has."""
	parts = str((row.step if row else "") or "").split(" ", 1)
	if len(parts) != 2 or parts[0] not in STEPS:
		return "", ""
	return parts[0], parts[1]


def unfinished(row) -> bool:
	"""Paid or taken back, with a step ERPNext has not done yet."""
	return step_of(row)[0] in (PAYING, REVERSING)


def money_moving_state(state: str) -> bool:
	"""Money arrived, or is on its way, on a page: a payment that is recorded by itself once final.
	Part of the amount on a page that closed is not one: the merchant settles it."""
	status, _sep, payment = state.partition(":")
	return payment in ("processing", "held", "paid") or (payment == "partially_paid" and status != "expired")


def on_its_way_state(state: str) -> bool:
	"""Money on its way, held for review, or part of it on a page still open: not final either way."""
	status, _sep, payment = state.partition(":")
	return payment in ("processing", "held") or (payment == "partially_paid" and status == "open")


def part_paid_closed(row) -> bool:
	"""One of its pages closed with part of the amount paid: the customer settles it with the merchant."""
	return "expired:partially_paid" in states(row).values()


def waiting(pr) -> bool:
	"""Waiting for its money, as ERPNext has it."""
	return pr.docstatus == 1 and pr.status in WAITING and pr.payment_request_type == "Inward"


def _said(row) -> list[str]:
	return [s for s in _json(row.said if row else None, []) if isinstance(s, str)]


# Transactions and the lock
# -------------------------


def _commit() -> None:
	"""What was written so far is kept. Frappe commits a request only when it ends (a GET's never), and
	a payment is written in steps that must each stay, whichever fails after them."""
	try:
		frappe.db.commit()
	except Exception:
		frappe.db.rollback()
		raise


def _lock(pr_name: str) -> bool:
	"""The Payment Request's row in this app, locked until this transaction ends: False when there is
	no such row, Busy at once while another request holds it.

	A row lock (SELECT … FOR UPDATE NOWAIT) is one across every web and background worker, and every
	server on the database; the database lets it go when the transaction ends, or with a process that
	died, so no lock outlives its request. It is the transaction's first read, so what is read under it
	is what others committed before it."""
	try:
		return bool(frappe.db.get_value(DOCTYPE, pr_name, "name", for_update=True, wait=False))
	except (frappe.QueryTimeoutError, frappe.QueryDeadlockError) as e:
		frappe.db.rollback()
		raise Busy from e


def _checkpoint(pr_name: str) -> None:
	"""The step reached is committed before ERPNext's step runs; the lock is then taken again."""
	_commit()
	if not _lock(pr_name):
		raise RuntimeError("The payment's row is gone.")


@contextmanager
def as_administrator():
	"""As ERPNext books a gateway's payment (`run_as_administrator` in its Payment Request): the
	Payment Entry, its cancellation and the comments are the system's, whoever's request brought the
	payment (a guest's webhook or return, the scheduler, a customer's portal Pay)."""
	previous = frappe._dict(frappe.session)
	if previous.user == "Administrator":
		yield
		return
	form_dict = frappe.local.form_dict
	frappe.set_user("Administrator")
	try:
		yield
	finally:
		frappe.set_user(previous.user)
		frappe.local.session.update(previous)
		frappe.local.form_dict = form_dict


# Reading a session back
# ----------------------


def sync(pr_name: str, session_id: str, event: str = "", event_id: str = "") -> tuple[str, dict | None]:
	"""One of the Payment Request's sessions read back and applied, with the Payment Request to itself:
	the webhook, the customer's return and a check can land in the same second, and a session read
	before the lock could be older than what another request has applied.

	Returns `applied`, `duplicate` (an event already taken), `none` (no such row) or `gone` (Orboni has
	no such session for this key); or, to be tried again, `busy`, `unavailable` (Orboni did not answer)
	or `failed`. Then the session, when it was read.
	"""
	# A fresh transaction: what is read under the lock is what others committed before it.
	_commit()
	try:
		if not _lock(pr_name):
			return "none", None
	except Busy:
		return "busy", None

	session = None
	try:
		row = record(pr_name)
		if event_id and event_id in _json(row.events, []):
			frappe.db.rollback()
			return "duplicate", None

		try:
			session = Client(secret_key()).get_session(session_id)
		except OrboniError as e:
			frappe.db.rollback()
			if e.not_found:
				debug(f"Payment Request {pr_name}: Orboni has no session {session_id} for this key.")
				return "gone", None
			_retry_later(pr_name, session_id, f"could not read session {session_id}: {e}")
			return "unavailable", None

		with as_administrator():
			apply(pr_name, session, event)
		keep_watching(pr_name, session)

		row = record(pr_name)
		values = {}
		if event_id:
			values["events"] = [*_json(row.events, []), event_id][-EVENTS_KEPT:]
		said = _said(row)
		kept = [s for s in said if not s.startswith(f"failed:{session_id}:")]
		if kept != said:
			# Done now: a later failure is said again.
			values["said"] = kept
		if values:
			save(pr_name, **values)
		_commit()
		return "applied", session
	except Busy:
		frappe.db.rollback()
		return "busy", session
	except Exception as e:
		# Everything since the last step reached is undone, ERPNext's part included.
		frappe.db.rollback()
		frappe.clear_messages()
		_retry_later(pr_name, session_id, f"session {session_id}: {str(e)[:80]}", e, traceback.format_exc())
		return "failed", session


def _retry_later(pr_name: str, sid: str, what: str, error: Exception | None = None, trace: str = "") -> None:
	"""Another read-back soon, after one that could not be done. What went wrong goes to the Error Log
	once for each session and kind, not at every try; a reversal ERPNext refused is said to the
	accountant."""
	key = f"failed:{sid}:{type(error).__name__ if error else 'unreadable'}"
	try:
		try:
			locked = _lock(pr_name)
		except Busy:
			# The request that has it reads the payment itself.
			locked = False
		if not locked:
			log_error(f"Payment Request {pr_name}, {what} Tried again later.", trace or None, pr_name)
			_commit()
			return
		said = _said(record(pr_name))
		if isinstance(error, ReversalBlocked):
			_say_blocked(pr_name, error)
		elif key not in said:
			log_error(f"Payment Request {pr_name}, {what} Tried again later.", trace or None, pr_name)
			save(pr_name, said=[*_said(record(pr_name)), key])
		else:
			debug(f"Payment Request {pr_name}, {what} Tried again later.")
		check_again(pr_name)
		_commit()
	except Exception:
		frappe.db.rollback()
		log_error(f"Payment Request {pr_name}: the next read-back could not be scheduled.", traceback.format_exc(), pr_name)
		_commit()


def _say_blocked(pr_name: str, error: ReversalBlocked) -> None:
	"""Once for each Payment Entry: the accountant is told, and the checks go on trying for a while."""
	said = _said(record(pr_name))
	if "blocked:" + error.entry in said:
		return
	pr = frappe.get_doc("Payment Request", pr_name)
	comment(
		pr,
		_(
			"Orboni reports that money which paid this payment request left the chain, but its Payment Entry {0} could not be cancelled: {1} Cancel it by hand (unreconcile it, or reopen its accounting period first). The app tries again for three days, then leaves it to you."
		).format(error.entry, str(error.reason)),
		on_reference=True,
	)
	log_error(
		f"Payment Request {pr_name}: Payment Entry {error.entry} of a reversed payment could not be cancelled",
		error.reason,
		pr_name,
	)
	save(pr_name, said=[*said, "blocked:" + error.entry])


def belongs(pr_name: str, session: dict) -> bool:
	"""This Payment Request's session, made for it by this site. The webhook checks the same before
	reading anything back, and a session read back is checked again here."""
	sid = str(session.get("id") or "")
	metadata = session.get("metadata") if isinstance(session.get("metadata"), dict) else {}
	row = record(pr_name)
	return (
		sid != ""
		and sid in sessions(row)
		and str(session.get("client_reference_id") or "") == pr_name
		and str(metadata.get("erpnext_site") or "") == row_site(row)
	)


def apply(pr_name: str, session: dict, event: str = "") -> None:
	pr = frappe.get_doc("Payment Request", pr_name)
	sid = str(session.get("id") or "")
	if pr.payment_gateway != GATEWAY:
		log_error(f"Payment Request {pr_name} is not paid through Orboni; session {sid} left alone.", pr_name=pr_name)
		return
	if not belongs(pr_name, session):
		log_error(f"Payment Request {pr_name}: session {sid} is not this payment request's; left alone.", pr_name=pr_name)
		return

	payment = str(session.get("payment_status") or "")
	state = state_of(session)
	paid_here = state == "complete:paid"

	row = record(pr_name)
	step, paid_by = step_of(row)
	if paid_by:
		follow(pr, session, event, step, paid_by)
		return

	before = states(row).get(sid, "")
	if before == state:
		return

	if not waiting(pr):
		# Paid another way, cancelled: not changed by itself. Money that arrives anyway is said.
		if paid_here or payment in ("processing", "partially_paid", "held"):
			left_alone(pr, session)
	elif paid_here:
		if not complete(pr, session):
			return
	elif not (payment in ("processing", "held") and before.partition(":")[2] == payment):
		# Said once for a payment on its way or held, whether its page is open or ran out since.
		note_unpaid(pr, session)

	set_state(pr_name, session)


def complete(pr, session: dict) -> bool:
	"""Paid in full: the step committed, then ERPNext records the payment. False when the state is kept
	already."""
	sid = str(session["id"])
	currency = (pr.currency or "").upper()
	asked = cint(session.get("amount_total"))
	asked_in = str(session.get("currency") or "").upper()
	due = money.minor(pr.grand_total, currency)

	if asked_in != currency or asked < due:
		comment(
			pr,
			_(
				"Orboni recorded a payment of {0} on session {1}, but this payment request asks {2}. Check it before recording the payment by hand."
			).format(money.format_minor(asked, asked_in), sid, money.format_minor(due, currency)),
			on_reference=True,
		)
		log_error(
			f"Payment Request {pr.name}: session {sid} paid {asked} {asked_in}, the payment request asks {due} {currency}.",
			pr_name=pr.name,
		)
		return True

	comment(pr, paid_note(session), on_reference=True)
	reach(pr.name, PAYING, sid)
	grant(pr.name, session)
	return False


def pay_request(pr) -> None:
	"""ERPNext records the payment as its gateways have it record one; an order it has billed in full
	already (invoiced by hand before the customer paid, or by ERPNext with a first payment that then
	left the chain) takes no payment, so its invoices are paid."""
	if pr.reference_doctype == "Sales Order" and flt(frappe.db.get_value("Sales Order", pr.reference_name, "per_billed")) >= 100:
		pay_invoices(pr)
		return
	pr.run_method("on_payment_authorized", "Completed")


def open_invoices(pr) -> list:
	"""The order's submitted invoices with something outstanding, in the Payment Request's party
	account currency, oldest first."""
	names = frappe.get_all("Sales Invoice Item", filters={"sales_order": pr.reference_name, "docstatus": 1}, pluck="parent")
	if not names:
		return []
	invoices = frappe.get_all(
		"Sales Invoice",
		filters={"name": ["in", list(set(names))], "docstatus": 1, "is_return": 0, "outstanding_amount": [">", 0]},
		fields=["name", "outstanding_amount", "party_account_currency"],
		order_by="posting_date asc, name asc",
	)
	currency = pr.party_account_currency or pr.currency
	return [i for i in invoices if not i.party_account_currency or i.party_account_currency == currency]


def pay_invoices(pr) -> None:
	"""A Payment Entry against the order's invoices, with this Payment Request on each row, as ERPNext
	makes one from a Payment Request: ERPNext then marks it Paid. CannotRecord when the invoices have
	less outstanding than the payment."""
	from erpnext.accounts.doctype.accounting_dimension.accounting_dimension import get_accounting_dimensions
	from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

	# As ERPNext's own Payment Entry from a Payment Request.
	frappe.flags.ignore_account_permission = True
	precision = frappe.get_precision("Payment Entry Reference", "allocated_amount") or 2
	due = flt(pr.outstanding_amount, precision)
	invoices = open_invoices(pr)
	outstanding = flt(sum(flt(i.outstanding_amount) for i in invoices), precision)
	if due <= 0 or outstanding < due:
		raise CannotRecord(
			_("its order {0} is invoiced, and its invoices have {1} {2} outstanding against {3} {2} paid").format(
				pr.reference_name, outstanding, pr.party_account_currency or pr.currency, due
			)
		)

	order = frappe.db.get_value("Sales Order", pr.reference_name, ["conversion_rate", "company"], as_dict=True)
	company_currency = frappe.get_cached_value("Company", order.company, "default_currency")
	bank_amount = None
	if (pr.party_account_currency or pr.currency) == company_currency and pr.currency != company_currency:
		# As ERPNext's own Payment Entry from a Payment Request: the bank amount at the order's rate.
		bank_amount = flt(due / flt(order.conversion_rate or 1), pr.precision("grand_total"))

	entry = get_payment_entry(
		"Sales Invoice",
		invoices[0].name,
		party_amount=due,
		bank_account=pr.payment_account,
		bank_amount=bank_amount,
		created_from_payment_request=True,
	)
	entry.set("references", [])
	left = due
	for invoice in invoices:
		if left <= 0:
			break
		allocated = min(flt(invoice.outstanding_amount, precision), left)
		entry.append(
			"references",
			{
				"reference_doctype": "Sales Invoice",
				"reference_name": invoice.name,
				"allocated_amount": allocated,
				"payment_request": pr.name,
			},
		)
		left = flt(left - allocated, precision)
	entry.set_missing_ref_details(force=True)
	entry.update(
		{
			"mode_of_payment": pr.mode_of_payment,
			"reference_no": pr.name,
			"reference_date": nowdate(),
			"remarks": f"Payment Entry against Sales Order {pr.reference_name}'s invoices via Payment Request {pr.name}",
			"cost_center": pr.get("cost_center") or entry.cost_center,
			"project": pr.get("project") or entry.project,
		}
	)
	for dimension in get_accounting_dimensions():
		entry.update({dimension: pr.get(dimension)})
	entry.insert(ignore_permissions=True)
	entry.submit()


def entries_of(pr_name: str) -> list[str]:
	"""The submitted Payment Entries that pay this Payment Request, newest first."""
	rows = frappe.get_all(
		"Payment Entry Reference",
		filters={"payment_request": pr_name, "docstatus": 1},
		fields=["parent"],
		order_by="creation desc",
	)
	return list(dict.fromkeys(r.parent for r in rows))


def _docstatus(entry: str) -> int:
	return cint(frappe.db.get_value("Payment Entry", entry, "docstatus")) if entry else -1


def grant(pr_name: str, session: dict) -> None:
	"""What is left of a paid Payment Request: ERPNext's Payment Entry, read back.

	Raises when ERPNext did not record it."""
	sid = str(session["id"])
	pr = frappe.get_doc("Payment Request", pr_name)
	row = record(pr_name)
	entry = row.payment_entry if _docstatus(row.payment_entry) == 1 else ""

	if not entry:
		if waiting(pr):
			before = set(entries_of(pr_name))
			try:
				pay_request(pr)
			except CannotRecord as e:
				by_hand(pr, session, str(e))
				save(pr_name, payment_entry="")
				settle(pr_name, MANUAL, session)
				return
			pr.reload()
			made = [e for e in entries_of(pr_name) if e not in before]
			if pr.status != "Paid" or not made:
				raise RuntimeError(f"ERPNext did not record the payment: the payment request is {pr.status}.")
			entry = made[0]
		else:
			# Paid another way, or cancelled, since this page's payment began to be recorded: left so.
			left_alone(pr, session)

	save(pr_name, payment_entry=entry)
	settle(pr_name, PAID, session)
	debug(f"Payment Request {pr_name}: paid by session {sid}, Payment Entry {entry or '-'}.")


def by_hand(pr, session: dict, reason: str) -> None:
	"""The money arrived and nothing in ERPNext takes it: said once, to the accountant, and in the Error Log."""
	comment(
		pr,
		_(
			"Orboni received {0} for this payment request on session {1}, but ERPNext cannot record it by itself: {2}. Record the payment by hand (a Payment Entry against the invoices, or an advance), or send it back to the customer from your wallet."
		).format(received(session), str(session["id"]), reason),
		on_reference=True,
	)
	log_error(f"Payment Request {pr.name}: paid on session {session['id']}, left to record by hand: {reason}", pr_name=pr.name)


def take_back(pr_name: str, session: dict) -> None:
	"""What is left of taking a paid Payment Request back: the Payment Entry this payment made,
	cancelled, on which ERPNext sets the Payment Request waiting again.

	Raises when it is not done; ReversalBlocked when ERPNext refused it."""
	entry = record(pr_name).payment_entry
	if _docstatus(entry) == 1:
		try:
			frappe.get_doc("Payment Entry", entry).cancel()
		except Exception as e:
			raise ReversalBlocked(entry, str(e)) from e
		if _docstatus(entry) != 2:
			raise RuntimeError(f"Payment Entry {entry} was not cancelled.")

	settle(pr_name, REVERSED, session)
	debug(f"Payment Request {pr_name}: payment on session {session['id']} taken back, Payment Entry {entry or '-'}.")


def reach(pr_name: str, step: str, sid: str) -> None:
	"""The step and the page, read back; before ERPNext's step, committed, with a read-back of its
	own, so the step is finished even when nothing else comes."""
	value = f"{step} {sid}"
	save(pr_name, step=value)
	if frappe.db.get_value(DOCTYPE, pr_name, "step") != value:
		raise RuntimeError("The payment's step was not saved.")
	if step in (PAYING, REVERSING):
		_add_check(pr_name, int(time.time()) + CHECK_AGAIN * 60)
		_checkpoint(pr_name)


def settle(pr_name: str, step: str, session: dict) -> None:
	"""Paid, or taken back, all of it: read again for two days."""
	reach(pr_name, step, str(session["id"]))
	set_state(pr_name, session)
	now = int(time.time())
	set_checks(pr_name, [now + minutes * 60 for minutes in CHECK_AFTER_PAID])


def follow(pr, session: dict, event: str, step: str, paid_by: str) -> None:
	"""A Payment Request a page paid: the rest of a step that failed, its money gone or back, and
	money on another page."""
	pr_name = pr.name
	sid = str(session["id"])
	state = state_of(session)
	paid_here = state == "complete:paid"
	row = record(pr_name)
	new = states(row).get(sid) != state

	if paid_by == sid:
		left = not paid_here and (event == REVERSED_EVENT or session.get("review_reason") == "reversed")

		if paid_here and step not in (PAID, MANUAL):
			# The rest of a step that failed, or paid in full again after its money left the chain.
			if step != PAYING:
				if waiting(pr):
					comment(
						pr,
						_("Orboni shows session {0} paid in full again: the payment is recorded again.").format(sid),
						on_reference=True,
					)
				reach(pr_name, PAYING, sid)
			grant(pr_name, session)
		elif not paid_here and (step == REVERSING or (left and step in (PAYING, PAID, MANUAL))):
			if step != REVERSING:
				entry = row.payment_entry if _docstatus(row.payment_entry) == 1 else ""
				if entry:
					text = _(
						"Orboni reports that money which paid this payment request left the chain (a reorganisation or a double spend); {0} still counts as received. Its Payment Entry {1} is cancelled and the payment request waits for its payment again, until the Orboni dashboard shows it paid again."
					).format(received(session), entry)
				else:
					text = _(
						"Orboni reports that money which paid this payment request left the chain (a reorganisation or a double spend); {0} still counts as received. No Payment Entry of this payment records it, so nothing was cancelled: check the payment request."
					).format(received(session))
				comment(pr, text, on_reference=True)
				log_error(f"Payment Request {pr_name}: payment reversed on session {sid}.", pr_name=pr_name)
				reach(pr_name, REVERSING, sid)
			take_back(pr_name, session)

		if event == EXTRA_EVENT:
			comment(
				pr,
				_(
					"More money arrived after this payment request was paid: {0} received in all. Orboni records a payment once; send the difference back from your wallet if the customer asks."
				).format(received(session)),
				on_reference=True,
			)
		return

	if paid_here and new:
		if step == REVERSING:
			raise RuntimeError("Its first payment, which left the chain, is still being taken back.")
		if step == REVERSED and waiting(pr):
			# The money that paid it first is gone: this pays it now.
			if complete(pr, session):
				set_state(pr_name, session)
			return

		# Another of its pages paid too.
		comment(
			pr,
			_(
				"This payment request was already paid, and another of its payment pages ({0}) was paid as well: {1}. Send it back to the customer from your wallet."
			).format(sid, received(session)),
			on_reference=True,
		)
		set_state(pr_name, session)
		log_error(f"Payment Request {pr_name}: paid twice, again by session {sid}.", pr_name=pr_name)


def left_alone(pr, session: dict) -> None:
	"""Money arrived for a Payment Request that is not waiting for it."""
	sid = str(session.get("id"))
	if pr.docstatus == 1 and pr.status == "Paid":
		# Paid another way: a Payment Entry an accountant made.
		comment(
			pr,
			_(
				"A payment arrived on Orboni session {0} ({1} received) for this payment request, which was already paid another way before this payment was recorded. Check whether the customer also paid another way before sending anything back."
			).format(sid, received(session)),
			on_reference=True,
		)
		return

	comment(
		pr,
		_(
			"A payment arrived on Orboni session {0} ({1} received) for this payment request, which is {2}. It was left as it is: send the money back from your wallet, or record the payment by hand."
		).format(sid, received(session), _(pr.status or "Cancelled")),
		on_reference=True,
	)
	log_error(f"Payment Request {pr.name}: paid on session {sid} while {pr.status}.", pr_name=pr.name)


def note_unpaid(pr, session: dict) -> None:
	"""The comment for a session that has not paid the Payment Request."""
	status = str(session.get("status") or "")
	payment = str(session.get("payment_status") or "")

	if payment == "processing":
		comment(
			pr,
			_(
				"A payment is on the chain and waiting for confirmations. This payment request is marked paid by itself once it is final: at once with the webhook, otherwise at the next check (every few hours, for up to 14 days)."
			),
		)
	elif payment == "partially_paid" and status == "expired":
		comment(
			pr,
			_(
				"The payment page closed partly paid: {0} of {1} arrived in your wallet. Settle it with the customer (send it back, or ask for the rest and record the payment by hand); Orboni will not mark this payment request paid."
			).format(received(session), money.format_decimal(session.get("amount_due"), session.get("currency"))),
			on_reference=True,
		)
	elif payment == "partially_paid":
		comment(
			pr,
			_("Partly paid so far: {0} of {1}. The payment page asks the customer for the rest.").format(
				received(session), money.format_decimal(session.get("amount_due"), session.get("currency"))
			),
		)
	elif payment == "held":
		comment(
			pr,
			_(
				"The money is in your wallet but held for your review in the Orboni dashboard (reason: {0}). Accept it there and this payment request is marked paid: at once with the webhook, otherwise at the next check (every few hours, for up to 14 days)."
			).format(str(session.get("review_reason") or "-")),
			on_reference=True,
		)
	elif status == "expired" and payment == "unpaid" and record(pr.name).session_id == session.get("id"):
		comment(
			pr,
			_(
				"The Orboni payment page expired with nothing paid. The payment request still waits: the customer can pay it again from its payment link."
			),
		)


def paid_note(session: dict) -> str:
	""""Paid with 25.00 USDT on TRON (25.00 USD) through Orboni, session cs_live_…." """
	payment = session.get("payment") if isinstance(session.get("payment"), dict) else {}
	extra = ""
	if not session.get("livemode"):
		extra += " " + _("(test payment)")
	if session.get("paid_late"):
		extra += " " + _("It arrived after the payment page expired.")

	if payment.get("coin") and payment.get("amount"):
		chain = str(payment.get("chain") or "")
		return (
			_("Paid with {0} {1} on {2} ({3}) through Orboni, session {4}.").format(
				str(payment["amount"]),
				str(payment["coin"]),
				CHAIN_NAMES.get(chain, chain.capitalize()),
				received(session),
				str(session["id"]),
			)
			+ extra
		)
	return _("Paid {0} through Orboni, session {1}.").format(received(session), str(session["id"])) + extra


def received(session: dict) -> str:
	return money.format_decimal(session.get("amount_received"), session.get("currency"))


def comment(pr, text: str, on_reference: bool = False) -> None:
	"""A comment on the Payment Request, which the accountant reads in its timeline; with
	`on_reference`, on its invoice or order too. The system's, whoever's request brought it."""
	targets = [("Payment Request", pr.name, text)]
	if on_reference and pr.reference_doctype and pr.reference_name:
		targets.append((pr.reference_doctype, pr.reference_name, _("Payment Request {0}: {1}").format(pr.name, text)))
	with as_administrator():
		for doctype, name, content in targets:
			frappe.get_doc(
				{
					"doctype": "Comment",
					"comment_type": "Comment",
					"comment_email": "Administrator",
					"reference_doctype": doctype,
					"reference_name": name,
					"content": escape_html(content),
				}
			).insert(ignore_permissions=True)


# Read-backs
# ----------


def set_checks(pr_name: str, times: list[int]) -> None:
	times = sorted({int(t) for t in times})
	save(pr_name, checks=times, next_check=times[0] if times else 0)


def _upcoming(row, now: int) -> list[int]:
	return [int(t) for t in _json(row.checks, []) if int(t) > now]


def _add_check(pr_name: str, at: int) -> None:
	"""A read-back at `at`, unless one comes sooner."""
	now = int(time.time())
	upcoming = _upcoming(record(pr_name), now)
	if not upcoming or min(upcoming) > at:
		set_checks(pr_name, [*upcoming, at])


def schedule(pr_name: str, expires_at: int) -> None:
	"""Read-backs for a new page, beside those still due for its older ones: the Payment Request is
	right even when no webhook is set up and the customer never comes back, and a payment that arrives
	up to a day after the page expired is still found."""
	now = int(time.time())
	times = [now + minutes * 60 for minutes in CHECK_AFTER_CREATED]
	times += [int(expires_at) + minutes * 60 for minutes in CHECK_AFTER_EXPIRY]
	set_checks(pr_name, [*_upcoming(record(pr_name), now), *times])


def _back_off(since: int, longest: int) -> int:
	"""Seconds to the next read-back: a quarter of the time since the page ended, from 15 minutes."""
	return int(min(max(CHECK_AGAIN * 60, since / 4), longest))


def check_again(pr_name: str) -> None:
	"""Another read-back soon, after one that could not be done; further apart the longer ago the page
	ended, for three days, or for 14 while a payment is watched (_watched()): a read that fails on the
	fifth day must not end the watch, since keep_watching() schedules only after a read that worked.
	Then a step still unfinished is left to the accountant, said once."""
	row = record(pr_name)
	now = int(time.time())
	since = now - cint(row.expires_at)
	if since < CHECK_AGAIN_DAYS * 86400:
		_add_check(pr_name, now + _back_off(since, 86400))
	elif since < WATCH_DAYS * 86400 and _watched(pr_name, row):
		_add_check(pr_name, now + _back_off(since, WATCH_LONGEST * 60))
	elif unfinished(row):
		_say_gave_up(pr_name, row)


def _watched(pr_name: str, row) -> bool:
	"""A page of the Payment Request last read with money on its way, held for review or part paid
	while open, and the Payment Request still waiting: what keep_watching() reads back for 14 days."""
	if not any(on_its_way_state(state) for state in states(row).values()):
		return False
	return frappe.db.get_value("Payment Request", pr_name, "status") in WAITING


def _say_gave_up(pr_name: str, row) -> None:
	said = _said(row)
	if "gave_up:" + str(row.step) in said:
		return
	step, sid = step_of(row)
	pr = frappe.get_doc("Payment Request", pr_name)
	if step == PAYING:
		text = _(
			"Orboni shows session {0} paid, but ERPNext could not record the payment for three days (see the Error Log). The app no longer tries: record it by hand."
		).format(sid)
	else:
		text = _(
			"Orboni reports that money which paid this payment request on session {0} left the chain, but ERPNext could not cancel its Payment Entry for three days (see the Error Log). The app no longer tries: cancel it by hand."
		).format(sid)
	comment(pr, text, on_reference=True)
	log_error(f"Payment Request {pr_name}: stopped trying to finish step {row.step}.", pr_name=pr_name)
	save(pr_name, said=[*said, "gave_up:" + str(row.step)])


def keep_watching(pr_name: str, session: dict) -> None:
	"""A payment on its way, held for review, or part paid on a page still open, for a Payment Request
	still waiting: read back again, further apart the longer ago its page ended, for 14 days, so it is
	recorded once final even when no webhook comes."""
	if not on_its_way_state(state_of(session)) or not belongs(pr_name, session):
		return
	if frappe.db.get_value("Payment Request", pr_name, "status") not in WAITING:
		return
	now = int(time.time())
	since = now - cint(session.get("expires_at"))
	if since < WATCH_DAYS * 86400:
		_add_check(pr_name, now + _back_off(since, WATCH_LONGEST * 60))


def check_due() -> None:
	"""The scheduled run: every Payment Request with a read-back due, as many as fit in its time."""
	if not secret_key():
		return
	started = time.monotonic()
	now = int(time.time())
	due = frappe.get_all(
		DOCTYPE,
		filters=[[DOCTYPE, "next_check", ">", 0], [DOCTYPE, "next_check", "<=", now]],
		pluck="name",
		order_by="next_check asc",
		limit=CHECKS_PER_RUN,
	)
	for pr_name in due:
		if time.monotonic() - started > CHECK_SECONDS:
			# The rest stay due, for the next run.
			break
		check(pr_name, now)


def check(pr_name: str, now: int | None = None) -> None:
	"""A read-back: the Payment Request's newest pages, the oldest of them first. The checks that were
	due are taken off only once it is done, and one that could not finish comes back soon."""
	now = int(time.time()) if now is None else now
	try:
		_commit()
		if not _lock(pr_name):
			return
		row = record(pr_name)
		_commit()
	except Busy:
		# Still due: read at the next run.
		return

	results = [sync(pr_name, sid)[0] for sid in sessions(row)[-PAGES_READ:]]

	try:
		_commit()
		if not _lock(pr_name):
			return
		set_checks(pr_name, _upcoming(record(pr_name), now))
		if any(r in ("busy", "unavailable", "failed") for r in results):
			check_again(pr_name)
		_commit()
	except Busy:
		# Still due: read at the next run.
		return
	except Exception:
		frappe.db.rollback()
		log_error(f"Payment Request {pr_name}: its read-back could not finish.", traceback.format_exc(), pr_name)
		_commit()


# The Payment Request's own events
# --------------------------------


def _ours(doc) -> bool:
	return doc.payment_gateway == GATEWAY and bool(frappe.db.exists(DOCTYPE, doc.name))


def _read(doc, client: Client, sid: str) -> dict | None:
	"""A page as Orboni has it now, read once for the cancel's checks and its closing."""
	cache = doc.flags.orboni_read = doc.flags.orboni_read or {}
	if sid not in cache:
		cache[sid] = client.get_session(sid)
	return cache[sid]


def _may_change(state: str) -> bool:
	"""Not paid: an open page, or one that ran out and may still be paid late."""
	return not state.startswith("complete:")


def before_cancel(doc, method=None) -> None:
	"""A Payment Request is not cancelled while money for it is on its way, has arrived and is not
	recorded yet, or is being recorded: it would be paid and recorded nowhere. The portal's Pay cancels
	the customer's waiting one to make another; for that (anyone who may not cancel it), a payment held
	for review, a page closed part paid or a page that cannot be read refuses it too."""
	if not _ours(doc) or not secret_key():
		return
	row = record(doc.name)
	known = states(row)
	accountant = frappe.has_permission("Payment Request", "cancel", doc=doc)

	def on_its_way():
		if accountant:
			frappe.throw(
				_(
					"A crypto payment for this payment request is on its way through Orboni, or is being recorded, so it cannot be cancelled now. It is marked paid by itself once it is final."
				),
				title=_("Payment on its way"),
			)
		frappe.throw(
			_("A payment for this is already on its way. Please wait for it to be confirmed: you do not need to pay again."),
			title=_("Payment on its way"),
		)

	if unfinished(row):
		on_its_way()

	client = Client(secret_key())
	for sid in sessions(row)[-PAGES_READ:]:
		state = known.get(sid, "")
		if _may_change(state):
			try:
				state = state_of(_read(doc, client, sid))
			except OrboniError as e:
				if e.not_found or accountant:
					continue
				frappe.throw(
					_("Crypto payment is not available right now. Please try again in a minute."),
					title=_("Not now"),
				)
		status, _sep, payment = state.partition(":")
		not_recorded = state == "complete:paid" and known.get(sid) != state
		if payment == "processing" or (payment == "partially_paid" and status == "open") or not_recorded:
			on_its_way()
		if payment == "held" and not accountant:
			on_its_way()
		if state == "expired:partially_paid" and not accountant:
			frappe.throw(
				_(
					"Part of your payment arrived before the payment page closed. Please contact us about this payment before paying again: what you sent is not lost."
				),
				title=_("Part paid"),
			)


def on_cancel(doc, method=None) -> None:
	"""Cancelled (by an accountant, by the portal's Pay making a new one, with its invoice or order):
	its pages that can still be paid are closed at Orboni — the open ones, and those that ran out less
	than a day ago, on which Orboni would still complete a late payment. Money that still arrives on a
	closed page is held for the merchant's review, never completed."""
	if not _ours(doc) or not secret_key():
		return
	client = Client(secret_key())
	row = record(doc.name)
	known = states(row)
	now = int(time.time())
	for sid in sessions(row)[-PAGES_READ:]:
		if not _may_change(known.get(sid, "")):
			continue
		try:
			session = _read(doc, client, sid)
		except OrboniError as e:
			if not e.not_found:
				_not_closed(doc, sid, e)
			continue
		status = str(session.get("status") or "")
		late = (
			status == "expired"
			and not session.get("closed_at")
			and cint(session.get("expires_at")) > now - LATE_HOURS * 3600
		)
		if status != "open" and not late:
			continue
		try:
			closed = client.expire_session(sid)
		except OrboniError as e:
			if not e.not_found:
				_not_closed(doc, sid, e)
			continue
		if closed.get("status") == "expired":
			# Paid meanwhile, it stays paid: the webhook or a check says so on the payment request.
			comment(
				doc,
				_(
					"The payment request was cancelled: its Orboni payment page {0} is closed, so it can no longer be paid. A payment that still arrives on it is held for your review in the Orboni dashboard."
				).format(sid),
			)


def _not_closed(doc, sid: str, error: OrboniError) -> None:
	log_error(f"Payment Request {doc.name}: cancelled, but session {sid} could not be closed: {error}", pr_name=doc.name)
	comment(
		doc,
		_(
			"The payment request was cancelled, but its Orboni payment page {0} could not be closed. Close it in the Orboni dashboard, so it cannot be paid."
		).format(sid),
	)


def on_trash(doc, method=None) -> None:
	"""A Payment Request deleted takes its row with it, which would otherwise keep it from being deleted."""
	frappe.db.delete(DOCTYPE, {"name": doc.name})
