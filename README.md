# Wholesale portal

Stores order granola from their phones. The office approves, bakes, delivers and gets paid, and QuickBooks keeps the books.

This repository is public, so it holds no real stores, prices or keys. Everything in `demo/` is made up. The code is shared to be read. It has no open source license, so please ask before reusing it.

## What it does

- **Stores** sign in with an emailed link, order by the case, repeat an old order in one tap, follow it, and pay online.
- **The office** gets one list of what needs a person. Orders from trusted stores under a set limit approve themselves.
- **Billing** makes one QuickBooks invoice for each approved order, emails it with a Pay button, and sends the receipt once QuickBooks has the payment.
- **The kitchen and driver** get a bake list in pounds, cases to pack, packing slips and a map route.
- **Prices** come from lists, and any store can have its own.
- **Seasonal flavors** show up only while a batch is posted, and stop when it's sold out.
- **An AI assistant** can look things up and write drafts. It's off by default, and it can't send, approve or delete.

## Try it

You need Python 3.12 or newer.

```sh
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
export WF_DEMO=1 WF_SECRET=$(python -m app.manage new-secret)
python -m app.manage demo
uvicorn --factory app.main:create
```

Open <http://localhost:8000/practice> and pick who to be. No email is sent and no money moves.

## Check your changes

```sh
scripts/check
```

It checks style and types, runs the tests, and looks for anything private in the files and in every past commit.

## Go further

- [Set up a real server](docs/server.md)
- [Connect QuickBooks and email](docs/connections.md)
- [How it's built, and why](docs/design.md)

## Not built yet

- Live connections have only been tested against stand-ins. Run the sandbox check in [the QuickBooks steps](docs/connections.md) before going live.
- There's no link to a Shopify store, no text messages, and no ordering ahead for a batch that isn't posted.
