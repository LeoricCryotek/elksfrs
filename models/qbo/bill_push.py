"""Floor-approved PO → QuickBooks Bill → check payment (printed from QuickBooks' Print Checks queue).

HUMAN: On a Floor-approved purchase order an FRS manager clicks "Create Bill in QuickBooks": the vendor is
found or created in QuickBooks, and a Bill is made with one line per PO line on the QuickBooks account
mapped to that line's GL account, PO number as the bill number. "Pay by Check" then records a Bill
Payment by check from the chosen bank account, marked To be printed, so it shows in QuickBooks → Print
checks. The same payment is posted to the FRS ledger (expense accounts / bank), linked to the PO, so the
budget shows it as Spent. Each PO gets one bill and one payment; nothing is ever deleted in QuickBooks.
AI: ids are stored on the PO (x_qbo_bill_id, x_qbo_payment_id); a re-click after a lost response finds
the bill by DocNumber instead of making a second one.
"""
from odoo import api, fields, models, _
from odoo.exceptions import UserError

EXPENSE_TYPES = ('Expense', 'Other Expense', 'Cost of Goods Sold', 'Fixed Asset', 'Other Current Asset')
PAID_BY = [('check', 'Check (printed)'), ('card', 'Lodge card'), ('ach', 'ACH / autopay')]


class ResPartner(models.Model):
    _inherit = 'res.partner'

    x_qbo_paid_by = fields.Selection(
        PAID_BY, string='Paid By', tracking=True,
        help="How the lodge pays this vendor. Card and ACH vendors never get a printed check unless someone "
             "chooses Check by hand when recording the payment. Blank: the payment form asks every time.")


class PurchaseOrder(models.Model):
    _inherit = 'purchase.order'

    x_qbo_bill_id = fields.Char('QuickBooks Bill ID', readonly=True, copy=False, tracking=True)
    x_qbo_payment_id = fields.Char('QuickBooks Payment ID', readonly=True, copy=False, tracking=True)
    x_qbo_paid_by = fields.Selection(
        PAID_BY, string='Paid By', compute='_compute_x_qbo_paid_by', store=True, readonly=False,
        help="Starts from the vendor's Paid By; change it on this PO if this one is paid differently.")
    x_qbo_check_status = fields.Selection([('none', 'Not in QuickBooks'), ('bill', 'Bill in QuickBooks'),
                                           ('to_print', 'Paid in QuickBooks')], compute='_compute_x_qbo_check_status',
                                          string='QuickBooks')

    @api.depends('partner_id')
    def _compute_x_qbo_paid_by(self):
        for po in self:
            if po.x_qbo_payment_id:
                po.x_qbo_paid_by = po.x_qbo_paid_by  # already paid: keep how it was paid
            else:
                po.x_qbo_paid_by = po.partner_id.commercial_partner_id.x_qbo_paid_by or po.partner_id.x_qbo_paid_by

    @api.depends('x_qbo_bill_id', 'x_qbo_payment_id')
    def _compute_x_qbo_check_status(self):
        for po in self:
            po.x_qbo_check_status = 'to_print' if po.x_qbo_payment_id else ('bill' if po.x_qbo_bill_id else 'none')

    def _qbo_check_ready(self):
        self.ensure_one()
        if not self.env.user.has_group('elksfrs.group_elksfrs_manager'):
            raise UserError(_('Only FRS managers can send purchase orders to QuickBooks.'))
        if self.state == 'cancel' or ('x_approval_state' in self._fields and self.x_approval_state != 'approved'):
            raise UserError(_('Only Floor-approved purchase orders can go to QuickBooks.'))

    def _qbo_lines(self, conn):
        """[(qbo_account_id, amount, description, frs_account)] for the PO lines"""
        Map = self.env['elks.qbo.account.map'].sudo()
        out, missing = [], []
        for line in self.order_line.filtered(lambda l: not l.display_type and l.price_total):
            acct = line.x_elks_account_id if 'x_elks_account_id' in line._fields else False
            if not acct:
                missing.append(_('%s (no GL account)') % (line.name or '')[:40])
                continue
            rows = Map.search([('connection_id', '=', conn.id), ('account_id', '=', acct.id)]).filtered(
                lambda m: (m.qbo_id or '').isdigit())
            rows = rows.filtered(lambda m: m.source_type in EXPENSE_TYPES) or rows
            pick = rows.filtered(lambda m: (acct.code or '#') in (m.name or ''))[:1] or rows[:1]
            if not pick:
                missing.append(acct.display_name)
                continue
            out.append((pick.qbo_id, round(line.price_total, 2), (line.name or '')[:4000], acct))
        if missing:
            raise UserError(_('These GL accounts have no QuickBooks account mapped (sync first, then map them on '
                              'the QuickBooks Connection): %s') % ', '.join(sorted(set(missing))))
        if not out:
            raise UserError(_('This purchase order has no amounts to bill.'))
        return out

    def action_qbo_create_bill(self):
        self.ensure_one()
        self._qbo_check_ready()
        if self.x_qbo_bill_id:
            raise UserError(_('This PO already has QuickBooks bill %s.') % self.x_qbo_bill_id)
        conn = self.env['elks.qbo.connection']._live()
        lines = self._qbo_lines(conn)
        doc = (self.name or '')[:21]
        found = ((conn._api('GET', 'query', params={'query': "SELECT * FROM Bill WHERE DocNumber = '%s'" % doc},
                            what='find bill') or {}).get('QueryResponse') or {}).get('Bill') or []
        if found:
            bill_id = str(found[0]['Id'])
        else:
            vendor = conn._qbo_vendor_for(self.partner_id)
            body = {'VendorRef': {'value': vendor}, 'DocNumber': doc,
                    'TxnDate': fields.Date.to_string(fields.Date.context_today(self)),
                    'PrivateNote': _('Odoo purchase order %s, Floor approved') % self.name,
                    'Line': [{'DetailType': 'AccountBasedExpenseLineDetail', 'Amount': amt, 'Description': desc,
                              'AccountBasedExpenseLineDetail': {'AccountRef': {'value': qid}}} for qid, amt, desc, _a in lines]}
            bill_id = str(conn._api('POST', 'bill', payload=body, what='create bill')['Bill']['Id'])
        self.sudo().x_qbo_bill_id = bill_id
        self.message_post(body=_('QuickBooks bill %(id)s created for %(amt)s (%(n)s line(s)).') % {
            'id': bill_id, 'amt': '%.2f' % sum(l[1] for l in lines), 'n': len(lines)})
        return True

    def action_qbo_pay_check(self):
        self.ensure_one()
        self._qbo_check_ready()
        if not self.x_qbo_bill_id:
            raise UserError(_('Create the QuickBooks bill first.'))
        if self.x_qbo_payment_id:
            raise UserError(_('This PO already has QuickBooks payment %s.') % self.x_qbo_payment_id)
        return {'type': 'ir.actions.act_window', 'name': _('Record Payment in QuickBooks'),
                'res_model': 'elks.qbo.pay.check', 'view_mode': 'form', 'target': 'new',
                'context': {'default_purchase_id': self.id}}


class PayCheck(models.TransientModel):
    _name = 'elks.qbo.pay.check'
    _description = 'Pay a QuickBooks bill (check, lodge card or ACH)'

    purchase_id = fields.Many2one('purchase.order', required=True, readonly=True)
    vendor_paid_by = fields.Selection(PAID_BY, related='purchase_id.partner_id.x_qbo_paid_by', string="Vendor's Paid By")
    paid_by = fields.Selection(PAID_BY, string='Paid By', required=True,
                               default=lambda s: s.env['purchase.order'].browse(s.env.context.get('default_purchase_id')).x_qbo_paid_by)
    print_override = fields.Boolean(
        'Print a physical check anyway',
        help="This vendor is paid by card or ACH. Tick only if a printed check is really wanted this time.")
    bank_map_id = fields.Many2one('elks.qbo.account.map', 'Pay from', required=True,
                                  domain="[('source_type', '=', paid_by == 'card' and 'Credit Card' or 'Bank'), ('account_id', '!=', False)]")
    pay_date = fields.Date('Payment date', required=True, default=fields.Date.context_today)
    amount = fields.Float('Amount', readonly=True, compute='_compute_amount')
    memo = fields.Char('Memo')

    @api.depends('purchase_id')
    def _compute_amount(self):
        for w in self:
            w.amount = round(sum(w.purchase_id.order_line.filtered(lambda l: not l.display_type).mapped('price_total')), 2)

    def _pay_method(self):
        """QuickBooks bill-payment fields for the chosen way of paying"""
        acct = {'value': self.bank_map_id.qbo_id}
        if self.paid_by == 'card':
            return {'PayType': 'CreditCard', 'CreditCardPayment': {'CCAccountRef': acct}}
        if self.paid_by == 'ach':
            return {'PayType': 'Check', 'DocNumber': 'ACH', 'CheckPayment': {'BankAccountRef': acct, 'PrintStatus': 'NotSet'}}
        return {'PayType': 'Check', 'CheckPayment': {'BankAccountRef': acct, 'PrintStatus': 'NeedToPrint'}}

    def action_pay(self):
        self.ensure_one()
        po = self.purchase_id
        po._qbo_check_ready()
        if po.x_qbo_payment_id or not po.x_qbo_bill_id:
            raise UserError(_('This PO needs a QuickBooks bill and no payment yet.'))
        if not self.bank_map_id.qbo_id.isdigit():
            raise UserError(_('Pick an account that came from QuickBooks (run Sync Now first).'))
        want = 'Credit Card' if self.paid_by == 'card' else 'Bank'
        if self.bank_map_id.source_type != want:
            raise UserError(_('%(how)s payments come from a QuickBooks %(want)s account.') % {
                'how': dict(PAID_BY)[self.paid_by], 'want': want})
        if self.paid_by == 'check' and self.vendor_paid_by in ('card', 'ach') and not self.print_override:
            raise UserError(_('%(v)s is paid by %(how)s, so no printed check is made. Choose %(how)s, or tick '
                              '"Print a physical check anyway" if a check is really wanted this time.') % {
                'v': po.partner_id.name, 'how': dict(PAID_BY)[self.vendor_paid_by]})
        if 'x_frs_recorded' in po._fields and po.x_frs_recorded:
            raise UserError(_('This PO is already recorded as paid in FRS; paying it again would count it twice.'))
        conn = self.env['elks.qbo.connection']._live()
        lines = po._qbo_lines(conn)
        bill = conn._api('GET', 'bill/%s' % po.x_qbo_bill_id, what='read bill')['Bill']
        amount = round(float(bill.get('Balance') or 0), 2)
        if amount <= 0:
            raise UserError(_('QuickBooks shows bill %s as already paid.') % po.x_qbo_bill_id)
        body = {'VendorRef': bill['VendorRef'], 'TotalAmt': amount, 'TxnDate': fields.Date.to_string(self.pay_date),
                'PrivateNote': self.memo or _('Odoo PO %s') % po.name,
                'Line': [{'Amount': amount, 'LinkedTxn': [{'TxnId': po.x_qbo_bill_id, 'TxnType': 'Bill'}]}]}
        body.update(self._pay_method())
        pay_id = str(conn._api('POST', 'billpayment', payload=body, what='record bill payment')['BillPayment']['Id'])
        po.sudo().write({'x_qbo_payment_id': pay_id, 'x_qbo_paid_by': self.paid_by})
        # FRS ledger: expense accounts / bank, linked to the PO (moves it from Encumbered to Spent)
        scale = amount / sum(l[1] for l in lines)
        debits = [(a, round(amt * scale, 2)) for _q, amt, _d, a in lines]
        debits[-1] = (debits[-1][0], round(debits[-1][1] + amount - sum(d for _a, d in debits), 2))
        entry = self.env['elks.journal.entry'].sudo().create({
            'entry_number': 'QBO-BillPayment-%s' % pay_id, 'date': self.pay_date, 'purchase_id': po.id,
            'memo': _('Payment to %(v)s for %(po)s (QuickBooks bill payment %(id)s)') % {'v': po.partner_id.name, 'po': po.name, 'id': pay_id},
            'line_ids': [(0, 0, {'account_id': a.id, 'debit': d, 'credit': 0.0}) for a, d in debits]
            + [(0, 0, {'account_id': self.bank_map_id.account_id.id, 'debit': 0.0, 'credit': amount})]})
        entry.action_post()
        how = {'check': _('by check, marked To be printed (QuickBooks → Print checks)'),
               'card': _('on the lodge card'), 'ach': _('by ACH/autopay (no check printed)')}[self.paid_by]
        po.message_post(body=_('Payment %(id)s for %(amt).2f recorded in QuickBooks %(how)s from %(acct)s. FRS entry %(je)s '
                               'posted.%(ovr)s') % {'id': pay_id, 'amt': amount, 'how': how, 'acct': self.bank_map_id.name,
                                                    'je': entry.entry_number,
                                                    'ovr': _(' Printed check chosen by hand for a card/ACH vendor.') if self.print_override else ''})
        return {'type': 'ir.actions.act_window_close'}
