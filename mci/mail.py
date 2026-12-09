"""MCI-Postfach per IMAP lesen. Nur lesend: Ordner werden mit EXAMINE geöffnet,
Mails mit BODY.PEEK geholt, damit nichts als gelesen markiert, verschoben oder gelöscht wird."""
from __future__ import annotations

import email
import imaplib
import re
import ssl
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.policy import default as default_policy
from email.utils import getaddresses, parsedate_to_datetime
from pathlib import Path
from typing import Iterable

import certifi

from mci import config
from mci.util import html_to_text, safe_name

HEADER_FIELDS = "FROM TO CC SUBJECT DATE MESSAGE-ID"
_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
# Befehle, die das Postfach verändern würden. Der Client schickt sie nie (siehe _cmd).
FORBIDDEN = {"STORE", "COPY", "MOVE", "APPEND", "EXPUNGE", "DELETE", "RENAME", "CREATE", "SELECT"}


class MailError(RuntimeError):
    pass


# ── reine Hilfsfunktionen (getestet) ─────────────────────────────────────────
def imap_date(d: datetime) -> str:
    return f"{d.day:02d}-{_MONTHS[d.month - 1]}-{d.year}"


def build_criteria(since: datetime | None = None, unread: bool = False,
                   sender: str | None = None, text: str | None = None) -> list[str]:
    crit: list[str] = []
    if since:
        crit += ["SINCE", imap_date(since)]
    if unread:
        crit.append("UNSEEN")
    if sender:
        crit += ["FROM", _quote(sender)]
    if text:
        crit += ["TEXT", _quote(text)]
    return crit or ["ALL"]


def _quote(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def needs_utf8(crit: Iterable[str]) -> bool:
    return any(not c.isascii() for c in crit)


_META_UID = re.compile(rb"UID (\d+)")
_META_FLAGS = re.compile(rb"FLAGS \(([^)]*)\)")
_META_SIZE = re.compile(rb"RFC822\.SIZE (\d+)")


def parse_fetch(data: list) -> list[tuple[dict, bytes]]:
    """imaplib-FETCH-Antwort -> [(meta, literal)]; meta hat uid, flags, size."""
    out = []
    for part in data:
        if not isinstance(part, tuple) or len(part) < 2:
            continue
        head, body = part[0], part[1]
        m = _META_UID.search(head)
        if not m:
            continue
        flags = _META_FLAGS.search(head)
        size = _META_SIZE.search(head)
        out.append(({
            "uid": m.group(1).decode(),
            "flags": flags.group(1).decode().split() if flags else [],
            "size": int(size.group(1)) if size else None,
        }, body))
    return out


def _addr(v: str | None) -> str:
    pairs = getaddresses([v or ""])
    return ", ".join(f"{n} <{a}>" if n else a for n, a in pairs if a or n)


def _date(v: str | None) -> datetime | None:
    if not v:
        return None
    try:
        d = parsedate_to_datetime(v)
    except (TypeError, ValueError, IndexError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def summarize(meta: dict, header: bytes) -> dict:
    msg = email.message_from_bytes(header, policy=default_policy)
    return {
        "uid": meta["uid"],
        "date": _date(msg.get("Date")),
        "from": _addr(msg.get("From")),
        "to": _addr(msg.get("To")),
        "subject": str(msg.get("Subject") or "(kein Betreff)"),
        "unread": "\\Seen" not in meta.get("flags", []),
        "size": meta.get("size"),
    }


def read_message(raw: bytes) -> dict:
    """Ganze Mail -> Kopf, Text (Plain bevorzugt, sonst HTML als Text) und Anhänge."""
    msg: EmailMessage = email.message_from_bytes(raw, policy=default_policy)  # type: ignore[assignment]
    body = msg.get_body(preferencelist=("plain", "html"))
    text = ""
    if body is not None:
        try:
            content = body.get_content()
        except (LookupError, ValueError):
            content = (body.get_payload(decode=True) or b"").decode("utf-8", "replace")
        text = html_to_text(content) if body.get_content_type() == "text/html" else content
    attachments = []
    for part in msg.iter_attachments():
        payload = part.get_payload(decode=True) or b""
        attachments.append({"name": part.get_filename() or "anhang", "type": part.get_content_type(),
                            "size": len(payload), "data": payload})
    return {
        "date": _date(msg.get("Date")),
        "from": _addr(msg.get("From")),
        "to": _addr(msg.get("To")),
        "cc": _addr(msg.get("Cc")),
        "subject": str(msg.get("Subject") or "(kein Betreff)"),
        "text": text.strip(),
        "attachments": attachments,
    }


def save_attachments(atts: list[dict], target: Path) -> list[str]:
    target.mkdir(parents=True, exist_ok=True)
    saved = []
    for a in atts:
        dest = target / safe_name(a["name"])
        stem, suf, i = dest.stem, dest.suffix, 1
        while dest.exists():  # nie überschreiben
            dest = target / f"{stem} ({i}){suf}"
            i += 1
        dest.write_bytes(a["data"])
        saved.append(str(dest))
    return saved


def tls_context() -> ssl.SSLContext:
    """TLS mit Zertifikats- und Hostnamenprüfung, mindestens TLS 1.2.

    imaplib nimmt ohne eigenen Kontext ssl._create_stdlib_context(), der Zertifikate
    NICHT prüft (verify_mode=CERT_NONE). Deshalb immer diesen Kontext übergeben.
    Vertraut den System-Roots plus dem Mozilla-Bundle (certifi), weil Windows seltene
    Roots (z. B. HARICA, die CA von mail.mci4me.at) erst bei Bedarf nachlädt."""
    ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
    ctx.load_verify_locations(cafile=certifi.where())
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


# ── Client ───────────────────────────────────────────────────────────────────
class MailClient:
    def __init__(self, host: str | None = None, port: int = 993, imap_factory=imaplib.IMAP4_SSL,
                 ssl_context: ssl.SSLContext | None = None):
        self.host = host or config.mail_host()
        self.port = port
        self._factory = imap_factory
        self._ssl_context = ssl_context or tls_context()
        self.imap = None
        self.user = None
        self._folder = None

    def _cmd(self, name: str, *args):
        sub = str(args[0]).upper() if name.upper() == "UID" and args else ""
        if name.upper() in FORBIDDEN or sub in FORBIDDEN:
            raise MailError(f"{name} {sub} ist gesperrt (nur lesender Zugriff).".replace("  ", " "))
        if self.imap is None:
            raise MailError("Keine IMAP-Verbindung.")
        typ, data = getattr(self.imap, name.lower())(*args)
        if typ != "OK":
            raise MailError(f"IMAP {name} fehlgeschlagen: {_txt(data)}")
        return data

    def ensure(self) -> None:
        if self.imap is not None:
            return
        user, pw = config.mail_credentials()
        try:
            self.imap = self._factory(self.host, self.port, ssl_context=self._ssl_context, timeout=30)
        except ssl.SSLCertVerificationError as e:
            raise MailError(f"TLS-Zertifikat von {self.host} ungültig, Verbindung abgebrochen "
                            f"(kein Login gesendet): {e.verify_message}") from e
        except OSError as e:
            raise MailError(f"Mailserver {self.host} nicht erreichbar: {e}") from e
        # Erst die volle Adresse, dann nur den Teil vor dem @ probieren.
        candidates = [user] + ([user.split("@", 1)[0]] if "@" in user else [])
        last = None
        for cand in candidates:
            try:
                self.imap.login(cand, pw)
                self.user = cand
                return
            except imaplib.IMAP4.error as e:
                last = e
        self.imap = None
        raise config.AuthError(f"IMAP-Login bei {self.host} fehlgeschlagen ({_txt(last)}). "
                               "MCI_USER/MCI_PASS bzw. MCI_MAIL_USER/MCI_MAIL_PASS in .env prüfen.")

    def close(self) -> None:
        if self.imap is not None:
            try:
                self.imap.logout()
            except Exception:  # noqa: BLE001
                pass
            self.imap = None

    def whoami(self) -> dict:
        self.ensure()
        return {"name": self.user, "host": self.host}

    def folders(self) -> list[str]:
        self.ensure()
        out = []
        for line in self._cmd("LIST", '""', "*"):
            if not line:
                continue
            s = line.decode("utf-8", "replace") if isinstance(line, bytes) else str(line)
            m = re.search(r'"([^"]*)"\s*$', s) or re.search(r"(\S+)\s*$", s)
            if m:
                out.append(m.group(1))
        return out

    def _open(self, folder: str) -> None:
        self.ensure()
        if self._folder != folder:
            # readonly=True schickt EXAMINE statt SELECT: der Server ändert dann keine Flags.
            typ, data = self.imap.select(_quote(folder), readonly=True)
            if typ != "OK":
                raise MailError(f"Ordner {folder!r} nicht gefunden: {_txt(data)}")
            self._folder = folder

    def search(self, folder: str = "INBOX", days: int | None = 14, unread: bool = False,
               sender: str | None = None, text: str | None = None, limit: int = 30) -> list[dict]:
        self._open(folder)
        since = datetime.now(timezone.utc) - timedelta(days=days) if days else None
        crit = build_criteria(since, unread, sender, text)
        if needs_utf8(crit):
            data =self._cmd("UID", "SEARCH", "CHARSET", "UTF-8", *[c.encode("utf-8") for c in crit])
        else:
            data = self._cmd("UID", "SEARCH", *crit)
        uids = (data[0] or b"").split()
        uids = uids[-limit:] if limit else uids
        if not uids:
            return []
        fetched = self._cmd("UID", "FETCH", b",".join(uids).decode(),
                            f"(FLAGS RFC822.SIZE BODY.PEEK[HEADER.FIELDS ({HEADER_FIELDS})])")
        items = [summarize(meta, body) for meta, body in parse_fetch(fetched)]
        far = datetime.min.replace(tzinfo=timezone.utc)
        return sorted(items, key=lambda m: m["date"] or far, reverse=True)

    def message(self, uid: str, folder: str = "INBOX") -> dict:
        self._open(folder)
        fetched = parse_fetch(self._cmd("UID", "FETCH", str(uid), "(FLAGS BODY.PEEK[])"))
        if not fetched:
            raise MailError(f"Mail mit UID {uid} in {folder} nicht gefunden.")
        meta, raw = fetched[0]
        m = read_message(raw)
        m.update(uid=meta["uid"], folder=folder, unread="\\Seen" not in meta["flags"])
        return m


def _txt(data) -> str:
    if isinstance(data, (list, tuple)):
        data = b" ".join(d for d in data if isinstance(d, bytes))
    if isinstance(data, bytes):
        return data.decode("utf-8", "replace")
    return str(data)
