"""Sending email: Microsoft 365 for real, or a folder on this computer for practice."""

from __future__ import annotations

import base64
import re
import threading
import time
from dataclasses import dataclass, field
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Protocol

import httpx


class MailError(RuntimeError):
    """The message was refused. It was not sent."""


class MailBusy(MailError):
    """Not sent, and safe to try again."""


class MailUnsure(MailError):
    """No answer came back, so it may or may not have been sent. Never retried by itself."""


@dataclass(frozen=True)
class Attachment:
    filename: str
    content: bytes


@dataclass(frozen=True)
class Message:
    sender: str
    sender_name: str
    to: list[str]
    subject: str
    html: str
    text: str
    attachments: list[Attachment] = field(default_factory=list)


class Mail(Protocol):
    name: str

    def send(self, message: Message) -> None: ...


class FolderMail:
    """Writes each email to a file. Nothing leaves the computer."""

    name = "Practice folder"

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        folder.mkdir(parents=True, exist_ok=True)

    def send(self, message: Message) -> None:
        email = EmailMessage()
        email["From"] = f"{message.sender_name} <{message.sender}>"
        email["To"] = ", ".join(message.to)
        email["Subject"] = message.subject
        email.set_content(message.text)
        email.add_alternative(message.html, subtype="html")
        for item in message.attachments:
            email.add_attachment(
                item.content, maintype="application", subtype="pdf", filename=item.filename
            )
        slug = re.sub(r"[^a-z0-9]+", "-", message.subject.lower()).strip("-")[:60]
        (self.folder / f"{time.time_ns()}-{slug}.eml").write_bytes(bytes(email))


class GraphMail:
    """Microsoft 365, as one mailbox. The app needs Mail.Send limited to that mailbox."""

    name = "Microsoft 365"

    def __init__(
        self, tenant: str, client_id: str, secret: str, http: httpx.Client | None = None
    ) -> None:
        self._tenant, self._client_id, self._secret = tenant, client_id, secret
        self._http = http or httpx.Client(timeout=30)
        self._lock = threading.Lock()
        self._token, self._expires = "", 0.0

    def _access_token(self) -> str:
        with self._lock:
            if self._token and time.monotonic() < self._expires:
                return self._token
            try:
                reply = self._http.post(
                    f"https://login.microsoftonline.com/{self._tenant}/oauth2/v2.0/token",
                    data={
                        "client_id": self._client_id,
                        "client_secret": self._secret,
                        "scope": "https://graph.microsoft.com/.default",
                        "grant_type": "client_credentials",
                    },
                )
            except httpx.HTTPError as error:
                raise MailBusy("Microsoft 365 couldn’t be reached.") from error
            if reply.status_code != 200:
                raise MailBusy(f"Microsoft 365 refused the sign-in ({reply.status_code}).")
            body = reply.json()
            self._token = str(body["access_token"])
            self._expires = time.monotonic() + int(body["expires_in"]) - 120
            return self._token

    def send(self, message: Message) -> None:
        token = self._access_token()
        try:
            reply = self._http.post(
                f"https://graph.microsoft.com/v1.0/users/{message.sender}/sendMail",
                headers={"Authorization": f"Bearer {token}"},
                json=_graph_body(message),
            )
        except httpx.ConnectError as error:
            raise MailBusy("Microsoft 365 couldn’t be reached.") from error
        except httpx.HTTPError as error:
            raise MailUnsure("Microsoft 365 didn’t answer.") from error
        if reply.status_code in {401, 429, 503}:
            self._token = ""
            raise MailBusy(f"Microsoft 365 asked us to wait ({reply.status_code}).")
        if reply.status_code >= 500:
            raise MailUnsure(f"Microsoft 365 had a problem ({reply.status_code}).")
        if reply.status_code != 202:
            raise MailError(f"Microsoft 365 refused the email ({reply.status_code}).")


def _graph_body(message: Message) -> dict[str, Any]:
    return {
        "message": {
            "subject": message.subject,
            "body": {"contentType": "HTML", "content": message.html},
            "toRecipients": [{"emailAddress": {"address": address}} for address in message.to],
            "attachments": [
                {
                    "@odata.type": "#microsoft.graph.fileAttachment",
                    "name": item.filename,
                    "contentType": "application/pdf",
                    "contentBytes": base64.b64encode(item.content).decode(),
                }
                for item in message.attachments
            ],
        },
        "saveToSentItems": True,
    }
