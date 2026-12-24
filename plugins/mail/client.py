"""Sends one mail and prints the answer. `plugin check` uses it as the application."""
from email import policy
from email.message import EmailMessage
import smtplib
import sys
from urllib.parse import urlsplit

address, text = sys.argv[1:]
letter = EmailMessage()
letter["Subject"], letter["From"], letter["To"] = "Hello", "shop@example.org", "ann@example.org"
letter.set_content(text)
with smtplib.SMTP(urlsplit(address).hostname, urlsplit(address).port, timeout=10) as server:
    server.ehlo("localhost")
    server.mail("shop@example.org")
    server.rcpt("ann@example.org")
    print(*server.data(letter.as_bytes(policy=policy.SMTP)))
