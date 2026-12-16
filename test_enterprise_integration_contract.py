import base64
import csv
import io
import json
import os
import tempfile
import time
import unittest
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

from cryptography.fernet import Fernet
from flask import Flask

import app as app_module
from modules import api_auth
from modules import crm_config as crm_config_module
from modules.crm_adapter import (
    INTEGRATION_CONTRACT_VERSION,
    build_crm_response,
    build_segregated_crm_response,
)
from modules.email_tracker import EmailTracker
from modules.job_tracker import JobTracker
from modules.lead_manager import LeadManager
from modules.webhook_log_manager import WebhookLogManager


class DummyTracker:
    def track_emails(self, emails, results, meta, source_rows=None):
        return None


class DummyStateManager:
    def __init__(self, items_name, items=None, persisted_count=None):
        setattr(self, items_name, items or {})
        self._persisted_count = persisted_count

    def count_jobs(self):
        return self._persisted_count if self._persisted_count is not None else len(getattr(self, 'jobs', {}))

    def count_configs(self):
        return self._persisted_count if self._persisted_count is not None else len(getattr(self, 'configs', {}))

    def count_uploads(self):
        return self._persisted_count if self._persisted_count is not None else len(getattr(self, 'uploads', {}))


class DummyOutboundWorker:
    def __init__(self, status=None):
        self._status = status or {
            'started': False,
            'configured_workers': 1,
            'alive_workers': 0,
            'queue_size': 0,
            'queue_capacity': 500,
        }

    def get_status(self):
        return dict(self._status)


class DummyValidationWorker(DummyOutboundWorker):
    pass


class FakeRuntimeStateCursor:
    def __init__(self, store):
        self.store = store
        self._results = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, query, params=None):
        normalized = ' '.join(query.strip().split()).lower()
        params = params or ()

        if normalized.startswith('create table if not exists'):
            table_name = normalized.split('create table if not exists ', 1)[1].split(' ', 1)[0]
            self.store.setdefault(table_name, {})
            self._results = []
            return

        if normalized.startswith('insert into'):
            table_name = normalized.split('insert into ', 1)[1].split(' ', 1)[0]
            table = self.store.setdefault(table_name, {})
            if 'key_hash' in normalized:
                key_id, key_hash, key_data = params
                table[key_id] = {'key_hash': key_hash, 'key_data': key_data}
            elif 'state_data' in normalized:
                state_key, state_data = params
                table[state_key] = {'state_data': state_data}
            elif 'upload_data' in normalized:
                upload_id, upload_data = params
                table[upload_id] = {'upload_data': upload_data}
            elif 'config_data' in normalized:
                crm_id, config_data = params
                table[crm_id] = {'config_data': config_data}
            else:
                job_id, job_data = params
                table[job_id] = {'job_data': job_data}
            self._results = []
            return

        if normalized.startswith('delete from'):
            table_name = normalized.split('delete from ', 1)[1].split(' ', 1)[0]
            table = self.store.get(table_name, {})
            if 'where crm_id = %s' in normalized:
                crm_id = params[0]
                table.pop(crm_id, None)
            self._results = []
            return

        if normalized.startswith('select key_id, key_hash, key_data from'):
            table_name = normalized.split('select key_id, key_hash, key_data from ', 1)[1].split(' ', 1)[0]
            table = self.store.setdefault(table_name, {})
            row = None
            if 'where key_hash = %s' in normalized:
                target_hash = params[0]
                for key_id, record in table.items():
                    if record.get('key_hash') == target_hash:
                        row = (key_id, record.get('key_hash'), record.get('key_data'))
                        break
            elif 'where key_id = %s' in normalized:
                key_id = params[0]
                record = table.get(key_id)
                if record:
                    row = (key_id, record.get('key_hash'), record.get('key_data'))
            else:
                raise AssertionError(f'Unsupported query: {query}')

            self._results = [row] if row else []
            return

        if normalized.startswith('select key_id, key_data from'):
            table_name = normalized.split('select key_id, key_data from ', 1)[1].split(' ', 1)[0]
            table = self.store.setdefault(table_name, {})
            self._results = [
                (key_id, record.get('key_data'))
                for key_id, record in table.items()
            ]
            return

        if normalized.startswith('select count(*) from'):
            table_name = normalized.split('select count(*) from ', 1)[1].split(' ', 1)[0].rstrip(';')
            table = self.store.setdefault(table_name, {})
            self._results = [(len(table),)]
            return

        if normalized.startswith('select job_data from'):
            table_name = normalized.split('select job_data from ', 1)[1].split(' ', 1)[0]
            table = self.store.setdefault(table_name, {})
            if 'where job_id = %s' in normalized:
                job_id = params[0]
                record = table.get(job_id)
                self._results = [(record.get('job_data'),)] if record else []
            else:
                self._results = [(record.get('job_data'),) for record in table.values()]
            return

        if normalized.startswith('select state_data from'):
            table_name = normalized.split('select state_data from ', 1)[1].split(' ', 1)[0]
            table = self.store.setdefault(table_name, {})
            state_key = params[0]
            record = table.get(state_key)
            self._results = [(record.get('state_data'),)] if record else []
            return

        if normalized.startswith('select upload_data from'):
            remainder = normalized.split('select upload_data from ', 1)[1]
            table_name = remainder.split(' ', 1)[0].rstrip(';')
            table = self.store.setdefault(table_name, {})
            if 'where upload_id = %s' in normalized:
                upload_id = params[0]
                record = table.get(upload_id)
                self._results = [(record.get('upload_data'),)] if record else []
            else:
                # full-table scan for get_uploads_by_crm
                self._results = [(record.get('upload_data'),) for record in table.values()]
            return

        if normalized.startswith('select config_data from'):
            remainder = normalized.split('select config_data from ', 1)[1]
            table_name = remainder.split(' ', 1)[0].rstrip(';')
            table = self.store.setdefault(table_name, {})
            if 'where crm_id = %s' in normalized:
                crm_id = params[0]
                record = table.get(crm_id)
                self._results = [(record.get('config_data'),)] if record else []
            else:
                self._results = [(record.get('config_data'),) for record in table.values()]
            return

        raise AssertionError(f'Unsupported query: {query}')

    def fetchone(self):
        return self._results[0] if self._results else None

    def fetchall(self):
        return list(self._results)


class FakeRuntimeStateConnection:
    def __init__(self, store):
        self.store = store

    def cursor(self):
        return FakeRuntimeStateCursor(self.store)

    def commit(self):
        return None

    def rollback(self):
        return None

    def close(self):
        return None


class EnterpriseIntegrationContractTests(unittest.TestCase):
    def setUp(self):
        self.original_env = os.environ.copy()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.fake_postgres_store = {}
        self.webhook_log_manager = WebhookLogManager(
            os.path.join(self.temp_dir.name, 'webhook_logs.json')
        )
        os.environ.pop('API_AUTH_ENABLED', None)
        os.environ.pop('API_KEY_ALLOW_QUERY_PARAM', None)
        os.environ.pop('FLASK_ENV', None)
        os.environ.pop('ENVIRONMENT', None)
        os.environ.pop('WEBHOOK_SIGNING_SECRET', None)
        os.environ.pop('REQUIRE_WEBHOOK_SIGNATURES', None)
        os.environ.pop('REQUIRE_WEBHOOK_TIMESTAMP', None)
        os.environ.pop('WEBHOOK_MAX_SIGNATURE_AGE_SECONDS', None)
        os.environ.pop('RUNTIME_STATE_BACKEND', None)
        os.environ.pop('RUNTIME_STATE_DATABASE_URL', None)
        os.environ.pop('RUNTIME_STATE_TABLE_PREFIX', None)
        os.environ.pop('DATABASE_URL', None)

    @contextmanager
    def _fake_postgres_transaction(self):
        yield FakeRuntimeStateConnection(self.fake_postgres_store)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.original_env)
        self.temp_dir.cleanup()

    def _mock_http_response(self, status_code=200):
        response_context = MagicMock()
        response_context.__enter__.return_value = MagicMock(status=status_code)
        response_context.__exit__.return_value = False
        return response_context

    def test_standard_crm_response_includes_contract_metadata(self):
        response = build_crm_response(
            validation_results=[{'email': 'user@example.com', 'valid': True, 'checks': {}, 'errors': []}],
            crm_context=[],
        )

        self.assertEqual(response['contract']['version'], INTEGRATION_CONTRACT_VERSION)
        self.assertEqual(response['contract']['response_format'], 'standard')
        self.assertIn('timestamp', response)

    def test_segregated_crm_response_includes_contract_metadata(self):
        response = build_segregated_crm_response(
            validation_results=[{'email': 'user@example.com', 'valid': True, 'checks': {}, 'errors': []}],
            crm_context=[],
        )

        self.assertEqual(response['contract']['version'], INTEGRATION_CONTRACT_VERSION)
        self.assertEqual(response['contract']['response_format'], 'segregated')

    def test_query_param_api_keys_can_be_disabled(self):
        os.environ['API_AUTH_ENABLED'] = 'true'
        os.environ['API_KEY_ALLOW_QUERY_PARAM'] = 'false'
        flask_app = Flask(__name__)

        @api_auth.require_api_key
        def protected():
            return 'ok', 200

        with flask_app.test_request_context('/secure?api_key=query-secret'):
            response, status_code = protected()

        self.assertEqual(status_code, 401)
        self.assertIn('Use the X-API-Key header', response.get_json()['error'])

    def test_admin_session_bypasses_api_key_requirement(self):
        os.environ['API_AUTH_ENABLED'] = 'true'
        flask_app = Flask(__name__)
        flask_app.secret_key = 'test-secret'

        @api_auth.require_api_key
        def protected():
            return 'ok', 200

        with flask_app.test_request_context('/secure'):
            response, status_code = protected()
            self.assertEqual(status_code, 401)
            self.assertEqual(response.get_json()['error'], 'Missing API key')

        with flask_app.test_request_context('/secure'):
            from flask import session
            session['admin_logged_in'] = True
            self.assertEqual(protected(), ('ok', 200))

    def test_domain_check_does_not_permanently_cache_transient_dns_failures(self):
        import dns.exception
        from modules import domain_check

        domain_check._DOMAIN_CACHE.pop('flaky-example.com', None)
        domain_check._TRANSIENT_CACHE.pop('flaky-example.com', None)
        mx_record = MagicMock()
        mx_record.exchange = 'mx.flaky-example.com.'

        with patch.object(domain_check._RESOLVER, 'resolve',
                          side_effect=[dns.exception.Timeout(), dns.exception.Timeout(), [mx_record]]):
            first = domain_check.validate_domain('user@flaky-example.com')
            self.assertFalse(first['valid'])
            self.assertNotIn('flaky-example.com', domain_check._DOMAIN_CACHE)
            self.assertIs(domain_check.validate_domain('user@flaky-example.com'), first)

            domain_check._TRANSIENT_CACHE.pop('flaky-example.com', None)
            second = domain_check.validate_domain('user@flaky-example.com')

        self.assertTrue(second['valid'])
        self.assertEqual(second['mx_records'], ['mx.flaky-example.com.'])
        domain_check._DOMAIN_CACHE.pop('flaky-example.com', None)

    def test_domain_check_rejects_null_mx_domains(self):
        from modules import domain_check

        domain_check._DOMAIN_CACHE.pop('no-mail-example.com', None)
        null_mx = MagicMock()
        null_mx.exchange = '.'

        with patch.object(domain_check._RESOLVER, 'resolve', return_value=[null_mx]) as resolve:
            result = domain_check.validate_domain('user@no-mail-example.com')

        self.assertFalse(result['valid'])
        self.assertIn('does not accept email', result['errors'][0])
        resolve.assert_called_once_with('no-mail-example.com', 'MX')
        domain_check._DOMAIN_CACHE.pop('no-mail-example.com', None)

    def test_catchall_check_probes_crm_domain_map_without_valid_flag(self):
        from modules import smtp_check_async

        smtp_check_async._CATCHALL_CACHE.pop('crm-example.com', None)
        probe_result = {'is_catchall': True, 'confidence': 'high', 'errors': []}

        with patch.object(smtp_check_async, 'check_catchall_domain', return_value=probe_result) as probe:
            results = smtp_check_async.check_catchall_for_domains(
                {'lead@crm-example.com': {'domain': 'crm-example.com', 'mx_records': ['mx.crm-example.com.']}},
            )

        probe.assert_called_once_with('crm-example.com', 'mx.crm-example.com', 3, None, num_tests=2)
        self.assertEqual(results['crm-example.com'], probe_result)
        smtp_check_async._CATCHALL_CACHE.pop('crm-example.com', None)

    @staticmethod
    def _fake_smtp(mail=(250, b'ok'), rcpt=(250, b'ok'), rcpt_error=None, quit_error=None):
        class FakeSMTP:
            def __init__(self, host=None, timeout=None):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *exc_info):
                if quit_error and exc_info[0] is None:
                    raise quit_error
                return False

            def helo(self):
                return 250, b'mx.example.com'

            def mail(self, sender):
                return mail

            def rcpt(self, email):
                if rcpt_error:
                    raise rcpt_error
                return rcpt

        return FakeSMTP

    def test_smtp_reply_classifier_separates_missing_mailboxes_from_refusals(self):
        from modules import smtp_reply as sr

        cases = [
            (250, '2.1.5 OK', sr.ACCEPTED),
            (550, '5.1.1 The email account that you tried to reach does not exist', sr.MAILBOX_NOT_FOUND),
            (550, '5.1.10 RESOLVER.ADR.RecipientNotFound; Recipient not found', sr.MAILBOX_NOT_FOUND),
            (550, '5.4.1 Recipient address rejected: Access denied', sr.MAILBOX_NOT_FOUND),
            (550, 'Requested action not taken: mailbox unavailable', sr.MAILBOX_NOT_FOUND),
            (550, '', sr.MAILBOX_NOT_FOUND),
            (550, '5.7.1 Service unavailable, Client host [1.2.3.4] blocked using Spamhaus', sr.BLOCKED),
            (550, 'relay not permitted', sr.BLOCKED),
            (554, '5.7.1 Relay access denied', sr.BLOCKED),
            (553, "sorry, that domain isn't in my list of allowed rcpthosts (#5.7.1)", sr.BLOCKED),
            (451, '4.7.1 Greylisted, please try again later', sr.BLOCKED),
            (450, '4.2.0 Mailbox busy', sr.TEMPORARY),
            (552, '5.2.2 Mailbox full', sr.UNKNOWN),
            (554, 'Transaction failed', sr.UNKNOWN),
        ]
        for code, message, expected in cases:
            with self.subTest(code=code, message=message):
                self.assertEqual(sr.classify_smtp_reply(code, message), expected)

    def test_smtp_check_only_rejects_when_server_says_mailbox_is_missing(self):
        import smtplib
        from modules import smtp_check, smtp_check_async

        domain_info = {'valid': True, 'mx_records': ['mx.example.com.']}
        never_reached = AssertionError('RCPT must not be sent after MAIL FROM is refused')
        cases = [
            ('gone@gmail.com', dict(rcpt=(550, b'5.1.1 The email account does not exist')),
             (False, 'invalid', 'mailbox_not_found')),
            ('real@acme.com', dict(rcpt=(250, b'2.1.5 OK')), (True, 'verified', 'accepted')),
            ('lead@acme.com', dict(rcpt=(550, b'5.7.1 Client host blocked using Spamhaus')),
             (True, 'unverifiable', 'blocked')),
            ('lead@acme.com', dict(mail=(550, b'5.7.1 Service unavailable'), rcpt_error=never_reached),
             (True, 'unverifiable', 'blocked')),
            ('lead@acme.com', dict(rcpt=(450, b'4.2.0 Mailbox busy')), (True, 'unverifiable', 'temporary')),
            ('lead@acme.com', dict(rcpt_error=smtplib.SMTPServerDisconnected('Connection unexpectedly closed')),
             (True, 'unverifiable', 'no_answer')),
            ('gone@acme.com', dict(rcpt=(550, b'5.1.1 User unknown'),
                                   quit_error=smtplib.SMTPResponseException(550, b'5.1.1 User unknown')),
             (False, 'invalid', 'mailbox_not_found')),
        ]
        for email, replies, expected in cases:
            with self.subTest(email=email, replies=replies):
                with patch.object(smtp_check_async.smtplib, 'SMTP', self._fake_smtp(**replies)):
                    result = smtp_check_async.validate_smtp_single(email, domain_info=domain_info)
                self.assertEqual((result['valid'], result['smtp_status'], result['reason']), expected)

        # The single-email path shares the same handling instead of failing closed.
        refused = self._fake_smtp(rcpt=(550, b'5.7.1 Client host blocked using Spamhaus'))
        with patch.object(smtp_check_async.smtplib, 'SMTP', refused), \
                patch.object(smtp_check_async, 'validate_domain', return_value=domain_info):
            single = smtp_check.validate_smtp('lead@acme.com')
        self.assertEqual((single['valid'], single['smtp_status']), (True, 'unverifiable'))

    def test_catchall_check_treats_refusals_as_inconclusive(self):
        from modules import catchall_check

        cases = [
            ((250, b'2.1.5 OK'), (True, 'high')),
            ((550, b'5.1.1 User unknown'), (False, 'high')),
            ((550, b'5.7.1 Client host blocked using Spamhaus'), (False, 'low')),
        ]
        for rcpt, expected in cases:
            with self.subTest(rcpt=rcpt):
                with patch.object(catchall_check.smtplib, 'SMTP', self._fake_smtp(rcpt=rcpt)):
                    result = catchall_check.check_catchall_domain('acme.com', 'mx.acme.com', sender='')
                self.assertEqual((result['is_catchall'], result['confidence']), expected)

    def test_tracker_marks_only_confirmed_mailboxes_as_smtp_verified(self):
        tracker = EmailTracker(os.path.join(self.temp_dir.name, 'history.json'))

        def result(email, smtp_status):
            return {'email': email, 'valid': True, 'checks': {
                'type': {'is_disposable': False, 'is_role_based': False},
                'smtp': {'mailbox_exists': True, 'skipped': False, 'smtp_status': smtp_status},
            }}

        results = [result('confirmed@acme.com', 'verified'), result('assumed@acme.com', 'unverifiable')]
        tracker.track_emails([r['email'] for r in results], results)

        self.assertTrue(tracker.data['emails']['confirmed@acme.com']['smtp_verified'])
        self.assertFalse(tracker.data['emails']['assumed@acme.com']['smtp_verified'])

    def test_background_precheck_preserves_order_and_counts(self):
        emails = [f'user{i}@example.com' for i in range(50)]
        captured = {}

        class CapturingTracker:
            def track_emails(self, tracked_emails, results, meta, source_rows=None):
                captured['results'] = results

        def fake_validate(email, include_smtp=False):
            index = int(email[4:email.index('@')])
            return {
                'email': email,
                'valid': index % 2 == 0,
                'checks': {'type': {'is_disposable': index % 10 == 0, 'is_role_based': False}},
            }

        job_tracker = JobTracker(os.path.join(self.temp_dir.name, 'jobs.json'))
        job_id = job_tracker.create_job(len(emails))

        with patch.object(app_module, 'get_job_tracker', return_value=job_tracker), \
                patch.object(app_module, 'validate_email_complete', side_effect=fake_validate):
            app_module.run_smtp_validation_background(job_id, emails, CapturingTracker(), include_smtp=False)

        self.assertEqual([r['email'] for r in captured['results']], emails)
        job = job_tracker.get_job(job_id)
        self.assertEqual(job['status'], 'completed')
        self.assertEqual(job['validated_count'], 50)
        self.assertEqual(job['valid_count'], 20)
        self.assertEqual(job['invalid_count'], 30)
        self.assertEqual(job['disposable_count'], 5)

    def test_background_counts_split_clean_kept_role_and_disposed(self):
        def make(email, valid=True, role=False):
            return {'email': email, 'valid': valid,
                    'checks': {'type': {'is_disposable': False, 'is_role_based': role}}}

        fixtures = {
            'jane@acme.com': make('jane@acme.com'),
            'info@acme.com': make('info@acme.com', role=True),
            'office@acme.com': make('office@acme.com', role=True),
            'noreply@acme.com': make('noreply@acme.com', role=True),
            'bad@nowhere.invalid': make('bad@nowhere.invalid', valid=False),
        }
        job_tracker = JobTracker(os.path.join(self.temp_dir.name, 'jobs.json'))
        job_id = job_tracker.create_job(len(fixtures))

        with patch.object(app_module, 'get_job_tracker', return_value=job_tracker), \
                patch.object(app_module, 'validate_email_complete', side_effect=lambda e, include_smtp=False: fixtures[e]):
            app_module.run_smtp_validation_background(job_id, list(fixtures), DummyTracker(), include_smtp=False)

        job = job_tracker.get_job(job_id)
        self.assertEqual((job['valid_count'], job['role_based_count'], job['invalid_count']), (1, 2, 2))

    def test_smtp_port_reachable_detects_blocked_and_open_port(self):
        from modules import smtp_check_async

        domain_map = {
            'a@one.com': {'valid': True, 'mx_records': ['mx.one.com.']},
            'b@two.com': {'valid': True, 'mx_records': ['mx.two.com.']},
            'c@bad.com': {'valid': False, 'mx_records': []},
        }

        addresses = {'mx.one.com': '192.0.2.1', 'mx.two.com': '192.0.2.2'}

        def resolve(host, port, *args):
            # Several addresses per host: only the first may be tried.
            return [(None, None, None, '', (addresses[host], port)), (None, None, None, '', ('192.0.2.99', port))]

        with patch.object(smtp_check_async.socket, 'getaddrinfo', side_effect=resolve), \
                patch.object(smtp_check_async.socket, 'create_connection', side_effect=OSError('timed out')) as connect:
            self.assertFalse(smtp_check_async.smtp_port_reachable(domain_map))
        self.assertEqual(sorted(c.args[0] for c in connect.call_args_list), [('192.0.2.1', 25), ('192.0.2.2', 25)])

        def only_two_open(address, timeout=None):
            if address[0] == '192.0.2.2':
                return MagicMock()
            raise OSError('timed out')

        with patch.object(smtp_check_async.socket, 'getaddrinfo', side_effect=resolve), \
                patch.object(smtp_check_async.socket, 'create_connection', side_effect=only_two_open):
            self.assertTrue(smtp_check_async.smtp_port_reachable(domain_map))

    @staticmethod
    def _valid_result_with_mx(email, include_smtp=False):
        return {
            'email': email,
            'valid': True,
            'checks': {
                'type': {'is_disposable': False, 'is_role_based': False},
                'domain': {'valid': True, 'has_mx': True, 'mx_records': ['mx.acme.com.']},
            },
        }

    def test_background_skips_smtp_phases_when_mail_servers_unreachable(self):
        emails = ['jane@acme.com', 'bob@acme.com']
        job_tracker = JobTracker(os.path.join(self.temp_dir.name, 'jobs.json'))
        job_id = job_tracker.create_job(len(emails))

        with patch.object(app_module, 'SMTP_ENABLED', True), \
                patch.object(app_module, 'get_job_tracker', return_value=job_tracker), \
                patch.object(app_module, 'validate_email_complete', side_effect=self._valid_result_with_mx), \
                patch.object(app_module, 'smtp_port_reachable', return_value=False), \
                patch.object(app_module, 'validate_smtp_batch_with_progress') as smtp_batch, \
                patch.object(app_module, 'check_catchall_for_domains') as catchall:
            app_module.run_smtp_validation_background(job_id, emails, DummyTracker(), include_smtp=True)

        smtp_batch.assert_not_called()
        catchall.assert_not_called()
        job = job_tracker.get_job(job_id)
        self.assertEqual(job['status'], 'completed')
        self.assertEqual((job['validated_count'], job['valid_count']), (2, 2))
        self.assertEqual(job['notice'], app_module.SMTP_UNREACHABLE_NOTICE)

    def test_background_progress_stays_below_total_until_smtp_and_catchall_finish(self):
        emails = [f'user{i}@acme.com' for i in range(10)]
        job_tracker = JobTracker(os.path.join(self.temp_dir.name, 'jobs.json'))
        job_id = job_tracker.create_job(len(emails))
        seen = []
        real_update = job_tracker.update_progress

        def recording_update(job, validated_count, *args, **kwargs):
            seen.append(validated_count)
            return real_update(job, validated_count, *args, **kwargs)

        def fake_smtp(batch, progress_callback=None, **kwargs):
            for done in range(1, len(batch) + 1):
                progress_callback(done, len(batch))
            return {e: {'valid': True, 'mailbox_exists': True, 'skipped': False} for e in batch}

        def fake_catchall(domain_map, progress_callback=None, **kwargs):
            for done in range(1, 4):
                progress_callback(done, 3)
            return {}

        with patch.object(app_module, 'SMTP_ENABLED', True), \
                patch.object(app_module, 'PROGRESS_UPDATE_INTERVAL', 0), \
                patch.object(app_module, 'get_job_tracker', return_value=job_tracker), \
                patch.object(job_tracker, 'update_progress', side_effect=recording_update), \
                patch.object(app_module, 'validate_email_complete', side_effect=self._valid_result_with_mx), \
                patch.object(app_module, 'smtp_port_reachable', return_value=True), \
                patch.object(app_module, 'validate_smtp_batch_with_progress', side_effect=fake_smtp), \
                patch.object(app_module, 'check_catchall_for_domains', side_effect=fake_catchall):
            app_module.run_smtp_validation_background(job_id, emails, DummyTracker(), include_smtp=True)

        self.assertEqual(seen, sorted(seen))
        self.assertEqual(seen[-1], 10)
        self.assertTrue(all(count < 10 for count in seen[:-1]))
        self.assertGreater(len(set(seen)), 5)
        job = job_tracker.get_job(job_id)
        self.assertEqual(job['status'], 'completed')
        self.assertIsNone(job.get('notice'))

    def test_tracker_keeps_low_risk_role_and_disposes_bad_and_high_risk_role(self):
        tracker = EmailTracker(os.path.join(self.temp_dir.name, 'history.json'))

        def result(email, valid, disposable=False, role=False):
            return {'email': email, 'valid': valid,
                    'checks': {'type': {'is_disposable': disposable, 'is_role_based': role}}}

        results = [
            result('good@example.com', True),
            result('bad@nowhere.invalid', False),
            result('temp@mailinator.com', True, disposable=True),
            result('info@example.com', True, role=True),
            result('noreply@example.com', True, role=True),
        ]
        tracker.track_emails([r['email'] for r in results], results)

        records = tracker.data['emails']
        self.assertEqual(
            {e: (r['status'], r['dispose_reason']) for e, r in records.items()},
            {
                'good@example.com': ('valid', None),
                'bad@nowhere.invalid': ('disposable', 'invalid'),
                'temp@mailinator.com': ('disposable', 'disposable'),
                'info@example.com': ('role_based', None),
                'noreply@example.com': ('disposable', 'role_high_risk'),
            },
        )

    def test_crm_responses_never_include_bad_emails_or_records(self):
        def result(email, valid, role=False, disposable=False, catchall=False):
            return {'email': email, 'valid': valid, 'errors': [],
                    'checks': {'type': {'is_disposable': disposable, 'is_role_based': role},
                               'catchall': {'is_catchall': catchall}}}

        results = [
            result('alice@acme.com', True),
            result('info@acme.com', True, role=True),
            result('support@acme.com', True, role=True, catchall=True),
            result('bob@nowhere.invalid', False),
            result('temp@mailinator.com', True, disposable=True),
        ]
        crm_context = [
            {'record_id': 'rec_1', 'emails': ['alice@acme.com', 'info@acme.com']},
            {'record_id': 'rec_2', 'email': 'bob@nowhere.invalid'},
            {'record_id': 'rec_3', 'email': 'temp@mailinator.com'},
            {'record_id': 'rec_4', 'email': 'support@acme.com'},
        ]

        segregated = build_segregated_crm_response(results, crm_context)
        self.assertEqual([r['email'] for r in segregated['lists']['clean']], ['alice@acme.com'])
        for bucket in ('invalid', 'disposable', 'role_based', 'catchall'):
            self.assertEqual(segregated['lists'][bucket], [])
        self.assertEqual(segregated['summary']['role_based'], 1)
        self.assertEqual(segregated['summary']['disposable'], 2)
        self.assertEqual(segregated['summary']['removed'], 4)
        self.assertEqual(list(segregated['records_by_id']), ['rec_1'])
        self.assertEqual(
            [e['email'] for e in segregated['records_by_id']['rec_1']['email_results']],
            ['alice@acme.com'],
        )

        opted_in = build_segregated_crm_response(results, crm_context, include_role_based_in_clean=True)
        self.assertEqual([r['email'] for r in opted_in['lists']['clean']], ['alice@acme.com', 'info@acme.com'])
        self.assertEqual(opted_in['lists']['role_based'], [])
        self.assertEqual(opted_in['summary']['removed'], 3)
        self.assertEqual(list(opted_in['records_by_id']), ['rec_1'])

        standard = build_crm_response(results, crm_context)
        self.assertEqual([r['email'] for r in standard['records']], ['alice@acme.com'])
        self.assertEqual(standard['summary']['removed'], 4)
        standard_opted_in = build_crm_response(results, crm_context, include_role_based_in_clean=True)
        self.assertEqual([r['email'] for r in standard_opted_in['records']], ['alice@acme.com', 'info@acme.com'])

    def test_api_key_manager_refreshes_before_write_across_instances(self):
        db_file = os.path.join(self.temp_dir.name, 'api_keys.json')
        first_manager = api_auth.APIKeyManager(db_file=db_file)
        second_manager = api_auth.APIKeyManager(db_file=db_file)

        first_key = first_manager.generate_key('first key')
        second_key = second_manager.generate_key('second key')

        key_ids = {item['key_id'] for item in first_manager.list_keys()}

        self.assertEqual(
            key_ids,
            {first_key['metadata']['key_id'], second_key['metadata']['key_id']},
        )

        with open(db_file, 'r', encoding='utf-8') as file_handle:
            persisted = json.load(file_handle)

        self.assertEqual(set(persisted['keys'].keys()), key_ids)

    def test_crm_config_get_config_does_not_mutate_persisted_secret_state(self):
        config_file = os.path.join(self.temp_dir.name, 'crm_configs.json')
        manager = crm_config_module.CRMConfigManager(config_file=config_file)
        stable_key = Fernet.generate_key()

        with patch.object(crm_config_module, 'get_encryption_key', return_value=stable_key):
            created = manager.create_config(
                'crm-123',
                {
                    'settings': {
                        's3_delivery': {
                            'enabled': True,
                            'secret_access_key': 'top-secret-value',
                        }
                    }
                },
            )
            fetched = manager.get_config('crm-123')

        self.assertEqual(
            created['settings']['s3_delivery']['secret_access_key'],
            'top-secret-value',
        )
        self.assertEqual(
            fetched['settings']['s3_delivery']['secret_access_key'],
            'top-secret-value',
        )
        self.assertNotIn(
            'secret_access_key',
            manager.configs['crm-123']['settings']['s3_delivery'],
        )

        with open(config_file, 'r', encoding='utf-8') as file_handle:
            persisted = json.load(file_handle)

        stored_s3 = persisted['crm-123']['settings']['s3_delivery']
        self.assertIn('secret_access_key_encrypted', stored_s3)
        self.assertNotIn('secret_access_key', stored_s3)

    def test_lead_manager_refreshes_before_write_across_instances(self):
        uploads_file = os.path.join(self.temp_dir.name, 'crm_uploads.json')
        first_manager = LeadManager(uploads_file=uploads_file)
        second_manager = LeadManager(uploads_file=uploads_file)

        first_upload = first_manager.create_upload(
            crm_id='crm-123',
            crm_vendor='switchbox',
            emails=['first@example.com'],
            crm_context=[],
        )
        second_upload = second_manager.create_upload(
            crm_id='crm-123',
            crm_vendor='switchbox',
            emails=['second@example.com'],
            crm_context=[],
        )

        uploads = first_manager.get_uploads_by_crm('crm-123', limit=10)
        upload_ids = {upload['upload_id'] for upload in uploads}

        self.assertEqual(upload_ids, {first_upload['upload_id'], second_upload['upload_id']})

    def test_job_tracker_refreshes_before_write_across_instances(self):
        jobs_file = os.path.join(self.temp_dir.name, 'validation_jobs.json')
        first_tracker = JobTracker(data_file=jobs_file)
        second_tracker = JobTracker(data_file=jobs_file)

        first_job_id = first_tracker.create_job(10, session_info={'source': 'first'})
        second_job_id = second_tracker.create_job(20, session_info={'source': 'second'})

        refreshed_tracker = JobTracker(data_file=jobs_file)

        self.assertIsNotNone(refreshed_tracker.get_job(first_job_id))
        self.assertIsNotNone(refreshed_tracker.get_job(second_job_id))

    def test_email_tracker_refreshes_before_write_across_instances(self):
        db_file = os.path.join(self.temp_dir.name, 'email_history.json')
        first_tracker = EmailTracker(db_file=db_file)
        second_tracker = EmailTracker(db_file=db_file)

        first_tracker.track_emails(
            ['first@example.com'],
            [{
                'email': 'first@example.com',
                'valid': True,
                'checks': {
                    'type': {'email_type': 'personal', 'is_disposable': False, 'is_role_based': False},
                    'smtp': {'mailbox_exists': True, 'skipped': False},
                    'catchall': {'is_catchall': False, 'confidence': 'low'},
                },
                'errors': [],
            }],
            {'source': 'first'},
        )
        second_tracker.track_emails(
            ['second@example.com'],
            [{
                'email': 'second@example.com',
                'valid': False,
                'checks': {
                    'type': {'email_type': 'disposable', 'is_disposable': True, 'is_role_based': False},
                    'smtp': {'mailbox_exists': False, 'skipped': False},
                    'catchall': {'is_catchall': False, 'confidence': 'low'},
                },
                'errors': [{'code': 'invalid'}],
            }],
            {'source': 'second'},
        )

        refreshed_tracker = EmailTracker(db_file=db_file)
        duplicates = refreshed_tracker.check_duplicates([
            'first@example.com',
            'second@example.com',
            'third@example.com',
        ])

        self.assertEqual(duplicates['duplicate_count'], 2)
        self.assertEqual(duplicates['new_emails'], ['third@example.com'])
        self.assertTrue(refreshed_tracker.get_email('first@example.com')['valid'])
        self.assertFalse(refreshed_tracker.get_email('second@example.com')['valid'])
        self.assertEqual(refreshed_tracker.export_emails(valid_only=True), ['first@example.com'])

        with open(db_file, 'r', encoding='utf-8') as file_handle:
            persisted = json.load(file_handle)

        self.assertEqual(
            set(persisted['emails'].keys()),
            {'first@example.com', 'second@example.com'},
        )

    def test_api_key_manager_supports_postgres_runtime_state(self):
        with patch.object(api_auth, 'use_postgres_runtime_state', return_value=True), \
             patch.object(api_auth, 'postgres_transaction', self._fake_postgres_transaction), \
             patch.object(api_auth, 'get_runtime_state_table_name', return_value='emailval_api_keys'):
            manager = api_auth.APIKeyManager(db_file=os.path.join(self.temp_dir.name, 'api_keys.json'))

            created = manager.generate_key('postgres key', rate_limit_per_minute=2)
            resolved = manager.get_key_by_secret(created['api_key'])

            self.assertIsNotNone(resolved)
            key_id, key_data = resolved
            self.assertEqual(key_id, created['metadata']['key_id'])
            self.assertTrue(key_data['active'])

            allowed, retry_after = manager.register_usage(key_id)
            self.assertTrue(allowed)
            self.assertIsNone(retry_after)
            self.assertEqual(manager.get_usage(key_id)['usage_total'], 1)

            listed_key_ids = {item['key_id'] for item in manager.list_keys()}
            self.assertEqual(listed_key_ids, {key_id})

            self.assertTrue(manager.revoke_key(key_id))
            allowed_after_revoke, _ = manager.register_usage(key_id)
            self.assertFalse(allowed_after_revoke)

    def test_job_tracker_supports_postgres_runtime_state(self):
        with patch('modules.job_tracker.use_postgres_runtime_state', return_value=True), \
             patch('modules.job_tracker.postgres_transaction', self._fake_postgres_transaction), \
             patch('modules.job_tracker.get_runtime_state_table_name', return_value='emailval_validation_jobs'):
            tracker = JobTracker(data_file=os.path.join(self.temp_dir.name, 'validation_jobs.json'))

            job_id = tracker.create_job(
                total_emails=5,
                session_info={'source': 'crm'},
                job_id='job_pg_123',
            )
            tracker.update_progress(
                job_id,
                3,
                valid_count=2,
                invalid_count=1,
                personal_count=2,
            )
            tracker.set_webhook(job_id, 'https://example.com/callback')
            tracker.complete_job(job_id, success=True)

            job = tracker.get_job(job_id)

            self.assertEqual(job_id, 'job_pg_123')
            self.assertEqual(job['status'], 'completed')
            self.assertTrue(job['success'])
            self.assertEqual(job['validated_count'], 3)
            self.assertEqual(job['valid_count'], 2)
            self.assertEqual(job['invalid_count'], 1)
            self.assertEqual(job['webhook_url'], 'https://example.com/callback')

    def test_email_tracker_supports_postgres_runtime_state(self):
        with patch('modules.email_tracker.use_postgres_runtime_state', return_value=True), \
             patch('modules.email_tracker.postgres_transaction', self._fake_postgres_transaction), \
             patch('modules.email_tracker.get_runtime_state_table_name', return_value='emailval_email_history'):
            tracker = EmailTracker(db_file=os.path.join(self.temp_dir.name, 'email_history.json'))

            tracker.track_emails(
                ['pg@example.com'],
                [{
                    'email': 'pg@example.com',
                    'valid': True,
                    'checks': {
                        'type': {'email_type': 'personal', 'is_disposable': False, 'is_role_based': False},
                        'smtp': {'mailbox_exists': True, 'skipped': False},
                        'catchall': {'is_catchall': False, 'confidence': 'low'},
                    },
                    'errors': [],
                }],
                {'source': 'postgres'},
            )

            refreshed_tracker = EmailTracker(db_file=os.path.join(self.temp_dir.name, 'email_history.json'))
            tracked_email = refreshed_tracker.get_email('pg@example.com')
            stats = refreshed_tracker.get_stats()

            self.assertIsNotNone(tracked_email)
            self.assertTrue(tracked_email['valid'])
            self.assertEqual(stats['total_unique_emails'], 1)
            self.assertEqual(stats['total_upload_sessions'], 1)
            self.assertEqual(
                refreshed_tracker.export_emails(valid_only=True),
                ['pg@example.com'],
            )

            persisted_row = self.fake_postgres_store['emailval_email_history']['default']
            persisted_state = json.loads(persisted_row['state_data'])
            self.assertIn('pg@example.com', persisted_state['emails'])
            self.assertEqual(persisted_state['stats']['total_emails_tracked'], 1)

    def test_lead_manager_supports_postgres_runtime_state(self):
        from modules import lead_manager as lead_manager_module
        with patch('modules.lead_manager.use_postgres_runtime_state', return_value=True), \
             patch('modules.lead_manager.postgres_transaction', self._fake_postgres_transaction), \
             patch('modules.lead_manager.get_runtime_state_table_name', return_value='emailval_crm_uploads'):
            manager = lead_manager_module.LeadManager(
                uploads_file=os.path.join(self.temp_dir.name, 'crm_uploads.json')
            )

            upload = manager.create_upload(
                crm_id='crm-pg-001',
                crm_vendor='switchbox',
                emails=['pg-lead@example.com'],
                crm_context=[],
                validation_mode='manual',
            )
            upload_id = upload['upload_id']

            fetched = manager.get_upload(upload_id)
            self.assertIsNotNone(fetched)
            self.assertEqual(fetched['crm_id'], 'crm-pg-001')
            self.assertEqual(fetched['emails'], ['pg-lead@example.com'])
            self.assertEqual(fetched['status'], 'pending_validation')

            updated = manager.update_upload(upload_id, {'status': 'validating', 'job_id': 'job_pg_abc'})
            self.assertIsNotNone(updated)
            self.assertEqual(updated['status'], 'validating')
            self.assertEqual(updated['job_id'], 'job_pg_abc')

            # second upload for same crm_id to test get_uploads_by_crm
            manager.create_upload(
                crm_id='crm-pg-001',
                crm_vendor='switchbox',
                emails=['pg-lead2@example.com'],
                crm_context=[],
            )

            uploads_for_crm = manager.get_uploads_by_crm('crm-pg-001', limit=10)
            self.assertEqual(len(uploads_for_crm), 2)
            all_email_lists = [u['emails'] for u in uploads_for_crm]
            self.assertIn(['pg-lead@example.com'], all_email_lists)
            self.assertIn(['pg-lead2@example.com'], all_email_lists)

            # nothing for a different crm_id
            uploads_other = manager.get_uploads_by_crm('crm-other', limit=10)
            self.assertEqual(len(uploads_other), 0)

    def test_webhook_log_manager_refreshes_before_write_across_instances(self):
        logs_file = os.path.join(self.temp_dir.name, 'multi_manager_webhook_logs.json')
        first_manager = WebhookLogManager(logs_file)
        second_manager = WebhookLogManager(logs_file)

        first_manager.record_event('webhook_received', status='received')
        second_manager.record_event('callback_delivery', status='queued')

        event_types = {event['event_type'] for event in first_manager.get_events()}
        self.assertEqual(event_types, {'webhook_received', 'callback_delivery'})

    def test_timestamped_webhook_signature_is_supported(self):
        os.environ['WEBHOOK_SIGNING_SECRET'] = 'super-secret'
        os.environ['REQUIRE_WEBHOOK_SIGNATURES'] = 'true'
        os.environ['REQUIRE_WEBHOOK_TIMESTAMP'] = 'true'
        body = b'{"emails": ["user@example.com"]}'
        timestamp = str(int(time.time()))
        signature = app_module.compute_webhook_signature('super-secret', body, timestamp=timestamp)

        with app_module.app.test_request_context(
            '/api/webhook/validate',
            method='POST',
            data=body,
            headers={
                app_module.WEBHOOK_TIMESTAMP_HEADER: timestamp,
                app_module.WEBHOOK_SIGNATURE_V2_HEADER: signature,
            },
            content_type='application/json',
        ):
            is_valid, error = app_module.verify_webhook_signature()

        self.assertTrue(is_valid)
        self.assertIsNone(error)

    def test_stale_timestamped_webhook_signature_is_rejected(self):
        os.environ['WEBHOOK_SIGNING_SECRET'] = 'super-secret'
        os.environ['REQUIRE_WEBHOOK_SIGNATURES'] = 'true'
        os.environ['REQUIRE_WEBHOOK_TIMESTAMP'] = 'true'
        os.environ['WEBHOOK_MAX_SIGNATURE_AGE_SECONDS'] = '10'
        body = b'{"emails": ["user@example.com"]}'
        timestamp = str(int(time.time()) - 60)
        signature = app_module.compute_webhook_signature('super-secret', body, timestamp=timestamp)

        with app_module.app.test_request_context(
            '/api/webhook/validate',
            method='POST',
            data=body,
            headers={
                app_module.WEBHOOK_TIMESTAMP_HEADER: timestamp,
                app_module.WEBHOOK_SIGNATURE_V2_HEADER: signature,
            },
            content_type='application/json',
        ):
            is_valid, error = app_module.verify_webhook_signature()

        self.assertFalse(is_valid)
        self.assertIn('outside allowed window', error)

    def test_webhook_endpoint_returns_contract_metadata_and_header(self):
        os.environ['API_AUTH_ENABLED'] = 'false'

        fake_result = {
            'email': 'user@example.com',
            'valid': True,
            'checks': {
                'type': {'is_disposable': False, 'is_role_based': False},
            },
            'errors': [],
        }

        with patch.object(app_module, 'validate_email_complete', return_value=fake_result), \
             patch.object(app_module, 'get_tracker', return_value=DummyTracker()), \
             patch.object(app_module, 'get_webhook_log_manager', return_value=self.webhook_log_manager):
            client = app_module.app.test_client()
            response = client.post('/api/webhook/validate', json={'emails': ['user@example.com']})

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload['contract']['version'], INTEGRATION_CONTRACT_VERSION)
        self.assertEqual(
            response.headers.get(app_module.INTEGRATION_CONTRACT_HEADER),
            INTEGRATION_CONTRACT_VERSION,
        )

    def test_crm_webhook_drops_emails_already_received(self):
        os.environ['API_AUTH_ENABLED'] = 'false'
        tracker = EmailTracker(os.path.join(self.temp_dir.name, 'history.json'))
        tracker.track_emails(['old@acme.com'], [{
            'email': 'old@acme.com', 'valid': True,
            'checks': {'type': {'is_disposable': False, 'is_role_based': False}},
        }])

        def fake_validate(email, include_smtp=False):
            return {'email': email, 'valid': True, 'errors': [],
                    'checks': {'type': {'is_disposable': False, 'is_role_based': False}}}

        payload = {
            'integration_mode': 'crm',
            'crm_context': [
                {'record_id': 'rec_old', 'email': 'old@acme.com'},
                {'record_id': 'rec_new', 'email': 'new@acme.com'},
            ],
        }
        with patch.object(app_module, 'validate_email_complete', side_effect=fake_validate) as validate, \
                patch.object(app_module, 'get_tracker', return_value=tracker), \
                patch.object(app_module, 'get_webhook_log_manager', return_value=self.webhook_log_manager):
            response = app_module.app.test_client().post('/api/webhook/validate', json=payload)

        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual([r['email'] for r in body['records']], ['new@acme.com'])
        self.assertEqual(body['summary']['duplicates_removed'], 1)
        self.assertEqual([c.args[0] for c in validate.call_args_list], ['new@acme.com'])

    def test_job_export_contains_only_good_emails_from_that_job(self):
        os.environ['API_AUTH_ENABLED'] = 'false'
        tracker = EmailTracker(os.path.join(self.temp_dir.name, 'history.json'))
        job_tracker = JobTracker(os.path.join(self.temp_dir.name, 'jobs.json'))
        job_id = job_tracker.create_job(4)

        def result(email, valid=True, role=False):
            return {'email': email, 'valid': valid,
                    'checks': {'type': {'is_disposable': False, 'is_role_based': role, 'email_type': 'role' if role else 'personal'}}}

        batch = [result('jane@acme.com'), result('info@acme.com', role=True),
                 result('noreply@acme.com', role=True), result('bad@nowhere.invalid', valid=False)]
        tracker.track_emails([r['email'] for r in batch], batch, {'job_id': job_id})
        tracker.track_emails(['other@acme.com'], [result('other@acme.com')], {'job_id': 'another-job'})

        with patch.object(app_module, 'get_tracker', return_value=tracker), \
                patch.object(app_module, 'get_job_tracker', return_value=job_tracker):
            response = app_module.app.test_client().get(f'/api/jobs/{job_id}/export')

        self.assertEqual(response.status_code, 200)
        rows = list(csv.reader(io.StringIO(response.get_data(as_text=True))))
        self.assertEqual(rows, [
            ['Email', 'Status', 'Type'],
            ['jane@acme.com', 'valid', 'personal'],
            ['info@acme.com', 'role_based', 'role'],
        ])

    def test_job_export_keeps_all_columns_from_uploaded_file(self):
        os.environ['API_AUTH_ENABLED'] = 'false'
        tracker = EmailTracker(os.path.join(self.temp_dir.name, 'history.json'))
        job_tracker = JobTracker(os.path.join(self.temp_dir.name, 'jobs.json'))
        leads = (b'Merchant Name,Business Name,Email,Annual Revenue\n'
                 b'Jane Doe,Acme LLC,Jane@Acme.com,"$1,200,000"\n'
                 b'Front Desk,Acme LLC,info@acme.com,500000\n'
                 b'Gone,Gone Inc,bad@gone-example.com,10\n')

        def fake_validate(email, include_smtp=False):
            role = email.startswith('info@')
            return {'email': email, 'valid': email != 'bad@gone-example.com', 'checks': {
                'type': {'is_disposable': False, 'is_role_based': role,
                         'email_type': 'role' if role else 'personal'}}}

        with patch.object(app_module, 'get_tracker', return_value=tracker), \
                patch.object(app_module, 'get_job_tracker', return_value=job_tracker), \
                patch.object(app_module, 'validate_email_complete', side_effect=fake_validate), \
                patch.object(app_module, 'dispatch_validation_job', side_effect=lambda func, **kwargs: func()):
            client = app_module.app.test_client()
            upload = client.post(
                '/upload',
                data={'files[]': (io.BytesIO(leads), 'leads.csv'), 'validate': 'true', 'include_smtp': 'false'},
                content_type='multipart/form-data',
            )
            job_id = upload.get_json()['job_id']
            response = client.get(f'/api/jobs/{job_id}/export')

        self.assertEqual(response.status_code, 200)
        rows = list(csv.reader(io.StringIO(response.get_data(as_text=True))))
        self.assertEqual(rows, [
            ['Email', 'Status', 'Type', 'Merchant Name', 'Business Name', 'Annual Revenue'],
            ['jane@acme.com', 'valid', 'personal', 'Jane Doe', 'Acme LLC', '$1,200,000'],
            ['info@acme.com', 'role_based', 'role', 'Front Desk', 'Acme LLC', '500000'],
        ])

    def test_job_export_has_one_row_per_good_email_when_lead_has_several(self):
        os.environ['API_AUTH_ENABLED'] = 'false'
        tracker = EmailTracker(os.path.join(self.temp_dir.name, 'history.json'))
        job_tracker = JobTracker(os.path.join(self.temp_dir.name, 'jobs.json'))
        leads = (b'Business Name,Email,Owner Email,Revenue\n'
                 b'Acme LLC,jane@acme.com;bad@gone-example.com,owner@acme.com,100\n'
                 b'Beta Inc,bad2@gone-example.com,bob@beta.com,200\n'
                 b'Gone Inc,bad3@gone-example.com,,300\n')

        def fake_validate(email, include_smtp=False):
            return {'email': email, 'valid': not email.endswith('@gone-example.com'), 'checks': {
                'type': {'is_disposable': False, 'is_role_based': False, 'email_type': 'personal'}}}

        with patch.object(app_module, 'get_tracker', return_value=tracker), \
                patch.object(app_module, 'get_job_tracker', return_value=job_tracker), \
                patch.object(app_module, 'validate_email_complete', side_effect=fake_validate), \
                patch.object(app_module, 'dispatch_validation_job', side_effect=lambda func, **kwargs: func()):
            client = app_module.app.test_client()
            upload = client.post(
                '/upload',
                data={'files[]': (io.BytesIO(leads), 'leads.csv'), 'validate': 'true', 'include_smtp': 'false'},
                content_type='multipart/form-data',
            )
            job_id = upload.get_json()['job_id']
            response = client.get(f'/api/jobs/{job_id}/export')

        self.assertEqual(upload.get_json()['total_emails_found'], 6)
        rows = list(csv.reader(io.StringIO(response.get_data(as_text=True))))
        self.assertEqual(rows, [
            ['Email', 'Status', 'Type', 'Business Name', 'Revenue'],
            ['jane@acme.com', 'valid', 'personal', 'Acme LLC', '100'],
            ['owner@acme.com', 'valid', 'personal', 'Acme LLC', '100'],
            ['bob@beta.com', 'valid', 'personal', 'Beta Inc', '200'],
        ])

    def test_job_whose_worker_died_is_reported_as_failed_instead_of_running_forever(self):
        os.environ['API_AUTH_ENABLED'] = 'false'
        job_tracker = JobTracker(os.path.join(self.temp_dir.name, 'jobs.json'))
        long_ago = '2020-01-01T00:00:00'

        def make_job(started, updated_at=long_ago):
            job_id = job_tracker.create_job(100)
            job_tracker.update_progress(job_id, 20)
            if started:
                job_tracker.start_job(job_id)
            if updated_at is None:
                del job_tracker.jobs[job_id]['updated_at']
            else:
                job_tracker.jobs[job_id]['updated_at'] = updated_at
            job_tracker._save_jobs()
            return job_id

        interrupted = make_job(started=True)
        still_queued = make_job(started=False)
        from_before_heartbeats = make_job(started=False, updated_at=None)
        healthy = job_tracker.create_job(100)
        job_tracker.start_job(healthy)
        job_tracker.update_progress(healthy, 20)

        with patch.object(app_module, 'get_job_tracker', return_value=job_tracker):
            client = app_module.app.test_client()
            statuses = {
                name: client.get(f'/api/jobs/{job_id}').get_json()
                for name, job_id in [('interrupted', interrupted), ('still_queued', still_queued),
                                     ('from_before_heartbeats', from_before_heartbeats), ('healthy', healthy)]
            }
            stream = client.get(f'/api/jobs/{interrupted}/stream').get_data(as_text=True)

        self.assertEqual({name: job['status'] for name, job in statuses.items()}, {
            'interrupted': 'failed',
            'still_queued': 'running',
            'from_before_heartbeats': 'failed',
            'healthy': 'running',
        })
        self.assertEqual(statuses['interrupted']['error'], app_module.JOB_STALLED_ERROR)
        final = [json.loads(line[6:]) for line in stream.splitlines() if line.startswith('data: ')][-1]
        self.assertEqual((final['status'], final['job_status'], final['error']),
                         ('done', 'failed', app_module.JOB_STALLED_ERROR))

    def test_upload_with_smtp_on_blocked_host_finishes_and_shows_clean_list(self):
        os.environ['API_AUTH_ENABLED'] = 'false'
        tracker = EmailTracker(os.path.join(self.temp_dir.name, 'history.json'))
        job_tracker = JobTracker(os.path.join(self.temp_dir.name, 'jobs.json'))
        leads = (b'Name,Email\nJane,jane@acme.com\nFront Desk,info@acme.com\n'
                 b'Robot,noreply@acme.com\nGone,bad@gone-example.com\nNo Email,\n')

        def fake_validate(email, include_smtp=False):
            role = email.split('@')[0] in ('info', 'noreply')
            valid = email != 'bad@gone-example.com'
            return {'email': email, 'valid': valid, 'checks': {
                'type': {'is_disposable': False, 'is_role_based': role,
                         'email_type': 'role' if role else 'personal'},
                'domain': {'valid': valid, 'has_mx': valid, 'mx_records': ['mx.acme.com.'] if valid else []},
            }}

        with patch.object(app_module, 'SMTP_ENABLED', True), \
                patch.object(app_module, 'get_tracker', return_value=tracker), \
                patch.object(app_module, 'get_job_tracker', return_value=job_tracker), \
                patch.object(app_module, 'validate_email_complete', side_effect=fake_validate), \
                patch.object(app_module, 'smtp_port_reachable', return_value=False), \
                patch.object(app_module, 'dispatch_validation_job', side_effect=lambda func, **kwargs: func()):
            client = app_module.app.test_client()
            upload = client.post(
                '/upload',
                data={'files[]': (io.BytesIO(leads), 'leads.csv'), 'validate': 'true', 'include_smtp': 'true'},
                content_type='multipart/form-data',
            )
            job_id = upload.get_json()['job_id']
            stream = client.get(f'/api/jobs/{job_id}/stream').get_data(as_text=True)
            preview = client.get(f'/api/jobs/{job_id}/export?format=json&limit=1').get_json()

        self.assertEqual(upload.get_json()['total_emails_found'], 4)
        final = [json.loads(line[6:]) for line in stream.splitlines() if line.startswith('data: ')][-1]
        self.assertEqual(final['status'], 'done')
        self.assertEqual(final['progress_percent'], 100)
        self.assertEqual(
            (final['valid_count'], final['role_based_count'], final['invalid_count']), (1, 1, 2))
        self.assertEqual(final['notice'], app_module.SMTP_UNREACHABLE_NOTICE)
        self.assertEqual(preview, {
            'job_id': job_id,
            'total': 2,
            'emails': [{'email': 'jane@acme.com', 'status': 'valid', 'type': 'personal'}],
        })

    def test_webhook_endpoint_reuses_response_for_idempotency_key(self):
        os.environ['API_AUTH_ENABLED'] = 'false'

        fake_result = {
            'email': 'user@example.com',
            'valid': True,
            'checks': {
                'type': {'is_disposable': False, 'is_role_based': False},
            },
            'errors': [],
        }

        with patch.object(app_module, 'validate_email_complete', return_value=fake_result) as validate_mock, \
             patch.object(app_module, 'get_tracker', return_value=DummyTracker()), \
             patch.object(app_module, 'get_webhook_log_manager', return_value=self.webhook_log_manager):
            client = app_module.app.test_client()
            headers = {app_module.IDEMPOTENCY_HEADER: 'idem-123'}

            first_response = client.post('/api/webhook/validate', json={'emails': ['user@example.com']}, headers=headers)
            second_response = client.post('/api/webhook/validate', json={'emails': ['user@example.com']}, headers=headers)

        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(second_response.status_code, 200)
        self.assertEqual(validate_mock.call_count, 1)
        self.assertEqual(first_response.get_json(), second_response.get_json())
        self.assertEqual(second_response.headers.get(app_module.IDEMPOTENT_REPLAY_HEADER), 'true')

    def test_webhook_idempotency_key_conflict_for_different_payloads(self):
        os.environ['API_AUTH_ENABLED'] = 'false'

        fake_result = {
            'email': 'user@example.com',
            'valid': True,
            'checks': {
                'type': {'is_disposable': False, 'is_role_based': False},
            },
            'errors': [],
        }

        with patch.object(app_module, 'validate_email_complete', return_value=fake_result), \
             patch.object(app_module, 'get_tracker', return_value=DummyTracker()), \
             patch.object(app_module, 'get_webhook_log_manager', return_value=self.webhook_log_manager):
            client = app_module.app.test_client()
            headers = {app_module.IDEMPOTENCY_HEADER: 'idem-conflict'}

            first_response = client.post('/api/webhook/validate', json={'emails': ['user@example.com']}, headers=headers)
            conflict_response = client.post('/api/webhook/validate', json={'emails': ['other@example.com']}, headers=headers)

        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(conflict_response.status_code, 409)
        self.assertIn('different request payload', conflict_response.get_json()['error'])

    def test_admin_webhook_logs_endpoint_returns_persisted_records(self):
        self.webhook_log_manager.record_event(
            'webhook_processed',
            status='completed',
            response_status=200,
            idempotency_key='admin-log-key',
        )

        with patch.object(app_module, 'get_webhook_log_manager', return_value=self.webhook_log_manager):
            client = app_module.app.test_client()
            with client.session_transaction() as session_data:
                session_data['admin_logged_in'] = True

            response = client.get('/admin/api/webhook-logs')

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload['success'])
        self.assertEqual(payload['logs'][0]['event_type'], 'webhook_processed')
        self.assertEqual(payload['logs'][0]['status'], 'completed')
        self.assertEqual(payload['summary']['total_events'], 1)
        self.assertEqual(payload['summary']['webhook_completed'], 1)

    def test_admin_webhook_logs_endpoint_includes_callback_summary(self):
        self.webhook_log_manager.record_event('webhook_received', status='received')
        self.webhook_log_manager.record_event('callback_delivery', status='delivered')
        self.webhook_log_manager.record_event('callback_delivery', status='failed')

        with patch.object(app_module, 'get_webhook_log_manager', return_value=self.webhook_log_manager):
            client = app_module.app.test_client()
            with client.session_transaction() as session_data:
                session_data['admin_logged_in'] = True

            response = client.get('/admin/api/webhook-logs')

        self.assertEqual(response.status_code, 200)
        summary = response.get_json()['summary']
        self.assertEqual(summary['webhook_received'], 1)
        self.assertEqual(summary['callback_delivered'], 1)
        self.assertEqual(summary['callback_failed'], 1)
        self.assertEqual(summary['callback_success_rate'], 50.0)

    def test_crm_callback_delivery_is_persisted(self):
        response_context = self._mock_http_response(200)

        with patch.object(app_module, 'get_webhook_log_manager', return_value=self.webhook_log_manager), \
             patch.object(app_module.urllib.request, 'urlopen', return_value=response_context):
            app_module.send_crm_callback(
                'https://example.com/callback',
                {'event': 'validation.completed', 'job_id': 'job-123'},
                {},
            )

        logs = self.webhook_log_manager.get_logs()
        self.assertTrue(any(
            log['event_type'] == 'callback_delivery' and log['status'] == 'delivered'
            for log in logs
        ))

    def test_health_endpoint_includes_runtime_checks_and_stays_200(self):
        os.environ['SECRET_KEY'] = 'test-safe-secret-key-not-a-placeholder'
        os.environ['ADMIN_PASSWORD'] = 'test-safe-admin-password'
        os.environ['CRM_CONFIG_ENCRYPTION_KEY'] = Fernet.generate_key().decode()
        outbound_worker = DummyOutboundWorker()
        validation_worker = DummyValidationWorker()

        with patch.dict(app_module.app.config, {'SECRET_KEY': 'test-safe-secret-key-not-a-placeholder'}, clear=False), \
             patch.object(app_module, 'get_key_manager', return_value=MagicMock(list_keys=MagicMock(return_value=[]))), \
             patch.object(app_module, 'get_job_tracker', return_value=DummyStateManager('jobs', items={}, persisted_count=4)), \
             patch.object(app_module, 'get_crm_config_manager', return_value=DummyStateManager('configs', items={}, persisted_count=3)), \
             patch.object(app_module, 'get_lead_manager', return_value=DummyStateManager('uploads', items={}, persisted_count=2)), \
             patch.object(app_module, 'get_webhook_log_manager', return_value=self.webhook_log_manager), \
             patch.object(app_module, 'get_outbound_delivery_worker', return_value=outbound_worker), \
             patch.object(app_module, 'get_validation_worker', return_value=validation_worker):
            client = app_module.app.test_client()
            response = client.get('/health')

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload['ready'])
        self.assertIn('checks', payload)
        self.assertIn('uptime_seconds', payload)
        self.assertEqual(payload['checks']['api_key_store']['status'], 'ok')
        self.assertEqual(payload['checks']['job_tracker_store']['tracked_jobs'], 4)
        self.assertEqual(payload['checks']['crm_config_store']['total_configs'], 3)
        self.assertEqual(payload['checks']['crm_upload_store']['total_uploads'], 2)
        self.assertEqual(payload['checks']['outbound_delivery']['queue_capacity'], 500)
        self.assertEqual(payload['checks']['validation_worker']['queue_capacity'], 500)
        self.assertEqual(payload['checks']['crm_encryption']['status'], 'ok')
        self.assertEqual(payload['checks']['secret_key']['status'], 'ok')
        self.assertEqual(payload['checks']['admin_auth']['status'], 'ok')
        self.assertIn('cors', payload['checks'])

    def test_ready_endpoint_returns_503_for_misconfigured_external_kpi(self):
        os.environ['SECRET_KEY'] = 'test-safe-secret-key-not-a-placeholder'
        os.environ['ADMIN_PASSWORD'] = 'test-safe-admin-password'
        os.environ['CRM_CONFIG_ENCRYPTION_KEY'] = Fernet.generate_key().decode()
        os.environ['EXTERNAL_KPI_ENABLED'] = 'true'
        os.environ.pop('EXTERNAL_KPI_EVENT_URL', None)
        os.environ.pop('EXTERNAL_KPI_API_KEY', None)
        worker = DummyOutboundWorker()

        with patch.dict(app_module.app.config, {'SECRET_KEY': 'test-safe-secret-key-not-a-placeholder'}, clear=False), \
             patch.object(app_module, 'get_key_manager', return_value=MagicMock(list_keys=MagicMock(return_value=[]))), \
             patch.object(app_module, 'get_job_tracker', return_value=DummyStateManager('jobs')), \
             patch.object(app_module, 'get_crm_config_manager', return_value=DummyStateManager('configs')), \
             patch.object(app_module, 'get_lead_manager', return_value=DummyStateManager('uploads')), \
             patch.object(app_module, 'get_webhook_log_manager', return_value=self.webhook_log_manager), \
             patch.object(app_module, 'get_outbound_delivery_worker', return_value=worker), \
             patch.object(app_module, 'get_validation_worker', return_value=DummyValidationWorker()):
            client = app_module.app.test_client()
            ready_response = client.get('/ready')
            health_response = client.get('/health')

        self.assertEqual(ready_response.status_code, 503)
        ready_payload = ready_response.get_json()
        self.assertFalse(ready_payload['ready'])
        self.assertEqual(ready_payload['status'], 'unhealthy')
        self.assertEqual(ready_payload['checks']['external_kpi']['status'], 'misconfigured')
        self.assertIn('external_kpi', ready_payload['failures'])
        self.assertEqual(health_response.status_code, 200)

    def test_ready_endpoint_returns_503_for_missing_production_secrets(self):
        os.environ.pop('ADMIN_PASSWORD', None)
        os.environ.pop('CRM_CONFIG_ENCRYPTION_KEY', None)
        worker = DummyOutboundWorker()
        missing_creds_path = os.path.join(self.temp_dir.name, 'no_admin_creds.json')

        with patch.dict(app_module.app.config, {'SECRET_KEY': app_module.DEFAULT_SECRET_KEY}, clear=False), \
             patch.object(app_module, 'ADMIN_CREDS_FILE', missing_creds_path), \
             patch.object(app_module, 'is_production_environment', return_value=True), \
             patch.object(app_module, 'get_key_manager', return_value=MagicMock(list_keys=MagicMock(return_value=[]))), \
             patch.object(app_module, 'get_job_tracker', return_value=DummyStateManager('jobs')), \
             patch.object(app_module, 'get_crm_config_manager', return_value=DummyStateManager('configs')), \
             patch.object(app_module, 'get_lead_manager', return_value=DummyStateManager('uploads')), \
             patch.object(app_module, 'get_webhook_log_manager', return_value=self.webhook_log_manager), \
             patch.object(app_module, 'get_outbound_delivery_worker', return_value=worker), \
             patch.object(app_module, 'get_validation_worker', return_value=DummyValidationWorker()):
            client = app_module.app.test_client()
            response = client.get('/ready')

        self.assertEqual(response.status_code, 503)
        payload = response.get_json()
        self.assertEqual(payload['checks']['secret_key']['status'], 'error')
        self.assertEqual(payload['checks']['admin_auth']['status'], 'error')
        self.assertEqual(payload['checks']['crm_encryption']['status'], 'error')
        self.assertIn('secret_key', payload['failures'])
        self.assertIn('admin_auth', payload['failures'])
        self.assertIn('crm_encryption', payload['failures'])

    def test_crm_config_get_encryption_key_accepts_direct_and_legacy_formats(self):
        direct_key = Fernet.generate_key()
        legacy_key = base64.urlsafe_b64encode(direct_key).decode()

        with patch.dict(os.environ, {'CRM_CONFIG_ENCRYPTION_KEY': direct_key.decode()}, clear=False):
            encrypted = crm_config_module.encrypt_value('top-secret')
            self.assertEqual(crm_config_module.get_encryption_key(), direct_key)
            self.assertEqual(crm_config_module.decrypt_value(encrypted), 'top-secret')

        with patch.dict(os.environ, {'CRM_CONFIG_ENCRYPTION_KEY': legacy_key}, clear=False):
            encrypted = crm_config_module.encrypt_value('top-secret-legacy')
            self.assertEqual(crm_config_module.get_encryption_key(), direct_key)
            self.assertEqual(crm_config_module.decrypt_value(encrypted), 'top-secret-legacy')

    def test_crm_config_get_encryption_key_reuses_temporary_key_when_unset(self):
        with patch.dict(os.environ, {}, clear=True), \
             patch.object(crm_config_module, '_TEMP_ENCRYPTION_KEY', None), \
             patch.object(crm_config_module, '_TEMP_KEY_WARNING_SHOWN', False):
            first_key = crm_config_module.get_encryption_key()
            second_key = crm_config_module.get_encryption_key()
            encrypted = crm_config_module.encrypt_value('dev-secret')
            decrypted = crm_config_module.decrypt_value(encrypted)

        self.assertEqual(first_key, second_key)
        self.assertEqual(decrypted, 'dev-secret')

    def test_error_responses_include_request_id_header_and_payload(self):
        client = app_module.app.test_client()
        response = client.get('/missing-route-that-does-not-exist',
                              headers={app_module.REQUEST_ID_HEADER: 'req-test-abc123'})

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.headers.get(app_module.REQUEST_ID_HEADER), 'req-test-abc123')
        payload = response.get_json()
        self.assertEqual(payload.get('request_id'), 'req-test-abc123')

    def test_external_kpi_summary_endpoint_returns_polling_shape(self):
        os.environ['API_AUTH_ENABLED'] = 'false'
        self.webhook_log_manager.record_event('webhook_received', status='received', email_count=3)
        self.webhook_log_manager.record_event('webhook_processed', status='completed', email_count=3)
        self.webhook_log_manager.record_event('callback_delivery', status='delivered', source='crm_callback')

        with patch.object(app_module, 'get_webhook_log_manager', return_value=self.webhook_log_manager):
            client = app_module.app.test_client()
            response = client.get('/api/integrations/kpi-summary?range=7d&limit=2')

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload['app_slug'], 'email-validator')
        self.assertEqual(payload['range'], '7d')
        self.assertIn('totals', payload)
        self.assertIn('features', payload)
        self.assertIn('recent_activity', payload)
        self.assertEqual(payload['totals']['webhook_received'], 1)
        self.assertEqual(payload['totals']['webhook_completed'], 1)
        self.assertEqual(payload['totals']['callback_delivered'], 1)
        self.assertEqual(len(payload['recent_activity']), 2)

    def test_external_kpi_event_delivery_uses_switchbox_header_and_dedupes(self):
        os.environ['EXTERNAL_KPI_ENABLED'] = 'true'
        os.environ['EXTERNAL_KPI_EVENT_URL'] = 'https://command-center.example/api/v1/events'
        os.environ['EXTERNAL_KPI_API_KEY'] = 'switchbox-secret'
        os.environ['EXTERNAL_KPI_APP_SLUG'] = 'email-validator-prod'

        event_record = self.webhook_log_manager.record_event(
            'webhook_processed',
            status='completed',
            email_count=4,
            job_id='job-kpi-1',
        )
        response_context = self._mock_http_response(202)

        with patch.object(app_module, 'get_webhook_log_manager', return_value=self.webhook_log_manager), \
             patch.object(app_module.urllib.request, 'urlopen', return_value=response_context) as urlopen_mock:
            first_result = app_module.deliver_external_kpi_event(event_record)
            second_result = app_module.deliver_external_kpi_event(event_record)

        self.assertTrue(first_result)
        self.assertTrue(second_result)
        self.assertEqual(urlopen_mock.call_count, 1)

        request_object = urlopen_mock.call_args.args[0]
        header_map = {key.lower(): value for key, value in request_object.header_items()}
        self.assertEqual(request_object.full_url, 'https://command-center.example/api/v1/events')
        self.assertEqual(header_map['x-switchbox-key'], 'switchbox-secret')
        self.assertEqual(json.loads(request_object.data.decode('utf-8'))['app_slug'], 'email-validator-prod')

    def test_start_external_kpi_delivery_queues_worker_job(self):
        os.environ['EXTERNAL_KPI_ENABLED'] = 'true'
        os.environ['EXTERNAL_KPI_EVENT_URL'] = 'https://command-center.example/api/v1/events'
        os.environ['EXTERNAL_KPI_API_KEY'] = 'switchbox-secret'

        event_record = self.webhook_log_manager.record_event('webhook_processed', status='completed')

        with patch.object(app_module, 'dispatch_outbound_delivery', return_value=True) as dispatch_mock:
            app_module.start_external_kpi_delivery(event_record)

        self.assertEqual(dispatch_mock.call_count, 1)
        self.assertIs(dispatch_mock.call_args.args[0], app_module.deliver_external_kpi_event)
        self.assertEqual(dispatch_mock.call_args.args[1], event_record)
        self.assertEqual(dispatch_mock.call_args.kwargs['job_name'], 'external_kpi_delivery')

    def test_start_callback_delivery_queues_worker_job(self):
        with patch.object(app_module, 'get_webhook_log_manager', return_value=self.webhook_log_manager), \
             patch.object(app_module, 'dispatch_outbound_delivery', return_value=True) as dispatch_mock:
            app_module.start_callback_delivery(
                'https://example.com/callback',
                {'event': 'validation.completed'},
                delivery_context={'job_id': 'job-queue-1', 'idempotency_key': 'idem-queue-1'},
            )

        self.assertEqual(dispatch_mock.call_count, 1)
        self.assertEqual(dispatch_mock.call_args.kwargs['job_name'], 'webhook_callback_delivery')
        logs = self.webhook_log_manager.get_logs()
        self.assertTrue(any(
            log['event_type'] == 'callback_delivery' and log['status'] == 'queued'
            for log in logs
        ))

    def test_start_crm_callback_delivery_queues_worker_job(self):
        with patch.object(app_module, 'dispatch_outbound_delivery', return_value=True) as dispatch_mock:
            app_module.start_crm_callback_delivery(
                'https://example.com/callback',
                {'event': 'validation.completed', 'job_id': 'job-queued-crm'},
                {'callback_signature_secret': 'secret'},
            )

        self.assertEqual(dispatch_mock.call_count, 1)
        self.assertIs(dispatch_mock.call_args.args[0], app_module.send_crm_callback)
        self.assertEqual(dispatch_mock.call_args.args[1], 'https://example.com/callback')
        self.assertEqual(dispatch_mock.call_args.kwargs['job_name'], 'crm_callback_delivery')

    def test_upload_endpoint_queues_validation_job(self):
        tracker = MagicMock()
        tracker.check_duplicates.return_value = {
            'new_emails': ['user@example.com'],
            'duplicate_emails': [],
        }
        job_tracker = MagicMock()
        job_tracker.create_job.return_value = 'job-upload-1'

        with patch.object(app_module, 'parse_file', return_value={
                'emails': ['user@example.com'],
                'summary': {
                    'file_info': {'file_type': 'csv'},
                    'extraction_stats': {'emails_extracted': 1},
                },
            }), \
             patch.object(app_module, 'get_tracker', return_value=tracker), \
             patch.object(app_module, 'get_job_tracker', return_value=job_tracker), \
             patch.object(app_module, 'dispatch_validation_job', return_value=True) as dispatch_mock:
            client = app_module.app.test_client()
            response = client.post(
                '/upload',
                data={
                    'validate': 'true',
                    'include_smtp': 'false',
                    'files[]': (io.BytesIO(b'email\nuser@example.com\n'), 'leads.csv'),
                },
                content_type='multipart/form-data',
            )

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload['job_id'], 'job-upload-1')
        self.assertEqual(payload['validation_status'], 'in_progress')
        self.assertEqual(dispatch_mock.call_count, 1)
        self.assertTrue(callable(dispatch_mock.call_args.args[0]))
        self.assertEqual(dispatch_mock.call_args.kwargs['job_name'], 'upload_validation')

    def test_crm_auto_upload_queues_validation_job(self):
        config_manager = MagicMock()
        config_manager.get_config.return_value = {
            'premium_features': {'auto_validate': True},
            'settings': {'enable_smtp': True},
        }
        lead_manager = MagicMock()
        lead_manager.create_upload.return_value = {'upload_id': 'upload-auto-1'}
        job_tracker = MagicMock()

        with patch.object(app_module, 'get_crm_config_manager', return_value=config_manager), \
             patch.object(app_module, 'get_lead_manager', return_value=lead_manager), \
             patch.object(app_module, 'get_job_tracker', return_value=job_tracker), \
             patch.object(app_module, 'dispatch_validation_job', return_value=True) as dispatch_mock:
            client = app_module.app.test_client()
            response = client.post('/api/crm/leads/upload', json={
                'crm_id': 'crm-1',
                'crm_vendor': 'salesforce',
                'validation_mode': 'auto',
                'emails': ['user@example.com'],
                'crm_context': [],
            })

        self.assertEqual(response.status_code, 202)
        payload = response.get_json()
        lead_manager.start_validation.assert_called_once_with('upload-auto-1', payload['job_id'])
        self.assertEqual(dispatch_mock.call_count, 1)
        self.assertTrue(callable(dispatch_mock.call_args.args[0]))
        self.assertEqual(dispatch_mock.call_args.kwargs['job_name'], 'crm_auto_validation')

    def test_crm_manual_validation_queues_validation_job(self):
        lead_manager = MagicMock()
        lead_manager.get_upload.return_value = {
            'upload_id': 'upload-manual-1',
            'status': 'pending_validation',
            'validation_mode': 'manual',
            'crm_id': 'crm-1',
            'crm_vendor': 'salesforce',
            'emails': ['user@example.com'],
            'crm_context': [],
            'settings': {'enable_smtp': True},
        }
        job_tracker = MagicMock()

        with patch.object(app_module, 'get_lead_manager', return_value=lead_manager), \
             patch.object(app_module, 'get_job_tracker', return_value=job_tracker), \
             patch.object(app_module, 'dispatch_validation_job', return_value=True) as dispatch_mock:
            client = app_module.app.test_client()
            response = client.post('/api/crm/leads/upload-manual-1/validate')

        self.assertEqual(response.status_code, 202)
        payload = response.get_json()
        lead_manager.start_validation.assert_called_once_with('upload-manual-1', payload['job_id'])
        self.assertEqual(dispatch_mock.call_count, 1)
        self.assertTrue(callable(dispatch_mock.call_args.args[0]))
        self.assertEqual(dispatch_mock.call_args.kwargs['job_name'], 'crm_manual_validation')


    def test_webhook_log_manager_supports_postgres_runtime_state(self):
        """WebhookLogManager stores and retrieves events and idempotency keys via Postgres."""
        os.environ['RUNTIME_STATE_BACKEND'] = 'postgres'

        with patch('modules.webhook_log_manager.postgres_transaction', self._fake_postgres_transaction):
            manager = WebhookLogManager(os.path.join(self.temp_dir.name, 'wh_pg.json'))
            event = manager.record_event('webhook_received', job_id='job-wh-1')
            manager.store_idempotent_response(
                idempotency_key='idem-1',
                request_hash='abc123',
                response_status=202,
                response_body={'queued': True},
            )
            fetched_idem = manager.get_idempotent_response('idem-1')
            logs = manager.get_logs()
            summary = manager.get_summary()

        self.assertEqual(event['event_type'], 'webhook_received')
        self.assertIsNotNone(fetched_idem)
        self.assertEqual(fetched_idem['response_status'], 202)
        self.assertEqual(len(logs), 1)
        self.assertEqual(summary['webhook_received'], 1)
        self.assertEqual(summary['total_idempotency_keys'], 1)

    def test_crm_config_manager_supports_postgres_runtime_state(self):
        """CRMConfigManager stores, updates, and deletes configs via Postgres."""
        os.environ['RUNTIME_STATE_BACKEND'] = 'postgres'
        stable_key = Fernet.generate_key()
        manager = crm_config_module.CRMConfigManager(
            config_file=os.path.join(self.temp_dir.name, 'crm_pg.json')
        )

        with patch('modules.crm_config.postgres_transaction', self._fake_postgres_transaction), \
             patch.object(crm_config_module, 'get_encryption_key', return_value=stable_key):
            created = manager.create_config('crm-pg-1', {
                'crm_vendor': 'switchbox',
                'settings': {
                    's3_delivery': {
                        'enabled': True,
                        'secret_access_key': 'super-secret',
                    }
                }
            })
            fetched = manager.get_config('crm-pg-1')
            updated = manager.update_config('crm-pg-1', {'settings': {'auto_validate': True}})
            deleted = manager.delete_config('crm-pg-1')
            missing = manager.get_config('crm-pg-1')

        self.assertIsNotNone(created)
        self.assertEqual(created['crm_vendor'], 'switchbox')
        self.assertEqual(fetched['settings']['s3_delivery']['secret_access_key'], 'super-secret')
        self.assertTrue(updated['settings']['auto_validate'])
        self.assertTrue(deleted)
        self.assertIsNone(missing)

    def test_api_key_manager_bootstraps_json_state_into_postgres(self):
        db_file = os.path.join(self.temp_dir.name, 'api_keys_bootstrap.json')
        with open(db_file, 'w', encoding='utf-8') as handle:
            json.dump({
                'keys': {
                    'ak_existing': {
                        'key_hash': 'existing-hash',
                        'name': 'Existing Key',
                        'created_at': '2026-03-17T00:00:00',
                        'active': True,
                        'rate_limit_per_minute': 25,
                        'usage_total': 7,
                        'window_start': None,
                        'window_count': 0,
                    }
                }
            }, handle)

        with patch.object(api_auth, 'use_postgres_runtime_state', return_value=True), \
             patch.object(api_auth, 'postgres_transaction', self._fake_postgres_transaction), \
             patch.object(api_auth, 'get_runtime_state_table_name', return_value='emailval_api_keys'):
            manager = api_auth.APIKeyManager(db_file=db_file)
            listed = manager.list_keys()
            usage = manager.get_usage('ak_existing')

        self.assertEqual({item['key_id'] for item in listed}, {'ak_existing'})
        self.assertEqual(usage['rate_limit_per_minute'], 25)
        self.assertEqual(usage['usage_total'], 7)
        self.assertIn('ak_existing', self.fake_postgres_store['emailval_api_keys'])

    def test_job_tracker_bootstraps_json_state_into_postgres(self):
        jobs_file = os.path.join(self.temp_dir.name, 'validation_jobs_bootstrap.json')
        with open(jobs_file, 'w', encoding='utf-8') as handle:
            json.dump({
                'job_existing': {
                    'job_id': 'job_existing',
                    'status': 'running',
                    'total_emails': 100,
                    'validated_count': 40,
                    'valid_count': 35,
                    'invalid_count': 5,
                    'disposable_count': 0,
                    'role_based_count': 2,
                    'personal_count': 33,
                    'started_at': '2026-03-17T00:00:00',
                    'completed_at': None,
                    'session_info': {'source': 'bootstrap'},
                    'webhook_url': None,
                    'error': None,
                }
            }, handle)

        with patch('modules.job_tracker.use_postgres_runtime_state', return_value=True), \
             patch('modules.job_tracker.postgres_transaction', self._fake_postgres_transaction), \
             patch('modules.job_tracker.get_runtime_state_table_name', return_value='emailval_validation_jobs'):
            tracker = JobTracker(data_file=jobs_file)
            job = tracker.get_job('job_existing')

        self.assertIsNotNone(job)
        self.assertEqual(job['status'], 'running')
        self.assertEqual(job['validated_count'], 40)
        self.assertIn('job_existing', self.fake_postgres_store['emailval_validation_jobs'])

    def test_job_tracker_count_jobs_uses_postgres_state(self):
        with patch('modules.job_tracker.use_postgres_runtime_state', return_value=True), \
             patch('modules.job_tracker.postgres_transaction', self._fake_postgres_transaction), \
             patch('modules.job_tracker.get_runtime_state_table_name', return_value='emailval_validation_jobs'):
            tracker = JobTracker(data_file=os.path.join(self.temp_dir.name, 'validation_jobs.json'))
            tracker.create_job(total_emails=5, job_id='job_pg_count_1')
            tracker.create_job(total_emails=7, job_id='job_pg_count_2')

            self.assertEqual(tracker.count_jobs(), 2)

    def test_email_tracker_bootstraps_json_state_into_postgres(self):
        db_file = os.path.join(self.temp_dir.name, 'email_history_bootstrap.json')
        with open(db_file, 'w', encoding='utf-8') as handle:
            json.dump({
                'emails': {
                    'existing@example.com': {
                        'first_seen': '2026-03-17T00:00:00',
                        'last_seen': '2026-03-17T00:10:00',
                        'send_count': 2,
                        'validation_count': 2,
                        'valid': True,
                        'type': 'personal',
                        'is_disposable': False,
                        'is_role_based': False,
                        'last_validated': '2026-03-17T00:10:00',
                        'status': 'valid',
                    }
                },
                'sessions': [{'source': 'bootstrap'}],
                'stats': {
                    'total_emails_tracked': 1,
                    'total_uploads': 1,
                    'total_duplicates_prevented': 0,
                }
            }, handle)

        with patch('modules.email_tracker.use_postgres_runtime_state', return_value=True), \
             patch('modules.email_tracker.postgres_transaction', self._fake_postgres_transaction), \
             patch('modules.email_tracker.get_runtime_state_table_name', return_value='emailval_email_history'):
            tracker = EmailTracker(db_file=db_file)
            tracked = tracker.get_email('existing@example.com')
            stats = tracker.get_stats()

        self.assertIsNotNone(tracked)
        self.assertTrue(tracked['valid'])
        self.assertEqual(stats['total_unique_emails'], 1)
        self.assertEqual(stats['total_upload_sessions'], 1)
        self.assertIn('default', self.fake_postgres_store['emailval_email_history'])

    def test_lead_manager_bootstraps_json_state_into_postgres(self):
        uploads_file = os.path.join(self.temp_dir.name, 'crm_uploads_bootstrap.json')
        with open(uploads_file, 'w', encoding='utf-8') as handle:
            json.dump({
                'upl_existing': {
                    'upload_id': 'upl_existing',
                    'crm_id': 'crm-bootstrap',
                    'crm_vendor': 'switchbox',
                    'validation_mode': 'manual',
                    'status': 'pending_validation',
                    'email_count': 1,
                    'emails': ['existing-lead@example.com'],
                    'crm_context': [],
                    'settings': {},
                    'job_id': None,
                    'results': None,
                    's3_delivery': None,
                    'created_at': '2026-03-17T00:00:00',
                    'updated_at': '2026-03-17T00:00:00',
                    'validated_at': None,
                }
            }, handle)

        with patch('modules.lead_manager.use_postgres_runtime_state', return_value=True), \
             patch('modules.lead_manager.postgres_transaction', self._fake_postgres_transaction), \
             patch('modules.lead_manager.get_runtime_state_table_name', return_value='emailval_crm_uploads'):
            manager = LeadManager(uploads_file=uploads_file)
            upload = manager.get_upload('upl_existing')
            uploads = manager.get_uploads_by_crm('crm-bootstrap')

        self.assertIsNotNone(upload)
        self.assertEqual(upload['emails'], ['existing-lead@example.com'])
        self.assertEqual(len(uploads), 1)
        self.assertIn('upl_existing', self.fake_postgres_store['emailval_crm_uploads'])

    def test_lead_manager_count_uploads_uses_postgres_state(self):
        with patch('modules.lead_manager.use_postgres_runtime_state', return_value=True), \
             patch('modules.lead_manager.postgres_transaction', self._fake_postgres_transaction), \
             patch('modules.lead_manager.get_runtime_state_table_name', return_value='emailval_crm_uploads'):
            manager = LeadManager(uploads_file=os.path.join(self.temp_dir.name, 'crm_uploads.json'))
            manager.create_upload('crm-1', 'switchbox', ['one@example.com'], [])
            manager.create_upload('crm-1', 'switchbox', ['two@example.com'], [])

            self.assertEqual(manager.count_uploads(), 2)

    def test_webhook_log_manager_bootstraps_json_state_into_postgres(self):
        os.environ['RUNTIME_STATE_BACKEND'] = 'postgres'
        logs_file = os.path.join(self.temp_dir.name, 'wh_bootstrap.json')
        with open(logs_file, 'w', encoding='utf-8') as handle:
            json.dump({
                'events': [{
                    'event_id': 'wh_existing',
                    'timestamp': '2026-03-17T00:00:00',
                    'event_type': 'webhook_received',
                    'status': 'received',
                }],
                'idempotency_keys': {
                    'idem-existing': {
                        'idempotency_key': 'idem-existing',
                        'request_hash': 'hash-existing',
                        'response_status': 200,
                        'response_body': {'ok': True},
                        'response_headers': {},
                        'stored_at': '2026-03-17T00:00:00',
                    }
                },
                'external_deliveries': {},
            }, handle)

        with patch('modules.webhook_log_manager.postgres_transaction', self._fake_postgres_transaction):
            manager = WebhookLogManager(logs_file)
            events = manager.get_events()
            idem = manager.get_idempotent_response('idem-existing')

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['event_id'], 'wh_existing')
        self.assertEqual(idem['response_status'], 200)
        self.assertIn('emailval_webhook_logs', self.fake_postgres_store)

    def test_crm_config_manager_bootstraps_json_state_into_postgres(self):
        os.environ['RUNTIME_STATE_BACKEND'] = 'postgres'
        config_file = os.path.join(self.temp_dir.name, 'crm_bootstrap.json')
        with open(config_file, 'w', encoding='utf-8') as handle:
            json.dump({
                'crm-existing': {
                    'crm_id': 'crm-existing',
                    'crm_vendor': 'salesforce',
                    'api_key': None,
                    'settings': {},
                    'premium_features': {'auto_validate': False},
                    'created_at': '2026-03-17T00:00:00',
                    'updated_at': '2026-03-17T00:00:00',
                }
            }, handle)

        manager = crm_config_module.CRMConfigManager(config_file=config_file)
        with patch('modules.crm_config.postgres_transaction', self._fake_postgres_transaction):
            fetched = manager.get_config('crm-existing')

        self.assertIsNotNone(fetched)
        self.assertEqual(fetched['crm_vendor'], 'salesforce')
        self.assertIn('emailval_crm_configs', self.fake_postgres_store)
        self.assertIn('crm-existing', self.fake_postgres_store['emailval_crm_configs'])

    def test_crm_config_manager_count_configs_uses_postgres_state(self):
        os.environ['RUNTIME_STATE_BACKEND'] = 'postgres'
        config_file = os.path.join(self.temp_dir.name, 'crm_counts.json')
        stable_key = Fernet.generate_key()
        manager = crm_config_module.CRMConfigManager(config_file=config_file)

        with patch('modules.crm_config.postgres_transaction', self._fake_postgres_transaction), \
             patch.object(crm_config_module, 'get_encryption_key', return_value=stable_key):
            manager.create_config('crm-count-1', {'crm_vendor': 'switchbox'})
            manager.create_config('crm-count-2', {'crm_vendor': 'hubspot'})

            self.assertEqual(manager.count_configs(), 2)


if __name__ == '__main__':
    unittest.main()