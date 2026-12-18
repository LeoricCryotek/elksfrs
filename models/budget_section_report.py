# -*- coding: utf-8 -*-
"""Budget Report (by section) PDF.

HUMAN: Printed from the budget form ("Print Budget Report" → choose sections), or by officers from
the /my/budget page (Print). data = {'sections': [...] or [], 'kinds': ['expense', 'income']};
an empty section list prints them all.
AI: rows come from elks.budget._elks_section_report(); read with sudo() because portal officers
print it through the controller after _elks_budget_viewer() passes.
"""
import datetime

from odoo import api, models

from .budget_sections import SECTION_LABEL


class ReportBudgetSections(models.AbstractModel):
    _name = 'report.elksfrs.report_budget_sections'
    _description = 'Budget Report by Section'

    @api.model
    def _get_report_values(self, docids, data=None):
        data = data or {}
        sections = data.get('sections') or []
        kinds = data.get('kinds') or ['expense', 'income']
        docs = self.env['elks.budget'].sudo().browse(docids)
        return {
            'doc_ids': docids, 'doc_model': 'elks.budget', 'docs': docs,
            'rep': {b.id: b._elks_section_report(sections or None, tuple(kinds)) for b in docs},
            'kinds': kinds,
            'scope': ', '.join(SECTION_LABEL.get(s, s) for s in sections) if sections else 'All sections',
            'printed': datetime.date.today().strftime('%B %d, %Y'),
            'money': lambda v: ('-$%s' % '{:,.2f}'.format(-v)) if v < 0 else '$%s' % '{:,.2f}'.format(v),
        }
