"""Run the single owner of a shared Nimbus runtime directory."""

import argparse
import fcntl
import logging
import os
from pathlib import Path

from aiohttp import web
from llm_nimbus.server.sockets import bind_unix_socket

from .contract import runtime_dir
from .daemon import Manager, _cleanup_stale_socket


def main() -> None:
    """Serve the local control socket while holding the manager lock."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime-dir", type=Path, default=runtime_dir())
    directory = parser.parse_args().runtime_dir.absolute()
    logging.basicConfig(level=logging.INFO)
    os.umask(0o077)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / "manager.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise SystemExit("A Nimbus manager already owns this directory") from exc
        # Docker creates an empty named volume with mode 0755. Do not
        # change permissions on an arbitrary user-supplied runtime path.
        if directory == Path("/run/nimbus"):
            directory.chmod(0o700)
        control = directory / "manager.sock"
        _cleanup_stale_socket(control)
        with bind_unix_socket(control) as sock:
            web.run_app(Manager(directory).app(), sock=sock, access_log=None, print=None)


if __name__ == "__main__":
    main()
