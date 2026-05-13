"""
EnergyBrokerTX -- Phase 3 Automation v2
========================================
Uses the "Get Commercial Rates" quick quote wizard in My Service Cloud.
No ESID lookup. No customer creation. No account creation.
Just zip + kWh → rates → PDF → Gmail draft update.

Flow:
  1. Receive lead webhook from Google Apps Script (Phase 1)
  2. Validate lead is within workstream limits (<1M kWh/year)
  3. Navigate Get Commercial Rates wizard (6 steps)
  4. Scrape lowest rate per term from pricing results table
  5. Click Create Proposal → select all valid suppliers → download PDF
  6. Update existing Gmail draft with real rates + PDF attached

NOTHING IS SENT. All output is a Gmail draft for manual review and sending.

Deploy on Railway.app. Set credentials as environment variables.
Test locally: python energybrokertx_phase3_v2.py test
"""

import os
import re
import json
import time
import base64
import logging
import tempfile
import pickle
import email.mime.multipart
import email.mime.text
import email.mime.base
import email.encoders
from datetime import datetime, timedelta
from typing import Optional
from flask import Flask, request, jsonify
from playwright.sync_api import sync_playwright, Page, TimeoutError as PWTimeout
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from googleapiclient.discovery import build

# ============================================================
# LOGGING
# ============================================================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s"
)
log = logging.getLogger("phase3_v2")

# ============================================================
# SAFETY CONSTANTS -- DO NOT CHANGE
# ============================================================
DRAFT_ONLY = True        # Script only updates drafts, never sends
AUTO_SEND  = False       # Permanently disabled

# ============================================================
# WORKSTREAM LIMITS
# Leads outside these limits are flagged and skipped
# ============================================================
MAX_ANNUAL_KWH = 1_000_000   # Above this = manual handling required
MIN_ANNUAL_KWH = 0           # 0 = no usage provided, still attempt quote

# ============================================================
# BROKER FEE CONFIGURATION
# Adjust fee values here anytime -- flows through entire script
# Tiers evaluated top to bottom, first match wins
# ============================================================
BROKER_FEES = [
    {"label": "small",  "max_annual_kwh": 50_000,       "fee": 0.010},
    {"label": "medium", "max_annual_kwh": 200_000,      "fee": 0.007},
    {"label": "large",  "max_annual_kwh": 1_000_000,    "fee": 0.005},
]

def get_broker_fee(annual_kwh: int) -> float:
    """Return broker fee in $/kWh based on annual usage."""
    for tier in BROKER_FEES:
        if annual_kwh <= tier["max_annual_kwh"]:
            log.info(f"Broker fee: ${tier['fee']}/kWh ({tier['label']} tier, {annual_kwh:,} kWh/yr)")
            return tier["fee"]
    return BROKER_FEES[-1]["fee"]

# ============================================================
# QUOTE CONFIGURATION
# ============================================================
PRODUCT_TYPE         = "Fixed (All In)"
COMMODITY            = "Electricity"
START_DATE_OFFSET    = 29    # Start date = today + 29 days (next billing cycle)
TERM_LENGTHS         = ["12", "18", "24", "36", "48", "60"]  # months

# ============================================================
# CREDENTIALS -- set as environment variables on Railway
# ============================================================
MSC_EMAIL        = os.environ.get("MSC_EMAIL", "")
MSC_PASSWORD     = os.environ.get("MSC_PASSWORD", "")
MSC_BASE_URL     = "https://myservicecloud.net/spa"
MSC_WIZARD_URL   = f"{MSC_BASE_URL}/get-commercial-wizard"
DOWNLOAD_DIR     = tempfile.gettempdir()
GMAIL_TOKEN_PATH = "gmail_token.pickle"
GMAIL_CREDS_PATH = "gmail_credentials.json"
GMAIL_SCOPES     = ["https://www.googleapis.com/auth/gmail.modify"]

# ============================================================
# FLASK WEBHOOK RECEIVER
# ============================================================
app = Flask(__name__)

@app.route("/health", methods=["GET"])
def health():
    return jsonify({
        "status": "ok",
        "draft_only": DRAFT_ONLY,
        "auto_send": AUTO_SEND,
        "max_annual_kwh": MAX_ANNUAL_KWH
    })

@app.route("/process-lead", methods=["POST"])
def process_lead():
    """
    Expected POST body from Google Apps Script Phase 1:
    {
        "leadData": {
            "firstName":      "John",
            "lastName":       "Smith",
            "email":          "john@stockandbarrelldallas.com",
            "phone":          "(214) 888-0150",
            "zipCode":        "75208",
            "businessName":   "Stock and Barrell",
            "serviceAddress": "316 W Davis St",
            "kwhUsage":       "21000"
        },
        "classification": {
            "type":             "commercial",
            "confidence":       "high",
            "tdu":              "Oncor",
            "isChurch":         false,
            "taxExemptEligible": false,
            "canQuote":         true
        },
        "gmailDraftId": "r-1234567890"
    }
    """
    try:
        body           = request.get_json(force=True)
        lead           = body.get("leadData", {})
        classification = body.get("classification", {})
        draft_id       = body.get("gmailDraftId")

        log.info(f"Lead received: {lead.get('firstName')} {lead.get('lastName')} | "
                 f"{lead.get('serviceAddress')} | {lead.get('kwhUsage')} kWh")

        # Skip if Phase 1 says not quotable
        if not classification.get("canQuote", False):
            log.info("canQuote=false -- skipping Phase 3")
            return jsonify({"status": "skipped", "reason": "canQuote is false"})

        result = run_phase3(lead, classification, draft_id)
        return jsonify({"status": "success", "result": result})

    except Exception as e:
        log.error(f"Webhook error: {e}", exc_info=True)
        return jsonify({"status": "error", "message": str(e)}), 500


# ============================================================
# MAIN ORCHESTRATOR
# ============================================================
def run_phase3(lead: dict, classification: dict, draft_id: Optional[str]) -> dict:
    """
    Full Phase 3 pipeline.
    Returns result dict with status of each step.
    """
    annual_kwh = _parse_kwh(lead.get("kwhUsage"))
    zip_code   = (lead.get("zipCode") or "")[:5]

    result = {
        "annual_kwh":     annual_kwh,
        "broker_fee":     None,
        "rates":          {},
        "pdf_path":       None,
        "draft_updated":  False,
        "skipped":        False,
        "skip_reason":    None,
    }

    # ---- Workstream limit check ----
    if annual_kwh > MAX_ANNUAL_KWH:
        msg = f"Annual usage {annual_kwh:,} kWh exceeds {MAX_ANNUAL_KWH:,} kWh limit -- manual quote required"
        log.warning(msg)
        result["skipped"]     = True
        result["skip_reason"] = msg
        if draft_id:
            _flag_draft_for_manual(draft_id, lead, msg)
        return result

    broker_fee             = get_broker_fee(annual_kwh)
    result["broker_fee"]   = broker_fee

    # ---- Browser automation ----
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            headless=True,
            downloads_path=DOWNLOAD_DIR,
            args=["--no-sandbox", "--disable-dev-shm-usage"]
        )
        import os as _os
        session_file = "/Users/willsmac/energybrokertx/msc_session.json"
        if _os.path.exists(session_file):
            context = browser.new_context(
                viewport={"width": 1440, "height": 900},
                accept_downloads=True,
                storage_state=session_file
            )
        else:
            context = browser.new_context(
                viewport={"width": 1440, "height": 900},
                accept_downloads=True
            )
        page = context.new_page()
        page.set_default_timeout(60000)

        try:
            # Step 1: Log in
            msc_login(page)

            # Step 2: Run Get Commercial Rates wizard
            run_commercial_wizard(page, zip_code, annual_kwh, broker_fee)

            # Step 3: Scrape best rates per term from results table
            rates = scrape_rates_from_results(page)
            result["rates"] = rates
            log.info(f"Rates scraped: {json.dumps(rates)}")

            # Step 4: Generate + download proposal PDF
            pdf_path, proposal_rates = create_and_download_proposal(page, lead)
            result["pdf_path"] = pdf_path
            if proposal_rates and not result.get("rates"):
                result["rates"] = proposal_rates

        except Exception as e:
            log.error(f"Browser automation failed: {e}", exc_info=True)
            raise
        finally:
            context.close()
            browser.close()

    # Step 5: Update Gmail draft with rates even if PDF failed
    if draft_id and result.get("rates"):
        update_gmail_draft(
            draft_id  = draft_id,
            rates     = result["rates"],
            pdf_path  = result.get("pdf_path"),
            lead      = lead,
            broker_fee = broker_fee,
        )
        result["draft_updated"] = True
        if result.get("pdf_path"):
            log.info("Draft updated with rates and PDF")
        else:
            log.info("Draft updated with rates only -- PDF not available")
    elif draft_id and not result.get("rates"):
        log.warning("No rates scraped -- draft not updated")

    return result


# ============================================================
# STEP 1: LOGIN
# ============================================================
def msc_login(page: Page):
    """Log in to My Service Cloud."""
    session_file = "/Users/willsmac/energybrokertx/msc_session.json"
    if os.path.exists(session_file):
        log.info("Saved session found -- navigating directly to dashboard...")
        page.goto(f"{MSC_BASE_URL}/get-commercial-wizard", wait_until="domcontentloaded")
        time.sleep(3)
        log.info("Login successful via saved session")
        return

    log.info("No saved session -- logging in fresh...")
    page.goto(f"{MSC_BASE_URL}/login", wait_until="domcontentloaded")
    time.sleep(2)
    page.locator("input[type='email'], input[name='email']").first.fill(MSC_EMAIL)
    page.locator("input[type='password']").first.fill(MSC_PASSWORD)
    page.locator("button[type='submit'], button:has-text('Login'), button:has-text('Sign In')").first.click()
    time.sleep(6)
    page.wait_for_load_state("networkidle")
    time.sleep(2)
    log.info("Login successful")


def run_commercial_wizard(page: Page, zip_code: str, annual_kwh: int, broker_fee: float):
    """
    Navigate directly to Get Commercial Rates results page using URL parameters.
    Bypasses the wizard entirely -- much more reliable than clicking through forms.
    product=1 = Fixed (All In)
    rateClass=377 = Low Load
    subType=3 = Under 50kW
    """
    log.info(f"Navigating directly to rates page for zip {zip_code}...")

    # Calculate start date -- first day of next month
    from datetime import datetime, timedelta
    first_next = (datetime.now().replace(day=1) + timedelta(days=32)).replace(day=1)
    start_date = first_next.strftime("%Y-%m-%d")

    # Format broker fee
    fee_str = f"{broker_fee:.5f}"

    # Build direct URL -- bypasses wizard entirely
    # product=1 = Fixed (All In), rateClass=377 = Low Load, subType=3 = Under 50kW
    url = (
        f"https://myservicecloud.net/spa/get-commercial-rates"
        f"?zip={zip_code}"
        f"&commodity=E"
        f"&state=43"
        f"&utility=32"
        f"&zone=44"
        f"&annualUsage={annual_kwh}"
        f"&rateClass=377"
        f"&subType=3"
        f"&startDate={start_date}"
        f"&brokerFee={broker_fee}"
        f"&product=1"
    )

    log.info(f"Loading rates URL: {url}")
    page.goto(url, wait_until="domcontentloaded")
    time.sleep(5)

    # Wait for pricing table to appear
    # Wait for Create Proposal button AND rate table to appear
    page.wait_for_selector("text=Create Proposal", timeout=30000)
    page.wait_for_load_state("networkidle")
    time.sleep(3)

    # Click Show Details to make sure full rate table is visible
    try:
        show_btn = page.locator("button:has-text('Show Details')").first
        if show_btn.is_visible():
            show_btn.click()
            time.sleep(2)
    except Exception:
        pass

    # Wait for actual rate data to appear in table
    try:
        page.wait_for_selector("td, .rate-cell, table", timeout=15000)
        time.sleep(3)
    except Exception:
        time.sleep(5)

    log.info(f"Rates page loaded successfully for zip {zip_code}")


def scrape_rates_from_results(page: Page) -> dict:
    """
    Scrapes the pricing results table on the Get Commercial Rates page.
    Finds lowest rate per term column.
    Skips suppliers with strikethrough rates (invalid/expired).

    Returns:
    {
        "12": {"rate": 0.06680, "supplier": "Branch Energy", "display": "$0.06680"},
        "24": {"rate": 0.06800, "supplier": "Branch Energy", "display": "$0.06800"},
        ...only terms that exist...
    }
    """
    log.info("Scraping rate table...")

    # Make sure full detail is shown
    try:
        show_details_btn = page.locator("button:has-text('Show Details')").first
        if show_details_btn.is_visible():
            show_details_btn.click()
            time.sleep(2)
    except Exception:
        pass

    time.sleep(3)
    rates = {}

    try:
        # Use JavaScript to extract the rate table data directly
        table_data = page.evaluate("""
            () => {
                const tables = Array.from(document.querySelectorAll('table'));
                for (const table of tables) {
                    const headers = Array.from(table.querySelectorAll('th')).map(h => h.textContent.trim());
                    if (headers.some(h => h.includes('MONTH') || h.includes('Month'))) {
                        const rows = Array.from(table.querySelectorAll('tbody tr'));
                        return {
                            headers: headers,
                            rows: rows.map(row => ({
                                cells: Array.from(row.querySelectorAll('td')).map(td => ({
                                    text: td.textContent.trim(),
                                    strikethrough: window.getComputedStyle(td).textDecoration.includes('line-through') ||
                                                  td.innerHTML.includes('line-through')
                                }))
                            }))
                        };
                    }
                }
                return null;
            }
        """)

        if not table_data:
            log.warning("No rate table found via JavaScript")
            return {}

        headers = table_data['headers']
        log.info(f"Table headers: {headers}")

        term_col_map = {}  # col_index → term_string ("12", "18", etc.)
        for i, h in enumerate(headers):
            clean = h.strip().upper().replace(" MONTH", "").replace(" MO", "").strip()
            if clean.isdigit() and clean in TERM_LENGTHS:
                term_col_map[i] = clean

        if not term_col_map:
            log.warning("No term columns found in rate table")
            return {}

        log.info(f"Term columns found: {term_col_map}")

        # Collect all data rows
        rows = table.locator("tbody tr").all()
        log.info(f"Supplier rows found: {len(rows)}")

        # Per column, track (rate, supplier) pairs -- will pick minimum
        col_candidates = {col: [] for col in term_col_map}

        for row in rows:
            cells = row.locator("td").all()
            if not cells:
                continue

            # Get supplier name from first cell (logo alt text or text)
            supplier = _extract_supplier_name(cells[0])
            if not supplier:
                continue

            for col_idx, term in term_col_map.items():
                if col_idx >= len(cells):
                    continue

                cell = cells[col_idx]
                cell_text = cell.inner_text().strip()

                # Skip empty cells or dashes
                if not cell_text or cell_text == "-":
                    continue

                # Skip strikethrough rates -- invalid/expired
                if _is_strikethrough(cell):
                    log.info(f"Skipping strikethrough rate: {supplier} {term}mo = {cell_text}")
                    continue

                # Extract rate value
                rate_match = re.search(r'\$?(0\.\d{4,6})', cell_text)
                if not rate_match:
                    continue

                rate_val = float(rate_match.group(1))
                col_candidates[col_idx].append((rate_val, supplier))
                log.info(f"  {supplier} | {term}mo: ${rate_val:.5f}")

        # Find lowest rate per term
        for col_idx, term in term_col_map.items():
            candidates = col_candidates.get(col_idx, [])
            if candidates:
                min_rate, min_supplier = min(candidates, key=lambda x: x[0])
                rates[term] = {
                    "rate":     min_rate,
                    "supplier": min_supplier,
                    "display":  f"${min_rate:.5f}"
                }
                log.info(f"Best {term}mo: {min_supplier} @ ${min_rate:.5f}")

    except Exception as e:
        log.error(f"Rate scraping error: {e}", exc_info=True)

    return rates


def _extract_supplier_name(cell) -> Optional[str]:
    """Extract supplier name from first table cell -- text or image alt."""
    try:
        # Try direct text first
        text = cell.inner_text().strip()
        if text and text != "-":
            return text

        # Try image alt attribute
        img = cell.locator("img").first
        if img.is_visible():
            alt = img.get_attribute("alt") or ""
            if alt:
                return alt.strip()

        # Try aria-label
        label = cell.get_attribute("aria-label") or ""
        if label:
            return label.strip()

    except Exception:
        pass
    return None


def _is_strikethrough(cell) -> bool:
    """
    Check if a table cell has strikethrough styling.
    Indicates an invalid or expired rate -- should be skipped.
    """
    try:
        # Check inline style
        style = cell.get_attribute("style") or ""
        if "line-through" in style:
            return True

        # Check child element styles
        inner_html = cell.inner_html()
        if "line-through" in inner_html:
            return True

        # Check computed style via JavaScript
        has_strikethrough = cell.evaluate("""
            el => {
                const style = window.getComputedStyle(el);
                if (style.textDecoration.includes('line-through')) return true;
                // Also check child elements
                const children = el.querySelectorAll('*');
                for (const child of children) {
                    if (window.getComputedStyle(child).textDecoration.includes('line-through')) {
                        return true;
                    }
                }
                return false;
            }
        """)
        return bool(has_strikethrough)

    except Exception:
        return False


# ============================================================
# STEP 4: CREATE PROPOSAL AND DOWNLOAD PDF
# ============================================================
def create_and_download_proposal(page: Page, lead: dict):
    """
    Full proposal flow. Returns (pdf_path, rates_dict).
    Step 1: Select Prices -- click offer, Select All, deselect strikethrough
    Step 2: Customize -- Cover + Pricing + Supplier Info
    Step 3: Review -- Download PDF
    """
    log.info("Creating proposal...")
    rates = {}

    try:
        # Open proposal modal
        page.locator("button:has-text('Create Proposal')").first.click()
        time.sleep(3)

        # ---- Step 1: Select Prices ----
        page.locator("text=Offer1").first.click()
        time.sleep(3)
        log.info("Offer row clicked")

        # Click Select All
        try:
            sa = page.locator("button:has-text('Select All')").first
            if sa.is_visible():
                sa.click()
                time.sleep(2)
                log.info("Select All clicked")
        except Exception as e:
            log.warning(f"Select All: {e}")

        # Scrape rates from DevExtreme grid
        try:
            import re as _re
            time.sleep(2)

            rate_data = page.evaluate("""
                () => {
                    // Find the proposal modal rate grid
                    // Headers are TD.price-cell-wrapper, rates are SPAN elements
                    const grids = Array.from(document.querySelectorAll('.dx-widget.msc-grid'));
                    let targetGrid = null;
                    for (const g of grids) {
                        if (g.textContent.includes('12 Month')) {
                            targetGrid = g;
                            break;
                        }
                    }
                    // Fallback -- just use first msc-grid
                    if (!targetGrid && grids.length > 0) targetGrid = grids[grids.length - 1];
                    if (!targetGrid) return null;

                    // Get column headers
                    const headerCells = Array.from(targetGrid.querySelectorAll('td.price-cell-wrapper'));
                    const headers = headerCells.map(td => td.textContent.trim());

                    // Get data rows
                    const rowsView = targetGrid.querySelector('.dx-datagrid-rowsview');
                    if (!rowsView) return {headers: headers, rows: []};

                    const rows = Array.from(rowsView.querySelectorAll('tr.dx-row'));
                    const rowData = rows.map(row => {
                        const cells = Array.from(row.querySelectorAll('td'));
                        return cells.map(td => {
                            const spans = td.querySelectorAll('span');
                            let hasStrike = false;
                            spans.forEach(s => {
                                if (s.className && s.className.includes('line-through')) hasStrike = true;
                            });
                            // Get supplier name from image alt
                            const img = td.querySelector('img');
                            return {
                                text: td.textContent.trim(),
                                strike: hasStrike,
                                supplier: img ? img.alt : null
                            };
                        });
                    });
                    return {headers: headers, rows: rowData};
                }
            """)

            if rate_data and rate_data.get('headers'):
                all_values = rate_data['headers']
                log.info(f'Grid headers: {all_values[:10]}...')

                # Find term column positions
                term_cols = {}
                for idx, h in enumerate(all_values):
                    m = _re.search(r'(\d+)\s*Month', h)
                    if m:
                        term_cols[idx] = m.group(1)
                log.info(f'Term cols: {term_cols}')

                num_terms = len(term_cols)
                if num_terms > 0:
                    # Values after the headers are rate data in groups of num_terms
                    # Each group = one supplier row
                    rate_values = []
                    for v in all_values[num_terms:]:
                        m2 = _re.search(r'\$(0\.\d+)', v)
                        rate_values.append(float(m2.group(1)) if m2 else None)

                    # Group into rows of num_terms
                    term_list = list(term_cols.values())
                    col_mins = {t: [] for t in term_list}  # stores (rate, supplier) tuples

                    # Get supplier names from the proposal modal rate table
                    try:
                        supplier_imgs = page.evaluate("""
                            () => {
                                // Try modal grid first
                                const modalGrids = Array.from(document.querySelectorAll('.dx-widget.msc-grid'));
                                let grid = null;
                                for (const g of modalGrids) {
                                    if (g.textContent.includes('Select All') ||
                                        g.textContent.includes('12 Month')) {
                                        grid = g;
                                        break;
                                    }
                                }
                                if (!grid) grid = document;
                                const imgs = Array.from(grid.querySelectorAll('img'));
                                return imgs
                                    .map(img => img.alt || img.title || '')
                                    .filter(s => s.length > 2 && !s.includes('logo'));
                            }
                        """)
                    except Exception:
                        supplier_imgs = []
                    log.info(f'Supplier images found: {supplier_imgs}')

                    row_idx = 0
                    for i in range(0, len(rate_values), num_terms):
                        row_vals = rate_values[i:i+num_terms]
                        if not any(v for v in row_vals if v):
                            row_idx += 1
                            continue
                        supplier = supplier_imgs[row_idx] if row_idx < len(supplier_imgs) else 'Unknown'
                        for j, val in enumerate(row_vals):
                            if j < len(term_list) and val:
                                col_mins[term_list[j]].append((val, supplier))
                        row_idx += 1

                    for term, candidates in col_mins.items():
                        if candidates:
                            min_rate, min_supplier = min(candidates, key=lambda x: x[0])
                            rates[term] = {
                                'rate': min_rate,
                                'supplier': min_supplier if min_supplier else 'Best Available',
                                'display': f'${min_rate:.5f}'
                            }
                log.info(f'Rates scraped: {rates}')
        except Exception as e:
            log.warning(f'Rate scraping error: {e}')


        # Deselect strikethrough suppliers
        deselected = 0
        try:
            for row in page.locator("tbody tr").all():
                cells = row.locator("td").all()
                has_strike = any(_is_strikethrough(c) for c in cells[1:] if cells)
                if has_strike:
                    cb = row.locator("input[type='checkbox']").first
                    if cb.is_visible() and cb.is_checked():
                        cb.uncheck()
                        deselected += 1
        except Exception as e:
            log.warning(f"Deselect error: {e}")
        log.info(f"Deselected {deselected} strikethrough suppliers")

        # Next Step
        page.evaluate("""
            const btns = Array.from(document.querySelectorAll('button'));
            const btn = btns.find(b => b.textContent.includes('Next Step'));
            if (btn) btn.click();
        """)
        time.sleep(3)

        # ---- Step 2: Customize Proposal ----
        try:
            page.wait_for_selector("text=Customize Proposal", timeout=10000)
        except Exception:
            pass
        time.sleep(2)

        # Fill required contact fields using JavaScript
        # Fields use floating labels not placeholders
        biz = lead.get("businessName") or f"{lead.get('firstName','')} {lead.get('lastName','')}".strip()
        first = lead.get("firstName", "")
        last = lead.get("lastName", "")
        email = lead.get("email", "")

        time.sleep(1)

        # Fill by coordinates -- modal fields are at specific y positions
        # From debug: PDF Name at y~224, then Business/First/Last/Email at y~337
        # Use mouse click + keyboard type for Vue.js compatibility
        field_coords = [
            (99 + 303, 224 + 15, biz),    # PDF Name (center of field)
            (99 + 146, 337 + 15, biz),    # Business Name
            (412 + 146, 337 + 15, first), # First Name
            (726 + 146, 337 + 15, last),  # Last Name
            (1039 + 146, 337 + 15, email) # Email
        ]

        for x, y, val in field_coords:
            try:
                page.mouse.click(x, y)
                time.sleep(0.3)
                # Select all and replace
                page.keyboard.press("Meta+a")
                time.sleep(0.1)
                page.keyboard.type(val)
                time.sleep(0.2)
                page.keyboard.press("Tab")
                time.sleep(0.2)
            except Exception as e:
                log.warning(f"Field fill error at ({x},{y}): {e}")

        time.sleep(1)
        log.info("Contact fields filled")

        # Select pages -- Cover, Pricing, Supplier Information already checked
        # Just confirm they are selected
        pages_to_select = ["Cover", "Pricing", "Supplier Information"]
        try:
            for card in page.locator("[class*='page-card'], [class*='template-page'], [class*='proposal-page']").all():
                card_text = card.inner_text()
                should_select = any(p.lower() in card_text.lower() for p in pages_to_select)
                checkbox = card.locator("input[type='checkbox']").first
                if checkbox.is_visible():
                    if should_select and not checkbox.is_checked():
                        checkbox.check()
                        time.sleep(0.2)
                    elif not should_select and checkbox.is_checked():
                        checkbox.uncheck()
                        time.sleep(0.2)
        except Exception as e:
            log.warning(f"Page selection error: {e}")
        log.info("Proposal step 2: pages selected")

        page.evaluate("""
            const btns = Array.from(document.querySelectorAll('button'));
            const btn = btns.find(b => b.textContent.includes('Review Proposal'));
            if (btn) btn.click();
        """)
        time.sleep(8)

        # ---- Step 3: Review + Download ----
        try:
            page.wait_for_selector("text=Review Proposal", timeout=15000)
        except Exception:
            pass
        time.sleep(3)

        biz_name = (lead.get("businessName") or
                    f"{lead.get('firstName','')}_{lead.get('lastName','')}").strip()
        safe_name = re.sub(r"[^\w]", "", biz_name.replace(" ", "_"))
        date_str = datetime.now().strftime("%m%d%Y")
        filename = f"{safe_name}_Proposal_{date_str}.pdf"
        pdf_path = os.path.join(DOWNLOAD_DIR, filename)

        # Wait for review page to fully load
        time.sleep(5)
        try:
            visible_btns = page.evaluate("""
                Array.from(document.querySelectorAll('button')).filter(el => {
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                }).map(el => el.textContent.trim())
            """)
            log.info(f"Visible buttons on review page: {visible_btns}")
        except Exception:
            pass

        # Wait for review page to fully load
        time.sleep(5)
        visible_btns = page.evaluate("""
            Array.from(document.querySelectorAll('button')).filter(el => {
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
            }).map(el => el.textContent.trim())
        """)
        log.info(f"Visible buttons on review page: {visible_btns}")

        # Try direct download first
        try:
            with page.expect_download(timeout=45000) as dl_info:
                page.evaluate("""
                    const btns = Array.from(document.querySelectorAll('button'));
                    const btn = btns.find(b => b.textContent.includes('Download'));
                    if (btn) {
                        btn.removeAttribute('disabled');
                        btn.click();
                    }
                """)
            dl_info.value.save_as(pdf_path)
            log.info(f"PDF downloaded: {pdf_path}")
            return pdf_path, rates
        except Exception as e:
            log.warning(f"Direct download failed: {e}")

        # Try new tab approach
        try:
            with page.context.expect_page(timeout=15000) as new_page_info:
                page.evaluate("""
                    const btns = Array.from(document.querySelectorAll('button'));
                    const btn = btns.find(b => b.textContent.includes('Download'));
                    if (btn) btn.click();
                """)
            new_tab = new_page_info.value
            new_tab.wait_for_load_state("domcontentloaded")
            time.sleep(3)
            pdf_url = new_tab.url
            log.info(f"PDF in new tab: {pdf_url}")
            import urllib.request
            urllib.request.urlretrieve(pdf_url, pdf_path)
            new_tab.close()
            log.info(f"PDF saved from new tab: {pdf_path}")
            return pdf_path, rates
        except Exception as e:
            log.warning(f"New tab download failed: {e}")

        return None, rates

    except Exception as e:
        log.error(f"Proposal generation error: {e}", exc_info=True)
        return None, rates

def update_gmail_draft(
    draft_id:   str,
    rates:      dict,
    pdf_path:   str,
    lead:       dict,
    broker_fee: float,
):
    """
    Finds Gmail draft by ID.
    Replaces rate placeholders with real values.
    Attaches PDF proposal.
    Saves as draft -- DOES NOT SEND.
    """
    log.info(f"Updating Gmail draft {draft_id}...")

    service = _get_gmail_service()
    if not service:
        log.error("Gmail service unavailable -- draft not updated")
        return

    try:
        # Fetch existing draft
        draft   = service.users().drafts().get(userId="me", id=draft_id, format="full").execute()
        message = draft.get("message", {})
        payload = message.get("payload", {})

        # Extract current body and subject
        body    = _extract_body(payload)
        subject = _extract_subject(payload)
        to      = lead.get("email", "")

        # Fill in rate placeholders
        body = _fill_rate_placeholders(body, rates)

        # Replace supplier count placeholder
        body = body.replace("[SUPPLIER_COUNT]", str(len(rates)))

        # Remove the action required line -- rates are now filled
        body = re.sub(r'\[ACTION REQUIRED:.*?\]\n?', '', body, flags=re.IGNORECASE)

        # Build new MIME message with PDF attached
        raw = _build_mime_message(to=to, subject=subject, body=body, pdf_path=pdf_path)

        # Update draft (not send)
        service.users().drafts().update(
            userId="me",
            id=draft_id,
            body={"message": {"raw": raw}}
        ).execute()

        log.info("Gmail draft updated successfully -- DRAFT ONLY, not sent")

    except Exception as e:
        log.error(f"Gmail draft update error: {e}", exc_info=True)


def _fill_rate_placeholders(body: str, rates: dict) -> str:
    """
    Replace [RATE_12MO]/[SUPPLIER_12MO] placeholders with real values.
    Also rebuilds the BEST AVAILABLE RATES block cleanly.
    """
    term_label_map = {
        "12": ("12MO",  "12 Months"),
        "18": ("18MO",  "18 Months"),
        "24": ("24MO",  "24 Months"),
        "36": ("36MO",  "36 Months"),
        "48": ("48MO",  "48 Months"),
        "60": ("60MO",  "60 Months"),
    }

    # Replace individual placeholders
    for term, data in rates.items():
        if term not in term_label_map:
            continue
        placeholder_key = term_label_map[term][0]
        body = body.replace(f"[RATE_{placeholder_key}]",     data["display"])
        body = body.replace(f"[SUPPLIER_{placeholder_key}]", data["supplier"])

    # Rebuild the entire BEST AVAILABLE RATES block
    rate_lines = []
    for term in TERM_LENGTHS:
        if term in rates:
            label = term_label_map[term][1]
            d     = rates[term]
            rate_lines.append(f"   {label}: {d['display']}/kWh -- {d['supplier']}")

    if rate_lines:
        new_block = "BEST AVAILABLE RATES\n" + "\n".join(rate_lines)
        body = re.sub(
            r'BEST AVAILABLE RATES\n(?:.*\n)*?(?=\n[^\s]|\Z)',
            new_block + "\n",
            body,
            flags=re.MULTILINE
        )

    return body


def _flag_draft_for_manual(draft_id: str, lead: dict, reason: str):
    """
    Update draft with a manual handling flag when lead is outside workstream.
    Used for accounts > 1M kWh/year.
    """
    service = _get_gmail_service()
    if not service:
        return

    try:
        draft   = service.users().drafts().get(userId="me", id=draft_id, format="full").execute()
        payload = draft.get("message", {}).get("payload", {})
        body    = _extract_body(payload)
        subject = _extract_subject(payload)
        to      = lead.get("email", "")

        flag_notice = (
            f"[LARGE ACCOUNT -- MANUAL QUOTE REQUIRED]\n"
            f"Reason: {reason}\n"
            f"This account exceeds the automated workstream limit.\n"
            f"Please run a custom quote manually in My Service Cloud.\n\n"
        )
        body = flag_notice + body

        raw = _build_mime_message(to=to, subject=subject, body=body, pdf_path=None)
        service.users().drafts().update(
            userId="me",
            id=draft_id,
            body={"message": {"raw": raw}}
        ).execute()
        log.info(f"Draft flagged for manual handling: {reason}")

    except Exception as e:
        log.error(f"Flag draft error: {e}", exc_info=True)


# ============================================================
# GMAIL HELPERS
# ============================================================
def _extract_body(payload: dict) -> str:
    """Extract plain text body from Gmail message payload."""
    def decode(data):
        return base64.urlsafe_b64decode(data + "==").decode("utf-8", errors="replace")

    mime_type = payload.get("mimeType", "")

    if mime_type == "text/plain":
        data = payload.get("body", {}).get("data", "")
        return decode(data) if data else ""

    for part in payload.get("parts", []):
        if part.get("mimeType") == "text/plain":
            data = part.get("body", {}).get("data", "")
            return decode(data) if data else ""

    return ""


def _extract_subject(payload: dict) -> str:
    """Extract subject line from Gmail message headers."""
    for h in payload.get("headers", []):
        if h.get("name", "").lower() == "subject":
            return h.get("value", "Energy Pricing")
    return "Energy Pricing"


def _build_mime_message(to: str, subject: str, body: str, pdf_path: Optional[str]) -> str:
    """Build a MIME email with optional PDF attachment. Returns base64 encoded raw string."""
    msg = email.mime.multipart.MIMEMultipart()
    msg["To"]      = to
    msg["Subject"] = subject
    msg.attach(email.mime.text.MIMEText(body, "plain"))

    if pdf_path and os.path.exists(pdf_path):
        with open(pdf_path, "rb") as f:
            pdf_data = f.read()
        attachment = email.mime.base.MIMEBase("application", "pdf")
        attachment.set_payload(pdf_data)
        email.encoders.encode_base64(attachment)
        attachment.add_header(
            "Content-Disposition",
            f'attachment; filename="{os.path.basename(pdf_path)}"'
        )
        msg.attach(attachment)
        log.info(f"PDF attached: {os.path.basename(pdf_path)}")

    return base64.urlsafe_b64encode(msg.as_bytes()).decode()


def _get_gmail_service():
    """Authenticate and return Gmail API service object."""
    creds = None

    if os.path.exists(GMAIL_TOKEN_PATH):
        with open(GMAIL_TOKEN_PATH, "rb") as f:
            creds = pickle.load(f)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not os.path.exists(GMAIL_CREDS_PATH):
                log.error(f"Gmail credentials not found: {GMAIL_CREDS_PATH}")
                return None
            flow  = InstalledAppFlow.from_client_secrets_file(GMAIL_CREDS_PATH, GMAIL_SCOPES)
            creds = flow.run_local_server(port=0)
        with open(GMAIL_TOKEN_PATH, "wb") as f:
            pickle.dump(creds, f)

    return build("gmail", "v1", credentials=creds)


# ============================================================
# UTILITIES
# ============================================================
def _parse_kwh(raw) -> int:
    """Parse kWh usage string to integer. Returns 0 if unparseable."""
    if not raw:
        return 0
    try:
        return int(re.sub(r'[^\d]', '', str(raw)))
    except ValueError:
        return 0


def _get_start_month() -> str:
    """Return first day of next month in MM/YYYY format for the wizard."""
    today     = datetime.now()
    first_next = (today.replace(day=1) + timedelta(days=32)).replace(day=1)
    return first_next.strftime("%m/%Y")


# ============================================================
# GOOGLE APPS SCRIPT INTEGRATION SNIPPET
# Add this to your Phase 1 script
# ============================================================
APPS_SCRIPT_SNIPPET = """
// ============================================================
// ADD TO PHASE 1 GOOGLE APPS SCRIPT
// Paste this function, then call it after GmailApp.createDraft()
// ============================================================

function callPhase3(leadData, classification, draft) {
  // Only call Phase 3 if the lead is quotable
  if (!classification.canQuote) {
    Logger.log("Phase 3 skipped -- canQuote is false");
    return;
  }

  var payload = JSON.stringify({
    leadData:      leadData,
    classification: classification,
    gmailDraftId:  draft.getId()
  });

  try {
    var response = UrlFetchApp.fetch("YOUR_RAILWAY_URL/process-lead", {
      method:           "post",
      contentType:      "application/json",
      payload:          payload,
      muteHttpExceptions: true
    });
    Logger.log("Phase 3 response: " + response.getContentText());
  } catch(err) {
    Logger.log("Phase 3 webhook error: " + err.toString());
  }
}

// MODIFY checkNewLeads() -- replace the GmailApp.createDraft() line:
//
// BEFORE:
//   GmailApp.createDraft(leadData.email, buildSubjectLine(...), draftBody);
//
// AFTER:
//   var draft = GmailApp.createDraft(leadData.email, buildSubjectLine(...), draftBody);
//   callPhase3(leadData, classification, draft);
// ============================================================
"""


# ============================================================
# LOCAL TEST
# ============================================================
def test_with_stock_and_barrell():
    """
    Test run using Stock and Barrell from your screenshots.
    Run with: python energybrokertx_phase3_v2.py test
    """
    test_lead = {
        "firstName":      "John",
        "lastName":       "Smith",
        "email":          "john@stockandbarrelldallas.com",
        "phone":          "(214) 888-0150",
        "zipCode":        "75208",
        "businessName":   "Stock and Barrell",
        "serviceAddress": "316 W Davis St",
        "kwhUsage":       "21000"
    }
    test_classification = {
        "type":              "commercial",
        "confidence":        "high",
        "tdu":               "Oncor",
        "isChurch":          False,
        "taxExemptEligible": False,
        "canQuote":          True
    }

    log.info("=== LOCAL TEST: Stock and Barrell ===")
    log.info(f"Broker fee for 21,000 kWh: ${get_broker_fee(21000)}/kWh")

    result = run_phase3(test_lead, test_classification, draft_id=None)
    log.info(f"Test result:\n{json.dumps(result, indent=2)}")
    return result


# ============================================================
# REQUIREMENTS.TXT
# ============================================================
REQUIREMENTS = """
flask>=3.0.0
playwright>=1.40.0
google-auth>=2.0.0
google-auth-oauthlib>=1.0.0
google-auth-httplib2>=0.1.0
google-api-python-client>=2.0.0
"""

# ============================================================
# RAILWAY DEPLOYMENT CHECKLIST
# ============================================================
DEPLOYMENT_CHECKLIST = """
RAILWAY DEPLOYMENT CHECKLIST
==============================

1. ENVIRONMENT VARIABLES (set in Railway dashboard)
   MSC_EMAIL=your_myservicecloud_email
   MSC_PASSWORD=your_myservicecloud_password
   PORT=5000

2. FILES TO DEPLOY
   energybrokertx_phase3_v2.py   -- this file
   requirements.txt               -- paste REQUIREMENTS above
   Procfile                       -- contains: web: python energybrokertx_phase3_v2.py

3. GMAIL OAUTH SETUP
   a. Go to Google Cloud Console -> Create project
   b. Enable Gmail API
   c. Create OAuth 2.0 credentials -> Desktop app
   d. Download as gmail_credentials.json
   e. Run locally once: python energybrokertx_phase3_v2.py test
      (opens browser for Gmail auth, creates gmail_token.pickle)
   f. Upload gmail_token.pickle to Railway as a persistent file

4. PLAYWRIGHT ON RAILWAY
   Add to nixpacks.toml:
   [phases.setup]
   nixPkgs = ["chromium"]
   cmds = ["playwright install chromium"]

5. UPDATE PHASE 1 GOOGLE APPS SCRIPT
   a. Paste the APPS_SCRIPT_SNIPPET (printed below) into your script
   b. Replace YOUR_RAILWAY_URL with your Railway deployment URL
   c. Modify checkNewLeads() as shown in the snippet comments

6. TEST
   a. Local: python energybrokertx_phase3_v2.py test
   b. Webhook: curl -X POST https://your-app.railway.app/process-lead
      -H "Content-Type: application/json"
      -d '{"leadData":{...},"classification":{...},"gmailDraftId":"..."}'

7. ADJUST BROKER FEES ANYTIME
   Edit BROKER_FEES list near top of this file -- no other changes needed
"""


# ============================================================
# ENTRY POINT
# ============================================================
if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1 and sys.argv[1] == "test":
        print("\n" + "="*50)
        print("RUNNING LOCAL TEST")
        print("="*50 + "\n")
        if not MSC_EMAIL or not MSC_PASSWORD:
            print("ERROR: Set MSC_EMAIL and MSC_PASSWORD environment variables first")
            print("  export MSC_EMAIL=your@email.com")
            print("  export MSC_PASSWORD=yourpassword")
            sys.exit(1)
        test_with_stock_and_barrell()

    else:
        print(DEPLOYMENT_CHECKLIST)
        print("\n" + "="*50)
        print("GOOGLE APPS SCRIPT SNIPPET TO ADD TO PHASE 1:")
        print("="*50)
        print(APPS_SCRIPT_SNIPPET)
        print("="*50)
        print(f"\nStarting Flask server on port {os.environ.get('PORT', 5000)}...")
        print("Endpoints:")
        print("  GET  /health          -- status check")
        print("  POST /process-lead    -- process a lead from Phase 1")
        print()

        port = int(os.environ.get("PORT", 5000))
        app.run(host="0.0.0.0", port=port, debug=False)
