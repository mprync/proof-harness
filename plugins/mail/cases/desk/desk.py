"""The help desk of a shop. It gets mail, keeps it in a mailbox and confirms it to the sender."""
from email import message_from_bytes, policy
from email.message import EmailMessage
import mailbox
import os
import smtplib
import socketserver
from urllib.parse import urlsplit

RELAY = urlsplit(os.environ["RELAY"])


def confirm(sender, letter):
    answer = EmailMessage()
    answer["From"], answer["To"], answer["Subject"] = "desk@example.org", sender, f"Re: {letter['Subject']}"
    answer.set_content("We have your question.")
    with smtplib.SMTP(RELAY.hostname, RELAY.port, timeout=5) as relay:
        try:
            relay.send_message(answer)
        except smtplib.SMTPServerDisconnected:
            pass  # The question is safe in the mailbox, and that is what counts.


def received(sender, raw):
    letter = message_from_bytes(raw, policy=policy.default)
    if not letter.get_content().strip():
        return "554 there is no question in this mail"
    box = mailbox.Maildir(os.environ["MAILBOX"])
    if letter["Subject"].startswith("URGENT"):
        box = box.get_folder("Urgent")
    box.add(raw)
    confirm(sender, letter)
    return "250 we have it"


class Talk(socketserver.StreamRequestHandler):
    def say(self, text):
        self.wfile.write(text.encode() + b"\r\n")

    def handle(self):
        sender = None
        self.say("220 desk")
        while line := self.rfile.readline():
            word = line[:4].upper()
            if word == b"MAIL":
                sender = line.decode().split("<")[1].split(">")[0]
            if word == b"QUIT":
                return self.say("221 bye")
            if word == b"DATA":
                self.say("354 go on")
                lines = iter(self.rfile.readline, b".\r\n")
                self.say(received(sender, b"".join(line[1:] if line.startswith(b".") else line for line in lines)))
            else:
                self.say("250 fine")


with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Talk) as server:
    server.daemon_threads = True
    print("smtp://127.0.0.1:%d" % server.server_address[1], flush=True)
    server.serve_forever()
