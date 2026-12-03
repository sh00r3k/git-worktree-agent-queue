"""Stream dashboard snapshots over authenticated server-sent events."""

import json
import time

from . import dashboard


def stream(handler, query):
    if handler.headers.get("Sec-Fetch-Site") == "cross-site":
        handler.send_error(403, "Same-site dashboard access required")
        return

    # Reconnect periodically to release abandoned clients and reread authorization.
    deadline = time.monotonic() + 60
    handler.close_connection = True
    handler.connection.settimeout(5)
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    try:
        with handler.server.store() as store:
            previous = None
            while time.monotonic() < deadline:
                revision = (
                    store.db.execute("PRAGMA data_version").fetchone()[0],
                    int(time.time() // 60),
                )
                if revision != previous:
                    packet = {
                        "html": dashboard.content_for(
                            store, query, handler.server.config
                        ),
                        "time": dashboard.clock_text(),
                    }
                    handler.wfile.write(f"data: {json.dumps(packet)}\n\n".encode())
                    handler.wfile.flush()
                    previous = revision
                time.sleep(0.5)
    except (ConnectionError, TimeoutError):
        return
