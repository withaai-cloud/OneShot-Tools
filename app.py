#!/usr/bin/env python3
"""
OneShot Tools - Bank Statement Converter
Supports: FNB, ABSA, Standard Bank, Capitec
"""

import os
import re
import io
import json
import base64
import zipfile
import tempfile
import logging
from datetime import datetime

import anthropic
from flask import Flask, request, jsonify, send_file, render_template
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = Flask(__name__, template_folder=os.path.join(os.path.dirname(os.path.abspath(__file__)), 'templates'))
app.config['MAX_CONTENT_LENGTH'] = 50 * 1024 * 1024  # 50MB

# ---------------------------------------------------------------------------
# Bank detection
# ---------------------------------------------------------------------------

def detect_bank(text):
    """Detect bank from PDF text — check most specific patterns first."""
    text_lower = text.lower()
    if 'capitec' in text_lower or 'capitecbank' in text_lower:
        return 'CAPITEC'
    if 'standard bank' in text_lower or 'www.standardbank.co.za' in text_lower:
        return 'STANDARD'
    if 'fnb' in text_lower or 'first national bank' in text_lower or 'fnb.co.za' in text_lower:
        return 'FNB'
    if 'absa' in text_lower or 'tjekrekeningstaat' in text_lower:
        return 'ABSA'
    return 'UNKNOWN'


def is_capitec_zip(file_bytes):
    """Check if uploaded file is a Capitec ZIP-of-JPEGs disguised as PDF."""
    return file_bytes[:2] == b'PK'


# ---------------------------------------------------------------------------
# Capitec parser — Vision API on ZIP-of-JPEGs
# ---------------------------------------------------------------------------

def extract_capitec_transactions(file_bytes, invert_amounts=False):
    """
    Capitec statements are ZIP archives containing JPEG page images.
    Primary: Claude Vision API. Fallback: pytesseract OCR with positional alignment.
    """
    transactions = []

    if not zipfile.is_zipfile(io.BytesIO(file_bytes)):
        logger.error("Capitec file is not a ZIP archive")
        return transactions

    with zipfile.ZipFile(io.BytesIO(file_bytes)) as zf:
        page_files = sorted(
            [n for n in zf.namelist() if n.lower().endswith(('.jpg', '.jpeg', '.png'))],
            key=lambda x: int(re.sub(r'\D', '', x) or '0')
        )
        logger.info(f"Capitec ZIP contains {len(page_files)} page images")
        page_images = [(name, zf.read(name)) for name in page_files]

    api_key = os.environ.get('ANTHROPIC_API_KEY', '')
    if api_key:
        transactions = _capitec_via_vision(page_images, invert_amounts)
        if transactions:
            return transactions
        logger.warning("Vision API returned 0 transactions — falling back to OCR")

    transactions = _capitec_via_ocr(page_images, invert_amounts)
    logger.info(f"Capitec OCR total: {len(transactions)} transactions")
    return transactions


def _capitec_via_vision(page_images, invert_amounts):
    """Extract Capitec transactions using Claude Vision API."""
    client = anthropic.Anthropic()
    transactions = []

    prompt = (
        "This is a page from a Capitec Bank business account statement.\n\n"
        "Table columns: Post Date | Trans. Date | Description | Reference | Fees | Amount | Balance\n\n"
        "Extract every transaction row. Output one JSON object per line:\n"
        '{"date": "DD/MM/YYYY", "description": "Description - Reference", "amount": "NUMBER"}\n\n'
        "Rules:\n"
        "- date: Post Date column, convert 2-digit year to 4-digit (02/08/25 -> 02/08/2025)\n"
        "- description: combine Description and Reference. If Reference starts with 000000000 (long number), "
        "use only the merchant name part after that number.\n"
        "- amount: Amount column only (NOT Balance). Positive = credit, negative = debit. "
        "Remove spaces in numbers. No + sign prefix. No currency symbol.\n"
        "- SKIP: Balance brought forward, Interest Rate, header/footer rows.\n\n"
        "Output ONLY valid JSON lines, no other text."
    )

    for page_name, page_bytes in page_images:
        page_b64 = base64.standard_b64encode(page_bytes).decode('utf-8')
        try:
            response = client.messages.create(
                model="claude-sonnet-4-20250514",
                max_tokens=4096,
                messages=[{"role": "user", "content": [
                    {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": page_b64}},
                    {"type": "text", "text": prompt}
                ]}]
            )
            raw = response.content[0].text.strip()
            logger.info(f"Vision page {page_name}: {len(raw.splitlines())} lines returned")

            for line in raw.splitlines():
                line = line.strip()
                if not line.startswith('{'):
                    continue
                try:
                    obj = json.loads(line)
                    date = obj.get('date', '').strip()
                    description = obj.get('description', '').strip()
                    amount_str = str(obj.get('amount', '')).strip()
                    if not date or not amount_str:
                        continue
                    amount_str = amount_str.replace(' ', '').replace('+', '').rstrip('.,;)')
                    try:
                        amt_val = float(amount_str.replace(',', ''))
                        if invert_amounts:
                            amt_val = -amt_val
                        amount_str = f"{amt_val:,.2f}"
                    except ValueError:
                        pass
                    transactions.append({'Date': date, 'Description': description, 'Amount': amount_str})
                except json.JSONDecodeError:
                    logger.warning(f"Bad JSON line: {line[:80]}")
        except Exception as e:
            logger.error(f"Vision API error on {page_name}: {e}")

    return transactions


def _capitec_via_ocr(page_images, invert_amounts):
    """OCR-based Capitec parser using pytesseract with positional word alignment."""
    try:
        import pytesseract
        from PIL import Image as PilImage
    except ImportError:
        logger.error("pytesseract/Pillow not available for OCR fallback")
        return []

    transactions = []
    date_re = re.compile(r'(\d{2}/\d{2}/\d{2})')

    for page_name, page_bytes in page_images:
        img = PilImage.open(io.BytesIO(page_bytes))
        img_w = img.size[0]

        word_data = pytesseract.image_to_data(img, output_type=pytesseract.Output.DICT, config='--psm 6')

        rows = {}
        for i, word in enumerate(word_data['text']):
            word_clean = word.strip()
            if not word_clean or word_data['conf'][i] < 30:
                continue
            top = word_data['top'][i]
            left = word_data['left'][i]
            row_key = round(top / 10) * 10
            if row_key not in rows:
                rows[row_key] = []
            rows[row_key].append({'left': left, 'text': word_clean})

        s = img_w / 900.0

        def col(words, x0, x1):
            return ' '.join(w['text'] for w in words if x0 * s <= w['left'] < x1 * s)

        page_txns = []
        for top_key in sorted(rows.keys()):
            row_words = sorted(rows[top_key], key=lambda w: w['left'])
            post_date_text = col(row_words, 45, 130)
            description_text = col(row_words, 175, 345)
            reference_text = col(row_words, 345, 660)
            amount_text = col(row_words, 715, 795)

            dm = date_re.search(post_date_text.replace('(', '').replace(')', ''))
            if not dm:
                continue

            d_val, m_val, y_val = dm.group(1).split('/')
            full_date = f"{d_val}/{m_val}/20{y_val}"

            raw_amt = amount_text.replace(' ', '').replace(',', '')
            if raw_amt and raw_amt[0] == '4' and len(raw_amt) > 3:
                raw_amt = '+' + raw_amt[1:]
            amt_match = re.search(r'([+\-]?\d+\.\d{2})', raw_amt)
            if not amt_match:
                continue

            amount_val_str = amt_match.group(1).replace('+', '')

            desc_parts = []
            if description_text and description_text not in ('Post', 'Trans.', 'Trans,', 'Description', 'Date', 'Trans'):
                desc_parts.append(description_text)
            ref_clean = reference_text.strip()
            if ref_clean and not re.match(r'^0{6,}', ref_clean) and ref_clean not in ('Reference', 'AUTH', 'Fees', 'Amount', 'Balance'):
                if not re.match(r'^AUTH\s+ID', ref_clean):
                    desc_parts.append(ref_clean)
            desc = ' - '.join(desc_parts) if len(desc_parts) > 1 else (desc_parts[0] if desc_parts else description_text)

            try:
                amt_float = float(amount_val_str.replace(',', ''))
                if invert_amounts:
                    amt_float = -amt_float
                amount_val_str = f"{amt_float:,.2f}"
            except ValueError:
                pass

            page_txns.append({'Date': full_date, 'Description': desc, 'Amount': amount_val_str})

        transactions.extend(page_txns)
        logger.info(f"OCR page {page_name}: {len(page_txns)} transactions")

    return transactions


# ---------------------------------------------------------------------------
# Standard Bank parser
# ---------------------------------------------------------------------------

def extract_standard_bank_transactions(pdf_path, invert_amounts=False):
    """Parse Standard Bank statements — signed amounts, 'DD Mon YY' dates."""
    import pdfplumber

    transactions = []
    month_map = {
        'jan': '01', 'feb': '02', 'mar': '03', 'apr': '04',
        'may': '05', 'jun': '06', 'jul': '07', 'aug': '08',
        'sep': '09', 'oct': '10', 'nov': '11', 'dec': '12'
    }

    def parse_date(s):
        # e.g. "20 Feb 26" → "20/02/2026"
        m = re.match(r'(\d{1,2})\s+([A-Za-z]{3})\s+(\d{2,4})', s.strip())
        if m:
            day, mon, yr = m.group(1), m.group(2).lower(), m.group(3)
            mm = month_map.get(mon, '00')
            yyyy = f"20{yr}" if len(yr) == 2 else yr
            return f"{int(day):02d}/{mm}/{yyyy}"
        return None

    date_pat = re.compile(r'^\d{1,2}\s+[A-Za-z]{3}\s+\d{2,4}$')
    amount_pat = re.compile(r'^-?[\d,]+\.\d{2}$')

    with pdfplumber.open(pdf_path) as pdf:
        for page in pdf.pages:
            lines = (page.extract_text() or '').splitlines()
            i = 0
            while i < len(lines):
                line = lines[i].strip()
                if date_pat.match(line):
                    date_str = parse_date(line)
                    desc_parts = []
                    amount = None
                    j = i + 1
                    while j < len(lines) and j < i + 10:
                        nxt = lines[j].strip()
                        if amount_pat.match(nxt):
                            amount = nxt
                            j += 1
                            break
                        if nxt and not date_pat.match(nxt):
                            desc_parts.append(nxt)
                        j += 1
                    i = j
                    if date_str and amount and desc_parts:
                        description = ' '.join(desc_parts[:1])  # first line only
                        try:
                            amt_val = float(amount.replace(',', ''))
                            if invert_amounts:
                                amt_val = -amt_val
                            amount = f"{amt_val:,.2f}"
                        except ValueError:
                            pass
                        transactions.append({'Date': date_str, 'Description': description, 'Amount': amount})
                else:
                    i += 1

    logger.info(f"Standard Bank: extracted {len(transactions)} transactions")
    return transactions


# ---------------------------------------------------------------------------
# ABSA parser
# ---------------------------------------------------------------------------

def extract_absa_transactions_text(pdf_path, invert_amounts=False):
    """Parse ABSA Tjekrekeningstaat statements."""
    import pdfplumber

    transactions = []
    date_pat = re.compile(r'^\d{2}/\d{2}/\d{4}$')
    amount_pat = re.compile(r'^-?[\d,]+\.\d{2}$')

    with pdfplumber.open(pdf_path) as pdf:
        for page in pdf.pages:
            lines = (page.extract_text() or '').splitlines()
            i = 0
            while i < len(lines):
                line = lines[i].strip()
                if date_pat.match(line):
                    date_str = line
                    desc_parts = []
                    amount = None
                    j = i + 1
                    while j < len(lines) and j < i + 15:
                        nxt = lines[j].strip()
                        if amount_pat.match(nxt) and not desc_parts:
                            j += 1
                            continue
                        if amount_pat.match(nxt) and desc_parts:
                            amount = nxt
                            j += 1
                            break
                        if nxt and not date_pat.match(nxt):
                            desc_parts.append(nxt)
                        j += 1
                    i = j
                    if date_str and amount and desc_parts:
                        description = ' '.join(desc_parts)
                        try:
                            amt_val = float(amount.replace(',', ''))
                            if invert_amounts:
                                amt_val = -amt_val
                            amount = f"{amt_val:,.2f}"
                        except ValueError:
                            pass
                        transactions.append({'Date': date_str, 'Description': description, 'Amount': amount})
                else:
                    i += 1

    logger.info(f"ABSA: extracted {len(transactions)} transactions")
    return transactions


# ---------------------------------------------------------------------------
# FNB parser
# ---------------------------------------------------------------------------

def extract_fnb_transactions(pdf_path, invert_amounts=False):
    """Parse FNB statements."""
    import pdfplumber

    transactions = []
    date_pat = re.compile(r'^\d{1,2}\s+\w{3}\s+\d{4}$|^\d{2}/\d{2}/\d{4}$')

    with pdfplumber.open(pdf_path) as pdf:
        for page in pdf.pages:
            lines = (page.extract_text() or '').splitlines()
            for line in lines:
                # FNB often has date + desc + amount on one line
                m = re.match(
                    r'(\d{2}\s+\w{3}\s+\d{4}|\d{2}/\d{2}/\d{4})\s+(.+?)\s+(-?[\d,]+\.\d{2})\s*$',
                    line.strip()
                )
                if m:
                    date_str, description, amount = m.group(1), m.group(2).strip(), m.group(3)
                    try:
                        amt_val = float(amount.replace(',', ''))
                        if invert_amounts:
                            amt_val = -amt_val
                        amount = f"{amt_val:,.2f}"
                    except ValueError:
                        pass
                    transactions.append({'Date': date_str, 'Description': description, 'Amount': amount})

    logger.info(f"FNB: extracted {len(transactions)} transactions")
    return transactions


# ---------------------------------------------------------------------------
# Vision fallback (for image-only PDFs)
# ---------------------------------------------------------------------------

def extract_via_vision(pdf_path, invert_amounts=False):
    """Use Claude Vision API to extract transactions from image-only PDFs."""
    import pypdfium2 as pdfium

    transactions = []
    client = anthropic.Anthropic()

    doc = pdfium.PdfDocument(pdf_path)
    for page_index in range(len(doc)):
        page = doc[page_index]
        bitmap = page.render(scale=2)
        pil_image = bitmap.to_pil()

        buf = io.BytesIO()
        pil_image.save(buf, format='JPEG', quality=85)
        img_b64 = base64.standard_b64encode(buf.getvalue()).decode('utf-8')

        prompt = """Extract all bank transactions from this statement image.
For each transaction output a JSON object on one line:
{"date": "DD/MM/YYYY", "description": "...", "amount": "..."}
Amount: positive for credits, negative for debits. No currency symbol.
Skip headers, balance brought forward, and non-transaction rows.
Output ONLY JSON lines."""

        try:
            response = client.messages.create(
                model="claude-opus-4-5",
                max_tokens=4096,
                messages=[{"role": "user", "content": [
                    {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": img_b64}},
                    {"type": "text", "text": prompt}
                ]}]
            )
            raw = response.content[0].text.strip()
            for line in raw.splitlines():
                line = line.strip()
                if not line.startswith('{'):
                    continue
                try:
                    obj = json.loads(line)
                    amount_str = obj.get('amount', '').strip().replace('+', '')
                    try:
                        amt_val = float(amount_str.replace(',', ''))
                        if invert_amounts:
                            amt_val = -amt_val
                        amount_str = f"{amt_val:,.2f}"
                    except ValueError:
                        pass
                    transactions.append({
                        'Date': obj.get('date', '').strip(),
                        'Description': obj.get('description', '').strip(),
                        'Amount': amount_str,
                    })
                except json.JSONDecodeError:
                    pass
        except Exception as e:
            logger.error(f"Vision API error page {page_index}: {e}")

    return transactions


# ---------------------------------------------------------------------------
# Main extraction dispatcher
# ---------------------------------------------------------------------------

def extract_transactions(file_bytes, filename, invert_amounts=False):
    """Detect bank and dispatch to the right parser."""

    # --- Capitec: ZIP of JPEGs ---
    if is_capitec_zip(file_bytes):
        logger.info("Detected Capitec statement (ZIP archive)")
        return extract_capitec_transactions(file_bytes, invert_amounts)

    # --- Regular PDF ---
    import pdfplumber

    with tempfile.NamedTemporaryFile(suffix='.pdf', delete=False) as tmp:
        tmp.write(file_bytes)
        tmp_path = tmp.name

    try:
        # Extract text to detect bank
        text = ''
        with pdfplumber.open(tmp_path) as pdf:
            for page in pdf.pages[:3]:
                text += (page.extract_text() or '')

        bank = detect_bank(text)
        logger.info(f"Detected bank: {bank}")

        if not text.strip():
            logger.info("No text layer — using Vision API")
            return extract_via_vision(tmp_path, invert_amounts)

        if bank == 'STANDARD':
            return extract_standard_bank_transactions(tmp_path, invert_amounts)
        elif bank == 'ABSA':
            return extract_absa_transactions_text(tmp_path, invert_amounts)
        elif bank == 'FNB':
            return extract_fnb_transactions(tmp_path, invert_amounts)
        else:
            logger.info(f"Unknown bank '{bank}' — using Vision API")
            return extract_via_vision(tmp_path, invert_amounts)
    finally:
        os.unlink(tmp_path)


# ---------------------------------------------------------------------------
# Excel output
# ---------------------------------------------------------------------------

def create_excel(transactions, filename='transactions'):
    wb = Workbook()
    ws = wb.active
    ws.title = "Transactions"

    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="1B4F8A")
    header_align = Alignment(horizontal="center")
    thin = Side(style='thin', color='CCCCCC')
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    headers = ['Date', 'Description', 'Amount']
    col_widths = [14, 60, 16]

    for col, (header, width) in enumerate(zip(headers, col_widths), 1):
        cell = ws.cell(row=1, column=col, value=header)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = header_align
        cell.border = border
        ws.column_dimensions[cell.column_letter].width = width

    for row_num, t in enumerate(transactions, 2):
        ws.cell(row=row_num, column=1, value=t['Date'])
        ws.cell(row=row_num, column=2, value=t['Description'])

        amount_str = t['Amount'].replace(',', '')
        try:
            cell = ws.cell(row=row_num, column=3, value=float(amount_str))
            cell.number_format = '#,##0.00'
            cell.alignment = Alignment(horizontal='right')
        except (ValueError, TypeError):
            ws.cell(row=row_num, column=3, value=t['Amount'])

    # Freeze header row
    ws.freeze_panes = 'A2'

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


# ---------------------------------------------------------------------------
# Flask routes
# ---------------------------------------------------------------------------

@app.route('/')
def index():
    return render_template('index.html')


@app.route('/convert', methods=['POST'])
def convert():
    if 'file' not in request.files:
        return jsonify({'error': 'No file uploaded'}), 400

    uploaded = request.files['file']
    if not uploaded.filename:
        return jsonify({'error': 'No file selected'}), 400

    invert = request.form.get('invert_amounts', 'false').lower() == 'true'
    file_bytes = uploaded.read()

    try:
        transactions = extract_transactions(file_bytes, uploaded.filename, invert)
    except Exception as e:
        logger.error(f"Extraction error: {e}", exc_info=True)
        return jsonify({'error': str(e)}), 500

    if not transactions:
        return jsonify({'error': 'No transactions found. Please check the statement format.'}), 400

    excel_buf = create_excel(transactions, uploaded.filename)
    safe_name = re.sub(r'[^\w\-.]', '_', uploaded.filename.rsplit('.', 1)[0])
    return send_file(
        excel_buf,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name=f"{safe_name}_transactions.xlsx"
    )


@app.route('/health')
def health():
    return jsonify({'status': 'ok'})


if __name__ == '__main__':
    app.run(debug=True, host='0.0.0.0', port=5000)
