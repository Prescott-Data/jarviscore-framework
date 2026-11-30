ATOM_POLICY = {
    "effect": "read",
    "approval": "never",
}

# gmail_get_message reads one message whole, and a long conversation read that way is
# each message quoting all the ones before it. This reads the conversation once: every
# message's headers and its own words, a page of messages at a time, newest page first.

_BASE = "https://gmail.googleapis.com/gmail/v1/users/me"
_MOST = 50  # messages in one page


def _reason(resp: dict) -> str:
    """Google's own reason for a refusal, short."""
    error = ((resp.get("json") or {}).get("error") or {}) if isinstance(resp.get("json"), dict) \
        else {}
    said = error.get("message") if isinstance(error, dict) else None
    return f"{resp.get('status_code')} {said or str(resp.get('body') or '')[:300]}".strip()


def _addresses(spec) -> list:
    """The email addresses in a comma-separated list (or a list), lower case, in order,
    each once. An entry with no address in it comes back as it was typed, so the caller
    can refuse it by name."""
    from email.utils import getaddresses

    if isinstance(spec, (list, tuple)):
        spec = ", ".join(str(s) for s in spec)
    found = []
    for _, address in getaddresses([str(spec or "")]):
        address = address.strip().lower()
        if address and address not in found:
            found.append(address)
    return found


def _bad(addresses: list) -> list:
    return [a for a in addresses if "@" not in a or " " in a or a.startswith("@")]


def _text(payload: dict) -> tuple:
    """A message's text and the names of its attachments: the plain part wherever it sits,
    or, for mail sent as HTML only, the HTML with its tags taken out."""
    import base64
    import html
    import re

    found, files, stack = {"text/plain": [], "text/html": []}, [], [payload or {}]
    while stack:
        part = stack.pop(0)
        stack[0:0] = part.get("parts") or []
        if part.get("filename"):
            files.append(part["filename"])
            continue
        kind = (part.get("mimeType") or "").lower()
        raw = (part.get("body") or {}).get("data") or ""
        if kind in found and raw:
            found[kind].append(
                base64.urlsafe_b64decode(raw + "==").decode("utf-8", errors="ignore"))
    body = "\n".join(found["text/plain"])
    if not body.strip() and found["text/html"]:
        page = "\n".join(found["text/html"])
        page = re.sub(r"(?is)<(script|style|head)\b.*?</\1>", " ", page)
        page = re.sub(r"(?i)<(br|/p|/div|/tr|/li|/h[1-6])\b[^>]*>", "\n", page)
        body = html.unescape(re.sub(r"<[^>]+>", " ", page))
    lines = [" ".join(line.split()) for line in body.replace("\r", "").split("\n")]
    kept = [line for i, line in enumerate(lines) if line or (i and lines[i - 1])]
    return "\n".join(kept).strip(), files


def _own_words(text: str) -> str:
    """A message's text without what it quotes from earlier ones, as the common mail
    clients mark it: lines starting with ">", an "On ... wrote:" line (English clients)
    and an Outlook "-----Original Message-----" or "From:" block. Mail that quotes another
    way keeps its quote; the full text is always available (include_quoted)."""
    import re

    kept = []
    for line in text.split("\n"):
        bare = line.strip()
        after_a_gap = bool(kept) and not kept[-1].strip()
        if re.match(r"^On .{5,200} wrote:$", bare):
            break
        if after_a_gap and bare.startswith(("-----Original Message-----", "From: ")):
            break  # how Outlook starts what it quotes
        if line.lstrip().startswith(">"):
            continue
        kept.append(line)
    return "\n".join(kept).strip()


async def _named(messages: list) -> None:
    """Replace Gmail's ids for the person's own labels (Label_12) with their names, as
    the person sees them. System labels (INBOX, UNREAD) are their own names already.
    One read of the label list, and only when a message carries a label of theirs."""
    if not any(str(i).startswith("Label_") for m in messages for i in m.get("labels") or []):
        return
    listed = await nexus_call("GET", f"{_BASE}/labels")  # noqa: F821
    if not listed["ok"]:
        return  # the ids stay; the read itself did not fail
    names = {x.get("id"): x.get("name") for x in (listed["json"] or {}).get("labels") or []}
    for m in messages:
        m["labels"] = [names.get(i, i) for i in m.get("labels") or []]


async def gmail_read_thread(thread_id: str, offset: int = 0, limit: int = 20,
                            include_quoted: bool = False) -> dict:
    """Read one conversation, a page of messages at a time, each page oldest first.

    `thread_id` is a message's `thread_id` from gmail_list_headers. Each message has: `id`
    (what gmail_draft_reply and gmail_draft_forward take), from, to, cc, date, subject,
    `labels` (UNREAD, INBOX, STARRED, SENT, DRAFT and the person's own), `attachments`
    (names only; their contents cannot be read here) and `text`, given whole.

    By default `text` is the message's own words, with what it quotes from earlier
    messages left out, and `quoted_chars` says how much was left out. With
    `include_quoted` true, `text` is the message as sent.

    The first page is the newest `limit` messages (1 to 50, default 20); `total` is the
    number in the conversation. When older messages remain, `next_offset` is given: call
    again with it as `offset` for the page before.
    https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.threads/get
    """
    thread_id = str(thread_id or "").strip()
    if not thread_id:
        return {"success": False, "data": None, "error": "a thread id is needed"}
    limit = max(1, min(int(limit or 20), _MOST))
    offset = max(0, int(offset or 0))
    got = await nexus_call(  # noqa: F821
        "GET", f"{_BASE}/threads/{thread_id}", params={"format": "full"})
    if not got["ok"]:
        return {"success": False, "data": None,
                "error": f"the conversation could not be read: {_reason(got)}"}
    every = (got["json"] or {}).get("messages") or []
    total = len(every)
    end = max(0, total - offset)
    start = max(0, end - limit)
    messages = []
    for message in every[start:end]:
        payload = message.get("payload") or {}
        headers = {h.get("name", "").lower(): h.get("value", "")
                   for h in payload.get("headers") or []}
        text, files = _text(payload)
        entry = {
            "id": message.get("id"),
            "from": headers.get("from", ""),
            "to": _addresses(headers.get("to")),
            "cc": _addresses(headers.get("cc")),
            "date": headers.get("date", ""),
            "subject": headers.get("subject", ""),
            "labels": message.get("labelIds") or [],
            "attachments": files,
            "text": text,
        }
        if not include_quoted:
            own = _own_words(text) or text
            if len(own) < len(text):
                entry["text"], entry["quoted_chars"] = own, len(text) - len(own)
        messages.append(entry)
    await _named(messages)
    subject = next((m["subject"] for m in messages if m["subject"]), "")
    return {
        "success": True,
        "data": {
            "thread_id": thread_id,
            "subject": subject,
            "total": total,
            "offset": offset,
            "messages": messages,
            **({"next_offset": offset + len(messages)} if start > 0 else {}),
        },
        "error": None,
    }
