#!/usr/bin/env python3
"""Copy matching reads and create a distribution table."""

import argparse
import logging
import shutil
import sys
from pathlib import Path

import pandas as pd

LOG_FORMAT = "[%(asctime)s] <%(levelname)s> %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


def parse_args():
    parser = argparse.ArgumentParser(
        description="Prepare reads and a distribution table for matching IDs.",
        epilog=(
            "Example:\n"
            "  python prepare_input_QCTEST.py -r reads.tab -s search.tab\n"
            "  python prepare_input_QCTEST.py --reads reads.tab "
            "--search search.tab --verbose"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("-r", "--reads", required=True, help="Reads TSV file")
    parser.add_argument("-s", "--search", required=True, help="Search TSV file")
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")
    return parser.parse_args()


def prepare_files(reads_file, search_file):
    reads = pd.read_csv(reads_file, sep="\t", header=None, dtype=str, keep_default_na=False)
    if reads.shape[1] != 3:
        raise ValueError("Reads file must contain exactly three columns.")

    reads.columns = ["id", "path_to_read1", "path_to_read2"]
    search = pd.read_csv(search_file, sep="\t", dtype=str, keep_default_na=False)

    missing_columns = {"ISOLATE", "SPECIES_EXP"} - set(search.columns)
    if missing_columns:
        raise ValueError(f"Search file is missing columns: {', '.join(sorted(missing_columns))}")

    if reads["id"].str.strip().eq("").any() or search["ISOLATE"].str.strip().eq("").any():
        raise ValueError("IDs must not be empty.")

    duplicates = reads.loc[reads["id"].duplicated(), "id"].unique()
    if len(duplicates):
        raise ValueError(f"Duplicate reads IDs: {', '.join(duplicates)}")

    reads_ids = set(reads["id"])
    search_ids = set(search["ISOLATE"])
    matching_ids = reads_ids & search_ids

    for label, ids in (
        ("Only in reads", reads_ids - search_ids),
        ("Only in search", search_ids - reads_ids),
    ):
        if ids:
            logging.warning("%s: %s", label, ", ".join(sorted(ids)))

    if not matching_ids:
        logging.warning("No matching IDs; writing an empty distribution table.")

    matching_reads = reads[reads["id"].isin(matching_ids)]
    matching_search = search[search["ISOLATE"].isin(matching_ids)]

    copies = []
    for row in matching_reads.itertuples(index=False):
        if Path(row.id).name != row.id or row.id in {".", ".."}:
            raise ValueError(f"ID cannot be used as a filename: {row.id!r}")
        for read_number, source_name in ((1, row.path_to_read1), (2, row.path_to_read2)):
            source = Path(source_name)
            if not source.is_file():
                raise FileNotFoundError(f"Read file not found: {source}")
            destination = Path.cwd() / f"{row.id}_R{read_number}.fastq.gz"
            copies.append((source, destination))

    # Avoid overwriting an input that is needed by another copy.
    sources = {source.resolve() for source, _ in copies}
    protected = {Path(reads_file).resolve(), Path(search_file).resolve()}
    for source, destination in copies:
        target = destination.resolve()
        if target in protected or (target in sources and target != source.resolve()):
            raise ValueError(f"Destination would overwrite an input file: {destination}")

    table_path = Path.cwd() / "distribute_table.txt"
    if table_path.resolve() in sources | protected:
        raise ValueError(f"Distribution table would overwrite an input file: {table_path}")

    for source, destination in copies:
        if source.resolve() == destination.resolve():
            logging.debug("Already in place: %s", destination)
        else:
            logging.debug("Copying %s to %s", source, destination)
            shutil.copy(source, destination)

    distribute = pd.DataFrame({
        "MDU#": matching_search["ISOLATE"],
        "Species": matching_search["SPECIES_EXP"],
        "Section": "MDDI",
        "MDU Job No": "standard_bacteria",
        "SUB_ID": matching_search["ISOLATE"],
    })
    distribute.to_csv(table_path, sep="\t", index=False)
    logging.info("Prepared %d matching IDs; wrote %s", len(matching_ids), table_path)


def main():
    args = parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format=LOG_FORMAT,
        datefmt=DATE_FORMAT,
    )
    logging.info("Reads: %s; search: %s; output: %s", args.reads, args.search, Path.cwd())

    try:
        prepare_files(args.reads, args.search)
    except Exception as exc:
        logging.error("%s", exc, exc_info=args.verbose)
        return 1

    logging.info("Done.")
    return 0


if __name__ == "__main__":
    sys.exit(main())