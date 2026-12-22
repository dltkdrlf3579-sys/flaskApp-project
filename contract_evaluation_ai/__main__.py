"""Run the PostgreSQL-backed assessment worker as a standalone service."""
import argparse
import logging

from .worker import run_external_worker


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--managed", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.managed:
        from .managed_worker import run_managed_worker
        run_managed_worker()
    else:
        run_external_worker()
