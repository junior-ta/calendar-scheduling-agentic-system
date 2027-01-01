"""Start the web interface on IPv4 loopback."""

from argparse import ArgumentParser
from pathlib import Path

import uvicorn

from calendar_web.app import ROOT, create_app


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data")
    parser.add_argument("--log-dir", type=Path, default=ROOT / "runs" / "web")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    app = create_app(data_dir=args.data_dir, log_dir=args.log_dir, port=args.port)
    uvicorn.run(app, host="127.0.0.1", port=args.port, proxy_headers=False, access_log=False)


if __name__ == "__main__":
    main()
