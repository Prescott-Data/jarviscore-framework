"""The Gmail atoms that compose and send a new message: gmail_create_draft and
gmail_send_email. The message each builds, the result it shapes, and what it says a call
does."""


import base64
import email

import pytest

from jarviscore.execution.atom_contract import SHIPPED_ATOMS_DIR, read_contract

SYSTEM = "gmail"
DIR = SHIPPED_ATOMS_DIR / SYSTEM
API = "https://gmail.googleapis.com/gmail/v1/users/me/"
ME = "owner@example.com"


def contract(name):
    """The shipped atom's source read against the contract."""
    return read_contract((DIR / f"{name}.py").read_text(encoding="utf-8"),
                         system=SYSTEM, expected_name=name)


def atom(name):
    result = contract(name)
    assert result.ok, result.report()
    return result.atom


def consequence(name, params):
    """What the atom says a call does, from its arguments (its `_consequence`)."""
    namespace = {}
    exec((DIR / f"{name}.py").read_text(encoding="utf-8"), namespace)  # noqa: S102
    return namespace["_consequence"](params)


def load(name, answer):
    """The atom's function with `nexus_call` answered by `answer(method, path, kwargs)`,
    which returns a JSON body, or (status, body) for a refusal."""
    calls = []

    async def nexus_call(method, url, **kwargs):
        path = url.removeprefix(API)
        calls.append((method, path, kwargs))
        body = answer(method, path, kwargs)
        if isinstance(body, tuple):
            status, reason = body
            return {"ok": status < 300, "status_code": status, "body": str(reason), "headers": {},
                    "json": reason if isinstance(reason, dict) else None}
        return {"ok": True, "status_code": 200, "json": body, "body": "", "headers": {}}

    namespace = {"nexus_call": nexus_call}
    exec((DIR / f"{name}.py").read_text(encoding="utf-8"), namespace)  # noqa: S102
    return namespace[name], calls


def refused(reason, status=403):
    return (status, {"error": {"code": status, "message": reason}})


def sent_mail(raw: str):
    """The message a call handed to Gmail, parsed back."""
    return email.message_from_bytes(base64.urlsafe_b64decode(raw))


def b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def message(mid, sender, text, *, to=ME, cc="", subject="Contract terms", thread="t1",
            labels=("INBOX",), extra=(), html=False, files=()):
    headers = [{"name": "From", "value": sender}, {"name": "To", "value": to},
               {"name": "Subject", "value": subject},
               {"name": "Date", "value": "Mon, 23 Nov 2026 09:00:00 -0500"},
               {"name": "Message-ID", "value": f"<{mid}@mail>"}, *extra]
    if cc:
        headers.append({"name": "Cc", "value": cc})
    kind = "text/html" if html else "text/plain"
    parts = [{"mimeType": kind, "body": {"data": b64(text)}}]
    parts += [{"mimeType": "application/pdf", "filename": f, "body": {"attachmentId": "a"}}
              for f in files]
    return {"id": mid, "threadId": thread, "labelIds": list(labels),
            "payload": {"mimeType": "multipart/mixed", "headers": headers, "parts": parts}}


def draft(did, to, subject, text, *, cc="", bcc="", reply=False, thread="t9"):
    headers = [{"name": "To", "value": to}, {"name": "Subject", "value": subject}]
    for name, value in (("Cc", cc), ("Bcc", bcc)):
        if value:
            headers.append({"name": name, "value": value})
    if reply:
        headers.append({"name": "In-Reply-To", "value": "<m1@mail>"})
    return {"id": did, "message": {"id": f"msg-{did}", "threadId": thread, "payload": {
        "mimeType": "text/plain", "headers": headers, "body": {"data": b64(text)}}}}


EFFECTS = {
    "gmail_create_draft": "write",
    "gmail_send_email": "notify",
}



def test_each_atom_passes_the_contract_with_the_effect_it_should_have():
    for name, effect in EFFECTS.items():
        policy = atom(name).policy
        assert policy.effect == effect, name
        if effect != "read":
            assert policy.idempotency_fields and policy.consequence, name


def test_a_draft_and_tidying_run_on_their_own_and_what_sends_or_deletes_waits():
    """What each atom declares; an institution's control policy may ask for more."""
    quiet = {"gmail_create_draft"}
    for name in EFFECTS:
        assert atom(name).policy.requires_approval is (name not in quiet), name


def test_the_helpers_the_mail_atoms_share_are_the_same_in_each():
    """An atom is one file, so a helper several of them need is written in each: the
    copies must not drift apart."""
    import ast

    def helper(path, name):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        return next((ast.dump(n) for n in tree.body
                     if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                     and n.name == name), None)

    for name in ("_reason", "_addresses", "_bad", "_mime", "_text", "_draft", "_shown",
                 "_named"):
        copies = {helper(p, name) for p in DIR.glob("gmail_*.py")} - {None}
        assert len(copies) <= 1, name



@pytest.mark.asyncio
async def test_a_new_draft_carries_cc_bcc_and_a_subject_with_accents():
    tool, calls = load("gmail_create_draft", lambda *a: {"id": "d1", "message": {"id": "m"}})
    out = await tool(to="Sam Rivera <Sam@Example.com>, ann@example.com",
                     subject="Café  contract\nBcc: x@evil.com", body="Hello Sam,\n\nTerms below.",
                     cc="kim@example.com", bcc="files@example.org")
    assert out["success"], out
    method, path, kwargs = calls[0]
    assert (method, path) == ("POST", "drafts")
    mail = sent_mail(kwargs["json"]["message"]["raw"])
    assert mail["To"] == "sam@example.com, ann@example.com" and mail["Cc"] == "kim@example.com"
    assert mail["Bcc"] == "files@example.org"
    # a line break in a subject cannot start a header of its own
    assert str(email.header.make_header(email.header.decode_header(mail["Subject"]))) == \
        "Café contract Bcc: x@evil.com"
    assert mail.get_payload(decode=True).decode().strip() == "Hello Sam,\n\nTerms below."
    assert out["data"] == {"draft_id": "d1", "thread_id": None,
                           "to": ["sam@example.com", "ann@example.com"],
                           "cc": ["kim@example.com"], "bcc": ["files@example.org"],
                           "subject": "Café contract Bcc: x@evil.com"}
    for bad in ({"to": "", "subject": "s", "body": "b"}, {"to": ME, "subject": "", "body": "b"},
                {"to": ME, "subject": "s", "body": " "}, {"to": "Sam", "subject": "s",
                                                           "body": "b"}):
        assert not (await tool(**bad))["success"]
    assert len(calls) == 1
    tool, _ = load("gmail_create_draft", lambda *a: refused("Insufficient Permission"))
    out = await tool(to=ME, subject="s", body="b")
    assert "403 Insufficient Permission" in out["error"]



@pytest.mark.asyncio
async def test_a_new_message_is_sent_as_typed_and_says_who_gets_it_first():
    tool, calls = load("gmail_send_email", lambda *a: {"id": "m9", "threadId": "t9"})
    params = {"to": "sam@example.com", "subject": "Thursday", "cc": "ann@example.com",
              "body": "Sam,\n\nThursday at 11 works. " + "More detail. " * 200}
    out = await tool(**params)
    assert out["data"]["sent"] and out["data"]["message_id"] == "m9"
    method, path, kwargs = calls[0]
    assert (method, path) == ("POST", "messages/send")
    mail = sent_mail(kwargs["json"]["raw"])
    assert mail.get_payload(decode=True).decode().strip() == params["body"].strip()

    words = consequence("gmail_send_email", params)
    assert words.startswith(
        "Sends an email in the person's name to: sam@example.com; cc: ann@example.com. "
        'Subject: "Thursday". It reads: "Sam, Thursday at 11 works. More detail.')
    assert "characters in all" in words and len(words) < 900
    many = consequence("gmail_send_email", {
        "to": ", ".join(f"p{i}@example.com" for i in range(40)), "subject": "s", "body": "b"})
    assert "p7@example.com and 32 more" in many
    assert not (await tool(to="sam", subject="s", body="b"))["success"]
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_a_message_may_be_sent_as_html_and_no_other_kind():
    tool, calls = load("gmail_send_email", lambda *a: {"id": "m9", "threadId": "t9"})
    out = await tool(to="sam@example.com", subject="Thursday", body="<p>At <b>11</b>.</p>",
                     body_type="text/html")
    assert out["success"]
    mail = sent_mail(calls[0][2]["json"]["raw"])
    assert mail.get_content_type() == "text/html"
    assert mail.get_payload(decode=True).decode().strip() == "<p>At <b>11</b>.</p>"
    plain = await tool(to="sam@example.com", subject="Thursday", body="At 11.")
    assert plain["success"]
    assert sent_mail(calls[1][2]["json"]["raw"]).get_content_type() == "text/plain"
    refused_kind = await tool(to="sam@example.com", subject="s", body="b",
                              body_type="application/pdf")
    assert not refused_kind["success"] and "text/html" in refused_kind["error"]
    assert len(calls) == 2


