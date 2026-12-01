# -*- coding: utf-8 -*-
"""Archive the QBO live-sync path AND wipe its leftover sandbox data.

Steps:
  1. Disable the QBO pull cron.
  2. Null OAuth tokens on existing connection rows.
  3. Delete QBO expenses that were pulled by the live sync and were
     never recorded to the FRS ledger (anything with journal_id IS
     NULL). Journalized expenses stay — they represent real audit
     trail.
  4. Delete account maps that came from the live API (qbo_id does NOT
     start with 'EXCEL-'; those are from the Balance Sheet upload path
     and we want to keep them).
  5. Delete vendor maps that came from the live API (qbo_id does not
     start with 'EXCEL-' or 'NAME:'; upload paths tag theirs that way).
"""


def migrate(cr, version):
    # ---- 1. Disable the pull cron ---------------------------------
    cr.execute("""
        UPDATE ir_cron
           SET active = FALSE
         WHERE id IN (
             SELECT res_id FROM ir_model_data
              WHERE module = 'elksfrs' AND name = 'cron_qbo_pull'
         )
    """)

    # ---- 2. Null OAuth tokens on existing connections -------------
    cr.execute("""
        UPDATE elks_qbo_connection
           SET access_token = NULL,
               refresh_token = NULL,
               realm_id = NULL,
               connected = FALSE,
               environment = 'production'
         WHERE access_token IS NOT NULL
            OR refresh_token IS NOT NULL
            OR realm_id IS NOT NULL
    """)

    # ---- 3. Wipe unjournalized QBO expenses -----------------------
    # These came from the archived live sync. Journalized ones stay.
    cr.execute("""
        DELETE FROM elks_qbo_expense
         WHERE journal_id IS NULL
    """)

    # ---- 4. Wipe account maps that came from the live API ---------
    # Upload-path maps have qbo_id like 'EXCEL-10101'; keep those.
    cr.execute("""
        DELETE FROM elks_qbo_account_map
         WHERE qbo_id IS NOT NULL
           AND qbo_id NOT LIKE 'EXCEL-%%'
    """)

    # ---- 5. Wipe vendor maps that came from the live API ----------
    # Upload-path vendor maps have qbo_id like 'NAME:<vendor>'.
    cr.execute("""
        DELETE FROM elks_qbo_vendor_map
         WHERE qbo_id IS NOT NULL
           AND qbo_id NOT LIKE 'EXCEL-%%'
           AND qbo_id NOT LIKE 'NAME:%%'
    """)
