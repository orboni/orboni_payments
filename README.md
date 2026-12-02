# Orboni Payments for ERPNext

Crypto payments for ERPNext, paid straight to your own wallets: USDT, USDC, BTC, ETH, SOL, TRX and more, 17 coins on 16 networks. Orboni never holds your money and never has your keys.

`orboni_payments` adds Orboni as a payment gateway for ERPNext's **Payment Request**. Your customer opens the payment link (from the Payment Request's email, or the portal's **Pay** button on an invoice or order) and pays on Orboni's payment page. ERPNext then records the payment by itself: the Payment Request becomes Paid and a Payment Entry is submitted, as with any other gateway.

## Requirements

Frappe 16, ERPNext 16 and the [payments](https://github.com/frappe/payments) app (version 16).

## Install

From the Frappe Marketplace, on a Pilot bench: add **Orboni Payments** from the Admin UI's Marketplace, or

```bash
pilot get-app orboni_payments
pilot install-app your-site orboni_payments
```

ERPNext and the payments app come with it. On a bench without Pilot, with ERPNext and the payments app installed:

```bash
bench get-app https://github.com/orboni/orboni_payments
bench --site your-site install-app orboni_payments
```

## Set it up

1. In the [Orboni dashboard](https://orboni.com), add the wallets you want to be paid to, and copy a secret key (Developers → API keys): a test key (`sk_test_…`) first.
2. In ERPNext, open **Orboni Settings**, paste the key into **Secret key** and save. Saving adds the **Orboni** payment gateway.
3. In the Orboni dashboard, under Developers → Webhooks, add an endpoint at the **Webhook address** that Orboni Settings shows, with the `checkout.session.*` events. Paste its signing secret (`whsec_…`) into **Webhook signing secret** and save.
4. Add a **Payment Gateway Account**: gateway **Orboni**, the company, and the account the crypto payments are booked to (a Bank account, for example "Crypto"). Tick **Is Default** if the portal's Pay button should use it.
5. Make a Payment Request for an invoice with that gateway account, open its payment link and press *Simulate payment* on the payment page. The Payment Request turns Paid. Then swap in a live key (`sk_live_…`).

## How payments move

| On Orboni | In ERPNext |
|---|---|
| Paid in full | The Payment Request is Paid, with a submitted Payment Entry (for an order paid from the portal, its invoice too; an order invoiced already is paid on its invoices) |
| On its way, part paid, held for your review | A comment on the Payment Request; it keeps waiting |
| Page expired unpaid | A comment; the customer can open a new page from the same link |
| Page closed part paid | A comment on the Payment Request and its invoice: settle it with the customer |
| Money left the chain after it was paid | The Payment Entry this payment made is cancelled and the Payment Request waits again, with a comment |
| Paid in full again | A new Payment Entry; Paid again |
| Paid, but nothing left to book it to (an order invoiced and paid another way) | Nothing recorded; one comment and an Error Log entry for your accountant |

A check every five minutes reads pages back from Orboni, so payments are recorded even when a webhook does not arrive: ten minutes after a page opens, from two minutes to 25 hours after it runs out (Orboni still completes a payment that arrives up to a day late), every few hours for up to 14 days while a payment is on its way or held for your review, and for two days after it is paid.

A Payment Request is not cancelled while its payment is on its way or being recorded. Cancelling one closes its pages at Orboni that can still be paid (open, or run out less than a day ago), so money that still arrives on them is held for your review in the Orboni dashboard and never recorded by itself.

The full guide: https://orboni.com/docs/erpnext

## Pricing

The app is free. Orboni charges 0.5% of each completed live payment: no monthly fee, no setup fee; test payments are never billed.

## Support

support@orboni.com

## License

MIT (`license.txt`).
