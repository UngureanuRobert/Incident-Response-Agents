#!/bin/sh
# Creates the shop schema, per-service roles and seed data. Runs once on an empty volume.
set -eu

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<SQL
CREATE EXTENSION IF NOT EXISTS pg_stat_statements;

CREATE ROLE shop_owner NOLOGIN;
CREATE ROLE auth_user LOGIN PASSWORD '${AUTH_DB_PASSWORD}';
CREATE ROLE catalog_user LOGIN PASSWORD '${CATALOG_DB_PASSWORD}';
CREATE ROLE checkout_user LOGIN PASSWORD '${CHECKOUT_DB_PASSWORD}';
CREATE ROLE payment_user LOGIN PASSWORD '${PAYMENT_DB_PASSWORD}';
CREATE ROLE inventory_job LOGIN PASSWORD '${INVENTORY_JOB_DB_PASSWORD}';
-- Read-only diagnostics for the Incident Response Agents Database agent and the exporter.
CREATE ROLE incident_agents_monitor LOGIN PASSWORD '${MONITOR_DB_PASSWORD}' IN ROLE pg_monitor;
-- Narrow write role used only by approved remediations (terminate session, rebuild index).
CREATE ROLE incident_agents_remediator LOGIN PASSWORD '${REMEDIATOR_DB_PASSWORD}' IN ROLE pg_signal_backend, shop_owner;

-- PostgreSQL 15+ no longer grants CREATE on public to everyone; the schema belongs to the app owner role.
ALTER SCHEMA public OWNER TO shop_owner;

SET ROLE shop_owner;
CREATE TABLE users (
  id serial PRIMARY KEY,
  username text UNIQUE NOT NULL,
  password_hash text NOT NULL,
  customer_id int UNIQUE NOT NULL
);
CREATE TABLE products (
  id int PRIMARY KEY,
  name text NOT NULL,
  category text NOT NULL,
  price_cents int NOT NULL,
  description text
);
CREATE TABLE inventory (
  product_id int PRIMARY KEY REFERENCES products(id),
  stock bigint NOT NULL,
  updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE orders (
  id bigserial PRIMARY KEY,
  customer_id int NOT NULL,
  total_cents int NOT NULL,
  currency text NOT NULL,
  status text NOT NULL,
  order_ref uuid,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE payments (
  id bigserial PRIMARY KEY,
  order_ref text NOT NULL,
  amount_cents int NOT NULL,
  currency text NOT NULL,
  status text NOT NULL,
  provider_ref text,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE schema_migrations (
  id int PRIMARY KEY,
  name text NOT NULL,
  applied_at timestamptz NOT NULL DEFAULT now(),
  applied_by text NOT NULL DEFAULT 'release-pipeline'
);

INSERT INTO products (id, name, category, price_cents, description)
SELECT i,
       (ARRAY['Trail','Urban','Classic','Pro','Eco','Nova','Peak','Swift'])[1 + i % 8] || ' ' ||
       (ARRAY['Backpack','Jacket','Sneaker','Watch','Bottle','Headphones','Lamp','Mug','Tent','Chair'])[1 + (i / 8) % 10] || ' ' || i,
       (ARRAY['outdoor','apparel','footwear','electronics','home'])[1 + i % 5],
       500 + (i * 7919) % 49500,
       'Seeded product ' || i
FROM generate_series(1, 1000) AS i;

INSERT INTO inventory (product_id, stock) SELECT id, 1000000000 FROM products;

INSERT INTO users (username, password_hash, customer_id)
SELECT 'user' || i, encode(sha256(convert_to('user' || i || ':pass' || i, 'UTF8')), 'hex'), 100000 + i
FROM generate_series(1, 5000) AS i;

INSERT INTO orders (customer_id, total_cents, currency, status, created_at)
SELECT 100001 + (i::bigint * 2654435761 % 5000)::int,
       1000 + (i::bigint * 7919) % 90000,
       CASE WHEN i % 10 < 7 THEN 'USD' WHEN i % 10 < 9 THEN 'EUR' ELSE 'GBP' END,
       'paid',
       now() - make_interval(secs => (i % 31536000))
FROM generate_series(1, 3000000) AS i;

CREATE INDEX idx_orders_customer ON orders (customer_id, created_at DESC);
CREATE INDEX idx_payments_order_ref ON payments (order_ref);

INSERT INTO schema_migrations (id, name, applied_at)
SELECT i, 'baseline_' || lpad(i::text, 4, '0'), now() - make_interval(days => 200 - i)
FROM generate_series(1, 41) AS i;
RESET ROLE;

GRANT CONNECT ON DATABASE ${POSTGRES_DB} TO auth_user, catalog_user, checkout_user, payment_user, inventory_job, incident_agents_monitor, incident_agents_remediator;
GRANT USAGE ON SCHEMA public TO auth_user, catalog_user, checkout_user, payment_user, inventory_job, incident_agents_monitor;
GRANT SELECT ON users TO auth_user;
GRANT SELECT ON products TO catalog_user, checkout_user;
GRANT SELECT, UPDATE ON inventory TO checkout_user, inventory_job;
GRANT SELECT, UPDATE ON orders TO inventory_job;
GRANT SELECT, INSERT, UPDATE ON orders TO checkout_user;
GRANT USAGE ON SEQUENCE orders_id_seq TO checkout_user;
GRANT SELECT, INSERT, UPDATE ON payments TO payment_user;
GRANT USAGE ON SEQUENCE payments_id_seq TO payment_user;
GRANT SELECT ON schema_migrations TO incident_agents_monitor;
ANALYZE;
SQL
