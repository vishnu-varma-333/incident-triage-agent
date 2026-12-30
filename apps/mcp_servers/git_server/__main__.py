"""Run over stdio: TRIAGE_LEDGER_PATH=... python -m git_server"""

import os
from pathlib import Path

from git_server.server import build_server

if __name__ == "__main__":
    build_server(Path(os.environ["TRIAGE_LEDGER_PATH"])).run()
