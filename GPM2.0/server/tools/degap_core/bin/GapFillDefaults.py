"""Shared public options for the single-gap and whole-genome gap-filling CLIs."""
import argparse
import math
from pathlib import Path

ROUNDS = 'MaximumExtensionRound'
LENGTH = 'MaximumExtensionLength'
DEFAULT_ROUNDS = 20
DEFAULT_LENGTH = 500_000
DEFAULT_KMER_AUTO_MAX_GB = 4.0


def extension_limit(value):
    if value == 'unlimited':
        return None
    try:
        number = int(value)
    except ValueError:
        number = -1
    if number < 0:
        raise argparse.ArgumentTypeError('expected a nonnegative integer or unlimited')
    return number


def nonnegative_size(value):
    n = float(value)
    if not math.isfinite(n) or n < 0:
        raise argparse.ArgumentTypeError('expected a nonnegative finite size in GiB')
    return n


def add_kmer_mode(parser, switches):
    switches.add_argument('--kmer-mode', choices=('auto', 'on', 'off'), default=argparse.SUPPRESS,
                          help='auto uses direct mapping for pools up to --kmer-auto-max-gb; default: on')
    parser.add_argument('--kmer-auto-max-gb', type=nonnegative_size, default=argparse.SUPPRESS,
                        help='per-platform direct mapping threshold in GiB (default: 4)')


def use_kmers(options, path):
    mode = options.get('kmer_mode')
    if mode == 'auto':
        return Path(path).stat().st_size > options.get('kmer_auto_max_gb', DEFAULT_KMER_AUTO_MAX_GB) * 2**30
    return mode == 'on' if mode else options.get('kmer_filter', True)


def enabled(policy, platform):
    return policy[platform] if isinstance(policy, dict) else policy


ROUTING_KEYS = ('kmer_mode', 'kmer_auto_max_gb', 'read_subtraction', 'read_subtraction_motif',
                'read_subtraction_min_gap_dist_hifi', 'read_subtraction_min_gap_dist_ont')


def add_options(limits, filtering, *, gapfill=None):
    """gapfill=None defers defaults until DEGAP.py has resolved its mode."""
    filtering.add_argument('--bridge-contigs', metavar='FASTA', default=argparse.SUPPRESS,
                          help='Unused assembly contigs for exact dual-flank gap bridges')
    limits.add_argument('--' + ROUNDS, type=extension_limit, metavar='N|unlimited',
                        default=argparse.SUPPRESS,
                        help=f'Shared left/right attempts per gap, including unsuccessful attempts (GapFiller default: {DEFAULT_ROUNDS})')
    limits.add_argument('--' + LENGTH, type=extension_limit, metavar='BP|unlimited',
                        default=argparse.SUPPRESS,
                        help=f'Shared cumulative extension budget in bp; last completed attempt may cross it (GapFiller default: {DEFAULT_LENGTH})')
    switches = filtering.add_mutually_exclusive_group()
    add_kmer_mode(filtering, switches)
    filtering.add_argument('--read-subtraction', choices=('off', 'shadow', 'auto'), default=argparse.SUPPRESS,
                          help=argparse.SUPPRESS)
    filtering.add_argument('--read-subtraction-motif', default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    for kind in ('hifi', 'ont'):
        filtering.add_argument('--read-subtraction-min-gap-dist-' + kind, type=int, default=argparse.SUPPRESS,
                              help=argparse.SUPPRESS)
    switches.add_argument('--kmer_filter', action='store_true', default=argparse.SUPPRESS,
                          help='Filter candidate reads by k-mers (on by default in all modes)')
    switches.add_argument('--no-kmer-filter', dest='kmer_filter', action='store_false', default=argparse.SUPPRESS,
                          help='Disable candidate-read k-mer filtering')
    if gapfill is not None:
        filtering.set_defaults(**defaults(gapfill))


def defaults(gapfill):
    return {ROUNDS: DEFAULT_ROUNDS if gapfill else None,
            LENGTH: DEFAULT_LENGTH if gapfill else None, 'kmer_filter': True}


def resolve_defaults(args, *, gapfill):
    for key, value in defaults(gapfill).items():
        vars(args).setdefault(key, value)


def resolve_read_subtraction(has_genome, *, explicit=None, has_depth_filter=False, has_pre_subtracted=False):
    """Enable whole-genome ReadSubtraction by default whenever a genome baseline is supplied,
    unless explicitly overridden, combined with legacy depth filtering, or consuming pre-subtracted reads."""
    if explicit is not None:
        return explicit
    if has_genome and not has_depth_filter and not has_pre_subtracted:
        return 'auto'
    return 'off'


def format_options(params):
    """Forward zero, unlimited and false as distinct values, never by truthiness."""
    options = []
    for key in (ROUNDS, LENGTH):
        if key in params:
            value = params[key]
            options.append(('--' + key, 'unlimited' if value is None else str(value)))
    for key in ROUTING_KEYS:
        if key in params:
            options.append(('--'+key.replace('_','-'), str(params[key])))
    if 'kmer_filter' in params and 'kmer_mode' not in params:
        options.append(('--kmer_filter' if params['kmer_filter'] else '--no-kmer-filter',))
    return options
