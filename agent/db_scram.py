"""SCRAM sign-in (RFC 5802), the client's side. Every server that offers it wraps the same texts differently."""
import base64
import hashlib
import hmac
import secrets

if __package__:
    from .db_wire import need
else:
    from db_wire import need


class Scram:
    def __init__(self, algorithm, user, password):
        self.algorithm, self.password = algorithm, password
        self.nonce = base64.b64encode(secrets.token_bytes(18))
        self.start = b"n=" + user.replace("=", "=3D").replace(",", "=2C").encode() + b",r=" + self.nonce

    def first(self):
        return b"n,," + self.start

    def mac(self, key, data):
        return hmac.digest(key, data, self.algorithm)

    def answer(self, challenge):
        """Prove that this side knows the password, without sending it."""
        fields = self.fields(challenge)
        need(fields[b"r"].startswith(self.nonce) and fields[b"r"] != self.nonce, "the server reused a sign-in challenge")
        rounds = int(fields[b"i"])
        need(rounds >= 4096, "the server asks for a sign-in that is too weak")
        salted = hashlib.pbkdf2_hmac(self.algorithm, self.password, base64.b64decode(fields[b"s"]), rounds)
        final = b"c=biws,r=" + fields[b"r"]
        signed = b",".join((self.start, challenge, final))
        key = self.mac(salted, b"Client Key")
        proof = bytes(a ^ b for a, b in zip(key, self.mac(hashlib.new(self.algorithm, key).digest(), signed)))
        self.expected = self.mac(self.mac(salted, b"Server Key"), signed)
        return final + b",p=" + base64.b64encode(proof)

    def verify(self, final):
        need(hmac.compare_digest(base64.b64decode(self.fields(final).get(b"v", b"")), self.expected),
             "the server failed to prove its identity")

    @staticmethod
    def fields(text):
        return dict(item.split(b"=", 1) for item in text.split(b","))
