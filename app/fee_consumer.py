"""Independent worker: consume only FunCut's dedicated copy queue; never bind/create."""
import logging
import os
import signal
import threading
import time

from . import fee_ledger

QUEUE = 'funcut_cost_8_136_41_163_zhangshi'
EXCHANGE = 'phoenix_estimate_price_exchange'
STOP = threading.Event()
log = logging.getLogger('clipflow.fees')


def on_message(channel, method, properties, body):
    fee_ledger.ingest(body)
    # The commit finished. Only our copy is acknowledged, including unmatched copies.
    channel.basic_ack(delivery_tag=method.delivery_tag)


def consume(connection):
    channel = connection.channel()
    channel.exchange_declare(exchange=EXCHANGE, passive=True)
    channel.queue_declare(queue=QUEUE, passive=True)
    channel.basic_qos(prefetch_count=10)
    channel.basic_consume(queue=QUEUE, on_message_callback=on_message, auto_ack=False)
    while not STOP.is_set() and connection.is_open:
        connection.process_data_events(time_limit=1)
        if time.monotonic() >= consume.next_refresh:
            fee_ledger.sync_links()
            fee_ledger.health('connected')
            consume.next_refresh = time.monotonic()+15


consume.next_refresh = 0


def run():
    import pika
    # Separate process and credentials; web startup never connects to MQ.
    username = os.environ['FUNCUT_FEE_MQ_USER']
    password = os.environ['FUNCUT_FEE_MQ_PASSWORD']
    fee_ledger.sync_links()
    while not STOP.is_set():
        connection = None
        try:
            fee_ledger.health('connecting')
            connection = pika.BlockingConnection(pika.ConnectionParameters(
                host='47.110.35.169', port=5672, virtual_host='/',
                credentials=pika.PlainCredentials(username,password), heartbeat=30,
                socket_timeout=10, stack_timeout=20, blocked_connection_timeout=15,
                connection_attempts=1))
            consume.next_refresh = 0
            consume(connection)
        except Exception as exc:
            log.warning('Fee receiver disconnected: %s',type(exc).__name__)
            fee_ledger.health('connection_error')
        finally:
            if connection is not None and connection.is_open:
                try:
                    connection.close()
                except Exception:
                    log.warning('Fee connection close failed')
        if not STOP.is_set():
            STOP.wait(10)
    fee_ledger.health('stopped')


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    signal.signal(signal.SIGTERM,lambda *_:STOP.set())
    signal.signal(signal.SIGINT,lambda *_:STOP.set())
    run()
