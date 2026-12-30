"""A stand-in Windows PC for the tests: an HTTPS server with a self-signed certificate and a password, like
windows_exporter with homeWatch's web config."""

import base64
import datetime
import os
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

METRICS = open(os.path.join(os.path.dirname(__file__), "fixtures", "windows_exporter.prom"), encoding="utf-8").read()


def certificate(folder) -> str:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "DESK-PC")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=30)).sign(key, hashes.SHA256()))
    path = os.path.join(str(folder), f"{cert.serial_number}.pem")
    with open(path, "wb") as f:
        f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                  serialization.NoEncryption()) + cert.public_bytes(serialization.Encoding.PEM))
    return path


class PC:
    def __init__(self, folder, username="homewatch", password="correct horse battery", port=0):
        self.folder, self.text, self.seen = folder, METRICS, []
        self.frozen, self.awake = "", threading.Event()
        self.awake.set()
        want = "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()
        pc = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                pc.seen.append((self.path, self.headers.get("Authorization", "")))
                if pc.frozen == "answer":
                    pc.awake.wait()
                ok = self.headers.get("Authorization") == want
                body = pc.text.encode() if ok else b"Unauthorized"
                self.send_response(200 if ok else 401)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        class Server(ThreadingHTTPServer):
            daemon_threads = True

            def get_request(self):
                if pc.frozen == "handshake":  # the system still accepts the connection, nobody talks on it
                    pc.awake.wait()
                return super().get_request()

            def handle_error(self, *a):  # a refused certificate ends the connection: expected here
                pass

        self.server = Server(("127.0.0.1", port), Handler)
        self.port = self.server.server_address[1]
        self.address = f"127.0.0.1:{self.port}"
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certificate(folder))
        self.server.socket = ctx.wrap_socket(self.server.socket, server_side=True)
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()

    def sleep(self, at: str):
        """Asleep with the network side still up: connections are accepted, but nothing comes after that ("handshake"),
        or nothing after the TLS handshake ("answer")."""
        self.awake.clear()
        self.frozen = at

    def wake(self):
        self.frozen = ""
        self.awake.set()

    def close(self):
        self.wake()
        self.server.shutdown()
        self.server.server_close()

    def again(self):
        """The same PC reinstalled: same address, another certificate."""
        self.close()
        return PC(self.folder, port=self.port)
