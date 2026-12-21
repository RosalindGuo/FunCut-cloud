"""Public phone proof, automatic activation and first-credit invariants, without I/O."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import os
from pathlib import Path
import shutil
import sqlite3
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from fastapi.testclient import TestClient
from app import auth,credits,main,payments,phone_auth,sms_client


class OpenPhoneRegistrationTests(unittest.TestCase):
    phone='13900000001'
    code='001234'

    def setUp(self):
        self.stack=ExitStack();self.addCleanup(self.stack.close)
        self.base=Path(__file__).resolve().parents[1]/'.test-tmp'/'open-phone-registration'
        self.root=self.base/uuid4().hex;self.root.mkdir(parents=True)
        self.addCleanup(self.cleanup)
        self.db=self.root/'clipflow.db'
        for target,name,value in [(auth.settings,'storage_dir',str(self.root)),(main.settings,'port',8000),
                (main.settings.sms,'enabled',True),(auth,'DB_PATH',self.db),(credits,'DB_PATH',self.db)]:
            self.stack.enter_context(patch.object(target,name,value))
        self.stack.enter_context(patch.dict(os.environ,{'FUNCUT_PHONE_REGISTRATION_REVIEW_REQUIRED':'0'}))
        self.clock=self.stack.enter_context(patch.object(phone_auth.time,'time',return_value=2_000_000_000))
        self.stack.enter_context(patch.object(sms_client,'configured',return_value=True))
        self.send=self.stack.enter_context(patch.object(sms_client,'send_code',return_value=None))
        def verify(phone,code):
            if code!=self.code:raise sms_client.SMSCodeRejected()
        self.verify=self.stack.enter_context(patch.object(sms_client,'verify_code',side_effect=verify))
        self.stack.enter_context(patch('requests.sessions.Session.request',side_effect=AssertionError('No external HTTP')))
        phone_auth.init_db();credits.init_db();payments.init_db()
        self.client=TestClient(main.app,base_url='https://funcut.example.test',raise_server_exceptions=False)
        self.addCleanup(self.client.close)

    def cleanup(self):
        assert self.root.resolve().parent==self.base.resolve()
        shutil.rmtree(self.root)

    def rows(self,sql,args=()):
        with auth._connect() as conn:return [dict(row) for row in conn.execute(sql,args)]

    def request_code(self):
        r=self.client.post('/api/auth/phone/code',json={'phone':self.phone})
        self.assertEqual(r.status_code,200,r.text)
        self.assertNotIn('test_code',r.json())
        return r

    def login(self,code=None):
        return self.client.post('/api/auth/phone/login',json={'phone':self.phone,'code':code or self.code})

    def seed(self,status='pending',email='phone-existing@phone.clipflow.invalid'):
        with auth._connect() as conn:
            return conn.execute("INSERT INTO users(email,password_hash,role,status,phone) VALUES (?,'phone_only$disabled','user',?,?)",
                                (email,status,'+86'+self.phone)).lastrowid

    def test_public_verified_registration_is_active_and_has_session_and_one_trial(self):
        status=self.client.get('/api/auth/phone/status').json()
        self.assertFalse(status['registration_review_required']);self.assertFalse(status['test_mode'])
        self.request_code();r=self.login()
        self.assertEqual(r.status_code,200,r.text)
        self.assertFalse(r.json().get('registration_pending',False))
        self.assertEqual((r.json()['user']['status'],r.json()['user']['role']),('active','user'))
        self.assertEqual(r.json()['credits']['balance'],30)
        self.assertIn('set-cookie',r.headers)
        self.assertEqual(self.client.get('/api/auth/me').status_code,200)
        self.assertEqual(len(self.rows('SELECT * FROM credit_transactions')),1)
        self.assertEqual(self.rows('SELECT * FROM user_reviews'),[])

    def test_pending_account_needs_fresh_successful_proof(self):
        user_id=self.seed()
        self.client.get('/api/auth/phone/status');self.request_code()
        self.assertEqual(self.rows('SELECT status FROM users'),[{'status':'pending'}])
        self.assertEqual(self.login('999999').status_code,400)
        self.assertEqual(self.rows('SELECT status FROM users'),[{'status':'pending'}])
        self.assertEqual(self.rows('SELECT * FROM credit_accounts'),[])
        r=self.login();self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(r.json()['user']['id'],user_id)
        self.assertEqual(r.json()['user']['status'],'active')
        self.assertEqual(r.json()['credits']['balance'],30)

    def test_existing_active_balances_and_trial_are_not_backfilled(self):
        user_id=self.seed('active');credits.ensure_account(user_id)
        with auth._connect() as conn:conn.execute('UPDATE credit_accounts SET balance=91,frozen=7 WHERE user_id=?',(user_id,))
        before=self.rows('SELECT * FROM credit_accounts')
        self.request_code();r=self.login();self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(self.rows('SELECT * FROM credit_accounts'),before)
        self.assertEqual(self.rows('SELECT * FROM credit_transactions'),[])

    def test_repeated_and_concurrent_proofs_grant_only_once(self):
        self.request_code()
        def attempt(_):
            try:return phone_auth.verify_login(self.phone,self.code)
            except HTTPException:return None
        with ThreadPoolExecutor(max_workers=4) as pool:results=list(pool.map(attempt,range(4)))
        self.assertEqual(sum(result is not None for result in results),1)
        self.assertEqual(len(self.rows('SELECT * FROM users')),1)
        self.assertEqual(len(self.rows('SELECT * FROM credit_transactions')),1)
        self.clock.return_value+=61;self.request_code();r=self.login()
        self.assertEqual(r.status_code,200,r.text);self.assertEqual(r.json()['credits']['balance'],30)
        self.assertEqual(len(self.rows('SELECT * FROM credit_transactions')),1)

    def test_blocked_account_is_never_activated_even_if_challenge_was_issued(self):
        user_id=self.seed();self.request_code()
        for status,expected in [('rejected',403),('disabled',401),('deleted',401)]:
            with auth._connect() as conn:conn.execute('UPDATE users SET status=? WHERE id=?',(status,user_id))
            self.assertEqual(self.login().status_code,expected)
            self.assertEqual(self.rows('SELECT status FROM users'),[{'status':status}])
        self.verify.assert_not_called()
        self.assertEqual(self.rows('SELECT * FROM credit_accounts'),[])
        self.assertEqual(self.rows('SELECT * FROM sessions'),[])

    def test_expired_proof_and_failed_credit_ledger_cannot_activate(self):
        self.seed();self.request_code();self.clock.return_value+=301
        self.assertEqual(self.login().status_code,400)
        self.assertEqual(self.rows('SELECT status FROM users'),[{'status':'pending'}])
        self.request_code()
        with auth._connect() as conn:
            conn.execute("CREATE TRIGGER reject_trial BEFORE INSERT ON credit_transactions BEGIN SELECT RAISE(ABORT,'fixture'); END")
        self.assertEqual(self.login().status_code,500)
        self.assertEqual(self.rows('SELECT status FROM users'),[{'status':'pending'}])
        self.assertEqual(self.rows('SELECT * FROM credit_accounts'),[])
        self.assertEqual(self.rows('SELECT * FROM credit_transactions'),[])
        self.assertEqual(self.rows('SELECT * FROM sessions'),[])
        self.assertEqual(self.rows('SELECT state FROM phone_sms_challenges'),[{'state':'uncertain'}])
        verified_calls=self.verify.call_count
        self.assertNotEqual(self.login().status_code,200)
        self.assertEqual(self.verify.call_count,verified_calls)

    def test_server_can_restore_review_without_phone_side_effects(self):
        with patch.dict(os.environ,{'FUNCUT_PHONE_REGISTRATION_REVIEW_REQUIRED':'1'}):
            self.request_code();r=self.login()
            self.assertTrue(r.json()['registration_pending'])
            self.assertNotIn('set-cookie',r.headers)
            self.assertEqual(self.rows('SELECT * FROM credit_accounts'),[])
        for value in ['','false','no','False',' 0']:
            with patch.dict(os.environ,{'FUNCUT_PHONE_REGISTRATION_REVIEW_REQUIRED':value}):
                self.assertTrue(phone_auth.registration_review_required())

    def test_removed_email_and_cross_site_requests_cannot_authenticate(self):
        for endpoint in ('register', 'login', 'reset-password'):
            r=self.client.post('/api/auth/'+endpoint,data={'email':'admin@example.test','password':'fixture-password'})
            self.assertEqual(r.status_code,404,r.text)
            self.assertNotIn('set-cookie',r.headers)
        self.assertEqual(self.rows('SELECT * FROM users'),[])
        r=self.client.post('/api/auth/phone/login',json={'phone':self.phone,'code':self.code},headers={'Origin':'https://untrusted.example'})
        self.assertEqual(r.status_code,403)
        self.verify.assert_not_called()
        self.assertEqual(self.rows('SELECT * FROM sessions'),[])
