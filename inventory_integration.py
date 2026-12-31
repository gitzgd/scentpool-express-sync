"""Private service-to-service bridge. No inventory accounting or carrier calls here.

The feed is a coalescing state changefeed, NOT an immutable accounting ledger.
SQL triggers atomically retain notifications, including hard deletes. A reader
sees only the latest committed state, never half of a multi-item transaction.
"""
import hashlib
import json
import os
import re
import secrets
import threading
import time
import uuid
from urllib.parse import parse_qs, unquote, urlparse

from database import AppError, now_text, re_phone_ok

PREFIX = "/api/inventory/v1"
SLOTS = threading.BoundedSemaphore(2)
MAX_BODY = 65536
BOOKABLE = {"kunming", "kunming_sf"}
SOURCE_KINDS = {"store_restock": "inventory_store_restock", "channel": "inventory_channel"}
PUBLIC_FIELDS = ("id", "business_id", "store_id", "shipment_type", "status", "booking_status",
                 "tracking_no", "express_company", "tracking_status", "shipped_at", "updated_at")
STATE_COLUMNS = PUBLIC_FIELDS + ("inventory_source_kind", "inventory_source_ref", "store_name_snapshot", "booking_request_id")


def migrate(conn):
    """All new tables/columns/triggers and baseline share one rollback boundary."""
    conn.execute("SAVEPOINT inventory_migration")
    try:
        _migrate(conn)
        conn.execute("RELEASE inventory_migration")
    except Exception:
        conn.execute("ROLLBACK TO inventory_migration")
        conn.execute("RELEASE inventory_migration")
        raise


def _migrate(conn):
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(shipments)")}
    for name, declaration in (
        ("inventory_source_kind", "TEXT NOT NULL DEFAULT 'express'"),
        ("inventory_source_ref", "TEXT NOT NULL DEFAULT ''"),
    ):
        if name not in cols:
            conn.execute(f"ALTER TABLE shipments ADD COLUMN {name} {declaration}")
    for statement in (
        "CREATE TABLE IF NOT EXISTS inventory_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL)",
        """CREATE TABLE IF NOT EXISTS inventory_events(
            cursor INTEGER PRIMARY KEY AUTOINCREMENT, shipment_id INTEGER NOT NULL,
            kind TEXT NOT NULL, source_ref TEXT NOT NULL, source_kind TEXT NOT NULL,
            historical_snapshot INTEGER NOT NULL DEFAULT 0,
            checkpoint TEXT NOT NULL DEFAULT (lower(hex(randomblob(16)))))""",
        """CREATE TABLE IF NOT EXISTS inventory_latest(
            shipment_id INTEGER PRIMARY KEY, cursor INTEGER NOT NULL UNIQUE)""",
        "CREATE TABLE IF NOT EXISTS inventory_historical(shipment_id INTEGER PRIMARY KEY)",
        """CREATE TABLE IF NOT EXISTS inventory_dispatches(
            reference TEXT PRIMARY KEY, shipment_id INTEGER UNIQUE REFERENCES shipments(id) ON DELETE SET NULL,
            payload_hash TEXT NOT NULL, purpose TEXT NOT NULL, owner_json TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS inventory_plans(
            reference TEXT PRIMARY KEY, status TEXT NOT NULL CHECK(status IN ('备货中','已取消','已转单')),
            plan_json TEXT NOT NULL, created_at TEXT NOT NULL)""",
        "CREATE INDEX IF NOT EXISTS idx_inventory_plans_state ON inventory_plans(status,created_at)",
        """CREATE TABLE IF NOT EXISTS inventory_handoffs(
            shipment_id INTEGER PRIMARY KEY REFERENCES shipments(id), label_version TEXT NOT NULL,
            request_id TEXT NOT NULL, tracking_no TEXT NOT NULL, confirmed_by INTEGER NOT NULL,
            confirmed_at TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS inventory_cancel_pending(
            shipment_id INTEGER PRIMARY KEY REFERENCES shipments(id), label_version TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS inventory_bookings(
            request_key TEXT PRIMARY KEY, shipment_id INTEGER NOT NULL, profile_id TEXT NOT NULL,
            profile_revision INTEGER NOT NULL, batch_id INTEGER NOT NULL REFERENCES shipping_batches(id))""",
        "CREATE INDEX IF NOT EXISTS idx_inventory_events_shipment ON inventory_events(shipment_id,cursor)",
        "CREATE INDEX IF NOT EXISTS idx_inventory_source ON shipments(inventory_source_kind,id)",
    ):
        conn.execute(statement)
    # The draft schema was used only in synthetic development. Upgrade it
    # transactionally before reinstalling append-only guards.
    if "checkpoint" not in {r["name"] for r in conn.execute("PRAGMA table_info(inventory_events)")}:
        conn.execute("DROP TRIGGER IF EXISTS inventory_events_no_update")
        conn.execute("ALTER TABLE inventory_events ADD COLUMN checkpoint TEXT NOT NULL DEFAULT ''")
        conn.execute("UPDATE inventory_events SET checkpoint=lower(hex(randomblob(16)))")
    conn.execute("INSERT OR IGNORE INTO inventory_meta VALUES('stream_id',?)", (str(uuid.uuid4()),))
    # Install before historical seeding. No account is created by migration.
    conn.execute("""CREATE TRIGGER IF NOT EXISTS inventory_event_latest AFTER INSERT ON inventory_events
        BEGIN INSERT INTO inventory_latest VALUES(NEW.shipment_id,NEW.cursor)
        ON CONFLICT(shipment_id) DO UPDATE SET cursor=excluded.cursor; END""")
    for action in ("UPDATE", "DELETE"):
        conn.execute(f"""CREATE TRIGGER IF NOT EXISTS inventory_handoffs_no_{action.lower()}
            BEFORE {action} ON inventory_handoffs BEGIN SELECT RAISE(ABORT,'inventory_handoffs_append_only'); END""")
        conn.execute(f"""CREATE TRIGGER IF NOT EXISTS inventory_events_no_{action.lower()}
            BEFORE {action} ON inventory_events BEGIN SELECT RAISE(ABORT,'inventory_events_append_only'); END""")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS inventory_source_immutable
        BEFORE UPDATE OF inventory_source_kind,inventory_source_ref ON shipments
        WHEN NEW.inventory_source_kind<>OLD.inventory_source_kind OR NEW.inventory_source_ref<>OLD.inventory_source_ref
        BEGIN SELECT RAISE(ABORT,'inventory_source_immutable'); END""")
    def notification(expression, kind="shipment.upsert", source="NEW"):
        if kind == "shipment.deleted":
            return f"""INSERT INTO inventory_events(shipment_id,kind,source_ref,source_kind,checkpoint)
                VALUES(OLD.id,'{kind}',OLD.inventory_source_ref,OLD.inventory_source_kind,lower(hex(randomblob(16))));"""
        return f"""INSERT INTO inventory_events(shipment_id,kind,source_ref,source_kind,checkpoint)
            SELECT id,'{kind}',inventory_source_ref,inventory_source_kind,lower(hex(randomblob(16))) FROM shipments WHERE id={expression};"""
    conn.execute(f"""CREATE TRIGGER IF NOT EXISTS inventory_handoff_notify
        AFTER INSERT ON inventory_handoffs BEGIN {notification("NEW.shipment_id")} END""")
    for action, source in (("INSERT", "NEW"), ("UPDATE", "NEW"), ("DELETE", "OLD")):
        conn.execute(f"DROP TRIGGER IF EXISTS inventory_shipment_{action.lower()}")
        conn.execute(f"""CREATE TRIGGER IF NOT EXISTS inventory_shipment_{action.lower()}
            AFTER {action} ON shipments BEGIN
            {notification(source+'.id', 'shipment.deleted' if action == 'DELETE' else 'shipment.upsert')} END""")
        for table in ("shipment_items", "shipping_batch_items"):
            # Changes to items and successful-origin evidence belong to the same feed.
            extra = notification("OLD.shipment_id") if action == "UPDATE" else ""
            conn.execute(f"DROP TRIGGER IF EXISTS inventory_{table}_{action.lower()}")
            conn.execute(f"""CREATE TRIGGER IF NOT EXISTS inventory_{table}_{action.lower()}
                AFTER {action} ON {table} BEGIN {extra}{notification(source+'.shipment_id')} END""")
    if not conn.execute("SELECT 1 FROM inventory_meta WHERE key='initialized'").fetchone():
        conn.execute("INSERT INTO inventory_historical SELECT id FROM shipments")
        conn.execute("""INSERT INTO inventory_events(shipment_id,kind,source_ref,source_kind,historical_snapshot,checkpoint)
            SELECT id,'shipment.upsert',inventory_source_ref,inventory_source_kind,1,lower(hex(randomblob(16))) FROM shipments ORDER BY id""")
        conn.execute("INSERT INTO inventory_meta VALUES('initialized',?)", (now_text(),))
    # Querying a local view exposes no recipient, notes, configuration or raw payload.


def text(value, label, limit, *, empty=False):
    if not isinstance(value, str) or len(value) > limit or (not empty and not value.strip()):
        raise AppError(f"{label}无效或过长。")
    if any(ord(c) < 32 for c in value):
        raise AppError(f"{label}包含非法控制字符。")
    return value.strip()


def exact(body, keys):
    if not isinstance(body, dict) or set(body) != set(keys):
        raise AppError("请求字段不完整或含不支持的字段。")


def identity(value):
    value = text(value, "幂等标识", 36)
    try:
        if str(uuid.UUID(value)) != value:
            raise ValueError
    except ValueError:
        raise AppError("幂等标识必须是标准小写 UUID。") from None
    return value


def positive(value, maximum=100000):
    if type(value) is not int or not 1 <= value <= maximum:
        raise AppError("数量或版本必须是范围内的正整数。")
    return value


def authorize(headers):
    expected = os.environ.get("SCENTPOOL_INVENTORY_TOKEN", "")
    # Fail closed if mistakenly provisioned with the audit credential.
    if not re.fullmatch(r"[A-Za-z0-9_-]{64,256}", expected) or expected == os.environ.get("SCENTPOOL_AUDIT_TOKEN"):
        raise AppError("库存集成接口未启用。", 503)
    values = headers.get_all("Authorization", [])
    supplied = values[0][7:] if len(values) == 1 and values[0].startswith("Bearer ") else ""
    if len(supplied) > 256 or not secrets.compare_digest(hashlib.sha256(supplied.encode()).digest(), hashlib.sha256(expected.encode()).digest()):
        raise AppError("库存集成认证失败。", 401)


def integration_mode():
    return {"0": "read_write", "dispatch_only": "dispatch_only"}.get(
        os.environ.get("SCENTPOOL_INVENTORY_READ_ONLY"), "read_only")


def physical_time(conn, sid):
    record = conn.execute("SELECT confirmed_at FROM inventory_handoffs WHERE shipment_id=?", (sid,)).fetchone()
    return record[0] if record else ""


def source_evidence(conn, row):
    # No carrier booking exists for a local driver. Require an immutable
    # operator handoff for this exact source reference AND order number.
    if (row["inventory_source_kind"] == "inventory_store_restock"
            and row["booking_status"] == "已交司机" and row["express_company"] == "货拉拉"
            and row["tracking_no"] and not row["booking_request_id"]
            and conn.execute("""SELECT 1 FROM inventory_handoffs
                WHERE shipment_id=? AND request_id=? AND tracking_no=?""",
                (row["id"], "huolala:" + row["inventory_source_ref"], row["tracking_no"])).fetchone()):
        return "huolala", "kunming"
    if not row["booking_request_id"] or not row["tracking_no"] or row["booking_status"] != "已出单":
        return "", "unknown"
    evidence = conn.execute("""SELECT
        COUNT(*) n, COUNT(DISTINCT CASE WHEN json_valid(settings_snapshot_json)
            THEN json_extract(settings_snapshot_json,'$.profile_id') END) origins,
        MIN(CASE WHEN json_valid(settings_snapshot_json) THEN json_extract(settings_snapshot_json,'$.profile_id') END) profile,
        SUM(CASE WHEN json_valid(settings_snapshot_json) THEN
            CASE WHEN json_extract(settings_snapshot_json,'$.profile_id') IN ('banna','kunming','kunming_sf') THEN 0 ELSE 1 END ELSE 1 END) bad
        FROM shipping_batch_items WHERE shipment_id=? AND request_id=? AND status='成功'""",
        (row["id"], row["booking_request_id"])).fetchone()
    if not evidence["n"] or evidence["origins"] != 1 or evidence["bad"]:
        return "", "unknown"
    profile = evidence["profile"]
    return profile, "kunming" if profile in BOOKABLE else "banna"


def shipment_state(conn, row):
    result = {key: row[key] for key in PUBLIC_FIELDS}
    result["physical_shipped_at"] = physical_time(conn, row["id"]) if row["inventory_source_kind"] != "express" else ""
    result.update(source_ref=row["inventory_source_ref"], source_kind=row["inventory_source_kind"],
        historical_reference=bool(conn.execute("SELECT 1 FROM inventory_historical WHERE shipment_id=?", (row["id"],)).fetchone()),
        store_name=row["store_name_snapshot"])
    owner = conn.execute("SELECT kind FROM stores WHERE id=?", (row["store_id"],)).fetchone()
    result["owner_kind"] = owner["kind"] if owner else "unknown"
    refs = conn.execute("SELECT original_shipment_id,related_return_id FROM shipments WHERE id=?", (row["id"],)).fetchone()
    result.update(original_shipment_id=refs["original_shipment_id"], related_return_id=refs["related_return_id"])
    # Store-entered business IDs sometimes contain phone numbers. Stable surrogate
    # is sufficient for reconciliation; never export that free-text identifier.
    result["business_id"] = f"EXP-{row['id']}" if row["inventory_source_kind"] == "express" else row["business_id"]
    result["profile_id"], result["channel"] = source_evidence(conn, row)
    if result["profile_id"] == "huolala":
        result["booking_status"] = "已出单"  # v1 dispatch contract, no electronic label
    item_size = conn.execute("SELECT COUNT(*),COALESCE(SUM(length(product_name)+length(product_barcode)),0) FROM shipment_items WHERE shipment_id=?", (row["id"],)).fetchone()
    if item_size[0] > 500 or item_size[1] > 262144:
        raise AppError("单据明细超过接口安全上限，请人工核对；游标未推进。", 413)
    result["items"] = [dict(item) for item in conn.execute("""SELECT product_barcode barcode,
        product_name name,quantity,item_kind FROM shipment_items WHERE shipment_id=? ORDER BY id LIMIT 501""", (row["id"],))]
    # Optional read-only reconciliation data. Do not export printed ticket numbers
    # or any customer / staff identifiers. Shipment items remain the sole pick list.
    from pospal_receipts import account_ref
    allocations = [
        dict(account_ref=account_ref(a["account"]), ticket_uid=a["ticket_uid"],
             product_uid=a["product_uid"], barcode=a["barcode"], quantity=a["quantity"])
        for a in conn.execute("""SELECT account,ticket_uid,product_uid,barcode,quantity
            FROM receipt_allocations WHERE shipment_id=? ORDER BY account,ticket_uid,barcode""", (row["id"],))
    ]
    if allocations:
        result["receipt_allocations"] = allocations
        dispatch = conn.execute("SELECT settlement_store_id FROM receipt_dispatch WHERE shipment_id=?",(row["id"],)).fetchone()
        result["settlement_store_id"] = dispatch[0] if dispatch else row["store_id"]
    if len(result["items"]) > 500:
        raise AppError("单据明细超过接口安全上限，请人工核对；游标未推进。", 413)
    return result


def read_events(db, cursor, limit, stream_id="", checkpoint=""):
    if not re.fullmatch(r"0|[1-9][0-9]{0,17}", cursor) or not re.fullmatch(r"[1-9][0-9]{0,2}", limit) or int(limit) > 100:
        raise AppError("游标或页大小无效，每页最多 100 条。")
    if ((stream_id and not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", stream_id))
            or (checkpoint and not re.fullmatch(r"[0-9a-f]{32}", checkpoint))):
        raise AppError("事件流或检查点格式无效。")
    after, size = int(cursor), int(limit)
    with db.connect_readonly() as conn:
        conn.execute("BEGIN")
        deadline = time.monotonic() + 10
        conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 2000)
        watermark = conn.execute("SELECT COALESCE(MAX(cursor),0) FROM inventory_events").fetchone()[0]
        stream = conn.execute("SELECT value FROM inventory_meta WHERE key='stream_id'").fetchone()[0]
        previous = conn.execute("SELECT checkpoint FROM inventory_events WHERE cursor=?", (after,)).fetchone()
        if ((stream_id and stream_id != stream) or (after and (
                stream_id != stream or not previous or not secrets.compare_digest(previous[0], checkpoint)))):
            raise AppError("事件流校验不一致或缺少续读校验，请停止同步并核对数据库恢复；禁止自动清零重扣。", 409)
        if after > watermark:
            raise AppError("游标超过当前事件流，请检查是否恢复过数据库；禁止自动清零重扣库存。", 409)
        rows = conn.execute("""SELECT e.* FROM inventory_latest l JOIN inventory_events e ON e.cursor=l.cursor
            WHERE l.cursor>? ORDER BY l.cursor LIMIT ?""", (after, size+1)).fetchall()
        result = []
        response_bytes = 0
        for event in rows[:size]:
            row = conn.execute("SELECT "+",".join(STATE_COLUMNS)+" FROM shipments WHERE id=?", (event["shipment_id"],)).fetchone()
            state = shipment_state(conn, row) if row else dict(id=event["shipment_id"],source_ref=event["source_ref"],source_kind=event["source_kind"])
            response_bytes += len(json.dumps(state, ensure_ascii=False).encode())
            if response_bytes > 4*1024*1024:
                raise AppError("本页超过安全上限，请缩小 limit；游标未推进。", 413)
            result.append(dict(cursor=event["cursor"],event_id=f"{stream}:{event['cursor']}:{event['checkpoint']}",
                kind="shipment.upsert" if row else "shipment.deleted",historical_snapshot=bool(event["historical_snapshot"]),shipment=state))
        next_cursor = result[-1]["cursor"] if len(rows)>size else watermark
        next_row = conn.execute("SELECT checkpoint FROM inventory_events WHERE cursor=?", (next_cursor,)).fetchone()
        return dict(schema_version=1,events=result,next_cursor=next_cursor,
                    stream_id=stream,next_checkpoint=next_row[0] if next_row else "",
                    has_more=len(rows)>size,watermark=watermark)


def catalog(db):
    from fulfillment_profiles import profiles, selected, ensure_branch, ensure_template, branch_balance_warning
    with db.connect_readonly() as conn:
        conn.execute("BEGIN")
        deadline = time.monotonic() + 10
        conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 2000)
        settings = db.get_shipping_settings(connection=conn)
        result = dict(schema_version=1, integration_mode=integration_mode())
        size = conn.execute("SELECT COALESCE(SUM(length(barcode)+length(name)+length(category)+length(spec)),0) FROM products").fetchone()[0]
        if size > 1000000:
            raise AppError("主档超过安全快照容量，请协调分页升级。",413)
        # Explicit bounds: fail rather than silently truncate a master-data snapshot.
        stores = conn.execute("SELECT id,name,kind,active FROM stores WHERE id NOT IN (SELECT CAST(value AS INTEGER) FROM inventory_meta WHERE key='store_id') ORDER BY id LIMIT 1001").fetchall()
        products = conn.execute("SELECT barcode,name,category,spec,status FROM products ORDER BY barcode LIMIT 20001").fetchall()
        if len(stores)>1000 or len(products)>20000:
            raise AppError("主档超过安全快照上限，请协调分页升级，不会返回截断主档。", 413)
        result["stores"] = [{**dict(r),"active":bool(r["active"])} for r in stores]
        result["products"] = [dict(r) for r in products]
        result["profiles"] = []
        for p in profiles(conn):
            ready = True
            try:
                selected(conn,settings,p["id"]); ensure_template(p); option=ensure_branch(settings,p)
                ready = bool(settings.get("partner_id") and settings.get("partner_key") and p.get("sender_name") and p.get("sender_mobile") and p.get("sender_address"))
                ready = ready and (int(option.get("quantity") or 0)>0 or bool(branch_balance_warning(p,option)))
            except AppError:
                ready = False
            result["profiles"].append(dict(id=p["id"],name=p["name"],revision=p["revision"],ready=ready))
        return result


def actor(conn):
    existing = conn.execute("SELECT value FROM inventory_meta WHERE key='user_id'").fetchone()
    if existing:
        return {"id":int(existing[0]),"role":"admin","inventory_service":True}
    now = now_text()
    # Inactive principal, not a login-capable admin account. No real user is impersonated.
    suffix = secrets.token_hex(8)
    sid = conn.execute("INSERT INTO stores(name,kind,active,created_at,updated_at) VALUES(?,'team',0,?,?)",
        ("库存系统专用-"+suffix,now,now)).lastrowid
    uid = conn.execute("""INSERT INTO users(username,password_hash,role,store_id,active,created_at,updated_at)
        VALUES(?,'!disabled-inventory-service','staff',?,0,?,?)""", ("inventory-service-"+suffix,sid,now,now)).lastrowid
    conn.executemany("INSERT INTO inventory_meta VALUES(?,?)", [("store_id",str(sid)),("user_id",str(uid))])
    return {"id":uid,"role":"admin","inventory_service":True}


def normalize_dispatch(body, *, plan=False):
    keys = ("reference", "purpose", "owner", "recipient", "items", "note")
    exact(body, (*keys, "store_code") if plan else keys)
    reference = identity(body["reference"])
    purpose = body["purpose"]
    if not isinstance(purpose,str) or purpose not in SOURCE_KINDS:
        raise AppError("发货用途无效。")
    exact(body["owner"], ("kind","external_id","name")); exact(body["recipient"],("name","phone","address"))
    owner = {k:text(v,"归属信息",100) for k,v in body["owner"].items()}
    if owner["kind"] != ("store" if purpose == "store_restock" else "channel"):
        raise AppError("用途与归属类型不匹配。")
    recipient = {k:text(body["recipient"][k],"收件信息",limit,empty=plan) for k,limit in (("name",100),("phone",80),("address",1000))}
    if not plan and not re_phone_ok(recipient["phone"]):
        raise AppError("联系电话无效。")
    note = text(body["note"],"内部备注",500,empty=True)
    if not isinstance(body["items"],list) or not 1 <= len(body["items"]) <= 100:
        raise AppError("商品明细必须为 1 至 100 行。")
    items = []
    for item in body["items"]:
        exact(item,("barcode","quantity"))
        items.append(dict(barcode=text(item["barcode"],"条码",100),quantity=positive(item["quantity"], 1000000 if plan else 100000)))
    if len({i["barcode"] for i in items}) != len(items):
        raise AppError("商品条码重复，请合并数量。")
    items.sort(key=lambda i:i["barcode"])
    if plan:
        code = text(body["store_code"], "门店编码", 64, empty=True)
        if (purpose == "channel" and code) or (purpose == "store_restock" and not code):
            raise AppError("门店编码与发货用途不匹配。")
        # Intentionally do not store recipient fields on a pre-scan notice.
        return dict(purpose=purpose, owner=owner, store_code=code, items=items, note=note)
    return dict(reference=reference,purpose=purpose,owner=owner,recipient=recipient,items=items,note=note)


def create_plan(db, body):
    plan = normalize_dispatch(body, plan=True)
    reference = identity(body["reference"])
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        old = conn.execute("SELECT * FROM inventory_plans WHERE reference=?", (reference,)).fetchone()
        if old:
            if old["status"] != "已取消" and json.loads(old["plan_json"]) != plan:
                raise AppError("原备货计划不同，请核对原单。", 409)
            return {"reference": reference, "status": old["status"]}
        if conn.execute("SELECT 1 FROM inventory_dispatches WHERE reference=?", (reference,)).fetchone():
            raise AppError("此编号已有发货任务，请核对原单。", 409)
        conn.execute("INSERT INTO inventory_plans VALUES(?,'备货中',?,?)",
                     (reference, json.dumps(plan, ensure_ascii=False), now_text()))
    return {"reference": reference, "status": "备货中"}


def cancel_plan(db, reference, body):
    exact(body, ())
    reference = identity(reference)
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM inventory_dispatches WHERE reference=?", (reference,)).fetchone():
            raise AppError("已转发货任务，不能撤销备货计划。", 409)
        # A cancellation can arrive before the original after network failure.
        conn.execute("""INSERT INTO inventory_plans VALUES(?,'已取消','{}',?)
            ON CONFLICT(reference) DO UPDATE SET status='已取消' WHERE status='备货中'""",
                     (reference, now_text()))
    return {"reference": reference, "status": "已取消"}


def release_plan(conn, shipment):
    row = conn.execute("SELECT * FROM inventory_plans WHERE reference=?", (shipment["reference"],)).fetchone()
    if not row:
        return  # Compatibility with existing scanned tasks. No local-driver permission.
    if row["status"] != "备货中":
        raise AppError("备货计划已关闭，不能发货。", 409)
    plan = json.loads(row["plan_json"])
    limits = {item["barcode"]: item["quantity"] for item in plan["items"]}
    if (any(plan[k] != shipment[k] for k in ("purpose", "owner", "note"))
            or any(item["quantity"] > limits.get(item["barcode"], 0) for item in shipment["items"])):
        raise AppError("发货归属或货品与备货计划不符。", 409)
    conn.execute("UPDATE inventory_plans SET status='已转单' WHERE reference=?", (shipment["reference"],))


def plans_for_board(conn, user, filters):
    if (user.get("role") != "admin" or user.get("inventory_service")
            or filters.get("shipment_group") not in (None, "", "inventory")
            or filters.get("status") not in (None, "", "待处理")
            or filters.get("shipment_type") not in (None, "", *SOURCE_KINDS.values())
            or any(filters.get(k) for k in ("handoff", "id", "original_shipment_id", "related_return_id"))):
        return {}
    where, params = ["status='备货中'"], []
    if filters.get("shipment_type"):
        where.append("json_extract(plan_json,'$.purpose')=?")
        params.append(filters["shipment_type"].removeprefix("inventory_"))
    if filters.get("store_id"):
        where.append("json_extract(plan_json,'$.owner.kind')='store' AND json_extract(plan_json,'$.owner.external_id')=?")
        params.append(str(filters["store_id"]))
    for field, comparison in (("date_from", ">="), ("date_to", "<=")):
        if filters.get(field):
            where.append(f"substr(created_at,1,10){comparison}?")
            params.append(str(filters[field]))
    if filters.get("q"):
        where.append("(json_extract(plan_json,'$.note') LIKE ? OR json_extract(plan_json,'$.owner.name') LIKE ?)")
        params.extend([f"%{str(filters['q']).strip()}%"]*2)
    query = " FROM inventory_plans WHERE " + " AND ".join(where)
    total = conn.execute("SELECT COUNT(*)" + query, params).fetchone()[0]
    if not total:
        return {}
    raw_page = str(filters.get("plan_page", "1"))
    if not re.fullmatch(r"[1-9][0-9]{0,7}", raw_page):
        raise AppError("备货页码无效。")
    pages = (total + 9) // 10
    page = min(int(raw_page), pages)
    rows = []
    for row in conn.execute("SELECT plan_json,created_at" + query + " ORDER BY created_at DESC,reference LIMIT 10 OFFSET ?",
                            [*params, (page-1)*10]):
        plan = json.loads(row["plan_json"])
        rows.append(dict(owner=plan["owner"]["name"], note=plan["note"], purpose=plan["purpose"],
                         quantity=sum(item["quantity"] for item in plan["items"]), count=len(plan["items"]),
                         created_at=row["created_at"]))
    return dict(rows=rows, total=total, page=page, pages=pages)


def create_dispatch(db, body):
    normalized = normalize_dispatch(body)
    reference, purpose, owner, recipient, items, note = (normalized[k] for k in
        ("reference", "purpose", "owner", "recipient", "items", "note"))
    digest = hashlib.sha256(json.dumps(normalized,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        old = conn.execute("SELECT * FROM inventory_dispatches WHERE reference=?",(reference,)).fetchone()
        if old:
            if old["payload_hash"] != digest or old["shipment_id"] is None:
                raise AppError("原请求内容不同或任务已删除；不会重复创建。",409)
            sid=old["shipment_id"]
        else:
            release_plan(conn, normalized)
            resolved = db._resolve_items(conn,items)
            user=actor(conn); store_id=int(conn.execute("SELECT value FROM inventory_meta WHERE key='store_id'").fetchone()[0])
            now=now_text(); number="INV-"+reference
            sid=conn.execute("""INSERT INTO shipments(order_date,business_id,store_id,store_name_snapshot,created_by,
                recipient_name,phone,address,store_order_no,status,created_at,updated_at,shipment_type,
                internal_note,inventory_source_kind,inventory_source_ref)
                VALUES(?,?,?,?,?,?,?,?,?,'待处理',?,?,'legacy',?,?,?)""",
                (now[:10],number,store_id,"库存补货" if purpose=='store_restock' else "库存渠道发货",user["id"],
                 recipient["name"],recipient["phone"],recipient["address"],number,now,now,note,SOURCE_KINDS[purpose],reference)).lastrowid
            db._insert_shipment_items(conn,sid,resolved)
            conn.execute("INSERT INTO inventory_dispatches VALUES(?,?,?,?,?)",(reference,sid,digest,purpose,json.dumps(owner,ensure_ascii=False)))
        status=conn.execute("SELECT status FROM shipments WHERE id=?",(sid,)).fetchone()[0]
        return dict(id=sid,reference=reference,status=status)


def owned(conn, sid):
    projection = ",".join("s."+key for key in STATE_COLUMNS + ("label_url","booking_task_id"))
    row = conn.execute(f"""SELECT {projection} FROM shipments s JOIN inventory_dispatches d ON d.shipment_id=s.id
        WHERE s.id=? AND s.inventory_source_kind IN ('inventory_store_restock','inventory_channel')""",(sid,)).fetchone()
    if not row:
        raise AppError("库存发货任务不存在。",404)
    return row


def get_dispatch(db, sid):
    with db.connect_readonly() as conn:
        conn.execute("BEGIN")
        row=owned(conn,sid); profile,channel=source_evidence(conn,row)
        available=bool(row["booking_status"]=='已出单' and row["tracking_no"] and row["label_url"])
        failed=row["booking_status"]=='下单失败'
        return dict(id=sid,reference=row["inventory_source_ref"],status=row["status"],
            booking_status="已出单" if profile == "huolala" else row["booking_status"],
            physical_shipped_at=physical_time(conn, sid),
            tracking_no=row["tracking_no"],tracking_status=row["tracking_status"],express_company=row["express_company"],profile_id=profile,channel=channel,
            label_available=available,label_path=f"{PREFIX}/dispatches/{sid}/label" if available else "",
            failure_category="booking_failed" if failed else "",message="面单未成功；人工确认重试时沿用原请求标识和配置，禁止换新标识重复取号。" if failed else "")


def admin_task(db, sid, user):
    """Narrow, headquarters-session-only view. Never available to service tokens."""
    if user.get("role") != "admin":
        raise AppError("需要总部权限。", 403)
    row = db.get_shipment(sid, user)
    if row.get("inventory_source_kind") not in SOURCE_KINDS.values():
        raise AppError("库存任务不存在。", 404)
    fields = ("id", "business_id", "inventory_source_kind", "inventory_source_ref", "status", "booking_status",
              "inventory_owner", "can_huolala", "internal_note",
              "recipient_name", "phone", "address", "tracking_no", "express_company", "tracking_status")
    result = {key: row[key] for key in fields}
    result["items"] = [{"name": i["product_name"], "quantity": i["quantity"]} for i in row["items"]]
    result["physical_shipped_at"] = row["physical_shipped_at"]
    result["can_cancel"] = bool(not row["physical_shipped_at"] and not row["cancel_pending"] and row["booking_status"] == "已出单" and row["booking_task_id"] and row["tracking_no"] and row["status"] != "已签收")
    result["cancel_version"] = cancel_version(row)
    return result


def cancel_version(row):
    return hashlib.sha256(json.dumps([row[key] for key in ("id", "booking_request_id", "booking_task_id", "tracking_no")]).encode()).hexdigest()


def pending_cancel(conn, sid):
    return bool(conn.execute("SELECT 1 FROM inventory_cancel_pending WHERE shipment_id=?", (sid,)).fetchone())


def check_label(conn, sid, version):
    row = owned(conn, sid)
    if not isinstance(version, str) or version != cancel_version(row) or not row["tracking_no"]:
        raise AppError("面单已变化，请刷新并重新核对实物与快递单号。", 409)
    if pending_cancel(conn, sid):
        raise AppError("面单正在取消或结果未核实，请总部核对，勿重复操作。", 409)
    return row


def begin_cancel(db, sid, version):
    # Fence before contacting the carrier, including across process restarts.
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = check_label(conn, sid, version)
        if physical_time(conn, sid) or row["status"] == "已签收":
            raise AppError("已确认实物发出或已签收，不能回收面单。", 409)
        conn.execute("INSERT INTO inventory_cancel_pending VALUES(?,?)", (sid, version))


def cancel_rejected(db, sid, version):
    with db.connect() as conn:
        conn.execute("DELETE FROM inventory_cancel_pending WHERE shipment_id=? AND label_version=?", (sid, version))


def confirm_physical(db, sid, user, version):
    if user.get("role") != "admin" or user.get("inventory_service"):
        raise AppError("仅总部操作员可确认实物发出。", 403)
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = check_label(conn, sid, version)
        stamp = physical_time(conn, sid)
        if not stamp:
            if row["status"] not in ("已发货", "已签收") or source_evidence(conn, row)[1] != "kunming":
                raise AppError("请先核实当前昆明面单已成功取号。", 409)
            stamp = now_text()
            conn.execute("""INSERT INTO inventory_handoffs
                (shipment_id,label_version,request_id,tracking_no,confirmed_by,confirmed_at)
                VALUES(?,?,?,?,?,?)""", (sid,version,row["booking_request_id"],row["tracking_no"],user["id"],stamp))
        return {"id": sid, "physical_shipped_at": stamp}


def can_huolala(conn, row):
    if (row["inventory_source_kind"] != "inventory_store_restock" or row["status"] != "待处理"
            or row["booking_status"] != "未下单" or row["booking_request_id"] or row["tracking_no"]
            or row["booking_task_id"] or row["label_url"]):
        return False
    # Require the explicit inventory store mapping to an active retail store.
    return bool(conn.execute("""SELECT 1 FROM inventory_dispatches d
        JOIN inventory_plans p ON p.reference=d.reference
        JOIN stores s ON CAST(s.id AS TEXT)=json_extract(d.owner_json,'$.external_id')
        WHERE d.shipment_id=? AND d.reference=? AND d.purpose='store_restock'
        AND p.status='已转单' AND json_extract(p.plan_json,'$.store_code')='kunming'
        AND json_extract(d.owner_json,'$.kind')='store' AND json_extract(d.owner_json,'$.name') IN ('翠湖店','昆明店')
        AND s.active=1 AND s.kind='store'
        AND NOT EXISTS(SELECT 1 FROM shipping_batch_items b WHERE b.shipment_id=d.shipment_id)
        AND NOT EXISTS(SELECT 1 FROM inventory_handoffs h WHERE h.shipment_id=d.shipment_id)
        AND NOT EXISTS(SELECT 1 FROM inventory_cancel_pending c WHERE c.shipment_id=d.shipment_id)""",
        (row["id"], row["inventory_source_ref"])).fetchone())


def driver_identity(row, body):
    exact(body, ("reference", "tracking_no"))
    number = text(body["tracking_no"], "货拉拉订单号", 64)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", number):
        raise AppError("货拉拉订单号仅支持字母、数字、下划线及短横线。")
    if identity(body["reference"]) != row["inventory_source_ref"]:
        raise AppError("库存任务已变化，请重新核对。", 409)
    return number


def confirm_huolala(db, sid, user, body):
    if user.get("role") != "admin" or user.get("inventory_service"):
        raise AppError("仅总部操作员可确认交接。", 403)
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = owned(conn, sid)
        number = driver_identity(row, body)
        if source_evidence(conn, row)[0] == "huolala" and number == row["tracking_no"]:
            return {"id": sid, "physical_shipped_at": physical_time(conn, sid)}
        if not can_huolala(conn, row):
            raise AppError("仅未尝试打单的翠湖店补货可交货拉拉，请刷新核对。", 409)
        now = now_text()
        existing = conn.execute("SELECT * FROM shipments WHERE id=?", (sid,)).fetchone()
        times = db._resolved_shipment_times(existing, status="已发货", shipped_at=now,
            shipped_quality="estimated", shipped_source="driver_handoff_confirmed_at")
        conn.execute("""UPDATE shipments SET status='已发货',express_company='货拉拉',
            tracking_no=?,tracking_provider='huolala',tracking_status='待门店收货',booking_status='已交司机',
            shipped_at=?,shipped_at_quality=?,shipped_at_source=?,updated_at=? WHERE id=?""",
            (number, times["shipped_at"], times["shipped_at_quality"], times["shipped_at_source"], now, sid))
        conn.execute("""INSERT INTO inventory_handoffs
            (shipment_id,label_version,request_id,tracking_no,confirmed_by,confirmed_at)
            VALUES(?,?,?,?,?,?)""", (sid, cancel_version(owned(conn, sid)),
            "huolala:" + row["inventory_source_ref"], number, user["id"], now))
        return {"id": sid, "physical_shipped_at": now}


def receive_huolala(db, sid, body):
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = owned(conn, sid)
        number = driver_identity(row, body)
        if (source_evidence(conn, row)[0] != "huolala" or number != row["tracking_no"]
                or row["status"] not in ("已发货", "已签收")):
            raise AppError("任务与已交接的货拉拉订单不一致。", 409)
        if row["status"] != "已签收":
            now = now_text()
            existing = conn.execute("SELECT * FROM shipments WHERE id=?", (sid,)).fetchone()
            times = db._resolved_shipment_times(existing, status="已签收", signed_at=now,
                signed_quality="estimated", signed_source="inventory_receipt_observed_at")
            conn.execute("""UPDATE shipments SET status='已签收',tracking_status='已收货',
                tracking_signed_at=?,tracking_signed_at_quality=?,tracking_signed_at_source=?,updated_at=? WHERE id=?""",
                (times["tracking_signed_at"], times["tracking_signed_at_quality"],
                 times["tracking_signed_at_source"], now, sid))
        return {"id": sid, "reference": row["inventory_source_ref"], "status": "已签收"}


def book_dispatch(db, sid, body):
    exact(body,("profile_id","profile_revision","request_key"))
    profile=text(body["profile_id"],"发货方案",32)
    if profile not in BOOKABLE:
        raise AppError("库存任务仅支持昆明中通或昆明顺丰。")
    revision=positive(body["profile_revision"],2147483647); key=identity(body["request_key"])
    with db.connect_readonly() as conn:
        owned(conn,sid)
        user_id=conn.execute("SELECT value FROM inventory_meta WHERE key='user_id'").fetchone()[0]
    user={"id":int(user_id),"role":"admin","inventory_service":True}
    # Existing method performs request replay check, revision check, preview and
    # queue insertion under ONE immediate transaction (including idempotency row).
    batch=db.create_shipping_batch(user,[{"id":sid}],{"id":sid},profile_id=profile,
        inventory_request=dict(request_key=key,profile_revision=revision,shipment_id=sid))
    return {**get_dispatch(db,sid),"batch_id":batch["batch"]["id"]}


def put_product(db, barcode, body):
    barcode=text(barcode,"条码",100)
    exact(body,("name","category","spec","status"))
    fields={k:text(body[k],"商品信息",limit,empty=k in {"category","spec"}) for k,limit in (("name",200),("category",100),("spec",200),("status",10))}
    if fields["status"] not in {"启用","停用"}:
        raise AppError("商品状态无效。")
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""INSERT INTO products(barcode,name,category,spec,status,updated_at) VALUES(?,?,?,?,?,?)
            ON CONFLICT(barcode) DO UPDATE SET name=excluded.name,category=excluded.category,spec=excluded.spec,status=excluded.status,updated_at=excluded.updated_at
            WHERE products.name<>excluded.name OR products.category<>excluded.category OR products.spec<>excluded.spec OR products.status<>excluded.status""",
            (barcode,fields["name"],fields["category"],fields["spec"],fields["status"],now_text()))
    return dict(barcode=barcode,**fields)


def handle(handler, db):
    authorize(handler.headers)
    mode = integration_mode()
    create_only = mode == "dispatch_only" and handler.command == "POST" and re.fullmatch(
        PREFIX + r"/(?:plans|plans/[0-9a-f-]{36}/cancel|dispatches|dispatches/[1-9][0-9]{0,11}/received)", handler.path)
    if handler.command != "GET" and mode != "read_write" and not create_only:
        handler.close_connection = True
        if mode == "dispatch_only":
            raise AppError("仅允许操作备货计划、创建待打单任务和回传货拉拉签收。", 403)
        raise AppError("联动处于只读核对阶段，暂不接收商品修改或创建面单任务。", 503)
    if not SLOTS.acquire(blocking=False):
        raise AppError("库存集成正在处理其他请求，请稍后沿用原标识重试。",503)
    try:
        parsed=urlparse(handler.path); path=parsed.path
        query=parse_qs(parsed.query,keep_blank_values=True)
        allowed={"cursor","limit","stream_id","checkpoint"} if path==PREFIX+"/events" else set()
        if len(parsed.query)>300 or set(query)-allowed or any(len(v)!=1 for v in query.values()):
            raise AppError("查询参数无效。")
        body={}
        if handler.command in {"POST","PUT"}:
            lengths = handler.headers.get_all("Content-Length", [])
            if len(lengths)!=1 or not re.fullmatch(r"[0-9]{1,8}", lengths[0]) or handler.headers.get("Transfer-Encoding"):
                handler.close_connection=True
                raise AppError("请求长度无效。",400)
            if int(lengths[0])>MAX_BODY:
                handler.close_connection=True
                raise AppError("库存请求不能超过 64 KiB。",413)
            body=handler.read_json()
        if path==PREFIX+"/catalog" and handler.command=="GET": result=catalog(db)
        elif path==PREFIX+"/events" and handler.command=="GET": result=read_events(db,query.get("cursor",["0"])[0],query.get("limit",["100"])[0],query.get("stream_id",[""])[0],query.get("checkpoint",[""])[0])
        elif path == PREFIX+"/plans" and handler.command == "POST": result = create_plan(db, body)
        elif handler.command == "POST" and (match := re.fullmatch(PREFIX+r"/plans/([0-9a-f-]{36})/cancel", path)):
            result = cancel_plan(db, match[1], body)
        elif handler.command == "POST" and (match := re.fullmatch(PREFIX+r"/dispatches/([1-9][0-9]{0,11})/received", path)):
            result = receive_huolala(db, int(match[1]), body)
        elif path==PREFIX+"/dispatches" and handler.command=="POST": result=create_dispatch(db,body)
        elif re.fullmatch(PREFIX+r"/products/[^/]+",path) and handler.command=="PUT": result=put_product(db,unquote(path.rsplit("/",1)[-1]),body)
        elif match:=re.fullmatch(PREFIX+r"/dispatches/([1-9][0-9]{0,11})(/book|/label)?",path):
            sid=int(match[1]); action=match[2] or ""
            if not action and handler.command=="GET": result=get_dispatch(db,sid)
            elif action=="/book" and handler.command=="POST":
                result=book_dispatch(db,sid,body)
                import server
                server.SHIPPING_QUEUE_EVENT.set()
            elif action=="/label" and handler.command=="GET":
                serve_label(handler,db,sid);return
            else: raise AppError("该接口不支持此操作。",405)
        else: raise AppError("库存接口不存在或不支持此操作。",404)
        handler.send_json(result)
    finally:
        SLOTS.release()


def serve_label(handler, db, sid):
    import tempfile
    from pathlib import Path
    import server
    with db.connect_readonly() as conn:
        row=dict(owned(conn,sid))
        if row["booking_status"]!='已出单' or not row["tracking_no"] or not row["label_url"]:
            raise AppError("当前任务没有有效面单。",409)
    if not server.LABEL_BATCH_PRINT_LOCK.acquire(blocking=False):
        raise AppError("面单文件正在生成，请稍后重试。",503)
    try:
        server.ensure_batch_print_memory_available()
        with tempfile.TemporaryDirectory(prefix="inventory-label-") as directory:
            path=server.build_batch_label_pdf_file([row],Path(directory))
            # Do not return a label cancelled/replaced while download was running.
            with db.connect_readonly() as conn:
                current=owned(conn,sid)
                if any(current[k]!=row[k] for k in ("booking_request_id","tracking_no","label_url","booking_status")):
                    raise AppError("面单状态已变化，请重新核对。",409)
            handler.send_file(path,"application/pdf",'inline; filename="inventory-label.pdf"')
    finally:
        server.LABEL_BATCH_PRINT_LOCK.release()


def manual_evidence(store_id, reference):
    """Send equality keys only. Arbitrary business references must not leave this service."""
    text = (reference or "").strip()
    if not re.fullmatch(r"20[0-9]{18,19}(?:[/、,，]20[0-9]{18,19}){0,7}", text):
        return []
    refs = []
    for part in re.split(r"[/、,，]", text):
        ref = dict(length=len(part), digest=hashlib.sha256(
            f"{store_id}|{part}".encode()).hexdigest())
        if len(part) == 21:
            ref["without_year"] = hashlib.sha256(f"{store_id}|suffix|{part[4:]}".encode()).hexdigest()
        refs.append(ref)
    return refs


def first_trace(row,now):
    """Earliest verified carrier movement for the current label. No free text or guessed time."""
    from datetime import datetime, timedelta, timezone
    if not row["tracking_no"] or not row["tracking_raw"] or row["booking_status"]!="已出单":
        return ""
    try:
        data=json.loads(row["tracking_raw"])
        if str(data.get("nu"))!=row["tracking_no"] or str(data.get("status"))!="200":
            return ""
        start=datetime.fromisoformat(row["created_at"])
        cn=timezone(timedelta(hours=8))
        times=[]
        for e in data.get("data") or []:
            if e.get("status") not in {"揽收","已揽收","收件","运输","在途","运输中","派件","派送","派送中","签收","已签收"}:
                continue
            at=datetime.fromisoformat(e.get("ftime") or e.get("time"))
            if at.tzinfo is None:
                at=at.replace(tzinfo=cn)
            if start<=at<=now:
                times.append(at)
        return min(times).astimezone(cn).isoformat(timespec="seconds") if times else ""
    except (ValueError, TypeError, AttributeError, OverflowError, RecursionError):
        return ""


def audit_returns(conn,since):
    # Carrier delivery is evidence to inspect, never an inventory receipt.
    records=conn.execute("""SELECT r.id,r.store_id,r.created_at,r.updated_at,r.status,r.tracking_signed_at
        FROM return_orders r JOIN stores s ON s.id=r.store_id
        WHERE s.kind='store' AND (substr(r.created_at,1,10)>=? OR substr(r.updated_at,1,10)>=?)
        ORDER BY r.id LIMIT 1001""",(since,since)).fetchall()
    if len(records)>1000:
        raise AppError("退回记录超出核对范围。",413)
    out=[]
    for r in records:
        lines=conn.execute("""SELECT product_barcode barcode,product_name name,SUM(quantity) quantity
            FROM return_items WHERE return_order_id=? GROUP BY product_barcode,product_name
            ORDER BY product_barcode,product_name LIMIT 501""",(r["id"],)).fetchall()
        if len(lines)>500:
            raise AppError("退回商品超出核对范围。",413)
        out.append(dict(id=r["id"],store_id=r["store_id"],created_at=r["created_at"],
                        updated_at=r["updated_at"],signed=r["status"]=="已签收" or bool(r["tracking_signed_at"]),
                        items=[dict(i) for i in lines]))
    return out


def receipt_audit(db, authorization):
    """Short, read-only window for store stock review. No labels, addresses or receipt numbers."""
    from datetime import datetime, timedelta
    expected = os.getenv("SCENTPOOL_AUDIT_DIGEST", "")
    if (len(authorization)!=1 or not re.fullmatch(r"Bearer [A-Za-z0-9_-]{64}",authorization[0])
            or not re.fullmatch("[0-9a-f]{64}",expected)
            or not secrets.compare_digest(hashlib.sha256(authorization[0][7:].encode()).hexdigest(),expected)):
        raise AppError("无权读取。",403)
    if not SLOTS.acquire(blocking=False):
        raise AppError("稍后重试。",429)
    try:
        now=datetime.fromisoformat(now_text())
        since=(now.date()-timedelta(days=8)).isoformat()
        result=[]
        with db.connect_readonly() as conn:
            conn.execute("BEGIN")
            # A bounded date window also includes unlinked manual orders, which
            # must remain unknown instead of being counted as in-store sales.
            rows=conn.execute("""SELECT s.* FROM shipments s JOIN stores t ON s.store_id=t.id
                WHERE s.order_date>=? AND t.kind='store' AND s.inventory_source_kind='express'
                ORDER BY s.order_date,s.id LIMIT 3001""",(since,)).fetchall()
            if len(rows)>3000:
                raise AppError("超出核对范围。",413)
            returns=audit_returns(conn,since)
            legacy=json.loads(os.getenv("SCENTPOOL_RECEIPT_EXTENSION","{}")).get("legacy") if os.getenv("SCENTPOOL_AUDIT_DIGEST") else None
            for row in rows:
                state=shipment_state(conn,row)
                if state['historical_reference']:
                    continue
                item={k:state[k] for k in ('id','store_id','shipment_type','status','booking_status',
                    'tracking_status','source_kind','owner_kind','channel','updated_at','items',
                    'receipt_allocations','settlement_store_id','cancel_pending','first_valid_trace_at') if k in state}
                item["tracking_no"]=hashlib.sha256(state["tracking_no"].encode()).hexdigest() if state["tracking_no"] else ""
                # Never send free-form material names to a store reconciliation client.
                item["items"]=[{k:v for k,v in i.items() if k in ("barcode","name","quantity","item_kind")}
                               for i in item["items"] if i["item_kind"]=="product"]
                item["cancel_pending"]=pending_cancel(conn,row["id"])
                # Explicitly reviewed pre-launch receipt. Never infer a link by time, amount or name.
                if (legacy and row["store_id"]==legacy["origin"] and not item.get("receipt_allocations")
                        and secrets.compare_digest(legacy["digest"], hashlib.sha256(
                            f"{row['store_id']}|{row['store_order_no']}".encode()).hexdigest())):
                    item["settlement_store_id"]=legacy["target"]
                    item["receipt_allocations"]=legacy["allocations"]
                item["created_at"] = row["created_at"]
                item["first_valid_trace_at"]=first_trace(row,now)
                if item.get("receipt_allocations"):
                    # Only the date prefix is a hint for bounded historical lookups.
                    # The ERP checks the original account + UID before attributing any quantity.
                    prior=conn.execute("""SELECT a.sn, a.barcode, a.ticket_uid,
                        COALESCE((SELECT SUM(b.quantity) FROM receipt_allocations b
                           JOIN shipments x ON x.id=b.shipment_id WHERE b.account=a.account
                           AND b.ticket_uid=a.ticket_uid AND b.barcode=a.barcode
                           AND x.order_date<? AND x.status!='已取消'),0) prior_qty
                        FROM receipt_allocations a WHERE a.shipment_id=?
                        ORDER BY a.account,a.ticket_uid,a.barcode""",(since,row["id"])).fetchall()
                    for allocation,evidence in zip(item["receipt_allocations"],prior):
                        if (allocation["ticket_uid"],allocation["barcode"])!=(evidence["ticket_uid"],evidence["barcode"]):
                            raise AppError("小票分配数据不一致。",409)
                        allocation["prior_qty"]=evidence["prior_qty"]
                        sn=evidence["sn"]
                        if re.fullmatch("20[0-9]{19}",sn):
                            allocation["day_hint"]=sn[:4]+"-"+sn[4:6]+"-"+sn[6:8]
                for field in ("original_shipment_id","related_return_id"):
                    if state.get(field):
                        item[field]=state[field]
                if item["shipment_type"] == "standard" and not item.get("receipt_allocations"):
                    item["manual_refs"] = manual_evidence(row["store_id"], row["store_order_no"])
                    gifts = {r[0] for r in conn.execute(
                        "SELECT product_barcode FROM shipment_items WHERE shipment_id=? AND product_category=?",
                        (row["id"], "赠品"))}
                    for product in item["items"]:
                        product["gift"] = product["barcode"] in gifts
                result.append(item)
        return dict(version=1,stamp=now.strftime("%Y-%m-%d %H:%M:%S"),since=since,shipments=result,returns=returns)
    finally:
        SLOTS.release()
