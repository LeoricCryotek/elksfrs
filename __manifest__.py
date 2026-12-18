# -*- coding: utf-8 -*-
{
    "name": "Elks FRS - Financial Reporting System",
    "version": "19.0.4.3.0",
    "category": "Accounting",
    "summary": "Elks Lodge General Ledger, Chart of Accounts, Dues Processing, and FRS CSV exports",
    "description": """
Implements the Elks Lodge Uniform Chart of Accounts, General Ledger,
Dues Payment Processing, and Financial Reporting System (FRS) per the
Grand Lodge Auditing & Accounting Manual.

Features:
- Full Uniform Chart of Accounts (10xxx – 99xxx)
- Lodge Rates / TranCodeID mapping (CLMS-compatible)
- Dues payment processing with auto journal entries
- General journal entries with Elks department tracking
- Monthly FRS actuals CSV export (LodgeNumber, LodgeGLAccount, Date, Amount)
- Annual FRS budget CSV export (LodgeNumber, LodgeGLAccount, FYE, Version, Annual)
- FRS submission tracking with automated monthly reminders
- QuickBooks Online expense sync, PO matching, and retrospective approval requests
- Automatic preservation of legacy elksfrs_qbo data on upgrade
- QuickBooks Desktop CSV/IIF import wizard
- Clover POS transaction CSV import wizard
- Cost-to-sales ratio monitoring (CoGS ≤ 35%, Labor ≤ 35%)
- Year-end closing support with restricted fund accounting
    """,
    "author": "Danny Santiago",
    "website": "https://dannysantiago.info",
    "license": "LGPL-3",
    "depends": [
        "base",
        "account",
        "purchase",  # native PO links; elkspurchase remains optional to avoid a cycle
        "mail",
        "portal",
        "elkscontacts",
    ],
    "data": [
        "security/elksfrs_groups.xml",
        "security/ir.model.access.csv",
        "data/elks_department_data.xml",
        "data/elks_coa_data.xml",
        "data/elks_dues_rate_data.xml",
        "data/elks_frs_cron.xml",
        "data/elks_cash_sequences.xml",
        "data/elks_cash_location_data.xml",
        "wizard/frs_export_wizard_views.xml",
        "wizard/qb_import_wizard_views.xml",
        "wizard/budget_import_wizard_views.xml",
        "wizard/clms_import_dues_views.xml",
        "wizard/process_paid_members_wizard_views.xml",
        "wizard/qb_pnl_reconcile_wizard_views.xml",
        "wizard/clms_payment_import_wizard_views.xml",
        "wizard/qb_coa_import_wizard_views.xml",
        "wizard/qbo_actuals_transform_wizard_views.xml",
        "wizard/journal_po_match_wizard_views.xml",
        "wizard/qbo_vendor_import_wizard_views.xml",
        "wizard/qbo_purge_confirm_wizard_views.xml",
        "wizard/frs_from_qbo_wizard_views.xml",
        "views/elks_budget_amendment_views.xml",
        "views/elks_account_views.xml",
        "views/elks_journal_views.xml",
        "views/elks_dues_views.xml",
        "views/elks_dues_deposit_views.xml",
        "report/dues_receipt_report.xml",
        "report/budget_report.xml",
        "views/elks_frs_submission_views.xml",
        "views/elks_budget_views.xml",
        "views/elks_frs_dashboard_views.xml",
        "views/res_partner_frs_views.xml",
        "views/elks_cash_location_views.xml",
        "views/elks_cash_count_views.xml",
        "views/elks_cash_movement_views.xml",
        "report/cash_count_slip.xml",
        "report/cash_count_meeting_slip.xml",
        "report/change_request_order_slip.xml",
        "report/bank_deposit_slip.xml",
        "report/bag_tag.xml",
        "report/cash_slip_reports.xml",
        "views/elksfrs_menus.xml",
        "security/qbo_rules.xml",
        "data/qbo_data.xml",
        "views/qbo_views.xml",
        "views/qbo_bill_views.xml",
        "views/budget_portal_templates.xml",
        "report/budget_section_report.xml",
        "wizard/budget_report_wizard_views.xml",
    ],
    "external_dependencies": {"python": ["requests"]},
    "installable": True,
    "application": True,
    "pre_init_hook": "_pre_init_migrate_budget_states",
    "post_init_hook": "_post_init_set_default_accounts",
}
