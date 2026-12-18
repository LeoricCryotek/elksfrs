# -*- coding: utf-8 -*-
"""OAuth endpoints from Intuit's discovery document (with fallback) and intuit_tid capture."""
from unittest.mock import MagicMock, patch

from odoo.tests.common import TransactionCase, tagged

from odoo.addons.elksfrs.models.qbo import connection as qc


def _resp(status=200, json_data=None, headers=None):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = json_data or {}
    r.headers = headers or {}
    return r


@tagged('post_install', '-at_install')
class TestQboDiscovery(TransactionCase):

    def setUp(self):
        super().setUp()
        qc._discovery_cache.clear()

    def test_reads_discovery_document(self):
        doc = {'authorization_endpoint': 'https://appcenter.intuit.com/connect/oauth2/v2',
               'token_endpoint': 'https://oauth.platform.intuit.com/oauth2/v2/tokens/bearer',
               'revocation_endpoint': 'https://developer.api.intuit.com/v2/oauth2/tokens/revoke'}
        with patch.object(qc.requests, 'get', return_value=_resp(json_data=doc)) as get:
            got = qc.intuit_endpoints('sandbox')
            self.assertEqual(got['token_endpoint'], doc['token_endpoint'])
            self.assertIn('openid_sandbox_configuration', get.call_args[0][0])
            qc.intuit_endpoints('sandbox')
            self.assertEqual(get.call_count, 1, 'cached for a day')

    def test_falls_back_and_rejects_foreign_hosts(self):
        with patch.object(qc.requests, 'get', side_effect=qc.requests.RequestException('down')):
            self.assertEqual(qc.intuit_endpoints('production'), qc.FALLBACK_ENDPOINTS)
        qc._discovery_cache.clear()
        bad = {'token_endpoint': 'https://evil.example.com/token', 'authorization_endpoint': 'http://appcenter.intuit.com/x'}
        with patch.object(qc.requests, 'get', return_value=_resp(json_data=bad)):
            got = qc.intuit_endpoints('production')
        self.assertEqual(got['token_endpoint'], qc.TOKEN_URL)
        self.assertEqual(got['authorization_endpoint'], qc.FALLBACK_ENDPOINTS['authorization_endpoint'])

    def test_intuit_tid_kept_and_in_error(self):
        conn = self.env['elks.qbo.connection'].create({'name': 'T', 'client_id': 'x', 'client_secret': 'y'})
        self.assertEqual(qc.intuit_tid(_resp(headers={'intuit_tid': 'abc-123'})), 'abc-123')
        with patch.object(qc, 'intuit_endpoints', return_value=qc.FALLBACK_ENDPOINTS), \
                patch.object(qc.requests, 'post', return_value=_resp(status=401, headers={'intuit_tid': 'tid-401'})):
            with self.assertRaisesRegex(Exception, 'tid-401'):
                conn._token({'grant_type': 'refresh_token', 'refresh_token': 'r'})
