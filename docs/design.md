# How it's built, and why

Python, FastAPI, SQLite, and pages built on the server. The only JavaScript is `app/static/app.js`, and there's no build step.

| Folder | What's in it |
|---|---|
| `app/services` | The rules: prices, orders, invoices, payments, autopilot. Start here |
| `app/integrations` | QuickBooks and Microsoft 365, each with a stand-in for practice and tests |
| `app/web` | Routes. They read the form, call a service and show a page |
| `app/templates`, `app/static` | Pages, styles and icons |
| `app/migrations` | Database tables. Add a new numbered file, and never edit one that has run |

## Rules the code keeps

- **Money is whole cents.** Prices always come from the server. The total in the browser is only a guide.
- **An approval covers exactly what was on screen.** If the order changed in the meantime, it has to be looked at again.
- **One order, one invoice.** The database refuses a second one. Every request to QuickBooks carries an ID made from our own record, so a repeat gives back the first result.
- **QuickBooks decides what's paid.** The portal copies its answer. Coming back from the payment page, or getting a webhook, only makes the portal look sooner.
- **Every email has a unique key.** It's saved before it's sent, so it can't go out twice.
- **A store sees only its own company.** Services check this, not pages. Someone else's record looks the same as one that doesn't exist.
- **The audit log can't be edited.** The database blocks it.
- **Only the owner approves, sends and records money.** Autopilot can approve for trusted stores under a limit the owner sets.
- **Mistakes after approval** are fixed by canceling, which voids the invoice, and entering the order again.

## Choices worth knowing

- **SQLite** fits one small business on one server, and a backup is one file. Run a single process.
- **Passkeys for the office, emailed links for stores.** Nobody has a password. Opening an emailed link shows a button first, because mail scanners open links and would use it up.
- **Strict page policy.** No inline scripts or styles, so charts are plain SVG.
- **House rules are settings**, not code. The defaults here are placeholders. A business's own rules load from its private folder.
