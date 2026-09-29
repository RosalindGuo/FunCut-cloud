import json
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app import call_records, fee_consumer as consumer, fee_ledger as ledger


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(ledger.settings, 'storage_dir', str(tmp_path))
    consumer.STOP.clear()
    yield
    consumer.STOP.clear()


def record(job='our-job', task='PGG-own'):
    with call_records.stage_context(job,'safety_audit',ledger.settings.jobs_root/job):
        call_records._append({'event':'response','task_ids':[task], 'pgg_status':'recorded',
                              'attempt_id':'a', 'kind':'submit'})


def message(task='PGG-own', price='0.10', **extra):
    return json.dumps({'task_id':task,'estimate_price':price,**extra}).encode()


def test_fee_arriving_before_record_is_later_matched_and_deduplicated():
    assert ledger.ingest(message()) == 'stored'
    assert ledger.status()['unmatched_count'] == 1
    record()
    assert ledger.ingest(message(price='0.100')) == 'duplicate'
    summary=ledger.summary('our-job')
    assert summary['received_pgg_count'] == 1
    assert summary['totals'] == [{'raw_amount':'0.10','currency':None,'unit':None}]
    assert summary['status'] == 'received_for_known_ids'


def test_other_business_extra_cannot_claim_our_job():
    record()
    ledger.ingest(message(task='PGG-foreign',extra_json={'funcut_job_id':'our-job','private':'not retained'}))
    summary=ledger.summary('our-job')
    assert summary['totals'] == []
    assert summary['missing_task_ids'] == ['PGG-own']
    with ledger.database() as conn:
        assert 'private' not in str(list(conn.execute('SELECT * FROM fees')))


def test_conflicting_price_excluded_from_total():
    record()
    ledger.ingest(message())
    assert ledger.ingest(message(price='0.20')) == 'conflict'
    summary=ledger.summary('our-job')
    assert summary['status'] == 'conflict'
    assert summary['totals'] == []


@pytest.mark.parametrize('price', [None,True,'NaN','Infinity','-1','1e999999'])
def test_invalid_amount_not_counted(price):
    assert ledger.ingest(message(price=price)) == 'rejected'
    assert ledger.status()['counts']['rejected'] == 1


def test_ack_only_after_commit_and_no_ack_on_storage_failure(monkeypatch):
    channel=Mock();method=SimpleNamespace(delivery_tag=7)
    def check_ack(**kw):
        with ledger.database() as conn:
            assert conn.execute('SELECT COUNT(*) FROM fees').fetchone()[0] == 1
    channel.basic_ack.side_effect=check_ack
    consumer.on_message(channel,method,None,message())
    channel.basic_ack.assert_called_once_with(delivery_tag=7)
    monkeypatch.setattr(ledger,'ingest',Mock(side_effect=sqlite3.OperationalError('disk full')))
    channel.reset_mock()
    with pytest.raises(sqlite3.OperationalError):
        consumer.on_message(channel,method,None,message())
    channel.basic_ack.assert_not_called()


def test_subscription_only_reads_dedicated_queue():
    connection=Mock(is_open=True);channel=connection.channel.return_value
    connection.process_data_events.side_effect=lambda **kw:consumer.STOP.set()
    consumer.consume(connection)
    channel.queue_declare.assert_called_once_with(queue=consumer.QUEUE,passive=True)
    channel.queue_bind.assert_not_called()
    channel.queue_delete.assert_not_called()
    assert channel.basic_consume.call_args.kwargs['auto_ack'] is False
    assert channel.basic_consume.call_args.kwargs['queue']==consumer.QUEUE


def test_reconnect_after_connection_failure(monkeypatch):
    import pika
    monkeypatch.setenv('FUNCUT_FEE_MQ_USER','test')
    monkeypatch.setenv('FUNCUT_FEE_MQ_PASSWORD','test')
    connection=Mock(is_open=True)
    factory=Mock(side_effect=[RuntimeError('network'),connection])
    monkeypatch.setattr(pika,'BlockingConnection',factory)
    monkeypatch.setattr(consumer.STOP,'wait',lambda _:False)
    def stop_after_connect(conn):
        assert conn is connection
        consumer.STOP.set()
    monkeypatch.setattr(consumer,'consume',stop_after_connect)
    consumer.run()
    assert factory.call_count==2
    connection.close.assert_called_once()


def test_units_separated_and_zero_is_valid():
    record(task='PGG-one');record(task='PGG-two')
    ledger.ingest(message(task='PGG-one',price='0',currency='CNY',unit='yuan'))
    ledger.ingest(message(task='PGG-two',price='10',currency='CNY',unit='fen'))
    totals=ledger.summary('our-job')['totals']
    assert len(totals)==2
    assert {v['unit'] for v in totals}=={'yuan','fen'}


def test_expiry_only_deletes_unmatched():
    record();ledger.ingest(message());ledger.ingest(message(task='PGG-foreign'))
    with ledger.database() as conn:
        conn.execute('UPDATE fees SET received=?',(time.time()-8*86400,))
    ledger.sync_links()
    with ledger.database() as conn:
        assert [r[0] for r in conn.execute('SELECT task_id FROM fees')]==['PGG-own']


def test_permissions(monkeypatch):
    from fastapi import HTTPException
    from app import main
    monkeypatch.setattr(main.jobstore,'load',lambda _: {'id':'our-job'})
    with pytest.raises(HTTPException) as caught:
        main.admin_zhuque_fees('our-job',SimpleNamespace(role='user'))
    assert caught.value.status_code==403
    with pytest.raises(HTTPException):
        main.admin_zhuque_fee_status(SimpleNamespace(role='user'))
    assert main.admin_zhuque_fees('our-job',SimpleNamespace(role='admin'))['status']=='untracked'
