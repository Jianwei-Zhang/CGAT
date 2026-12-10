import re
import os
import sys
import ExternalReads
from pathlib import Path
import argparse  # Replace getopt
import pysam
from pysam import AlignmentFile
import math
import Bio
from Bio import SeqIO
import GapFiller
from GapFiller import GapFiller
import CtgLinker
from CtgLinker import CtgLinker
# Note: TelSeeker is now the main module, TelSeekerPart1 is a submodule
# Import handled based on mode selection

import selectRawReads
from selectRawReads import selectRawReads
import subprocess
import GapfillerVisualizer
from GapfillerVisualizer import GapfillerLogParser, HTMLReportGenerator
import glob
from GapFillDefaults import add_options, resolve_defaults, resolve_read_subtraction
def generate_stats_with_seqkit(input_file, output_file):
	try:
		# 直接调用 seqkit（不检查是否安装，不做本地检测）
		cmd = ['seqkit', 'stats', str(input_file), '-T']  # TSV 输出：file\tformat\ttype\tnum_seqs\tsum_len\tmin_len\tavg_len\tmax_len
		result = subprocess.run(cmd, capture_output=True, text=True, check=True)
		lines = [l for l in result.stdout.strip().split('\n') if l.strip()]
		if len(lines) < 2:
			raise RuntimeError('seqkit stats returned no data')
		cols = lines[1].split('\t')
		if len(cols) < 8:
			raise RuntimeError('seqkit stats TSV columns insufficient')
		# 解析列 (正确的索引)
		reads_count = int(cols[3])      # num_seqs
		total_length = int(cols[4])     # sum_len
		min_length = int(cols[5])       # min_len
		mean_length = float(cols[6])    # avg_len
		max_length = int(cols[7])       # max_len
		# 计算 SeedLength
		a = 10**(int(math.log(max_length, 10))) if max_length > 0 else 1
		b = max_length / a + 1
		seed_length = int(a * b)
		# 写文件（保持原有键名/拼写）
		with open(output_file, 'w') as f:
			f.write(f"Number\t{reads_count}\n")
			f.write(f"TolalLenth\t{total_length}\n")
			f.write(f"MaxLength\t{max_length}\n")
			f.write(f"MeanLength\t{int(mean_length)}\n")
			f.write(f"SeedLength\t{seed_length}\n")
		return reads_count, total_length, max_length, mean_length, seed_length
	except subprocess.CalledProcessError as e:
		print(f"Error running seqkit stats: {e}")
		print(f"seqkit stderr: {e.stderr}")
		sys.exit(1)
	except Exception as e:
		print(f"Error generating statistics with seqkit: {e}")
		sys.exit(1)


def preprocess_reads_files(hifi_reads, ont_reads, out, data_type, external=None):
    """Prepare or verify the FASTA used by the workflow while retaining source formats."""
    from pathlib import Path
    from PreparedReads import contract, prepare

    def describe(value):
        if not value:
            return [], None, None
        files = [str(p) for p in value] if isinstance(value, (list, tuple)) else [str(value)]
        formats = set()
        for path in files:
            lower = path.lower()
            if lower.endswith(('.fastq', '.fastq.gz', '.fastq.bgz', '.fq', '.fq.gz', '.fq.bgz')):
                formats.add('fastq')
            elif lower.endswith(('.fasta', '.fasta.gz', '.fasta.bgz', '.fa', '.fa.gz', '.fa.bgz', '.fna', '.fna.gz', '.fna.bgz')):
                formats.add('fasta')
            else:
                raise ValueError(f"Unsupported file format: {path}")
        return files, files if len(files) > 1 else files[0], formats.pop() if len(formats) == 1 else 'mixed'

    if data_type == 'ont':
        hifi_reads, ont_reads = None, hifi_reads
    hifi_files, hifi_original, hifi_format = describe(hifi_reads)
    ont_files, ont_original, ont_format = describe(ont_reads)
    external = external or {}
    directory = Path(out) / 'processed_reads'
    if external and directory.is_symlink():
        raise ValueError('Native external read binding requires a job-owned processed_reads directory')
    receipt = directory / 'manifest.json'
    if external and receipt.exists():
        from ExtensionFamilies import read_json
        saved = read_json(receipt)
        if saved.get('artifacts') is not None and any(
                saved.get('normalized_ids', {}).get(k) != info.get('id_prefix') for k, info in external.items()):
            raise ValueError('Prepared normalized IDs changed; use a new output directory')
    outputs = prepare(directory, contract(hifi_files, ont_files), external)
    for kind, info in external.items():
        ExternalReads.bind(outputs[kind], info['path'])
        fai = Path(info['path'] + '.fai')
        if fai.is_file():
            ExternalReads.bind(Path(str(outputs[kind]) + '.fai'), fai.resolve())
        if 'parts' in info:
            ExternalReads.bind(Path(out) / (kind + '_reads_part'), info['parts'])
    return (str(outputs['hifi']) if 'hifi' in outputs else None, hifi_original, hifi_format,
            str(outputs['ont']) if 'ont' in outputs else None, ont_original, ont_format)

def convert_extension_fasta_to_fastq(extension_fasta, original_fastq, output_fastq):
    """Compatibility helper with genuine source qualities and sequence checks."""
    from pathlib import Path
    from ONTAssemblyReads import resolve_quality_cache_dir, restore_fastq, source_contract
    return restore_fastq(extension_fasta, source_contract(original_fastq), output_fastq,
                         resolve_quality_cache_dir(default_out=Path(output_fastq).parent))


def usage():
	print ("DEGAP v2.0 - Dynamic Elongation of a Genome Assembly Path")
	print ("==========================================================")
	print ("\nData Input Options:")
	print ("--hifi file1 [file2 ...]         HiFi read file(s) (FASTA/FASTQ, supports multiple files)")
	print ("--ont file1 [file2 ...]          ONT read file(s) (FASTQ required for ONT-only assembly; multiple files supported)")
	print ("--prepared-{hifi,ont}-{fasta,parts,manifest}  Reuse validated external reads; retain raw ONT FASTQ for qualities")
	print ("Note: Use --hifi alone for HiFi-only mode")
	print ("      Use --ont alone for ONT-only mode")
	print ("      Use both --hifi and --ont for Mixed mode")
	print ("\nBasic Options:")
	print ("-o | --out ./path/               Output directory")
	print ("-t | --thread num                Number of threads (default: 20)")
	print ("--remove 1|2|3                   Cleanup after verified gapfiller/ctglinker/telseeker publication (default: 2)")
	print ("                                 1: only keep final result")
	print ("                                 2: keep every round basic result")
	print ("                                 3: keep all files")
	print ("\nFiltering Options:")
	print ("--filterDepthHifi num            Filter HiFi reads by mapped depth (default: None)")
	print ("--filterDepthOnt num             Filter ONT reads by mapped depth (default: None)")
	print ("                                 Example: 0.3 means filter reads with depth")
	print ("                                 outside [0.3*avgdepth, (2-0.3)*avgdepth] range")
	print ("--edge num                       Max edge length for misassembly detection (default: 500)")
	print ("\nExtension Control Options:")
	print ("--MaximumExtensionLength BP|unlimited   Shared extension budget; last complete attempt may cross it")
	print ("--MaximumExtensionRound N|unlimited     Shared left/right attempts, including unsuccessful attempts")
	print ("                                 GapFiller defaults: 10 attempts and 500000 bp; other modes unchanged")
	print ("\nK-mer Filtering Options:")
	print ("--kmer_filter / --no-kmer-filter        On by default in all modes; use --no-kmer-filter to disable")
	print ("--kmer-mode auto|on|off --kmer-auto-max-gb N  auto: direct mapping below or at N GiB per library (4 by default)")
	print ("--kmer_size | -ks num            K-mer size for filtering reads (default: 41, only used when --kmer_filter is enabled)")
	print ("--kmer_num | -kn num             Number of k-mers to use for filtering (default: 20, only used when --kmer_filter is enabled)")
	print ("\nMode Options:")
	print ("--mode gapfiller|ctglinker|telseeker|telseeker_ctg")
	print ("\nResume Options:")
	print ("--resume num                     Unsupported legacy single-sided round selection")
	print ("--resume_auto                    Resume verified family state (also automatic on rerun)")
	print ("\n=== MODE SPECIFIC PARAMETERS ===")
	print ("\ngapfiller mode:")
	print ("\t--seqleft sequence_file      Sequence before GAP (FASTA format)")
	print ("\t--seqright sequence_file     Sequence after GAP (FASTA format)")
	print ("\t-g | --genome genome.fasta   Optional complete genome FASTA to accelerate and improve gap filling")
	print ("\t--flag left|right            Deprecated compatibility option; ignored (bidirectional extension)")

	print ("\ntelseeker mode:")
	print ("\t-g | --genome genome.fasta    Genome file with all chromosomes (FASTA)")
	print ("\t-m | --motif ATCG...          Telomere motif (uppercase A/T/C/G); required in telseeker mode, no default")
	print ("\t--target_ends|-e END [END ...] Target chromosome ends to extend, e.g. Chr01.L Chr01.R, or one text file")
	print ("\t-tn | --tel-n num             Motif-length units checked at each read end for tel_reads (default: 100)")
	print ("\t-tr | --tel-r num             Minimum terminal hit ratio, hits/tel-n (default: 0.6)")
	print ("\t-tmm | --tel-mm 0|1           Allowed mismatches per motif-length unit (default: 0)")
	print ("\t--work num                    Number of chromosome ends to process in parallel (default: 1)")
	print ("\tNote: telomere checking is independent; pass target ends with -e/--target_ends")

	print ("\ntelseeker_ctg mode:")
	print ("\t--ctg contig.fa L|R            Contig endpoint task; repeat for multiple endpoints")
	print ("\t-m | --motif ATCG...           Telomere motif (uppercase A/T/C/G); required")
	print ("\t-tn | --tel-n num              Motif-length units checked at each read end for tel_reads (default: 100)")
	print ("\t-tr | --tel-r num              Minimum terminal hit ratio, hits/tel-n (default: 0.6)")
	print ("\t-tmm | --tel-mm 0|1            Allowed mismatches per motif-length unit (default: 0)")
	print ("\t--work num                     Number of contig endpoints to process in parallel (default: 1)")

	print ("\nctglinker mode:")
	print ("\t--ctgseq contig_file         Contig set (FASTA format)")
	print ("\t-g | --genome genome.fasta   Optional complete genome FASTA to accelerate contig linking")
	print ("\n-h | --help                      Show this help message")



def getoptions():
	parser = argparse.ArgumentParser(description='DEGAP: Dynamic Elongation of a Genome Assembly Path',
	                                add_help=False,  # Disable auto-generated help
	                                formatter_class=argparse.RawTextHelpFormatter)

	# Basic parameters
	parser.add_argument('--mode', type=str, help='Operation mode: gapfiller or ctglinker or telseeker or telseeker_ctg')
	parser.add_argument('-o', '--out', type=str, help='Output directory path')
	parser.add_argument('-t', '--thread', type=str, help='Number of threads for parallel processing (default: 20)')
	parser.add_argument('-h', '--help', help='Show help message and exit', action='store_true')

	# Reads input parameters (can be used individually or together for mixed mode)
	# Support multiple input files: --hifi F1.fq.gz F2.fq.gz F3.fq.gz
	parser.add_argument('--hifi', nargs='+', help='HiFi reads file(s) (FASTA/FASTQ format, multiple files supported)')
	parser.add_argument('--ont', nargs='+', help='ONT reads file(s); FASTQ(.gz) with original qualities required for ONT-only assembly; FASTA allowed as mixed --ul input')

	from OutputRetention import HELP
	parser.add_argument('--remove', type=int, choices=(1, 2, 3), default=2, help=HELP)
	parser.add_argument('--edge', type=int, default=500, help='Edge Controller set max Edge length')
	parser.add_argument('--filterDepthHifi', type=float, default=None, help='Filter HiFi reads by mapped depth. if num==0.3 means: mapped HiFi reads on depth>=0.3*avgdepth and depth<=(2-0.3)*avgdepth will be filtered')
	parser.add_argument('--filterDepthOnt', type=float, default=None, help='Filter ONT reads by mapped depth. if num==0.2 means: mapped ONT reads on depth>=0.2*avgdepth and depth<=(2-0.2)*avgdepth will be filtered')
	add_options(parser, parser)

	parser.add_argument('--kmer_size', '-ks', type=int, default=41, help='k-mer size for filtering reads (only used when --kmer_filter is enabled)')
	parser.add_argument('--kmer_num', '-kn', type=int, default=20, help='number of k-mers to use for filtering reads (only used when --kmer_filter is enabled)')


	# Resume functionality
	parser.add_argument('--resume', type=int, help='Resume from specified round')
	parser.add_argument('--resume_auto', action='store_true', help='Automatically resume from last interrupted round')

	# Whole-genome / telseeker parameters
	parser.add_argument('-g', '--genome', type=str, help='Complete genome FASTA (required for telseeker; optional in gapfiller/ctglinker)')
	parser.add_argument('--chr', type=str, help='[Deprecated] Single chromosome FASTA (use --genome instead)')
	parser.add_argument('-m', '--motif', type=str, help='Telomere motif (uppercase A/T/C/G); required in telseeker modes')
	parser.add_argument('--target_ends', '-e', nargs='+',
	                    help='Target chromosome ends for telseeker mode, e.g. Chr01.L Chr01.R, or a text file with one target per line')
	parser.add_argument('--ctg', nargs=2, action='append', metavar=('CONTIG_FASTA', 'END'),
	                    help='Contig endpoint for telseeker_ctg mode; repeat as --ctg contig.fa L --ctg contig2.fa R')
	parser.add_argument('-tn', '--tel-n', type=int, default=100,
	                    help='Number of motif-length units checked at each read end for tel_reads (default: 100)')
	parser.add_argument('-tr', '--tel-r', type=float, default=0.6,
	                    help='Minimum terminal motif-unit hit ratio for tel_reads, computed as hits/tel-n (default: 0.6)')
	parser.add_argument('-tmm', '--tel-mm', type=int, choices=[0, 1], default=0,
	                    help='Allowed mismatches per motif-length unit for tel_reads, 0 or 1 (default: 0)')
	parser.add_argument('--work', '-w', type=int, default=1, help='Number of parallel workers (default: 1)')


	# Parameters for gapfiller mode
	parser.add_argument('--seqleft', type=str, help='Sequence before GAP (FASTA format)')
	parser.add_argument('--seqright', type=str, help='Sequence after GAP (FASTA format)')
	parser.add_argument('--flag', type=str, default=None, help='Deprecated: accepted but ignored; extension is bidirectional')

	# ctglinker mode specific parameters
	parser.add_argument('--ctgseq', type=str, help='Contig set file path')

	# Show help if no arguments provided
	if len(sys.argv) == 1:
		print("NO PARAMETER!!!")
		print("Use '-h | --help' for same information")
		sys.exit()

	parser.add_argument("--bridge-plan", help=argparse.SUPPRESS)
	parser.add_argument("--tandem-baseline", help="Complete original assembly FASTA for locus-verified tandem diagnostics")
	parser.add_argument("--read-bridge-plan", help=argparse.SUPPRESS)
	parser.add_argument("--ont-quality-cache", help="Shared directory for indexed ONT quality cache (overrides DEGAP_ONT_QUALITY_CACHE)")
	ExternalReads.add_options(parser)
	args = parser.parse_args()
	resolve_defaults(args, gapfill=args.mode == "gapfiller")

	if args.flag is not None:
		print("Notice: --flag is deprecated and ignored; gap filling extends both families.")
	args.flag = 'left'  # Internal legacy-call placeholder, not a user-selected direction.
	for limit in (args.MaximumExtensionRound, args.MaximumExtensionLength):
		if limit is not None and limit < 0:
			parser.error("Extension limits must be nonnegative")
	if args.mode in ('gapfiller', 'ctglinker', 'telseeker', 'telseeker_ctg'):
		if args.resume is not None:
			parser.error("Single-sided --resume ROUND is unsupported; rerun the same command to resume family state")
		if args.out:
			from FamilyGap import reject_legacy_output
			try:
				if args.mode in ('telseeker', 'telseeker_ctg'):
					from FamilyTelomere import reject_legacy_telomere_project
					reject_legacy_telomere_project(args.out)
				elif args.mode == 'ctglinker':
					from FamilyCtgLinker import reject_legacy_ctg_output
					reject_legacy_ctg_output(args.out)
				else:
					reject_legacy_output(args.out)
			except ValueError as error:
				parser.error(str(error))

	# Handle help information
	if args.help:
		usage()
		sys.exit()

	# Check required parameters
	if not args.mode:
		print("Mode must be specified (gapfiller or ctglinker or telseeker or telseeker_ctg)")
		sys.exit()

	if args.genome and (not os.path.isfile(args.genome) or os.path.getsize(args.genome) == 0):
		parser.error(f"--genome file doesn't exist or is empty: {args.genome}")

	if args.mode == "gapfiller" and args.genome and args.tandem_baseline is None:
		args.tandem_baseline = args.genome

	explicit_read_sub = vars(args).get('read_subtraction')
	has_depth_filter = any(v is not None for v in (args.filterDepthHifi, args.filterDepthOnt))
	if explicit_read_sub not in (None, 'off') and has_depth_filter:
		parser.error('Use either whole-genome subtraction or legacy depth filtering, not both')
	external = {}
	has_pre_subtracted = False
	baseline_arg = args.tandem_baseline or args.genome or (args.chr if args.mode == 'telseeker' else None) or args.ctgseq
	for kind in ('hifi', 'ont'):
		fasta = getattr(args, f'prepared_{kind}_fasta')
		if fasta and getattr(args, 'filterDepth' + ('Hifi' if kind == 'hifi' else 'Ont')) is not None:
			parser.error('Depth filtering cannot be combined with prepared ' + kind + ' input')
		info = ExternalReads.validate(kind, getattr(args, kind), fasta, getattr(args, f'prepared_{kind}_parts'),
		                              Path(args.out or '.'), getattr(args, f'prepared_{kind}_manifest'),
		                              baseline=baseline_arg)
		if info:
			if info.get('parent_fasta') and info['path'] != info['parent_fasta']:
				has_pre_subtracted = True
				if explicit_read_sub not in (None, 'off'):
					parser.error('Use --read-subtraction off to consume a pre-subtracted library; never profile a subset')
			external[kind] = info
			if not getattr(args, kind):
				setattr(args, kind, [info['path']])
	has_genome = bool(args.genome or (args.mode == 'telseeker' and args.chr))
	resolved_read_sub = resolve_read_subtraction(
		has_genome,
		explicit=explicit_read_sub,
		has_depth_filter=has_depth_filter,
		has_pre_subtracted=has_pre_subtracted,
	)
	if resolved_read_sub != 'off' or explicit_read_sub is not None:
		args.read_subtraction = resolved_read_sub
	if getattr(args, 'read_subtraction', 'off') == 'auto':
		for info in external.values():
			info.pop('parts', None)  # parent shards cannot serve a residual pool

	# Determine mode based on parameter combination
	# args.hifi and args.ont are now lists (nargs='+') or None
	if args.hifi and args.ont:
		# Mixed mode: HiFi + ONT (as ultra-long)
		reads_file = args.hifi  # list of HiFi file(s)
		ont_reads = args.ont    # list of ONT file(s)
		data_type = 'mixed'
		print(f"DEGAP: Mixed mode enabled (HiFi + Ultra-long ONT)")
		print(f"  HiFi files ({len(reads_file)}): {', '.join(reads_file)}")
		print(f"  ONT files ({len(ont_reads)}): {', '.join(ont_reads)}")

		# Verify all files exist
		for f in reads_file:
			if not os.path.exists(f):
				print(f"HiFi reads file does not exist: {f}")
				sys.exit()
		for f in ont_reads:
			if not os.path.exists(f):
				print(f"ONT reads file does not exist: {f}")
				sys.exit()

	elif args.hifi:
		reads_file = args.hifi  # list of HiFi file(s)
		ont_reads = None
		data_type = 'hifi'
		print(f"DEGAP: HiFi mode enabled ({len(reads_file)} file(s))")

		for f in reads_file:
			if not os.path.exists(f):
				print(f"HiFi reads file does not exist: {f}")
				sys.exit()

	elif args.ont:
		reads_file = args.ont  # list of ONT file(s)
		ont_reads = None
		data_type = 'ont'
		print(f"DEGAP: ONT mode enabled ({len(reads_file)} file(s))")

		for f in reads_file:
			if not os.path.exists(f):
				print(f"ONT reads file does not exist: {f}")
				sys.exit()

	else:
		print("Either --hifi or --ont (or both for mixed mode) must be specified")
		sys.exit()

	if not args.out:
		print("Output directory must be specified")
		sys.exit()

	# Create kparameters list containing kmer related parameters
	kparameters = [args.kmer_size, args.kmer_num, args.kmer_filter]

	# Resume functionality parameters
	resume_params = (args.resume, args.resume_auto, getattr(args, "bridge_contigs", None), args.bridge_plan, args.read_bridge_plan, args.tandem_baseline)

	# Build return values (maintain same return format as original function)
	if args.mode == "gapfiller":
		# Check files required for gapfiller mode
		if args.seqleft:
			if os.path.exists(args.seqleft) and os.path.getsize(args.seqleft) != 0:
				seqleft = args.seqleft
			else:
				print("seqleft file doesn't exist or is empty!")
				sys.exit()
		else:
			print("seqleft parameter is required for gapfiller mode")
			sys.exit()

		if args.seqright:
			if os.path.exists(args.seqright) and os.path.getsize(args.seqright) != 0:
				seqright = args.seqright
			else:
				print("seqright file doesn't exist or is empty!")
				sys.exit()
		else:
			print("seqright parameter is required for gapfiller mode")
			sys.exit()

		return [args.mode, args.remove, args.thread or '20', reads_file, args.out,
		        seqleft, seqright, args.flag, args.edge, args.filterDepthHifi, args.filterDepthOnt,
		        args.MaximumExtensionLength, args.MaximumExtensionRound, data_type, ont_reads], kparameters, resume_params, external, vars(args)
	elif args.mode == "telseeker":
		# Validate required parameters for telseeker
		# Support both --genome (new) and --chr (deprecated)
		genome_file = None
		if args.genome:
			genome_file = args.genome
			if not os.path.exists(genome_file) or os.path.getsize(genome_file) == 0:
				print("--genome file doesn't exist or is empty")
				sys.exit()
		elif args.chr:
			print("Warning: --chr is deprecated, please use --genome instead")
			genome_file = args.chr
			if not os.path.exists(genome_file) or os.path.getsize(genome_file) == 0:
				print("--chr file doesn't exist or is empty")
				sys.exit()
		else:
			print("--genome parameter is required for telseeker mode")
			sys.exit()

		if not args.motif:
			print("--motif parameter is required for telseeker mode and must be uppercase A/T/C/G")
			sys.exit()
		motif = args.motif.strip()
		if re.match(r'^[ACGT]+$', motif) is None:
			print("--motif must be uppercase letters consisting of A/T/C/G only, e.g., TTTAGGG")
			sys.exit()

		if not args.target_ends:
			print("--target_ends/-e parameter is required for telseeker mode")
			sys.exit()

		try:
			from TelSeekerTargets import parse_target_ends
			target_ends = parse_target_ends(args.target_ends, genome_file)
		except ValueError as e:
			print(f"--target_ends/-e error: {e}")
			sys.exit()

		# Work parameter for parallel processing
		work = args.work if args.work else 1
		if args.tel_n <= 0:
			print("--tel-n must be greater than 0")
			sys.exit()
		if args.tel_r <= 0 or args.tel_r > 1:
			print("--tel-r must be in the interval (0, 1]")
			sys.exit()

		# Note: flag parameter is not needed for telseeker mode

		return [args.mode, args.remove, args.thread or '20', reads_file, args.out,
		        genome_file, motif, work, args.edge, args.filterDepthHifi, args.filterDepthOnt,
		        args.MaximumExtensionLength, args.MaximumExtensionRound, data_type, ont_reads,
		        target_ends,
		        {'tel_n': args.tel_n, 'tel_r': args.tel_r, 'tel_mm': args.tel_mm}], kparameters, resume_params, external, vars(args)

	elif args.mode == "telseeker_ctg":
		if not args.ctg:
			print("--ctg parameter is required for telseeker_ctg mode, e.g. --ctg contig.fa L")
			sys.exit()
		if not args.motif:
			print("--motif parameter is required for telseeker_ctg mode and must be uppercase A/T/C/G")
			sys.exit()
		motif = args.motif.strip()
		if re.match(r'^[ACGT]+$', motif) is None:
			print("--motif must be uppercase letters consisting of A/T/C/G only, e.g., TTTAGGG")
			sys.exit()
		for ctg_file, ctg_end in args.ctg:
			if not os.path.exists(ctg_file) or os.path.getsize(ctg_file) == 0:
				print(f"--ctg file doesn't exist or is empty: {ctg_file}")
				sys.exit()
			if ctg_end.upper() not in ["L", "R"]:
				print(f"--ctg endpoint must be L or R: {ctg_file} {ctg_end}")
				sys.exit()
		if args.filterDepthHifi is not None or args.filterDepthOnt is not None:
			print("telseeker_ctg mode does not support --filterDepthHifi or --filterDepthOnt in v1")
			sys.exit()
		if args.tel_n <= 0:
			print("--tel-n must be greater than 0")
			sys.exit()
		if args.tel_r <= 0 or args.tel_r > 1:
			print("--tel-r must be in the interval (0, 1]")
			sys.exit()

		work = args.work if args.work else 1
		read_inputs = {
			'hifi': args.hifi or [],
			'ont': args.ont or []
		}

		return [args.mode, args.remove, args.thread or '20', reads_file, args.out,
		        args.ctg, motif, work, args.edge, args.filterDepthHifi, args.filterDepthOnt,
		        args.MaximumExtensionLength, args.MaximumExtensionRound, data_type, ont_reads,
		        {'tel_n': args.tel_n, 'tel_r': args.tel_r, 'tel_mm': args.tel_mm}, read_inputs], kparameters, resume_params, external, vars(args)

	elif args.mode == "ctglinker":
		# Check files required for ctglinker mode
		if args.ctgseq:
			if os.path.exists(args.ctgseq) and os.path.getsize(args.ctgseq) != 0:
				seqfile = args.ctgseq
			else:
				print("contigs file doesn't exist or is empty")
				sys.exit()
		else:
			print("ctgseq parameter is required for ctglinker mode")
			sys.exit()

		return [args.mode, args.remove, args.thread or '20', reads_file, args.out,
		        seqfile, args.edge, args.filterDepthHifi, args.filterDepthOnt,
		        args.MaximumExtensionLength, args.MaximumExtensionRound, data_type, ont_reads], kparameters, resume_params, external, vars(args)

	else:
		print("You should use gapfiller or ctglinker or telseeker or telseeker_ctg!")
		sys.exit()

parameter, kparameters, resume_params, external, routing = getoptions()
if routing.get("ont_quality_cache"):
    from ONTAssemblyReads import validate_quality_cache_path
    os.environ["DEGAP_ONT_QUALITY_CACHE"] = str(validate_quality_cache_path(routing["ont_quality_cache"]))

#parameter: mode,remove,thread,reads,out,seqleft,seqright,flag,edge,filterDepthHifi,filterDepthOnt,MaximumExtensionLength,MaximumExtensionRound,data_type,ont_reads

def generate_gapfiller_visualization_report(output_dir, flag, max_extension_length):
    """
    生成gapfiller可视化报告

    Args:
        output_dir (str): gapfiller输出目录
        flag (str): 延伸方向 ('left' 或 'right')
        max_extension_length (int): 最大延伸长度限制
    """
    if os.path.exists(os.path.join(output_dir, "family-result.json")):
        from FamilyResult import load_result
        load_result(output_dir)
        print(f"Family report / 双向家族报告: {os.path.join(output_dir, 'family-report.html')}")
        return

    try:
        print("正在生成可视化报告...")

        # 创建可视化输出目录
        visualization_output = os.path.join(output_dir, "visualization_output")
        if not os.path.exists(visualization_output):
            os.makedirs(visualization_output)

        # 构建文件路径
        from pathlib import Path
        result_dir = Path(output_dir)
        log_file = result_dir / 'process.log'
        summary_file = result_dir / 'process.summary'

        if not log_file.exists():
            print(f"警告: 找不到日志文件 {log_file}，跳过可视化报告生成")
            return

        # 解析日志文件
        parser = GapfillerLogParser(log_file, summary_file if summary_file.exists() else None, result_dir)
        data = parser.parse_log()

        # 生成可视化报告
        generator = HTMLReportGenerator(data, visualization_output, result_dir,
                                      max_extension_length=max_extension_length,
                                      extension_flag=flag)
        report_path = generator.generate_report()

        print(f"可视化报告已生成: {report_path}")
        print(f"请在浏览器中打开: {report_path}")

    except Exception as e:
        print(f"生成可视化报告时出错: {e}")
        print("继续执行程序...")
reads=parameter[3]
out=parameter[4]

# Extract data_type from parameter list (position varies by mode)
if parameter[0] == "gapfiller":
    data_type = parameter[13]  # gapfiller has 15 parameters, data_type at index 13
elif parameter[0] == "ctglinker":
    data_type = parameter[11]  # ctglinker has 13 parameters, data_type at index 11
elif parameter[0] in ["telseeker", "telseeker_ctg"]:
    data_type = parameter[13]  # telseeker modes have data_type at index 13
else:
    data_type = 'hifi'  # fallback default

#make outpit file
if out[-1]=="/":
	out=out[:-1]
	parameter[4]=out
if os.path.exists(out)!=True:
	os.makedirs(out, exist_ok=True)

if parameter[0] == "telseeker_ctg":
	try:
		from TelSeekerCtg import validate_shared_manifest_compatibility
		validate_shared_manifest_compatibility(
			out,
			parameter[16],
			parameter[6],
			parameter[15],
		)
	except ValueError as e:
		print(f"telseeker_ctg cache mismatch: {e}")
		sys.exit(1)

# ============================================================
# STEP 1: File Preprocessing
# ============================================================
# Extract ont_reads parameter from parameter list
ont_reads = None
if len(parameter) >= 14 and parameter[0] == "gapfiller":
	ont_reads = parameter[14]  # ONT reads for gapfiller (index 14)
elif len(parameter) >= 13 and parameter[0] == "ctglinker":
	ont_reads = parameter[12]  # ONT reads for ctglinker (index 12)
elif len(parameter) >= 14 and parameter[0] in ["telseeker", "telseeker_ctg"]:
	ont_reads = parameter[14]  # ONT reads for telseeker (index 14)

# Preprocess reads files: create symlinks/conversions in processed_reads/
# This is STEP 1, always happens first
hifi_reads = reads  # Rename for clarity
(hifi_working_fa, hifi_original, hifi_fmt,
 ont_working_fa, ont_original, ont_fmt) = preprocess_reads_files(
	hifi_reads, ont_reads, out, data_type, external
)

# After preprocessing, we have:
# - processed_reads/hifi_reads.fa (or .fq if input was FASTQ)
# - processed_reads/ont_reads.fa (or .fq if input was FASTQ)
# - FASTA versions for workflow

# Store file information
original_reads_info = {
	'original_hifi': hifi_original,
	'original_ont': ont_original,
	'hifi_format': hifi_fmt,
	'ont_format': ont_fmt,
	'working_hifi': hifi_working_fa,  # Will be updated if depth filtering applied
	'working_ont': ont_working_fa     # Will be updated if depth filtering applied
}

print(f"Preprocessing completed:")
print(f"  HiFi: {hifi_working_fa} (format: {hifi_fmt})")
print(f"  ONT: {ont_working_fa} (format: {ont_fmt})")
print(f"  Original HiFi: {hifi_original}")
print(f"  Original ONT: {ont_original}")

# ============================================================
# STEP 2: Depth Filtering (Optional)
# ============================================================
# If depth filtering is enabled, filter the preprocessed reads from processed_reads/
# Then use filtered results for subsequent indexing and splitting

# Check filterDepthHifi and filterDepthOnt parameters
# NOTE: telseeker and ctglinker do not use selectRawReads for depth filtering
# because they don't have seqLeft/seqRight. Depth filtering for these modes
# should be done differently or skipped.
if parameter[0] == "gapfiller":
	filter_hifi = parameter[9] is not None   # filterDepthHifi for gapfiller
	filter_ont = parameter[10] is not None   # filterDepthOnt for gapfiller
	param_length = 14
	use_selectRawReads = True
elif parameter[0] == "ctglinker":
	filter_hifi = parameter[7] is not None   # filterDepthHifi for ctglinker
	filter_ont = parameter[8] is not None    # filterDepthOnt for ctglinker
	param_length = 12
	use_selectRawReads = False  # ctglinker doesn't use selectRawReads
elif parameter[0] in ["telseeker", "telseeker_ctg"]:
	filter_hifi = parameter[9] is not None   # filterDepthHifi for telseeker
	filter_ont = parameter[10] is not None   # filterDepthOnt for telseeker
	param_length = 14
	use_selectRawReads = False  # telseeker doesn't use selectRawReads
else:
	filter_hifi = False
	filter_ont = False
	use_selectRawReads = False

# Variables for final working files (will point to filtered or original)
final_hifi_fa = hifi_working_fa
final_ont_fa = ont_working_fa

if filter_hifi or filter_ont:
	print("\n=== Step 2: Depth Filtering ===")
	print(f"Depth filtering enabled: HiFi={filter_hifi}, ONT={filter_ont}")
	print(f"Input: processed_reads/ files")

	# Only use selectRawReads for gapfiller mode
	if use_selectRawReads:
		# Update parameter with preprocessed files as INPUT for depth filtering
		# For ONT-only mode, parameter[3] should be ont_working_fa, not hifi_working_fa
		if data_type == 'ont':
			parameter[3] = ont_working_fa if ont_working_fa else hifi_working_fa
		else:
			parameter[3] = hifi_working_fa
		
		if ont_working_fa and data_type == 'mixed':
			if parameter[0] == "gapfiller":
				parameter[14] = ont_working_fa

		# Import selectRawReads for depth filtering
		from selectRawReads import selectRawReads

		# For depth filtering, we need a temporary seedlen value
		temp_seedlen = 10000  # Temporary value for depth filtering

		# Execute depth filtering
		selectedReads = selectRawReads(parameter[:param_length], temp_seedlen)

		# Update final working files based on what was filtered
		if filter_hifi:
			final_hifi_fa = selectedReads.readFile  # Filtered HiFi reads (FASTA)
			print(f"HiFi depth filtering completed: {final_hifi_fa}")
			original_reads_info['working_hifi'] = final_hifi_fa
		else:
			print(f"HiFi depth filtering skipped, using: {final_hifi_fa}")

		if filter_ont and data_type == 'mixed':
			if hasattr(selectedReads, 'ont_readFile') and selectedReads.ont_readFile:
				final_ont_fa = selectedReads.ont_readFile  # Filtered ONT reads (FASTA)
				print(f"ONT depth filtering completed: {final_ont_fa}")
				original_reads_info['working_ont'] = final_ont_fa
			else:
				print("Warning: ONT filtering enabled but no filtered file generated")
		elif filter_ont and data_type == 'ont':
			final_hifi_fa = selectedReads.readFile  # For ONT-only mode, readFile contains ONT data
			print(f"ONT depth filtering completed: {final_hifi_fa}")
			original_reads_info['working_hifi'] = final_hifi_fa
		else:
			if data_type == 'mixed':
				print(f"ONT depth filtering skipped, using: {final_ont_fa}")

		print(f"Depth filtering summary:")
		print(f"  Final HiFi: {final_hifi_fa}")
		if data_type == 'mixed':
			print(f"  Final ONT: {final_ont_fa}")
	else:
		# telseeker/ctglinker: depth filtering not supported yet via selectRawReads
		print(f"  Note: Depth filtering for {parameter[0]} mode is not yet implemented")
		print(f"  Using preprocessed files without filtering")
		print(f"  HiFi: {final_hifi_fa}")
		if data_type == 'mixed':
			print(f"  ONT: {final_ont_fa}")
else:
	print("\n=== Step 2: Depth Filtering ===")
	print("Depth filtering disabled, using preprocessed files directly")
	print(f"  HiFi: {final_hifi_fa}")
	if data_type == 'mixed':
		print(f"  ONT: {final_ont_fa}")

# Resolve each platform independently: stats belong to the parent, offsets and
# rough-scan shards belong to the effective pool. Never rewrite a prepared alias.
from GapFillDefaults import use_kmers
from ReadStore import fasta_stats, open_store, read_stats_file, stats_match_parent
from ReadSubtraction import route
from AutoGapfillerPart1 import ReadsPreprocessor

routing['baseline'] = (
    routing.get('tandem_baseline')
    or routing.get('genome')
    or (routing.get('chr') if parameter[0] == 'telseeker' else None)
    or routing.get('ctgseq')
)
if parameter[0] == 'gapfiller' and not (Path(out) / 'read-subtraction').is_symlink():
    routing['protected_flanks'] = {'left': parameter[5], 'right': parameter[6]}
platforms = ('hifi', 'ont') if data_type == 'mixed' else (data_type,)
parents = {'hifi': final_hifi_fa, 'ont': final_ont_fa or final_hifi_fa}
stats, policy, handles, paths, effective = {}, {}, {}, {}, {}
prepared_dir = Path(out).absolute() / 'processed_reads'
for kind in platforms:
    label = 'HiFi' if kind == 'hifi' else 'ONT'
    parent = parents[kind]
    stat = Path(out)/(label+'.reads.stat')
    stats_parent = external.get(kind, {}).get('parent_fasta', parent)
    if kind not in external and stat.is_symlink():
        # AutoGapfiller child gap workers link shared 01.reads_preprocessor/*.reads.stat
        # without re-passing --prepared-*; inherit verified pre-subtracted parent_fasta
        # from the sibling preprocessing_config.json so child workers never re-profile a subset.
        parent_cfg_path = stat.resolve().parent / 'preprocessing_config.json'
        if parent_cfg_path.is_file():
            try:
                import json as _json
                _pcfg = _json.loads(parent_cfg_path.read_text())
            except (OSError, ValueError):
                _pcfg = {}
            _pext = ((_pcfg.get('input_contract') or {}).get('external') or {}).get(kind) or {}
            _pstats = (_pcfg.get('stats_sources') or {}).get(kind) or {}
            _recorded_pool = _pcfg.get(kind + '_fasta') or _pext.get('path')
            inherited = _pext.get('parent_fasta') or _pstats.get('path')
            if (
                inherited
                and _recorded_pool
                and Path(inherited).is_file()
                and Path(parent).resolve() == Path(_recorded_pool).resolve()
            ):
                stats_parent = str(Path(inherited).resolve())
    stats_index_dir = (
        prepared_dir
        if Path(stats_parent).absolute().parent == prepared_dir and not prepared_dir.is_symlink()
        else Path(out).absolute()
    )
    expected_stats = fasta_stats(stats_parent, directory=stats_index_dir)
    loaded_stats = read_stats_file(stat) if stat.is_file() and stat.stat().st_size else None
    if not stats_match_parent(loaded_stats, expected_stats):
        if stat.is_symlink():
            raise ValueError(
                f"Linked {label}.reads.stat mismatches parent library {stats_parent}; "
                "refusing to overwrite shared preprocessor statistics"
            )
        generate_stats_with_seqkit(stats_parent, stat)
        loaded_stats = read_stats_file(stat)
        if not stats_match_parent(loaded_stats, expected_stats):
            raise ValueError(f"Generated {label} statistics mismatch full parent library")
    stats[kind] = loaded_stats
    pool = str(route(routing, parent, kind, out, int(float(stats[kind]['SeedLength']))))
    effective[kind] = pool
    original_reads_info['working_'+kind] = pool
    policy[kind] = bool(Path(pool).stat().st_size) and use_kmers(routing, pool)
    idx = Path(out)/(kind+'_reads.idx')
    if (
        external.get(kind, {}).get('parts')
        and not external.get(kind, {}).get('parent_fasta')
        and parameter[0].startswith('telseeker')
        and not idx.exists()
        and Path(pool).stat().st_size <= 64 * 1024 * 1024
    ):
        # Explicit legacy small-fixture parts retain the SQLite path exposed to native callers.
        SeqIO.index_db(str(idx), [pool], 'fasta').close()
    handles[kind] = open_store(pool, out, kind, legacy_path=Path(out)/'reads.idx' if len(platforms)==1 else None)
    paths[kind] = str(idx if idx.exists() else Path(out)/'reads.idx' if len(platforms)==1 and (Path(out)/'reads.idx').exists() else pool)
    parts = Path(out)/(kind+'_reads_part')
    if policy[kind] and Path(pool).stat().st_size and not any(parts.glob('*.fa*')):
        old = Path(out)/'reads_part'
        if len(platforms)==1 and any(old.glob('*.fa*')) and not parts.exists() and routing.get('read_subtraction','off')=='off':
            parts.symlink_to(old.resolve())
        else:
            ReadsPreprocessor.split_pool(out, pool, kind)

primary = platforms[0]
kparameters[2] = policy[primary] if len(set(policy.values()))==1 else policy
parameter[3] = effective[primary]
if data_type == 'mixed':
    parameter[12 if parameter[0]=='ctglinker' else 14] = effective['ont']
main_readsdict = handles[primary]
main_ont_readsdict = handles.get('ont') if data_type=='mixed' else None
main_stats = stats[primary]
lenmax = int(main_stats['MaxLength'])
mean_length = int(main_stats.get('TolalLenth', main_stats.get('TotalLength'))) / int(main_stats['Number'])
seedlen = int(float(main_stats['SeedLength']))
hifiseedlen = int(float(stats['hifi']['SeedLength'])) if 'hifi' in stats else None
ontseedlen = int(float(stats['ont']['SeedLength'])) if 'ont' in stats else None
parameter.append(paths[primary] if parameter[0].startswith('telseeker') else main_readsdict)

# Ensure maximum read length and seed lengths are added to parameter list
parameter.append(lenmax)  # Add maxReadsLen

# In mixed mode, use respective seedlen for each data type
if data_type == 'mixed':
	# Use respective seed lengths for HiFi and ONT
	hifi_seed = hifiseedlen if hifiseedlen is not None else seedlen
	ont_seed = ontseedlen if (ontseedlen is not None) else seedlen
	
	print(f"\n[Mixed Mode] Separate seed length strategy:")
	print(f"  HiFi seed length: {hifi_seed} bp (for hifi.inputCutSequence.fasta)")
	print(f"  ONT seed length:  {ont_seed} bp (for ont.inputCutSequence.fasta)")
	print(f"  Rationale: Each data type uses its own optimal seed length\n")
	
	parameter.append(hifi_seed)  # HiFi seedLen = HiFi's own seedlen
	parameter.append(ont_seed)   # ONT seedLen = ONT's own seedlen
else:
	# Single data type mode: use respective seedlen
	parameter.append(hifiseedlen if hifiseedlen is not None else seedlen) # Add HiFi seedLen
	# Only set ONT seedLen when ONT reads are available; otherwise leave as None
	if data_type == 'ont':
		if 'ontseedlen' in locals() and ontseedlen is not None:
			parameter.append(ontseedlen)
		else:
			parameter.append(seedlen)  # Fallback to main seedlen
	else:
		parameter.append(None)   # HiFi-only mode, no ONT seedLen

# Add original reads info for hifiasm FASTQ conversion
# Note: original_reads_info was already created during preprocessing
# Just append it to parameter list
parameter.append(original_reads_info)

# Add ONT readsDict for mixed mode
# For telseeker, pass ONT index path string (if available) instead of object
parameter.append(paths.get('ont') if data_type=='mixed' and parameter[0].startswith('telseeker') else main_ont_readsdict)

print("Calculating average and maximum read lengths...")
print(f"Average read length: {mean_length:.2f}, maximum read length: {lenmax}")

# Display seed length information based on mode
if data_type == 'mixed':
	print(f"Final seed lengths (unified for mixed mode):")
	print(f"  HiFi seed length: {parameter[-4]} bp (set to ONT seedlen)")
	print(f"  ONT seed length:  {parameter[-3]} bp (original)")
else:
	print(f"HiFi seed length: {hifiseedlen if hifiseedlen is not None else seedlen}")
	print(f"ONT seed length: {ontseedlen if ontseedlen is not None else seedlen}")

print(f"Parameter list length: {len(parameter)}")  # Print parameter length for debugging
print(parameter)

# Unpack resume parameters
resume_round, resume_auto, bridge_contigs, bridge_plan, read_bridge_plan, tandem_baseline = resume_params

# Set up resume functionality
if resume_auto:
    # Automatically search for checkpoint file
    checkpoint_file = out+"/checkpoint.info"
    if os.path.exists(checkpoint_file):
        try:
            with open(checkpoint_file, 'r') as f:
                checkpoint_data = f.read().strip()
                if checkpoint_data and checkpoint_data.startswith("round:"):
                    resume_round = int(checkpoint_data.split("round:")[1])
                    print(f"Auto resume mode: Found checkpoint information, will continue from round{resume_round}")
        except Exception as e:
            print(f"Failed to read checkpoint information: {e}")
            resume_round = None

# Execute main functionality
if parameter[0] == "gapfiller":
    # original_reads_info已经在上面添加过了，不需要重复添加

    if resume_round is not None:
        # If specified which round to continue from, set resume_round attribute
        print(f"Preparing to continue from round{resume_round}...")
        gapfiller = GapFiller(parameter, kparameters, bridge_contigs=bridge_contigs, bridge_plan=bridge_plan, read_bridge_plan=read_bridge_plan, tandem_baseline=tandem_baseline)
        gapfiller.resume_round = resume_round
    else:
        # Normal startup
        GapFiller(parameter, kparameters, bridge_contigs=bridge_contigs, bridge_plan=bridge_plan, read_bridge_plan=read_bridge_plan, tandem_baseline=tandem_baseline)

    # 生成可视化报告
    output_dir = parameter[4]  # parameter[4] is the output directory
    flag = parameter[7]        # parameter[7] is the flag
    max_extension_length = parameter[11]  # parameter[11] is MaximumExtensionLength
    max_extension_round = parameter[12]   # parameter[12] is MaximumExtensionRound
    generate_gapfiller_visualization_report(output_dir, flag, max_extension_length)
elif parameter[0] == "ctglinker":
    if resume_round is not None:
        print(f"Warning: ctglinker mode does not support resume functionality yet, will ignore --resume parameter")

    # The parameter list should already contain readsDict, maxReadsLen, hifiSeedLen, ontSeedLen, original_reads_info, ont_readsDict
    # from the processing above (lines 1107-1163)
    # Expected structure: [mode, remove, thread, reads, out, genomeSeq, edge, filterDepthHifi, filterDepthOnt,
    #                      MaximumExtensionLength, MaximumExtensionRound, data_type, ont_reads, readsDict,
    #                      maxReadsLen, hifiSeedLen, ontSeedLen, original_reads_info, ont_readsDict]
    print(f"CtgLinker parameter list length: {len(parameter)}")
    print(f"CtgLinker parameters: {[str(p)[:50] + '...' if isinstance(p, str) and len(str(p)) > 50 else p for p in parameter]}")

    # Normal startup for ctglinker
    CtgLinker(parameter, kparameters)
    
    # Run CtgLinkerCheck to analyze and validate results
    print("\n=== Running CtgLinker Result Check ===")
    try:
        import CtgLinkerCheck
        from CtgLinkerCheck import CtgLinkerCheck
        
        output_dir = parameter[4]  # parameter[4] is the output directory
        checker = CtgLinkerCheck(output_dir)
        check_result = checker.run()
        
        print(f"CtgLinker check completed: {len(check_result['valid_scaffolds'])} valid scaffolds")
        
    except Exception as e:
        if os.path.exists(os.path.join(parameter[4], "ctglinker-result.json")):
            raise
        print(f"Error running CtgLinker check: {e}")
        print("Continuing with visualization...")
        check_result = None
    
    # Generate visualization report
    print("\n=== Generating CtgLinker Visualization Report ===")
    try:
        import CtgLinkerVisualizer
        from CtgLinkerVisualizer import CtgLinkerVisualizer
        
        visualizer = CtgLinkerVisualizer(output_dir)
        report_path = visualizer.generate_report()
        
        print(f"CtgLinker visualization report generated: {report_path}")
        print(f"Please open in browser: {report_path}")
        
    except Exception as e:
        if os.path.exists(os.path.join(parameter[4], "ctglinker-result.json")):
            raise
        print(f"Error generating CtgLinker visualization report: {e}")
        print("Continuing execution...")
elif parameter[0] == "telseeker":
    # The parameter list should already contain readsDict, maxReadsLen, hifiSeedLen, ontSeedLen
    # from the processing above
    # Expected structure: [mode, remove, thread, reads, out, genome_fasta, motif, work, edge, filterDepthHifi, filterDepthOnt, MaximumExtensionLength, MaximumExtensionRound, data_type, ont_reads, target_ends, tel_read_params, readsDict, maxReadsLen, hifiSeedLen, ontSeedLen, original_reads_info, ont_readsdict]
    print(f"TelSeeker parameter list length: {len(parameter)}")
    print(f"TelSeeker parameters: {[str(p)[:50] + '...' if isinstance(p, str) and len(str(p)) > 50 else p for p in parameter]}")

    # Check if using genome mode (multiple chromosomes) or single chromosome mode
    genome_file = parameter[5]  # This is the genome/chr file
    work_param = parameter[7] if len(parameter) > 7 else 1  # Work parameter for parallel processing

    # Check if genome file contains multiple chromosomes
    from Bio import SeqIO
    chr_count = 0
    try:
        for record in SeqIO.parse(genome_file, "fasta"):
            chr_count += 1
            if chr_count > 1:
                break
    except:
        chr_count = 1

    # Use unified TelSeeker for genome-wide processing
    # TelSeeker now handles both single and multiple chromosomes automatically
    print(f"[DEGAP] Using TelSeeker for genome-wide processing ({chr_count} chromosome(s), {work_param} parallel workers)")
    from TelSeeker import TelSeeker
    telseeker = TelSeeker(parameter, kparameters)
    if telseeker.run() != 'skipped':
        from OutputRetention import clean_job
        clean_job(out, parameter[1], 'telseeker')
elif parameter[0] == "telseeker_ctg":
    print(f"TelSeekerCtg parameter list length: {len(parameter)}")
    print(f"TelSeekerCtg parameters: {[str(p)[:50] + '...' if isinstance(p, str) and len(str(p)) > 50 else p for p in parameter]}")

    from TelSeekerCtg import TelSeekerCtg
    telseeker_ctg = TelSeekerCtg(parameter, kparameters)
    telseeker_ctg.run()
if parameter[0] in ('gapfiller', 'ctglinker'):
    from OutputRetention import clean_job
    clean_job(parameter[4], parameter[1], parameter[0])

print('welldone')
