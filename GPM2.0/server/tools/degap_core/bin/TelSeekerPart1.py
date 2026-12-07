#!/usr/bin/env python3
"""
TelSeekerPart1.py - Extract terminal telomeric reads

Algorithm:
- Check both physical read ends.
- The checked length at each end is --tel-n * len(motif).
- Greedily scan motif-length units against motif rotations and reverse
  complement rotations.
- On a hit, jump by motif length; on a miss, slide one base.
- Classify a read as telomeric when hits / tel_n >= --tel-r.
- --tel-mm controls whether each motif-length unit allows 0 or 1 mismatch.

Input:
    - Reads split into fragments in: --out/hifi_reads_part/ and/or --out/ont_reads_part/
    
Output:
    - --out/part1.telo.reads/left.telo.reads.fa   # Left telomeric reads
    - --out/part1.telo.reads/right.telo.reads.fa  # Right telomeric reads  
    - --out/part1.telo.reads/part1.log            # Processing log

Usage:
    python TelSeekerPart1.py --motif TTAGGG --out output_dir -t 100
"""

import os
import sys
import argparse
import glob
import subprocess
import tempfile
import shutil
import math
import re
from functools import lru_cache
from pathlib import Path
from typing import List
from Bio import SeqIO
from Bio.SeqRecord import SeqRecord
from Bio.Seq import Seq


def calculate_trc(*args, **kwargs):
    # Compatibility entry point; read-shard workers do not need plotting dependencies.
    from TelSeekerCheck import calculate_trc as calculate
    return calculate(*args, **kwargs)


# ===== Motif Filtering Functions =====

def get_reverse_complement(motif: str) -> str:
    """
    Get reverse complement of motif
    
    Args:
        motif: DNA motif
    
    Returns:
        Reverse complement sequence
    """
    return str(Seq(motif).reverse_complement())


def count_exact_motif_matches(sequence: str, motif: str, include_reverse_complement: bool = True) -> int:
    """
    Count exact matches of motif in sequence (non-overlapping)
    Considers both forward motif and its reverse complement
    Returns the maximum count between forward and reverse complement
    
    Args:
        sequence: DNA sequence to search
        motif: Exact motif to search for (e.g., 'TTAGGG')
        include_reverse_complement: Whether to also count reverse complement
    
    Returns:
        Maximum number of non-overlapping exact matches (max of forward and RC)
    """
    sequence = sequence.upper()
    motif = motif.upper()
    
    # Count forward motif (non-overlapping)
    forward_count = sequence.count(motif)
    
    # Count reverse complement if requested and take the maximum
    if include_reverse_complement:
        rc_motif = get_reverse_complement(motif)
        # Only check RC if it's different from forward
        if rc_motif != motif:
            rc_count = sequence.count(rc_motif)
            return max(forward_count, rc_count)
    
    return forward_count


def motif_rotations(motif: str) -> List[str]:
    """Return all cyclic rotations of a motif."""
    motif = (motif or "").upper()
    if not motif:
        return []
    doubled = motif + motif
    return sorted({doubled[i:i + len(motif)] for i in range(len(motif))})


def _hamming_distance(seq1: str, seq2: str) -> int:
    return sum(base1 != base2 for base1, base2 in zip(seq1, seq2))


def _matches_any_motif_unit(kmer: str, patterns: set, mismatch: int) -> bool:
    if mismatch == 0:
        return kmer in patterns
    return any(_hamming_distance(kmer, pattern) <= mismatch for pattern in patterns)


@lru_cache(maxsize=64)
def _exact_units(patterns, width):
    # All alternatives have the same width. finditer makes exactly the same
    # leftmost, non-overlapping choices as a slide-one / jump-width scan.
    return re.compile('|'.join(re.escape(p) for p in sorted(patterns) if len(p) == width) or '(?!)')


@lru_cache(maxsize=64)
def _one_mismatch_units(patterns, width):
    # One wildcard describes the entire exact Hamming-1 neighbourhood,
    # including ambiguous bases. All alternatives consume exactly one unit.
    variants = {re.escape(p[:i]) + '(?s:.)' + re.escape(p[i+1:])
                for p in patterns for i in range(width)}
    return re.compile('|'.join(sorted(variants)) or '(?!)')


@lru_cache(maxsize=64)
def _screen_words(patterns, width, mismatch):
    """Each admissible non-overlapping unit contains at least one screen word."""
    q = width // 2
    if mismatch:
        # At most one of these two disjoint exact halves can be damaged.
        return tuple(sorted({w for p in patterns for w in (p[:q], p[q:])}))
    choices = {p: {p[i:i+q] for i in range(width-q+1)} for p in patterns}
    words = []
    while choices:
        word = min(set.union(*choices.values()), key=lambda w: (-sum(w in v for v in choices.values()), w))
        words.append(word)
        choices = {p:v for p,v in choices.items() if word not in v}
    return tuple(words)


def _cannot_pass(left, right, motif, repeats, ratio, mismatch):
    # This is a pass/fail upper bound ONLY. Never substitute it for exact
    # counts in classify_read_by_terminal_telomere or the second filter.
    width = len(motif)
    if not (2 <= width <= 12 and mismatch in (0, 1) and repeats > 0 and 0 < ratio <= 1):
        return False
    threshold = math.ceil(repeats * ratio)
    for pats in _strand_patterns(motif):
        words = _screen_words(pats, width, mismatch)
        if any(sum(term.count(w) for w in words) >= threshold for term in (left, right)):
            return False
    return True


def count_terminal_telomere_hits(sequence: str, patterns: set,
                                 motif_length: int, mismatch: int = 0) -> int:
    """
    Count motif units in one terminal sequence with greedy non-overlapping hits.

    On a hit, the scanner jumps by motif_length. On a miss, it slides one base
    and tests the next motif_length-bp window.
    """
    if motif_length <= 0:
        return 0

    seq_str = (sequence or "").upper()
    if mismatch == 0:
        return sum(1 for _ in _exact_units(frozenset(patterns), motif_length).finditer(seq_str))
    if mismatch == 1 and motif_length <= 12 and all(len(p) == motif_length for p in patterns):
        regex = _one_mismatch_units(frozenset(patterns), motif_length)
        return sum(1 for _ in regex.finditer(seq_str))
    hits = 0
    pos = 0
    while pos + motif_length <= len(seq_str):
        kmer = seq_str[pos:pos + motif_length]
        if _matches_any_motif_unit(kmer, patterns, mismatch):
            hits += 1
            pos += motif_length
        else:
            pos += 1
    return hits


@lru_cache(maxsize=32)
def _strand_patterns(motif):
    return (frozenset(motif_rotations(motif)),
            frozenset(motif_rotations(get_reverse_complement(motif))))


def classify_read_by_terminal_telomere(sequence: str, motif: str,
                                       tel_n: int = 100,
                                       tel_r: float = 0.6,
                                       tel_mm: int = 0) -> dict:
    """
    Classify one read from motif-rotation content at the two physical read ends.

    A read side passes when hits / tel_n >= tel_r in either terminal sequence,
    where each terminal sequence has length tel_n * len(motif).
    """
    if tel_n <= 0:
        raise ValueError("tel_n must be greater than 0")
    if not (0 < tel_r <= 1):
        raise ValueError("tel_r must be in the interval (0, 1]")
    if tel_mm not in {0, 1}:
        raise ValueError("tel_mm must be 0 or 1")

    seq_str = sequence or ""
    motif_forward = (motif or "").upper()
    motif_length = len(motif_forward)
    if motif_length == 0:
        return {
            "passed": False,
            "side": None,
            "right_pass": False,
            "left_pass": False,
            "forward_hits": 0,
            "reverse_hits": 0,
            "required_hits": 0,
            "terminal_len": 0,
            "forward_ratio": 0.0,
            "reverse_ratio": 0.0,
        }

    terminal_len = min(len(seq_str), tel_n * motif_length)
    left_terminal = seq_str[:terminal_len]
    right_terminal = seq_str[-terminal_len:] if terminal_len > 0 else ""

    forward_patterns, reverse_patterns = _strand_patterns(motif_forward)
    required_hits = math.ceil(tel_n * tel_r)

    terminal_sequences = [left_terminal]
    if right_terminal != left_terminal:
        terminal_sequences.append(right_terminal)

    best_forward_hits = max(
        count_terminal_telomere_hits(term, forward_patterns, motif_length, tel_mm)
        for term in terminal_sequences
    )
    best_reverse_hits = max(
        count_terminal_telomere_hits(term, reverse_patterns, motif_length, tel_mm)
        for term in terminal_sequences
    )

    right_pass = best_forward_hits >= required_hits
    left_pass = best_reverse_hits >= required_hits

    if right_pass and (not left_pass or best_forward_hits >= best_reverse_hits):
        passed = True
        side = "right"
    elif left_pass:
        passed = True
        side = "left"
    else:
        passed = False
        side = None

    return {
        "passed": passed,
        "side": side,
        "right_pass": right_pass,
        "left_pass": left_pass,
        "forward_hits": best_forward_hits,
        "reverse_hits": best_reverse_hits,
        "required_hits": required_hits,
        "terminal_len": terminal_len,
        "forward_ratio": best_forward_hits / tel_n,
        "reverse_ratio": best_reverse_hits / tel_n,
    }


def shard_name(path):
    if isinstance(path, tuple):
        kind, index, *_ = path
        return f'{kind}-range-{index:08d}.fa'
    path = Path(path)
    # CGAT deliberately uses identical ordered chunk names for both technologies.
    parent = path.parent.name
    return f'{parent}-{path.name}' if parent in ('hifi_reads_part', 'ont_reads_part') else path.name


def scan_shard(source, directory, motif, tel_n, tel_r, tel_mm):
    name = shard_name(source)
    total = left = right = both = 0
    with (directory / ('left_' + name)).open('w') as left_out, (directory / ('right_' + name)).open('w') as right_out:
        if isinstance(source, tuple):
            from ReadStore import identity, iter_fasta_range
            from Bio.Seq import Seq
            _, _, fasta, lo, hi, expected, stamp = source
            if identity(os.stat(fasta)) != stamp:
                raise ValueError('FASTA changed since range planning')
            records = (SeqRecord(Seq(seq), id=key, name=key, description=desc)
                       for key, desc, seq in iter_fasta_range(fasta, lo, hi))
        else:
            records = SeqIO.parse(source, 'fasta')
        for record in records:
            total += 1
            width = tel_n * len(motif)
            if _cannot_pass(str(record.seq[:width]).upper(), str(record.seq[-width:]).upper(),
                            motif.upper(), tel_n, tel_r, tel_mm):
                continue
            result = classify_read_by_terminal_telomere(str(record.seq), motif, tel_n, tel_r, tel_mm)
            if result['left_pass']:
                SeqIO.write(record, left_out, 'fasta')
                left += 1
            if result['right_pass']:
                SeqIO.write(record, right_out, 'fasta')
                right += 1
            both += int(result['left_pass'] and result['right_pass'])
    if isinstance(source, tuple) and (identity(os.stat(fasta)) != stamp or total != expected):
        raise ValueError('FASTA changed during logical scan')
    (directory / ('stats_' + name + '.txt')).write_text(f'total={total}\nleft={left}\nright={right}\nboth={both}\n')


class TeloReadsExtractor:
    """Extract telomeric reads from split read files using terminal read-end ratios."""
    
    def __init__(self, output_dir: str, motif: str, threads: int = 20,
                 trc_threshold: float = None, check_length: int = None,
                 batch_size: int = 1000, enable_second_filter: bool = None,
                 min_motif_count: int = None, overlapping: bool = False,
                 read_window_size: int = None,
                 min_window_repeats: int = None,
                 min_window_density: float = None,
                 tel_n: int = 100,
                 tel_r: float = 0.6,
                 tel_mm: int = 0):
        """
        Initialize TeloReadsExtractor

        Args:
            output_dir: Output directory (where DEGAP placed reads_part/)
            motif: Telomere repeat motif (e.g., TTAGGG)
            threads: Number of threads for parallel processing (-t parameter)
            trc_threshold: Compatibility option; terminal-ratio mode ignores it
            check_length: Compatibility option; terminal-ratio mode ignores it
            batch_size: Compatibility option; each worker now streams records
            enable_second_filter: Enable second-level terminal-ratio filtering
            min_motif_count: Compatibility option; terminal-ratio mode ignores it
            overlapping: Compatibility option; terminal-ratio mode ignores it
            read_window_size: Compatibility option; terminal-ratio mode ignores it
            min_window_repeats: Compatibility option; terminal-ratio mode ignores it
            min_window_density: Compatibility option; terminal-ratio mode ignores it
            tel_n: Number of motif units checked at each read end
            tel_r: Minimum terminal hit ratio (hits / tel_n)
            tel_mm: Allowed mismatches per motif-length unit, either 0 or 1
        """
        self.output_dir = output_dir
        self.motif = motif.upper()
        self.threads = threads
        self.kmer_length = len(motif) - 2
        self.batch_size = batch_size
        self.enable_second_filter = True if enable_second_filter is None else enable_second_filter
        if tel_n <= 0:
            raise ValueError("tel_n must be greater than 0")
        if not (0 < tel_r <= 1):
            raise ValueError("tel_r must be in the interval (0, 1]")
        if tel_mm not in {0, 1}:
            raise ValueError("tel_mm must be 0 or 1")
        self.tel_n = tel_n
        self.tel_r = tel_r
        self.tel_mm = tel_mm

        # Direction marker labels retained for logs and output naming.
        self.pat_right = self.motif * 2  # e.g., TTAGGGTTAGGG
        self.pat_left = get_reverse_complement(self.pat_right)  # e.g., CCCTAACCCTAA

        # Locate reads_part directories
        self.hifi_reads_part_dir = os.path.join(output_dir, "hifi_reads_part")
        self.ont_reads_part_dir = os.path.join(output_dir, "ont_reads_part")
        
        # Output directory
        self.telo_reads_dir = os.path.join(output_dir, "part1.telo.reads")
        os.makedirs(self.telo_reads_dir, exist_ok=True)
        
        # Output files - Level 1 (temp files)
        self.temp_left_output = os.path.join(self.telo_reads_dir, "temp1.left.telo.reads.fa")
        self.temp_right_output = os.path.join(self.telo_reads_dir, "temp1.right.telo.reads.fa")
        self.temp_left_hifi = os.path.join(self.telo_reads_dir, "temp1.left.hifi.fa")
        self.temp_left_ont = os.path.join(self.telo_reads_dir, "temp1.left.ont.fa")
        self.temp_right_hifi = os.path.join(self.telo_reads_dir, "temp1.right.hifi.fa")
        self.temp_right_ont = os.path.join(self.telo_reads_dir, "temp1.right.ont.fa")
        
        # Output files - Level 2 final outputs
        self.left_output = os.path.join(self.telo_reads_dir, "left.telo.reads.fa")
        self.right_output = os.path.join(self.telo_reads_dir, "right.telo.reads.fa")
        
        # Platform-specific output files (for Global file creation)
        self.left_hifi_output = os.path.join(self.telo_reads_dir, "left.telo.reads.hifi.fa")
        self.left_ont_output = os.path.join(self.telo_reads_dir, "left.telo.reads.ont.fa")
        self.right_hifi_output = os.path.join(self.telo_reads_dir, "right.telo.reads.hifi.fa")
        self.right_ont_output = os.path.join(self.telo_reads_dir, "right.telo.reads.ont.fa")
        
        # Output files - Global merged outputs
        self.global_left_output = os.path.join(self.telo_reads_dir, "Global.left.telo.reads.fa")
        self.global_right_output = os.path.join(self.telo_reads_dir, "Global.right.telo.reads.fa")
        
        # Output files - Level 2 failed (temp files)
        self.temp_left_failed = os.path.join(self.telo_reads_dir, "temp2.left.telo.reads.filter.failed.fa")
        self.temp_right_failed = os.path.join(self.telo_reads_dir, "temp2.right.telo.reads.filter.failed.fa")
        
        self.log_file = os.path.join(self.telo_reads_dir, "part1.log")
        
        # Statistics
        self.stats = {
            'total_reads': 0,
            'left_telo': 0,
            'right_telo': 0,
            'both_telo': 0,
            'non_telo': 0
        }
        
        # Second filter statistics
        self.filter_stats = {
            'left': {'total': 0, 'passed': 0, 'failed': 0},
            'right': {'total': 0, 'passed': 0, 'failed': 0}
        }
        
    def run(self):
        """Run the complete telomeric reads extraction workflow"""
        print(f"[Part1-NEW] Starting telomeric reads extraction...")
        print(f"  Motif: {self.motif}")
        print(f"  Window markers:")
        print(f"    Right (forward): {self.pat_right}")
        print(f"    Left (reverse):  {self.pat_left}")
        print(f"  Scan mode: terminal_ratio")
        print(f"  Terminal units (--tel-n): {self.tel_n}")
        print(f"  Terminal ratio (--tel-r): {self.tel_r}")
        print(f"  Terminal mismatch (--tel-mm): {self.tel_mm}")
        print(f"  Terminal length per end: {self.tel_n * len(self.motif)} bp")
        print(f"  Threads: {self.threads}")
        print("  Shard scan: streaming one record at a time")
        print(f"  Output order: Platform-grouped, reads sorted by ID within each platform")
        print()
        
        # Find all split read files
        split_files = self._find_split_files()
        
        if not split_files:
            print(f"[Part1-NEW] ERROR: No split read files found in:")
            print(f"  {self.hifi_reads_part_dir}")
            print(f"  {self.ont_reads_part_dir}")
            print(f"  Please run DEGAP.py first to create these directories.")
            sys.exit(1)
        
        print(f"[Part1-NEW] Found {len(split_files)} split read files")
        
        # Process split files in parallel
        self._process_split_files_parallel(split_files)
        
        # Merge results
        self._merge_results()
        
        # Apply second-level filter if enabled
        if self.enable_second_filter:
            self._apply_second_filter()
        
        # Create Global merged files
        if self.enable_second_filter:
            self._create_global_files()
        
        # Write log
        self._write_log()
        
        # Print summary
        self._print_summary()
        
        print(f"\n[Part1-NEW] Complete! Results saved to: {self.telo_reads_dir}")
        
    def _find_split_files(self):
        """Find all split read files and categorize by platform"""
        self.hifi_files = []  # Store HiFi files separately
        self.ont_files = []   # Store ONT files separately
        
        # Check HiFi reads_part
        if os.path.exists(self.hifi_reads_part_dir):
            hifi_files = sorted(glob.glob(os.path.join(self.hifi_reads_part_dir, "*.fa*")))
            self.hifi_files = hifi_files
            print(f"[Part1-NEW] Found {len(hifi_files)} HiFi split files")
        
        # Check ONT reads_part
        if os.path.exists(self.ont_reads_part_dir):
            ont_files = sorted(glob.glob(os.path.join(self.ont_reads_part_dir, "*.fa*")))
            self.ont_files = ont_files
            print(f"[Part1-NEW] Found {len(ont_files)} ONT split files")
        
        from ReadStore import working_fasta, identity, plan_fai_ranges
        for kind in ('hifi', 'ont'):
            files = getattr(self, kind+'_files')
            if not files:
                path = working_fasta(self.output_dir, kind)
                if path.is_file():
                    stamp = identity(path.stat())
                    ranges = plan_fai_ranges(path, num_ranges=max(1, 4*int(self.threads)),
                                             directory=self.output_dir)
                    files.extend((kind, i, path, lo, hi, n, stamp) for i, lo, hi, n in ranges or [(0, 0, 0, 0)])
        return self.hifi_files + self.ont_files
    
    def _process_split_files_parallel(self, split_files):
        """Process split files using GNU parallel"""
        print(f"\n[Part1-NEW] Processing {len(split_files)} files with {self.threads} threads...")

        # Create temporary directory
        temp_dir = os.path.join(self.telo_reads_dir, "temp_parallel")
        os.makedirs(temp_dir, exist_ok=True)

        if any(isinstance(p, tuple) for p in split_files):
            from concurrent.futures import ProcessPoolExecutor
            with ProcessPoolExecutor(max_workers=min(int(self.threads), len(split_files))) as pool:
                futures = [pool.submit(scan_shard, p, Path(temp_dir), self.motif, self.tel_n,
                                       self.tel_r, self.tel_mm) for p in split_files]
                for future in futures:
                    future.result()
            return
        script = self._create_processing_script(temp_dir)
        file_list = Path(temp_dir) / 'file_list.txt'
        file_list.write_text(''.join(f'{p}\n' for p in split_files))
        subprocess.run(['parallel', '--will-cite', '-j', str(self.threads), sys.executable,
                        script, '{}', '::::', str(file_list)], check=True)

    def _create_processing_script(self, temp_dir):
        # Import the same classifier used by pass two; do not generate a second
        # implementation of motif matching or retain batches of long reads.
        path = Path(temp_dir) / 'process_single_file.py'
        path.write_text(f"""import sys
from pathlib import Path
sys.path.insert(0, {str(Path(__file__).resolve().parent)!r})
from TelSeekerPart1 import scan_shard

def patterns_to_search_topsicle(*args):
    from TelSeekerCheck import patterns_to_search_topsicle as patterns
    return patterns(*args)

if __name__ == '__main__':
    scan_shard(sys.argv[1], Path({str(temp_dir)!r}), {self.motif!r}, {self.tel_n}, {self.tel_r}, {self.tel_mm})
""")
        return str(path)

    def _merge_results(self):
        temp_dir = Path(self.telo_reads_dir) / 'temp_parallel'
        # Read only expected shards, not stale scratch from an interrupted run.
        for path in self.hifi_files + self.ont_files:
            stats = dict(line.split('=') for line in (temp_dir / ('stats_' + shard_name(path) + '.txt')).read_text().splitlines())
            for key, name in [('total', 'total_reads'), ('left', 'left_telo'), ('right', 'right_telo'), ('both', 'both_telo')]:
                self.stats[name] += int(stats[key])
        self.stats['non_telo'] = self.stats['total_reads'] - self.stats['left_telo'] - self.stats['right_telo'] + self.stats['both_telo']
        for side in ('left', 'right'):
            with open(getattr(self, f'temp_{side}_output'), 'wb') as combined:
                for kind in ('hifi', 'ont'):
                    with open(getattr(self, f'temp_{side}_{kind}'), 'wb') as platform:
                        for path in getattr(self, f'{kind}_files'):
                            with (temp_dir / (side + '_' + shard_name(path))).open('rb') as src:
                                for block in iter(lambda: src.read(1024 * 1024), b''):
                                    combined.write(block)
                                    platform.write(block)

        # Clean up temporary directory
        try:
            shutil.rmtree(temp_dir)
            print(f"[Part1-NEW] Temporary files cleaned up")
        except Exception as e:
            print(f"[Part1-NEW] Warning: Could not remove temp directory: {e}")
    
    def _apply_second_filter(self):
        """Apply second-level terminal telomere ratio filter to telomeric reads"""
        print(f"\n[Part1-NEW] Applying second-level terminal telomere ratio filter...")
        print(f"  Motif: {self.motif}")
        print(f"  Reverse complement: {get_reverse_complement(self.motif)}")
        print(f"  Terminal units (--tel-n): {self.tel_n}")
        print(f"  Terminal ratio (--tel-r): {self.tel_r}")
        print(f"  Terminal mismatch (--tel-mm): {self.tel_mm}")
        print()
        
        # Filter left telomeric reads - check anywhere in sequence
        left_stats = self._filter_reads_by_motif_count(
            input_file=self.temp_left_output,
            output_file=self.left_output,
            failed_file=self.temp_left_failed,
            side='left'
        )
        
        # Filter right telomeric reads - check anywhere in sequence
        right_stats = self._filter_reads_by_motif_count(
            input_file=self.temp_right_output,
            output_file=self.right_output,
            failed_file=self.temp_right_failed,
            side='right'
        )
        
        # Filter platform-specific files (HiFi)
        print(f"\n[Part1-NEW] Filtering platform-specific files...")
        self._filter_reads_by_motif_count(
            input_file=self.temp_left_hifi,
            output_file=self.left_hifi_output,
            failed_file=None,  # Don't save failed for platform files
            side='left-hifi'
        )
        self._filter_reads_by_motif_count(
            input_file=self.temp_right_hifi,
            output_file=self.right_hifi_output,
            failed_file=None,
            side='right-hifi'
        )
        
        # Filter platform-specific files (ONT)
        self._filter_reads_by_motif_count(
            input_file=self.temp_left_ont,
            output_file=self.left_ont_output,
            failed_file=None,
            side='left-ont'
        )
        self._filter_reads_by_motif_count(
            input_file=self.temp_right_ont,
            output_file=self.right_ont_output,
            failed_file=None,
            side='right-ont'
        )
        
        # Store filter statistics
        self.filter_stats['left'] = left_stats
        self.filter_stats['right'] = right_stats
        
        # Clean up temp files
        self._cleanup_temp_files()
        
        print(f"[Part1-NEW] Second-level filtering complete")
    
    def _filter_reads_by_motif_count(self, input_file: str, output_file: str, 
                                      failed_file: str, side: str) -> dict:
        """
        Filter reads based on terminal motif-rotation ratio
        
        Args:
            input_file: Input FASTA file (temp1 files)
            output_file: Output filtered FASTA file (final files)
            failed_file: Output file for failed reads (temp2 files)
            side: 'left' or 'right'
        
        Returns:
            Dictionary with statistics
        """
        if not os.path.exists(input_file):
            return {'total': 0, 'passed': 0, 'failed': 0}
        
        if os.path.getsize(input_file) == 0:
            return {'total': 0, 'passed': 0, 'failed': 0}
        
        print(f"[Filter] Processing {side} telomeric reads...")
        
        total_reads = 0
        passed_reads = 0
        passed_records = []
        failed_records = []
        
        with open(input_file, 'r') as f:
            for record in SeqIO.parse(f, 'fasta'):
                total_reads += 1
                seq_str = str(record.seq)
                
                terminal_result = classify_read_by_terminal_telomere(
                    seq_str,
                    self.motif,
                    self.tel_n,
                    self.tel_r,
                    self.tel_mm,
                )
                tel_hits = max(
                    terminal_result["forward_hits"],
                    terminal_result["reverse_hits"],
                )
                tel_ratio = max(
                    terminal_result["forward_ratio"],
                    terminal_result["reverse_ratio"],
                )

                if side.startswith("left"):
                    side_passed = terminal_result["left_pass"]
                elif side.startswith("right"):
                    side_passed = terminal_result["right_pass"]
                else:
                    side_passed = terminal_result["passed"]

                if side_passed:
                    passed_reads += 1
                    new_record = SeqRecord(
                        seq=record.seq,
                        id=record.id,
                        description=f"{record.description} tel_hits={tel_hits} tel_ratio={tel_ratio:.3f}"
                    )
                    passed_records.append(new_record)
                else:
                    failed_record = SeqRecord(
                        seq=record.seq,
                        id=record.id,
                        description=f"{record.description} tel_hits={tel_hits} tel_ratio={tel_ratio:.3f} FAILED"
                    )
                    failed_records.append(failed_record)
        
        # Sort passed reads by ID for consistent ordering
        passed_records.sort(key=lambda rec: rec.id)
        
        # Write passed reads to final output
        with open(output_file, 'w') as f:
            SeqIO.write(passed_records, f, 'fasta')
        
        # Write failed reads to temp2 file (if specified)
        if failed_file:
            with open(failed_file, 'w') as f:
                SeqIO.write(failed_records, f, 'fasta')
        
        filtered_reads = total_reads - passed_reads
        
        print(f"[Filter] {side.upper()} results:")
        print(f"  Total reads: {total_reads}")
        if total_reads > 0:
            print(f"  Passed (terminal ratio >= {self.tel_r}): {passed_reads} ({passed_reads/total_reads*100:.1f}%)")
            print(f"  Failed (terminal ratio < {self.tel_r}): {filtered_reads} ({filtered_reads/total_reads*100:.1f}%)")
            print(f"  Note: Output sorted by read ID")
        print()
        
        return {
            'total': total_reads,
            'passed': passed_reads,
            'failed': filtered_reads
        }
    
    def _cleanup_temp_files(self):
        """Clean up temporary files after second filter"""
        temp_files = [
            self.temp_left_output,
            self.temp_right_output,
            self.temp_left_failed,
            self.temp_right_failed,
            self.temp_left_hifi,
            self.temp_left_ont,
            self.temp_right_hifi,
            self.temp_right_ont
        ]
        
        for temp_file in temp_files:
            if os.path.exists(temp_file):
                try:
                    os.remove(temp_file)
                except Exception as e:
                    print(f"Warning: Could not remove temp file {temp_file}: {e}")
    
    def _create_global_files(self):
        """
        Create Global merged files with platform grouping:
        - Global.left.telo.reads.fa = HiFi left + RC(HiFi right) + ONT left + RC(ONT right)
        - Global.right.telo.reads.fa = HiFi right + RC(HiFi left) + ONT right + RC(ONT left)
        """
        print(f"\n[Part1-NEW] Creating Global merged files (platform-grouped)...")
        
        # Create Global.left.telo.reads.fa
        print(f"[Global] Creating Global.left.telo.reads.fa...")
        print(f"  Order: HiFi left → RC(HiFi right) → ONT left → RC(ONT right)")
        with open(self.global_left_output, 'w') as out_f:
            # 1. HiFi left reads
            if os.path.exists(self.left_hifi_output):
                for record in SeqIO.parse(self.left_hifi_output, 'fasta'):
                    SeqIO.write(record, out_f, 'fasta')
            
            # 2. RC(HiFi right reads)
            if os.path.exists(self.right_hifi_output):
                for record in SeqIO.parse(self.right_hifi_output, 'fasta'):
                    rc_record = SeqRecord(
                        seq=record.seq.reverse_complement(),
                        id=record.id,
                        description=record.description + " [RC]"
                    )
                    SeqIO.write(rc_record, out_f, 'fasta')
            
            # 3. ONT left reads
            if os.path.exists(self.left_ont_output):
                for record in SeqIO.parse(self.left_ont_output, 'fasta'):
                    SeqIO.write(record, out_f, 'fasta')
            
            # 4. RC(ONT right reads)
            if os.path.exists(self.right_ont_output):
                for record in SeqIO.parse(self.right_ont_output, 'fasta'):
                    rc_record = SeqRecord(
                        seq=record.seq.reverse_complement(),
                        id=record.id,
                        description=record.description + " [RC]"
                    )
                    SeqIO.write(rc_record, out_f, 'fasta')
        
        # Create Global.right.telo.reads.fa
        print(f"[Global] Creating Global.right.telo.reads.fa...")
        print(f"  Order: HiFi right → RC(HiFi left) → ONT right → RC(ONT left)")
        with open(self.global_right_output, 'w') as out_f:
            # 1. HiFi right reads
            if os.path.exists(self.right_hifi_output):
                for record in SeqIO.parse(self.right_hifi_output, 'fasta'):
                    SeqIO.write(record, out_f, 'fasta')
            
            # 2. RC(HiFi left reads)
            if os.path.exists(self.left_hifi_output):
                for record in SeqIO.parse(self.left_hifi_output, 'fasta'):
                    rc_record = SeqRecord(
                        seq=record.seq.reverse_complement(),
                        id=record.id,
                        description=record.description + " [RC]"
                    )
                    SeqIO.write(rc_record, out_f, 'fasta')
            
            # 3. ONT right reads
            if os.path.exists(self.right_ont_output):
                for record in SeqIO.parse(self.right_ont_output, 'fasta'):
                    SeqIO.write(record, out_f, 'fasta')
            
            # 4. RC(ONT left reads)
            if os.path.exists(self.left_ont_output):
                for record in SeqIO.parse(self.left_ont_output, 'fasta'):
                    rc_record = SeqRecord(
                        seq=record.seq.reverse_complement(),
                        id=record.id,
                        description=record.description + " [RC]"
                    )
                    SeqIO.write(rc_record, out_f, 'fasta')
        
        # Count reads in Global files
        global_left_count = sum(1 for _ in SeqIO.parse(self.global_left_output, 'fasta'))
        global_right_count = sum(1 for _ in SeqIO.parse(self.global_right_output, 'fasta'))
        
        print(f"[Global] Global.left.telo.reads.fa: {global_left_count} reads")
        print(f"[Global] Global.right.telo.reads.fa: {global_right_count} reads")
        print(f"[Global] Global files created successfully (platform-grouped)")
    
    def _write_log(self):
        """Write processing log"""
        with open(self.log_file, 'w') as f:
            f.write("TelSeekerPart1 - Telomeric Reads Extraction Log (Terminal-ratio)\n")
            f.write("=" * 60 + "\n\n")
            
            # Algorithm description
            f.write("ALGORITHM: Terminal read-end motif ratio\n")
            f.write("-" * 60 + "\n")
            f.write(f"Window markers:\n")
            f.write(f"  Right (forward): {self.pat_right}\n")
            f.write(f"  Left (reverse):  {self.pat_left}\n")
            f.write(f"Terminal-ratio configuration:\n")
            f.write(f"  Terminal units (--tel-n): {self.tel_n}\n")
            f.write(f"  Terminal ratio (--tel-r): {self.tel_r}\n")
            f.write(f"  Terminal mismatch (--tel-mm): {self.tel_mm}\n")
            f.write(f"  Terminal length per read end: {self.tel_n * len(self.motif)} bp\n")
            f.write(f"Scan method: Greedy motif-rotation scan at both physical read ends\n")
            f.write(f"Classification: Based on hits / tel_n at read ends\n")
            f.write(f"Output order:\n")
            f.write(f"  - Platform level: HiFi first, ONT second\n")
            f.write(f"  - Within platform: Sorted by read ID (alphabetical)\n")
            f.write(f"\n")
            
            # First-level terminal-ratio filtering parameters and statistics
            f.write("FIRST-LEVEL FILTERING (terminal-ratio)\n")
            f.write("-" * 60 + "\n")
            f.write(f"Parameters:\n")
            f.write(f"  Motif: {self.motif}\n")
            f.write(f"  Terminal units: {self.tel_n}\n")
            f.write(f"  Terminal ratio: {self.tel_r}\n")
            f.write(f"  Terminal mismatch: {self.tel_mm}\n")
            f.write(f"  Threads: {self.threads}\n")
            f.write(f"\n")
            f.write(f"Statistics:\n")
            f.write(f"  Total reads processed: {self.stats['total_reads']}\n")
            f.write(f"  Left telomeric reads: {self.stats['left_telo']}\n")
            f.write(f"  Right telomeric reads: {self.stats['right_telo']}\n")
            f.write(f"  Both ends telomeric (excluded): {self.stats['both_telo']}\n")
            f.write(f"  Non-telomeric reads: {self.stats['non_telo']}\n")
            f.write(f"\n")
            f.write(f"Temp output files (Level 1):\n")
            f.write(f"  Left reads: {self.temp_left_output} [cleaned after Level 2]\n")
            f.write(f"  Right reads: {self.temp_right_output} [cleaned after Level 2]\n")
            f.write(f"\n")
            
            # Second-level motif count filtering (if enabled)
            if self.enable_second_filter:
                f.write("SECOND-LEVEL FILTERING (terminal-ratio)\n")
                f.write("-" * 60 + "\n")
                f.write(f"Parameters:\n")
                f.write(f"  Motif: {self.motif}\n")
                f.write(f"  Reverse complement: {get_reverse_complement(self.motif)}\n")
                f.write(f"  Terminal units: {self.tel_n}\n")
                f.write(f"  Terminal ratio: {self.tel_r}\n")
                f.write(f"  Terminal mismatch: {self.tel_mm}\n")
                f.write(f"  Scan region: Read ends\n")
                f.write(f"\n")
                
                # Left reads statistics
                left_total = self.filter_stats['left']['total']
                left_passed = self.filter_stats['left']['passed']
                left_failed = self.filter_stats['left']['failed']
                
                f.write(f"Left telomeric reads:\n")
                f.write(f"  Input reads: {left_total}\n")
                if left_total > 0:
                    f.write(f"  Passed (ratio >= {self.tel_r}): {left_passed} ({left_passed/left_total*100:.2f}%)\n")
                    f.write(f"  Failed (ratio < {self.tel_r}): {left_failed} ({left_failed/left_total*100:.2f}%)\n")
                else:
                    f.write(f"  Passed: 0\n")
                    f.write(f"  Failed: 0\n")
                f.write(f"  Input file: {self.temp_left_output}\n")
                f.write(f"  Passed output (final): {self.left_output}\n")
                f.write(f"  Failed output (temp): {self.temp_left_failed} [cleaned]\n")
                f.write(f"\n")
                
                # Right reads statistics
                right_total = self.filter_stats['right']['total']
                right_passed = self.filter_stats['right']['passed']
                right_failed = self.filter_stats['right']['failed']
                
                f.write(f"Right telomeric reads:\n")
                f.write(f"  Input reads: {right_total}\n")
                if right_total > 0:
                    f.write(f"  Passed (ratio >= {self.tel_r}): {right_passed} ({right_passed/right_total*100:.2f}%)\n")
                    f.write(f"  Failed (ratio < {self.tel_r}): {right_failed} ({right_failed/right_total*100:.2f}%)\n")
                else:
                    f.write(f"  Passed: 0\n")
                    f.write(f"  Failed: 0\n")
                f.write(f"  Input file: {self.temp_right_output}\n")
                f.write(f"  Passed output (final): {self.right_output}\n")
                f.write(f"  Failed output (temp): {self.temp_right_failed} [cleaned]\n")
                f.write(f"\n")
                
                # Overall summary
                total_input = left_total + right_total
                total_passed = left_passed + right_passed
                total_failed = left_failed + right_failed
                
                f.write(f"Overall summary:\n")
                f.write(f"  Total input reads: {total_input}\n")
                if total_input > 0:
                    f.write(f"  Total passed reads: {total_passed} ({total_passed/total_input*100:.2f}%)\n")
                    f.write(f"  Total failed reads: {total_failed} ({total_failed/total_input*100:.2f}%)\n")
                else:
                    f.write(f"  Total passed reads: 0\n")
                    f.write(f"  Total failed reads: 0\n")
                f.write(f"\n")
                f.write(f"FINAL OUTPUT FILES:\n")
                f.write(f"-" * 60 + "\n")
                f.write(f"Standard files (platform-ordered: HiFi→ONT):\n")
                f.write(f"  {self.left_output}\n")
                f.write(f"  {self.right_output}\n")
                f.write(f"\n")
                f.write(f"Global merged files (platform-grouped):...\n")
                f.write(f"  {self.global_left_output}\n")
                f.write(f"    Structure: HiFi left → RC(HiFi right) → ONT left → RC(ONT right)\n")
                f.write(f"  {self.global_right_output}\n")
                f.write(f"    Structure: HiFi right → RC(HiFi left) → ONT right → RC(ONT left)\n")
                f.write(f"  Rationale: Platform grouping prioritizes high-quality HiFi reads\n")
                f.write(f"\n")
                f.write(f"Platform-specific files:\n")
                f.write(f"  {self.left_hifi_output}\n")
                f.write(f"  {self.right_hifi_output}\n")
                f.write(f"  {self.left_ont_output}\n")
                f.write(f"  {self.right_ont_output}\n")
                f.write(f"\n")
                f.write(f"Note: All temporary files (temp1.*, temp2.*) have been cleaned up.\n")
        
        print(f"[Part1-NEW] Log written to: {self.log_file}")
    
    def _print_summary(self):
        """Print summary statistics"""
        total = self.stats['total_reads']
        left = self.stats['left_telo']
        right = self.stats['right_telo']
        both = self.stats['both_telo']
        non = self.stats['non_telo']
        
        print(f"\n{'='*60}")
        print(f"SUMMARY (Terminal-ratio Algorithm)")
        print(f"{'='*60}")
        print(f"\nFirst-level filtering (terminal_ratio):")
        print(f"  Total reads processed:           {total:>10}")
        
        if total > 0:
            print(f"  Left telomeric reads:            {left:>10} ({left/total*100:>5.1f}%)")
            print(f"  Right telomeric reads:           {right:>10} ({right/total*100:>5.1f}%)")
            print(f"  Both directions telomeric:       {both:>10} ({both/total*100:>5.1f}%)")
            print(f"  Non-telomeric reads:             {non:>10} ({non/total*100:>5.1f}%)")
        else:
            print(f"  Left telomeric reads:            {left:>10}")
            print(f"  Right telomeric reads:           {right:>10}")
            print(f"  Both directions telomeric:       {both:>10}")
            print(f"  Non-telomeric reads:             {non:>10}")
            print(f"\n  WARNING: No reads were processed. Check for errors above.")
        
        # Second filter summary
        if self.enable_second_filter:
            left_total = self.filter_stats['left']['total']
            left_passed = self.filter_stats['left']['passed']
            right_total = self.filter_stats['right']['total']
            right_passed = self.filter_stats['right']['passed']
            total_filter_input = left_total + right_total
            total_filter_passed = left_passed + right_passed
            
            print(f"\nSecond-level filtering (terminal ratio >= {self.tel_r}):")
            print(f"  Total input reads:               {total_filter_input:>10}")
            if total_filter_input > 0:
                print(f"  Total passed reads:              {total_filter_passed:>10} ({total_filter_passed/total_filter_input*100:>5.1f}%)")
                left_pct = left_passed / left_total * 100 if left_total else 0.0
                right_pct = right_passed / right_total * 100 if right_total else 0.0
                print(f"    Left passed:                   {left_passed:>10} ({left_pct:>5.1f}%)")
                print(f"    Right passed:                  {right_passed:>10} ({right_pct:>5.1f}%)")
            else:
                print(f"  Total passed reads:              {total_filter_passed:>10}")
        
        print(f"{'='*60}")


def main():
    """Main function"""
    parser = argparse.ArgumentParser(
        description="TelSeekerPart1: Extract telomeric reads using terminal read-end ratios",
        formatter_class=argparse.RawTextHelpFormatter
    )
    
    parser.add_argument(
        '-m', '--motif',
        required=True,
        help='Telomere repeat motif (e.g., TTAGGG)'
    )
    
    parser.add_argument(
        '--out',
        required=True,
        help='Output directory (where DEGAP placed reads_part/)'
    )
    
    parser.add_argument(
        '-t', '--threads',
        type=int,
        default=20,
        help='Number of threads for parallel processing (default: 20)'
    )
    
    parser.add_argument(
        '--threshold',
        type=float,
        default=None,
        help='Compatibility option; ignored by terminal-ratio mode'
    )
    
    parser.add_argument(
        '--check-length',
        type=int,
        default=None,
        help='Compatibility option; ignored by terminal-ratio mode'
    )
    
    parser.add_argument(
        '--batch-size',
        type=int,
        default=1000,
        help='Compatibility option; shards are scanned one record at a time'
    )
    
    parser.add_argument(
        '--enable-second-filter',
        action='store_true',
        help='Enable second-level terminal-ratio filtering (default: enabled)'
    )
    
    parser.add_argument(
        '--disable-second-filter',
        action='store_true',
        help='Disable second-level motif count filtering'
    )
    
    parser.add_argument(
        '--min-motif-count',
        type=int,
        default=None,
        help='Compatibility option; ignored by terminal-ratio mode'
    )

    parser.add_argument(
        '-tn', '--tel-n',
        type=int,
        default=100,
        help='Number of motif-length units checked at each read end (default: 100)'
    )

    parser.add_argument(
        '-tr', '--tel-r',
        type=float,
        default=0.6,
        help='Minimum terminal motif-unit hit ratio, computed as hits / tel-n (default: 0.6)'
    )

    parser.add_argument(
        '-tmm', '--tel-mm',
        type=int,
        choices=[0, 1],
        default=0,
        help='Allowed mismatches per motif-length unit, 0 or 1 (default: 0)'
    )
    
    parser.add_argument(
        '--overlapping',
        action='store_true',
        help='Use overlapping count in second-level filter (default: non-overlapping)'
    )
    
    args = parser.parse_args()
    
    # Handle filter enable/disable logic
    if args.disable_second_filter:
        enable_second_filter = False
    elif args.enable_second_filter:
        enable_second_filter = True
    else:
        enable_second_filter = None
    
    # Validate output directory
    if not os.path.exists(args.out):
        print(f"Error: Output directory not found: {args.out}")
        sys.exit(1)
    
    # Create extractor and run
    extractor = TeloReadsExtractor(
        output_dir=args.out,
        motif=args.motif,
        threads=args.threads,
        trc_threshold=args.threshold,
        check_length=args.check_length,
        batch_size=args.batch_size,
        enable_second_filter=enable_second_filter,
        min_motif_count=args.min_motif_count,
        overlapping=args.overlapping,
        tel_n=args.tel_n,
        tel_r=args.tel_r,
        tel_mm=args.tel_mm,
    )
    
    extractor.run()


if __name__ == '__main__':
    main()
