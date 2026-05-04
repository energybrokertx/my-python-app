import pickle
import base64
import os
import re
import email.mime.multipart
import email.mime.text
import email.mime.base
import email.encoders
from google.auth.transport.requests import Request
from googleapiclient.discovery import build

with open("gmail_token.pickle", "rb") as f:
    creds = pickle.load(f)
if creds.expired and creds.refresh_token:
    creds.refresh(Request())

service = build("gmail", "v1", credentials=creds)

DRAFT_ID = "r2363889895838513097"
PDF_PATH = "/var/folders/pd/6hrgv9vs5bn6rjqq4z0j1pm40000gn/T/Stock_and_Barrell_Proposal_05042026.pdf"

rates = {
    "12": {"display": "$0.06980", "supplier": "Best Available"},
    "18": {"display": "$0.07351", "supplier": "Best Available"},
    "24": {"display": "$0.07100", "supplier": "Best Available"},
    "36": {"display": "$0.07191", "supplier": "Best Available"},
    "48": {"display": "$0.07244", "supplier": "Best Available"},
    "60": {"display": "$0.07508", "supplier": "Best Available"},
}

draft = service.users().drafts().get(userId="me", id=DRAFT_ID, format="full").execute()
payload = draft.get("message", {}).get("payload", {})

def decode(data):
    return base64.urlsafe_b64decode(data + "==").decode("utf-8", errors="replace")

def get_body(payload):
    if payload.get("mimeType") == "text/plain":
        data = payload.get("body", {}).get("data", "")
        return decode(data) if data else ""
    for part in payload.get("parts", []):
        if part.get("mimeType") == "text/plain":
            data = part.get("body", {}).get("data", "")
            return decode(data) if data else ""
    return ""

def get_header(payload, name):
    for h in payload.get("headers", []):
        if h.get("name", "").lower() == name.lower():
            return h.get("value", "")
    return ""

body = get_body(payload)
subject = get_header(payload, "subject")
to = get_header(payload, "to")

print(f"Draft: '{subject}' -> {to}")
print(f"Body preview:\n{body[:300]}\n")

term_map = {
    "12": "12MO", "18": "18MO", "24": "24MO",
    "36": "36MO", "48": "48MO", "60": "60MO"
}

for term, data in rates.items():
    pk = term_map[term]
    body = body.replace(f"[RATE_{pk}]", data["display"])
    body = body.replace(f"[SUPPLIER_{pk}]", data["supplier"])

body = body.replace("[SUPPLIER_COUNT]", "14")
body = re.sub(r'\[ACTION REQUIRED:.*?\]\n?', '', body, flags=re.IGNORECASE)

print(f"Body after replacement:\n{body[:300]}\n")

msg = email.mime.multipart.MIMEMultipart()
msg["To"] = to
msg["Subject"] = subject
msg.attach(email.mime.text.MIMEText(body, "plain"))

if os.path.exists(PDF_PATH):
    with open(PDF_PATH, "rb") as f:
        pdf_data = f.read()
    att = email.mime.base.MIMEBase("application", "pdf")
    att.set_payload(pdf_data)
    email.encoders.encode_base64(att)
    att.add_header("Content-Disposition", 'attachment; filename="Stock_and_Barrell_Proposal.pdf"')
    msg.attach(att)
    print("PDF attached")
else:
    print(f"WARNING: PDF not found at {PDF_PATH}")

raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()

service.users().drafts().update(
    userId="me",
    id=DRAFT_ID,
    body={"message": {"raw": raw}}
).execute()

print("\nSUCCESS -- Gmail draft updated")
print("DRAFT ONLY -- nothing sent")
print("Go check your Gmail Drafts folder now")