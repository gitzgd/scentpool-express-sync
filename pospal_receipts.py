"""Store-scoped, lookup-only PosPal receipts. Never log provider bodies or shopper data."""

import hashlib
import http.client
import json
import os
import re
import threading
import time
import uuid
from collections import Counter, deque
from contextlib import contextmanager
from decimal import Decimal

from database import AppError

MAX_RECEIPTS = 8
MAX_ROWS = 100
FEE_NAMES = {"10元邮费", "运费", "快递费", "邮费", "手串类目电镀换新维修费", "吊坠类电镀换新维修费"}
_slots = threading.BoundedSemaphore(2)
_recent = deque()
_lock = threading.Lock()


def migrate(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS receipt_dispatch (
        shipment_id INTEGER PRIMARY KEY REFERENCES shipments(id) ON DELETE CASCADE,
        settlement_store_id INTEGER NOT NULL REFERENCES stores(id),
        group_key TEXT NOT NULL, part INTEGER NOT NULL, parts INTEGER NOT NULL,
        UNIQUE(group_key,part))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS receipt_allocations (
        shipment_id INTEGER NOT NULL REFERENCES shipments(id) ON DELETE CASCADE,
        account TEXT NOT NULL, ticket_uid TEXT NOT NULL, sn TEXT NOT NULL,
        product_uid TEXT NOT NULL, barcode TEXT NOT NULL,
        purchased INTEGER NOT NULL CHECK (purchased > 0),
        refunded INTEGER NOT NULL CHECK (refunded >= 0),
        quantity INTEGER NOT NULL CHECK (quantity > 0 AND quantity <= purchased - refunded),
        PRIMARY KEY(shipment_id, account, ticket_uid, barcode))""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_receipt_ticket
        ON receipt_allocations(account,ticket_uid,barcode)""")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_receipt_sn ON receipt_allocations(sn,shipment_id)"
    )


def _routes():
    # Explicit store IDs only. Never accept a business account from a browser.
    raw = os.getenv("SCENTPOOL_POSPAL_ROUTES", "").strip()
    if not raw:
        store = os.getenv("SCENTPOOL_POSPAL_STORE_ID", "")
        account = os.getenv("SCENTPOOL_POSPAL_ACCOUNT", "").strip()
        if (
            store.isdigit()
            and account
            and all(
                os.getenv("SCENTPOOL_POSPAL_" + name, "").strip()
                for name in ("APP_ID", "APP_KEY")
            )
        ):
            return {store: ("", [account])}
        return {}
    try:
        entries = json.loads(raw)
        if not isinstance(entries, dict):
            raise ValueError()
        groups = {}
        claimed = set()
        for store, route in entries.items():
            if not re.fullmatch("[1-9][0-9]{0,11}", store) or not isinstance(
                route, dict
            ):
                raise ValueError()
            profile = route.get("profile")
            accounts = route.get("accounts")
            if (
                profile not in ("chain", "separate")
                or not isinstance(accounts, list)
                or not 1 <= len(accounts) <= (2 if profile == "chain" else 1)
            ):
                raise ValueError()
            for account in accounts:
                if (
                    not isinstance(account, str)
                    or not account.strip()
                    or len(account) > 100
                    or account.strip() != account
                    or account.casefold() in claimed
                ):
                    raise ValueError()
                claimed.add(account.casefold())
            groups[store] = (profile.upper() + "_", accounts)
        return groups
    except (ValueError, TypeError, AttributeError):
        raise AppError("银豹门店配置有误，请联系管理员。", 503) from None


def _credentials(prefix):
    return tuple(
        os.environ.get("SCENTPOOL_POSPAL_" + prefix + key, "").strip()
        for key in ("APP_ID", "APP_KEY")
    )


def load_release_config():
    """Load one atomic production setting. Invalid configuration keeps manual entry available."""
    raw = os.environ.get("SCENTPOOL_RECEIPT_CONFIG")
    if raw is None:
        return
    required = {"SCENTPOOL_POSPAL_CHAIN_APP_ID", "SCENTPOOL_POSPAL_CHAIN_APP_KEY",
                "SCENTPOOL_POSPAL_ROUTES", "SCENTPOOL_OCR_HTTPS_HOST", "SCENTPOOL_OCR_TOKEN"}
    try:
        values = json.loads(raw)
        if (not isinstance(values, dict) or set(values) != required or
                not all(isinstance(v, str) and v.strip() for v in values.values()) or
                not re.fullmatch(r"[0-9a-f]{64}", values["SCENTPOOL_OCR_TOKEN"]) or
                not re.fullmatch(r"[a-z0-9.-]+", values["SCENTPOOL_OCR_HTTPS_HOST"])):
            raise ValueError()
        os.environ["SCENTPOOL_POSPAL_ROUTES"] = values["SCENTPOOL_POSPAL_ROUTES"]
        routes = _routes()
        if not routes or any(prefix != "CHAIN_" for prefix, _ in routes.values()):
            raise ValueError()
        os.environ.update(values)
        load_extension()
        print("RECEIPT_ROUTES_READY", len(_routes()), flush=True)
    except (AppError, ValueError, TypeError, RecursionError):
        os.environ["SCENTPOOL_POSPAL_ROUTES"] = "{}"
        print("RECEIPT_CONFIG_INVALID_MANUAL_ONLY", flush=True)


def load_extension():
    """Install reviewed store-specific bindings without granting cross-store browser access."""
    raw = os.getenv("SCENTPOOL_RECEIPT_EXTENSION")
    if not raw:
        return
    old = os.environ["SCENTPOOL_POSPAL_ROUTES"]
    try:
        cfg = json.loads(raw)
        routes = json.loads(old)
        sid, account, items = cfg["store"], cfg["account"], cfg["items"]
        if sid in routes or not items or not isinstance(account,str):
            raise ValueError()
        routes[sid] = dict(profile="separate",accounts=[account])
        os.environ["SCENTPOOL_POSPAL_ROUTES"] = json.dumps(routes)
        _routes()
        target, callers = cfg["settlement"], cfg["initiators"]
        if (target not in routes or target in callers or not set(callers) <= set(routes)
                or not all(isinstance(k, str) and k and isinstance(v,list) and len(v)==2
                        and all(isinstance(x,str) and x.strip() for x in v)
                        for k,v in items.items())
                or len({v[1] for v in items.values()}) != len(items)
                or not cfg["id"] or not cfg["key"]):
            raise ValueError()
        if not re.fullmatch("[0-9a-f]{64}",cfg["audit_digest"]):
            raise ValueError()
        os.environ.update(SCENTPOOL_AUDIT_DIGEST=cfg["audit_digest"],
            SCENTPOOL_POSPAL_SEPARATE_APP_ID=cfg["id"],
            SCENTPOOL_POSPAL_SEPARATE_APP_KEY=cfg["key"],
            SCENTPOOL_ITEM_LINKS=json.dumps({account:items}),
            SCENTPOOL_SETTLEMENT=json.dumps({k:target for k in callers}))
        print("RECEIPT_EXTENSION_READY",len(items),flush=True)
    except (AppError, KeyError, TypeError, ValueError, AttributeError):
        os.environ["SCENTPOOL_POSPAL_ROUTES"] = old
        print("RECEIPT_EXTENSION_DISABLED",flush=True)


def partner(user):
    if not enabled(user):
        return ""
    target = json.loads(os.getenv("SCENTPOOL_SETTLEMENT","{}")).get(str(user["store_id"]))
    return target if target and target in _routes() and target!=str(user["store_id"]) else ""


def settlement(user, mode):
    if mode == "local":
        return user
    target = partner(user)
    if mode != "delegated" or not target:
        raise AppError("本店没有该外派结算权限。",403)
    return dict(user,store_id=int(target))


def canonical(account, uid, raw):
    links = json.loads(os.getenv("SCENTPOOL_ITEM_LINKS", "{}")).get(account)
    if links is None:
        return raw
    pair = links.get(raw)
    if not pair or pair[0] != uid:
        raise AppError("本店收银码未核准或商品已变更，请联系总部核实。",409)
    return pair[1]


def _accounts(user):
    if user.get("role") != "staff" or user.get("store_kind") != "store":
        return []
    route = _routes().get(str(user.get("store_id")))
    if not route:
        return []
    prefix, accounts = route
    if not all(_credentials(prefix)):
        raise AppError("本店银豹授权尚未配置完成，请联系管理员。", 503)
    return accounts


def requires_receipt(store_id):
    """Use server-side routes even for older clients and HQ submissions."""
    return str(store_id) in _routes()


def enabled(user):
    return bool(_accounts(user))


def gift_selection(value):
    """Validate before lookup. Canonical order also makes retries order-independent."""
    if not isinstance(value, list) or len(value) > MAX_ROWS:
        raise AppError("请重新选择赠品。")
    selected = {}
    for row in value:
        if not isinstance(row, dict) or set(row) != {"barcode", "quantity"}:
            raise AppError("赠品明细格式不正确。")
        code, qty = row["barcode"], row["quantity"]
        if not isinstance(code, str) or not code or code != code.strip() or code in selected:
            raise AppError("赠品编码无效或重复，请重新选择。")
        if type(qty) is not int or not 1 <= qty <= 999999:
            raise AppError("赠品数量必须为 1 至 999999 的整数。")
        selected[code] = qty
    return dict(sorted(selected.items()))


def add_gifts(conn, items, gifts):
    """Only the parcel totals grow. Receipt allocations remain exactly as purchased."""
    totals = {r["barcode"]: r["quantity"] for r in items}
    for barcode, quantity in gifts.items():
        if not conn.execute(
            "SELECT 1 FROM products WHERE barcode=? AND status='启用' AND category='赠品'",
            (barcode,),
        ).fetchone():
            raise AppError("赠品已停用或分类已变更，请刷新后重新选择。", 409)
        totals[barcode] = totals.get(barcode, 0) + quantity
    return [{"barcode": k, "quantity": v} for k, v in totals.items()]


def extra_note(payload):
    """Rebuild the digest only for a retry of a previously saved sample note."""
    labels = {"spray": "喷雾小样", "incense": "线香小样"}
    choices = payload.get("extras", [])
    if (
        not isinstance(choices, list)
        or len(choices) > len(labels)
        or not all(isinstance(k, str) and k in labels for k in choices)
        or len(set(choices)) != len(choices)
    ):
        raise AppError("请重新选择附加小样。")
    return (
        "附加：" + "、".join(labels[k] for k in labels if k in choices)
        if choices
        else ""
    )


def _sn(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{21}", value):
        raise AppError("单据号应为 21 位数字，请核对并修改。")
    return value


def _uid(value):
    if type(value) not in (str, int) or not re.fullmatch(r"-?[0-9]{1,24}", str(value)):
        raise AppError("银豹单据标识不完整，请联系总部核对。", 422)
    return str(value)


def _flag(value):
    if value not in (0, 1, "0", "1"):
        raise AppError("银豹单据状态不明，请稍后再查。", 422)
    return bool(int(value))


@contextmanager
def _capacity():
    # Never let the pilot occupy the whole HTTP pool during a provider outage.
    if not _slots.acquire(blocking=False):
        raise AppError("银豹正在查单，请稍后再试。", 429)
    try:
        yield
    finally:
        _slots.release()


def _query(account, key, value, deadline):
    with _lock:
        now = time.monotonic()
        while _recent and _recent[0] < now - 60:
            _recent.popleft()
        if len(_recent) >= 90:
            raise AppError("查单过于频繁，请稍后重试。", 429)
        _recent.append(now)
    timeout = min(5, deadline - time.monotonic())
    if timeout < 0.2:
        raise AppError("查单超时，请保留当前小票重试。", 503)
    profile = next(
        (prefix for prefix, names in _routes().values() if account in names), None
    )
    if profile is None:
        raise AppError("未授权此门店。", 403)
    app, secret = _credentials(profile)
    if not app or not secret:
        raise AppError("本店银豹未授权。", 503)
    rid, ts = str(uuid.uuid4()), str(int(time.time()))
    # PosPal OpenAPI v3 mandates this signature for the exact request ID and timestamp.
    signature = (
        hashlib.md5(f"{app}|{rid}|{ts}|{secret}".encode(), usedforsecurity=False)
        .hexdigest()
        .upper()
    )
    headers = {
        "Content-Type": "application/json;charset=UTF-8",
        "X-App-Id": app,
        "X-Request-Id": rid,
        "X-Timestamp": ts,
        "X-Sign": signature,
    }
    body = {
        "account": account,
        key: value,
        "needTicketItems": True,
        "needProductBarcode": True,
        "needTicketRelations": True,
        "limit": 2,
    }
    conn = http.client.HTTPSConnection("platform.pospal.cn", timeout=timeout)
    try:
        conn.request(
            "POST",
            "/openapi/v3/ticket/increment-page",
            json.dumps(body).encode(),
            headers,
        )
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError()
        raw = response.read(1048577)
        if len(raw) > 1048576:
            raise ValueError()
        result = json.loads(raw, parse_float=Decimal)
        if str(result.get("status")).lower() != "success":
            raise ValueError()
        page = result["result"]
        if not isinstance(page["list"], list) or page.get("hasMore") is not False:
            raise ValueError()
        return page["list"]
    except (
        ValueError,
        OSError,
        http.client.HTTPException,
        AttributeError,
        TypeError,
        KeyError,
    ):
        raise AppError("暂时无法读取银豹，请保留当前内容，稍后重试。", 503) from None
    finally:
        conn.close()


def _items(ticket, refund=False):
    rows = ticket.get("ticketItems")
    if not isinstance(rows, list) or not rows or len(rows) > MAX_ROWS:
        raise AppError("小票缺少明细或明细过多，请核对。", 422)
    seen = set()
    for row in rows:
        line_id = _uid(row.get("id"))
        if line_id in seen:
            raise AppError("银豹返回了重复的商品行，请核对。", 422)
        seen.add(line_id)
        if str(row.get("name", "")).strip() in FEE_NAMES:
            continue
        amount = row.get("quantity")
        if not re.fullmatch(r"-?[0-9]{1,6}(?:\.0+)?", str(amount)):
            raise AppError("小票包含非整件商品，请人工核对。", 422)
        qty = int(Decimal(str(amount)))
        code = str(row.get("productBarcode") or "").strip()
        if not code or len(code) > 100 or not qty or (not refund and qty < 0):
            raise AppError("商品编码或数量不完整，请核对小票。", 422)
        yield code, _uid(row.get("productUid")), abs(qty)


def account_ref(account):
    """Stable scope of a business till. Unrelated to the credentials used to read it."""
    return hashlib.sha256(account.encode("utf-8")).hexdigest()[:20]


def _read(accounts, sn, deadline):
    # Check both tills in one physical store, even after a hit. A duplicate must not be guessed.
    hits = [
        (name, row) for name in accounts for row in _query(name, "sn", sn, deadline)
    ]
    if len(hits) > 1:
        raise AppError("本店有多张相同单据号的小票，请联系主管核对。", 409)
    results = [row for _, row in hits]
    if not results:
        raise AppError(
            "暂未查到这张小票，请确认门店和流水号，或稍后重试。",
            404,
            {"not_synced": True},
        )
    if len(results) != 1 or results[0].get("sn") != sn:
        raise AppError("流水号未唯一匹配，不能自动录单。", 409)
    account, sale = hits[0]
    uid = _uid(sale.get("uid"))
    if _flag(sale.get("reversed")) or _flag(sale.get("refund")):
        raise AppError("这是作废单或退货单，请扫有效销售小票。", 422)
    lines = {}
    for code, product, qty in _items(sale):
        code = canonical(account, product, code)
        item = lines.setdefault(
            code,
            {"barcode": code, "product_uid": product, "purchased": 0, "refunded": 0},
        )
        if item["product_uid"] != product:
            raise AppError("同一个条码指向多个商品，请联系总部核对。", 422)
        item["purchased"] += qty
    refs = sale.get("refundTicketUids")
    if refs is None:
        refs = []
    if (
        not isinstance(refs, list)
        or len(refs) > 8
        or len({_uid(r) for r in refs}) != len(refs)
    ):
        raise AppError("退货记录需人工核对。", 422)
    for ref in refs:
        matches = _query(account, "uid", int(ref), deadline)
        if len(matches) != 1:
            raise AppError("未查到关联退货单，请稍后重试。", 422)
        ret = matches[0]
        if (
            _uid(ret.get("uid")) != str(ref)
            or _uid(ret.get("originalTicketUid")) != uid
            or not _flag(ret.get("refund"))
        ):
            raise AppError("退货单与原销售单不符，请核对。", 422)
        if _flag(ret.get("reversed")):
            continue
        for code, product, qty in _items(ret, refund=True):
            code = canonical(account, product, code)
            if code not in lines or lines[code]["product_uid"] != product:
                raise AppError("退货商品与原单不符，请核对。", 422)
            lines[code]["refunded"] += qty
    if not lines:
        raise AppError("小票中没有可寄商品，运费等费用已排除。", 422)
    ticket = {"sn": sn, "uid": uid, "lines": list(lines.values())}
    if len(accounts) > 1:
        ticket["source"] = account_ref(account)
    return account, ticket


def read_tickets(user, numbers):
    if not enabled(user):
        raise AppError("当前账号未开通扫码录单。", 403)
    if not 1 <= len(numbers) <= MAX_RECEIPTS or len(set(map(_sn, numbers))) != len(
        numbers
    ):
        raise AppError("同张小票不能重复添加，一次最多合寄 8 张。")
    accounts = _accounts(user)
    with _capacity():
        deadline = time.monotonic() + 18
        try:
            matches = [_read(accounts, number, deadline) for number in numbers]
        except (ValueError, TypeError, KeyError, AttributeError, ArithmeticError):
            raise AppError("银豹小票数据不完整，请核对。", 422) from None
    if len({(name, t["uid"]) for name, t in matches}) != len(matches):
        raise AppError("同张销售单不能重复寄送。", 409)
    return matches


def verify_number(user, number):
    if not enabled(user):
        raise AppError("本店未配置银豹查单。", 403)
    try:
        read_tickets(user, [number])
    except AppError as error:
        if error.details.get("not_synced"):
            raise AppError(
                "未在本店查到这个销售单据号，可能输入有误。请修改后重查，刚收银可稍后重试。",
                422,
            ) from None
        raise


def available(conn, store_id, account, ticket):
    # The same till can settle for another shop. Never expose another store's orders.
    owner = next((k for k,(_,tills) in _routes().items() if account in tills),str(store_id))
    if not conn.execute("SELECT 1 FROM stores WHERE id=? AND active=1 AND kind='store'", (owner,)).fetchone():
        raise AppError("收银门店已停用。",409)
    # Snapshot all existing reservations including parcels awaiting printing, across dates.
    rows = conn.execute(
        """SELECT a.*,s.store_id,s.business_id FROM receipt_allocations a
        JOIN shipments s ON s.id=a.shipment_id
        WHERE a.account=? AND (a.ticket_uid=? OR a.sn=?)""",
        (account, ticket["uid"], ticket["sn"]),
    ).fetchall()
    candidates = {int(store_id),int(owner)}
    candidates.update(int(k) for k,v in json.loads(os.getenv("SCENTPOOL_SETTLEMENT","{}")).items()
                      if str(v)==owner)
    marks = ",".join("?" for _ in candidates)
    if conn.execute(
        f"""SELECT 1 FROM shipments WHERE store_id IN ({marks})
           AND trim(store_order_no, ' :：')=? LIMIT 1""",
        (*candidates, ticket["sn"]),
    ).fetchone():
        raise AppError("已有使用该流水号的人工订单，请先核对原订单。", 409)
    lines = {i["barcode"]: dict(i, allocated=0) for i in ticket["lines"]}
    for row in rows:
        item = lines.get(row["barcode"])
        if (
            row["store_id"] != store_id
            or row["ticket_uid"] != ticket["uid"]
            or row["sn"] != ticket["sn"]
            or not item
            or item["product_uid"] != row["product_uid"]
        ):
            raise AppError("小票与历史寄件不一致，请联系总部核对。", 409)
        item["allocated"] += row["quantity"]
    for code, item in lines.items():
        match = conn.execute(
            "SELECT name FROM products WHERE barcode=? AND status='启用'", (code,)
        ).fetchone()
        if not match:
            raise AppError(
                f"收银码 {code} 未匹配到启用的快递商品，请联系总部核对。", 422
            )
        remaining = item["purchased"] - item["refunded"] - item["allocated"]
        if remaining < 0:
            raise AppError("退货后已寄数量超过可寄数量，请联系总部核对。", 409)
        item.update(name=match["name"], available=remaining)
    return {
        **ticket,
        "lines": list(lines.values()),
        "previous": list(dict.fromkeys(r["business_id"] for r in rows)),
    }


def lookup(db, user, payload):
    if not isinstance(payload, dict) or set(payload) - {"sn","settlement"} or "sn" not in payload:
        raise AppError("请提供小票流水号。")
    if not enabled(user):
        raise AppError("当前账号未开通扫码录单。", 403)
    with db.connect_readonly() as check:
        if not check.execute(
            "SELECT 1 FROM stores WHERE id=? AND active=1 AND kind='store'",
            (user["store_id"],),
        ).fetchone():
            raise AppError("门店已停用。", 403)
    till = settlement(user, payload.get("settlement","local"))
    [(account, ticket)] = read_tickets(till, [payload["sn"]])
    with db.connect_readonly() as conn:
        return available(conn, user["store_id"], account, ticket)


def prepare(user, receipts):
    if not isinstance(receipts, list) or not all(isinstance(r, dict) for r in receipts):
        raise AppError("请重新扫描小票。")
    return read_tickets(user, [r.get("sn") for r in receipts])


def allocate(conn, store_id, receipts, prepared):
    """Recompute in the shipment's BEGIN IMMEDIATE, after the idempotency check."""
    allocations, totals, identities = [], Counter(), {}
    for request, (account, ticket) in zip(receipts, prepared, strict=True):
        fresh = available(conn, store_id, account, ticket)
        selected = request.get("lines")
        if (
            request.get("uid") != fresh["uid"]
            or request.get("source") != fresh.get("source")
            or not isinstance(selected, list)
            or len(selected) != len(fresh["lines"])
            or not all(isinstance(i, dict) for i in selected)
        ):
            raise AppError("小票明细已变化，请移除后重扫。", 409)
        before = len(allocations)
        for line, row in zip(selected, fresh["lines"]):
            if any(
                line.get(k) != row[k]
                for k in (
                    "barcode",
                    "product_uid",
                    "purchased",
                    "refunded",
                    "allocated",
                )
            ):
                raise AppError("退货或已分配数量发生变化，请移除该票后重扫。", 409)
            qty = line.get("quantity")
            if type(qty) is not int or not 0 <= qty <= row["available"]:
                raise AppError("本次邮寄数量超出可寄范围。")
            if qty:
                if (
                    identities.setdefault((account, row["barcode"]), row["product_uid"])
                    != row["product_uid"]
                ):
                    raise AppError("不同小票的同码商品身份不一致，请核对。", 409)
                allocations.append(
                    (
                        account,
                        ticket["uid"],
                        ticket["sn"],
                        row["product_uid"],
                        row["barcode"],
                        row["purchased"],
                        row["refunded"],
                        qty,
                    )
                )
                totals[row["barcode"]] += qty
        if len(allocations) == before:
            raise AppError("每张小票至少寄一件，不寄的小票请移除。")
    return [{"barcode": k, "quantity": v} for k, v in totals.items()], allocations


def record(conn, shipment_id, rows):
    conn.executemany(
        """INSERT INTO receipt_allocations
        (shipment_id,account,ticket_uid,sn,product_uid,barcode,purchased,refunded,quantity)
        VALUES (?,?,?,?,?,?,?,?,?)""",
        [(shipment_id, *r) for r in rows],
    )


def parcels(conn, rows, gifts, extra, primary):
    """Partition one locked reservation. Additional addresses take from the first."""
    from database import re_phone_ok
    if not isinstance(extra, list) or len(extra)>9:
        raise AppError("每次支持 1 至 10 个地址。")
    left = [list(row) for row in rows]
    rest = Counter(gifts)
    output = []
    def parcel(contact,selected,bonus,remark=None):
        qty = Counter()
        for row in selected:
            qty[row[4]] += row[-1]
        if not qty:
            raise AppError("每个地址至少分配一件小票商品。")
        items = [{"barcode":k,"quantity":v} for k,v in qty.items()]
        return contact,add_gifts(conn,items,bonus),selected,remark
    required = {"recipient_name","address","phone","items","gifts"}
    for index,part in enumerate(extra,2):
        if (not isinstance(part,dict) or set(part) not in (required, required | {"remark"})
                or not all(isinstance(part[k],str) for k in ("recipient_name","phone","address"))):
            raise AppError("请检查拆分地址与商品。")
        name,phone,address = (part[k].strip() for k in ("recipient_name","phone","address"))
        if not (0<len(name)<=100 and 0<len(phone)<=80 and re_phone_ok(phone) and 0<len(address)<=1000):
            raise AppError(f"请检查地址 {index} 的收件人、电话和地址。")
        # Old open forms omitted this key and shared one note. Explicit blank means no note.
        note = None
        if "remark" in part:
            if not isinstance(part["remark"],str) or len(part["remark"].strip()) > 500:
                raise AppError(f"地址 {index} 的备注请填写 500 字以内的文字。")
            note = part["remark"].strip()
        bonus = gift_selection(part["gifts"])
        for code,qty in bonus.items():
            if qty>rest[code]:
                raise AppError("分配的赠品超过已选数量。",409)
            rest[code]-=qty
        selected=[]
        for code,qty in gift_selection(part["items"]).items():
            for row in left:
                if row[4]==code and row[-1] and qty:
                    take=min(qty,row[-1])
                    row[-1]-=take
                    qty-=take
                    selected.append((*row[:-1],take))
            if qty:
                raise AppError("拆分数量超过本次邮寄，请核对各地址。",409)
        output.append(parcel((name,phone,address), selected, bonus, note))
    first=parcel(primary,[tuple(r) for r in left if r[-1]],+rest)
    return [first,*output]
