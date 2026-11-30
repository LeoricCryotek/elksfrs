# -*- coding: utf-8 -*-
"""Ensure the QBO Import Clearing account (29999) exists.

The CoA data file is noupdate=1, so adding a new record there doesn't
insert it into databases that already loaded the CoA. This script
creates the account on upgrade if it's missing, so the QBO import
can balance and auto-post out of the box.
"""


def migrate(cr, version):
    cr.execute("""
        SELECT id FROM elks_account
         WHERE code = '29999'
           AND (subaccount IS NULL OR subaccount = '')
         LIMIT 1
    """)
    if cr.fetchone():
        return
    # Find the Balance Sheet department
    cr.execute("""
        SELECT res_id FROM ir_model_data
         WHERE module = 'elksfrs' AND name = 'dept_balance_sheet'
         LIMIT 1
    """)
    row = cr.fetchone()
    dept_id = row[0] if row else None
    cr.execute("""
        INSERT INTO elks_account
            (code, name, account_type, department_id, is_header,
             note, create_date, write_date)
        VALUES ('29999', 'QBO Import Clearing', 'equity', %s, false,
                'Offsetting account used by the QuickBooks Online import '
                'wizard. Each imported transaction posts the account hit '
                'on one leg and this clearing account on the other so '
                'entries balance and auto-post. Should reconcile to $0 '
                'once a full import run is complete.',
                NOW(), NOW())
        RETURNING id
    """, (dept_id,))
    new_id = cr.fetchone()[0]
    # Bind to the XML id so future upgrades pick it up as managed data
    cr.execute("""
        INSERT INTO ir_model_data (module, name, model, res_id, noupdate)
        VALUES ('elksfrs', 'acct_29999', 'elks.account', %s, true)
        ON CONFLICT DO NOTHING
    """, (new_id,))
