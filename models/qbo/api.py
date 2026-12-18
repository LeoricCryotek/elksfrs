"""QuickBooks API helpers on the connection: authenticated calls, read-only lookups for Elroy, vendor push.

HUMAN: Elroy (and anyone in Elks FRS / User) can look things up in QuickBooks live — purchases, checks,
bills, bill payments, vendors, accounts and the standard reports — without a sync. Lookups never change
anything in QuickBooks. Pushing vendors (and bills / check payments, see bill_push.py) is for FRS
managers only and only ever creates records; nothing is deleted.
AI: every call goes through Connection._api(), which refreshes the token, sends minorversion, keeps the
intuit_tid and turns QuickBooks Faults into a UserError with Intuit's message.
"""
import re
from datetime import timedelta

import requests
from odoo import api, fields, models, _
from odoo.exceptions import AccessError, UserError

from .connection import intuit_tid

MINORVERSION = '75'
LOOKUP_ENTITIES = ('Account', 'Vendor', 'Purchase', 'Bill', 'BillPayment', 'Deposit', 'JournalEntry',
                   'Transfer', 'VendorCredit', 'Class', 'Item', 'Term')
LOOKUP_REPORTS = ('TransactionList', 'BalanceSheet', 'ProfitAndLoss', 'GeneralLedger', 'BudgetSummary', 'TrialBalance')
_SAFE_WHERE = re.compile(r"^[\w\s'=<>!.,:%\-()/&@#]*$")


def qbo_quote(text):
    """A value inside a QuickBooks query string literal"""
    return (text or '').replace('\\', '\\\\').replace("'", "\\'")


class Connection(models.Model):
    _inherit = 'elks.qbo.connection'

    def _host(self):
        return 'sandbox-quickbooks.api.intuit.com' if self.environment == 'sandbox' else 'quickbooks.api.intuit.com'

    def _api(self, method, path, payload=None, params=None, what=None):
        """Authenticated QuickBooks call → parsed JSON (raises UserError with Intuit's message on failure)"""
        self.ensure_one()
        conn = self.sudo()
        if not conn.connected or not conn.realm_id or not conn.realm_id.isdigit():
            raise UserError(_('Connect QuickBooks first.'))
        if not conn.expires_at or conn.expires_at <= fields.Datetime.now() + timedelta(minutes=5):
            conn._token({'grant_type': 'refresh_token', 'refresh_token': conn.refresh_token})
        url = 'https://%s/v3/company/%s/%s' % (conn._host(), conn.realm_id, path.lstrip('/'))
        query = dict(params or {}, minorversion=MINORVERSION)
        try:
            response = requests.request(method, url, params=query, json=payload, timeout=60, headers={
                'Accept': 'application/json', 'Content-Type': 'application/json',
                'Authorization': 'Bearer ' + conn.access_token})
        except requests.RequestException:
            raise UserError(_('QuickBooks is unreachable right now. Try again.')) from None
        tid = conn._note_tid(response, what or path)
        try:
            data = response.json()
        except ValueError:
            data = {}
        if response.status_code >= 400 or (isinstance(data, dict) and 'Fault' in data):
            errs = ((data or {}).get('Fault') or {}).get('Error') or [{}]
            msg = '; '.join(filter(None, ['%s %s' % (e.get('Message') or '', e.get('Detail') or '') for e in errs])).strip()
            raise UserError(_('QuickBooks refused %(what)s (HTTP %(code)s, intuit_tid %(tid)s): %(msg)s') % {
                'what': what or path, 'code': response.status_code, 'tid': tid or '-', 'msg': msg or _('no details')})
        return data

    @api.model
    def _live(self):
        conn = self.sudo().search([('connected', '=', True), ('active', '=', True),
                                   ('company_id', '=', self.env.company.id)], limit=1)
        if not conn:
            raise UserError(_('QuickBooks is not connected.'))
        return conn

    # ---------------------------------------------------------------- read-only lookups (Elroy)
    @api.model
    def qbo_lookup(self, entity, where='', limit=50):
        """Read-only QuickBooks query, e.g. qbo_lookup('Purchase', "WHERE TxnDate >= '2026-11-01'")"""
        if not self.env.user.has_group('elksfrs.group_elksfrs_user'):
            raise AccessError(_('Elks FRS access is required to look up QuickBooks.'))
        if entity not in LOOKUP_ENTITIES:
            raise UserError(_('Can look up: %s') % ', '.join(LOOKUP_ENTITIES))
        where = (where or '').strip()
        if where and (not where.upper().startswith(('WHERE ', 'ORDERBY ')) or not _SAFE_WHERE.match(where) or ';' in where):
            raise UserError(_("Use a filter like: WHERE TxnDate >= '2026-11-01' (no other statements)."))
        limit = max(1, min(int(limit or 50), 200))
        data = self._live()._api('GET', 'query', params={'query': 'SELECT * FROM %s %s MAXRESULTS %d' % (entity, where, limit)},
                                 what='lookup ' + entity)
        rows = ((data or {}).get('QueryResponse') or {}).get(entity) or []
        return {'entity': entity, 'count': len(rows), 'rows': rows}

    @api.model
    def qbo_report_lookup(self, report, params=None):
        """Read-only QuickBooks report, e.g. qbo_report_lookup('ProfitAndLoss', {'start_date': '2026-04-01'})"""
        if not self.env.user.has_group('elksfrs.group_elksfrs_user'):
            raise AccessError(_('Elks FRS access is required to look up QuickBooks.'))
        if report not in LOOKUP_REPORTS:
            raise UserError(_('Reports: %s') % ', '.join(LOOKUP_REPORTS))
        clean = {k: str(v) for k, v in (params or {}).items() if re.match(r'^\w+$', str(k)) and len(str(v)) < 200}
        return self._live()._report(report, clean)

    # ---------------------------------------------------------------- vendors
    def _qbo_vendor_for(self, partner, create=True):
        """QuickBooks vendor id for an Odoo contact: mapped → found by name in QuickBooks → created"""
        self.ensure_one()
        partner = partner.commercial_partner_id if partner.parent_id and partner.commercial_partner_id.is_company else partner
        VMap = self.env['elks.qbo.vendor.map'].sudo()
        hit = VMap.search([('connection_id', '=', self.id), ('partner_id', '=', partner.id)])
        hit = hit.filtered(lambda m: (m.qbo_id or '').isdigit())[:1]
        if hit:
            return hit.qbo_id
        name = (partner.name or '').strip()[:100]
        if not name:
            raise UserError(_('The vendor contact needs a name.'))
        rows = ((self._api('GET', 'query', params={'query': "SELECT * FROM Vendor WHERE DisplayName = '%s'" % qbo_quote(name)},
                           what='find vendor') or {}).get('QueryResponse') or {}).get('Vendor') or []
        if rows:
            vid = str(rows[0]['Id'])
        elif not create:
            return False
        else:
            body = {'DisplayName': name, 'CompanyName': name if partner.is_company else None,
                    'PrintOnCheckName': name[:110]}
            if partner.email:
                body['PrimaryEmailAddr'] = {'Address': partner.email}
            if partner.phone:
                body['PrimaryPhone'] = {'FreeFormNumber': partner.phone}
            if partner.street or partner.city:
                body['BillAddr'] = {'Line1': partner.street or '', 'Line2': partner.street2 or '', 'City': partner.city or '',
                                    'CountrySubDivisionCode': partner.state_id.code or '', 'PostalCode': partner.zip or ''}
            created = self._api('POST', 'vendor', payload={k: v for k, v in body.items() if v}, what='create vendor')
            vid = str(created['Vendor']['Id'])
        row = VMap.search([('connection_id', '=', self.id), ('qbo_id', '=', vid)], limit=1)
        if row:
            if not row.partner_id:
                row.partner_id = partner
        else:
            VMap.create({'connection_id': self.id, 'qbo_id': vid, 'name': name, 'partner_id': partner.id})
        return vid
