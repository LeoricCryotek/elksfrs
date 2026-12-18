# -*- coding: utf-8 -*-
"""Excel-placeholder adoption, read-only lookups, vendor/bill/check push to QuickBooks (fake QuickBooks)."""
import datetime
import json
from unittest import SkipTest
from unittest.mock import MagicMock, patch

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests.common import TransactionCase, tagged

from odoo.addons.elksfrs.models.qbo import api as qapi


def _resp(data, status=200):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = data
    r.headers = {'intuit_tid': 'tid-test'}
    return r


class FakeQBO:
    """Answers the handful of QuickBooks calls the connector makes and remembers what was sent"""
    def __init__(self):
        self.sent = []

    def __call__(self, method, url, params=None, json=None, **kw):
        self.sent.append((method, url.rsplit('/', 1)[-1], params, json))
        q = (params or {}).get('query', '')
        if method == 'GET' and 'FROM Vendor' in q:
            return _resp({'QueryResponse': {}})
        if method == 'GET' and 'FROM Bill' in q:
            return _resp({'QueryResponse': {}})
        if method == 'GET' and 'FROM Purchase' in q:
            return _resp({'QueryResponse': {'Purchase': [{'Id': '9', 'TotalAmt': 12.5}]}})
        if method == 'POST' and url.endswith('/vendor'):
            return _resp({'Vendor': {'Id': '501', 'DisplayName': json['DisplayName']}})
        if method == 'POST' and url.endswith('/bill'):
            return _resp({'Bill': {'Id': '777'}})
        if method == 'GET' and url.endswith('/bill/777'):
            return _resp({'Bill': {'Id': '777', 'Balance': 120.0, 'VendorRef': {'value': '501'}}})
        if method == 'POST' and url.endswith('/billpayment'):
            return _resp({'BillPayment': {'Id': '888'}})
        return _resp({'Fault': {'Error': [{'Message': 'unexpected', 'Detail': url}]}}, 400)


@tagged('post_install', '-at_install')
class TestQboPush(TransactionCase):

    def setUp(self):
        super().setUp()
        Conn = self.env['elks.qbo.connection'].with_context(active_test=False)
        Conn.search([]).write({'active': False})
        self.conn = Conn.search([], limit=1) or Conn.create({'name': 'T'})
        self.conn.write({'active': True, 'connected': True, 'realm_id': '123', 'access_token': 'a', 'refresh_token': 'r',
                         'client_id': 'c', 'client_secret': 's', 'environment': 'production',
                         'expires_at': fields.Datetime.now() + datetime.timedelta(hours=1), 'company_id': self.env.company.id})
        A = self.env['elks.account']
        self.exp = A.create({'code': '40226', 'name': 'Test Bar Supplies', 'account_type': 'expense', 'is_header': False}) \
            if not A.search([('code', '=', '40226')], limit=1) else A.search([('code', '=', '40226')], limit=1)
        self.bank = A.search([('code', '=', '10201')], limit=1) or A.create(
            {'code': '10201', 'name': 'Test Checking', 'account_type': 'bank', 'is_header': False})

    def test_placeholders_adopted(self):
        Map = self.env['elks.qbo.account.map']
        ph = Map.create({'connection_id': self.conn.id, 'qbo_id': 'EXCEL-10104A', 'name': '10104.A x', 'account_id': self.bank.id})
        self.assertEqual(self.conn._placeholder_for('Account', {'Id': '55', 'AcctNum': '10104.A', 'Name': 'Bar Till'}), ph)
        v = self.env['elks.qbo.vendor.map'].create({'connection_id': self.conn.id, 'qbo_id': 'NAME:530 Media', 'name': '530 Media'})
        self.assertEqual(self.conn._placeholder_for('Vendor', {'Id': '7', 'DisplayName': '530 media'}), v)
        self.assertFalse(self.conn._placeholder_for('Vendor', {'Id': '8', 'DisplayName': 'Someone Else'}))

    def test_lookup_read_only_and_filtered(self):
        fake = FakeQBO()
        with patch.object(qapi.requests, 'request', side_effect=fake):
            got = self.env['elks.qbo.connection'].qbo_lookup('Purchase', "WHERE TxnDate >= '2026-11-21'")
            self.assertEqual(got['count'], 1)
            self.assertTrue(all(m == 'GET' for m, *_ in fake.sent))
            with self.assertRaises(UserError):
                self.env['elks.qbo.connection'].qbo_lookup('Purchase', "WHERE x = 1; DELETE")
            with self.assertRaises(UserError):
                self.env['elks.qbo.connection'].qbo_lookup('Employee')

    def test_bill_then_check(self):
        PO = self.env['purchase.order']
        if 'x_elks_account_id' not in self.env['purchase.order.line']._fields:
            raise SkipTest('needs elkspurchase (GL account on PO lines)')
        Map = self.env['elks.qbo.account.map']
        Map.create({'connection_id': self.conn.id, 'qbo_id': '61', 'name': '40226 Bar Supplies', 'source_type': 'Expense', 'account_id': self.exp.id})
        bank = Map.create({'connection_id': self.conn.id, 'qbo_id': '35', 'name': 'Checking', 'source_type': 'Bank', 'account_id': self.bank.id})
        vendor = self.env['res.partner'].create({'name': 'Test Vendor Co', 'is_company': True})
        prod = self.env['product.product'].create({'name': 'Supplies'})
        po = PO.create({'partner_id': vendor.id, 'order_line': [
            (0, 0, {'product_id': prod.id, 'name': 'Cups', 'product_qty': 1, 'price_unit': 70.0, 'tax_ids': [(6, 0, [])], 'x_elks_account_id': self.exp.id}),
            (0, 0, {'product_id': prod.id, 'name': 'Straws', 'product_qty': 1, 'price_unit': 50.0, 'tax_ids': [(6, 0, [])], 'x_elks_account_id': self.exp.id})]})
        if 'x_approval_state' in po._fields:
            po.x_approval_state = 'approved'
        fake = FakeQBO()
        with patch.object(qapi.requests, 'request', side_effect=fake):
            po.action_qbo_create_bill()
            self.assertEqual(po.x_qbo_bill_id, '777')
            bill = [j for m, path, p, j in fake.sent if m == 'POST' and path == 'bill'][0]
            self.assertEqual(bill['DocNumber'], po.name[:21])
            self.assertEqual([l['Amount'] for l in bill['Line']], [70.0, 50.0])
            self.assertEqual(bill['VendorRef'], {'value': '501'})
            with self.assertRaises(UserError):
                po.action_qbo_create_bill()  # one bill per PO
            wiz = self.env['elks.qbo.pay.check'].create({'purchase_id': po.id, 'bank_map_id': bank.id, 'paid_by': 'check'})
            wiz.action_pay()
            pay = [j for m, path, p, j in fake.sent if m == 'POST' and path == 'billpayment'][0]
            self.assertEqual(pay['CheckPayment'], {'BankAccountRef': {'value': '35'}, 'PrintStatus': 'NeedToPrint'})
            self.assertEqual(pay['Line'][0]['LinkedTxn'], [{'TxnId': '777', 'TxnType': 'Bill'}])
        self.assertEqual(po.x_qbo_payment_id, '888')
        je = self.env['elks.journal.entry'].search([('entry_number', '=', 'QBO-BillPayment-888')])
        self.assertEqual(je.state, 'posted')
        self.assertEqual(je.purchase_id, po)
        self.assertAlmostEqual(sum(je.line_ids.mapped('debit')), 120.0)

    def test_not_floor_approved_refused(self):
        if 'x_approval_state' not in self.env['purchase.order']._fields:
            raise SkipTest('needs elkspurchase')
        po = self.env['purchase.order'].create({'partner_id': self.env['res.partner'].create({'name': 'V'}).id})
        with self.assertRaises(UserError):
            po.action_qbo_create_bill()


    def _billed_po(self, paid_by=None):
        if 'x_elks_account_id' not in self.env['purchase.order.line']._fields:
            raise SkipTest('needs elkspurchase')
        Map = self.env['elks.qbo.account.map']
        Map.create({'connection_id': self.conn.id, 'qbo_id': '61', 'name': '40226 Bar Supplies', 'source_type': 'Expense', 'account_id': self.exp.id})
        bank = Map.create({'connection_id': self.conn.id, 'qbo_id': '35', 'name': 'Checking', 'source_type': 'Bank', 'account_id': self.bank.id})
        card_acct = self.env['elks.account'].create({'code': '21299', 'name': 'Test Lodge Card', 'account_type': 'liability', 'is_header': False})
        card = Map.create({'connection_id': self.conn.id, 'qbo_id': '41', 'name': 'P1FCU Card', 'source_type': 'Credit Card', 'account_id': card_acct.id})
        vendor = self.env['res.partner'].create({'name': 'Autopay Vendor', 'is_company': True, 'x_qbo_paid_by': paid_by})
        po = self.env['purchase.order'].create({'partner_id': vendor.id, 'order_line': [
            (0, 0, {'product_id': self.env['product.product'].create({'name': 'Svc'}).id, 'name': 'Service', 'product_qty': 1,
                    'price_unit': 120.0, 'tax_ids': [(6, 0, [])], 'x_elks_account_id': self.exp.id})]})
        if 'x_approval_state' in po._fields:
            po.x_approval_state = 'approved'
        return po, bank, card

    def test_vendor_paid_by_card_never_prints(self):
        po, bank, card = self._billed_po('card')
        self.assertEqual(po.x_qbo_paid_by, 'card', 'PO starts from the vendor')
        fake = FakeQBO()
        with patch.object(qapi.requests, 'request', side_effect=fake):
            po.action_qbo_create_bill()
            wiz = self.env['elks.qbo.pay.check'].with_context(default_purchase_id=po.id).create({'purchase_id': po.id, 'bank_map_id': card.id})
            self.assertEqual(wiz.paid_by, 'card')
            chk = self.env['elks.qbo.pay.check'].create({'purchase_id': po.id, 'bank_map_id': bank.id, 'paid_by': 'check'})
            with self.assertRaises(UserError):
                chk.action_pay()  # a card vendor gets no printed check unless ticked by hand
            wiz.action_pay()
            pay = [j for m, path, p, j in fake.sent if m == 'POST' and path == 'billpayment'][0]
        self.assertEqual(pay['PayType'], 'CreditCard')
        self.assertEqual(pay['CreditCardPayment'], {'CCAccountRef': {'value': '41'}})
        self.assertNotIn('CheckPayment', pay)

    def test_ach_no_print_and_override(self):
        po, bank, card = self._billed_po('ach')
        fake = FakeQBO()
        with patch.object(qapi.requests, 'request', side_effect=fake):
            po.action_qbo_create_bill()
            self.env['elks.qbo.pay.check'].create({'purchase_id': po.id, 'bank_map_id': bank.id, 'paid_by': 'check',
                                                   'print_override': True}).action_pay()
            pay = [j for m, path, p, j in fake.sent if m == 'POST' and path == 'billpayment'][0]
        self.assertEqual(pay['CheckPayment']['PrintStatus'], 'NeedToPrint', 'printed only because it was chosen by hand')
        po2, bank2, _c = po, bank, card
        wiz = self.env['elks.qbo.pay.check'].new({'purchase_id': po.id, 'bank_map_id': bank.id, 'paid_by': 'ach'})
        self.assertEqual(wiz._pay_method(), {'PayType': 'Check', 'DocNumber': 'ACH',
                                              'CheckPayment': {'BankAccountRef': {'value': '35'}, 'PrintStatus': 'NotSet'}})
