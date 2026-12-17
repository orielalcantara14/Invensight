
BEGIN;

-- =========================================================
-- 1. SAFETY CHECKS
-- Only allow the local InvenSight database on port 5432.
-- =========================================================

DO $$
DECLARE
    server_host TEXT;
    server_port INTEGER;
BEGIN
    SELECT host(inet_server_addr()), inet_server_port()
      INTO server_host, server_port;

    IF current_database() <> 'InvenSight'
       OR server_host IS NULL
       OR server_host NOT IN ('127.0.0.1', '::1')
       OR server_port <> 5432 THEN
        RAISE EXCEPTION
            'RESET ABORTED: expected local InvenSight on localhost:5432. Database=%, Host=%, Port=%',
            current_database(), server_host, server_port;
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM public.users
        WHERE user_id = 12
          AND username = 'Oriel'
    ) THEN
        RAISE EXCEPTION
            'RESET ABORTED: expected Oriel account (user_id 12) was not found';
    END IF;

    -- Ensure the shared Administrator role exists and has
    -- the expected permission modules.
    IF NOT EXISTS (
        SELECT 1
        FROM public.roles
        WHERE role_name = 'Administrator'
          AND user_id IS NULL
          AND CASE
                WHEN left(btrim(permissions_text::text), 1) = '{'
                THEN
                    (permissions_text::text::jsonb ? 'User Management')
                    AND
                    (permissions_text::text::jsonb ? 'Role Permissions')
                ELSE FALSE
              END
    ) THEN
        RAISE EXCEPTION
            'RESET ABORTED: shared Administrator permissions were not verified';
    END IF;

    -- All role definitions were unassigned during preflight.
    -- Abort if that condition has changed.
    IF EXISTS (
        SELECT 1
        FROM public.roles
        WHERE user_id IS NOT NULL
    ) THEN
        RAISE EXCEPTION
            'RESET ABORTED: a role is linked to a user; review role references first';
    END IF;

    -- Stop if the database schema has changed since preflight.
    IF to_regclass('public.stock_receipts') IS NOT NULL
       OR to_regclass('public.stock_receipt_items') IS NOT NULL THEN
        RAISE EXCEPTION
            'RESET ABORTED: stock-receiving tables exist; review them before resetting';
    END IF;

    -- Confirm the setup records expected to be preserved exist.
    IF (SELECT COUNT(*) FROM public.categories) <> 5
       OR (SELECT COUNT(*) FROM public.roles) <> 5
       OR (SELECT COUNT(*) FROM public.pos_terminals) <> 1
       OR (SELECT COUNT(*) FROM public.system_settings) <> 9 THEN
        RAISE EXCEPTION
            'RESET ABORTED: preserved setup counts differ from preflight';
    END IF;
END $$;


-- =========================================================
-- 2. DELETE RETURNS BEFORE THEIR RELATED RECORDS
-- =========================================================

DELETE FROM public.customer_return_items;
DELETE FROM public.customer_returns;

DELETE FROM public.product_return_items;
DELETE FROM public.product_returns;


-- =========================================================
-- 3. CLEAR SALES AND PAYMENT HISTORY
-- =========================================================

DELETE FROM public.payments;
DELETE FROM public.sold_items;
DELETE FROM public.sales_import_logs;
DELETE FROM public.sales;


-- =========================================================
-- 4. CLEAR INVENTORY AND STOCK HISTORY
-- =========================================================

DELETE FROM public.inventory_stock_events;
DELETE FROM public.lowstockalerts;
DELETE FROM public.inventory;
DELETE FROM public.product_price_history;


-- =========================================================
-- 5. CLEAR PURCHASE ORDERS
-- =========================================================

DELETE FROM public.purchase_order_items;
DELETE FROM public.purchase_orders;


-- =========================================================
-- 6. CLEAR PRODUCTS AND SUPPLIERS
-- =========================================================

DELETE FROM public.products;
DELETE FROM public.supplier;


-- =========================================================
-- 7. CLEAR MECHANIC RECORDS
-- =========================================================

DELETE FROM public.mechanic_payouts;
DELETE FROM public.mechanics;


-- =========================================================
-- 8. CLEAR ANALYTICS AND GENERATED DATA
-- =========================================================

DELETE FROM public.analytics_model_cache;
DELETE FROM public.analytics_model_runs;
DELETE FROM public.generated_reports;
DELETE FROM public.reports;


-- =========================================================
-- 9. CLEAR EXPENSES, LOGS, AND NOTIFICATIONS
-- =========================================================

DELETE FROM public.expenses;
DELETE FROM public.notifications;
DELETE FROM public.auditlog;


-- =========================================================
-- 10. REMOVE OTHER USERS' SETTINGS AND ACCOUNTS
-- Preserve Oriel's account and any Oriel-specific settings.
-- =========================================================

DELETE FROM public.user_settings
WHERE user_id IS DISTINCT FROM 12;

DELETE FROM public.users
WHERE user_id <> 12;


-- =========================================================
-- 11. PROMOTE ORIEL TO ADMINISTRATOR
-- Do not change password, MFA, permissions JSON, or sessions.
-- =========================================================

UPDATE public.users
SET role = 'Administrator',
    status = 'Active',
    is_active = TRUE
WHERE user_id = 12
  AND username = 'Oriel';


-- =========================================================
-- 12. VALIDATE BEFORE COMMIT
-- Any failure raises an exception and rolls back the transaction.
-- =========================================================

DO $$
BEGIN
    IF (SELECT COUNT(*) FROM public.users) <> 1
       OR NOT EXISTS (
           SELECT 1
           FROM public.users
           WHERE user_id = 12
             AND username = 'Oriel'
             AND role = 'Administrator'
             AND status = 'Active'
             AND is_active = TRUE
       ) THEN
        RAISE EXCEPTION
            'RESET ABORTED: Oriel account validation failed';
    END IF;

    IF EXISTS (SELECT 1 FROM public.customer_return_items)
       OR EXISTS (SELECT 1 FROM public.customer_returns)
       OR EXISTS (SELECT 1 FROM public.product_return_items)
       OR EXISTS (SELECT 1 FROM public.product_returns)
       OR EXISTS (SELECT 1 FROM public.payments)
       OR EXISTS (SELECT 1 FROM public.sold_items)
       OR EXISTS (SELECT 1 FROM public.sales_import_logs)
       OR EXISTS (SELECT 1 FROM public.sales)
       OR EXISTS (SELECT 1 FROM public.inventory_stock_events)
       OR EXISTS (SELECT 1 FROM public.inventory)
       OR EXISTS (SELECT 1 FROM public.lowstockalerts)
       OR EXISTS (SELECT 1 FROM public.product_price_history)
       OR EXISTS (SELECT 1 FROM public.purchase_order_items)
       OR EXISTS (SELECT 1 FROM public.purchase_orders)
       OR EXISTS (SELECT 1 FROM public.products)
       OR EXISTS (SELECT 1 FROM public.supplier)
       OR EXISTS (SELECT 1 FROM public.mechanic_payouts)
       OR EXISTS (SELECT 1 FROM public.mechanics)
       OR EXISTS (SELECT 1 FROM public.analytics_model_cache)
       OR EXISTS (SELECT 1 FROM public.analytics_model_runs)
       OR EXISTS (SELECT 1 FROM public.generated_reports)
       OR EXISTS (SELECT 1 FROM public.reports)
       OR EXISTS (SELECT 1 FROM public.expenses)
       OR EXISTS (SELECT 1 FROM public.notifications)
       OR EXISTS (SELECT 1 FROM public.auditlog)
       OR EXISTS (
           SELECT 1
           FROM public.user_settings
           WHERE user_id IS DISTINCT FROM 12
       ) THEN
        RAISE EXCEPTION
            'RESET ABORTED: one or more target tables are not empty';
    END IF;

    -- Ensure required setup data was retained.
    IF (SELECT COUNT(*) FROM public.categories) <> 5
       OR (SELECT COUNT(*) FROM public.roles) <> 5
       OR (SELECT COUNT(*) FROM public.pos_terminals) <> 1
       OR (SELECT COUNT(*) FROM public.system_settings) <> 9 THEN
        RAISE EXCEPTION
            'RESET ABORTED: preserved setup validation failed';
    END IF;
END $$;


-- =========================================================
-- 13. COMMIT ONLY AFTER ALL VALIDATIONS PASS
-- =========================================================

COMMIT;


-- =========================================================
-- 14. DISPLAY THE RESULT
-- =========================================================

SELECT 'users' AS table_name, COUNT(*) AS remaining_rows
FROM public.users
UNION ALL SELECT 'products', COUNT(*) FROM public.products
UNION ALL SELECT 'inventory', COUNT(*) FROM public.inventory
UNION ALL SELECT 'sales', COUNT(*) FROM public.sales
UNION ALL SELECT 'sold_items', COUNT(*) FROM public.sold_items
UNION ALL SELECT 'payments', COUNT(*) FROM public.payments
UNION ALL SELECT 'purchase_orders', COUNT(*) FROM public.purchase_orders
UNION ALL SELECT 'suppliers', COUNT(*) FROM public.supplier
UNION ALL SELECT 'mechanics', COUNT(*) FROM public.mechanics
UNION ALL SELECT 'categories', COUNT(*) FROM public.categories
UNION ALL SELECT 'roles', COUNT(*) FROM public.roles
UNION ALL SELECT 'pos_terminals', COUNT(*) FROM public.pos_terminals
UNION ALL SELECT 'system_settings', COUNT(*) FROM public.system_settings
ORDER BY table_name;

SELECT user_id, username, role, status, is_active
FROM public.users;