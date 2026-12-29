"""Wake the push worker after commit. Delivery rows remain the durable queue."""
import logging
from functools import partial

from django.db import close_old_connections, connection, connections, transaction
from django.utils import timezone

log = logging.getLogger(__name__)
CHANNEL = "ramjicart_push_ready"


def _publish(dispatch):
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_notify(%s, %s)", [CHANNEL, "dispatch" if dispatch else "order"])


def wake_after_commit(dispatch=False):
    if connection.vendor == "postgresql":
        # A lost hint must never roll back checkout or suppress the fallback sweep.
        transaction.on_commit(partial(_publish, dispatch), robust=True)


def flush_orders(dispatch):
    from .jobs import nearby_orders
    from .push import send_pending

    close_old_connections()
    try:
        if dispatch:
            nearby_orders(timezone.now())
    finally:
        try:
            while send_pending(timezone.now(), orders_only=True):
                pass
        finally:
            close_old_connections()


def listen(stop):
    import psycopg
    from orders.streaming import _postgres_connection_info

    while not stop.is_set():
        try:
            with psycopg.connect(_postgres_connection_info(), autocommit=True,
                                 application_name="ramjicart-push", connect_timeout=5) as listener:
                listener.execute("LISTEN " + CHANNEL)
                # Close the gap between starting/reconnecting and LISTEN becoming active.
                flush_orders(True)
                log.info("Order push listener ready")
                for event in listener.notifies():
                    if stop.is_set():
                        return
                    flush_orders(event.payload == "dispatch")
        except Exception:
            log.exception("Order listener interrupted. Scheduled sweep remains active.")
            connections.close_all()
            stop.wait(5)
