"""Run trusted-domain synchronization against the running instance's backend."""

import argparse
import os
from pathlib import Path
import sys

from active_backend import backend_options


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("instance", choices=("chat-platform", "chat-platform-workspace_b"))
    parser.add_argument("--postgres-config", type=Path,
                        help="Kredensial milik unit sync; hanya sah jika app aktif memakai PostgreSQL")
    args = parser.parse_args()
    options = backend_options(args.instance + ".service")
    if args.postgres_config is not None:
        if not options or not args.postgres_config.is_absolute():
            raise ValueError("Kredensial sync PostgreSQL tidak sesuai backend app aktif")
        options = ["--postgres-config", str(args.postgres_config)]
    environment = os.environ.copy()
    environment.pop("CHAT_POSTGRES_CONFIG", None)
    os.execve(sys.executable, [
        sys.executable, str(Path(__file__).with_name("manage.py")), "sync-trusted-domains",
        "--database", f"/var/lib/{args.instance}/chat.sqlite3", *options,
    ], environment)


if __name__ == "__main__":
    main()
