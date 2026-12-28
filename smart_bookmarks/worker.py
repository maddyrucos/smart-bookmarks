"""One-host ingestion worker; can run alongside the HTTP service."""
from __future__ import annotations

import argparse
import logging
import time
from collections import deque

from .config import Settings
from .db import Store
from .knowledge import Model, process_job


def run(settings: Settings, once=False, max_jobs=50, idle_seconds=5):
    store = Store(settings.database, settings.storage)
    model = Model(settings)
    if max_jobs < 1:
        raise ValueError("max_jobs must be positive")
    processed = 0
    owners = deque(settings.tokens)
    while True:
        job = None
        for _ in range(len(owners)):
            owner = owners[0]
            owners.rotate(-1)
            job = store.claim(owner=owner)
            if job:
                break
        if job:
            process_job(store, job, model)
            processed += 1
            if once and processed >= max_jobs:
                return processed
        elif once:
            return processed
        else:
            time.sleep(idle_seconds)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="Drain at most --max-jobs then exit")
    parser.add_argument("--max-jobs", type=int, default=50)
    args = parser.parse_args()
    if args.max_jobs < 1:
        parser.error("--max-jobs must be positive")
    logging.basicConfig(level=logging.INFO)
    run(Settings.from_env(), args.once, args.max_jobs)


if __name__ == "__main__":
    main()
