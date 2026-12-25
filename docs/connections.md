# Connect QuickBooks and email

## QuickBooks

Start with a sandbox company, which is a free practice copy from Intuit.

1. Make an app at [developer.intuit.com](https://developer.intuit.com) with the accounting scope. Add `https://your-address/office/quickbooks/return` as a redirect address.
2. Put the development keys in `.env`, and set `WF_QBO_ENV=sandbox`.
3. In QuickBooks, give every product a SKU that matches its code in the portal, such as `MAPLE-SMALL`. The portal matches by code and never guesses by name.
4. In the portal, open Settings, Connected tools, Connect QuickBooks. Check the company name it shows, then confirm it.
5. Run the check:

   ```sh
   python -m app.manage check-books
   ```

   It makes an invoice for $12.34, asks for it twice, reads it back, looks for a payment link and voids it.

6. Pay one sandbox invoice from its link, and make sure the portal marks it paid and sends one receipt.

**Look hard at the payment link.** The portal asks for it with `include=invoiceLink`, which needs QuickBooks Payments turned on. If QuickBooks gives no link, the invoice waits under Needs you instead of going out without a Pay button.

**Turn off QuickBooks' own emails** for invoices and payment receipts, or stores may get two of each.

For live use, repeat these steps with production keys and `WF_QBO_ENV=production`. Add `https://your-address/hooks/quickbooks` as a webhook for invoices and payments, and put its verifier token in `WF_QBO_VERIFIER_TOKEN`. Payments then show up in seconds. Without the webhook, the portal checks every ten minutes.

Invoices go out with no sales tax, on the understanding that every store buys for resale. Ask an accountant to confirm that before going live.

## Email through Microsoft 365

1. In Microsoft Entra, register an app with the `Mail.Send` application permission.
2. Limit it to the one mailbox the portal sends from, using application access in Exchange Online. Without a limit, the app could send as anyone in the company.
3. Fill in the three `WF_GRAPH_` settings and set `WF_MAIL_MODE=graph`.
4. Set the sender under Settings, House rules.

If Microsoft doesn't answer while an email is being sent, the portal won't send it again by itself, because it may have gone out. It asks a person to check Sent mail first.

## AI assistant

It's off until the owner turns it on under Settings, Connected tools. Then add a custom connector in Claude with the address shown there. The owner approves the connection in the portal. Turning it off signs every assistant out at once.
