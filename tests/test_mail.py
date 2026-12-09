from datetime import datetime, timezone
from email.message import EmailMessage

import imaplib
import ssl

import pytest

from mci import config, mail


def make_mail(html: bool = False, attachment: bool = False) -> bytes:
    m = EmailMessage()
    m["From"] = "Martin Nocker <martin.nocker@mci.edu>"
    m["To"] = "test@mci4me.at"
    m["Subject"] = "=?utf-8?q?Pr=C3=A4sentation_Assignment_1?="
    m["Date"] = "Mon, 23 Nov 2026 10:31:00 +0100"
    if html:
        m.set_content("<p>Hallo <b>alle</b></p><p>Abgabe bis Donnerstag</p>", subtype="html")
    else:
        m.set_content("Hallo alle,\nAbgabe bis Donnerstag.")
    if attachment:
        m.add_attachment(b"print('hi')", maintype="text", subtype="x-python", filename="main.py")
    return bytes(m)


def test_build_criteria():
    since = datetime(2026, 12, 1, tzinfo=timezone.utc)
    assert mail.build_criteria() == ["ALL"]
    assert mail.build_criteria(since, unread=True, sender="nocker", text='a "b"') == [
        "SINCE", "01-Dec-2026", "UNSEEN", "FROM", '"nocker"', "TEXT", '"a \\"b\\""']
    assert mail.needs_utf8(mail.build_criteria(text="Prüfung"))
    assert not mail.needs_utf8(mail.build_criteria(text="Pruefung"))


def test_parse_fetch_and_summarize():
    header = b"From: A <a@x.at>\r\nSubject: Hallo\r\nDate: Tue, 01 Dec 2026 08:00:00 +0100\r\n\r\n"
    data = [(b"1 (UID 42 FLAGS (\\Seen) RFC822.SIZE 1234 BODY[HEADER.FIELDS (FROM)] {10}", header), b")",
            (b"2 (UID 43 FLAGS () RFC822.SIZE 99 BODY[HEADER.FIELDS (FROM)] {10}", header), b")"]
    parsed = mail.parse_fetch(data)
    assert [m["uid"] for m, _ in parsed] == ["42", "43"]
    s1, s2 = (mail.summarize(m, b) for m, b in parsed)
    assert s1["subject"] == "Hallo" and s1["from"] == "A <a@x.at>" and s1["size"] == 1234
    assert s1["unread"] is False and s2["unread"] is True
    assert s1["date"].astimezone(timezone.utc).hour == 7


def test_read_message_plain_and_html():
    m = mail.read_message(make_mail())
    assert m["subject"] == "Präsentation Assignment 1"
    assert "Abgabe bis Donnerstag" in m["text"] and m["attachments"] == []
    h = mail.read_message(make_mail(html=True, attachment=True))
    assert "<b>" not in h["text"] and "Hallo alle" in h["text"]
    assert h["attachments"][0]["name"] == "main.py" and h["attachments"][0]["data"] == b"print('hi')"


def test_save_attachments_never_overwrites(tmp_path):
    atts = [{"name": "a/b.txt", "data": b"1"}, {"name": "a/b.txt", "data": b"2"}]
    saved = mail.save_attachments(atts, tmp_path)
    assert len(set(saved)) == 2
    assert sorted(p.read_bytes() for p in tmp_path.iterdir()) == [b"1", b"2"]


class FakeIMAP:
    """Nimmt alle Befehle auf, damit wir prüfen können, dass nichts verändert wird."""

    def __init__(self, host, port, ssl_context=None, timeout=None, accept=("u",)):
        self.ssl_context = ssl_context
        self.calls = []
        self.accept = accept

    def login(self, user, pw):
        self.calls.append(("login", user))
        if user not in self.accept:
            raise imaplib.IMAP4.error(b"AUTHENTICATIONFAILED")
        return "OK", [b"ok"]

    def select(self, mailbox, readonly=False):
        self.calls.append(("select", mailbox, readonly))
        return "OK", [b"3"]

    def uid(self, command, *args):
        self.calls.append(("uid", command, *args))
        if command == "SEARCH":
            return "OK", [b"7 8"]
        if args and "BODY.PEEK[]" in str(args[-1]):
            return "OK", [(b"1 (UID 8 FLAGS () BODY[] {5}", make_mail(attachment=True)), b")"]
        return "OK", [(b"1 (UID 8 FLAGS () RFC822.SIZE 5 BODY[HEADER.FIELDS (FROM)] {5}",
                       b"Subject: X\r\nDate: Tue, 01 Dec 2026 08:00:00 +0100\r\n\r\n"), b")"]


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(config, "mail_credentials", lambda: ("u@mci4me.at", "pw"))
    fake = {}

    def factory(host, port, ssl_context=None, timeout=None):
        fake["imap"] = FakeIMAP(host, port, ssl_context, timeout)
        return fake["imap"]

    c = mail.MailClient(host="example", imap_factory=factory)
    return c, fake


def test_client_is_read_only(client):
    c, fake = client
    items = c.search(days=7, unread=True)
    msg = c.message("8")
    calls = fake["imap"].calls
    # Login-Fallback: erst volle Adresse, dann Teil vor dem @
    assert [x for x in calls if x[0] == "login"] == [("login", "u@mci4me.at"), ("login", "u")]
    assert ("select", '"INBOX"', True) in calls  # EXAMINE, nicht SELECT
    fetches = [x for x in calls if x[0] == "uid" and x[1] == "FETCH"]
    assert fetches and all("PEEK" in str(x[-1]) for x in fetches)
    assert items[0]["subject"] == "X" and msg["attachments"][0]["name"] == "main.py"
    for forbidden in ("STORE", "COPY", "MOVE", "EXPUNGE"):
        with pytest.raises(mail.MailError):
            c._cmd("UID", forbidden, "8", "+FLAGS", "(\\Seen)")


def test_login_failure_hides_password(monkeypatch):
    monkeypatch.setattr(config, "mail_credentials", lambda: ("x@mci4me.at", "geheim123"))
    c = mail.MailClient(host="example", imap_factory=lambda h, p, ssl_context=None, timeout=None: FakeIMAP(h, p, accept=()))
    with pytest.raises(config.AuthError) as e:
        c.ensure()
    assert "geheim123" not in str(e.value)


def test_tls_context_verifies_certificates():
    ctx = mail.tls_context()
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname
    assert ctx.minimum_version >= ssl.TLSVersion.TLSv1_2


def test_client_passes_verifying_context(client):
    c, fake = client
    c.ensure()
    ctx = fake["imap"].ssl_context
    assert ctx is not None and ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname


def test_bad_certificate_aborts_before_login(monkeypatch):
    monkeypatch.setattr(config, "mail_credentials", lambda: ("u@mci4me.at", "geheim123"))

    def factory(host, port, ssl_context=None, timeout=None):
        err = ssl.SSLCertVerificationError("certificate verify failed")
        err.verify_message = "self-signed certificate"
        raise err

    c = mail.MailClient(host="example", imap_factory=factory)
    with pytest.raises(mail.MailError) as e:
        c.ensure()
    assert "Zertifikat" in str(e.value) and "geheim123" not in str(e.value)
    assert c.imap is None
