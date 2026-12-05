"""Entry point: python -m tea_review.run"""
from __future__ import annotations

import argparse
import os

from .app import db
from .app.server import build_server


def main() -> None:
    ap = argparse.ArgumentParser(description="Tea review station HTTP backend")
    ap.add_argument("--host", default=os.environ.get("TEA_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int,
                    default=int(os.environ.get("TEA_PORT", "8080")))
    ap.add_argument("--db", default=os.environ.get("TEA_DB", "tea_review.db"))
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    conn = db.connect(args.db)
    db.init_schema(conn)
    db.seed_data(conn)
    conn.close()

    server = build_server(args.host, args.port, args.db, args.verbose)
    print(f"tea review backend listening on http://{args.host}:{args.port} "
          f"(db={args.db})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
