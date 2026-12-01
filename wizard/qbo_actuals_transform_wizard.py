# -*- coding: utf-8 -*-
"""QuickBooks Online → FRS CSV transforms.

Bridge tool for the manual FRS submission workflow documented in the
2020 "FRS Quick Reference Guide For QuickBooks - Online Version" and
the 2019/2024 FRS Introduction PDFs. Two report types supported:

  ACTUALS (Transaction Detail by Account)
    1. Treasurer runs QBO's "Transaction Detail by Account" report
    2. Columns = Account #, Date, Debit, Credit
    3. Date range = one month, a quarter, a fiscal year, whatever
    4. Upload → get FRS_Actuals_<lodge>_<period>.csv

  BALANCE SHEET (as-of snapshot — also feeds the FRS "Beginning Balance"
  one-time upload)
    1. Treasurer runs QBO's "Balance Sheet" report
    2. "As of" = 3/31 (year-end) or any snapshot date
    3. Upload → get FRS_BalanceSheet_<lodge>_<as-of>.csv

Both outputs use the same 4-column FRS Actuals shape per the 2019 spec:

    LodgeNumber, LodgeGLAccount, Date, Amount

For Actuals: Amount = Debit − Credit, one row per transaction (or
aggregated monthly / annually to fiscal year-end 3/31).

For Balance Sheet: Amount = closing balance, Date = the report's
as-of date, one row per balance-sheet account.

The core transforms are exposed as plain functions
(`transform_qbo_to_frs_actuals`, `transform_qbo_to_frs_balance_sheet`)
so other code and tests can call them without instantiating the wizard.
"""
import base64
import calendar
import csv
import io
import logging
import re
from collections import defaultdict
from datetime import date as date_cls, datetime
from decimal import Decimal, ROUND_HALF_UP

from odoo import _, api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)


# Column header aliases QBO may emit depending on locale / version.
# The FRS guide tells treasurers to customize to Account # / Date /
# Debit / Credit — but we also accept QBO's default "Amount" (signed)
# column so the exporter doesn't fail on a vanilla report export.
_COL_ACCOUNT = {'account #', 'account number', 'account no', 'account'}
_COL_DATE    = {'date', 'txn date', 'transaction date'}
_COL_DEBIT   = {'debit'}
_COL_CREDIT  = {'credit'}
_COL_AMOUNT  = {'amount', 'subt nat amount', 'nat amount', 'net amount'}
_COL_NUM     = {'num', 'number', 'doc num', 'docnum', 'ref', 'ref #'}
_COL_DESC    = {'description', 'memo/description', 'memo', 'description/memo'}
_COL_TXNTYPE = {'transaction type', 'type', 'txn type'}
_COL_NAME    = {'name', 'customer/vendor', 'vendor display name',
                'vendor', 'customer full name', 'display name'}


def _cell_str(row, idx):
    if idx is None or idx >= len(row):
        return ''
    c = row[idx]
    if c is None:
        return ''
    return str(c).strip()

# Account-number pattern: 5-digit code, optional 1-2 char subaccount.
# Matches both "10101" and "10104A" and "21200A" and "10104B1".
_ACCT_RE = re.compile(r'^\s*(\d{4,5})([A-Za-z0-9]{0,2})\s*$')

# QBO often puts the account header as "10101 Cash on Hand General"
# at the top of an account's transaction section. Capture the code.
_ACCT_HEADER_RE = re.compile(r'^\s*(\d{4,5})([A-Za-z0-9]{0,2})\s+\S')

# "Total for Account XXX", "Total 10101 Cash on Hand General",
# "Total September 2026", "TOTAL" — all skip.
_TOTAL_PATTERNS = (
    re.compile(r'^\s*total\b', re.I),
    re.compile(r'^\s*grand\s+total', re.I),
    re.compile(r'^\s*subtotal', re.I),
)


# ==================================================================
# Pure-Python transform (importable, testable without an Odoo env)
# ==================================================================
def transform_qbo_to_frs_actuals(
    raw_bytes,
    filename,
    lodge_number,
    aggregation='transaction',
    encoding='utf-8-sig',
    # backward-compat shim: callers passing aggregate_monthly=True still work
    aggregate_monthly=None,
):
    """Convert a QBO Transaction Detail export to an FRS Actuals CSV.

    :param bytes raw_bytes: the uploaded file content
    :param str filename: original filename (used to detect .xlsx vs .csv)
    :param str lodge_number: 4-digit lodge number for column 1
    :param str aggregation: one of 'transaction' (one row per txn,
        default), 'monthly' (one row per (account, month) at month-end),
        or 'annual' (one row per (account, Elks FYE 3/31))
    :param bool aggregate_monthly: deprecated — kept for backward
        compat; if True, forces aggregation='monthly'
    :param str encoding: text encoding for .csv inputs

    :returns: dict with keys:
        - 'csv_bytes': UTF-8 bytes of the FRS Actuals CSV
        - 'suggested_filename': FRS_Actuals_<lodge>_<YYYY-MM>.csv or
          FRS_Actuals_<lodge>_<YYYY-MM>_to_<YYYY-MM>.csv when the data
          spans multiple months
        - 'row_count': int, rows in the output CSV (excluding header)
        - 'min_date' / 'max_date': date objects of the data range
        - 'skipped': list of {row, reason} for diagnostic display
    """
    if not raw_bytes:
        raise ValueError("No file content provided.")
    if not lodge_number or not lodge_number.strip():
        raise ValueError("Lodge number is required.")

    lodge_number = lodge_number.strip().zfill(4)  # FRS: 4-digit, e.g. 0896
    is_xlsx = (filename or '').lower().endswith(('.xlsx', '.xlsm', '.xls'))

    if is_xlsx:
        rows = _read_xlsx(raw_bytes)
    else:
        rows = _read_csv(raw_bytes, encoding)

    txns, skipped = _extract_transactions(rows)

    if not txns:
        raise ValueError(
            "No transactions found in the file. Make sure you exported "
            "the 'Transaction Detail by Account' report with columns "
            "Account #, Date, Debit, Credit.")

    # Backward-compat: honor the old boolean if the new selector wasn't set
    if aggregate_monthly:
        aggregation = 'monthly'
    if aggregation not in ('transaction', 'monthly', 'annual'):
        raise ValueError(
            f"aggregation must be 'transaction', 'monthly', or 'annual'; "
            f"got {aggregation!r}"
        )

    if aggregation == 'monthly':
        txns = _aggregate_monthly(txns)
    elif aggregation == 'annual':
        txns = _aggregate_annual(txns)

    # Sort for deterministic output: account, then date
    txns.sort(key=lambda t: (t['account'], t['date']))

    min_d = min(t['date'] for t in txns)
    max_d = max(t['date'] for t in txns)

    # Build CSV
    output = io.StringIO()
    writer = csv.writer(output, lineterminator='\n')
    writer.writerow(['LodgeNumber', 'LodgeGLAccount', 'Date', 'Amount'])
    for t in txns:
        amt = t['amount'].quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        if amt == 0:
            # FRS typically ignores zero-amount rows; skip to keep file clean.
            continue
        writer.writerow([
            lodge_number,
            t['account'],
            t['date'].strftime('%m/%d/%Y'),
            f"{amt:.2f}",
        ])

    csv_bytes = output.getvalue().encode('utf-8')

    # Filename convention matches the existing frs_export_wizard output.
    # Annual mode gets a fiscal-year-end tag for clarity.
    if aggregation == 'annual':
        unique_fyes = sorted({t['date'] for t in txns})
        if len(unique_fyes) == 1:
            period_tag = f"FY{unique_fyes[0].year}"  # e.g. FY2027 means 4/1/26-3/31/27
        else:
            period_tag = (
                f"FY{unique_fyes[0].year}_to_FY{unique_fyes[-1].year}"
            )
    elif min_d.year == max_d.year and min_d.month == max_d.month:
        period_tag = min_d.strftime('%Y-%m')
    else:
        period_tag = f"{min_d.strftime('%Y-%m')}_to_{max_d.strftime('%Y-%m')}"
    suggested_filename = f"FRS_Actuals_{lodge_number}_{period_tag}.csv"

    # Row count: subtract header line
    row_count = csv_bytes.count(b'\n') - 1

    return {
        'csv_bytes': csv_bytes,
        'suggested_filename': suggested_filename,
        'row_count': row_count,
        'min_date': min_d,
        'max_date': max_d,
        'skipped': skipped,
    }


# ==================================================================
# File readers — normalize to list[list[str|None]]
# ==================================================================
def _read_xlsx(raw_bytes):
    try:
        import openpyxl
    except ImportError as exc:
        raise ValueError(
            "openpyxl is required to read Excel files. Install it "
            "(`pip install openpyxl`), or export the QBO report as CSV "
            "instead.") from exc
    wb = openpyxl.load_workbook(
        io.BytesIO(raw_bytes), read_only=True, data_only=True)
    ws = wb.active
    out = []
    for row in ws.iter_rows(values_only=True):
        out.append([_cell_to_str(c) for c in row])
    wb.close()
    return out


def _read_csv(raw_bytes, encoding):
    text = _decode_text(raw_bytes, encoding)
    rdr = csv.reader(io.StringIO(text))
    return [list(row) for row in rdr]


def _decode_text(raw_bytes, encoding):
    for enc in (encoding, 'utf-8-sig', 'cp1252', 'latin-1'):
        try:
            return raw_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode('utf-8', errors='replace')


def _cell_to_str(cell):
    if cell is None:
        return ''
    if isinstance(cell, (int, float, Decimal)):
        return str(cell)
    if isinstance(cell, (datetime, date_cls)):
        return cell.isoformat()
    return str(cell)


# ==================================================================
# Transaction extraction — the core parser
# ==================================================================
def _extract_transactions(rows, name_lookup=None):
    """Walk the QBO export and yield transaction dicts.

    Handles QBO's quirks: title rows, blank rows, account section
    headers, month sub-headers, total/subtotal rows, and the three
    shapes QBO uses for identifying the account:
      - Account # on the row (FRS-customized layout)
      - "<code> <name>" section header above the rows
      - "<name only>" section header (QBO default export when
        "Enable account numbers" is OFF). In this case we resolve the
        name to a code via ``name_lookup``, which should be a dict of
        {lowercased_name: code}. Rows under names we can't resolve are
        collected in ``skipped`` with a clear reason.

    ``name_lookup`` lets the caller pass in the Elks CoA + QBO account
    map so the parser doesn't have to know about Odoo models.
    """
    # Find header row and column positions
    header_idx, cols = _find_header(rows)
    if header_idx is None:
        raise ValueError(
            "Could not find a header row with Date and either "
            "Debit+Credit or Amount columns. Re-export from QBO: "
            "Reports → Transaction Detail by Account → Export to Excel.")

    name_lookup = name_lookup or {}
    txns = []
    skipped = []
    current_account = None  # set when we encounter a section header
    unresolved_names = set()

    for i in range(header_idx + 1, len(rows)):
        row = rows[i]
        if _is_blank(row):
            continue

        # First column often contains the account header or total marker
        first_cell = (row[0] or '').strip() if row else ''

        # Total / subtotal row → skip
        if any(p.match(first_cell) for p in _TOTAL_PATTERNS):
            continue

        # Account section header with code: "10101 Cash on Hand General"
        m = _ACCT_HEADER_RE.match(first_cell)
        if m:
            current_account = f"{m.group(1)}{m.group(2).upper()}"
            continue

        # Account section header, name-only (QBO default export).
        # Heuristic: short cell in column A, no date/amount on this row,
        # no digits leading, and matches one of our known names.
        if (first_cell and len(first_cell) < 80
                and not any(ch.isdigit() for ch in first_cell[:1])
                and _looks_like_section_header(row, cols)):
            key = first_cell.lower().strip(':').strip()
            code = name_lookup.get(key)
            if code:
                current_account = code
                continue
            # Not in our lookup — track it and skip rows under it
            unresolved_names.add(first_cell)
            current_account = None
            continue

        # Try to extract transaction fields
        try:
            acct = _extract_account(row, cols, current_account)
            dt = _extract_date(row, cols)
            if dt is None:
                # Likely a QBO month header like "September 2026" — skip
                continue
            if cols.get('debit') is not None and cols.get('credit') is not None:
                debit = _extract_decimal(row, cols['debit'])
                credit = _extract_decimal(row, cols['credit'])
                amount = debit - credit
            elif cols.get('amount') is not None:
                # QBO's signed Amount column: positive = debit, negative = credit
                amount = _extract_decimal(row, cols['amount'])
            else:
                continue

            if not acct:
                last_header = next(iter(unresolved_names), None) if unresolved_names else None
                reason = ('account name not in Elks CoA: '
                          f'"{last_header}" — map it under QBO '
                          'Connections → Account Mapping') if last_header else (
                    'no account number on row and no section header above; '
                    'turn on "Enable account numbers" in QBO Advanced '
                    'settings so each row carries its code')
                skipped.append({'row': i + 1, 'reason': reason})
                continue

            # Pull Num + Description if the columns are known, for
            # richer dedup + journal-entry memos.
            num = _cell_str(row, cols.get('num'))
            desc = _cell_str(row, cols.get('description'))
            txn_type = _cell_str(row, cols.get('txn_type'))
            name = _cell_str(row, cols.get('name'))
            txns.append({
                'account': acct,
                'date': dt,
                'amount': amount,
                'num': num,
                'description': desc,
                'txn_type': txn_type,
                'name': name,
                'row': i + 1,  # original row — final dedup fallback
            })
        except _SkipRow as sr:
            skipped.append({'row': i + 1, 'reason': str(sr)})
            continue
        except Exception as exc:  # noqa: BLE001
            skipped.append({'row': i + 1, 'reason': f"parse error: {exc}"})
            continue

    return txns, skipped


def _looks_like_section_header(row, cols):
    """True if the row has a non-empty first cell and nothing in the
    date or amount columns — the shape of a QBO section header."""
    date_idx = cols.get('date')
    amt_idx = cols.get('amount')
    debit_idx = cols.get('debit')
    credit_idx = cols.get('credit')
    for idx in (date_idx, amt_idx, debit_idx, credit_idx):
        if idx is None or idx >= len(row):
            continue
        cell = row[idx]
        if cell and str(cell).strip():
            return False
    return True


class _SkipRow(Exception):
    """Raise to skip a row with a specific reason."""


def _find_header(rows):
    """Locate the header row and return (row_index, {name: col_idx}).

    Accepts two column layouts:
      1. FRS-guide custom: Account # · Date · Debit · Credit
      2. QBO vanilla export: Date · ... · Amount (signed, negative = credit)
    Account # may live in its own column OR only on section-header rows.
    """
    for i, row in enumerate(rows[:30]):
        if not row:
            continue
        normalized = [(c or '').strip().lower() for c in row]
        cols = {}
        for j, cell in enumerate(normalized):
            if cell in _COL_ACCOUNT and 'account' not in cols:
                cols['account'] = j
            elif cell in _COL_DATE and 'date' not in cols:
                cols['date'] = j
            elif cell in _COL_DEBIT and 'debit' not in cols:
                cols['debit'] = j
            elif cell in _COL_CREDIT and 'credit' not in cols:
                cols['credit'] = j
            elif cell in _COL_AMOUNT and 'amount' not in cols:
                cols['amount'] = j
            elif cell in _COL_NUM and 'num' not in cols:
                cols['num'] = j
            elif cell in _COL_DESC and 'description' not in cols:
                cols['description'] = j
            elif cell in _COL_TXNTYPE and 'txn_type' not in cols:
                cols['txn_type'] = j
            elif cell in _COL_NAME and 'name' not in cols:
                cols['name'] = j
        has_date = 'date' in cols
        has_dr_cr = 'debit' in cols and 'credit' in cols
        has_amount = 'amount' in cols
        if has_date and (has_dr_cr or has_amount):
            # Fill in missing keys so downstream lookups are safe.
            cols.setdefault('account', None)
            cols.setdefault('debit', None)
            cols.setdefault('credit', None)
            cols.setdefault('amount', None)
            return i, cols
    return None, None


def _is_blank(row):
    return not row or all(
        (c is None or (isinstance(c, str) and not c.strip()))
        for c in row
    )


def _extract_account(row, cols, current_account):
    """Return the account code from the row, or fall back to context."""
    idx = cols.get('account')
    if idx is not None and idx < len(row):
        raw = (row[idx] or '').strip() if row[idx] else ''
        m = _ACCT_RE.match(raw)
        if m:
            return f"{m.group(1)}{m.group(2).upper()}"
    return current_account


def _extract_date(row, cols):
    idx = cols['date']
    if idx >= len(row):
        return None
    cell = row[idx]
    if not cell:
        return None
    s = str(cell).strip()
    if not s:
        return None
    # Try ISO (from openpyxl date cells), then US, then month-day-year
    for fmt in ('%Y-%m-%d', '%Y-%m-%dT%H:%M:%S',
                '%m/%d/%Y', '%m/%d/%y',
                '%m-%d-%Y', '%m-%d-%y'):
        try:
            return datetime.strptime(s[:19], fmt).date()
        except ValueError:
            continue
    # openpyxl may give us a bare 'YYYY-MM-DD 00:00:00' string
    try:
        return datetime.fromisoformat(s).date()
    except ValueError:
        pass
    return None


def _extract_decimal(row, idx):
    if idx is None or idx >= len(row):
        return Decimal('0')
    cell = row[idx]
    if cell in (None, ''):
        return Decimal('0')
    s = str(cell).strip()
    if not s:
        return Decimal('0')
    # Strip $ and commas; handle parentheses as negatives
    neg = s.startswith('(') and s.endswith(')')
    s = s.strip('()').replace('$', '').replace(',', '').strip()
    if not s or s == '-':
        return Decimal('0')
    try:
        val = Decimal(s)
    except Exception:  # noqa: BLE001
        raise _SkipRow(f"not a number in debit/credit: {cell!r}")
    return -val if neg else val


def _aggregate_monthly(txns):
    """Collapse per-txn rows into one row per (account, month-end)."""
    totals = defaultdict(Decimal)
    for t in txns:
        key = (t['account'], t['date'].year, t['date'].month)
        totals[key] += t['amount']
    out = []
    for (acct, yy, mm), amt in totals.items():
        last_day = calendar.monthrange(yy, mm)[1]
        out.append({
            'account': acct,
            'date': date_cls(yy, mm, last_day),
            'amount': amt,
        })
    return out


def _fiscal_year_end(d):
    """Return the 3/31 that closes the Elks fiscal year containing date d.

    Lodge fiscal year is April 1 → March 31 per the AA Manual. A txn
    on 2026-04-05 belongs to FY ending 2027-03-31; a txn on 2026-03-15
    belongs to FY ending 2026-03-31.
    """
    if d.month >= 4:
        return date_cls(d.year + 1, 3, 31)
    return date_cls(d.year, 3, 31)


def _aggregate_annual(txns):
    """Collapse per-txn rows into one row per (account, fiscal-year-end)."""
    totals = defaultdict(Decimal)
    for t in txns:
        fye = _fiscal_year_end(t['date'])
        totals[(t['account'], fye)] += t['amount']
    return [
        {'account': acct, 'date': fye, 'amount': amt}
        for (acct, fye), amt in totals.items()
    ]


# ==================================================================
# Balance Sheet transform (QBO Balance Sheet export → FRS CSV)
# ==================================================================
# Section headers / total markers to skip in the Balance Sheet export.
# We match case-insensitively, substring at the start of column A.
_BALANCE_SHEET_SKIP_PREFIXES = (
    'total', 'grand total', 'subtotal',
    # Section headers QBO emits — treat the account rows that follow
    # as children and skip the header itself.
    'assets', 'current assets', 'bank accounts', 'accounts receivable',
    'other current assets', 'fixed assets', 'other assets',
    'liabilities and equity', 'liabilities', 'current liabilities',
    'credit cards', 'other current liabilities',
    'long-term liabilities', 'long term liabilities',
    'equity', 'retained earnings', 'net income',
)


def transform_qbo_to_frs_balance_sheet(
    raw_bytes,
    filename,
    lodge_number,
    as_of_date=None,
    encoding='utf-8-sig',
):
    """Convert a QBO Balance Sheet export to a 4-column FRS CSV.

    :param bytes raw_bytes: file content
    :param str filename: original filename (used to detect .xlsx vs .csv)
    :param str lodge_number: 4-digit lodge number for column 1
    :param date as_of_date: the balance-sheet "as of" date; if None,
        we try to detect it from the report title and fall back to
        today.
    :param str encoding: text encoding for .csv inputs

    :returns: dict with same keys as transform_qbo_to_frs_actuals.
    """
    if not raw_bytes:
        raise ValueError("No file content provided.")
    if not lodge_number or not lodge_number.strip():
        raise ValueError("Lodge number is required.")

    lodge_number = lodge_number.strip().zfill(4)  # FRS: 4-digit, e.g. 0896
    is_xlsx = (filename or '').lower().endswith(('.xlsx', '.xlsm', '.xls'))

    if is_xlsx:
        rows = _read_xlsx(raw_bytes)
    else:
        rows = _read_csv(raw_bytes, encoding)

    detected_date = _detect_balance_sheet_date(rows)
    as_of = as_of_date or detected_date or date_cls.today()

    accounts, skipped = _extract_balance_sheet_rows(rows)
    if not accounts:
        raise ValueError(
            "No balance-sheet accounts found. Make sure you uploaded "
            "QBO's 'Balance Sheet' report (not the Trial Balance or "
            "P&L) and that account numbers are shown.")

    # Sort for deterministic output
    accounts.sort(key=lambda a: a['account'])

    output = io.StringIO()
    writer = csv.writer(output, lineterminator='\n')
    writer.writerow(['LodgeNumber', 'LodgeGLAccount', 'Date', 'Amount'])
    row_count = 0
    for a in accounts:
        amt = a['amount'].quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        if amt == 0:
            continue
        writer.writerow([
            lodge_number,
            a['account'],
            as_of.strftime('%m/%d/%Y'),
            f"{amt:.2f}",
        ])
        row_count += 1

    csv_bytes = output.getvalue().encode('utf-8')
    suggested_filename = (
        f"FRS_BalanceSheet_{lodge_number}_{as_of.strftime('%Y-%m-%d')}.csv"
    )
    return {
        'csv_bytes': csv_bytes,
        'suggested_filename': suggested_filename,
        'row_count': row_count,
        'min_date': as_of,
        'max_date': as_of,
        'skipped': skipped,
    }


def _detect_balance_sheet_date(rows):
    """Scan the top rows for an 'As of MM/DD/YYYY' or similar date."""
    pat = re.compile(
        r'as\s+of\s+(\w+\s+\d{1,2},?\s+\d{4}|\d{1,2}/\d{1,2}/\d{2,4}|\d{4}-\d{2}-\d{2})',
        re.IGNORECASE,
    )
    for row in rows[:10]:
        for cell in row:
            if not cell:
                continue
            m = pat.search(str(cell))
            if m:
                return _parse_flexible_date(m.group(1))
    return None


def _parse_flexible_date(s):
    s = (s or '').strip().rstrip(',').strip()
    for fmt in ('%B %d, %Y', '%B %d %Y', '%b %d, %Y', '%b %d %Y',
                '%m/%d/%Y', '%m/%d/%y', '%Y-%m-%d'):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _extract_balance_sheet_rows(rows, name_lookup=None):
    """Find each balance-sheet account row and its closing balance.

    QBO Balance Sheet export typically has:
      col A — account name (sometimes with embedded account #), indented
              by nesting level; or "Total Assets" / "Total Current
              Liabilities" / section headers
      col N (last numeric column) — the balance as of the report date

    We look for rows whose col A contains a recognizable 5-digit account
    code (anywhere in the string — handles "10101 Cash on Hand" and
    "Cash on Hand (10101)") and take the right-most numeric cell as the
    balance.
    """
    out = []
    skipped = []
    for i, row in enumerate(rows):
        if _is_blank(row):
            continue

        first_cell = str((row[0] if row else '') or '').strip()
        first_lower = first_cell.lower()
        # QBO's computed equity lines carry real money (Net Income is the
        # YTD P&L) but have no GL number. Keep them so the Treasurer's
        # Report balances and the opening-balance JE can absorb them.
        special = None
        if first_lower in ('net income', 'retained earnings'):
            special = ('NETINCOME' if first_lower == 'net income'
                       else 'RETAINED')
        elif any(first_lower.startswith(p) for p in _BALANCE_SHEET_SKIP_PREFIXES):
            continue

        acct = special or _find_account_in_text(first_cell)
        if not acct:
            # Maybe the account # is elsewhere in the row
            for cell in row[1:]:
                if cell:
                    acct = _find_account_in_text(str(cell))
                    if acct:
                        break
        if not acct:
            # Bank-feed / card accounts with no GL number, e.g.
            # "ENTERTAINMENT CHECKING (0043)". Keyed by the last-4 so
            # the treasurer can map them once on the Account Mapping
            # list. Checked before the name lookup so a mapped feed row
            # never overwrites the numbered account's cached balance.
            feed = re.search(r'\((\d{4})\)\s*$', first_cell)
            if feed:
                acct = f"FEED-{feed.group(1)}"
        if not acct and name_lookup:
            # QBO default export: no account numbers at all. Try to
            # match the first-cell text (stripping indent + section
            # marks) against the Elks CoA by name.
            # Resolved rows keep their own identity (NAMED-<label>) so a
            # name-only QBO account never overwrites the cached balance
            # of the numbered account it's mapped to.
            name_key = first_cell.strip(' :').lower()
            if name_lookup.get(name_key):
                acct = f"NAMED-{first_cell.strip(' :')}"
        if not acct:
            # Not an account row — section header we didn't match, etc.
            continue

        # Right-most numeric cell is the balance.
        balance = None
        for cell in reversed(row):
            if cell in (None, ''):
                continue
            s = str(cell).strip()
            if not s:
                continue
            # Skip cells that are obviously text (contain letters)
            if re.search(r'[A-Za-z]', s.replace('e', '').replace('E', '')):
                continue
            try:
                neg = s.startswith('(') and s.endswith(')')
                clean = s.strip('()').replace('$', '').replace(',', '').strip()
                if not clean or clean == '-':
                    balance = Decimal('0')
                    break
                balance = Decimal(clean)
                if neg:
                    balance = -balance
                break
            except Exception:  # noqa: BLE001
                continue
        if balance is None:
            # Parent account rows with no own balance (QBO rolls them
            # up from sub-accounts) legitimately have a blank cell.
            # Skip silently when every non-first cell in the row is
            # truly empty — not an error worth surfacing.
            tail = [c for c in row[1:] if c not in (None, '')]
            if not tail:
                continue
            skipped.append({
                'row': i + 1,
                'reason': f"found account {acct} but no numeric balance",
            })
            continue
        out.append({'account': acct, 'amount': balance,
                    'label': first_cell})
    return out, skipped


def _find_account_in_text(s):
    """Search a string for a 5-digit account code + optional 1-2 char sub.

    Elks Uniform CoA is strictly 5 digits, so we require 5 — a 4-digit
    match would collide with the report-header year (e.g. the "As of
    Nov 30, 2026" title) and other stray numerics. Codes starting with
    the digit 1-9 only (no leading 0 outside specific CoA sections) —
    kept permissive here, filtered by the acct dictionary downstream.
    """
    if not s:
        return None
    s = str(s)
    # Skip strings that are OBVIOUSLY a report date like "As of Nov 30, 2026"
    if re.search(r'as\s+of\b', s, re.I):
        return None
    m = re.search(r'(?<!\d)(\d{5})([A-Za-z0-9]{0,2})(?!\d)', s)
    if m:
        return f"{m.group(1)}{m.group(2).upper()}"
    return None


# ==================================================================
# Odoo wizard
# ==================================================================
class QboActualsTransformWizard(models.TransientModel):
    _name = 'qbo.actuals.transform.wizard'
    _description = 'QuickBooks Online → FRS CSV Transform'

    report_type = fields.Selection([
        ('actuals', 'Actuals (Transaction Detail by Account)'),
        ('balance_sheet', 'Balance Sheet (as-of snapshot)'),
    ], default='actuals', required=True, string='QBO Report Type',
       help="Which QBO report you're pulling.\n\n"
            "Actuals: Transaction Detail by Account. Can be any date "
            "range — a single month, YTD, or a full fiscal year.\n\n"
            "Balance Sheet: an as-of snapshot. One row per balance-sheet "
            "account showing its closing balance. Used for the FRS "
            "one-time Beginning Balance file and for year-end reports.",
    )

    source = fields.Selection([
        # 'qbo_live' option archived — the Intuit OAuth integration is
        # not used; see views/qbo_views.xml for the full note.
        ('upload',   'Upload Excel / CSV export from QBO'),
    ], string='Data Source', default='upload', required=True,
       help="Upload file: for when you want to tweak the export in "
            "Excel first or you're offline / disconnected.")

    connection_id = fields.Many2one(
        'elks.qbo.connection', string='QuickBooks Connection',
        default=lambda self: self.env['elks.qbo.connection'].search(
            [('connected', '=', True), ('active', '=', True)], limit=1),
        help="The QBO connection to pull from. Defaults to your active "
             "one if there's only a single connection.",
    )
    connection_environment = fields.Selection(
        related='connection_id.environment', readonly=True,
    )

    # Period controls (used for QBO-live Actuals pulls)
    period_preset = fields.Selection([
        ('fytd',         'Fiscal YTD (Apr 1 → last complete month)'),
        ('fytd_today',   'Fiscal YTD (Apr 1 → today)'),
        ('last_month',   'Prior Full Month'),
        ('this_month',   'This Month to Date'),
        ('current_fy',   'Current Fiscal Year (full)'),
        ('prior_fy',     'Prior Fiscal Year (full)'),
        ('custom',       'Custom Date Range'),
    ], default='fytd', string='Period',
       help="FRS Adaptive overwrites prior data on resubmission, so "
            "submitting Fiscal YTD each time is the safest mode — every "
            "backdated correction stays in sync.")
    period_start = fields.Date('Period Start')
    period_end = fields.Date('Period End')

    source_file = fields.Binary(
        'QBO Export (Excel or CSV)', attachment=False,
        help="The QBO report exported as .xlsx or .csv.",
    )
    source_filename = fields.Char('Source Filename')

    lodge_number = fields.Char(
        'Lodge Number', required=True,
        default=lambda self: self._default_lodge_number(),
        help="4-digit lodge number for column 1 of the FRS CSV. "
             "Pre-filled from Lodge Settings.",
    )

    # Actuals-only
    aggregation = fields.Selection([
        ('transaction', 'One row per transaction'),
        ('monthly',     'Monthly totals (1 row per account × month-end)'),
        ('annual',      'Annual totals (1 row per account × FYE 3/31)'),
    ], default='transaction', string='Aggregation',
       help="How to summarize the Actuals.\n\n"
            "Transaction: emit every QBO transaction line individually "
            "with its original date. Produces the largest file but "
            "preserves the audit trail.\n\n"
            "Monthly: roll up to one row per (account, month), dated at "
            "month-end. Smaller file; standard monthly FRS submission.\n\n"
            "Annual: roll up to one row per (account, fiscal year), "
            "dated at the Elks FYE of 3/31. Useful for year-end review "
            "and sanity-checking the sum of twelve monthly submissions.",
    )

    # Balance-sheet-only
    balance_sheet_as_of = fields.Date(
        'Balance Sheet As-Of Date',
        help="Override the as-of date for the Balance Sheet export. "
             "Leave blank to auto-detect from the report title; falls "
             "back to today if no 'As of ...' header is found.",
    )
    post_opening_balance = fields.Boolean(
        'Post as opening balances',
        help="Instead of refreshing the dashboard cache, post ONE "
             "journal entry that seeds every balance-sheet account with "
             "its QBO balance as of this Balance Sheet's date. Use a "
             "Balance Sheet dated the day before your first Transaction "
             "Detail date (e.g. 12/31/2025 for a Jan–Nov 2026 export).",
    )
    opening_msg = fields.Char(readonly=True)

    encoding = fields.Selection([
        ('utf-8-sig', 'UTF-8 (BOM)'),
        ('utf-8',     'UTF-8'),
        ('cp1252',    'Windows-1252'),
        ('latin-1',   'Latin-1'),
    ], default='utf-8-sig', string='CSV Encoding',
       help="Only used for .csv inputs; ignored for .xlsx.")

    # ------------------------------------------------------------------
    # Import mode — default behavior. Writes into Odoo so the ledger
    # reflects QBO data; FRS exports then pull from Odoo natively.
    # ------------------------------------------------------------------
    import_to_odoo = fields.Boolean(
        'Import into Odoo', default=True,
        help="Default. Upload parses the file and creates matching "
             "records in Odoo:\n"
             "  • Transaction Detail  → elks.journal.entry records "
             "(auto-posted when all accounts resolve; draft for review "
             "otherwise). Dedupes by content hash, so re-uploading the "
             "same file is safe — nothing duplicates.\n"
             "  • Balance Sheet       → updates the cached balance on "
             "each elks.qbo.account.map row so the dashboard's Bank "
             "Accounts tile stays fresh.\n\n"
             "Uncheck this to only produce the FRS CSV (old behavior).",
    )
    prepare_frs_file = fields.Selection([
        ('no',       'No — just import, no CSV'),
        ('ytd',      'Yes — Fiscal YTD (default for monthly FRS submissions)'),
        ('monthly',  'Yes — Prior Full Month only'),
        ('annual',   'Yes — Full fiscal year'),
    ], default='no', string='Prepare FRS CSV too?',
       help="After importing, also produce the FRS-ready CSV for "
            "emailing to adaptive@elks.cloud.\n\n"
            "YTD is recommended because Adaptive overwrites prior "
            "data on each submission — sending the full year every "
            "month keeps all corrections in sync automatically.")

    # Results of the import pass
    import_jes_created = fields.Integer('Journal Entries Created', readonly=True)
    import_jes_posted = fields.Integer('Journal Entries Auto-Posted', readonly=True)
    import_jes_draft = fields.Integer('Journal Entries Left in Draft', readonly=True)
    import_jes_skipped = fields.Integer('Journal Entries Skipped (duplicates)', readonly=True)
    import_balances_updated = fields.Integer('Account Balances Updated', readonly=True)

    # Results
    state = fields.Selection([
        ('draft', 'Ready'),
        ('done',  'Done'),
    ], default='draft')
    result_file = fields.Binary('FRS Actuals CSV', readonly=True, attachment=False)
    result_filename = fields.Char('Suggested Filename', readonly=True)
    result_row_count = fields.Integer('Rows (excl. header)', readonly=True)
    result_min_date = fields.Date('First Transaction Date', readonly=True)
    result_max_date = fields.Date('Last Transaction Date', readonly=True)
    report_html = fields.Html('Report', readonly=True, sanitize=False)

    @api.model
    def _default_lodge_number(self):
        settings = self.env['elks.lodge.settings'].sudo().search([], limit=1)
        return (settings.lodge_number or '').strip() if settings else ''

    # ==================================================================
    # Period preset resolution (mirrors frs_export_wizard)
    # ==================================================================
    @staticmethod
    def _fy_bounds(d):
        from datetime import date
        if d.month >= 4:
            return (date(d.year, 4, 1), date(d.year + 1, 3, 31))
        return (date(d.year - 1, 4, 1), date(d.year, 3, 31))

    @staticmethod
    def _last_complete_month_end(d):
        from datetime import timedelta
        return d.replace(day=1) - timedelta(days=1)

    def _apply_preset(self):
        from datetime import date
        today = fields.Date.context_today(self)
        fy_start, fy_end = self._fy_bounds(today)
        p = self.period_preset or 'fytd'
        if p == 'fytd':
            end = self._last_complete_month_end(today)
            self.period_start = fy_start
            self.period_end = end if end >= fy_start else today
        elif p == 'fytd_today':
            self.period_start = fy_start
            self.period_end = today
        elif p == 'this_month':
            self.period_start = today.replace(day=1)
            self.period_end = today
        elif p == 'last_month':
            end = self._last_complete_month_end(today)
            self.period_start = end.replace(day=1)
            self.period_end = end
        elif p == 'current_fy':
            self.period_start = fy_start
            self.period_end = fy_end
        elif p == 'prior_fy':
            self.period_start = date(fy_start.year - 1, 4, 1)
            self.period_end = date(fy_start.year, 3, 31)

    @api.onchange('period_preset', 'source', 'report_type')
    def _onchange_period(self):
        if self.source == 'qbo_live' and self.report_type == 'actuals' \
                and self.period_preset != 'custom':
            self._apply_preset()

    @api.model
    def default_get(self, fields_list):
        vals = super().default_get(fields_list)
        if (vals.get('source', 'qbo_live') == 'qbo_live'
                and vals.get('report_type', 'actuals') == 'actuals'
                and vals.get('period_preset', 'fytd') != 'custom'):
            tmp = self.new(vals)
            tmp._apply_preset()
            vals['period_start'] = tmp.period_start
            vals['period_end'] = tmp.period_end
        return vals

    # ==================================================================
    # Main action
    # ==================================================================
    def action_transform(self):
        self.ensure_one()
        if not self.import_to_odoo and self.prepare_frs_file == 'no':
            raise UserError(_(
                "Pick at least one: 'Import into Odoo' and/or "
                "'Prepare FRS CSV too?'. The wizard needs something "
                "to do."))

        # Parse the source ONCE — both import and CSV use the same rows.
        if self.source == 'qbo_live':
            parsed = self._parse_from_qbo_live()
        else:
            parsed = self._parse_from_upload()

        # Import pass (optional, default on)
        stats = {'created': 0, 'posted': 0, 'draft': 0,
                 'skipped': 0, 'balances': 0}
        if self.import_to_odoo:
            if self.report_type == 'actuals':
                stats.update(self._import_actuals_to_odoo(parsed.get('txns', [])))
            else:
                stats.update(self._import_balance_sheet_to_odoo(
                    parsed.get('accounts', []), parsed.get('as_of')))

        # CSV pass (optional)
        result = {
            'csv_bytes': b'', 'suggested_filename': '',
            'row_count': 0, 'min_date': None, 'max_date': None,
            'skipped': parsed.get('skipped', []),
        }
        if self.prepare_frs_file != 'no':
            # Map the "Prepare FRS File" selector to an aggregation.
            # YTD = per-transaction (full detail); monthly = rollup;
            # annual = FYE rollup.
            saved_agg = self.aggregation
            self.aggregation = {
                'ytd': 'transaction',
                'monthly': 'monthly',
                'annual': 'annual',
            }.get(self.prepare_frs_file, saved_agg)
            try:
                if self.report_type == 'balance_sheet':
                    result = self._build_balance_sheet_csv(
                        parsed.get('accounts', []),
                        parsed.get('skipped', []),
                        parsed.get('as_of'))
                else:
                    result = self._build_actuals_csv(
                        parsed.get('txns', []),
                        parsed.get('skipped', []))
                result['suggested_filename'] = self._frs_canonical_filename(result)
            finally:
                self.aggregation = saved_agg
        else:
            # No CSV; fill in date bounds from parsed data for the report.
            if parsed.get('txns'):
                result['min_date'] = min(t['date'] for t in parsed['txns'])
                result['max_date'] = max(t['date'] for t in parsed['txns'])
            elif parsed.get('as_of'):
                result['min_date'] = parsed['as_of']
                result['max_date'] = parsed['as_of']

        self.write({
            'state': 'done',
            'result_file': (base64.b64encode(result['csv_bytes'])
                            if result['csv_bytes'] else False),
            'result_filename': result['suggested_filename'] or '',
            'result_row_count': result['row_count'],
            'result_min_date': result['min_date'],
            'result_max_date': result['max_date'],
            'import_jes_created': stats['created'],
            'import_jes_posted': stats['posted'],
            'import_jes_draft': stats['draft'],
            'import_jes_skipped': stats['skipped'],
            'import_balances_updated': stats['balances'],
            'opening_msg': stats.get('opening_msg') or False,
            'report_html': self._build_report_html(result, import_stats=stats),
        })
        # Reopen the wizard so the form flips from Draft to Done and the
        # Download CSV button shows up. Without this return the dialog
        # just sits on the Draft screen even though the record is Done.
        return {
            'type': 'ir.actions.act_window',
            'res_model': self._name,
            'res_id': self.id,
            'view_mode': 'form',
            'target': 'new',
        }

    # ------------------------------------------------------------------
    # Source branch: Pull live from QBO Reports API
    # ------------------------------------------------------------------
    def _transform_from_qbo_live(self):
        if not self.connection_id:
            raise UserError(_(
                "Pick a QuickBooks connection — or go to QuickBooks "
                "Online → Connections and Mapping and connect one first."))
        if (self.connection_id.environment or '').lower() == 'sandbox':
            raise UserError(_(
                "SANDBOX MODE — this connection is pointing at Intuit's "
                "sandbox test data, not your real books. Switch the "
                "connection's Environment to Production and reconnect "
                "before pulling an FRS submission."))
        if self.report_type == 'balance_sheet':
            return self._pull_balance_sheet()
        return self._pull_actuals()

    def _pull_actuals(self):
        txns, skipped = self._parse_qbo_live_actuals()
        return self._build_actuals_csv(txns, skipped)

    def _parse_qbo_live_actuals(self):
        from ..models.qbo import reports as _qbo_reports
        if not self.period_start or not self.period_end:
            raise UserError(_('Pick a period before pulling.'))
        if self.period_start > self.period_end:
            raise UserError(_('Period Start cannot be after Period End.'))
        json_data = self.connection_id._report('TransactionList', {
            'start_date': self.period_start.strftime('%Y-%m-%d'),
            'end_date':   self.period_end.strftime('%Y-%m-%d'),
            'columns':    'account_num,txn_date,debt_amt,credit_amt',
            'sort_by':    'account_num',
        })
        try:
            txns, skipped = _qbo_reports.parse_transaction_list(json_data)
        except _qbo_reports.ReportParseError as exc:
            raise UserError(str(exc))
        if not txns:
            raise UserError(_(
                "QuickBooks returned no transactions for %(start)s → "
                "%(end)s. Verify the period and that posted transactions "
                "exist in QBO for that range."
            ) % {'start': self.period_start, 'end': self.period_end})
        return txns, skipped

    def _pull_balance_sheet(self):
        as_of, accounts, skipped = self._parse_qbo_live_balance_sheet()
        return self._build_balance_sheet_csv(accounts, skipped, as_of)

    def _parse_qbo_live_balance_sheet(self):
        from ..models.qbo import reports as _qbo_reports
        as_of = self.balance_sheet_as_of or fields.Date.context_today(self)
        json_data = self.connection_id._report('BalanceSheet', {
            'date_macro':        'Custom',
            'end_date':          as_of.strftime('%Y-%m-%d'),
            'accounting_method': 'Accrual',
            'summarize_column_by': 'Total',
        })
        try:
            detected_as_of, accounts, skipped = _qbo_reports.parse_balance_sheet(json_data)
        except _qbo_reports.ReportParseError as exc:
            raise UserError(str(exc))
        if not accounts:
            raise UserError(_(
                "QuickBooks returned no balance-sheet accounts as of %s. "
                "Make sure 'Show account numbers' is enabled in QBO's "
                "Account and Settings → Advanced.") % as_of)
        return (detected_as_of or as_of), accounts, skipped

    # ==================================================================
    # Shared parse interface — produces the dict that both CSV build
    # and Odoo-import paths consume.
    # ==================================================================
    def _parse_from_qbo_live(self):
        """Pull and parse from QBO live; return normalized dict."""
        if not self.connection_id:
            raise UserError(_('Pick a QuickBooks connection first.'))
        if (self.connection_id.environment or '').lower() == 'sandbox':
            raise UserError(_('Switch the connection to Production first.'))
        if self.report_type == 'balance_sheet':
            as_of, accounts, skipped = self._parse_qbo_live_balance_sheet()
            return {'accounts': accounts, 'as_of': as_of,
                    'skipped': skipped, 'txns': []}
        txns, skipped = self._parse_qbo_live_actuals()
        return {'txns': txns, 'skipped': skipped,
                'accounts': [], 'as_of': None}

    def _parse_from_upload(self):
        """Parse the uploaded Excel/CSV; return normalized dict."""
        if not self.source_file:
            raise UserError(_('Upload a QBO export file.'))
        raw = base64.b64decode(self.source_file)
        fn = self.source_filename or 'qbo_export.xlsx'
        try:
            if self.report_type == 'balance_sheet':
                # Use the pure function + capture what it parsed
                is_xlsx = fn.lower().endswith(('.xlsx', '.xlsm', '.xls'))
                rows = (_read_xlsx(raw) if is_xlsx
                        else _read_csv(raw, self.encoding))
                detected = _detect_balance_sheet_date(rows)
                as_of = self.balance_sheet_as_of or detected or fields.Date.context_today(self)
                accounts, skipped = _extract_balance_sheet_rows(
                    rows, name_lookup=self._build_account_name_lookup())
                if not accounts:
                    raise UserError(_(
                        "No balance-sheet accounts found. If your export "
                        "shows account names only, make sure the CoA import "
                        "(Step 1) has been run and that the Elks account "
                        "names match QBO exactly, or turn on \"Enable "
                        "account numbers\" in QBO Advanced settings and "
                        "re-export."))
                return {'accounts': accounts, 'as_of': as_of,
                        'skipped': skipped, 'txns': []}
            # Actuals
            is_xlsx = fn.lower().endswith(('.xlsx', '.xlsm', '.xls'))
            rows = (_read_xlsx(raw) if is_xlsx
                    else _read_csv(raw, self.encoding))
            txns, skipped = _extract_transactions(
                rows, name_lookup=self._build_account_name_lookup())
            # QBO's Transaction Detail "Amount" is in each account's
            # NATURAL sign (income, liabilities, equity show increases as
            # positive). FRS and the Odoo ledger need debit − credit, so
            # flip credit-normal accounts. Keep the raw figure for the
            # dedupe hash so re-imports still match earlier entries.
            credit_codes = self._credit_normal_codes()
            for t in txns:
                t['qbo_amount'] = t['amount']
                if t['account'] in credit_codes:
                    t['amount'] = -t['amount']
            if not txns:
                raise UserError(_(
                    "No transactions found. If your export shows account "
                    "names but no numbers, map them under QBO Account "
                    "Mapping, or turn on \"Enable account numbers\" in "
                    "QBO Advanced settings and re-export."))
            return {'txns': txns, 'skipped': skipped,
                    'accounts': [], 'as_of': None}
        except ValueError as exc:
            raise UserError(str(exc))

    _CREDIT_NORMAL_TYPES = ('payable', 'liability', 'long_term_liability',
                            'equity', 'income')

    def _credit_normal_codes(self):
        """Full codes ('21200C', '30010') of credit-normal Elks accounts."""
        accts = self.env['elks.account'].sudo().with_context(
            active_test=False).search(
            [('account_type', 'in', self._CREDIT_NORMAL_TYPES)])
        return {f"{a.code}{(a.subaccount or '').upper()}" for a in accts}

    def _build_account_name_lookup(self):
        """Return {lowercased_name: elks_account_code} so the parser
        can resolve QBO's default (name-only) section headers to Elks
        CoA codes without requiring the treasurer to turn on account
        numbers in QBO.

        Sources, in order of priority:
          1. elks.qbo.account.map with name + mapped account_id
          2. elks.account by its own name (and any known aliases)
        """
        lookup = {}
        Account = self.env['elks.account'].sudo()
        for a in Account.search([('is_header', '=', False)]):
            code = f"{a.code}{(a.subaccount or '').upper()}"
            if a.name:
                lookup[a.name.lower().strip()] = code
            # Also match "code name" and "code - name" patterns
            lookup[f"{a.code} {a.name or ''}".lower().strip()] = code
        # QBO maps override (treasurer-curated names)
        Map = self.env['elks.qbo.account.map'].sudo()
        for m in Map.search([('account_id', '!=', False)]):
            a = m.account_id
            code = f"{a.code}{(a.subaccount or '').upper()}"
            if m.name:
                lookup[m.name.lower().strip()] = code
        return lookup

    def _build_actuals_csv(self, txns, skipped):
        """Serialize already-parsed txn rows via the common path."""
        # Translate local codes to Grand Lodge standard numbers where the
        # Chart of Accounts has an Elks Standard GL Code set. Done before
        # aggregation so remapped accounts roll up together.
        Acct = self.env['elks.account'].sudo().with_context(active_test=False)
        std = {}
        for a in Acct.search([('elks_standard_code', '!=', False)]):
            std[f"{a.code}{(a.subaccount or '').upper()}"] = a._frs_code()
        excluded = {f"{a.code}{(a.subaccount or '').upper()}"
                    for a in Acct.search([('frs_exclude', '=', True)])}
        txns = [dict(t, account=std.get(t['account'], t['account']))
                for t in txns if t['account'] not in excluded]
        if not txns:
            raise UserError(_("Nothing left to export after excluding "
                              "'Leave out of FRS' accounts."))
        if self.aggregation == 'monthly':
            txns = _aggregate_monthly(txns)
        elif self.aggregation == 'annual':
            txns = _aggregate_annual(txns)
        txns.sort(key=lambda t: (t['account'], t['date']))
        min_d = min(t['date'] for t in txns)
        max_d = max(t['date'] for t in txns)
        output = io.StringIO()
        writer = csv.writer(output, lineterminator='\n')
        writer.writerow(['LodgeNumber', 'LodgeGLAccount', 'Date', 'Amount'])
        for t in txns:
            amt = t['amount'].quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            if amt == 0:
                continue
            writer.writerow([self.lodge_number.strip().zfill(4), t['account'],
                             t['date'].strftime('%m/%d/%Y'), f"{amt:.2f}"])
        csv_bytes = output.getvalue().encode('utf-8')
        return {
            'csv_bytes': csv_bytes,
            'suggested_filename': '',  # replaced by _frs_canonical_filename
            'row_count': csv_bytes.count(b'\n') - 1,
            'min_date': min_d, 'max_date': max_d,
            'skipped': skipped,
        }

    def _build_balance_sheet_csv(self, accounts, skipped, as_of):
        from decimal import Decimal, ROUND_HALF_UP
        # Resolve the parser's pseudo-accounts to real GL codes, then
        # convert QBO's natural-sign balances to debit − credit.
        Map = self.env['elks.qbo.account.map'].sudo()
        maps = Map.search([])
        by_qbo = {m.qbo_id: m for m in maps}
        by_name = {(m.name or '').strip().lower(): m for m in maps}
        credit_codes = self._credit_normal_codes()

        def _code(m):
            a = m.account_id if m else False
            return f"{a.code}{(a.subaccount or '').upper()}" if a else None

        totals = {}
        for a in accounts:
            key = a['account']
            if key in ('NETINCOME', 'RETAINED'):
                code = '29900'
            elif key.startswith('FEED-'):
                code = _code(by_qbo.get(f"EXCEL-{key[5:]}"))
            elif key.startswith('NAMED-'):
                code = _code(by_name.get(key[6:].strip().lower()))
            else:
                code = key
            if not code:
                skipped.append({'row': '-', 'reason':
                                f"{a.get('label') or key}: not mapped to a GL "
                                f"account — left out of the CSV"})
                continue
            amt = a['amount'] if code not in credit_codes and code != '29900' \
                else -a['amount']
            totals[code] = totals.get(code, Decimal('0')) + amt
        output = io.StringIO()
        writer = csv.writer(output, lineterminator='\n')
        writer.writerow(['LodgeNumber', 'LodgeGLAccount', 'Date', 'Amount'])
        for code in sorted(totals):
            amt = totals[code].quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            if amt == 0:
                continue
            writer.writerow([self.lodge_number.strip().zfill(4), code,
                             as_of.strftime('%m/%d/%Y'), f"{amt:.2f}"])
        csv_bytes = output.getvalue().encode('utf-8')
        return {
            'csv_bytes': csv_bytes,
            'suggested_filename': '',
            'row_count': csv_bytes.count(b'\n') - 1,
            'min_date': as_of, 'max_date': as_of,
            'skipped': skipped,
        }

    # ==================================================================
    # Import path — writes to Odoo so the ledger reflects QBO data.
    # ==================================================================
    def _import_actuals_to_odoo(self, txns):
        """Group parsed transaction rows into elks.journal.entry records.

        Dedup strategy: content hash of (date, account, amount) packed
        into the entry_number field as 'QBO-EXCEL-<12-char-hash>'.
        Re-importing the same data skips existing hashes.

        Balancing strategy: each parsed row generates a two-leg entry —
        the hit on the QBO account plus an offsetting leg against the
        lodge's QBO Import Clearing account (configured in Lodge
        Settings, defaults to 29999). Entries balance and post
        automatically. Reconcile the clearing account to zero when the
        full import run is complete.

        If the clearing account is missing from the CoA, the entry is
        still created as a single-leg DRAFT (never posted) so nothing
        disappears, and the stats include a 'needs_clearing' count the
        treasurer can act on.
        """
        from decimal import Decimal, ROUND_HALF_UP
        import hashlib
        Entry = self.env['elks.journal.entry']
        Account = self.env['elks.account']
        # Resolve clearing account from lodge settings
        settings = self.env['elks.lodge.settings'].sudo().search(
            [], limit=1, order='id desc')
        clearing_code = (settings.qbo_import_clearing_gl_code
                         if settings else '29999')
        clearing_acct = Account.sudo().search(
            [('code', '=', clearing_code),
             ('subaccount', 'in', (False, ''))], limit=1)
        # Preload existing account codes keyed by (code, subaccount)
        existing_accts = {
            (a.code, (a.subaccount or '')): a
            for a in Account.sudo().search([])
        }
        # Preload existing entry_numbers for dedup
        existing_numbers = set()
        for e in Entry.sudo().search_read(
                [('entry_number', 'like', 'QBO-EXCEL-%')], ['entry_number']):
            existing_numbers.add(e['entry_number'])

        created = posted = draft = skipped = needs_clearing = 0
        for t in txns:
            amt = Decimal(str(t['amount'])).quantize(
                Decimal('0.01'), rounding=ROUND_HALF_UP)
            if amt == 0:
                continue
            # Split account into base + subaccount
            acct_raw = t['account']
            base, sub = acct_raw, ''
            if len(acct_raw) > 5 and acct_raw[:5].isdigit():
                base, sub = acct_raw[:5], acct_raw[5:7].upper()
            acct = existing_accts.get((base, sub)) or existing_accts.get((base, ''))
            if not acct:
                # Account not in Odoo — skip for now (treasurer should
                # run the CoA import first).
                skipped += 1
                continue
            # Content hash for dedup — include Num and Description so
            # two legitimately-different transactions on the same day
            # hitting the same account for the same amount don't collide.
            num = (t.get('num') or '').strip()
            desc = (t.get('description') or '').strip()
            name = (t.get('name') or '').strip()
            # Hash on the RAW QBO amount (pre sign-flip) so entries
            # imported before the credit-normal fix still dedupe.
            raw_amt = Decimal(str(t.get('qbo_amount', t['amount']))).quantize(
                Decimal('0.01'), rounding=ROUND_HALF_UP)
            key = (f"{t['date'].isoformat()}|{acct_raw}|{raw_amt}|"
                   f"{num}|{desc[:80]}|{name[:60]}")
            h = hashlib.sha256(key.encode()).hexdigest()[:12]
            entry_number = f"QBO-EXCEL-{h}"
            if entry_number in existing_numbers:
                skipped += 1
                continue
            # Primary leg — debit if positive, credit if negative
            debit = float(amt) if amt > 0 else 0.0
            credit = float(-amt) if amt < 0 else 0.0
            lines = [(0, 0, {
                'account_id': acct.id,
                'debit': debit,
                'credit': credit,
                'memo': f"QBO {acct_raw}",
            })]
            # Offsetting leg against clearing account (reverse signs)
            if clearing_acct:
                lines.append((0, 0, {
                    'account_id': clearing_acct.id,
                    'debit': credit,
                    'credit': debit,
                    'memo': f"QBO Import Clearing (offset {acct_raw})",
                }))
            else:
                needs_clearing += 1
            # Rich memo with the QBO identifiers we captured
            memo_bits = [f"QBO Transaction Detail ({t['date']})"]
            if t.get('txn_type'):
                memo_bits.append(t['txn_type'])
            if t.get('num'):
                memo_bits.append(f"#{t['num']}")
            if t.get('name'):
                memo_bits.append(f"— {t['name']}")
            if t.get('description'):
                memo_bits.append(f"— {t['description']}")
            entry_memo = ' '.join(memo_bits)
            # Give the primary line a traceable memo too
            lines[0][2]['memo'] = (
                f"QBO {acct_raw}"
                + (f" | #{t['num']}" if t.get('num') else '')
                + (f" | {t['description'][:60]}" if t.get('description') else '')
            )
            try:
                entry = Entry.sudo().create({
                    'entry_number': entry_number,
                    'date': t['date'],
                    'memo': entry_memo,
                    'line_ids': lines,
                })
                existing_numbers.add(entry_number)
                created += 1
                # Auto-post when balanced (clearing acct present)
                if clearing_acct and entry.is_balanced:
                    try:
                        entry.action_post()
                        posted += 1
                    except Exception as exc:  # noqa: BLE001
                        _logger.warning(
                            'Auto-post failed for %s: %s', entry_number, exc)
                        draft += 1
                else:
                    draft += 1
            except Exception as exc:  # noqa: BLE001
                _logger.warning('JE create failed for %s: %s', entry_number, exc)
                skipped += 1
        _logger.info(
            'QBO Excel import: %s JEs created (%s posted, %s draft), '
            '%s skipped, %s need clearing acct.',
            created, posted, draft, skipped, needs_clearing)
        return {'created': created, 'posted': posted,
                'draft': draft, 'skipped': skipped, 'balances': 0,
                'needs_clearing': needs_clearing,
                'clearing_code': clearing_code}

    def _import_balance_sheet_to_odoo(self, accounts, as_of):
        """Cache per-account closing balances on elks.qbo.account.map.

        Feeds the dashboard's 'Bank Accounts' tile without needing an
        active OAuth connection. Matches QBO account rows to maps
        by the elks.account code they resolve to.

        If no map row exists for a given code, we create one (parent
        connection = first active or any connection) so the balance has
        somewhere to live.
        """
        if not accounts:
            return {'created': 0, 'posted': 0, 'draft': 0,
                    'skipped': 0, 'balances': 0}
        Conn = self.env['elks.qbo.connection']
        Map = self.env['elks.qbo.account.map']
        Account = self.env['elks.account']
        # Prefer a connection for the current company; fall back to
        # any existing one; only create a placeholder when NONE exists
        # anywhere (UNIQUE(company_id) would otherwise reject a dup).
        conn = Conn.sudo().with_context(active_test=False).search(
            [('company_id', '=', self.env.company.id)], limit=1)
        if not conn:
            conn = Conn.sudo().with_context(active_test=False).search(
                [], limit=1)
        if not conn:
            try:
                conn = Conn.sudo().create({
                    'name': 'Excel Import (no API)',
                    'environment': 'production',
                    'company_id': self.env.company.id,
                })
            except Exception as exc:  # noqa: BLE001
                # UNIQUE(company_id) tripped — a connection exists we
                # couldn't see (odd record-rule state). Re-search as
                # superuser with no filters and reuse whatever is there.
                _logger.warning(
                    'QBO connection create fell back after error: %s', exc)
                conn = Conn.sudo().with_context(
                    active_test=False).search([], limit=1)
                if not conn:
                    raise
        existing_accts = {
            (a.code, (a.subaccount or '')): a
            for a in Account.sudo().search([])
        }
        existing_maps = {m.qbo_id: m for m in conn.mapping_ids}
        maps_by_name = {(m.name or '').strip().lower(): m
                        for m in conn.mapping_ids}
        updated = 0
        now = fields.Datetime.now()
        # (elks.account record or False, signed amount, label) for the
        # optional opening-balance journal entry.
        resolved = []
        for a in accounts:
            acct_raw = a['account']
            if acct_raw.startswith('NAMED-'):
                # Name-only QBO account the treasurer mapped by hand.
                # Update that mapping row's balance; never touch the
                # numbered account's own row.
                m = maps_by_name.get(acct_raw[6:].strip().lower())
                if m:
                    m.sudo().write({
                        'last_known_balance': float(a['amount']),
                        'balance_as_of': now,
                    })
                    updated += 1
                    resolved.append((m.account_id, a['amount'], a['label']))
                continue
            if acct_raw in ('NETINCOME', 'RETAINED'):
                acct_rec = False
                base = ''
            elif acct_raw.startswith('FEED-'):
                # Unnumbered bank-feed account: reuse the legacy
                # EXCEL-<last4> row if present so prior mapping sticks.
                acct_raw = acct_raw[5:]
                acct_rec = False
                base = ''
            else:
                base, sub = acct_raw, ''
                if len(acct_raw) > 5 and acct_raw[:5].isdigit():
                    base, sub = acct_raw[:5], acct_raw[5:7].upper()
                acct_rec = (existing_accts.get((base, sub))
                            or existing_accts.get((base, '')))
            qbo_id = f'EXCEL-{acct_raw}'
            m = existing_maps.get(qbo_id)
            if not m:
                # Synthesize a mapping row so the balance has a home
                m = Map.sudo().create({
                    'connection_id': conn.id,
                    'qbo_id': qbo_id,
                    'name': (acct_rec.display_name if acct_rec
                             else (a.get('label') or acct_raw)),
                    'source_type': 'Bank' if base.startswith('10') else '',
                    'account_id': acct_rec.id if acct_rec else False,
                })
                existing_maps[qbo_id] = m
            vals = {
                'last_known_balance': float(a['amount']),
                'balance_as_of': now,
            }
            # Backfill the CoA link on rows created before the CoA
            # import ran (they were left with account_id=False).
            if acct_rec and not m.account_id:
                vals['account_id'] = acct_rec.id
                vals['name'] = acct_rec.display_name
            elif a['account'].startswith('FEED-') and a.get('label'):
                # Feed rows: always carry the exact QBO label so the
                # Transaction Detail importer can resolve that section
                # header by name once the row is mapped.
                vals['name'] = a['label']
                vals['source_type'] = 'Bank'
            elif acct_raw in ('NETINCOME', 'RETAINED'):
                vals['name'] = a['label']
                vals['source_type'] = 'Equity'
            elif not m.account_id and a.get('label') and m.name == acct_raw:
                # Upgrade bare-code names ("10201") to the full QBO label
                # so auto-map can create a properly named CoA account.
                vals['name'] = a['label']
            if not self.post_opening_balance:
                m.sudo().write(vals)
                updated += 1
            resolved.append((acct_rec or m.account_id, a['amount'],
                             a.get('label') or acct_raw))
        stats = {'created': 0, 'posted': 0, 'draft': 0,
                 'skipped': 0, 'balances': updated}
        if self.post_opening_balance:
            stats.update(self._post_opening_balance_je(resolved, as_of))
        return stats

    def _post_opening_balance_je(self, resolved, as_of):
        """Post one journal entry that seeds every balance-sheet account
        with its QBO balance as of `as_of`.

        Upload a Balance Sheet dated the day BEFORE the first
        Transaction Detail date (e.g. 12/31/2025 for a Jan–Nov 2026
        export). Imported transactions then roll forward from these
        opening balances, so Odoo balances match QBO.

        Sign convention: QBO shows every section as a positive normal
        balance — assets (10/11/15xxx) are debits, liabilities and
        equity (2xxxx) are credits. Net Income / Retained Earnings roll
        into 29900 Equity - Unrestricted Funds. Anything unmapped, plus
        any rounding, lands on the 29999 clearing account so the entry
        always balances.
        """
        from decimal import Decimal
        Entry = self.env['elks.journal.entry'].sudo()
        Account = self.env['elks.account'].sudo()
        entry_number = f"OPENING-{as_of.isoformat()}"
        if Entry.search_count([('entry_number', '=', entry_number)]):
            return {'opening_msg': _(
                "Opening entry %s already exists — nothing posted. "
                "Cancel and delete it first to re-post.") % entry_number}
        equity = Account.search([('code', '=', '29900'),
                                 ('subaccount', 'in', (False, ''))], limit=1)
        settings = self.env['elks.lodge.settings'].sudo().search(
            [], limit=1, order='id desc')
        clearing = Account.search([
            ('code', '=', settings.qbo_import_clearing_gl_code
             if settings else '29999'),
            ('subaccount', 'in', (False, ''))], limit=1)
        if not clearing:
            raise UserError(_("Clearing account 29999 is missing from the "
                              "Chart of Accounts."))
        totals = {}
        unmapped = []
        for acct, amount, label in resolved:
            amt = Decimal(str(amount))
            if not amt:
                continue
            if not acct and label.strip().lower() in ('net income',
                                                      'retained earnings'):
                acct = equity
            if not acct:
                unmapped.append(f"{label} ({amt:,.2f})")
                continue
            code = acct.code or ''
            debit_normal = code.startswith(('10', '11', '15'))
            signed = amt if debit_normal else -amt   # + = debit
            totals[acct.id] = totals.get(acct.id, Decimal('0')) + signed
        lines = []
        net = Decimal('0')
        for acct_id, signed in totals.items():
            if not signed:
                continue
            net += signed
            lines.append((0, 0, {
                'account_id': acct_id,
                'debit': float(signed) if signed > 0 else 0.0,
                'credit': float(-signed) if signed < 0 else 0.0,
                'memo': 'Opening balance from QBO Balance Sheet',
            }))
        if net:
            lines.append((0, 0, {
                'account_id': clearing.id,
                'debit': float(-net) if net < 0 else 0.0,
                'credit': float(net) if net > 0 else 0.0,
                'memo': 'Opening balance difference / unmapped rows',
            }))
        entry = Entry.create({
            'entry_number': entry_number,
            'date': as_of,
            'memo': _("Opening balances from QBO Balance Sheet as of %s") % as_of,
            'line_ids': lines,
        })
        entry.action_post()
        msg = _("Opening entry %(n)s posted with %(l)s lines.") % {
            'n': entry_number, 'l': len(lines)}
        if net:
            msg += _(" %(amt)s went to the clearing account "
                     "(unmapped: %(u)s).") % {
                'amt': f"{abs(net):,.2f}",
                'u': ', '.join(unmapped) or 'rounding only'}
        return {'opening_msg': msg}

    # ------------------------------------------------------------------
    # Source branch: Upload (preserves original behavior)
    # ------------------------------------------------------------------
    def _transform_from_upload(self):
        if not self.source_file:
            raise UserError(_('Upload a QBO export file.'))
        raw = base64.b64decode(self.source_file)
        fn = self.source_filename or 'qbo_export.xlsx'
        try:
            if self.report_type == 'balance_sheet':
                return transform_qbo_to_frs_balance_sheet(
                    raw_bytes=raw, filename=fn,
                    lodge_number=self.lodge_number,
                    as_of_date=self.balance_sheet_as_of,
                    encoding=self.encoding)
            return transform_qbo_to_frs_actuals(
                raw_bytes=raw, filename=fn,
                lodge_number=self.lodge_number,
                aggregation=self.aggregation,
                encoding=self.encoding)
        except ValueError as exc:
            raise UserError(str(exc))

    # ------------------------------------------------------------------
    # Canonical FRS filename convention (matches PDF section titles)
    # ------------------------------------------------------------------
    def _frs_canonical_filename(self, result):
        """Match the FRS PDF section titles exactly.

        Per the 2019 FRS Introduction + the 2020 QBO Guide PDFs:
          * TransactionList submissions  → "Actual Monthly Activity File"
          * BalanceSheet one-time upload → "Actual Beginning Balance File"
          * Annual budget                → "Annual Budget File"
          * CoA translation              → "GL Account Mapping File"

        Filename shape:
            Lodge <num> - <PDF title> - <period or date>.csv
        """
        lodge = self.lodge_number
        if self.report_type == 'balance_sheet':
            tag = result['min_date'].strftime('%Y-%m-%d')
            return f"Lodge {lodge} - Actual Beginning Balance - {tag}.csv"
        # Actuals
        return (f"Lodge {lodge} - Actual Monthly Activity - "
                f"{self._period_tag(result)}.csv")

    def _period_tag(self, result):
        """Build the period portion of the FRS filename.

        Prefer the user's declared preset period over the pulled data's
        min/max dates — keeps the filename honest when the data range
        didn't quite line up with what the user asked for (e.g. picking
        Prior Fiscal Year but QBO only has mid-year data).
        """
        # Use declared preset period if available (QBO-live path),
        # otherwise fall back to the data's range (upload path, where
        # there's no preset).
        if self.source == 'qbo_live' and self.period_start and self.period_end:
            start, end = self.period_start, self.period_end
        else:
            start, end = result['min_date'], result['max_date']
        preset = self.period_preset
        fy_start, fy_end = self._fy_bounds(start)

        if preset in ('current_fy', 'prior_fy'):
            return f"FYE {fy_end.year}"
        if preset in ('fytd', 'fytd_today'):
            return f"YTD through {end.strftime('%b %Y')}"
        if preset == 'this_month':
            return f"{start.strftime('%b %Y')} (partial)"
        if preset == 'last_month' or (
                start.year == end.year and start.month == end.month):
            return start.strftime('%b %Y')
        # Custom / multi-month
        return f"{start.strftime('%b %Y')} to {end.strftime('%b %Y')}"
        return {
            'type': 'ir.actions.act_window',
            'res_model': self._name,
            'res_id': self.id,
            'view_mode': 'form',
            'target': 'new',
        }

    def action_download(self):
        """Serve the generated CSV via the binary download URL."""
        self.ensure_one()
        if not self.result_file:
            raise UserError(_("Nothing to download — run Transform first."))
        return {
            'type': 'ir.actions.act_url',
            'url': (
                f"/web/content/{self._name}/{self.id}/result_file"
                f"?download=true&filename={self.result_filename}"
            ),
            'target': 'self',
        }

    def _build_report_html(self, result, import_stats=None):
        skipped = result.get('skipped') or []
        html = []
        if import_stats and import_stats.get('opening_msg'):
            html.append(
                "<div class='alert alert-info' role='status' "
                "style='padding:.6em 1em;'><strong>Opening balances:</strong> "
                + import_stats['opening_msg'].replace('<', '&lt;')
                + "</div>")
        if import_stats and (import_stats.get('created') or
                             import_stats.get('balances')):
            created = import_stats.get('created', 0)
            posted = import_stats.get('posted', 0)
            draft = import_stats.get('draft', 0)
            dup = import_stats.get('skipped', 0)
            bal = import_stats.get('balances', 0)
            html.append(
                "<div class='alert alert-success' style='padding:.6em 1em;'>"
                "<strong>Imported into Odoo:</strong> "
            )
            parts = []
            if created:
                parts.append(f"{created} journal entries created "
                             f"(<span style='color:#060;'>{posted} posted</span>, "
                             f"{draft} draft for review)")
            if bal:
                parts.append(f"{bal} account balance(s) cached for the dashboard")
            if dup:
                parts.append(f"<em>{dup} duplicates skipped</em>")
            html.append(" · ".join(parts))
            html.append("</div>")
            needs = import_stats.get('needs_clearing', 0)
            if needs:
                code = import_stats.get('clearing_code', '29999')
                html.append(
                    "<div class='alert alert-warning' style='padding:.6em 1em;'>"
                    f"<strong>{needs} entries left as unbalanced drafts.</strong> "
                    f"Clearing account <code>{code}</code> wasn't found in the "
                    "Elks Chart of Accounts — create it (or change the code in "
                    "Lodge Settings), then re-run the import to balance and "
                    "auto-post."
                    "</div>"
                )
        if result.get('csv_bytes'):
            html.append(
                "<div style='margin-bottom:.5em;'>"
                f"<strong>CSV rows:</strong> {result['row_count']}<br/>"
                f"<strong>Date range:</strong> "
                f"{result.get('min_date')} → {result.get('max_date')}<br/>"
                f"<strong>Suggested filename:</strong> "
                f"<code>{result['suggested_filename']}</code>"
                "</div>"
            )
        if skipped:
            html.append(f"<details><summary>Skipped rows ({len(skipped)})</summary>")
            html.append("<table class='table table-sm' style='font-size:.85em;'>")
            html.append("<thead><tr><th>Source row</th><th>Reason</th></tr></thead><tbody>")
            for s in skipped[:200]:
                reason = (s['reason'] or '').replace('<', '&lt;').replace('>', '&gt;')
                html.append(f"<tr><td>{s['row']}</td><td>{reason}</td></tr>")
            if len(skipped) > 200:
                html.append(
                    f"<tr><td colspan='2'><em>... {len(skipped) - 200} more</em></td></tr>"
                )
            html.append("</tbody></table></details>")
        else:
            html.append("<div class='text-success'>No rows skipped — clean parse.</div>")
        return "\n".join(html)
