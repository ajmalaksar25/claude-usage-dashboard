"""Start the installed dashboard, fetch its page and a script once. Run from outside the checkout."""
import socket
import subprocess
import sys
import time
import urllib.request

with socket.socket() as s:  # a free port, so a dashboard already running can't answer for this one
    s.bind(("127.0.0.1", 0))
    PORT = s.getsockname()[1]
URL = f"http://127.0.0.1:{PORT}"
RUN = f"import dashboard; dashboard.PORT = {PORT}; dashboard.main()"

server = subprocess.Popen([sys.executable, "-c", RUN, "--no-browser"])
try:
    deadline = time.monotonic() + 90
    while True:
        try:
            page = urllib.request.urlopen(URL + "/", timeout=5).read()
            break
        except OSError:
            if server.poll() is not None or time.monotonic() > deadline:
                raise
            time.sleep(1)
    assert b"<html" in page, page[:200]
    assert urllib.request.urlopen(URL + "/static/app.js", timeout=5).read()
    print("dashboard served its page")
finally:
    server.terminate()
    server.wait(timeout=30)
