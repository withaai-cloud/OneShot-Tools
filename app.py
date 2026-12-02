#!/usr/bin/env python3
"""
OneShot Tools - Bank Statement Converter
Supports: FNB, ABSA, Standard Bank, Capitec
"""

import os, re, io, json, base64, zipfile, csv, tempfile, logging
from datetime import datetime

import anthropic
from flask import Flask, request, jsonify, render_template
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = Flask(__name__,
    template_folder=os.path.join(os.path.dirname(os.path.abspath(__file__)), 'templates'))
app.config['MAX_CONTENT_LENGTH'] = 50 * 1024 * 1024  # 50MB

# ─────────────────────────────────────────────
# Bank detection
# ─────────────────────────────────────────────

def is_capitec_zip(file_bytes):
    return file_bytes[:2] == b'PK'

def detect_bank(text):
    t = text.lower()
    if 'capitec' in t:
        return 'CAPITEC'
    if 'standard bank' in t or 'www.standardbank.co.za' in t:
        return 'STANDARD'
    if 'fnb' in t or 'first national bank' in t or 'fnb.co.za' in t:
        return 'FNB'
    if 'absa' in t or 'tjekrekeningstaat' in t:
        return 'ABSA'
    return 'UNKNOWN'


_LETTERHEAD_MARKERS = [
    ('NEDBANK',  re.compile(r'nedbank', re.I)),
    ('CAPITEC',  re.compile(r'capitec', re.I)),
    ('STANDARD', re.compile(r'standard\s*bank|standardbank\.co\.za', re.I)),
    ('FNB',      re.compile(r'\bfnb\b|first national bank', re.I)),
    ('ABSA',     re.compile(r'\babsa\b|tjekrekeningstaat', re.I)),
]

def detect_bank_by_letterhead(first_page_text):
    """Pick the bank whose name appears EARLIEST on page 1. The letterhead
    comes before any transactions, so a merchant/payee name further down
    (e.g. 'CAPITEC ... CASH SWOP' inside a Nedbank or ABSA statement) can no
    longer override the real issuer. Returns 'UNKNOWN' when nothing matches,
    in which case the caller falls back to the older detect_bank()."""
    best, best_pos = 'UNKNOWN', None
    for name, pat in _LETTERHEAD_MARKERS:
        m = pat.search(first_page_text or '')
        if m and (best_pos is None or m.start() < best_pos):
            best, best_pos = name, m.start()
    return best

# ─────────────────────────────────────────────
# Capitec parser (ZIP of JPEGs)
# ─────────────────────────────────────────────

def extract_capitec_transactions(file_bytes, invert_amounts=False):
    transactions = []
    if not zipfile.is_zipfile(io.BytesIO(file_bytes)):
        logger.error("Capitec file is not a valid ZIP")
        return transactions

    with zipfile.ZipFile(io.BytesIO(file_bytes)) as zf:
        page_files = sorted(
            [n for n in zf.namelist() if n.lower().endswith(('.jpg', '.jpeg', '.png'))],
            key=lambda x: int(re.sub(r'\D', '', x) or '0')
        )
        logger.info(f"Capitec: {len(page_files)} page images")
        page_images = [(name, zf.read(name)) for name in page_files]

    api_key = os.environ.get('ANTHROPIC_API_KEY', '')
    if api_key:
        # Vision API is available — use it (no OCR fallback, OCR is too unreliable for this format)
        return _capitec_via_vision(page_images, invert_amounts)
    else:
        logger.warning("ANTHROPIC_API_KEY not set — Capitec requires Vision API to convert")
        raise RuntimeError(
            "Capitec statements require the Vision API. "
            "Please ensure ANTHROPIC_API_KEY is set in your Vercel environment variables."
        )


def _capitec_via_vision(page_images, invert_amounts):
    """Extract Capitec transactions using Claude Vision API.
    Sends all pages in a single API call to avoid Vercel timeout.
    Pages are batched into groups of 10 to stay within token limits.
    """
    client = anthropic.Anthropic()
    transactions = []
    BATCH_SIZE = 8  # pages per API call

    prompt_prefix = (
        "These are pages from a Capitec Bank business account statement.\n\n"
        "Table columns on each page: Post Date | Trans. Date | Description | Reference | Fees | Amount | Balance\n\n"
        "Extract EVERY transaction row from ALL pages shown. Output one JSON object per line:\n"
        '{"date": "DD/MM/YYYY", "description": "Description - Reference", "amount": "NUMBER"}\n\n'
        "Rules:\n"
        "- date: Post Date, convert 2-digit year to 4-digit (02/08/25 -> 02/08/2025)\n"
        "- description: Description + Reference. If Reference starts with 000000000, use only merchant name after the numbers.\n"
        "- amount: Amount column ONLY (NOT Balance). Positive = credit, negative = debit. "
        "Remove spaces ('+3 250.00' -> '3250.00'). No + prefix. No currency symbol.\n"
        "- SKIP: Balance brought forward, Interest Rate, headers, footers, blank rows.\n\n"
        "Output ONLY valid JSON lines, no markdown, no explanation."
    )

    # Process in batches
    for batch_start in range(0, len(page_images), BATCH_SIZE):
        batch = page_images[batch_start:batch_start + BATCH_SIZE]
        logger.info(f"Processing batch pages {batch_start+1}-{batch_start+len(batch)} of {len(page_images)}")

        content_blocks = []
        for page_name, page_bytes in batch:
            page_b64 = base64.standard_b64encode(page_bytes).decode()
            content_blocks.append({
                "type": "image",
                "source": {"type": "base64", "media_type": "image/jpeg", "data": page_b64}
            })
        content_blocks.append({"type": "text", "text": prompt_prefix})

        try:
            response = client.messages.create(
                model="claude-sonnet-4-5",
                max_tokens=8192,
                messages=[{"role": "user", "content": content_blocks}]
            )
            raw_text = response.content[0].text.strip()
            logger.info(f"Batch {batch_start}: {len(raw_text)} chars returned")

            batch_count = 0
            for line in raw_text.splitlines():
                line = line.strip()
                if not line.startswith('{'):
                    continue
                try:
                    obj = json.loads(line)
                    date = obj.get('date', '').strip()
                    desc = obj.get('description', '').strip()
                    amt = str(obj.get('amount', '')).strip().replace(' ', '').replace('+', '').rstrip('.,;)')
                    if not date or not amt:
                        continue
                    try:
                        v = float(amt.replace(',', ''))
                        if invert_amounts:
                            v = -v
                        amt = f"{v:,.2f}"
                    except ValueError:
                        pass
                    transactions.append({'Date': date, 'Description': desc, 'Amount': amt})
                    batch_count += 1
                except json.JSONDecodeError:
                    pass
            logger.info(f"Batch {batch_start}: extracted {batch_count} transactions")

        except Exception as e:
            logger.error(f"Vision batch error at page {batch_start}: {e}", exc_info=True)
            raise RuntimeError(f"Capitec Vision API failed: {e}") from e

    logger.info(f"Capitec Vision total: {len(transactions)} transactions")
    return transactions


def _capitec_via_ocr(page_images, invert_amounts):
    try:
        import pytesseract
        from PIL import Image as PilImage
    except ImportError:
        logger.error("pytesseract/Pillow not available")
        return []

    transactions = []
    date_re = re.compile(r'(\d{2}/\d{2}/\d{2})')

    for page_name, page_bytes in page_images:
        img = PilImage.open(io.BytesIO(page_bytes))
        img_w = img.size[0]
        word_data = pytesseract.image_to_data(img, output_type=pytesseract.Output.DICT, config='--psm 6')

        rows = {}
        for i, word in enumerate(word_data['text']):
            wc = word.strip()
            if not wc or word_data['conf'][i] < 30:
                continue
            row_key = round(word_data['top'][i] / 10) * 10
            if row_key not in rows:
                rows[row_key] = []
            rows[row_key].append({'left': word_data['left'][i], 'text': wc})

        s = img_w / 900.0

        def col(words, x0, x1):
            return ' '.join(w['text'] for w in words if x0 * s <= w['left'] < x1 * s)

        for top_key in sorted(rows.keys()):
            rw = sorted(rows[top_key], key=lambda w: w['left'])
            post_date = col(rw, 45, 130)
            desc_text = col(rw, 175, 345)
            ref_text  = col(rw, 345, 660)
            amt_text  = col(rw, 715, 795)

            dm = date_re.search(post_date.replace('(', '').replace(')', ''))
            if not dm:
                continue
            d, m, y = dm.group(1).split('/')
            full_date = f"{d}/{m}/20{y}"

            raw = amt_text.replace(' ', '').replace(',', '')
            if raw and raw[0] == '4' and len(raw) > 3:
                raw = '+' + raw[1:]
            am = re.search(r'([+\-]?\d+\.\d{2})', raw)
            if not am:
                continue
            amt_str = am.group(1).replace('+', '')

            parts = []
            if desc_text and desc_text not in ('Post', 'Trans.', 'Trans,', 'Description', 'Date'):
                parts.append(desc_text)
            if ref_text and not re.match(r'^0{6,}', ref_text) and ref_text not in ('Reference', 'Fees', 'Amount', 'Balance'):
                if not re.match(r'^AUTH\s+ID', ref_text):
                    parts.append(ref_text)
            desc = ' - '.join(parts) if len(parts) > 1 else (parts[0] if parts else desc_text)

            try:
                v = float(amt_str.replace(',', ''))
                if invert_amounts:
                    v = -v
                amt_str = f"{v:,.2f}"
            except ValueError:
                pass

            transactions.append({'Date': full_date, 'Description': desc, 'Amount': amt_str})

    logger.info(f"Capitec OCR: {len(transactions)} transactions")
    return transactions


def extract_capitec_pdf_vision(pdf_path, invert_amounts=False):
    """Handle Capitec statements that are image-based PDFs (not ZIP).
    Renders each page to JPEG and sends to Vision API in batches.
    """
    try:
        import pypdfium2 as pdfium
    except ImportError:
        raise RuntimeError("pypdfium2 not installed — cannot process image-based Capitec PDF")

    page_images = []
    doc = pdfium.PdfDocument(pdf_path)
    for i in range(len(doc)):
        page = doc[i]
        bitmap = page.render(scale=2)
        pil_img = bitmap.to_pil()
        buf = io.BytesIO()
        pil_img.save(buf, format='JPEG', quality=85)
        page_images.append((f"{i+1}.jpeg", buf.getvalue()))

    logger.info(f"Capitec PDF: rendered {len(page_images)} pages")
    return _capitec_via_vision(page_images, invert_amounts)


# ─────────────────────────────────────────────
# Standard Bank parser
# ─────────────────────────────────────────────

def extract_standard_bank_transactions(pdf_path, invert_amounts=False):
    import pdfplumber
    transactions = []
    month_map = {'jan':'01','feb':'02','mar':'03','apr':'04','may':'05','jun':'06',
                 'jul':'07','aug':'08','sep':'09','oct':'10','nov':'11','dec':'12'}

    def parse_date(s):
        m = re.match(r'(\d{1,2})\s+([A-Za-z]{3})\s+(\d{2,4})', s.strip())
        if m:
            day, mon, yr = m.group(1), m.group(2).lower(), m.group(3)
            yyyy = f"20{yr}" if len(yr) == 2 else yr
            return f"{int(day):02d}/{month_map.get(mon,'00')}/{yyyy}"
        return None

    date_pat = re.compile(r'^\d{1,2}\s+[A-Za-z]{3}\s+\d{2,4}$')
    amount_pat = re.compile(r'^-?[\d,]+\.\d{2}$')

    # Newer layout: date, description, amount AND balance all on a single line
    # (e.g. "27 Jan 26 IMVUBU STEEL -5,155.28 558,976.52"), with the
    # transaction type ("IB PAYMENT TO", "FEE: ...", "DEBIT TRANSFER", etc.)
    # on the line immediately below. Deposits have no leading '-'; payments do.
    consolidated_pat = re.compile(
        r'^(\d{1,2}\s+[A-Za-z]{3}\s+\d{2,4})\s+(.+?)\s+(-?[\d,]+\.\d{2})\s+(-?[\d,]+\.\d{2})\s*$'
    )

    with pdfplumber.open(pdf_path) as pdf:
        for page in pdf.pages:
            lines = (page.extract_text() or '').splitlines()
            i = 0
            while i < len(lines):
                line = lines[i].strip()

                m = consolidated_pat.match(line)
                if m:
                    date_str = parse_date(m.group(1))
                    desc = m.group(2).strip()
                    amount = m.group(3)
                    # peek at the next line: if it's a type/category line
                    # (not itself a new dated transaction), fold it in and
                    # consume it; otherwise leave it for the next iteration.
                    if i + 1 < len(lines):
                        nxt = lines[i + 1].strip()
                        if nxt and not date_pat.match(nxt) and not consolidated_pat.match(nxt):
                            if nxt.lower() != desc.lower():
                                desc = f"{desc} - {nxt}"
                            i += 1
                    i += 1
                    if date_str and amount:
                        try:
                            v = float(amount.replace(',', ''))
                            if invert_amounts: v = -v
                            amount = f"{v:,.2f}"
                        except ValueError:
                            pass
                        transactions.append({'Date': date_str, 'Description': desc, 'Amount': amount})
                    continue

                if date_pat.match(line):
                    date_str = parse_date(line)
                    desc_parts, amount = [], None
                    j = i + 1
                    found_amount = False
                    while j < len(lines) and j < i + 10:
                        nxt = lines[j].strip()
                        if amount_pat.match(nxt):
                            amount = nxt; j += 1; found_amount = True; break
                        if nxt and not date_pat.match(nxt):
                            desc_parts.append(nxt)
                        j += 1
                    if found_amount and date_str and amount and desc_parts:
                        i = j
                        desc = desc_parts[0]
                        try:
                            v = float(amount.replace(',', ''))
                            if invert_amounts: v = -v
                            amount = f"{v:,.2f}"
                        except ValueError:
                            pass
                        transactions.append({'Date': date_str, 'Description': desc, 'Amount': amount})
                    else:
                        # No standalone amount found nearby — this bare date
                        # (e.g. a letterhead print-date) isn't a real
                        # transaction row. Advance by one line only, so we
                        # don't skip past real transactions further down.
                        i += 1
                else:
                    i += 1
    logger.info(f"Standard Bank: {len(transactions)} transactions")
    return transactions

# ─────────────────────────────────────────────
# Nedbank parser
# ─────────────────────────────────────────────

# Row layout: [Tranlistno] Date Description Fees(R) Debits(R) Credits(R) Balance(R)
# Nothing marks a row as debit or credit, and the Fees column holds two kinds
# of value: a per-row fee shown for information (e.g. "3.50" next to a card
# purchase, billed separately and NOT deducted on that row) and a fee that IS
# deducted on that row (marked with a trailing '*', e.g. "202.00*"). So the
# real amount and its sign are taken from the running-balance change, and the
# printed numbers are only used to confirm it.
_NED_ROW_RE = re.compile(r'^(?:\d{6}\s+)?(\d{2}/\d{2}/\d{4})\s*(.*)$')
_NED_TAIL_RE = re.compile(
    r'((?:(?<![\w.,])-?\d{1,3}(?:,\d{3})*\.\d{2}\*?\s*)+)$'
)
_NED_NUM_RE = re.compile(r'-?\d{1,3}(?:,\d{3})*\.\d{2}')


def extract_nedbank_transactions(pdf_path, invert_amounts=False):
    import pdfplumber
    transactions = []
    prev_balance = None
    unmatched = 0

    with pdfplumber.open(pdf_path) as pdf:
        for page in pdf.pages:
            for raw_line in (page.extract_text() or '').splitlines():
                m = _NED_ROW_RE.match(raw_line.strip())
                if not m:
                    continue
                date_str, rest = m.group(1), m.group(2).strip()

                tail = _NED_TAIL_RE.search(rest)
                if not tail:
                    continue
                desc = rest[:tail.start()].strip()
                nums = [float(n.replace(',', '')) for n in _NED_NUM_RE.findall(tail.group(1))]
                if not nums:
                    continue
                balance, others = nums[-1], nums[:-1]

                # "Openingbalance 0.00" / "Opening balance" row: just seeds the chain
                if desc.lower().replace(' ', '').startswith('openingbalance'):
                    prev_balance = balance
                    continue

                if prev_balance is None:
                    # no opening balance seen (statement continues from an earlier
                    # page we don't have): take the last printed amount, sign unknown
                    if not others:
                        prev_balance = balance
                        continue
                    amt = others[-1]
                    unmatched += 1
                else:
                    delta = round(balance - prev_balance, 2)
                    if abs(delta) < 0.005:
                        # balance unchanged: informational line (e.g. a VAT note
                        # showing 0.00) — no money moved, so no transaction
                        prev_balance = balance
                        continue
                    if any(abs(abs(o) - abs(delta)) < 0.005 for o in others):
                        amt = delta
                    else:
                        # printed numbers don't explain the balance change; trust
                        # the balance but flag it so it can be looked at
                        amt = delta
                        unmatched += 1
                        logger.warning(f"Nedbank: row '{desc}' on {date_str} amount "
                                       f"{delta} not among printed numbers {others}")
                prev_balance = balance

                v = -amt if invert_amounts else amt
                transactions.append({
                    'Date': date_str,
                    'Description': desc,
                    'Amount': f"{v:,.2f}",
                })

    logger.info(f"Nedbank: {len(transactions)} transactions ({unmatched} unmatched)")
    return transactions

# ─────────────────────────────────────────────
# ABSA parser
# ─────────────────────────────────────────────

ABSA_FIXES = {
    'Ab/': 'Absa', 'B/nk': 'Bank', 'Tjekrekenin/staa/': 'Tjekrekeningstaat',
    '/ekening': 'rekening', 'Kli/nt': 'Klient', 'Verwy/ing': 'Verwysing',
}

def fix_absa_text(text):
    for wrong, right in ABSA_FIXES.items():
        text = text.replace(wrong, right)
    return text

def extract_absa_transactions_text(pdf_path, invert_amounts=False):
    import pdfplumber
    transactions = []
    date_pat = re.compile(r'^\d{2}/\d{2}/\d{4}$')
    amount_pat = re.compile(r'^-?[\d,]+\.\d{2}$')

    # Newer "Digital Instant Business" layout: date, description, an
    # optional per-line Charge (amount + single-letter type, e.g. "5.00 T"),
    # the transaction's Debit/Credit amount, and the running Balance are all
    # on one line (SA formatting: space as thousands separator, period as
    # decimal — distinct from the older comma-grouped Tjekrekeningstaat
    # format below). No explicit +/- sign is shown, so credit vs debit is
    # inferred from the running-balance delta.
    digital_date_re = re.compile(r'^(\d{1,2}/\d{1,2}/\d{4})\s+(.+)$')
    amount_token_re = re.compile(r'-?\d{1,3}(?:\s\d{3})*\.\d{2}')
    charge_letters = {'A', 'C', 'M', 'S', 'T'}
    footer_markers = (
        'ABSA Bank Limited', 'Authorised Financial Services', 'Registration Number',
        'CSP001', 'BATRADI', 'Page ', 'Tax Invoice', 'Your transactions',
        'Date Transaction Description', 'Cheque Account Number:', 'Return address:',
        'eStamp', 'General Enquiries', 'Absa Bank Ltd', 'Our Privacy Notice',
        'YOUR PRICING PLAN', 'CREDIT  INTEREST RATE', 'CREDIT INTEREST RATE',
        'ABSA BUSINESS BANKING', 'CHARGE:', '* = VAT', '08600 08600',
    )

    def is_footer(s):
        return any(marker in s for marker in footer_markers)

    def parse_digital_line(rest):
        """Given the text after the date, return (desc, amount_str_or_None,
        balance_str_or_None). amount_str is the real Debit/Credit amount
        (charge amounts like '5.00 T' are recognised and excluded)."""
        matches = list(amount_token_re.finditer(rest))
        if not matches:
            return rest.strip(), None, None
        non_charge = []
        for m in matches:
            after = rest[m.end():].lstrip()
            if after[:1] in charge_letters and (len(after) == 1 or not after[1].isalnum()):
                continue  # this token is a per-line Charge amount, skip it
            non_charge.append(m.group())
        desc = rest[:matches[0].start()].strip()
        if not non_charge:
            return desc, None, None
        balance = non_charge[-1]
        amount = non_charge[-2] if len(non_charge) >= 2 else None
        return desc, amount, balance

    running_balance = None

    with pdfplumber.open(pdf_path) as pdf:
        for page in pdf.pages:
            lines = (page.extract_text() or '').splitlines()
            i = 0
            while i < len(lines):
                raw_line = lines[i].strip()
                line = fix_absa_text(raw_line)

                m = digital_date_re.match(line)
                if m:
                    date_str = m.group(1)
                    desc, amount_str, balance_str = parse_digital_line(m.group(2))

                    # fold in continuation lines (card/merchant detail,
                    # effective date, payer name, etc.)
                    parts = [desc] if desc else []
                    j = i + 1
                    folded = 0
                    while (j < len(lines) and folded < 4):
                        nxt_raw = lines[j].strip()
                        nxt = fix_absa_text(nxt_raw)
                        if not nxt or digital_date_re.match(nxt) or date_pat.match(nxt) or is_footer(nxt):
                            break
                        parts.append(nxt)
                        j += 1
                        folded += 1
                    i = j
                    full_desc = ' '.join(p for p in parts if p).strip()

                    if balance_str is None:
                        continue  # no usable data on this line at all

                    try:
                        balance_val = float(balance_str.replace(' ', ''))
                    except ValueError:
                        continue

                    if amount_str is None:
                        # Fee-only / informational line (e.g. SMS notice,
                        # "Proof Of Pmt Email") — no immediate balance
                        # change, and any 'Bal Brought Forward' opening row.
                        running_balance = balance_val
                        continue

                    try:
                        amt_val = float(amount_str.replace(' ', ''))
                    except ValueError:
                        running_balance = balance_val
                        continue

                    if running_balance is None:
                        # No opening balance seen yet — fall back to a
                        # description keyword heuristic.
                        is_credit = any(k in full_desc.lower() for k in ('credit', ' cr ', 'refund'))
                    else:
                        if abs((running_balance + amt_val) - balance_val) < 0.02:
                            is_credit = True
                        elif abs((running_balance - amt_val) - balance_val) < 0.02:
                            is_credit = False
                        else:
                            is_credit = any(k in full_desc.lower() for k in ('credit', ' cr ', 'refund'))

                    running_balance = balance_val
                    v = amt_val if is_credit else -amt_val
                    if invert_amounts: v = -v
                    transactions.append({
                        'Date': date_str, 'Description': full_desc,
                        'Amount': f"{v:,.2f}"
                    })
                    continue

                if date_pat.match(line):
                    date_str = line
                    desc_parts, amount = [], None
                    j = i + 1
                    found_amount = False
                    while j < len(lines) and j < i + 15:
                        nxt = fix_absa_text(lines[j].strip())
                        if amount_pat.match(nxt) and not desc_parts:
                            j += 1; continue
                        if amount_pat.match(nxt) and desc_parts:
                            amount = nxt; j += 1; found_amount = True; break
                        if nxt and not date_pat.match(nxt):
                            desc_parts.append(nxt)
                        j += 1
                    if found_amount and date_str and amount and desc_parts:
                        i = j
                        desc = ' '.join(desc_parts)
                        try:
                            v = float(amount.replace(',', ''))
                            if invert_amounts: v = -v
                            amount = f"{v:,.2f}"
                        except ValueError:
                            pass
                        transactions.append({'Date': date_str, 'Description': desc, 'Amount': amount})
                    else:
                        # No standalone amount found nearby — likely a
                        # false-positive bare date (e.g. an eStamp print
                        # date in the letterhead). Advance one line only so
                        # we don't skip past real transactions further down.
                        i += 1
                else:
                    i += 1
    logger.info(f"ABSA: {len(transactions)} transactions")
    return transactions

# ─────────────────────────────────────────────
# FNB parser
# ─────────────────────────────────────────────

_FNB_MONTHS = {
    # Afrikaans (abbrev + full) and English (abbrev + full) -> month number
    'jan': 1, 'januarie': 1, 'january': 1,
    'feb': 2, 'februarie': 2, 'february': 2,
    'mrt': 3, 'maart': 3, 'mar': 3, 'march': 3,
    'apr': 4, 'april': 4,
    'mei': 5, 'may': 5,
    'jun': 6, 'junie': 6, 'june': 6,
    'jul': 7, 'julie': 7, 'july': 7,
    'aug': 8, 'augustus': 8, 'august': 8,
    'sep': 9, 'september': 9,
    'okt': 10, 'oktober': 10, 'oct': 10, 'october': 10,
    'nov': 11, 'november': 11,
    'des': 12, 'desember': 12, 'dec': 12, 'december': 12,
}

_FNB_LEGACY_RE = re.compile(
    r'(\d{2}\s+\w{3}\s+\d{4}|\d{2}/\d{2}/\d{4})\s+(.+?)\s+(-?[\d,]+\.\d{2})\s*$'
)

# Afrikaans/no-year style: "20Apr Description 1,234.56Kt 5,678.90" (Kt/Dt
# suffix marks credit/debit, attached directly to either the amount or the
# running balance, no space, no year on the line itself). Some rows carry a
# 3rd trailing number for "Opgeloopte Bankkoste" (accrued fees running
# total) — that optional group absorbs it so it isn't mistaken for the
# balance.
_FNB_KTDT_RE = re.compile(
    r'^(\d{1,2})\s?([A-Za-z]{3,9})\s+(.+?)\s+(-?[\d,]+\.\d{2})\s?(Kt|Dt)?\s+'
    r'(-?[\d,]+\.\d{2})\s?(Kt|Dt)?(?:\s+-?[\d,]+\.\d{2})?\s*$',
    re.IGNORECASE
)

# Rows whose description is missing from the PDF text layer: "11 Jul 1.98
# 8,321.70Kt". On newer FNB statements the '#' bank-charge descriptions
# (e.g. "#Diensfooi #Int Pymt Fee-99.00 Netfl", "#Maandelike Diens Fooi")
# are embedded as small bitmap images, so only the date, amount and balance
# come through as text. Tried only after the patterns above fail.
_FNB_NODESC_RE = re.compile(
    r'^(\d{1,2})\s?([A-Za-z]{3,9})\s+(-?[\d,]+\.\d{2})\s?(Kt|Dt)?\s+'
    r'(-?[\d,]+\.\d{2})\s?(Kt|Dt)?(?:\s+-?[\d,]+\.\d{2})?\s*$',
    re.IGNORECASE
)

# English "Fusion/Premier" layout (2025+): "01 Oct Description 2,600.00 14,817.88Cr"
#   - credits carry a 'Cr' suffix on the AMOUNT, debits carry none
#   - the BALANCE has 'Cr' when in credit; an overdrawn balance prints with NO
#     suffix (e.g. "20,000.00 8,386.33"), so the suffix on the balance is optional
#   - an optional 3rd trailing number is the accrued bank-charges column
#   - the description may be absent (bank-charge rows whose text is an image):
#     "02 Oct 6.00 9,282.47Cr"
# No year on the row: it comes from "Statement Period : 30 September 2025 to ..."
# Tried last, after every older pattern has failed to match the line.
_FNB_CRDR_RE = re.compile(
    r'^(\d{1,2})\s([A-Za-z]{3})\s+(?:(.+?)\s+)?(-?[\d,]+\.\d{2})(Cr|Dr)?\s+'
    r'(-?[\d,]+\.\d{2})(Cr|Dr)?(?:\s+-?[\d,]+\.\d{2})?\s*$'
)


def _fnb_month_year_map(full_text):
    """Build a {month_number: year} map from the statement period line, e.g.
    'Staat Periode :16April2019tot 16Mei2019'. Falls back to the statement
    date line, then to the current year if nothing is found."""
    m = re.search(
        r'(?:Staat\s*Periode|Statement\s*Period)\s*:?\s*(\d{1,2})\s*([A-Za-z]+)\s*(\d{4})\s*(?:tot|to)\s*'
        r'(\d{1,2})\s*([A-Za-z]+)\s*(\d{4})',
        full_text, re.IGNORECASE
    )
    if m:
        start_month = _FNB_MONTHS.get(m.group(2).lower()[:3])
        start_year = int(m.group(3))
        end_month = _FNB_MONTHS.get(m.group(5).lower()[:3])
        end_year = int(m.group(6))
        if start_month and end_month:
            year_map = {}
            if start_year == end_year:
                for mo in range(1, 13):
                    year_map[mo] = start_year
            else:
                # Statement crosses a year boundary (e.g. Dec -> Jan): months up
                # to December get the start year, months after the rollover get
                # the following year.
                for step in range(13):
                    mo = (start_month - 1 + step) % 12 + 1
                    year_map[mo] = start_year + (start_month - 1 + step) // 12
                    if mo == end_month:
                        break
                for mo in range(1, 13):
                    year_map.setdefault(mo, end_year)
            return year_map

    m = re.search(r'(?:Staatdatum|Statement\s*Date)\s*:?\s*(\d{1,2})\s*([A-Za-z]+)\s*(\d{4})', full_text, re.IGNORECASE)
    if m:
        year = int(m.group(3))
        return {mo: year for mo in range(1, 13)}

    return {mo: datetime.now().year for mo in range(1, 13)}


def extract_fnb_transactions(pdf_path, invert_amounts=False):
    import pdfplumber
    transactions = []
    with pdfplumber.open(pdf_path) as pdf:
        full_text = '\n'.join((page.extract_text() or '') for page in pdf.pages)
        year_map = _fnb_month_year_map(full_text)

        for page in pdf.pages:
            for raw_line in (page.extract_text() or '').splitlines():
                line = raw_line.strip()

                m = _FNB_LEGACY_RE.match(line)
                if m:
                    date_str, desc, amount = m.group(1), m.group(2).strip(), m.group(3)
                    try:
                        v = float(amount.replace(',', ''))
                        if invert_amounts: v = -v
                        amount = f"{v:,.2f}"
                    except ValueError:
                        pass
                    transactions.append({'Date': date_str, 'Description': desc, 'Amount': amount})
                    continue

                m = _FNB_KTDT_RE.match(line)
                if m:
                    day, month_name, desc, amount_str, amount_suffix, _balance, _balance_suffix = m.groups()
                    month_num = _FNB_MONTHS.get(month_name.lower()[:3])
                    if not month_num:
                        continue
                    year = year_map.get(month_num, datetime.now().year)
                    date_str = f"{int(day):02d}/{month_num:02d}/{year}"

                    try:
                        v = float(amount_str.replace(',', ''))
                        is_credit = (amount_suffix or '').lower() == 'kt'
                        if not is_credit:
                            v = -v
                        if invert_amounts: v = -v
                        amount = f"{v:,.2f}"
                    except ValueError:
                        amount = amount_str

                    transactions.append({'Date': date_str, 'Description': desc.strip(), 'Amount': amount})
                    continue

                # Fallback: date + amount + balance with no description text
                # (the '#' bank-charge rows whose description is an image).
                m = _FNB_NODESC_RE.match(line)
                if m:
                    day, month_name, amount_str, amount_suffix, _balance, _balance_suffix = m.groups()
                    month_num = _FNB_MONTHS.get(month_name.lower()[:3])
                    if not month_num:
                        continue
                    year = year_map.get(month_num, datetime.now().year)
                    date_str = f"{int(day):02d}/{month_num:02d}/{year}"

                    try:
                        v = float(amount_str.replace(',', ''))
                        is_credit = (amount_suffix or '').lower() == 'kt'
                        if not is_credit:
                            v = -v
                        # No Kt on the amount = debit; these rows are bank charges
                        desc = '(description not readable in PDF)' if is_credit else '#Bank Charge'
                        if invert_amounts: v = -v
                        amount = f"{v:,.2f}"
                    except ValueError:
                        amount, desc = amount_str, '#Bank Charge'

                    transactions.append({'Date': date_str, 'Description': desc, 'Amount': amount})
                    continue

                # Fallback: English Cr/Dr layout (FNB Fusion / Premier, 2025+)
                m = _FNB_CRDR_RE.match(line)
                if m:
                    day, month_name, desc, amount_str, amount_suffix, _balance, _balance_suffix = m.groups()
                    month_num = _FNB_MONTHS.get(month_name.lower()[:3])
                    if not month_num:
                        continue
                    year = year_map.get(month_num, datetime.now().year)
                    date_str = f"{int(day):02d}/{month_num:02d}/{year}"

                    is_credit = (amount_suffix or '').lower() == 'cr'
                    desc = (desc or '').strip()
                    if not desc:
                        # description is an image in the PDF (bank-charge rows)
                        desc = '(description not readable in PDF)' if is_credit else '#Bank Charge'
                    try:
                        v = float(amount_str.replace(',', ''))
                        if not is_credit:
                            v = -v
                        if invert_amounts: v = -v
                        amount = f"{v:,.2f}"
                    except ValueError:
                        amount = amount_str

                    transactions.append({'Date': date_str, 'Description': desc, 'Amount': amount})

    logger.info(f"FNB: {len(transactions)} transactions")
    return transactions

# ─────────────────────────────────────────────
# Vision fallback for image-only PDFs
# ─────────────────────────────────────────────

def extract_via_vision(pdf_path, invert_amounts=False):
    import pypdfium2 as pdfium
    transactions = []
    client = anthropic.Anthropic()
    doc = pdfium.PdfDocument(pdf_path)

    for idx in range(len(doc)):
        page = doc[idx]
        bitmap = page.render(scale=2)
        pil_image = bitmap.to_pil()
        buf = io.BytesIO()
        pil_image.save(buf, format='JPEG', quality=85)
        img_b64 = base64.standard_b64encode(buf.getvalue()).decode()

        try:
            response = client.messages.create(
                model="claude-sonnet-4-5",
                max_tokens=4096,
                messages=[{"role": "user", "content": [
                    {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": img_b64}},
                    {"type": "text", "text": "Extract all bank transactions as JSON lines: {\"date\": \"DD/MM/YYYY\", \"description\": \"...\", \"amount\": \"...\"}. Positive = credit, negative = debit. No currency symbol. Skip headers and balance rows. Output ONLY JSON lines."}
                ]}]
            )
            for line in response.content[0].text.strip().splitlines():
                line = line.strip()
                if not line.startswith('{'):
                    continue
                try:
                    obj = json.loads(line)
                    amt = str(obj.get('amount', '')).replace('+', '')
                    try:
                        v = float(amt.replace(',', ''))
                        if invert_amounts: v = -v
                        amt = f"{v:,.2f}"
                    except ValueError:
                        pass
                    transactions.append({'Date': obj.get('date','').strip(), 'Description': obj.get('description','').strip(), 'Amount': amt})
                except json.JSONDecodeError:
                    pass
        except Exception as e:
            logger.error(f"Vision error page {idx}: {e}")

    return transactions

# ─────────────────────────────────────────────
# Main extraction dispatcher
# ─────────────────────────────────────────────

def extract_transactions(file_bytes, filename, invert_amounts=False):
    # Capitec ZIP format (most common)
    if is_capitec_zip(file_bytes):
        logger.info("Detected Capitec ZIP format")
        return extract_capitec_transactions(file_bytes, invert_amounts)

    # Regular PDF
    import pdfplumber
    with tempfile.NamedTemporaryFile(suffix='.pdf', delete=False) as tmp:
        tmp.write(file_bytes)
        tmp_path = tmp.name

    try:
        text = ''
        first_page_text = ''
        try:
            with pdfplumber.open(tmp_path) as pdf:
                for pi, page in enumerate(pdf.pages[:3]):
                    page_text = page.extract_text() or ''
                    if pi == 0:
                        first_page_text = page_text
                    text += page_text
        except Exception as e:
            logger.warning(f"pdfplumber failed: {e}")

        # Letterhead (page 1) first; the older whole-text check is the fallback
        bank = detect_bank_by_letterhead(first_page_text)
        if bank == 'UNKNOWN':
            bank = detect_bank(text)

        # Capitec PDF (image-based PDF instead of ZIP)
        fname_lower = filename.lower()
        is_capitec_name = 'capitec' in fname_lower or 'account_statement' in fname_lower or 'account statement' in fname_lower
        if bank == 'CAPITEC' or (is_capitec_name and not text.strip()):
            logger.info(f"Detected Capitec PDF format for {filename}")
            return extract_capitec_pdf_vision(tmp_path, invert_amounts)

        logger.info(f"Detected bank: {bank} for {filename}")

        if not text.strip():
            return extract_via_vision(tmp_path, invert_amounts)
        if bank == 'NEDBANK':
            return extract_nedbank_transactions(tmp_path, invert_amounts)
        if bank == 'STANDARD':
            return extract_standard_bank_transactions(tmp_path, invert_amounts)
        if bank == 'ABSA':
            return extract_absa_transactions_text(tmp_path, invert_amounts)
        if bank == 'FNB':
            return extract_fnb_transactions(tmp_path, invert_amounts)
        return extract_via_vision(tmp_path, invert_amounts)
    finally:
        os.unlink(tmp_path)

# ─────────────────────────────────────────────
# Output generators
# ─────────────────────────────────────────────

def create_excel_bytes(transactions):
    wb = Workbook()
    ws = wb.active
    ws.title = "Transactions"
    hdr_font = Font(bold=True, color="FFFFFF")
    hdr_fill = PatternFill("solid", fgColor="1B4F8A")
    for col, header in enumerate(['Date', 'Description', 'Amount'], 1):
        c = ws.cell(row=1, column=col, value=header)
        c.font = hdr_font
        c.fill = hdr_fill
        c.alignment = Alignment(horizontal='center')
    ws.column_dimensions['A'].width = 14
    ws.column_dimensions['B'].width = 60
    ws.column_dimensions['C'].width = 16
    for row_num, t in enumerate(transactions, 2):
        ws.cell(row=row_num, column=1, value=t['Date'])
        ws.cell(row=row_num, column=2, value=t['Description'])
        try:
            c = ws.cell(row=row_num, column=3, value=float(t['Amount'].replace(',', '')))
            c.number_format = '#,##0.00'
        except (ValueError, AttributeError):
            ws.cell(row=row_num, column=3, value=t['Amount'])
    ws.freeze_panes = 'A2'
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def create_csv_bytes(transactions):
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=['Date', 'Description', 'Amount'])
    writer.writeheader()
    writer.writerows(transactions)
    return buf.getvalue().encode('utf-8')

# ─────────────────────────────────────────────
# Flask routes
# ─────────────────────────────────────────────

@app.route('/')
def index():
    return render_template('index.html')


@app.route('/convert', methods=['POST'])
def convert():
    if 'files[]' not in request.files:
        return jsonify({'error': 'No files uploaded'}), 400

    files = request.files.getlist('files[]')
    if not files or not files[0].filename:
        return jsonify({'error': 'No files selected'}), 400

    output_format = request.form.get('output_format', 'xlsx').lower()
    invert = request.form.get('invert_amounts', 'false').lower() == 'true'

    output_files = []
    all_transactions = []

    for f in files:
        filename = f.filename
        file_bytes = f.read()

        try:
            transactions = extract_transactions(file_bytes, filename, invert)
        except Exception as e:
            logger.error(f"Error processing {filename}: {e}", exc_info=True)
            return jsonify({'error': f"Failed to process {filename}: {str(e)}"}), 500

        if not transactions:
            return jsonify({'error': f"No transactions found in {filename}. Please check the file is a valid bank statement."}), 400

        all_transactions.extend(transactions)

        stem = re.sub(r'[^\w\-]', '_', filename.rsplit('.', 1)[0])
        if output_format == 'csv':
            out_bytes = create_csv_bytes(transactions)
            out_name = f"{stem}.csv"
        else:
            out_bytes = create_excel_bytes(transactions)
            out_name = f"{stem}_transactions.xlsx"

        output_files.append({
            'original': filename,
            'output': out_name,
            'transactions': len(transactions),
            'file_data': base64.b64encode(out_bytes).decode()
        })

    if len(output_files) > 1:
        # Also create combined file
        if output_format == 'csv':
            combined_bytes = create_csv_bytes(all_transactions)
            combined_name = f"combined_transactions_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
        else:
            combined_bytes = create_excel_bytes(all_transactions)
            combined_name = f"combined_transactions_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"

        return jsonify({
            'success': True,
            'multiple': True,
            'files': output_files,
            'combined_file': combined_name,
            'combined_data': base64.b64encode(combined_bytes).decode(),
            'total_transactions': len(all_transactions)
        })
    else:
        f = output_files[0]
        return jsonify({
            'success': True,
            'multiple': False,
            'file': f['output'],
            'file_data': f['file_data'],
            'transactions': f['transactions']
        })



@app.route('/debug', methods=['GET'])
def debug():
    """Debug endpoint to check environment and API connectivity"""
    import sys
    info = {
        'python': sys.version,
        'api_key_set': bool(os.environ.get('ANTHROPIC_API_KEY', '')),
        'api_key_prefix': (os.environ.get('ANTHROPIC_API_KEY', '')[:8] + '...') if os.environ.get('ANTHROPIC_API_KEY') else 'NOT SET',
    }
    try:
        info['anthropic_version'] = anthropic.__version__
        info['anthropic_import'] = 'OK'
    except Exception as e:
        info['anthropic_import'] = str(e)
    try:
        client = anthropic.Anthropic()
        resp = client.messages.create(
            model="claude-sonnet-4-5",
            max_tokens=50,
            messages=[{"role": "user", "content": "Reply with exactly this JSON line and nothing else: {\"date\": \"01/01/2025\", \"description\": \"Test\", \"amount\": \"100.00\"}"}]
        )
        raw = resp.content[0].text.strip()
        info['api_call_raw'] = raw
        # Try to parse it
        parsed = []
        for line in raw.splitlines():
            line = line.strip()
            if line.startswith('{'):
                try:
                    parsed.append(json.loads(line))
                except:
                    pass
        info['api_call_parsed'] = parsed
        info['api_call'] = 'OK' if parsed else 'RESPONSE NOT PARSEABLE'
    except Exception as e:
        info['api_call'] = 'FAILED: ' + str(e)
    return jsonify(info)

@app.route('/health')
def health():
    return jsonify({'status': 'ok'})


if __name__ == '__main__':
    app.run(debug=True, host='0.0.0.0', port=5000)
