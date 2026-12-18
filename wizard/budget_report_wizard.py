# -*- coding: utf-8 -*-
"""Print Budget Report: pick sections (Lounge, Kitchen, Antlers, House …) and expenses / income.

HUMAN: Leave every section unticked to print them all.
AI: passes data={'sections', 'kinds'} to elksfrs.action_report_budget_sections.
"""
from odoo import fields, models

from ..models.budget_sections import SECTIONS


class ElksBudgetReportWizard(models.TransientModel):
    _name = 'elks.budget.report.wizard'
    _description = 'Print Budget Report by Section'

    budget_id = fields.Many2one('elks.budget', required=True, default=lambda s: s.env.context.get('active_id'))
    sec_lounge = fields.Boolean('Lounge')
    sec_kitchen = fields.Boolean('Kitchen')
    sec_antlers = fields.Boolean('Antlers')
    sec_house = fields.Boolean('House')
    sec_rentals = fields.Boolean('RV / Rentals')
    sec_charity = fields.Boolean('Charity & Restricted Funds')
    sec_entertainment = fields.Boolean('Entertainment')
    sec_other = fields.Boolean('Other')
    include_expense = fields.Boolean('Expenses', default=True)
    include_income = fields.Boolean('Income', default=True)

    def action_print(self):
        self.ensure_one()
        sections = [k for k, _l in SECTIONS if self['sec_%s' % k]]
        kinds = [k for k, on in (('expense', self.include_expense), ('income', self.include_income)) if on] or ['expense']
        return self.env.ref('elksfrs.action_report_budget_sections').report_action(
            self.budget_id, data={'sections': sections, 'kinds': kinds})
