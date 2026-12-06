#!/usr/bin/env python3
"""
The daily run of California's city councils and city ordinances, a routine of its own (docs/cloud_routine.md).

The councils go into chrissoria/ca-city-councils (San Diego by build_sd_council.py; Oakland, Fresno and Salinas by
build_legistar_council.py; Long Beach by build_primegov_board.py, its record in Legistar, which ends in 2023, kept as its
earlier one), and Berkeley's ordinances into berkeley-ordinances. Last, the Capitol World rooms behind their tables are
rebuilt. Each step's failure stops that step only. Each logs its own RESULT line, and this script ends with one of its
own:

    RESULT: ca-cities steps=<n> failed=<names> pushed=<True|False>

    python3 run_ca_cities.py
"""

import logging
import sys

import local_steps

log = logging.getLogger(__name__)

STEPS = (
    ("build_sd_council", [], "San Diego City Council tables"),
    ("build_legistar_council", ["--city", "oakland"], "Oakland council tables"),
    ("build_legistar_council", ["--city", "fresno"], "Fresno council tables"),
    ("build_legistar_council", ["--city", "salinas"], "Salinas council tables"),
    # Long Beach left Legistar in October 2023; its council is read from PrimeGov (its Legistar record is kept as earlier).
    ("build_primegov_board", ["--body", "long-beach-council"], "Long Beach council tables"),
    ("build_berkeley", [], "Berkeley ordinances"),
    # Last: rebuild each Capitol World room (world/<city>/chamber.json.gz) that is now behind its tables.
    ("build_chamber_snapshot", ["--stale", "chrissoria/ca-city-councils"], "Capitol World rooms"),
)


def main(argv=None):
    return local_steps.run("ca-cities", STEPS)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    sys.exit(main())
