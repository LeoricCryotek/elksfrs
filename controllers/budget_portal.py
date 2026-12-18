# -*- coding: utf-8 -*-
"""Officer budget page: /my/budget

HUMAN: Lodge officers (anyone whose contact holds a current officer position), Board members and
FRS users see the floor-approved budget for this lodge year, live: one bar per GL line, filled to
the share already used (Spent + PO encumbered + Requested), with the amount remaining. Grouped by
section (Lounge, Kitchen, Antlers, House …); income lines show what has come in against what was budgeted. Read-only.

AI: data is read with sudo() after _elks_budget_viewer() passes; the numbers come from
elks.budget.line computes (actual_amount and encumbered_amount from elksfrs; requested_amount and the
fuller encumbrance rules come from elkspurchase when it is installed),
so the page is as live as the ledger and the POs.
"""
import datetime

from odoo import http
from odoo.http import request
from odoo.addons.portal.controllers.portal import CustomerPortal

from ..models.budget_sections import SECTION_LABEL, elks_budget_row

LIVE_STATES = ('floor_approved', 'submitted', 'board_approved')


def _elks_budget_viewer(user):
    if user._is_public():
        return False
    if not user.share and user.has_group('elksfrs.group_elksfrs_user'):
        return True
    board = user.env.ref('elkspurchase.group_elks_trustee', raise_if_not_found=False)  # Board members (elkspurchase)
    if board and not user.share and board in user.all_group_ids:
        return True
    partner = user.partner_id
    return bool('x_elks_officer_position' in partner._fields and partner.sudo().x_elks_officer_position)


def _current_budget(env):
    today = datetime.date.today()
    Budget = env['elks.budget'].sudo()
    for states in (LIVE_STATES, None):
        dom = [('fiscal_year_end', '>=', today)] + ([('state', 'in', states)] if states else [('state', '!=', 'rejected')])
        b = Budget.search(dom, order='fiscal_year_end asc, id desc', limit=1)
        if b:
            return b
    return Budget.search([('state', '!=', 'rejected')], order='fiscal_year_end desc', limit=1)


_row = elks_budget_row  # kept for callers/tests


class ElksBudgetPortal(CustomerPortal):

    def _prepare_home_portal_values(self, counters):
        values = super()._prepare_home_portal_values(counters)
        if 'budget_lines' in counters:
            values['budget_lines'] = len(_current_budget(request.env)[:1].line_ids.filtered(lambda l: l.account_type != 'income' and l.amount)) \
                if _elks_budget_viewer(request.env.user) else 0
        return values

    @http.route(['/my/budget'], type='http', auth='user', website=True)
    def elks_budget(self, section=None, show='expense', **kw):
        if not _elks_budget_viewer(request.env.user):
            return request.redirect('/my')
        budget = _current_budget(request.env)
        kind = 'income' if show == 'income' else 'expense'
        rep = budget._elks_section_report(None, (kind,)) if budget else \
            {kind: [], 'totals': {kind: {'budget': 0.0, 'used': 0.0, 'remaining': 0.0, 'pct': 0.0}}}
        secs = rep[kind]
        values = self._prepare_portal_layout_values()
        values.update({
            'budget': budget, 'depts': [g for g in secs if not section or g['key'] == section],
            'all_secs': [(g['key'], g['label']) for g in secs], 'section': section, 'show': kind,
            'totals': rep['totals'][kind] if not section else next((g for g in secs if g['key'] == section), rep['totals'][kind]),
            'cur': budget.currency_id or request.env.company.currency_id,
            'page_name': 'elks_budget', 'as_of': datetime.datetime.now().strftime('%b %d, %Y'),
        })
        return request.render('elksfrs.portal_elks_budget', values)

    @http.route(['/my/budget/print'], type='http', auth='user', website=True)
    def elks_budget_print(self, section=None, show=None, **kw):
        """PDF of the Budget Report for the section shown (all sections when none), expenses + income"""
        if not _elks_budget_viewer(request.env.user):
            return request.redirect('/my')
        budget = _current_budget(request.env)
        if not budget:
            return request.redirect('/my/budget')
        kinds = ['income'] if show == 'income' else (['expense'] if show == 'expense' else ['expense', 'income'])
        data = {'sections': [section] if section in SECTION_LABEL else [], 'kinds': kinds}
        pdf, _t = request.env['ir.actions.report'].sudo()._render_qweb_pdf(
            'elksfrs.action_report_budget_sections', budget.ids, data=data)
        name = 'Budget Report - %s%s.pdf' % (budget.name, (' - ' + SECTION_LABEL[section]) if section in SECTION_LABEL else '')
        return request.make_response(pdf, headers=[('Content-Type', 'application/pdf'), ('Content-Length', len(pdf)),
                                                   ('Content-Disposition', 'inline; filename="%s"' % name)])
