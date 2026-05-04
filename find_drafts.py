import pickle
from google.auth.transport.requests import Request
from googleapiclient.discovery import build

with open("gmail_token.pickle", "rb") as f:
    creds = pickle.load(f)
if creds.expired and creds.refresh_token:
    creds.refresh(Request())

service = build("gmail", "v1", credentials=creds)

# List recent drafts
drafts = service.users().drafts().list(userId="me", maxResults=5).execute()

print("Recent drafts:")
for d in drafts.get("drafts", []):
    draft_id = d["id"]
    detail = service.users().drafts().get(userId="me", id=draft_id, format="metadata").execute()
    headers = detail.get("message", {}).get("payload", {}).get("headers", [])
    subject = next((h["value"] for h in headers if h["name"].lower() == "subject"), "No subject")
    to = next((h["value"] for h in headers if h["name"].lower() == "to"), "No to")
    print(f"  ID: {draft_id}")
    print(f"  Subject: {subject}")
    print(f"  To: {to}")
    print()