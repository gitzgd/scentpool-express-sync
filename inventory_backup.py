"""One-time production safeguard for the inventory plan migration."""
import gzip
import hashlib
import json
import shutil
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

TABLES = ('shipments', 'shipment_items', 'return_orders', 'return_items', 'products', 'stores',
          'inventory_dispatches', 'inventory_handoffs', 'inventory_events')


def checksum(stream):
    result = hashlib.sha256()
    for chunk in iter(lambda: stream.read(262144), b''):
        result.update(chunk)
    return result.hexdigest()


def counts(conn):
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return {name: conn.execute(f'SELECT count(*) FROM {name}').fetchone()[0] for name in TABLES if name in tables}


def before_plans(db):
    return before_table(db, 'inventory_plans', 'plans')


def before_receipts(db):
    return before_table(db, 'receipt_allocations', 'receipts')


def before_table(db, table, scope):
    path = Path(db.path)
    if not path.exists() or not path.stat().st_size:
        return None
    with db.connect_readonly() as source:
        if source.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            return None
    # Compress off the persistent volume first; no customer data in logs.
    with tempfile.TemporaryDirectory(prefix=scope+'-') as tmp:
        snapshot = db.backup_to(Path(tmp) / 'copy.db')  # SQLite online backup + integrity_check
        with closing(sqlite3.connect(snapshot.as_uri() + '?mode=ro&immutable=1', uri=True)) as conn:
            baseline = counts(conn)
        compressed = Path(tmp) / ('before-'+scope+'.db.gz')
        with snapshot.open('rb') as inp, gzip.open(compressed, 'wb', compresslevel=1) as out:
            shutil.copyfileobj(inp, out, length=262144)
        if shutil.disk_usage(path.parent).free < compressed.stat().st_size + 32 * 1024 * 1024:
            raise RuntimeError('快递库备份空间不足，停止迁移。')
        folder = Path(tempfile.mkdtemp(prefix='before-'+scope+'-', dir=path.parent))
        target = folder / compressed.name
        with target.open('xb') as out, compressed.open('rb') as inp:
            target.chmod(0o600)
            shutil.copyfileobj(inp, out)
        with snapshot.open('rb') as inp, gzip.open(target, 'rb') as copy:
            expected = checksum(inp)
            if expected != checksum(copy):
                raise RuntimeError('快递库备份回读未通过，停止迁移。')
        record = dict(backup=str(target), integrity='ok', sha256=expected, bytes=target.stat().st_size,
                      source_bytes=snapshot.stat().st_size, rows=baseline)
        (folder / 'verified.json').write_text(json.dumps(record))
        print('INVENTORY_PLAN_BACKUP' if scope=='plans' else 'RECEIPT_BACKUP', json.dumps(record), flush=True)
        return baseline


def verify_counts(db, baseline):
    if baseline is None:
        return
    with db.connect_readonly() as conn:
        current = counts(conn)
    if any(current.get(table, -1) < n for table, n in baseline.items()):
        raise RuntimeError('升级后业务表数量异常，停止启动。')
    print('INVENTORY_PLAN_COUNTS_OK', json.dumps(current), flush=True)
