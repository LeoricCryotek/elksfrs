from odoo import api, fields, models, _
from odoo.exceptions import UserError


class PurchaseOrder(models.Model):
    _inherit = 'purchase.order'
    qbo_expense_ids = fields.One2many('elks.qbo.expense', 'purchase_id', string='QuickBooks Charges')

    qbo_workflow_available = fields.Boolean(compute='_compute_qbo_workflow_available')

    # ------------------------------------------------------------------
    # Print tracking — set when the PO QWeb report is rendered, or
    # when a user hits the "Mark as Printed" button. Lets treasurers
    # see at a glance which POs have made it onto paper.
    # ------------------------------------------------------------------
    x_printed_date = fields.Datetime(
        "Printed On", readonly=True, copy=False, tracking=True,
        help="Last time this PO was printed or had its PDF rendered.",
    )
    x_printed_by = fields.Many2one(
        "res.users", "Printed By", readonly=True, copy=False,
    )
    x_printed_count = fields.Integer(
        "Times Printed", readonly=True, copy=False, default=0,
    )
    x_journal_entry_ids = fields.One2many(
        "elks.journal.entry", "purchase_id",
        string="Linked FRS Journal Entries",
    )
    x_frs_recorded = fields.Boolean(
        "Recorded in FRS", compute="_compute_x_frs_recorded", store=True,
        help="True when at least one posted elks.journal.entry has been "
             "matched to this PO.",
    )
    x_paid_status = fields.Selection([
        ('unpaid', 'Unpaid'),
        ('in_progress', 'Awaiting Payment'),
        ('partial', 'Partially Paid'),
        ('paid', 'Paid'),
        ('reversed', 'Reversed'),
        ('na', 'N/A'),
    ], string="Payment Status", compute="_compute_x_paid_status",
       store=False,
       help="Rolled up from the linked vendor bills (account.move). "
            "If no bills exist but an FRS journal entry is linked, "
            "falls back to 'paid' (QBO already settled it).",
    )

    @api.depends('x_journal_entry_ids',
                 'x_journal_entry_ids.state')
    def _compute_x_frs_recorded(self):
        for po in self:
            po.x_frs_recorded = bool(
                po.x_journal_entry_ids.filtered(lambda j: j.state == 'posted')
            )

    def _compute_x_paid_status(self):
        for po in self:
            bills = po.invoice_ids if 'invoice_ids' in po._fields else False
            if bills:
                states = set(bills.mapped('payment_state'))
                if 'reversed' in states:
                    po.x_paid_status = 'reversed'
                elif states == {'paid'}:
                    po.x_paid_status = 'paid'
                elif 'partial' in states or 'in_payment' in states:
                    po.x_paid_status = 'partial'
                elif 'not_paid' in states:
                    po.x_paid_status = 'in_progress'
                else:
                    po.x_paid_status = 'in_progress'
            elif po.x_frs_recorded:
                # No Odoo bill, but a posted FRS entry means QBO already
                # settled it — treat as paid for the pipeline view.
                po.x_paid_status = 'paid'
            else:
                po.x_paid_status = 'unpaid'

    def _compute_qbo_workflow_available(self):
        available = 'x_approval_state' in self._fields
        for order in self:
            order.qbo_workflow_available = available

    def _check_qbo_ordering(self):
        if self.env['elks.qbo.expense'].sudo().search_count([('purchase_id', 'in', self.ids)]):
            raise UserError(_('This PO has a QuickBooks charge. Record or reconcile it from the charge to avoid duplicate FRS expenses.'))

    def action_match_qbo_charge(self):
        self.ensure_one()
        if not self.qbo_workflow_available:
            raise UserError(_('Install Elks Lodge Purchase Requests to enable approval and charge matching.'))
        return {'type': 'ir.actions.act_window', 'name': _('Match QuickBooks Charge'),
                'res_model': 'elks.qbo.match', 'view_mode': 'form', 'target': 'new',
                'context': {'default_purchase_id': self.id}}

    def action_mark_printed(self):
        """Manual 'I printed this' button for POs that were printed
        out-of-band (external PDF viewer, pre-printed carbon copy)."""
        for po in self:
            po._register_print()
        return True

    def _register_print(self):
        """Bump the print counter + timestamp. Called by the manual
        button and by the report render hook below."""
        for po in self:
            po.sudo().write({
                'x_printed_date': fields.Datetime.now(),
                'x_printed_by': self.env.user.id,
                'x_printed_count': (po.x_printed_count or 0) + 1,
            })
            po.message_post(body=_("PO printed by %s.") % self.env.user.name)


class IrActionsReport(models.Model):
    _inherit = 'ir.actions.report'

    def _render_qweb_pdf(self, report_ref, res_ids=None, data=None):
        """Hook every purchase.order report render to bump print
        tracking on the affected POs. Covers the built-in Purchase
        Order and RFQ reports without us having to know their XML IDs."""
        result = super()._render_qweb_pdf(report_ref, res_ids=res_ids, data=data)
        try:
            report = self._get_report(report_ref) if hasattr(
                self, '_get_report') else self._get_report_from_name(report_ref)
            if report and report.model == 'purchase.order' and res_ids:
                self.env['purchase.order'].browse(res_ids)._register_print()
        except Exception:  # noqa: BLE001
            # Never let print tracking break a PDF render.
            pass
        return result

