# -*- coding: utf-8 -*-
"""FRS Actuals straight from the QuickBooks export — nothing else.

Upload QBO's Transaction Detail by Account (and, once, QBO's Chart of
Accounts list) and get back the Actual Monthly Activity CSV exactly as
the Grand Lodge "FRS Actuals and Budgets" document describes:

    LodgeNumber, LodgeGLAccount, Date, Amount
    0896,        30010,          09/30/2026, -1234.56

* One row per account per month, dated at month-end (MM/DD/YYYY).
* Amount = debit − credit (debits positive, credits negative).
* Nothing is read from or written to the Odoo ledger, journal entries,
  account mappings or dashboards. The only things remembered between
  runs are the QBO Chart of Accounts types (so it needn't be uploaded
  every month) and the excluded-accounts list.
"""
import base64
import calendar
import csv
import io
import json
from collections import defaultdict
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from odoo import api, fields, models, _
from odoo.exceptions import UserError

from .qbo_actuals_transform_wizard import (
    _read_xlsx, _read_csv, _extract_transactions,
)

_PARAM_TYPES = 'elksfrs.frs_qbo_coa_types'
_PARAM_EXCLUDE = 'elksfrs.frs_exclude_codes'
_PARAM_NAMES = 'elksfrs.frs_unnumbered_map'
_DEFAULT_EXCLUDE = ''
_PARAM_REMAP = 'elksfrs.frs_remap_codes'
# QBO housekeeping accounts Adaptive rejects. Reporting them under a
# like-kind accepted account keeps every month balanced (dropping them
# makes the month unbalanced and Adaptive rejects the file).
_DEFAULT_REMAP = """11000 = 10250
11001 = 10250
29200 = 29900
30151 = 30315"""
# QBO accounts that have no GL number (bank feeds, sales-tax agency).
# Each must report under a real number or the month won't balance.
_DEFAULT_NAMES = """ENTERTAINMENT CHECKING (0043) = 10211
S16 NON PROFIT SAVINGS (0001) = 10301
S18 NON PROFIT CHECKING (0040) = 10201
S18.2 YOUTH ACTIVITY FUND (0042) = 10214
S2.2 RESTRICTED FUNDS (0004) = 10302
S3 ATHLETIC CARD DEPOSITS (0007) = 10203
BUSINESS REWARDS MC (8749) = 21200C
Idaho State Tax Comm - Sales Tax Payable = 20900"""

# QBO account types whose Transaction Detail "Amount" is shown with
# increases as positive CREDITS. Flip them to get debit − credit.
_CREDIT_TYPES = {
    'income', 'other income', 'credit card', 'accounts payable (a/p)',
    'other current liabilities', 'long term liabilities', 'equity',
}


class FrsFromQboWizard(models.TransientModel):
    _name = 'elks.frs.from.qbo.wizard'
    _description = 'FRS Actuals from QuickBooks export'

    tx_file = fields.Binary('Transaction Detail by Account (from QBO)')
    tx_filename = fields.Char()
    coa_file = fields.Binary(
        'Chart of Accounts (from QBO)',
        help="QBO: Accounting → Chart of Accounts → Run report → Export. "
             "Needed the first time and whenever accounts are added. The "
             "account types decide each amount's debit/credit sign.")
    coa_filename = fields.Char()
    coa_on_file = fields.Char(compute='_compute_coa_on_file',
                              string='Chart of Accounts on file')
    lodge_number = fields.Char(
        default=lambda self: (self.env['elks.lodge.settings'].sudo()
                              .search([], limit=1).lodge_number or ''))
    date_from = fields.Date(
        'Only months from',
        # Elks fiscal year starts April 1.
        default=lambda self: date(
            fields.Date.context_today(self).year
            - (1 if fields.Date.context_today(self).month < 4 else 0), 4, 1))
    date_to = fields.Date('Through')
    exclude_codes = fields.Char(
        'Leave out accounts',
        default=lambda self: self.env['ir.config_parameter'].sudo()
        .get_param(_PARAM_EXCLUDE, _DEFAULT_EXCLUDE),
        help="Comma-separated QBO account numbers not to send (e.g. "
             "clearing / uncategorized accounts until they're cleaned "
             "up in QBO). Remembered for next time.")

    remap_codes = fields.Text(
        'Report these accounts as',
        default=lambda self: self.env['ir.config_parameter'].sudo()
        .get_param(_PARAM_REMAP, _DEFAULT_REMAP),
        help="One per line: QBO account = account to report it under. "
             "For QBO accounts Adaptive rejects. Moving them keeps the "
             "month balanced; leaving them out does not.")
    name_map = fields.Text(
        'Accounts with no number in QBO',
        default=lambda self: self.env['ir.config_parameter'].sudo()
        .get_param(_PARAM_NAMES, _DEFAULT_NAMES),
        help="One per line: exact QBO account name = GL number to report "
             "it under. Needed because Adaptive only accepts numbered "
             "accounts. Remembered for next time.")

    state = fields.Selection([('draft', 'Draft'), ('done', 'Done')],
                             default='draft')
    csv_file = fields.Binary(readonly=True)
    csv_filename = fields.Char(readonly=True)
    report_html = fields.Html(readonly=True, sanitize=False)

    def _compute_coa_on_file(self):
        raw = self.env['ir.config_parameter'].sudo().get_param(_PARAM_TYPES)
        n = len(json.loads(raw)) if raw else 0
        for rec in self:
            rec.coa_on_file = (_("%s accounts remembered") % n) if n else \
                _("None yet — upload the QBO Chart of Accounts")

    # ------------------------------------------------------------------
    @staticmethod
    def _rows(raw, filename):
        fn = (filename or '').lower()
        if fn.endswith(('.xlsx', '.xlsm')):
            return _read_xlsx(raw)
        return _read_csv(raw, 'utf-8-sig')

    def _load_coa_types(self):
        """{account number: QBO account type (lowercase)}."""
        ICP = self.env['ir.config_parameter'].sudo()
        if self.coa_file:
            rows = self._rows(base64.b64decode(self.coa_file),
                              self.coa_filename)
            hdr = None
            for i, r in enumerate(rows[:15]):
                low = [str(c or '').strip().lower() for c in r]
                if 'account type' in low and any(
                        h in low for h in ('account number', 'account #',
                                           'number', 'account no.')):
                    hdr = (i, low)
                    break
            if not hdr:
                raise UserError(_(
                    "That doesn't look like the QBO Chart of Accounts "
                    "export — no 'Account number' / 'Account type' "
                    "columns found."))
            i, low = hdr
            num_col = next(low.index(h) for h in
                           ('account number', 'account #', 'number',
                            'account no.') if h in low)
            type_col = low.index('account type')
            types = {}
            for r in rows[i + 1:]:
                if len(r) <= max(num_col, type_col):
                    continue
                num = str(r[num_col] or '').strip().upper()
                typ = str(r[type_col] or '').strip().lower()
                if num and typ:
                    types[num] = typ
            if not types:
                raise UserError(_("No accounts found in the Chart of "
                                  "Accounts file."))
            ICP.set_param(_PARAM_TYPES, json.dumps(types))
            return types
        raw = ICP.get_param(_PARAM_TYPES)
        if not raw:
            raise UserError(_(
                "Upload the QBO Chart of Accounts export too (first time "
                "only). Its account types tell which amounts are credits."))
        return json.loads(raw)

    # ------------------------------------------------------------------
    def action_build(self):
        self.ensure_one()
        if not self.tx_file:
            raise UserError(_("Upload the QBO Transaction Detail by "
                              "Account export."))
        lodge = (self.lodge_number or '').strip()
        if not lodge:
            raise UserError(_("Enter the lodge number."))
        types = self._load_coa_types()
        exclude = {c.strip().upper() for c in
                   (self.exclude_codes or '').replace(';', ',').split(',')
                   if c.strip()}
        self.env['ir.config_parameter'].sudo().set_param(
            _PARAM_EXCLUDE, ', '.join(sorted(exclude)))

        remap = {}
        for line in (self.remap_codes or '').splitlines():
            if '=' in line:
                a, b = line.split('=', 1)
                if a.strip() and b.strip():
                    remap[a.strip().upper()] = b.strip().upper()
        self.env['ir.config_parameter'].sudo().set_param(
            _PARAM_REMAP, self.remap_codes or '')
        names = {}
        for line in (self.name_map or '').splitlines():
            if '=' in line:
                n, code = line.rsplit('=', 1)
                if n.strip() and code.strip():
                    names[n.strip().strip(':').lower()] = code.strip().upper()
        self.env['ir.config_parameter'].sudo().set_param(
            _PARAM_NAMES, self.name_map or '')

        rows = self._rows(base64.b64decode(self.tx_file), self.tx_filename)
        try:
            txns, skipped = _extract_transactions(rows, name_lookup=names)
        except ValueError as exc:
            raise UserError(str(exc))

        totals = defaultdict(Decimal)       # (acct, month_end) -> amount
        net = defaultdict(Decimal)          # month_end -> sum of sent
        left_out = defaultdict(Decimal)     # month_end -> sum excluded
        no_type = set()
        for t in txns:
            d = t['date']
            if self.date_from and d < self.date_from:
                continue
            if self.date_to and d > self.date_to:
                continue
            acct = str(t['account']).upper()
            month_end = date(d.year, d.month,
                             calendar.monthrange(d.year, d.month)[1])
            typ = types.get(acct)
            if typ is None:
                no_type.add(acct)
            amt = Decimal(str(t['amount']))
            if typ in _CREDIT_TYPES:
                amt = -amt
            if acct in exclude:
                left_out[month_end] += amt
                continue
            acct = remap.get(acct, acct)
            totals[(acct, month_end)] += amt
            net[month_end] += amt

        if not totals:
            raise UserError(_("No transactions to send for that period."))

        out = io.StringIO()
        w = csv.writer(out, lineterminator='\r\n')
        w.writerow(['LodgeNumber', 'LodgeGLAccount', 'Date', 'Amount'])
        lodge_out = lodge.zfill(4)
        for (acct, d), amt in sorted(totals.items(),
                                     key=lambda kv: (kv[0][1], kv[0][0])):
            amt = amt.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            if amt == 0:
                continue
            w.writerow([lodge_out, acct, d.strftime('%m/%d/%Y'),
                        f"{amt:.2f}"])

        months = sorted(net)
        first, last = months[0], months[-1]
        span = (first.strftime('%b%y') if first == last else
                f"{first.strftime('%b%y')}-{last.strftime('%b%y')}")
        filename = f"Lodge {lodge} Actual {span}.csv"
        self.write({
            'state': 'done',
            'csv_file': base64.b64encode(out.getvalue().encode('utf-8')),
            'csv_filename': filename,
            'report_html': self._report(net, left_out, skipped, no_type,
                                        exclude, lodge),
        })
        return {'type': 'ir.actions.act_window', 'res_model': self._name,
                'res_id': self.id, 'view_mode': 'form', 'target': 'new'}

    def _report(self, net, left_out, skipped, no_type, exclude, lodge):
        esc = lambda s: str(s).replace('&', '&amp;').replace('<', '&lt;')
        months = sorted(net)
        h = [f"<p><strong>{len(months)} month(s):</strong> "
             f"{months[0]:%b %Y} – {months[-1]:%b %Y}. Left out: "
             f"{esc(', '.join(sorted(exclude)) or 'none')}.</p>"]
        h.append("<details><summary>Month totals</summary>"
                 "<table class='table table-sm' style='max-width:420px'>")
        for m in months:
            h.append(f"<tr><td>{m:%b %Y}</td><td style='text-align:right'>"
                     f"{net[m].quantize(Decimal('0.01')):,.2f}</td></tr>")
        h.append("</table></details>")
        if no_type:
            h.append("<div class='alert alert-warning' role='status'>Not in "
                     "the remembered Chart of Accounts (sign assumed debit): "
                     f"{esc(', '.join(sorted(no_type)))}. Upload a fresh QBO "
                     "Chart of Accounts export.</div>")
        if skipped:
            import re
            names = sorted({(re.search(r'"([^"]+)"', s['reason']) or
                             [None, s['reason']])[1] for s in skipped})
            h.append(f"<details><summary>{len(skipped)} rows not sent "
                     "(no account number in QBO)</summary><ul>")
            h += [f"<li>{esc(n)}</li>" for n in names[:30]]
            h.append("</ul></details>")
        h.append("<p class='mt-2'>Email to <code>adaptive@elks.cloud</code>"
                  f" with subject starting <strong>Actual</strong>, e.g. "
                  f"<code>Actual Lodge {esc(lodge)}</code>. Send the "
                  "downloaded file as-is (don't re-save it in Excel).</p>")
        return ''.join(h)
