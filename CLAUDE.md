# Working on this repository

**It's public.** Never commit real store names, contacts, prices, business terms, keys, or links to private documents. That includes tests, comments and commit messages. Use the made-up stores in `demo/` and `.example` addresses. Before a push, put a `.private-terms` file here and run `scripts/check`.

- Read `docs/design.md` first. Its rules are the point of the code, so don't weaken one to make a test pass.
- Business rules live in `app/services`. Routes stay thin.
- Words on screen are short and plain, for people who bake granola. No jargon.
- Every page has to work on a phone, with big buttons and real labels.
- No inline `style` or `script` in templates. The page policy blocks them.
- Never point tests or a demo at a live QuickBooks company.
