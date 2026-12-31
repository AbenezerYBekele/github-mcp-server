"""Command line entry point: python -m pipeline owner/repo [owner/repo ...]"""

import argparse
import asyncio
import logging
import sys
import uuid

from pipeline import transform, warehouse
from pipeline.extract import extract_repo


async def _extract_all(con, repos: list[str], run_id: str) -> bool:
    # A list, not a generator: one failing repo must not stop the others.
    return all([await extract_repo(con, repo, run_id) for repo in repos])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m pipeline", description=__doc__)
    parser.add_argument("repos", nargs="*", metavar="owner/repo", help="repositories to load")
    parser.add_argument("--transform-only", action="store_true", help="rebuild models from raw data, no API calls")
    args = parser.parse_args(argv)
    if bool(args.repos) == args.transform_only:
        parser.error("give at least one owner/repo, or --transform-only on its own")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    log = logging.getLogger("pipeline")

    try:
        with warehouse.connect(warehouse.default_path()) as con:
            repos = list(dict.fromkeys(r.lower() for r in args.repos))
            if repos and not asyncio.run(_extract_all(con, repos, uuid.uuid4().hex)):
                log.error("extraction incomplete; keeping the previously published tables")
                return 1
            transform.build(con)
    except (warehouse.WarehouseError, transform.DataQualityError) as e:
        log.error("%s", e)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
