import base64
import html
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET

from monitor_utils import CheckOutcome, MonitorError, fetch_with_retries


DEFAULT_CONTENT_BASE_URL = "https://www.bclaws.gov.bc.ca/civix/content/oic/oic_cur"
DEFAULT_DOCUMENT_BASE_URL = "https://www.bclaws.gov.bc.ca/civix/document/id/oic/oic_cur"
DEFAULT_GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"
DEFAULT_FALLBACK_MODELS = (
    "gemini-flash-latest",
    "gemini-3.6-flash",
    "gemini-flash-lite-latest",
)
DEFAULT_RECENT_BATCHES = 2
DEFAULT_MAX_STORED_IDS = 1000
DEFAULT_MAX_PDFS_PER_RUN = 30
DEFAULT_REQUEST_DELAY_SECONDS = 4.0
MAX_INLINE_PDF_BYTES = 18 * 1024 * 1024

YEAR_RE = re.compile(r"^\d{4}$")
BATCH_RANGE_RE = re.compile(r"^(\d+)-(\d+)$")
CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)

SUMMARY_PROMPT = (
    "You are analyzing an official Province of British Columbia Order in Council PDF. "
    "Extract the details accurately and return ONLY a JSON object with these exact keys:\n"
    '  "oic_number": string (e.g. "464"),\n'
    '  "approved_date": string (e.g. "December 14, 2026"),\n'
    '  "ministry_or_authority": string (recommending ministry/agency and/or statutory '
    'authority under "Act and section", e.g. "Ministry of Finance — Public Service Act, s. 15"),\n'
    '  "summary": string (2 to 3 clear, plain-language sentences summarizing what the '
    "Order does, naming specific appointees and roles, statutes/regulations amended or "
    "brought into force, funding/land authorizations, or rescissions).\n"
    "Do not use markdown formatting inside values."
)


def parse_civix_index_xml(xml_text, context_label="Civix XML"):
    """Parse a BC Laws Civix directory or batch XML listing into dirs and documents."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise MonitorError(f"Failed to parse {context_label}: {exc}", exit_code=3) from exc

    dirs = []
    for elem in root.findall("dir"):
        visible = (elem.findtext("CIVIX_DOCUMENT_VISIBLE") or "true").strip().lower()
        if visible == "false":
            continue
        doc_id = (elem.findtext("CIVIX_DOCUMENT_ID") or "").strip()
        title = (elem.findtext("CIVIX_DOCUMENT_TITLE") or "").strip()
        order_raw = (elem.findtext("CIVIX_DOCUMENT_ORDER") or "").strip()
        if doc_id and title:
            dirs.append(
                {
                    "id": doc_id,
                    "title": title,
                    "order": int(order_raw) if order_raw.isdigit() else 0,
                }
            )

    documents = []
    for elem in root.findall("document"):
        visible = (elem.findtext("CIVIX_DOCUMENT_VISIBLE") or "true").strip().lower()
        if visible == "false":
            continue
        doc_id = (elem.findtext("CIVIX_DOCUMENT_ID") or "").strip()
        title = (elem.findtext("CIVIX_DOCUMENT_TITLE") or doc_id).strip()
        order_raw = (elem.findtext("CIVIX_DOCUMENT_ORDER") or "").strip()
        ext = (elem.findtext("CIVIX_DOCUMENT_EXT") or "").strip().lower()
        if not doc_id:
            continue
        order_num = int(order_raw) if order_raw.isdigit() else _infer_order_number(title, doc_id)
        documents.append(
            {
                "id": doc_id,
                "title": title,
                "order": order_num,
                "ext": ext,
            }
        )

    return dirs, documents


def _infer_order_number(title, doc_id):
    """Extract numeric OIC number from title (e.g. '0464-2026') or ID ('0464_2026')."""
    for candidate in (title, doc_id):
        match = re.match(r"^0*(\d+)", candidate or "")
        if match:
            return int(match.group(1))
    return 0


def crawl_recent_oics(content_base_url, document_base_url, recent_batches=DEFAULT_RECENT_BATCHES):
    """Fetch the newest OIC documents across the latest N numeric batch folders."""
    base = content_base_url.rstrip("/")
    doc_base = document_base_url.rstrip("/")

    root_resp = fetch_with_retries(f"{base}/", timeout=60)
    year_dirs, _ = parse_civix_index_xml(root_resp.text, "BC Laws OIC root index")
    valid_years = [d for d in year_dirs if YEAR_RE.match(d["title"])]
    if not valid_years:
        raise MonitorError("No year directories found in BC Laws OIC index.", exit_code=3)

    valid_years.sort(key=lambda d: int(d["title"]), reverse=True)

    selected_batches = []
    for year_dir in valid_years:
        if len(selected_batches) >= recent_batches:
            break
        year_title = year_dir["title"]
        year_id = year_dir["id"]
        year_resp = fetch_with_retries(f"{base}/{year_id}/", timeout=60)
        sub_dirs, _ = parse_civix_index_xml(
            year_resp.text, f"BC Laws OIC year {year_title}"
        )

        numeric_batches = []
        for sub in sub_dirs:
            match = BATCH_RANGE_RE.match(sub["title"])
            if match:
                numeric_batches.append(
                    (int(match.group(1)), int(match.group(2)), sub)
                )

        numeric_batches.sort(key=lambda item: (item[0], item[1]), reverse=True)
        for _, _, batch_dir in numeric_batches:
            selected_batches.append((year_title, year_id, batch_dir))
            if len(selected_batches) >= recent_batches:
                break

    if not selected_batches:
        raise MonitorError("No numeric OIC batch directories found in BC Laws.", exit_code=3)

    all_oics = []
    seen_ids = set()
    for year_title, year_id, batch_dir in selected_batches:
        batch_id = batch_dir["id"]
        batch_title = batch_dir["title"]
        print(f"Fetching BC OIC batch {year_title} / {batch_title}...")
        batch_resp = fetch_with_retries(f"{base}/{year_id}/{batch_id}/", timeout=60)
        _, docs = parse_civix_index_xml(
            batch_resp.text, f"BC Laws OIC batch {year_title}/{batch_title}"
        )
        print(f"Found {len(docs)} OIC documents in {year_title} / {batch_title}.")
        for doc in docs:
            doc_id = doc["id"]
            if doc_id in seen_ids:
                continue
            seen_ids.add(doc_id)
            all_oics.append(
                {
                    "id": doc_id,
                    "title": doc["title"],
                    "year": int(year_title),
                    "order": doc["order"],
                    "sort_key": f"{int(year_title):04d}-{doc['order']:04d}",
                    "pdf_url": f"{doc_base}/{doc_id}",
                    "batch_url": f"{base}/{year_id}/{batch_id}/?xsl=/templates/browse.xsl",
                }
            )

    if not all_oics:
        raise MonitorError("0 OIC documents found across recent BC Laws batches.", exit_code=3)

    return all_oics


def prune_oic_map(updated_oics, current_oics, max_total=DEFAULT_MAX_STORED_IDS):
    """Retain all currently crawled OIC IDs plus newest historical IDs up to max_total."""
    if len(updated_oics) <= max_total:
        return updated_oics

    pruned = {oid: updated_oics[oid] for oid in current_oics if oid in updated_oics}
    remaining_slots = max(0, max_total - len(pruned))
    if remaining_slots > 0:
        historical_keys = [oid for oid in updated_oics if oid not in current_oics]
        historical_keys.sort(key=lambda k: (updated_oics[k], k), reverse=True)
        for oid in historical_keys[:remaining_slots]:
            pruned[oid] = updated_oics[oid]
    return pruned


def _parse_gemini_summary_response(resp_json, fallback_number):
    """Extract and normalize the structured OIC summary dict from Gemini response JSON."""
    candidates = resp_json.get("candidates") or []
    if not candidates:
        block_reason = (resp_json.get("promptFeedback") or {}).get("blockReason")
        return {
            "oic_number": str(fallback_number),
            "approved_date": "See PDF",
            "ministry_or_authority": "See PDF",
            "summary": (
                f"Automated summary unavailable (model response blocked: {block_reason}). "
                "Please open the official PDF for details."
                if block_reason
                else "Automated summary unavailable (empty model response). Please open the official PDF."
            ),
        }

    parts = (candidates[0].get("content") or {}).get("parts") or []
    text_chunks = [
        p.get("text", "")
        for p in parts
        if isinstance(p, dict) and not p.get("thought") and p.get("text")
    ]
    raw_text = "\n".join(text_chunks).strip()
    if not raw_text:
        return {
            "oic_number": str(fallback_number),
            "approved_date": "See PDF",
            "ministry_or_authority": "See PDF",
            "summary": "Automated summary unavailable (no text returned). Please open the official PDF.",
        }

    cleaned = CODE_FENCE_RE.sub("", raw_text).strip()
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return {
                "oic_number": str(parsed.get("oic_number") or fallback_number).strip(),
                "approved_date": str(parsed.get("approved_date") or "See PDF").strip(),
                "ministry_or_authority": str(
                    parsed.get("ministry_or_authority") or "See PDF"
                ).strip(),
                "summary": str(
                    parsed.get("summary")
                    or "No summary text returned. Please open the official PDF."
                ).strip(),
            }
    except ValueError:
        pass

    return {
        "oic_number": str(fallback_number),
        "approved_date": "See PDF",
        "ministry_or_authority": "See PDF",
        "summary": " ".join(cleaned.split()),
    }


def summarize_oic_pdf(
    pdf_bytes,
    oic_item,
    api_key,
    models,
    api_base=DEFAULT_GEMINI_API_BASE,
    timeout=90,
    max_retries_per_model=3,
):
    """Send an OIC PDF to Google AI Studio Gemini API and return structured summary fields."""
    import requests

    fallback_number = oic_item.get("order") or oic_item.get("title", "")
    if len(pdf_bytes) > MAX_INLINE_PDF_BYTES:
        size_mb = len(pdf_bytes) / (1024 * 1024)
        return {
            "oic_number": str(fallback_number),
            "approved_date": "See PDF",
            "ministry_or_authority": "See PDF",
            "summary": (
                f"PDF is {size_mb:.1f} MB (exceeds inline summarization limit). "
                "Please open the official PDF directly."
            ),
        }

    payload = {
        "contents": [
            {
                "parts": [
                    {"text": SUMMARY_PROMPT},
                    {
                        "inline_data": {
                            "mime_type": "application/pdf",
                            "data": base64.b64encode(pdf_bytes).decode("ascii"),
                        }
                    },
                ]
            }
        ],
        "generationConfig": {
            "temperature": 0.2,
            "responseMimeType": "application/json",
        },
    }
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key,
    }

    last_error = None
    base = api_base.rstrip("/")

    for model in models:
        endpoint = f"{base}/{model}:generateContent"
        for attempt in range(1, max_retries_per_model + 1):
            try:
                resp = requests.post(
                    endpoint, headers=headers, json=payload, timeout=timeout
                )
            except Exception as exc:
                last_error = f"{model} request failed: {exc}"
                print(
                    f"Warning: Gemini request error for {oic_item['id']} ({model}, attempt {attempt}): {exc}",
                    file=sys.stderr,
                )
                if attempt < max_retries_per_model:
                    time.sleep(5 * attempt)
                continue

            if resp.status_code == 200:
                try:
                    resp_json = resp.json()
                except Exception as exc:
                    raise MonitorError(
                        f"Invalid JSON from Gemini API for {oic_item['id']}: {exc}",
                        exit_code=4,
                    ) from exc
                return _parse_gemini_summary_response(resp_json, fallback_number)

            if resp.status_code in (401, 403):
                raise MonitorError(
                    f"Gemini API authentication failed (HTTP {resp.status_code}). "
                    "Verify the GEMINI_API_KEY secret.",
                    exit_code=4,
                )

            if resp.status_code == 404:
                last_error = f"Model '{model}' not found (HTTP 404)"
                print(
                    f"Warning: {last_error}; trying fallback model if available.",
                    file=sys.stderr,
                )
                break

            if resp.status_code in (429, 500, 502, 503, 504):
                last_error = f"Gemini API HTTP {resp.status_code} on {model}"
                retry_after = resp.headers.get("Retry-After", "")
                wait_seconds = (
                    int(retry_after)
                    if retry_after.isdigit()
                    else 10 * attempt
                )
                print(
                    f"Warning: {last_error} for {oic_item['id']} (attempt {attempt}/{max_retries_per_model}). "
                    f"Waiting {wait_seconds}s...",
                    file=sys.stderr,
                )
                if attempt < max_retries_per_model:
                    time.sleep(wait_seconds)
                continue

            snippet = (resp.text or "")[:200].replace("\n", " ")
            raise MonitorError(
                f"Gemini API error (HTTP {resp.status_code}) on {model} for {oic_item['id']}: {snippet}",
                exit_code=4,
            )

    raise MonitorError(
        f"Failed to summarize OIC {oic_item['id']} via Gemini API ({last_error}).",
        exit_code=4,
    )


def fetch_oic_pdf_bytes(pdf_url):
    """Download an OIC PDF and verify it has a valid %PDF header."""
    resp = fetch_with_retries(pdf_url, timeout=60)
    content = resp.content
    if not content or not content.lstrip().startswith(b"%PDF"):
        raise MonitorError(
            f"Expected PDF content from {pdf_url}, but received non-PDF response.",
            exit_code=4,
        )
    return content


def run(config):
    """Monitor BC Laws for newly posted Orders in Council and summarize PDFs with Gemini."""
    live_url = config["url"]
    content_base_url = config.get("content_base_url", DEFAULT_CONTENT_BASE_URL)
    document_base_url = config.get("document_base_url", DEFAULT_DOCUMENT_BASE_URL)
    state_file = config["state_file"]
    name = config["name"]
    recent_batches = int(config.get("recent_batches", DEFAULT_RECENT_BATCHES))
    max_stored_ids = int(config.get("max_stored_ids", DEFAULT_MAX_STORED_IDS))
    max_pdfs_per_run = int(config.get("max_pdfs_per_run", DEFAULT_MAX_PDFS_PER_RUN))
    request_delay = float(
        config.get("request_delay_seconds", DEFAULT_REQUEST_DELAY_SECONDS)
    )
    primary_model = config.get("gemini_model", DEFAULT_GEMINI_MODEL)
    fallback_models = list(
        config.get("gemini_fallback_models", DEFAULT_FALLBACK_MODELS)
    )
    models = [primary_model] + [m for m in fallback_models if m != primary_model]
    subject_prefix = config.get("email_subject_prefix", "B.C. Orders in Council Digest")
    link_label = config.get("email_link_label", "B.C. Orders in Council Archive")

    is_initial_run = not os.path.exists(state_file)
    old_oics = {}

    if not is_initial_run:
        try:
            with open(state_file, "r", encoding="utf-8") as f:
                state_data = json.load(f)
            if not isinstance(state_data, dict) or not isinstance(
                state_data.get("oics"), dict
            ):
                raise ValueError("Missing or invalid 'oics' dictionary.")
            old_oics = state_data["oics"]
        except Exception as exc:
            raise MonitorError(
                f"Failed to load {state_file}: {exc}", exit_code=3
            ) from exc

    crawled_oics = crawl_recent_oics(
        content_base_url=content_base_url,
        document_base_url=document_base_url,
        recent_batches=recent_batches,
    )

    current_oics = {}
    new_items = []
    for item in crawled_oics:
        oid = item["id"]
        current_oics[oid] = item["sort_key"]
        if not is_initial_run and oid not in old_oics:
            new_items.append(item)

    if is_initial_run:
        print(f"Initial run: saving {len(current_oics)} baseline OIC IDs to {state_file}.")
        with open(state_file, "w", encoding="utf-8") as f:
            json.dump({"oics": current_oics}, f, indent=2, sort_keys=True)
        return CheckOutcome(
            changed=False,
            summary="Initial baseline saved",
            email_subject=f"{subject_prefix}: Baseline Initialized",
            email_html="",
            log_note=f"Baseline initialized ({len(current_oics)} OICs)",
            initial_baseline=True,
        )

    if not new_items:
        print(f"No new Orders in Council detected for {name}.")
        return CheckOutcome(
            changed=False,
            summary="No changes detected",
            email_subject=f"{subject_prefix}: No Changes",
            email_html="",
            log_note=f"No changes ({len(current_oics)} checked, {len(old_oics)} tracked)",
        )

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise MonitorError(
            f"Detected {len(new_items)} new OIC(s), but GEMINI_API_KEY is not configured.",
            exit_code=3,
        )

    new_items.sort(key=lambda item: (item["year"], item["order"], item["id"]))
    print(f"Detected {len(new_items)} new Order(s) in Council! Summarizing PDFs...")

    html_cards = []
    for idx, item in enumerate(new_items):
        title_escaped = html.escape(item["title"], quote=True)
        pdf_url_escaped = html.escape(item["pdf_url"], quote=True)
        batch_url_escaped = html.escape(item["batch_url"], quote=True)

        if idx >= max_pdfs_per_run:
            html_cards.append(
                f"""
            <div style="margin-bottom: 20px; border-left: 4px solid #003366; padding-left: 15px;">
                <h4 style="margin: 0 0 5px 0; color: #003366;">
                    <a href="{pdf_url_escaped}" style="text-decoration: underline; color: #003366;">Order in Council {title_escaped}</a>
                </h4>
                <p style="margin: 5px 0 0 0; line-height: 1.4; color: #555;">
                    Summary omitted (daily run exceeded {max_pdfs_per_run}-PDF cap).
                    <a href="{pdf_url_escaped}">Open Official PDF</a> |
                    <a href="{batch_url_escaped}">Browse Batch</a>
                </p>
            </div>
            """
            )
            continue

        if idx > 0 and request_delay > 0:
            time.sleep(request_delay)

        print(f"Downloading and summarizing OIC {item['title']} ({idx + 1}/{len(new_items)})...")
        pdf_bytes = fetch_oic_pdf_bytes(item["pdf_url"])
        info = summarize_oic_pdf(
            pdf_bytes=pdf_bytes,
            oic_item=item,
            api_key=api_key,
            models=models,
        )

        approved_escaped = html.escape(info["approved_date"], quote=True)
        authority_escaped = html.escape(info["ministry_or_authority"], quote=True)
        summary_escaped = html.escape(info["summary"], quote=True)

        html_cards.append(
            f"""
            <div style="margin-bottom: 20px; border-left: 4px solid #003366; padding-left: 15px;">
                <h4 style="margin: 0 0 5px 0; color: #003366;">
                    <a href="{pdf_url_escaped}" style="text-decoration: underline; color: #003366;">Order in Council {title_escaped}</a>
                </h4>
                <p style="margin: 0 0 6px 0; font-size: 0.9em; color: #555;">
                    <strong>Approved:</strong> {approved_escaped} |
                    <strong>Ministry / Authority:</strong> {authority_escaped} |
                    <a href="{pdf_url_escaped}" style="color: #003366;">Official PDF</a>
                </p>
                <p style="margin: 5px 0 0 0; line-height: 1.45; color: #222;">{summary_escaped}</p>
            </div>
            """
        )

    updated_oics = old_oics.copy()
    updated_oics.update(current_oics)
    updated_oics = prune_oic_map(updated_oics, current_oics, max_total=max_stored_ids)

    with open(state_file, "w", encoding="utf-8") as f:
        json.dump({"oics": updated_oics}, f, indent=2, sort_keys=True)

    summary = f"{len(new_items)} New Order(s) in Council"
    email_html = (
        "<h3>B.C. Orders in Council — Daily Summary</h3>"
        f"<p>The following <strong>{len(new_items)}</strong> new Order(s) in Council were posted to BC Laws:</p>"
        '<hr style="border: 0; border-top: 1px solid #ccc; margin: 15px 0;"/>'
        f"<div>{''.join(html_cards)}</div>"
        '<hr style="border: 0; border-top: 1px solid #ccc; margin: 15px 0;"/>'
        f'<p style="font-size: 0.9em; color: #555;">Summaries generated via Gemini from official BC Laws PDFs. '
        f'Browse all Orders in Council: <a href="{html.escape(live_url, quote=True)}">{html.escape(link_label)}</a></p>'
    )

    return CheckOutcome(
        changed=True,
        summary=summary,
        email_subject=f"{subject_prefix}: {summary}",
        email_html=email_html,
        log_note=summary,
    )
