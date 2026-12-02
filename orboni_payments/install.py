"""Taking the app out of a site."""

import frappe

from orboni_payments.payments import GATEWAY


def before_uninstall():
	"""The "Orboni" gateway and its Payment Gateway Accounts go too, unless a Payment Request still
	names them: those are kept, so the Payment Requests stay as they were."""
	for account in frappe.get_all("Payment Gateway Account", filters={"payment_gateway": GATEWAY}, pluck="name"):
		_delete("Payment Gateway Account", account)
	_delete("Payment Gateway", GATEWAY)


def _delete(doctype: str, name: str) -> None:
	if not frappe.db.exists(doctype, name):
		return
	try:
		frappe.delete_doc(doctype, name, ignore_permissions=True)
	except frappe.LinkExistsError:
		frappe.clear_messages()
		if doctype == "Payment Gateway Account":
			# Kept for its Payment Requests, but no longer offered first.
			frappe.db.set_value(doctype, name, "is_default", 0)
