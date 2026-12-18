# -*- coding: utf-8 -*-
"""Budget report sections: Lounge, Kitchen, Antlers, House, RV / Rentals, Charity, Entertainment.

HUMAN: Every GL account belongs to one report section, used by the printable Budget Report and the
officers' /my/budget page to pull one area at a time. The section follows the account's FRS
department (Bar → Lounge, Food Service → Kitchen, Lodge Operations → House, Rental Activities →
RV / Rentals, Restricted Funds → Charity & Restricted); the Antlers' accounts (Snack Bar and
Antlers soda, 40212 Soda Purchases) are their own section. The Secretary can change any account's
section on the account form; a hand-set section sticks.

AI: elks.account.x_report_section is a stored compute with readonly=False (manual edits persist
until code/department/name change). elks.budget._elks_section_report() builds the rows for both
the report and the portal page; elks_budget_row() is the per-line math (bar widths in %).
"""
import re

from odoo import api, fields, models

SECTIONS = [
    ('lounge', 'Lounge'), ('kitchen', 'Kitchen'), ('antlers', 'Antlers'), ('house', 'House'),
    ('rentals', 'RV / Rentals'), ('charity', 'Charity & Restricted Funds'), ('entertainment', 'Entertainment'),
    ('other', 'Other'),
]
SECTION_LABEL = dict(SECTIONS)
DEPT_SECTION = {'Bar': 'lounge', 'Food Service': 'kitchen', 'Lodge Operations': 'house',
                'Restricted Funds': 'charity'}
ANTLERS = re.compile(r'sn?a?n?ck bar|sanck bar|antler', re.I)
ANTLER_CODES = {'40212'}  # Soda Purchases = the Antlers' soda (the lounge uses 40213 Soda and Mixer)


def elks_budget_row(line):
    budget = line.amount or 0.0
    income = line.account_type == 'income'
    spent = line.actual_amount or 0.0
    enc = 0.0 if income else (line.encumbered_amount or 0.0)
    req = 0.0 if income else (getattr(line, 'requested_amount', 0.0) or 0.0)  # elkspurchase adds Requested
    used = spent + enc + req
    pct = (used / budget * 100.0) if budget else (100.0 if used else 0.0)

    def w(x):
        return max(0.0, min(100.0, x / budget * 100.0)) if budget > 0 else 0.0
    ws = w(spent)
    we = min(w(enc), 100.0 - ws)
    return {
        'code': line.account_id.code or '', 'name': line.account_id.name or '', 'income': income,
        'budget': budget, 'spent': spent, 'encumbered': enc, 'requested': req, 'used': used,
        'remaining': budget - used, 'pct': pct,
        'w_spent': ws, 'w_enc': we, 'w_req': min(w(req), max(0.0, 100.0 - ws - we)),
        'level': 'over' if pct > 100.0 else ('warn' if pct >= 90.0 else 'ok'),
    }


class ElksAccount(models.Model):
    _inherit = 'elks.account'

    x_report_section = fields.Selection(
        SECTIONS, string='Budget Report Section', compute='_compute_x_report_section',
        store=True, readonly=False,
        help='Which section of the Budget Report this account prints in (Lounge, Kitchen, Antlers, House …). '
             'Set from the department; change it here to move the account.')

    @api.depends('code', 'name', 'department_id', 'parent_id.x_report_section')
    def _compute_x_report_section(self):
        for acc in self:
            code = (acc.code or '').split('.')[0]
            dept = acc.department_id.name or ''
            if code in ANTLER_CODES or ANTLERS.search(acc.name or ''):
                acc.x_report_section = 'antlers'
            elif dept in DEPT_SECTION:
                acc.x_report_section = DEPT_SECTION[dept]
            elif dept.startswith('Rental') or code.startswith('66') or code.startswith('64'):
                acc.x_report_section = 'rentals'
            elif code.startswith('6'):
                acc.x_report_section = 'entertainment'
            elif code.startswith('9'):
                acc.x_report_section = 'charity'
            elif code.startswith('4'):
                acc.x_report_section = 'lounge'
            elif code.startswith('5'):
                acc.x_report_section = 'kitchen'
            elif code.startswith('3'):
                acc.x_report_section = 'house'
            else:
                acc.x_report_section = 'other'


class ElksBudget(models.Model):
    _inherit = 'elks.budget'

    def _elks_section_report(self, sections=None, kinds=('expense', 'income')):
        """{'expense': [section…], 'income': [section…], 'totals': {kind: {...}}} for this budget.

        A section: {key, label, rows, budget, spent, encumbered, requested, used, remaining, pct}."""
        self.ensure_one()
        order = [k for k, _l in SECTIONS]
        out = {'expense': [], 'income': [], 'totals': {}}
        for kind in kinds:
            groups = {}
            for line in self.line_ids.sorted(lambda l: l.account_id.code or ''):
                if not line.account_id or not (line.amount or line.actual_amount):
                    continue
                if (line.account_type == 'income') != (kind == 'income'):
                    continue
                sec = line.account_id.x_report_section or 'other'
                if sections and sec not in sections:
                    continue
                r = elks_budget_row(line)
                g = groups.setdefault(sec, {'key': sec, 'label': SECTION_LABEL.get(sec, sec), 'rows': [],
                                            'budget': 0.0, 'spent': 0.0, 'encumbered': 0.0, 'requested': 0.0, 'used': 0.0})
                g['rows'].append(r)
                for k in ('budget', 'spent', 'encumbered', 'requested', 'used'):
                    g[k] += r[k]
            secs = sorted(groups.values(), key=lambda g: order.index(g['key']) if g['key'] in order else 99)
            tot = {k: sum(g[k] for g in secs) for k in ('budget', 'spent', 'encumbered', 'requested', 'used')}
            for g in secs + [tot]:
                g['remaining'] = g['budget'] - g['used']
                g['pct'] = (g['used'] / g['budget'] * 100.0) if g['budget'] else 0.0
            out[kind] = secs
            out['totals'][kind] = tot
        return out
