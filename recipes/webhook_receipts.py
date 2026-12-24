"""Example for a SQLite webhook receiver. Call after authentication and validation."""
from hashlib import sha256
import time


def apply_once(db, destination, key, body, write):
    """Commit the receipt and local changes atomically. Return False on a replay.

    Pass a trusted destination identifier, the Idempotency-Key header, original
    request bytes, and a callback that writes using this connection. The callback
    must not commit or perform external side effects. Use a transaction outbox
    instead when delivering to an external service.
    """
    if not destination or not key or len(key) > 512:
        raise ValueError("missing destination or invalid key")
    digest = sha256(body).digest()
    identity = sha256(key.encode()).digest()
    if db.in_transaction:
        raise ValueError("use a connection outside a transaction")
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS webhook_receipts (
            destination TEXT, identity BLOB, digest BLOB, received INTEGER,
            PRIMARY KEY(destination, identity))""")
        old = db.execute("SELECT digest FROM webhook_receipts WHERE destination=? AND identity=?",
                         (destination, identity)).fetchone()
        if old:
            if old[0] != digest:
                raise ValueError("delivery key reused with different content")
            return False
        write(db)
        db.execute("INSERT INTO webhook_receipts VALUES(?,?,?,?)",
                   (destination, identity, digest, int(time.time())))
    return True
