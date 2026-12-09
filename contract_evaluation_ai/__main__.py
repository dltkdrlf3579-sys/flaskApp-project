"""Run the PostgreSQL-backed assessment worker as a standalone service."""
import argparse

from .worker import run_external_worker


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    run_external_worker()
