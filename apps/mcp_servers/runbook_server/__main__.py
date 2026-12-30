"""Run over stdio: python -m runbook_server"""

from runbook_server.server import build_server

if __name__ == "__main__":
    build_server().run()
