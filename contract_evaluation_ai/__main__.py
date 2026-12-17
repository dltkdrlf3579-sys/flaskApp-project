"""Run the PostgreSQL-backed assessment worker as a standalone service."""
import argparse
import logging

from .worker import run_external_worker


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    run_external_worker()
