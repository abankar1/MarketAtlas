"""
Run the dashboard once without a browser, so the first real page load is fast.

    python -m src.dashboard.warmup --port 8501

start.sh calls this after the server is up and before it opens the browser.
It opens one session over Streamlit's websocket (the same one the browser
uses), asks for a script run with `?warmup=1` and waits for it to finish.
That wakes the database and fills the process-wide caches (date bounds,
index membership, recap, connection pool). The app skips the usage log for
`warmup=1`, so the run doesn't count as a visit.

Best effort: on any failure or timeout it prints a note and exits 0, and
start.sh opens the browser anyway.
"""
from __future__ import annotations

import argparse
import time

from streamlit.proto.BackMsg_pb2 import BackMsg
from streamlit.proto.ForwardMsg_pb2 import ForwardMsg
from websockets.sync.client import connect


def warm(port: int, timeout: float = 60.0) -> float:
    """Run the app once on localhost:`port`; return the seconds it took."""
    started = time.monotonic()
    with connect(
        f"ws://localhost:{port}/_stcore/stream",
        subprotocols=["streamlit"],
        origin=f"http://localhost:{port}",
        open_timeout=10,
        max_size=None,
    ) as ws:
        msg = BackMsg()
        msg.rerun_script.query_string = "warmup=1"
        msg.rerun_script.page_script_hash = ""
        ws.send(msg.SerializeToString())
        while True:
            left = timeout - (time.monotonic() - started)
            if left <= 0:
                raise TimeoutError(f"no script_finished after {timeout:.0f}s")
            data = ws.recv(timeout=left)
            if isinstance(data, str):
                continue
            fwd = ForwardMsg()
            fwd.ParseFromString(data)
            if fwd.WhichOneof("type") == "script_finished":
                return time.monotonic() - started


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("--port", type=int, default=8501)
    ap.add_argument("--timeout", type=float, default=60.0)
    args = ap.parse_args()
    try:
        print(f"Warmed up in {warm(args.port, args.timeout):.1f}s")
    except Exception as exc:  # best effort: never block the launch
        print(f"Warm-up skipped ({type(exc).__name__}: {exc})")


if __name__ == "__main__":
    main()
