# -*- coding: utf-8 -*-
"""Leave QBO housekeeping accounts out of FRS submissions.

Adaptive rejects these local QuickBooks accounts (not Grand Lodge
standard numbers). They're excluded until their transactions are moved
to proper accounts in QBO; untick "Leave out of FRS" afterwards.
  11000 Credit Card Clearing Acct · 11001 Bank Clearing
  29200 Opening Bal Unrestricted Funds · 30151 Ask My Client
"""


def migrate(cr, version):
    cr.execute("""
        UPDATE elks_account
           SET frs_exclude = TRUE
         WHERE code IN ('11000', '11001', '29200', '30151')
    """)
