"""The currencies Orboni takes a price in, and amounts in their smallest unit."""

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

# The currencies Orboni takes a price in, and the decimals of each one's smallest unit
# (ISO 4217): Orboni turns a price into dollars at the rate of the day, the ECB's or the market's.
CURRENCIES = {
	"USD": 2, "EUR": 2, "GBP": 2, "CHF": 2, "PLN": 2, "CZK": 2,
	"HUF": 2, "RON": 2, "DKK": 2, "SEK": 2, "NOK": 2, "ISK": 0,
	"TRY": 2, "JPY": 0, "KRW": 0, "CNY": 2, "HKD": 2, "SGD": 2,
	"INR": 2, "IDR": 2, "MYR": 2, "PHP": 2, "THB": 2, "ILS": 2,
	"AUD": 2, "NZD": 2, "CAD": 2, "MXN": 2, "BRL": 2, "ZAR": 2,
	"UAH": 2, "ARS": 2, "CLP": 0, "AED": 2, "SAR": 2, "TWD": 2,
	"VND": 0,
}  # fmt: skip

# Orboni's least payment is worth $1: checked here for dollars, by Orboni in any other currency.
MIN_CENTS = 100
# The most one payment may be worth: $100,000.
MAX_CENTS = 10_000_000


def supports(currency: str | None) -> bool:
	return (currency or "").upper() in CURRENCIES


def decimals(currency: str | None) -> int:
	return CURRENCIES.get((currency or "").upper(), 2)


def minor(amount, currency: str | None) -> int:
	"""A price in the currency's smallest unit, as Orboni takes it: 1250 for 12.50 EUR, 1500 for 1500 JPY."""
	try:
		value = Decimal(str(amount or 0))
	except InvalidOperation:
		return 0
	return int((value * (10 ** decimals(currency))).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def format_minor(amount: int, currency: str | None) -> str:
	""""12.50 EUR" for 1250 euro cents, "1500 JPY" for 1500 yen."""
	places = decimals(currency)
	value = Decimal(int(amount or 0)) / (10**places)
	return f"{value:.{places}f} {(currency or '').upper()}"


def format_decimal(amount, currency: str | None) -> str:
	"""One of a session's decimal amounts ("25.5", "1500") with its currency: "25.50 EUR", "1500 JPY"."""
	places = decimals(currency)
	try:
		value = Decimal(str(amount if amount not in (None, "") else 0))
	except InvalidOperation:
		value = Decimal(0)
	value = value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
	return f"{value:.{places}f} {(currency or '').upper()}"
