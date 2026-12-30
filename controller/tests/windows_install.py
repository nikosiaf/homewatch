"""The project's own side of windows_install.ps1: the commands, the script's download and the reading.

make FOLDER                  the two commands for the example values, as files
serve FOLDER                 homeWatch's static files over HTTPS, at the address the second command got
read FINGERPRINT [SINCE]     read this PC as homeWatch does; with SINCE also what the task wrote after that time
"""

import asyncio
import functools
import os
import ssl
import sys
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import httpx

from homewatch.modules.pinning import fetch_certificate, fingerprint, pinned_context
from homewatch.modules.windows import commands
from homewatch.modules.windows.checks import COLLECTORS
from homewatch.modules.windows.parse import reading
from tests.windows_pc import certificate

# example values: a throwaway password, an address from the documentation range, a name only the hosts file knows
LOGIN = ("homewatch", "correct horse battery")
PORT, HW_IP, HW_PORT = 9182, "192.0.2.10", 5443
HW_URL = f"https://homewatch.example:{HW_PORT}"
WAIT = 120  # the update collector has no result before its first search ends, the task needs up to a minute


def make(folder):
    blocks, err = commands.build(*LOGIN, PORT, HW_IP, HW_URL)
    assert not err, err
    for name in ("install", "task"):
        with open(os.path.join(folder, f"{name}.ps1"), "w", encoding="ascii", newline="") as f:
            f.write(blocks[name])


def serve(folder):
    root = commands.TASK_FILE.removesuffix(commands.TASK_PATH.replace("/", os.sep))
    server = ThreadingHTTPServer(("127.0.0.1", HW_PORT), functools.partial(SimpleHTTPRequestHandler, directory=root))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certificate(folder))
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    server.serve_forever()


def read(shown, since=None):
    pem = asyncio.run(fetch_certificate("127.0.0.1", PORT))
    assert fingerprint(pem) == shown, "the certificate is not the one the command showed"
    url = f"https://127.0.0.1:{PORT}/metrics"
    with httpx.Client(verify=pinned_context(pem), timeout=30, trust_env=False) as http:
        codes = [http.get(url, auth=a).status_code for a in (None, (LOGIN[0], "not the password"), LOGIN)]
        assert codes == [401, 401, 200], f"without, with a wrong and with the right password: {codes}"
        until = time.monotonic() + WAIT
        while True:
            got = reading(http.get(url, auth=LOGIN).raise_for_status().text, ["windows_exporter"])
            failed = [c for c in COLLECTORS if not got["collectors"].get(c)]
            written = since is None or bool(got["task"] and got["task"]["ts"] >= float(since))
            if not failed and written or time.monotonic() > until:
                break
            time.sleep(3)
    print(got)
    assert not failed, f"collectors without success: {failed}"
    assert "Windows" in got["os"]["product"] and got["os"]["build"].isdigit(), got["os"]
    assert got["boot"] < time.time() and got["ram"] > got["ram_free"] > 0
    assert got["hw"]["system_vendor"] and got["cpu"]["threads"] == os.cpu_count() and got["cpu_time"]["total"] > 0
    assert any(v["volume"] == "C:" and v["size"] > v["free"] > 0 for v in got["volumes"]), got["volumes"]
    assert got["drives"] and got["license"] and got["updates"] is not None
    assert got["services"] == {"windows_exporter": "running"}
    if since is not None:
        assert written, "nothing newer from the task is served"
        assert not got["task"]["failed"], f"parts of the task that failed: {got['task']['failed']}"
        assert set(got["task"]["firewall"]) == {"Domain", "Private", "Public"}, got["task"]["firewall"]


if __name__ == "__main__":
    try:
        {"make": make, "serve": serve, "read": read}[sys.argv[1]](*sys.argv[2:])
    except (AssertionError, OSError, httpx.HTTPError) as e:
        sys.exit(f"FAILED: {type(e).__name__}: {e}")
