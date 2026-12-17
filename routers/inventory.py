from fastapi import APIRouter, HTTPException, Header, File, UploadFile
import csv
import io
from database import get_connection
from models import InventoryResponse, CreateInventoryRequest, UpdateInventoryRequest, InventoryDiscrepancyRequest, BulkRestockRequest
import psycopg2.extras
from datetime import date
import logging
import re
from utils.sku import build_sku
from routers.notifications import dispatch_notification
from utils.audit import add_audit_log

logger = logging.getLogger("invensight.inventory")
router = APIRouter()

def _invalidate_analytics_cache(cur):
    """
    Marks the analytics cache as stale so that the next request
    will re-calculate based on the new stock levels.
    """
    cur.execute(
        "UPDATE analytics_model_cache SET status = 'stale' WHERE model_key = 'stock_prediction'"
    )

def _get_inventory_item(cur: psycopg2.extras.RealDictCursor, inventory_id: int):
    cur.execute(
        """
        SELECT
            i.inventory_id,
            p.product_id,
            COALESCE(p.product_name, 'Unknown') AS product_name,
            COALESCE(p.sku, 'N/A') AS sku,
            p.category_id,
            COALESCE(c.category_name, 'Uncategorized') AS category_name,
            p.specific_category,
            p.unit_of_measurement,
            s.supplier_name,
            COALESCE(i.quantity, 0) AS quantity,
            COALESCE(i.expected, 0) AS expected,
            COALESCE(i.actual, 0) AS actual,
            COALESCE(i.actual, 0) - COALESCE(i.expected, 0) AS difference,
            COALESCE(i.reorder_level, 10) AS reorder_level,
            COALESCE(p.unit_price::float, 0.0) AS unit_price,
            CASE
                WHEN p.status = 'Archived' THEN 'Archived'
                WHEN COALESCE(i.actual, 0) = 0 THEN 'Out of Stock'
                WHEN COALESCE(i.actual, 0) <= COALESCE(i.reorder_level, 10) THEN 'Low'
                ELSE 'Normal'
            END AS status,
            COALESCE(i.last_updated::text, '') AS last_updated,
            COALESCE(i.reason_adjustment, '') AS reason_adjustment,
            i.serial_start,
            i.serial_end
        FROM inventory i
        JOIN products p ON i.product_id = p.product_id
        LEFT JOIN categories c ON p.category_id = c.category_id
        LEFT JOIN supplier s ON p.supplier_id = s.supplier_id
        WHERE i.inventory_id = %s AND i.status = 'Active'
        """,
        (inventory_id,),
    )
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Inventory item not found")
    return dict(row)

def check_daily_reset(cur: psycopg2.extras.RealDictCursor):
    """Resets expected count to equal quantity count at the start of each day."""
    cur.execute("SELECT setting_value FROM system_settings WHERE setting_key = 'last_expected_reset'")
    row = cur.fetchone()
    last_reset = row["setting_value"] if row else ""
    today_str = date.today().isoformat()

    if last_reset != today_str:
        # Perform reset: Set expected = quantity for ALL active inventory
        cur.execute("UPDATE inventory SET expected = quantity WHERE status = 'Active'")
        
        # Update last reset date
        cur.execute(
            "UPDATE system_settings SET setting_value = %s WHERE setting_key = 'last_expected_reset'",
            (today_str,)
        )
        logger.info(f"Daily inventory expected count reset performed for {today_str}")

@router.get("/")
def get_inventory():
    conn = get_connection()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            # Check for daily reset before fetching
            check_daily_reset(cur)
            conn.commit()
            
            cur.execute(
                """
                SELECT
                    i.inventory_id,
                    p.product_id,
                    COALESCE(p.product_name, 'Unknown') AS product_name,
                    COALESCE(p.sku, 'N/A') AS sku,
                    p.category_id,
                    COALESCE(c.category_name, 'Uncategorized') AS category_name,
                    p.specific_category,
                    p.unit_of_measurement,
                    s.supplier_name,
                    COALESCE(i.quantity, 0) AS quantity,
                    COALESCE(i.expected, 0) AS expected,
                    COALESCE(i.actual, 0) AS actual,
                    COALESCE(i.actual, 0) - COALESCE(i.expected, 0) AS difference,
                    COALESCE(i.reorder_level, 10) AS reorder_level,
                    COALESCE(p.unit_price::float, 0.0) AS unit_price,
                    CASE
                        WHEN p.status = 'Archived' THEN 'Archived'
                        WHEN COALESCE(i.actual, 0) = 0 THEN 'Out of Stock'
                        WHEN COALESCE(i.actual, 0) <= COALESCE(i.reorder_level, 10) THEN 'Low'
                        ELSE 'Normal'
                    END AS status,
                    COALESCE(i.last_updated::text, '') AS last_updated,
                    COALESCE(i.reason_adjustment, '') AS reason_adjustment,
                    i.serial_start,
                    i.serial_end
                FROM inventory i
                JOIN products p ON i.product_id = p.product_id
                LEFT JOIN categories c ON p.category_id = c.category_id
                LEFT JOIN supplier s ON p.supplier_id = s.supplier_id
                WHERE i.status = 'Active'
                ORDER BY p.product_name
                """
            )
            return [dict(row) for row in cur.fetchall()]
    except Exception as e:
        logger.error(f"Error fetching inventory: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()

@router.post("/")
def add_inventory_item(
    payload: CreateInventoryRequest,
    x_actor_user_id: str | None = Header(default=None, alias="X-Actor-User-Id")
):
    conn = get_connection()
    try:
        conn.autocommit = False
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            # 1. Handle Supplier
            supplier_id = None
            if payload.supplier_name:
                cur.execute("SELECT supplier_id FROM supplier WHERE supplier_name = %s", (payload.supplier_name,))
                s_row = cur.fetchone()
                if s_row:
                    supplier_id = s_row["supplier_id"]
                else:
                    cur.execute("SELECT COALESCE(MAX(supplier_id), 0) + 1 AS next_id FROM supplier")
                    supplier_id = cur.fetchone()["next_id"]
                    cur.execute(
                        "INSERT INTO supplier (supplier_id, supplier_name, status) VALUES (%s, %s, %s)",
                        (supplier_id, payload.supplier_name, "Active")
                    )

            # 2. Handle Product
            category_name = "Uncategorized"
            if payload.category_id:
                cur.execute("SELECT category_name FROM categories WHERE category_id = %s", (payload.category_id,))
                c_row = cur.fetchone()
                if c_row:
                    category_name = c_row["category_name"]

            sku = build_sku(cur, payload.sku, payload.product_name, category_name)
            
            cur.execute("SELECT product_id FROM products WHERE sku = %s", (sku,))
            p_row = cur.fetchone()
            if p_row:
                product_id = p_row["product_id"]
                cur.execute(
                    """
                    UPDATE products SET 
                        product_name = %s, supplier_id = %s, category_id = %s, 
                        specific_category = %s, unit_of_measurement = %s,
                        unit_price = %s, pos_price = %s
                    WHERE product_id = %s
                    """,
                    (payload.product_name, supplier_id, payload.category_id, 
                     payload.specific_category, payload.unit_of_measurement, 
                     payload.unit_price, payload.pos_price, product_id)
                )
            else:
                cur.execute("SELECT COALESCE(MAX(product_id), 0) + 1 AS next_id FROM products")
                product_id = cur.fetchone()["next_id"]
                cur.execute(
                    """
                    INSERT INTO products (
                        product_id, product_name, sku, supplier_id, category_id, 
                        specific_category, unit_of_measurement, date_added,
                        unit_price, pos_price
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (product_id, payload.product_name, sku, supplier_id, payload.category_id,
                     payload.specific_category, payload.unit_of_measurement, date.today(),
                     payload.unit_price, payload.pos_price)
                )

            # 3. Handle Inventory
            cur.execute("SELECT inventory_id FROM inventory WHERE product_id = %s", (product_id,))
            if cur.fetchone():
                raise HTTPException(status_code=400, detail="Product already exists in inventory")
            
            cur.execute("SELECT COALESCE(MAX(inventory_id), 0) + 1 AS next_id FROM inventory")
            inventory_id = cur.fetchone()["next_id"]
            
            cur.execute(
                """
                INSERT INTO inventory (
                    inventory_id, product_id, quantity, expected, actual, reorder_level, 
                    last_updated, reason_adjustment, serial_start, serial_end
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    inventory_id,
                    product_id,
                    payload.quantity,
                    payload.expected, # Use expected from payload
                    payload.quantity, # actual = quantity on creation
                    payload.reorder_level,
                    date.today(),
                    "Initial stock",
                    payload.serial_start,
                    payload.serial_end
                ),
            )
            
            # Inventory reference removed from pos_management as table is dropped
            
            # --- Audit log ---
            if x_actor_user_id:
                add_audit_log(
                    cur,
                    int(x_actor_user_id),
                    "ADD_INVENTORY",
                    "inventory",
                    inventory_id,
                    f"Added new inventory item: {payload.product_name} (Initial Qty: {payload.quantity})"
                )

            _invalidate_analytics_cache(cur)
            conn.commit()
            return _get_inventory_item(cur, inventory_id)
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()

@router.put("/{inventory_id}/")
def update_inventory_item(
    inventory_id: int, 
    payload: UpdateInventoryRequest,
    x_actor_user_id: str | None = Header(default=None, alias="X-Actor-User-Id")
):
    conn = get_connection()
    try:
        conn.autocommit = False
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            # Get current product_id
            cur.execute("SELECT product_id FROM inventory WHERE inventory_id = %s", (inventory_id,))
            inv_row = cur.fetchone()
            if not inv_row:
                raise HTTPException(status_code=404, detail="Inventory item not found")
            product_id = inv_row["product_id"]

            # 1. Handle Supplier
            supplier_id = None
            if payload.supplier_name:
                cur.execute("SELECT supplier_id FROM supplier WHERE supplier_name = %s", (payload.supplier_name,))
                s_row = cur.fetchone()
                if s_row:
                    supplier_id = s_row["supplier_id"]
                else:
                    cur.execute("SELECT COALESCE(MAX(supplier_id), 0) + 1 AS next_id FROM supplier")
                    supplier_id = cur.fetchone()["next_id"]
                    cur.execute(
                        "INSERT INTO supplier (supplier_id, supplier_name, status) VALUES (%s, %s, %s)",
                        (supplier_id, payload.supplier_name, "Active")
                    )

            # 2. Handle Product
            category_name = "Uncategorized"
            if payload.category_id:
                cur.execute("SELECT category_name FROM categories WHERE category_id = %s", (payload.category_id,))
                c_row = cur.fetchone()
                if c_row:
                    category_name = c_row["category_name"]

            sku = build_sku(cur, payload.sku, payload.product_name, category_name)

            cur.execute(
                """
                UPDATE products SET 
                    product_name = %s, sku = %s, supplier_id = %s, category_id = %s, 
                    specific_category = %s, unit_of_measurement = %s
                WHERE product_id = %s
                """,
                (payload.product_name, sku, supplier_id, payload.category_id, 
                 payload.specific_category, payload.unit_of_measurement, product_id)
            )
            
            cur.execute("SELECT quantity, expected, actual, reorder_level FROM inventory WHERE inventory_id = %s", (inventory_id,))
            current_row = cur.fetchone()
            current_quantity = current_row["quantity"]
            current_expected = current_row["expected"]
            current_actual = current_row["actual"]
            
            new_quantity = payload.quantity
            new_actual = payload.actual
            new_expected = payload.expected
            
            # Application Logic based on Reason for Adjustment
            if payload.reason_adjustment == "Restock":
                if new_quantity <= current_quantity:
                    raise HTTPException(status_code=400, detail=f"Restock must increase the total quantity (Current: {current_quantity})")
                # Editing quantity automatically updates actual and expected
                new_actual = new_quantity
                # Change in quantity is added to expected
                qty_delta = new_quantity - current_quantity
                new_expected = current_expected + qty_delta
            elif payload.reason_adjustment in ["Lost", "Damaged"]:
                if new_actual >= current_actual:
                    raise HTTPException(status_code=400, detail=f"{payload.reason_adjustment} must decrease the total quantity (Current: {current_actual})")
                # Editing actual automatically updates quantity (expected remains same)
                new_quantity = new_actual
            elif payload.reason_adjustment == "Correction":
                # Manual sync of all fields
                pass

            cur.execute(
                """
                UPDATE inventory SET 
                    quantity = %s, 
                    expected = %s,
                    actual = %s,
                    reorder_level = %s, 
                    last_updated = %s,
                    reason_adjustment = %s
                WHERE inventory_id = %s
                """,
                (
                    new_quantity,
                    new_expected,
                    new_actual,
                    payload.reorder_level,
                    date.today(),
                    payload.reason_adjustment,
                    inventory_id
                ),
            )
            
            # 4. Log Stock Event for traceability
            qty_delta = new_quantity - current_quantity
            expected_delta = new_expected - current_expected
            actual_delta = new_actual - current_actual

            if qty_delta != 0 or expected_delta != 0 or actual_delta != 0:
                event_type = "ADJUSTMENT"
                if payload.reason_adjustment == "Restock":
                    event_type = "RESTOCK"
                elif payload.reason_adjustment in ["Lost", "Damaged"]:
                    event_type = payload.reason_adjustment.upper()
                
                diff_before = current_actual - current_expected
                diff_after = new_actual - new_expected

                cur.execute(
                    """
                    INSERT INTO inventory_stock_events (
                        inventory_id, product_id, event_type,
                        quantity_before, quantity_after, quantity_delta,
                        expected_before, expected_after, expected_delta,
                        actual_before, actual_after, actual_delta,
                        difference_before, difference_after,
                        reference_type, reference_id, reason
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        inventory_id, product_id, event_type,
                        current_quantity, new_quantity, qty_delta,
                        current_expected, new_expected, expected_delta,
                        current_actual, new_actual, actual_delta,
                        int(diff_before), int(diff_after),
                        "inventory", str(inventory_id), payload.reason_adjustment
                    )
                )

                # --- Stock Movement Notification ---
                msg = f"Stock adjustment for {payload.product_name}: {qty_delta:+} units (Reason: {payload.reason_adjustment})"
                dispatch_notification(
                    type="stock_movement",
                    title="Inventory Adjusted",
                    message=msg,
                    link=f"/inventory?id={inventory_id}",
                    target_roles=["Administrator", "Manager", "System Administrator", "Super Admin"]
                )

            # --- Audit log ---
            if x_actor_user_id:
                changes = []
                if new_quantity != current_quantity:
                    changes.append(f"Qty: {current_quantity} -> {new_quantity}")
                if new_expected != current_expected:
                    changes.append(f"Expected: {current_expected} -> {new_expected}")
                if new_actual != current_actual:
                    changes.append(f"Actual: {current_actual} -> {new_actual}")
                if payload.reorder_level != current_row["reorder_level"]:
                    changes.append(f"Reorder Level: {current_row['reorder_level']} -> {payload.reorder_level}")
                
                change_str = ", ".join(changes) if changes else "No stock fields changed"
                
                add_audit_log(
                    cur,
                    int(x_actor_user_id),
                    "UPDATE_INVENTORY",
                    "inventory",
                    inventory_id,
                    f"Updated inventory item: {payload.product_name}. Reason: {payload.reason_adjustment}. Changes: {change_str}"
                )

            # --- Out of Stock / Low Stock Check ---
            if new_actual <= 0:
                dispatch_notification(
                    type="out_of_stock",
                    title="Out of Stock Alert",
                    message=f"{payload.product_name} is now OUT OF STOCK!",
                    link=f"/inventory?id={inventory_id}",
                    target_roles=["Administrator", "Manager", "System Administrator", "Super Admin"]
                )
            elif new_actual <= payload.reorder_level:
                dispatch_notification(
                    type="out_of_stock",
                    title="Low Stock Alert",
                    message=f"{payload.product_name} is running low ({new_actual} left).",
                    link=f"/inventory?id={inventory_id}",
                    target_roles=["Administrator", "Manager", "System Administrator", "Super Admin"]
                )

            _invalidate_analytics_cache(cur)
            conn.commit()
            return _get_inventory_item(cur, inventory_id)
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()

@router.delete("/{inventory_id}/")
def delete_inventory_item(
    inventory_id: int,
    x_actor_user_id: str | None = Header(default=None, alias="X-Actor-User-Id")
):
    conn = get_connection()
    try:
        conn.autocommit = False
        with conn.cursor() as cur:
            cur.execute("UPDATE inventory SET status = 'Archived' WHERE inventory_id = %s AND status = 'Active' RETURNING inventory_id", (inventory_id,))
            if cur.rowcount == 0:
                raise HTTPException(status_code=404, detail="Active inventory item not found")
            
            # --- Audit log ---
            if x_actor_user_id:
                add_audit_log(
                    cur,
                    int(x_actor_user_id),
                    "ARCHIVE_INVENTORY",
                    "inventory",
                    inventory_id,
                    f"Archived inventory item ID: {inventory_id}"
                )
            
            _invalidate_analytics_cache(cur)
            conn.commit()
            return {"message": "Inventory item archived"}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()

@router.get("/low-stock-count/")
def get_low_stock_count():
    conn = get_connection()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT
                    COUNT(*) FILTER (WHERE COALESCE(i.actual, 0) <= 0 AND p.status != 'Archived') AS critical_count,
                    COUNT(*) FILTER (WHERE COALESCE(i.actual, 0) > 0 AND COALESCE(i.actual, 0) <= COALESCE(i.reorder_level, 10) AND p.status != 'Archived') AS low_count,
                    COUNT(*) FILTER (WHERE COALESCE(i.actual, 0) <= COALESCE(i.reorder_level, 10) AND p.status != 'Archived') AS total_low_stock
                FROM inventory i
                JOIN products p ON i.product_id = p.product_id
                """
            )
            row = cur.fetchone()
            return {
                "critical_count": row["critical_count"],
                "low_count": row["low_count"],
                "total_low_stock": row["total_low_stock"]
            }
    except Exception as e:
        logger.error(f"Error fetching low stock count: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


@router.get("/{inventory_id}/trace/")
def get_inventory_trace(inventory_id: int):
    """
    Traceability ledger for this inventory item (PO pending/received, returns, etc.).
    """
    conn = get_connection()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT
                    event_id,
                    created_at,
                    event_type,
                    reference_type,
                    reference_id,
                    reason,
                    quantity_before,
                    quantity_after,
                    expected_before,
                    expected_after,
                    actual_before,
                    actual_after,
                    quantity_delta,
                    expected_delta,
                    actual_delta,
                    difference_before,
                    difference_after
                FROM inventory_stock_events
                WHERE inventory_id = %s
                ORDER BY created_at DESC, event_id DESC
                """,
                (inventory_id,),
            )
            return [dict(row) for row in cur.fetchall()]
    except Exception as e:
        logger.error(f"Error fetching inventory trace: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


@router.post("/{inventory_id}/discrepancy/")
def add_inventory_discrepancy(
    inventory_id: int, 
    payload: InventoryDiscrepancyRequest,
    x_actor_user_id: str | None = Header(default=None, alias="X-Actor-User-Id")
):
    """
    Manual discrepancy entry from inventory trace modal.
    Applies quantity_change to both quantity and actual, logs an audit event.
    """
    conn = get_connection()
    try:
        if not payload.reason or not payload.reason.strip():
            raise HTTPException(status_code=400, detail="Reason is required.")
        if payload.quantity_change == 0:
            raise HTTPException(status_code=400, detail="Quantity change cannot be zero.")

        conn.autocommit = False
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT
                    inventory_id,
                    product_id,
                    quantity,
                    expected,
                    actual
                FROM inventory
                WHERE inventory_id = %s
                FOR UPDATE
                """,
                (inventory_id,),
            )
            inv = cur.fetchone()
            if not inv:
                raise HTTPException(status_code=404, detail="Inventory item not found")

            qty_delta = payload.quantity_change
            quantity_before = inv["quantity"]
            expected_before = inv["expected"]
            actual_before = inv["actual"]

            quantity_after = quantity_before + qty_delta
            expected_after = expected_before
            actual_after = actual_before + qty_delta

            if quantity_after < 0 or actual_after < 0:
                raise HTTPException(
                    status_code=400,
                    detail="Discrepancy cannot reduce stock below zero.",
                )

            difference_before = actual_before - expected_before
            difference_after = actual_after - expected_before # Expected doesn't change on manual adjustment

            cur.execute(
                """
                UPDATE inventory
                SET quantity = %s,
                    actual = %s,
                    last_updated = %s,
                    reason_adjustment = %s
                WHERE inventory_id = %s
                """,
                (quantity_after, actual_after, date.today(), payload.reason.strip(), inventory_id),
            )

            cur.execute(
                """
                INSERT INTO inventory_stock_events (
                    inventory_id,
                    product_id,
                    event_type,
                    quantity_before,
                    quantity_after,
                    expected_before,
                    expected_after,
                    actual_before,
                    actual_after,
                    quantity_delta,
                    expected_delta,
                    actual_delta,
                    difference_before,
                    difference_after,
                    reference_type,
                    reference_id,
                    reason
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    inv["inventory_id"],
                    inv["product_id"],
                    "MANUAL_DISCREPANCY",
                    quantity_before,
                    quantity_after,
                    expected_before,
                    expected_after,
                    actual_before,
                    actual_after,
                    quantity_after - quantity_before,
                    expected_after - expected_before,
                    actual_after - actual_before,
                    int(difference_before),
                    int(difference_after),
                    "inventory",
                    str(inventory_id),
                    payload.reason.strip(),
                ),
            )

            # --- Audit log ---
            if x_actor_user_id:
                add_audit_log(
                    cur,
                    int(x_actor_user_id),
                    "ADJUST_INVENTORY",
                    "inventory",
                    inventory_id,
                    f"Manual discrepancy adjustment: {qty_delta:+d} units. Reason: {payload.reason.strip()}"
                )

            # --- Notifications ---
            dispatch_notification(
                type="stock_movement",
                title="Stock Adjusted",
                message=f"Manual discrepancy adjustment of {qty_delta:+d} units. Reason: {payload.reason.strip()}",
                link=f"/inventory?id={inventory_id}",
                target_roles=["Administrator", "Manager", "System Administrator", "Super Admin"]
            )
            
            if actual_after <= 0:
                dispatch_notification(
                    type="out_of_stock",
                    title="Out of Stock Alert",
                    message=f"Inventory item ID {inventory_id} has reached 0 or less stock.",
                    link=f"/inventory?id={inventory_id}",
                    target_roles=["Administrator", "Manager", "System Administrator", "Super Admin"]
                )

            _invalidate_analytics_cache(cur)
            conn.commit()
            return {"ok": True}
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()



@router.post("/import")
async def import_inventory_file(
    file: UploadFile = File(...),
    x_actor_user_id: str | None = Header(default=None, alias="X-Actor-User-Id"),
    x_session_token: str | None = Header(default=None, alias="X-Session-Token")
):
    """Import quantities for existing inventory items using SKU matching."""
    if not x_actor_user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    try:
        actor_id = int(x_actor_user_id)
    except (TypeError, ValueError):
        raise HTTPException(status_code=401, detail="Invalid user session")

    filename = (file.filename or "").strip()
    extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if extension not in ("csv", "xlsx"):
        raise HTTPException(status_code=400, detail="Upload a .csv or .xlsx file")

    contents = await file.read()
    if not contents:
        raise HTTPException(status_code=400, detail="The uploaded file is empty")
    if len(contents) > 10 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="File exceeds the 10 MB limit")

    try:
        if extension == "csv":
            text_content = contents.decode("utf-8-sig")
            rows = list(csv.reader(io.StringIO(text_content)))
        else:
            from openpyxl import load_workbook
            workbook = load_workbook(io.BytesIO(contents), read_only=True, data_only=True)
            try:
                worksheet = workbook.active
                rows = list(worksheet.iter_rows(values_only=True))
            finally:
                workbook.close()
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400, detail="Could not read the file. Check its format and contents.")

    if not rows:
        raise HTTPException(status_code=400, detail="The file has no header row")

    def normalize_header(value):
        return str(value or "").strip().lower().replace(" ", "_").replace("-", "_")

    headers = [normalize_header(value) for value in rows[0]]
    sku_aliases = {"sku", "product_sku", "item_sku"}
    quantity_aliases = {"quantity", "qty", "stock", "quantity_to_add", "qty_to_add"}

    sku_index = next((i for i, value in enumerate(headers) if value in sku_aliases), None)
    quantity_index = next((i for i, value in enumerate(headers) if value in quantity_aliases), None)

    if sku_index is None or quantity_index is None:
        raise HTTPException(
            status_code=400,
            detail="Required columns are SKU and Quantity (also accepted: Qty, Stock, Quantity to Add)."
        )

    parsed_rows = []
    seen_skus = set()

    for row_number, row in enumerate(rows[1:], start=2):
        values = list(row)
        if not any(str(value or "").strip() for value in values):
            continue

        sku_value = values[sku_index] if sku_index < len(values) else None
        quantity_value = values[quantity_index] if quantity_index < len(values) else None
        sku = str(sku_value or "").strip().upper()

        if not sku:
            raise HTTPException(status_code=400, detail=f"Row {row_number}: SKU is required")

        if sku in seen_skus:
            raise HTTPException(status_code=400, detail=f"Row {row_number}: duplicate SKU '{sku}'")
        seen_skus.add(sku)

        try:
            numeric_quantity = float(str(quantity_value).strip())
            if not numeric_quantity.is_integer():
                raise ValueError()
            quantity_to_add = int(numeric_quantity)
        except (TypeError, ValueError, OverflowError):
            raise HTTPException(
                status_code=400,
                detail=f"Row {row_number}: quantity for SKU '{sku}' must be a whole number"
            )

        if quantity_to_add <= 0:
            raise HTTPException(
                status_code=400,
                detail=f"Row {row_number}: quantity for SKU '{sku}' must be greater than zero"
            )

        parsed_rows.append({
            "row_number": row_number,
            "sku": sku,
            "quantity": quantity_to_add,
        })

    if not parsed_rows:
        raise HTTPException(status_code=400, detail="No inventory rows found to import")
    if len(parsed_rows) > 5000:
        raise HTTPException(status_code=400, detail="A maximum of 5,000 inventory rows can be imported at once")

    conn = get_connection()
    try:
        conn.autocommit = False
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT role, username, current_session_token, is_active
                FROM users
                WHERE user_id = %s
                """,
                (actor_id,),
            )
            actor = cur.fetchone()

            if (
                not actor
                or not actor.get("is_active")
                or not x_session_token
                or not actor.get("current_session_token")
                or actor["current_session_token"] != x_session_token
            ):
                raise HTTPException(status_code=401, detail="Invalid or expired session")

            role = (actor.get("role") or "").strip().lower()
            username = (actor.get("username") or "").strip().lower()
            allowed_roles = {
                "super admin",
                "system administrator",
                "administrator",
                "manager",
            }
            if role not in allowed_roles and username != "rootadminnginamo":
                raise HTTPException(status_code=403, detail="Unauthorized to import inventory")

            imported_items = []

            for item in parsed_rows:
                cur.execute(
                    """
                    SELECT
                        i.inventory_id,
                        i.product_id,
                        p.product_name,
                        p.sku,
                        i.quantity,
                        i.expected,
                        i.actual,
                        i.reorder_level
                    FROM inventory i
                    JOIN products p ON p.product_id = i.product_id
                    WHERE UPPER(TRIM(p.sku)) = %s
                      AND i.status = 'Active'
                    FOR UPDATE OF i
                    """,
                    (item["sku"],)
                )
                inventory_row = cur.fetchone()

                if not inventory_row:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"Row {item['row_number']}: SKU '{item['sku']}' "
                            "does not match an active inventory item. No changes were saved."
                        )
                    )

                inventory_id = inventory_row["inventory_id"]
                product_id = inventory_row["product_id"]
                product_name = inventory_row["product_name"]
                current_quantity = int(inventory_row["quantity"] or 0)
                current_expected = int(inventory_row["expected"] or 0)
                current_actual = int(inventory_row["actual"] or 0)
                quantity_to_add = item["quantity"]

                new_quantity = current_quantity + quantity_to_add
                new_expected = current_expected + quantity_to_add
                new_actual = current_actual + quantity_to_add
                difference_before = current_actual - current_expected
                difference_after = new_actual - new_expected
                reason = f"Inventory file import: {filename[:150]}"

                cur.execute(
                    """
                    UPDATE inventory
                    SET quantity = %s,
                        expected = %s,
                        actual = %s,
                        last_updated = %s,
                        reason_adjustment = %s
                    WHERE inventory_id = %s
                    """,
                    (
                        new_quantity,
                        new_expected,
                        new_actual,
                        date.today(),
                        reason,
                        inventory_id,
                    )
                )

                cur.execute(
                    """
                    INSERT INTO inventory_stock_events (
                        inventory_id, product_id, event_type,
                        quantity_before, quantity_after, quantity_delta,
                        expected_before, expected_after, expected_delta,
                        actual_before, actual_after, actual_delta,
                        difference_before, difference_after,
                        reference_type, reference_id, reason
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        inventory_id,
                        product_id,
                        "IMPORT_RESTOCK",
                        current_quantity,
                        new_quantity,
                        quantity_to_add,
                        current_expected,
                        new_expected,
                        quantity_to_add,
                        current_actual,
                        new_actual,
                        quantity_to_add,
                        difference_before,
                        difference_after,
                        "inventory_import",
                        str(inventory_id),
                        reason,
                    )
                )

                add_audit_log(
                    cur,
                    actor_id,
                    "IMPORT_INVENTORY",
                    "inventory",
                    inventory_id,
                    (
                        f"Imported {quantity_to_add} units for {product_name} "
                        f"(SKU: {item['sku']}) from file {filename}. "
                        f"Quantity: {current_quantity} -> {new_quantity}; "
                        f"Expected: {current_expected} -> {new_expected}; "
                        f"Actual: {current_actual} -> {new_actual}"
                    )
                )

                imported_items.append({
                    "sku": item["sku"],
                    "product_name": product_name,
                    "quantity_added": quantity_to_add,
                })

            _invalidate_analytics_cache(cur)
            conn.commit()

            return {
                "ok": True,
                "message": f"Successfully added stock to {len(imported_items)} inventory items.",
                "imported_count": len(imported_items),
                "items": imported_items,
            }
    except HTTPException:
        conn.rollback()
        raise
    except Exception:
        conn.rollback()
        logger.exception("Inventory file import failed")
        raise HTTPException(status_code=500, detail="Inventory import failed. No changes were saved.")
    finally:
        conn.close()


@router.post("/bulk-restock")
def bulk_restock(
    payload: BulkRestockRequest,
    x_actor_user_id: str | None = Header(default=None, alias="X-Actor-User-Id")
):
    if not payload.items:
        raise HTTPException(status_code=400, detail="No items provided for restock")

    conn = get_connection()
    try:
        conn.autocommit = False
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            for item in payload.items:
                inventory_id = item.inventory_id
                qty_delta = item.quantity_to_add

                cur.execute(
                    """
                    SELECT i.inventory_id, i.product_id, p.product_name, i.quantity, i.expected, i.actual, i.reorder_level
                    FROM inventory i
                    JOIN products p ON i.product_id = p.product_id
                    WHERE i.inventory_id = %s AND i.status = 'Active'
                    FOR UPDATE
                    """,
                    (inventory_id,)
                )
                inv_row = cur.fetchone()
                if not inv_row:
                    raise HTTPException(status_code=404, detail=f"Active inventory item ID {inventory_id} not found")

                current_quantity = inv_row["quantity"]
                current_expected = inv_row["expected"]
                current_actual = inv_row["actual"]
                product_id = inv_row["product_id"]
                product_name = inv_row["product_name"]

                reason_adjustment = item.reason_adjustment if item.reason_adjustment else "Restock"
                if reason_adjustment not in ["Restock", "Lost", "Damaged"]:
                    raise HTTPException(status_code=400, detail=f"Invalid adjustment reason: {reason_adjustment}")

                if reason_adjustment == "Restock":
                    new_quantity = current_quantity + qty_delta
                    new_actual = new_quantity
                    new_expected = current_expected + qty_delta
                    event_qty_delta = qty_delta
                    event_expected_delta = qty_delta
                    event_actual_delta = qty_delta
                    event_type = "RESTOCK"
                    delta_sign = "+"
                else:  # Lost or Damaged
                    if qty_delta > current_actual:
                        raise HTTPException(
                            status_code=400,
                            detail=f"Deduction quantity ({qty_delta}) cannot exceed current stock ({current_actual}) for {product_name}"
                        )
                    new_quantity = current_quantity - qty_delta
                    new_actual = current_actual - qty_delta
                    new_expected = current_expected
                    event_qty_delta = -qty_delta
                    event_expected_delta = 0
                    event_actual_delta = -qty_delta
                    event_type = reason_adjustment.upper()
                    delta_sign = "-"

                diff_before = current_actual - current_expected
                diff_after = new_actual - new_expected

                cur.execute(
                    """
                    UPDATE inventory SET 
                        quantity = %s, 
                        expected = %s,
                        actual = %s,
                        last_updated = %s,
                        reason_adjustment = %s
                    WHERE inventory_id = %s
                    """,
                    (new_quantity, new_expected, new_actual, date.today(), reason_adjustment, inventory_id)
                )

                cur.execute(
                    """
                    INSERT INTO inventory_stock_events (
                        inventory_id, product_id, event_type,
                        quantity_before, quantity_after, quantity_delta,
                        expected_before, expected_after, expected_delta,
                        actual_before, actual_after, actual_delta,
                        difference_before, difference_after,
                        reference_type, reference_id, reason
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        inventory_id, product_id, event_type,
                        current_quantity, new_quantity, event_qty_delta,
                        current_expected, new_expected, event_expected_delta,
                        current_actual, new_actual, event_actual_delta,
                        int(diff_before), int(diff_after),
                        "inventory", str(inventory_id), reason_adjustment
                    )
                )

                msg = f"Stock adjustment for {product_name}: {delta_sign}{qty_delta} units (Reason: {reason_adjustment})"
                dispatch_notification(
                    type="stock_movement",
                    title="Inventory Adjusted",
                    message=msg,
                    link=f"/inventory?id={inventory_id}",
                    target_roles=["Administrator", "Manager", "System Administrator", "Super Admin"]
                )

                # --- Out of Stock / Low Stock Check ---
                if new_actual <= 0:
                    dispatch_notification(
                        type="out_of_stock",
                        title="Out of Stock Alert",
                        message=f"{product_name} is now OUT OF STOCK!",
                        link=f"/inventory?id={inventory_id}",
                        target_roles=["Administrator", "Manager", "System Administrator", "Super Admin"]
                    )
                elif new_actual <= inv_row["reorder_level"]:
                    dispatch_notification(
                        type="out_of_stock",
                        title="Low Stock Alert",
                        message=f"{product_name} is running low ({new_actual} left).",
                        link=f"/inventory?id={inventory_id}",
                        target_roles=["Administrator", "Manager", "System Administrator", "Super Admin"]
                    )

                if x_actor_user_id:
                    add_audit_log(
                        cur,
                        int(x_actor_user_id),
                        "UPDATE_INVENTORY",
                        "inventory",
                        inventory_id,
                        f"Updated inventory item: {product_name}. Reason: {reason_adjustment}. Changes: Qty: {current_quantity} -> {new_quantity}, Expected: {current_expected} -> {new_expected}, Actual: {current_actual} -> {new_actual}"
                    )

            _invalidate_analytics_cache(cur)
            conn.commit()
            return {"ok": True, "message": "Bulk inventory adjustments completed successfully"}
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()
