# -*- coding: utf-8 -*-
"""Step 2: Import the QuickBooks Online Vendor List.

Reads a QBO Vendors.xlsx (or CSV) export and populates
elks.qbo.vendor.map rows so Transaction Detail rows can be matched to
res.partner records the lodge already uses. Does NOT create partners;
the treasurer can map each imported vendor to an existing partner on
the resulting list (or leave blank for review).
"""
import base64
import io
import logging

from odoo import api, fields, models, _
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)


class QboVendorImportWizard(models.TransientModel):
    _name = "elks.qbo.vendor.import.wizard"
    _description = "QBO Vendor List Import"

    source_file = fields.Binary("QBO Vendors Export (Excel / CSV)",
                                required=True)
    source_filename = fields.Char("File Name")
    connection_id = fields.Many2one(
        "elks.qbo.connection", string="QuickBooks Connection",
        default=lambda self: self.env['elks.qbo.connection'].sudo()
                    .with_context(active_test=False).search(
                        [('company_id', '=', self.env.company.id)], limit=1),
        help="Vendor maps attach to this connection. Defaults to your "
             "company's existing QBO connection.",
    )
    auto_create_partners = fields.Boolean(
        "Auto-create missing vendor contacts", default=True,
        help="Link each QBO vendor to an existing Odoo contact with the "
             "same name; create a new vendor contact when none exists.",
    )
    created_count = fields.Integer("Created", readonly=True)
    updated_count = fields.Integer("Updated", readonly=True)
    skipped_count = fields.Integer("Skipped", readonly=True)
    result_html = fields.Html("Result", readonly=True, sanitize=False)
    state = fields.Selection([
        ('draft', 'Draft'), ('done', 'Done'),
    ], default='draft')

    _NAME_HEADERS = {'vendor', 'display name as', 'company', 'name',
                     'vendor name', 'display name'}
    _ID_HEADERS = {'id', 'vendor id', 'qbo id', 'quickbooks id'}

    def _parse_rows(self):
        """Return list of {'name': str, 'qbo_id': str}. Accepts either
        xlsx or csv. Finds a header row with a name column and
        (optionally) an id column."""
        import csv
        raw = base64.b64decode(self.source_file)
        fn = (self.source_filename or '').lower()
        rows = []
        if fn.endswith('.xlsx'):
            try:
                from openpyxl import load_workbook
            except ImportError as exc:
                raise UserError(_(
                    "openpyxl not installed — try the CSV export from "
                    "QBO instead.")) from exc
            wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
            ws = wb.active
            rows = [[('' if c is None else str(c).strip())
                     for c in row]
                    for row in ws.iter_rows(values_only=True)]
        elif fn.endswith('.xls'):
            # QBO's vendor list downloads as a legacy .xls (really an
            # HTML-table-in-a-.xls envelope). Try xlrd first, then fall
            # back to parsing it as HTML.
            try:
                import xlrd  # type: ignore
                book = xlrd.open_workbook(file_contents=raw)
                ws = book.sheet_by_index(0)
                rows = [[('' if c is None else str(c).strip())
                         for c in ws.row_values(r)]
                        for r in range(ws.nrows)]
            except Exception:  # noqa: BLE001
                try:
                    import pandas as pd  # type: ignore
                    tables = pd.read_html(io.BytesIO(raw))
                    if not tables:
                        raise UserError(_(
                            "Couldn't read the .xls file. Re-export the "
                            "Vendor List as CSV from QBO instead: Expenses "
                            "→ Vendors → ⚙ gear → Export to Excel, then "
                            "save-as CSV."))
                    df = tables[0].fillna('')
                    rows = [list(df.columns)] + df.astype(str).values.tolist()
                except Exception as exc:  # noqa: BLE001
                    raise UserError(_(
                        "Couldn't read the .xls file (%s). Re-export the "
                        "Vendor List as CSV or .xlsx from QBO.") % exc)
        else:
            text = raw.decode('utf-8-sig', errors='ignore')
            rows = list(csv.reader(io.StringIO(text)))

        # Find header row
        header_idx = None
        name_col = id_col = None
        for i, row in enumerate(rows[:30]):
            lowered = [str(c).strip().lower() for c in row]
            for j, cell in enumerate(lowered):
                if cell in self._NAME_HEADERS and name_col is None:
                    name_col = j
                    header_idx = i
                if cell in self._ID_HEADERS and id_col is None:
                    id_col = j
            if name_col is not None:
                break
        if name_col is None:
            raise UserError(_(
                "Could not find a vendor-name column. Make sure your "
                "QBO vendor export has a 'Vendor' or 'Display Name as' "
                "column, or re-export from Expenses → Vendors → ⚙ gear "
                "→ Export to Excel."))

        parsed = []
        for row in rows[header_idx + 1:]:
            if not row or name_col >= len(row):
                continue
            name = str(row[name_col]).strip()
            if not name or name.lower().startswith('total'):
                continue
            qbo_id = (str(row[id_col]).strip() if id_col is not None
                      and id_col < len(row) else '')
            if not qbo_id:
                # No real QBO ID in export (common) — synthesize from name
                qbo_id = f'NAME:{name}'
            parsed.append({'name': name, 'qbo_id': qbo_id})
        return parsed

    def action_import(self):
        self.ensure_one()
        if not self.connection_id:
            raise UserError(_(
                "No QuickBooks connection exists yet. Create one under "
                "QuickBooks Online → Account & Vendor Mapping first."))
        rows = self._parse_rows()
        Map = self.env['elks.qbo.vendor.map'].sudo()
        existing_by_id = {m.qbo_id: m for m in self.connection_id.vendor_ids}
        existing_by_name = {m.name: m for m in self.connection_id.vendor_ids}
        Partner = self.env['res.partner'].sudo()
        partners_by_name = {
            p.name: p for p in Partner.search(
                [('supplier_rank', '>', 0)])
        }
        created = updated = skipped = 0
        for r in rows:
            m = (existing_by_id.get(r['qbo_id'])
                 or existing_by_name.get(r['name']))
            vals = {}
            if not m:
                # Best-effort auto-match on exact name
                partner = partners_by_name.get(r['name'])
                m = Map.create({
                    'connection_id': self.connection_id.id,
                    'qbo_id': r['qbo_id'],
                    'name': r['name'],
                    'partner_id': partner.id if partner else False,
                })
                existing_by_id[m.qbo_id] = m
                existing_by_name[m.name] = m
                created += 1
                continue
            # Update name if it drifted
            if m.name != r['name']:
                vals['name'] = r['name']
            # Fill missing partner match
            if not m.partner_id:
                partner = partners_by_name.get(r['name'])
                if partner:
                    vals['partner_id'] = partner.id
            if vals:
                m.write(vals)
                updated += 1
            else:
                skipped += 1

        partner_msg = ''
        if self.auto_create_partners:
            pending = Map.search([
                ('connection_id', '=', self.connection_id.id),
                ('partner_id', '=', False),
            ])
            before = len(pending)
            if pending:
                pending.action_create_partners()
            partner_msg = (f" {before} vendor(s) linked to or created as "
                           f"Odoo contacts.")
        unmapped = Map.search_count([
            ('connection_id', '=', self.connection_id.id),
            ('partner_id', '=', False),
        ])
        html = (
            f"<div class='alert alert-success' role='status'>"
            f"<strong>Imported {len(rows)} QBO vendors.</strong> "
            f"Created {created}, updated {updated}, unchanged {skipped}."
            f"{partner_msg}"
            f"</div>"
        )
        if unmapped:
            html += (
                f"<div class='alert alert-warning' role='status'>"
                f"<strong>{unmapped} vendors still need a partner.</strong> "
                f"Open <em>QuickBooks Online → Vendor Mapping</em> and click "
                f"<em>Link / Create Vendor Contacts</em>."
                f"</div>"
            )
        self.write({
            'state': 'done',
            'created_count': created,
            'updated_count': updated,
            'skipped_count': skipped,
            'result_html': html,
        })
        return {
            'type': 'ir.actions.act_window',
            'res_model': self._name,
            'res_id': self.id,
            'view_mode': 'form',
            'target': 'new',
        }

    def action_open_vendor_maps(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('QBO Vendor Mapping'),
            'res_model': 'elks.qbo.vendor.map',
            'view_mode': 'list,form',
            'domain': [('connection_id', '=', self.connection_id.id)],
            'target': 'current',
        }
