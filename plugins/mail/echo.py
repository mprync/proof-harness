"""Takes any mail and answers with its subject. `plugin check` uses it as the application."""
from email import message_from_bytes, policy
import socketserver


class Talk(socketserver.StreamRequestHandler):
    def handle(self):
        say = lambda text: self.wfile.write(text.encode() + b"\r\n")
        say("220 ready")
        while line := self.rfile.readline():
            if line.startswith(b"DATA"):
                say("354 go on")
                raw = b"".join(iter(self.rfile.readline, b".\r\n"))
                say(f"250 {message_from_bytes(raw, policy=policy.default)['Subject']}")
            elif line.startswith(b"QUIT"):
                return
            else:
                say("550 not you" if line.startswith(b"RCPT TO:<nobody@") else "250 fine")


with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Talk) as server:
    server.daemon_threads = True
    print("smtp://127.0.0.1:%d" % server.server_address[1], flush=True)
    server.serve_forever()
