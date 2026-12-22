##Bioinformatics Section MDU-PHL
##Written by : Himal Shrestha 

#!/usr/bin/env python3
"""Manage the CPO jobs database, append new isolates idempotently, and stage ST files.

This script validates input reads.tab, contigs.tab, and search.tab files for
consistency, updates both the target sequence type (ST<xx>) directory and the
parent species directory without introducing duplicate isolate IDs, copies the
updated ST files and reference FASTA into the working directory, and prints a
structured summary of added isolates and per-ST counts within the species.

If the database directory structure or any required file is missing, the script
stops without modifying the filesystem and instructs the user to run with
--init and --ref-id.
Version
-------
last updated: 2026-12-21
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

TAB_FILES = ("reads.tab", "contigs.tab", "search.tab")
REF_GLOB = "*-shovill-ref.fa"
LOG_FORMAT = "[%(asctime)s] <%(levelname)s> %(message)s"
LOG_DATEFMT = "%Y-%m-%d %H:%M:%S"

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class InputBundle:
    """Validated input records loaded from reads.tab, contigs.tab, and search.tab."""

    reads_records: list[tuple[str, str]]
    contigs_records: list[tuple[str, str]]
    search_header: str
    search_records: list[tuple[str, str]]


@dataclass(frozen=True)
class UpdateStats:
    """Summary counts for records appended to or skipped in a database directory."""

    reads_added: int
    reads_skipped: int
    contigs_added: int
    contigs_skipped: int
    search_added: int
    search_skipped: int

    @property
    def isolates_added(self) -> int:
        return self.search_added

    @property
    def isolates_skipped(self) -> int:
        return self.search_skipped


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments."""
    epilog = """\
======================================================================================================================================================
Examples:
  Update an existing ST258 database and stage files in the current directory:  
    python3 cpo_job.py -d /path/to/cpo_db -g Klebsiella -s pneumoniae -t 258 -r input_reads.tab -c input_contigs.tab -S input_search.tab

  Initialise a new species or ST directory with a reference isolate:
    python3 cpo_job.py -d /path/to/cpo_db -g Escherichia -s coli -t 131 -r curated_reads.tab -c curated_contigs.tab -S curated_search.tab --init -R <MDU_ID_Ref>

  Stage updated ST files into a specific working directory with debug logging:
    python3 cpo_job.py -d /home/user/cpo_db -g Escherichia -s coli -t 131 -r reads.tab -c contigs.tab -S search.tab -o ./work_st131 -v
"""
    parser = argparse.ArgumentParser(
        prog="cpo_job.py",
        description=(
            "Manage the CPO jobs database, append non-duplicate isolates to "
            "ST and species directories, and copy updated ST files and "
            "reference FASTA to the working directory."
        ),
        epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "-d",
        "--db-dir",
        # required=True,
        default=Path("/home/mdu/analysis/surveillance/cpo"),
        type=Path,
        help="Path to the root CPO jobs database directory (default: /home/mdu/analysis/surveillance/cpo).",
    )
    parser.add_argument(
        "-g",
        "--genus",
        required=True,
        help="Organism genus name (e.g. Klebsiella).",
    )
    parser.add_argument(
        "-s",
        "--species",
        required=True,
        help="Organism species name (e.g. pneumoniae).",
    )
    parser.add_argument(
        "-t",
        "--st",
        required=True,
        type=int,
        help="Sequence type integer of interest (e.g. 258 for directory ST258).",
    )
    parser.add_argument(
        "-r",
        "--reads",
        required=True,
        type=Path,
        help="Path to input reads.tab (headerless TSV; column 1 is isolate ID).",
    )
    parser.add_argument(
        "-c",
        "--contigs",
        required=True,
        type=Path,
        help="Path to input contigs.tab (headerless TSV; column 1 is isolate ID).",
    )
    parser.add_argument(
        "-S",
        "--search",
        required=True,
        type=Path,
        help=(
            "Path to input search.tab (headered TSV; column 1 is isolate ID "
            "and must include an ST column)."
        ),
    )
    parser.add_argument(
        "-o",
        "--outdir",
        default=Path("."),
        type=Path,
        help="Working directory to copy updated ST files and reference FASTA into (default: current directory).",
    )
    parser.add_argument(
        "-i",
        "--init",
        action="store_true",
        help="Initialise missing species/ST directories, reference FASTA, and database .tab files.",
    )
    parser.add_argument(
        "-R",
        "--ref-id",
        default=None,
        help="Reference isolate ID (required with --init) used to resolve <ref-id>-ref.fa via 'mdu contigs'.",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable verbose (DEBUG) logging.",
    )
    return parser.parse_args(argv)


def configure_logging(verbose: bool) -> None:
    """Configure structured console logging."""
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format=LOG_FORMAT,
        datefmt=LOG_DATEFMT,
        force=True,
    )


def format_st_dir_name(st_number: int) -> str:
    """Format an integer sequence type into the canonical ST<xx> directory name."""
    if st_number <= 0:
        raise ValueError(f"--st must be a positive integer, got: {st_number}")
    return f"ST{st_number}"


def read_headerless_tab(
    path: Path, min_cols: int = 2
) -> tuple[list[tuple[str, str]], list[str]]:
    """Read a headerless TSV file and return (records, duplicate_ids).

    Each record is (isolate_id, normalised_line_without_trailing_newline).
    """
    records: list[tuple[str, str]] = []
    seen: set[str] = set()
    duplicates: list[str] = []

    with path.open("r", encoding="utf-8") as handle:
        for line_num, raw_line in enumerate(handle, start=1):
            line = raw_line.rstrip("\r\n")
            if not line.strip():
                continue
            fields = line.split("\t")
            if len(fields) < min_cols:
                raise ValueError(
                    f"Malformed row in {path} (line {line_num}): expected at least "
                    f"{min_cols} tab-separated columns, found {len(fields)}."
                )
            isolate_id = fields[0].strip()
            if not isolate_id:
                raise ValueError(f"Empty isolate ID in {path} (line {line_num}).")
            if isolate_id in seen:
                duplicates.append(isolate_id)
            else:
                seen.add(isolate_id)
            records.append((isolate_id, line))

    return records, duplicates


def read_search_tab(
    path: Path,
) -> tuple[str, list[tuple[str, str, str]], list[str]]:
    """Read a headered search.tab file and return (header, records, duplicate_ids).

    Each record is (isolate_id, st_value, normalised_line_without_trailing_newline).
    """
    header: str | None = None
    st_col_idx: int | None = None
    records: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    duplicates: list[str] = []

    with path.open("r", encoding="utf-8") as handle:
        for line_num, raw_line in enumerate(handle, start=1):
            line = raw_line.rstrip("\r\n")
            if not line.strip():
                continue
            fields = line.split("\t")
            if header is None:
                header = line
                header_cols = [col.strip() for col in fields]
                for idx, col_name in enumerate(header_cols):
                    if col_name.upper() == "ST":
                        st_col_idx = idx
                        break
                if st_col_idx is None:
                    raise ValueError(
                        f"Missing required 'ST' column in header of {path}: {header_cols}"
                    )
                logger.debug(
                    "Found 'ST' column at index %d in %s.", st_col_idx, path
                )
                continue

            if len(fields) <= st_col_idx:
                raise ValueError(
                    f"Malformed row in {path} (line {line_num}): expected column "
                    f"{st_col_idx + 1} for 'ST', found only {len(fields)} columns."
                )
            isolate_id = fields[0].strip()
            if not isolate_id:
                raise ValueError(f"Empty isolate ID in {path} (line {line_num}).")
            st_value = fields[st_col_idx].strip()
            if isolate_id in seen:
                duplicates.append(isolate_id)
            else:
                seen.add(isolate_id)
            records.append((isolate_id, st_value, line))

    if header is None:
        raise ValueError(f"Input search file is empty: {path}")

    return header, records, duplicates


def load_and_validate_inputs(
    reads_path: Path,
    contigs_path: Path,
    search_path: Path,
    target_st: int,
) -> InputBundle:
    """Load and rigorously validate consistency across all three input files."""
    for label, file_path in (
        ("reads.tab", reads_path),
        ("contigs.tab", contigs_path),
        ("search.tab", search_path),
    ):
        if not file_path.is_file():
            raise FileNotFoundError(f"Input {label} file not found: {file_path}")

    reads_records, reads_dups = read_headerless_tab(reads_path, min_cols=2)
    contigs_records, contigs_dups = read_headerless_tab(contigs_path, min_cols=2)
    search_header, search_rows, search_dups = read_search_tab(search_path)

    errors: list[str] = []

    if not reads_records:
        errors.append(f"Input reads.tab contains no records: {reads_path}")
    if not contigs_records:
        errors.append(f"Input contigs.tab contains no records: {contigs_path}")
    if not search_rows:
        errors.append(f"Input search.tab contains no isolate rows: {search_path}")

    if reads_dups:
        errors.append(
            f"Duplicate isolate IDs found in {reads_path}: {', '.join(sorted(set(reads_dups)))}"
        )
    if contigs_dups:
        errors.append(
            f"Duplicate isolate IDs found in {contigs_path}: {', '.join(sorted(set(contigs_dups)))}"
        )
    if search_dups:
        errors.append(
            f"Duplicate isolate IDs found in {search_path}: {', '.join(sorted(set(search_dups)))}"
        )

    reads_ids = {isolate_id for isolate_id, _ in reads_records}
    contigs_ids = {isolate_id for isolate_id, _ in contigs_records}
    search_ids = {isolate_id for isolate_id, _, _ in search_rows}

    if search_ids - reads_ids:
        errors.append(
            "Isolate IDs in search.tab missing from reads.tab: "
            + ", ".join(sorted(search_ids - reads_ids))
        )
    if reads_ids - search_ids:
        errors.append(
            "Isolate IDs in reads.tab missing from search.tab: "
            + ", ".join(sorted(reads_ids - search_ids))
        )
    if search_ids - contigs_ids:
        errors.append(
            "Isolate IDs in search.tab missing from contigs.tab: "
            + ", ".join(sorted(search_ids - contigs_ids))
        )
    if contigs_ids - search_ids:
        errors.append(
            "Isolate IDs in contigs.tab missing from search.tab: "
            + ", ".join(sorted(contigs_ids - search_ids))
        )

    expected_st_str = str(target_st)
    mismatched_st = [
        f"{isolate_id} (ST={st_val or '<empty>'})"
        for isolate_id, st_val, _ in search_rows
        if st_val != expected_st_str
    ]
    if mismatched_st:
        errors.append(
            f"Inconsistent ST values in {search_path} (expected ST={expected_st_str}): "
            + ", ".join(mismatched_st)
        )

    if errors:
        raise ValueError(
            "Input validation failed due to inconsistent inputs:\n  - "
            + "\n  - ".join(errors)
        )

    logger.info(
        "Validated %d consistent isolate(s) for ST%d across reads.tab, contigs.tab, and search.tab.",
        len(search_rows),
        target_st,
    )
    return InputBundle(
        reads_records=reads_records,
        contigs_records=contigs_records,
        search_header=search_header,
        search_records=[(isolate_id, line) for isolate_id, _, line in search_rows],
    )


def check_db_structure(
    species_dir: Path, st_dir: Path
) -> tuple[list[str], Path | None]:
    """Check that species and ST directories and all required files exist.

    Returns (missing_descriptions, ref_fasta_path).
    """
    missing: list[str] = []
    ref_fasta: Path | None = None

    if not species_dir.is_dir():
        missing.append(f"Species directory: {species_dir}")
    else:
        for tab_name in TAB_FILES:
            tab_path = species_dir / tab_name
            if not tab_path.is_file():
                missing.append(f"Species file: {tab_path}")

    if not st_dir.is_dir():
        missing.append(f"ST directory: {st_dir}")
    else:
        for tab_name in TAB_FILES:
            tab_path = st_dir / tab_name
            if not tab_path.is_file():
                missing.append(f"ST file: {tab_path}")

        ref_candidates = sorted(st_dir.glob(REF_GLOB))
        if not ref_candidates:
            missing.append(f"ST reference FASTA ({REF_GLOB}): {st_dir}")
        elif len(ref_candidates) > 1:
            names = ", ".join(p.name for p in ref_candidates)
            raise RuntimeError(
                f"Multiple reference FASTA files found in {st_dir}: {names}. "
                "Expected exactly one *-ref.fa file."
            )
        else:
            ref_fasta = ref_candidates[0]

    return missing, ref_fasta


def fetch_reference_path(ref_id: str) -> Path:
    """Resolve the reference contigs path using 'mdu contigs -s <ID> -a shovill'."""
    cmd = ["mdu", "contigs", "-s", ref_id, "-a", "shovill"]
    logger.info("Locating reference contigs via command: %s", " ".join(cmd))

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(
            "Unable to execute 'mdu contigs': command not found on PATH."
        ) from exc

    if result.returncode != 0:
        stderr_msg = result.stderr.strip() or "<no stderr>"
        raise RuntimeError(
            f"Command '{' '.join(cmd)}' failed with exit code {result.returncode}: "
            f"{stderr_msg}"
        )

    lines = [
        line.strip() for line in result.stdout.splitlines() if line.strip()
    ]
    if not lines:
        raise RuntimeError(
            f"No output returned by '{' '.join(cmd)}' for reference ID '{ref_id}'."
        )

    matched_path: Path | None = None
    for line in lines:
        fields = line.split("\t")
        if len(fields) < 2:
            continue
        if fields[0].strip() == ref_id:
            matched_path = Path(fields[1].strip())
            break

    if matched_path is None:
        first_fields = lines[0].split("\t")
        if len(first_fields) < 2:
            raise RuntimeError(
                f"Unexpected output format from '{' '.join(cmd)}': expected at least "
                f"2 tab-separated columns, got: {lines[0]!r}"
            )
        matched_path = Path(first_fields[1].strip())

    if not matched_path.is_file():
        raise FileNotFoundError(
            f"Reference FASTA path resolved for '{ref_id}' does not exist: {matched_path}"
        )

    logger.debug("Resolved reference FASTA for %s: %s", ref_id, matched_path)
    return matched_path


def initialise_db(
    species_dir: Path,
    st_dir: Path,
    ref_id: str,
    search_header: str,
) -> Path:
    """Idempotently initialise species and ST directories, reference FASTA, and .tab files."""
    species_dir.mkdir(parents=True, exist_ok=True)
    st_dir.mkdir(parents=True, exist_ok=True)
    logger.info("Ensured database directories exist: %s and %s", species_dir, st_dir)

    # target_ref = st_dir / f"{ref_id}-ref.fa"
    # target_ref with REF_GLOB pattern
    target_ref = st_dir / f"{ref_id}{REF_GLOB[1:]}"
    existing_refs = sorted(st_dir.glob(REF_GLOB))

    if target_ref.is_file():
        if len(existing_refs) > 1:
            names = ", ".join(p.name for p in existing_refs)
            raise RuntimeError(
                f"Multiple reference FASTA files found in {st_dir}: {names}."
            )
        logger.info("Reference FASTA already exists; skipping copy: %s", target_ref)
    elif existing_refs:
        existing_names = ", ".join(p.name for p in existing_refs)
        raise RuntimeError(
            f"ST directory {st_dir} already contains a different reference FASTA "
            f"({existing_names}); refusing to add conflicting reference '{target_ref.name}'."
        )
    else:
        source_ref = fetch_reference_path(ref_id)
        shutil.copy2(source_ref, target_ref)
        logger.info("Copied reference FASTA %s -> %s", source_ref, target_ref)

    for target_dir in (species_dir, st_dir):
        for tab_name in ("reads.tab", "contigs.tab"):
            tab_path = target_dir / tab_name
            if not tab_path.exists():
                tab_path.write_text("", encoding="utf-8")
                logger.info("Initialised empty file: %s", tab_path)

        search_path = target_dir / "search.tab"
        if not search_path.exists() or search_path.stat().st_size == 0:
            search_path.write_text(f"{search_header}\n", encoding="utf-8")
            logger.info("Initialised headered file: %s", search_path)

    return target_ref


def file_needs_leading_newline(path: Path) -> bool:
    """Return True if an existing non-empty file does not end with a newline."""
    if not path.exists() or path.stat().st_size == 0:
        return False
    with path.open("rb") as handle:
        handle.seek(-1, os.SEEK_END)
        return handle.read(1) != b"\n"


def append_unique_records(
    target_file: Path,
    records: list[tuple[str, str]],
    has_header: bool,
    expected_header: str | None = None,
) -> tuple[int, int]:
    """Append records whose isolate ID is not already present in target_file.

    Returns (added_count, skipped_count).
    """
    existing_ids: set[str] = set()
    existing_header: str | None = None

    with target_file.open("r", encoding="utf-8") as handle:
        for raw_line in handle:
            line = raw_line.rstrip("\r\n")
            if not line.strip():
                continue
            if has_header and existing_header is None:
                existing_header = line
                continue
            isolate_id = line.split("\t", 1)[0].strip()
            if isolate_id:
                existing_ids.add(isolate_id)

    if has_header and expected_header is not None:
        if existing_header is None:
            target_file.write_text(f"{expected_header}\n", encoding="utf-8")
            existing_header = expected_header
        elif existing_header != expected_header:
            raise ValueError(
                f"Header mismatch in {target_file}:\n"
                f"  Existing: {existing_header}\n"
                f"  Input:    {expected_header}"
            )

    lines_to_append: list[str] = []
    skipped = 0
    for isolate_id, line in records:
        if isolate_id in existing_ids:
            logger.debug(
                "Isolate %s already present in %s; skipping.",
                isolate_id,
                target_file,
            )
            skipped += 1
        else:
            existing_ids.add(isolate_id)
            lines_to_append.append(line)

    if lines_to_append:
        needs_newline = file_needs_leading_newline(target_file)
        with target_file.open("a", encoding="utf-8") as handle:
            if needs_newline:
                handle.write("\n")
            for line in lines_to_append:
                handle.write(f"{line}\n")

    added = len(lines_to_append)
    logger.debug(
        "Updated %s: %d added, %d skipped (duplicate).",
        target_file,
        added,
        skipped,
    )
    return added, skipped


def validate_existing_search_header(
    search_file: Path, expected_header: str
) -> None:
    """Verify an existing non-empty search.tab header matches expected_header."""
    if not search_file.is_file():
        return
    with search_file.open("r", encoding="utf-8") as handle:
        for raw_line in handle:
            line = raw_line.rstrip("\r\n")
            if not line.strip():
                continue
            if line != expected_header:
                raise ValueError(
                    f"Header mismatch in {search_file}:\n"
                    f"  Existing: {line}\n"
                    f"  Input:    {expected_header}"
                )
            return


def update_directory(directory: Path, bundle: InputBundle) -> UpdateStats:
    """Append non-duplicate records across reads.tab, contigs.tab, and search.tab."""
    reads_added, reads_skipped = append_unique_records(
        directory / "reads.tab",
        bundle.reads_records,
        has_header=False,
    )
    contigs_added, contigs_skipped = append_unique_records(
        directory / "contigs.tab",
        bundle.contigs_records,
        has_header=False,
    )
    search_added, search_skipped = append_unique_records(
        directory / "search.tab",
        bundle.search_records,
        has_header=True,
        expected_header=bundle.search_header,
    )

    if len({reads_added, contigs_added, search_added}) > 1:
        logger.warning(
            "Uneven append counts in %s (reads=%d, contigs=%d, search=%d). "
            "Existing database files may have been partially out of sync; "
            "missing entries have now been appended.",
            directory,
            reads_added,
            contigs_added,
            search_added,
        )

    return UpdateStats(
        reads_added=reads_added,
        reads_skipped=reads_skipped,
        contigs_added=contigs_added,
        contigs_skipped=contigs_skipped,
        search_added=search_added,
        search_skipped=search_skipped,
    )


def copy_st_files_to_outdir(
    st_dir: Path, ref_fasta: Path, outdir: Path
) -> list[Path]:
    """Copy updated ST .tab files and reference FASTA into the working directory."""
    outdir.mkdir(parents=True, exist_ok=True)
    sources = [st_dir / name for name in TAB_FILES] + [ref_fasta]
    copied: list[Path] = []

    for src in sources:
        dst = outdir / src.name
        if dst.exists() and os.path.samefile(src, dst):
            logger.debug("Source and destination are the same file; skipping: %s", dst)
        else:
            shutil.copy2(src, dst)
            logger.debug("Copied %s -> %s", src, dst)
        copied.append(dst)

    logger.info(
        "Staged %d file(s) from %s into %s.",
        len(copied),
        st_dir,
        outdir.resolve(),
    )
    return copied


def count_unique_isolates(tab_path: Path, has_header: bool = False) -> int:
    """Count unique non-empty isolate IDs in column 1 of a TSV file."""
    if not tab_path.is_file():
        return 0
    ids: set[str] = set()
    header_seen = False
    with tab_path.open("r", encoding="utf-8") as handle:
        for raw_line in handle:
            line = raw_line.rstrip("\r\n")
            if not line.strip():
                continue
            if has_header and not header_seen:
                header_seen = True
                continue
            isolate_id = line.split("\t", 1)[0].strip()
            if isolate_id:
                ids.add(isolate_id)
    return len(ids)


def st_sort_key(st_name: str) -> tuple[int, int | str]:
    """Natural sort key for ST directory names (e.g. ST11 before ST258)."""
    match = re.fullmatch(r"ST(\d+)", st_name, flags=re.IGNORECASE)
    if match:
        return (0, int(match.group(1)))
    return (1, st_name.lower())


def collect_species_st_counts(
    species_dir: Path,
) -> tuple[int, list[tuple[str, int, str]]]:
    """Collect total isolate count for a species and per-ST isolate counts."""
    species_total = count_unique_isolates(species_dir / "search.tab", has_header=True)
    st_entries: list[tuple[str, int, str]] = []

    for child in sorted(
        (p for p in species_dir.iterdir() if p.is_dir()),
        key=lambda p: st_sort_key(p.name),
    ):
        search_file = child / "search.tab"
        reads_file = child / "reads.tab"
        if not search_file.is_file() and not reads_file.is_file():
            continue
        if search_file.is_file():
            st_count = count_unique_isolates(search_file, has_header=True)
        else:
            st_count = count_unique_isolates(reads_file, has_header=False)
        refs = sorted(child.glob(REF_GLOB))
        ref_label = refs[0].name if refs else "<missing>"
        st_entries.append((child.name, st_count, ref_label))

    return species_total, st_entries


def print_summary(
    genus: str,
    species: str,
    st_name: str,
    ref_fasta: Path,
    outdir: Path,
    st_stats: UpdateStats,
    species_stats: UpdateStats,
    species_total: int,
    st_breakdown: list[tuple[str, int, str]],
) -> None:
    """Print a structured summary of database updates and per-ST isolate counts."""
    species_label = f"{species} (species)"
    label_width = max(len(st_name), len(species_label)) + 2
    separator = "=" * 72
    lines = [
        separator,
        "CPO Jobs Database Update Summary",
        separator,
        f"Organism       : {genus} {species}",
        f"Target ST      : {st_name}",
        f"Reference FASTA: {ref_fasta.name}",
        f"Staged to      : {outdir.resolve()}",
        "-" * 72,
        "Update Results:",
        (
            f"  {st_name:<{label_width}} added={st_stats.isolates_added}  "
            f"skipped_duplicates={st_stats.isolates_skipped}  "
            f"(reads=+{st_stats.reads_added}, contigs=+{st_stats.contigs_added}, "
            f"search=+{st_stats.search_added})"
        ),
        (
            f"  {species_label:<{label_width}} added={species_stats.isolates_added}  "
            f"skipped_duplicates={species_stats.isolates_skipped}  "
            f"(reads=+{species_stats.reads_added}, contigs=+{species_stats.contigs_added}, "
            f"search=+{species_stats.search_added})"
        ),
        "-" * 72,
        f"Species Directory Inventory ({genus} {species} — Total isolates: {species_total}):",
        f"  {'ST':<14} {'Isolates':>10}  {'Reference'}",
        f"  {'-' * 14} {'-' * 10}  {'-' * 30}",
    ]

    for entry_st, count, ref_label in st_breakdown:
        marker = " *" if entry_st == st_name else ""
        lines.append(f"  {entry_st:<14} {count:>10}  {ref_label}{marker}")

    lines.append(separator)
    print("\n".join(lines))


def build_init_hint(args: argparse.Namespace) -> str:
    """Construct an actionable --init command hint for missing DB files."""
    return (
        f"python3 cpo_job.py -d {args.db_dir} -g {args.genus} -s {args.species} "
        f"-t {args.st} -r {args.reads} -c {args.contigs} -S {args.search} "
        f"--init -R <REF_ID>"
    )


def main(argv: list[str] | None = None) -> int:
    """Entry point for cpo_job.py."""
    args = parse_args(argv)
    configure_logging(args.verbose)

    try:
        st_name = format_st_dir_name(args.st)
        species_dir = args.db_dir / args.genus / args.species
        st_dir = species_dir / st_name

        logger.info("Starting cpo_job.py")
        logger.info("  DB directory : %s", args.db_dir)
        logger.info("  Organism     : %s %s (%s)", args.genus, args.species, st_name)
        logger.info("  Inputs       : reads=%s, contigs=%s, search=%s", args.reads, args.contigs, args.search)
        logger.info("  Output dir   : %s", args.outdir)
        logger.info("  Mode         : %s", "init" if args.init else "update")
        if args.ref_id:
            logger.info("  Reference ID : %s", args.ref_id)

        if args.init and not args.ref_id:
            raise ValueError(
                "--ref-id (-R) is required when running with --init (-i)."
            )
        if not args.init and args.ref_id:
            logger.warning("--ref-id is ignored when --init is not specified.")

        bundle = load_and_validate_inputs(
            reads_path=args.reads,
            contigs_path=args.contigs,
            search_path=args.search,
            target_st=args.st,
        )

        if args.init:
            validate_existing_search_header(
                species_dir / "search.tab", bundle.search_header
            )
            validate_existing_search_header(
                st_dir / "search.tab", bundle.search_header
            )
            ref_fasta = initialise_db(
                species_dir=species_dir,
                st_dir=st_dir,
                ref_id=args.ref_id,
                search_header=bundle.search_header,
            )
        else:
            missing, ref_fasta = check_db_structure(species_dir, st_dir)
            if missing or ref_fasta is None:
                missing_list = "\n  - ".join(missing)
                logger.error(
                    "Database structure is incomplete for %s %s (%s). Missing:\n  - %s",
                    args.genus,
                    args.species,
                    st_name,
                    missing_list,
                )
                logger.error(
                    "Please initialise the directory with a reference ID and curated "
                    "reads.tab, contigs.tab, and search.tab:\n  %s",
                    build_init_hint(args),
                )
                return 1
            validate_existing_search_header(
                species_dir / "search.tab", bundle.search_header
            )
            validate_existing_search_header(
                st_dir / "search.tab", bundle.search_header
            )

        st_stats = update_directory(st_dir, bundle)
        species_stats = update_directory(species_dir, bundle)

        copy_st_files_to_outdir(st_dir, ref_fasta, args.outdir)

        species_total, st_breakdown = collect_species_st_counts(species_dir)
        print_summary(
            genus=args.genus,
            species=args.species,
            st_name=st_name,
            ref_fasta=ref_fasta,
            outdir=args.outdir,
            st_stats=st_stats,
            species_stats=species_stats,
            species_total=species_total,
            st_breakdown=st_breakdown,
        )

        logger.info("Done.")
        return 0
    except Exception as exc:
        logger.error("Fatal error: %s", exc)
        if args.verbose:
            logger.exception("Full traceback:")
        return 1


if __name__ == "__main__":
    sys.exit(main())
