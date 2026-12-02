app_name = "orboni_payments"
app_title = "Orboni Payments"
app_publisher = "Orboni"
app_description = "Crypto payments for ERPNext Payment Requests through Orboni: USDT, USDC, BTC, ETH and other coins, paid to your own wallets"
app_email = "support@orboni.com"
app_license = "MIT"

# The Payment Request is ERPNext's; the gateway registry and its controller lookup are frappe/payments'.
required_apps = ["frappe/erpnext", "frappe/payments"]

# Uninstallation
# --------------

before_uninstall = "orboni_payments.install.before_uninstall"

# Document Events
# ---------------

doc_events = {
	"Payment Request": {
		# Submitted with the Orboni gateway: its row and the token of its payment link, made here only.
		"validate": "orboni_payments.payments.prepare",
		# A payment on its way is not cancelled from under the customer; open pages are closed at Orboni.
		"before_cancel": "orboni_payments.payments.before_cancel",
		"on_cancel": "orboni_payments.payments.on_cancel",
		"on_trash": "orboni_payments.payments.on_trash",
	},
}

# Scheduled Tasks
# ---------------

# The read-backs that keep a Payment Request right when no webhook arrives.
scheduler_events = {
	"cron": {
		"*/5 * * * *": ["orboni_payments.payments.check_due"],
	},
}
