# -*- coding: utf-8 -*-
"""Confirm-before-purge wizard for sandbox QBO expenses.

Wraps the admin-only `elks.qbo.expense.action_purge_sandbox_leftovers`
in a "are you sure?" dialog because the raw server action deletes
records with no undo.
"""
from odoo import api, fields, models, _
from odoo.exceptions import AccessError


class QboPurgeConfirmWizard(models.TransientModel):
    _name = "elks.qbo.purge.confirm.wizard"
    _description = "Confirm Purge of Sandbox QBO Expenses"

    unrecorded_count = fields.Integer(
        "Unrecorded Expenses", compute="_compute_counts")
    journalized_count = fields.Integer(
        "Journalized Expenses (kept)", compute="_compute_counts")
    i_understand = fields.Boolean(
        "Yes, I understand this cannot be undone", default=False)

    def _compute_counts(self):
        Expense = self.env['elks.qbo.expense'].sudo().with_context(
            active_test=False)
        for rec in self:
            rec.unrecorded_count = Expense.search_count(
                [('journal_id', '=', False)])
            rec.journalized_count = Expense.search_count(
                [('journal_id', '!=', False)])

    def action_confirm_purge(self):
        self.ensure_one()
        if not self.env.user.has_group('base.group_system'):
            raise AccessError(_(
                'Only administrators can purge QuickBooks expenses.'))
        if not self.i_understand:
            # Belt-and-braces: button is hidden until the box is ticked,
            # but a stray RPC could still land here.
            raise AccessError(_(
                'Tick the "I understand" box before purging.'))
        return self.env['elks.qbo.expense'].action_purge_sandbox_leftovers()
