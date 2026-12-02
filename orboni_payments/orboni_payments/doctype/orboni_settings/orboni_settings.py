# Copyright (c) 2026, Orboni and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document

from orboni_payments import money
from orboni_payments.checkout import pay_link, webhook_address
from orboni_payments.client import SECRET_KEY, WEBHOOK_SECRET, Client, OrboniError
from orboni_payments.payments import GATEWAY, link_token, record, row_base, secret_key


class OrboniSettings(Document):
	"""Orboni's keys, and the controller ERPNext's Payment Request calls for the "Orboni" gateway."""

	supported_currencies = sorted(money.CURRENCIES)

	def onload(self):
		self.webhook_url = webhook_address()

	def validate(self):
		self.webhook_url = webhook_address()

		key = self._typed("secret_key")
		if key is not None:
			if not SECRET_KEY.match(key):
				frappe.throw(_("The secret key starts with sk_live_ or sk_test_. Copy it from the Orboni dashboard, Developers."))
			self._check_key(key)

		secret = self._typed("webhook_secret")
		if secret is not None and not WEBHOOK_SECRET.match(secret):
			frappe.throw(_("The webhook signing secret starts with whsec_. Orboni shows it once, when you add the webhook address."))

	def on_update(self):
		# The payments app's, imported here: the Marketplace's check resolves a new app's module-level
		# imports on a bench without the apps it depends on.
		from payments.utils import create_payment_gateway

		# The gateway in ERPNext's list; the merchant adds its Payment Gateway Account.
		create_payment_gateway(GATEWAY, settings="Orboni Settings")

	def _typed(self, field: str) -> str | None:
		"""A password field's value as just typed; None while it is kept as it was or left empty."""
		value = (self.get(field) or "").strip()
		if not value or self.is_dummy_password(value):
			return None
		self.set(field, value)
		return value

	@staticmethod
	def _check_key(key: str) -> None:
		try:
			Client(key).check_key()
		except OrboniError as e:
			if e.status in (401, 403) or e.type == "authentication_error":
				frappe.throw(_("Orboni refused this secret key. Copy it again from the Orboni dashboard, Developers."))
			frappe.msgprint(
				_("Orboni could not be reached to check the key: it is saved and used as it is."),
				indicator="orange",
				alert=True,
			)

	# What ERPNext's Payment Request calls
	# ------------------------------------

	def validate_transaction_currency(self, currency: str):
		if not money.supports(currency):
			frappe.throw(
				_("Orboni does not take payments in {0}. It takes {1}.").format(
					currency, ", ".join(self.supported_currencies)
				)
			)

	def validate_minimum_transaction_amount(self, currency: str, amount):
		# Orboni takes from $1 to $100,000 a payment; in another currency Orboni checks it at the day's rate.
		if (currency or "").upper() != "USD":
			return
		cents = money.minor(amount, "USD")
		if cents < money.MIN_CENTS:
			frappe.throw(_("Crypto payments start at $1.00, and this payment request asks {0} USD.").format(amount))
		if cents > money.MAX_CENTS:
			frappe.throw(_("Crypto payments go up to $100,000.00 each, and this payment request asks {0} USD.").format(amount))

	def get_payment_url(self, **kwargs) -> str:
		"""The Payment Request's payment link: an address on this site, which makes Orboni's page (or
		sends the customer to the open one) when the customer clicks it.

		ERPNext asks while it submits a Payment Request with the Orboni gateway (whose row and token
		are made then, in `payments.prepare`), and its portal Pay again in the same request. payments'
		`get_checkout_url` passes anyone's arguments here, a guest's too: for them, nothing."""
		if kwargs.get("reference_doctype") != "Payment Request" or not kwargs.get("reference_docname"):
			frappe.throw(
				_("Orboni takes payments of Payment Requests only. Make a Payment Request for {0} {1} and send its payment link.").format(
					kwargs.get("reference_doctype") or "", kwargs.get("reference_docname") or ""
				)
			)
		if not secret_key():
			frappe.throw(_("Add your Orboni secret key in Orboni Settings first."))
		name = str(kwargs["reference_docname"])
		token = link_token(name)
		if not token:
			frappe.throw(_("No payment link for this payment request."), frappe.PermissionError)
		return pay_link(name, token, row_base(record(name)))
