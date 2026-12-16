"""Read-only Yahoo Mail scanner for tracked one-to-one outreach.

Campaign manifests record intended recipients and unique subjects. The scanner
reads Drafts, Sent and INBOX through the existing IMAP reader, then writes a
small local JSON status log. It never creates, changes or sends mail.
"""
from __future__ import annotations

import imaplib
import json
import time
from pathlib import Path

import yaml

from . import mail


def load_campaign(path: str | Path) -> dict:
    """Load and minimally validate a YAML outreach manifest."""
    source = Path(path)
    data = yaml.safe_load(source.read_text(encoding="utf-8")) or {}
    entries = data.get("entries")
    if not data.get("campaign") or not isinstance(entries, list) or not entries:
        raise ValueError("Campaign needs a name and at least one entry.")
    seen = set()
    for entry in entries:
        required = ("team", "recipient", "subject", "draft_key")
        if not all(isinstance(entry.get(field), str) and entry[field].strip()
                   for field in required):
            raise ValueError(f"Campaign entry is missing a required field: {entry}")
        identity = (entry["recipient"].casefold(), entry["subject"])
        if identity in seen:
            raise ValueError(f"Duplicate recipient and subject in campaign: {entry['team']}")
        seen.add(identity)
    return data


def _discover_mailbox(flag: str, names: set[str]) -> str | None:
    """Find a special-use mailbox without creating or modifying one."""
    creds = mail.credentials()
    if not creds:
        raise RuntimeError("No Yahoo credentials configured - see mail.local.yaml.example.")
    addr, password = creds
    conn = imaplib.IMAP4_SSL(mail.IMAP_HOST, mail.IMAP_PORT)
    try:
        conn.login(addr, password)
        typ, rows = conn.list()
        if typ != "OK":
            raise RuntimeError(f"IMAP LIST failed while locating {flag}: {typ}")
        fallback = None
        for row in rows or []:
            if not row:
                continue
            text = row.decode("utf-8", errors="replace") \
                if isinstance(row, bytes) else str(row)
            name = mail._draft_mailbox_name(row)
            if f"\\{flag}".casefold() in text.casefold():
                return name
            if name.casefold() in names:
                fallback = name
        return fallback
    finally:
        mail._close_conn(conn)


def mailboxes() -> dict[str, str]:
    """Return the readable mailboxes relevant to outreach status."""
    result = {"inbox": "INBOX"}
    drafts = _discover_mailbox("Drafts", {"draft", "drafts"})
    sent = _discover_mailbox("Sent", {"sent", "sent items", "sent mail"})
    if drafts:
        result["drafts"] = drafts
    if sent:
        result["sent"] = sent
    return result


def _matches_reply(message: mail.ParsedMail, entry: dict) -> bool:
    if message.from_addr.casefold() == entry["recipient"].casefold():
        return True
    subject = message.subject.casefold()
    outreach_subject = entry["subject"].casefold()
    if outreach_subject in subject:
        return True
    recipient_domain = entry["recipient"].rsplit("@", 1)[-1].casefold()
    sender_domain = message.from_addr.rsplit("@", 1)[-1].casefold() \
        if "@" in message.from_addr else ""
    if sender_domain != recipient_domain:
        return False
    text = f"{message.subject}\n{message.snippet}".casefold()
    # Short names such as Sam and Alex occur in unrelated marketing mail.
    # A same-domain sender plus a meaningful company term is a useful signal;
    # anything weaker remains visible in the inbox but is not a reply.
    return any(len(term) >= 5 and term.casefold() in text
               for term in entry.get("search_terms", []))


def _is_auto_acknowledgement(message: mail.ParsedMail) -> bool:
    """Identify a narrow set of ticket or form acknowledgements.

    These are useful delivery signals, but they are not a human answer to the
    outreach question. Keep this deliberately strict so a substantive reply is
    never hidden merely because it says a team will follow up.
    """
    text = f"{message.subject}\n{message.snippet}".casefold()
    signals = (
        "we'll pick up your ticket",
        "your request has been received",
        "this is an automated response",
        "this is an auto-reply",
        "message received. we will get back to you",
    )
    return any(signal in text for signal in signals)


def _is_delivery_failure(message: mail.ParsedMail, entry: dict) -> bool:
    """Identify an explicit bounce without treating ordinary mail as a failure."""
    sender = message.from_addr.casefold()
    text = f"{message.subject}\n{message.snippet}".casefold()
    recipient = entry["recipient"].casefold()
    failure_signals = (
        "delivery status notification",
        "undeliverable",
        "delivery has failed",
        "delivery failure",
        "address not found",
        "recipient address rejected",
    )
    return recipient in text and (
        "mailer-daemon" in sender or any(signal in text for signal in failure_signals)
    )


def _message_summary(message: mail.ParsedMail) -> dict:
    return {
        "mailbox": message.mailbox,
        "from": message.from_addr,
        "subject": message.subject,
        "received_at": message.received_at,
        "snippet": message.snippet[:500],
    }


def scan_campaign(path: str | Path, *, days: int = 90) -> dict:
    """Read Yahoo mailboxes and return draft, send and reply state per team."""
    campaign = load_campaign(path)
    boxes = mailboxes()
    messages = {
        label: mail.fetch(mailbox=mailbox, since_days=days)
        for label, mailbox in boxes.items()
    }
    records = []
    for entry in campaign["entries"]:
        drafted = [m for m in messages.get("drafts", []) if m.subject == entry["subject"]]
        sent = [m for m in messages.get("sent", []) if m.subject == entry["subject"]]
        inbound = [m for m in messages.get("inbox", []) if _matches_reply(m, entry)]
        bounces = [m for m in messages.get("inbox", []) if _is_delivery_failure(m, entry)]
        acknowledgements = [m for m in inbound if _is_auto_acknowledgement(m)]
        replies = [m for m in inbound if not _is_auto_acknowledgement(m)]
        state = "replied" if replies else "acknowledged" if acknowledgements else "bounced" if bounces \
            else "sent" if sent else "drafted" if drafted else "not_found"
        records.append({
            "team": entry["team"],
            "recipient": entry["recipient"],
            "subject": entry["subject"],
            "draft_key": entry["draft_key"],
            "state": state,
            "drafts": [_message_summary(m) for m in drafted],
            "sent": [_message_summary(m) for m in sent],
            "acknowledgements": [_message_summary(m) for m in acknowledgements],
            "bounces": [_message_summary(m) for m in bounces],
            "replies": [_message_summary(m) for m in replies],
        })
    return {
        "campaign": campaign["campaign"],
        "scanned_at": int(time.time()),
        "days": days,
        "mailboxes": boxes,
        "records": records,
    }


def write_scan_log(result: dict, path: str | Path) -> Path:
    """Write the scanner result locally in a reviewable, grep-friendly form."""
    output = Path(path)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return output
