-- People who run the portal
CREATE TABLE users (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, email TEXT NOT NULL UNIQUE COLLATE NOCASE,
  role TEXT NOT NULL CHECK (role IN ('owner','staff','operator')),
  active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL);
CREATE TABLE passkeys (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
  credential_id BLOB NOT NULL UNIQUE, public_key BLOB NOT NULL,
  sign_count INTEGER NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE enroll_links (
  token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
  expires_at TEXT NOT NULL, used_at TEXT);
CREATE TABLE challenges (
  id TEXT PRIMARY KEY, challenge BLOB NOT NULL, user_id INTEGER, expires_at TEXT NOT NULL);

-- Products and prices
CREATE TABLE flavors (
  id INTEGER PRIMARY KEY, code TEXT NOT NULL UNIQUE, name TEXT NOT NULL UNIQUE,
  seasonal INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1,
  sort INTEGER NOT NULL DEFAULT 0, photo TEXT NOT NULL DEFAULT '');
CREATE TABLE sizes (
  id INTEGER PRIMARY KEY, code TEXT NOT NULL UNIQUE, name TEXT NOT NULL UNIQUE,
  units_per_case INTEGER NOT NULL CHECK (units_per_case > 0),
  ounces_per_case INTEGER NOT NULL CHECK (ounces_per_case > 0),
  sort INTEGER NOT NULL DEFAULT 0);
CREATE TABLE products (
  id INTEGER PRIMARY KEY, code TEXT NOT NULL UNIQUE,
  flavor_id INTEGER NOT NULL REFERENCES flavors(id), size_id INTEGER NOT NULL REFERENCES sizes(id),
  active INTEGER NOT NULL DEFAULT 1, qbo_item_id TEXT, UNIQUE (flavor_id, size_id));
CREATE TABLE price_lists (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, is_default INTEGER NOT NULL DEFAULT 0);
CREATE UNIQUE INDEX one_default_list ON price_lists(is_default) WHERE is_default = 1;
CREATE TABLE list_prices (
  price_list_id INTEGER NOT NULL REFERENCES price_lists(id),
  size_id INTEGER NOT NULL REFERENCES sizes(id),
  cents INTEGER NOT NULL CHECK (cents > 0), PRIMARY KEY (price_list_id, size_id));
CREATE TABLE batches (
  id INTEGER PRIMARY KEY, flavor_id INTEGER NOT NULL REFERENCES flavors(id),
  label TEXT NOT NULL, ready_on TEXT NOT NULL, order_by TEXT,
  ounces_limit INTEGER CHECK (ounces_limit > 0), note TEXT NOT NULL DEFAULT '',
  closed_at TEXT, created_at TEXT NOT NULL);

-- Wholesale customers
CREATE TABLE companies (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE,
  price_list_id INTEGER NOT NULL REFERENCES price_lists(id),
  terms_days INTEGER NOT NULL DEFAULT 0 CHECK (terms_days BETWEEN 0 AND 120),
  trusted INTEGER NOT NULL DEFAULT 0, limit_cents INTEGER NOT NULL DEFAULT 0,
  billing_address TEXT NOT NULL DEFAULT '', cert_number TEXT NOT NULL DEFAULT '', cert_year INTEGER,
  note TEXT NOT NULL DEFAULT '', active INTEGER NOT NULL DEFAULT 1,
  qbo_customer_id TEXT UNIQUE, created_at TEXT NOT NULL);
-- cents NULL means this size is hidden from this company
CREATE TABLE company_prices (
  company_id INTEGER NOT NULL REFERENCES companies(id),
  size_id INTEGER NOT NULL REFERENCES sizes(id),
  cents INTEGER CHECK (cents > 0), PRIMARY KEY (company_id, size_id));
CREATE TABLE locations (
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id),
  name TEXT NOT NULL, address TEXT NOT NULL, delivery_note TEXT NOT NULL DEFAULT '',
  method TEXT NOT NULL DEFAULT 'hand' CHECK (method IN ('hand','ship')),
  active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE contacts (
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id),
  name TEXT NOT NULL, email TEXT NOT NULL UNIQUE COLLATE NOCASE,
  can_sign_in INTEGER NOT NULL DEFAULT 1, gets_invoices INTEGER NOT NULL DEFAULT 1,
  active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE login_links (
  token_hash TEXT PRIMARY KEY, contact_id INTEGER NOT NULL REFERENCES contacts(id),
  next_path TEXT NOT NULL DEFAULT '', expires_at TEXT NOT NULL, used_at TEXT);
CREATE TABLE sessions (
  token_hash TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK (kind IN ('office','store')),
  user_id INTEGER REFERENCES users(id), contact_id INTEGER REFERENCES contacts(id),
  csrf TEXT NOT NULL, expires_at TEXT NOT NULL,
  CHECK ((kind = 'office' AND user_id IS NOT NULL AND contact_id IS NULL)
      OR (kind = 'store' AND contact_id IS NOT NULL AND user_id IS NULL)));

-- Orders
CREATE TABLE orders (
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id),
  location_id INTEGER NOT NULL REFERENCES locations(id),
  status TEXT NOT NULL CHECK (status IN ('draft','submitted','approved','declined','canceled')),
  source TEXT NOT NULL CHECK (source IN ('store','office','assistant')),
  deliver_on TEXT NOT NULL, po_number TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '',
  shipping_cents INTEGER NOT NULL DEFAULT 0 CHECK (shipping_cents >= 0),
  submit_key TEXT NOT NULL UNIQUE, placed_by TEXT NOT NULL, wait_reason TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL, approved_at TEXT, packed_at TEXT, delivered_at TEXT, closed_at TEXT);
CREATE INDEX orders_by_company ON orders(company_id, id);
CREATE INDEX orders_by_day ON orders(deliver_on, status);
CREATE TABLE order_lines (
  id INTEGER PRIMARY KEY, order_id INTEGER NOT NULL REFERENCES orders(id),
  product_id INTEGER NOT NULL REFERENCES products(id), cases INTEGER NOT NULL CHECK (cases > 0),
  case_cents INTEGER NOT NULL CHECK (case_cents > 0), batch_id INTEGER REFERENCES batches(id),
  UNIQUE (order_id, product_id));
CREATE TABLE approvals (
  id INTEGER PRIMARY KEY, order_id INTEGER NOT NULL UNIQUE REFERENCES orders(id),
  content_hash TEXT NOT NULL, approved_by TEXT NOT NULL, created_at TEXT NOT NULL);

-- Billing. One order can only ever have one invoice.
CREATE TABLE invoices (
  id INTEGER PRIMARY KEY, order_id INTEGER NOT NULL UNIQUE REFERENCES orders(id),
  company_id INTEGER NOT NULL REFERENCES companies(id),
  status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','open','paid','void')),
  issued_on TEXT NOT NULL, due_on TEXT NOT NULL,
  total_cents INTEGER NOT NULL CHECK (total_cents > 0), balance_cents INTEGER NOT NULL,
  number TEXT NOT NULL DEFAULT '', books_id TEXT UNIQUE, pay_link TEXT NOT NULL DEFAULT '',
  problem TEXT NOT NULL DEFAULT '', no_link_ok INTEGER NOT NULL DEFAULT 0,
  paid_at TEXT, created_at TEXT NOT NULL);
CREATE TABLE payments (
  id INTEGER PRIMARY KEY, invoice_id INTEGER NOT NULL REFERENCES invoices(id),
  cents INTEGER NOT NULL CHECK (cents > 0), method TEXT NOT NULL, reference TEXT NOT NULL DEFAULT '',
  paid_on TEXT NOT NULL, books_id TEXT, entry_key TEXT UNIQUE,
  recorded_by TEXT NOT NULL, balance_after INTEGER NOT NULL, removed_at TEXT, created_at TEXT NOT NULL,
  UNIQUE (invoice_id, books_id));

-- Every email is written here first. The key stops a second copy.
CREATE TABLE emails (
  id INTEGER PRIMARY KEY, key TEXT NOT NULL UNIQUE, kind TEXT NOT NULL,
  company_id INTEGER REFERENCES companies(id), invoice_id INTEGER REFERENCES invoices(id),
  payment_id INTEGER REFERENCES payments(id), recipients TEXT NOT NULL,
  subject TEXT NOT NULL, html TEXT NOT NULL, text TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('held','queued','sending','sent','failed','dropped')),
  written_by TEXT NOT NULL DEFAULT 'portal', error TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL, sent_at TEXT);
CREATE TABLE jobs (
  id INTEGER PRIMARY KEY, kind TEXT NOT NULL, ref INTEGER NOT NULL,
  state TEXT NOT NULL DEFAULT 'waiting' CHECK (state IN ('waiting','running','done','failed')),
  run_after TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '',
  UNIQUE (kind, ref));
CREATE INDEX jobs_due ON jobs(state, run_after);

CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE resources (
  id INTEGER PRIMARY KEY, title TEXT NOT NULL, filename TEXT NOT NULL, stored_as TEXT NOT NULL,
  mime TEXT NOT NULL, created_at TEXT NOT NULL, removed_at TEXT);
CREATE TABLE books_connection (
  id INTEGER PRIMARY KEY CHECK (id = 1), env TEXT NOT NULL, realm_id TEXT NOT NULL,
  company_name TEXT NOT NULL, confirmed INTEGER NOT NULL DEFAULT 0,
  access_token TEXT NOT NULL, refresh_token TEXT NOT NULL, access_expires_at TEXT NOT NULL,
  last_ok_at TEXT NOT NULL, error TEXT NOT NULL DEFAULT '');
CREATE TABLE notices (id TEXT PRIMARY KEY, received_at TEXT NOT NULL);
CREATE TABLE attempts (bucket TEXT NOT NULL, at TEXT NOT NULL);
CREATE INDEX attempts_by_bucket ON attempts(bucket, at);

-- AI assistant sign-ins
CREATE TABLE assistant_clients (id TEXT PRIMARY KEY, body TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE assistant_requests (
  token_hash TEXT PRIMARY KEY, client_id TEXT NOT NULL, body TEXT NOT NULL, expires_at TEXT NOT NULL);
CREATE TABLE assistant_tokens (
  token_hash TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK (kind IN ('code','access','refresh')),
  client_id TEXT NOT NULL, user_id INTEGER NOT NULL REFERENCES users(id),
  body TEXT NOT NULL, expires_at TEXT NOT NULL);

-- The audit log can be added to, never changed.
CREATE TABLE audit_log (
  id INTEGER PRIMARY KEY, at TEXT NOT NULL, actor_kind TEXT NOT NULL, actor TEXT NOT NULL,
  action TEXT NOT NULL, subject TEXT NOT NULL, subject_id INTEGER NOT NULL,
  company_id INTEGER, summary TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '{}');
CREATE INDEX audit_by_subject ON audit_log(subject, subject_id);
CREATE TRIGGER audit_no_update BEFORE UPDATE ON audit_log
  BEGIN SELECT RAISE(ABORT, 'The audit log cannot be changed'); END;
CREATE TRIGGER audit_no_delete BEFORE DELETE ON audit_log
  BEGIN SELECT RAISE(ABORT, 'The audit log cannot be changed'); END;
