#!/usr/bin/env bash

set -euo pipefail

PREPARE_REPORT_ARGS=("$@")

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
COMMON_LIB="${SCRIPT_DIR}/lib/incremental_common.sh"
[[ -f "$COMMON_LIB" ]] || {
  echo "ERROR: Missing server library: $COMMON_LIB" >&2
  exit 1
}
# shellcheck source=lib/incremental_common.sh
source "$COMMON_LIB"
# shellcheck source=lib/workspace_paths.sh
source "${SCRIPT_DIR}/lib/workspace_paths.sh"

WORK_ROOT="$(pwd)/gpm_server"
THREADS="10"
ARCHIVE_FORMAT="tar.gz"
MINIMAP_PRESET="asm10"
MINIMAP_BATCH="1G"
MINIMAP_FILTER="0.005"
if [[ ${GPM_REPLAY_REFERENCE_ONLY_FILTER:-0} == 1 ]]; then MINIMAP_FILTER="default"; fi
SELF_MIN_CHAIN_SCORE="200"
SELF_MINIMIZERS="100"
SKIP_SELF=false
CHR_ASSIGNMENT_MIN_COVERAGE_PERCENT="60"
CEN_SRC=""
CEN_MIN_LEN="10000"
CEN_MIN_IDENTITY="80"
LGZ_MERYL="meryl"
LGZ_MERQURY="merqury.sh"
LGZ_CRAQ=""
LGZ_READS_QC_MODE="standard"
GAPFILL_TOOLS=""
TEL_OPTIONS=()
TEL_FRESH=0
LGZ_MINIMAP2="minimap2"
LGZ_NUCMER="nucmer"
LGZ_DELTA_FILTER="delta-filter"
LGZ_SHOW_COORDS="show-coords"
LGZ_QC_MEMORY_GB="80"
LGZ_KMER_SIZE="21"
LGZ_REFILL_MAX_LENGTH="1000000"
LGZ_EXECUTION_PROFILE="optimized"
CHR_ASSIGNMENT_POLICY="v2"
DONOR_POLICY="donor_locus_policy_v2"
DONOR_SCOPE_POLICY="safe_donor_pool_v2"
LGZ_STEP1_MUMMER_SCOPE="gap-screen"
LGZ_STEP2_MUMMER_SCOPE="gap-screen"

usage() {
  cat <<'EOF'
Usage:
  bash server/prepare.sh \
    --ref [<reference_name>] <reference_fasta_path> \
    --ds [<dataset_name>] <dataset_fasta_path> \
    [-o|--out <gpm_server_output_dir>] \
    [--score|-s <chr_assignment_min_coverage_percent>] \
    [--minimap-preset asm10|asm5] \
    [-K|--minimap-batch <bases>] \
    [-f|--minimap-filter <fraction>] \
    [--threads|-t <thread_budget>] \
    [--archive-format tar.gz|zip] \
    [--skip-self] \
    [--chr-assignment-policy v1|v2] \
    [--donor-policy v1|v2] \
    [--donor-scope pool|global] \
    [--tel <motif> <min_repeat>] \
    [--cen <centromere_repeat_fasta>] \
    [--cen-min-len <min_supported_region_bp>] \
    [--cen-min-identity <min_identity_percent>] \
    [--hifi <reads_file> ...] \
    [--ont <reads_file> ...] \
    [--tel-tools all|none|CSV] \
    [--gap-tools all|none|CSV] \
    [--lgz-qc-memory-gb <memory_gb>] \
    [--lgz-kmer-size <kmer_size>] \
    [--max-fill <bp>] \
    [--lgz-execution-profile optimized|baseline] \
    [--lgz-step1-mummer-scope gap-screen|full] \
    [--lgz-step2-mummer-scope gap-screen|full] \
    [--ds [<dataset_name>] <dataset_fasta_path> ...]

Example:
  bash server/prepare.sh \
    --ref /path/to/rice_IRGSP_1_0.fa \
    --ds /path/to/hifi.fa \
    --ds /path/to/flye.fa \
    --score 60

Behavior:
  - Alternative: -b / --backbone <chromosomes.fa> (pre-filtered; every record is a target).
    With --ds, donors are those explicit assemblies only. Without --ds, typed reads are required and LGZ repair is never run.
    Optional --ref is a comparison genome, not the working chromosome axis.
  - --ref and --ds accept either <name> <fasta> or just <fasta>
  - When name is omitted, derives it from the FASTA basename, removes .gz and one .fa/.fasta/.fna suffix, and replaces runs outside A-Z, a-z, 0-9, dot, underscore, and hyphen with _
  - Uses default work root: ./gpm_server under the current working directory
  - Supports -o/--out to choose another work root
  - Supports --score/-s to set the chr assignment coverage threshold, default: 60
  - Uses Minimap2 for reference/pairwise alignments; MUMmer --maxmatch for cen repeats
  - Supports --minimap-preset, default: asm10
  - Initial-reference mapping: -K/--minimap-batch defaults to 1G; try 500M if memory is insufficient (not a RAM limit)
  - Supports --threads/-t to choose the total compute-thread budget, default: 10
  - Independent reference and chromosome-local alignments share this budget
  - Default delivery: tar.gz compressed with pigz using the thread budget; --archive-format zip keeps ZIP output
  - Official and user-local tel/cen libraries are enabled automatically and frozen into the project
  - Repeatable --tel <motif> <min_repeat> adds one-run rules to both libraries
  - --cen <centromere_repeat_fasta> adds one-run repeats; headers do not bind chromosomes
  - --cen-min-identity filters hits; --cen-min-len filters merged candidate support (defaults: 80%, 10000 bp)
  - Manage local entries with library.sh list/add-tel/add-cen/remove; updates leave local/ unchanged
  - The first --ds remains project-primary metadata; q0 is selected across all initial datasets using alignment evidence
  - --hifi and/or --ont register post-LGZ refinement reads; each accepts multiple files and can repeat
  - --gap-tools / -gt (alias --gapfill-tools): all, none, or CSV; default degap with reads.
  - --tel-tools / -tt (alias --telomere-tools): all, none, or CSV; default degap (DEGAP TelSeeker; alias telseeker) on first typed reads in a project-output v2 workspace without tool flags.
  - --gapfill-tools chooses independent refinement tools (default: DEGAP with reads; no reads: LGZ-only)
  - Reads do not filter q0 or rank LGZ donors in new workspaces; original LGZ outputs stay unchanged
  - --max-fill sets the Step2 optimized refill length limit in bp, default: 1000000
  - Legacy --grt-* options remain accepted aliases for --lgz-* options
  - LGZ defaults: optimized execution, direct gap-window gap-screen Step1 and Step2
  - --lgz-execution-profile baseline restores legacy scheduling and per-chromosome refill
  - Q0 selects one assembly backbone per chromosome using existing dataset-to-reference alignments.
  - --lgz-step1-mummer-scope full / --lgz-step2-mummer-scope full restore the complete MUMmer alignment scope
  - Project-wide -f/--minimap-filter defaults to 0.005; an override may change alignments. No automatic calibration for new projects.
  - Discovers minimap2, nucmer, delta-filter, and show-coords from PATH and records their resolved paths
  - No reads: LGZ-only; later append with bash run_all.sh --hifi reads.fq.gz [--ont reads.fq.gz]
  - --reads, --reads-type and --reads-qc are legacy resume options, not accepted for new preparation
  - Generates staged chromosome-partitioned run commands
  - --skip-self is allowed only when no chr group requires same-dataset candidate alignments
  - New workspaces pin --chr-assignment-policy v2, --donor-policy v2 (donor_locus_policy_v2) and
    --donor-scope pool (safe_donor_pool_v2); pass v1/global to pin the historical behaviour
  - Accepts plain FASTA inputs such as .fa/.fasta/.fna
  - Accepts gzip-compressed FASTA inputs such as .fa.gz/.fasta.gz/.fna.gz
  - Normalizes reference/assembly FASTA under 01_inputs/; refinement reads remain separate typed inputs
  - Creates .fai with samtools faidx when missing
  - Stores reference, dataset, package and track-order metadata under .runtime/metadata/
  - Generates 02_alignments/*/command.sh, .runtime/run_all/plan.tsv, and <work_root>/run_all.sh
  - LGZ failures stop execution; refinement tools fail independently, retain successful deliveries, and return aggregate nonzero
  - run_all.sh writes live progress and current status under <work_root>/.runtime/logs/
  - run_all.sh holds an exclusive workspace lock while active
  - Open <work_root>/06_report/report.html for the overview, LGZ process and per-tool refinement reports
  - New jobs: take <output-name>.lgz.fa and <output-name>.<tool>.fa directly from 05_final/; see results.tsv for current/previous publications
  - Embeds each finalized process report in its delivery archives; no separate report ZIP is created
  - Generates package/export helpers under .runtime/commands/
  - run_all.sh is staged as: vs_ref -> chr assignment helper -> chr-local q0 alignments -> q0 supplementary evidence -> LGZ q0/D0/Dtel -> LGZ Step1 -> LGZ Step2 -> LGZ telomere/q3 finalization -> per-chr commands -> LGZ evidence/package validation -> refinement -> project Full/Light delivery
  - New jobs have one <output-name>.full and one <output-name>.light archive in 07_delivery/; automatic tools are imported together.
  - --skip-self conflicts with multiple same-dataset q0 candidates; assignment/evidence preparation stops with an error
  - Prints all generated staged commands to the terminal for manual copy/paste
EOF
}

make_executable_if_supported() {
  local path="$1"
  [[ -f "$path" ]] || die "Generated script is missing: $path"
  chmod +x "$path" 2>/dev/null || true
}

validate_score() {
  local value="$1"
  [[ "$value" =~ ^[0-9]+([.][0-9]+)?$ ]] || die "Invalid --score value '$value'. Use a number from 0 to 100."
  awk -v value="$value" 'BEGIN { exit (value >= 0 && value <= 100 ? 0 : 1) }' \
    || die "Invalid --score value '$value'. Use a number from 0 to 100."
}

validate_tel_motif() {
  local value="$1"
  [[ "$value" =~ ^[ACGTacgt]+$ ]] || die "Invalid --tel motif '$value'. Use only A/C/G/T bases."
}

validate_tel_repeat() {
  local value="$1"
  [[ "$value" =~ ^[1-9][0-9]*$ ]] || die "Invalid --tel min_repeat '$value'. Use a positive integer."
}

validate_cen_min_len() {
  local value="$1"
  [[ "$value" =~ ^[1-9][0-9]*$ ]] || die "Invalid --cen-min-len '$value'. Use a positive integer."
}

validate_cen_min_identity() {
  local value="$1"
  [[ "$value" =~ ^[0-9]+([.][0-9]+)?$ ]] || die "Invalid --cen-min-identity '$value'. Use a number from 0 to 100."
  awk -v value="$value" 'BEGIN { exit (value >= 0 && value <= 100 ? 0 : 1) }' \
    || die "Invalid --cen-min-identity '$value'. Use a number from 0 to 100."
}

validate_minimap_preset() {
  local value="$1"
  case "$value" in
    asm10|asm5)
      ;;
    *)
      die "Invalid --minimap-preset '$value'. Use asm10 or asm5."
      ;;
  esac
}

validate_self_alignment_integer() {
  local option="$1"
  local value="$2"
  [[ "$value" =~ ^[1-9][0-9]*$ ]] || die "Invalid ${option} '$value'. Use a positive integer."
}

validate_threads() {
  local value="$1"
  [[ "$value" =~ ^[1-9][0-9]*$ ]] || die "Invalid --threads value '$value'. Use a positive integer."
}

validate_positive_integer() {
  local option_name="$1"
  local value="$2"
  [[ "$value" =~ ^[1-9][0-9]*$ ]] || die "Invalid ${option_name} '$value'. Use a positive integer."
}

sanitize_fasta_basename() {
  local src="$1"
  local base
  base="$(basename "$src")"
  base="${base%.gz}"
  base="${base%.*}"
  base="$(printf '%s' "$base" | sed -E 's/[^A-Za-z0-9._-]+/_/g; s/-/_/g')"
  [[ -n "$base" ]] || base="ref_centromeres"
  printf '%s.fa\n' "$base"
}

shell_quote() {
  printf '%q' "$1"
}

write_alignment_command_script() {
  local output_path="$1"
  local run_dir="$2"
  local target_fa="$3"
  local query_fa="$4"
  local self_mode="$5"
  local result_name="${6:-result.paf}"
  local runtime_threads="\"\${GPM_TASK_THREADS:-${THREADS}}\""
  local initial_reference="${7:-false}"

  {
    printf '#!/usr/bin/env bash\n'
    printf 'set -euo pipefail\n'
    printf 'cd %s\n' "$(shell_quote "$run_dir")"
    printf '(minimap2 --version > tool_version.txt 2>&1 || printf %s > tool_version.txt)\n' "$(shell_quote $'unknown\n')"
    printf 'minimap2 -c -x %s ' "$(shell_quote "$MINIMAP_PRESET")"
    if [[ "$initial_reference" == "true" ]]; then
      printf -- '-K "${GPM_RUN_MINIMAP_BATCH:-%s}" ' "$MINIMAP_BATCH"
    fi
    if [[ "$MINIMAP_FILTER" != default && ( "$initial_reference" == true || ${GPM_REPLAY_REFERENCE_ONLY_FILTER:-0} != 1 ) ]]; then
      printf -- '-f %s ' "$(shell_quote "$MINIMAP_FILTER")"
    fi
    if [[ "$self_mode" == "true" ]]; then
      printf -- '-X '
    fi
    printf -- '-t %s -o %s %s %s > stdout.log 2> stderr.log\n' \
      "$runtime_threads" \
      "$(shell_quote "$result_name")" \
      "$(shell_quote "$target_fa")" \
      "$(shell_quote "$query_fa")"
  } > "$output_path"
  make_executable_if_supported "$output_path"
}

resolve_required_command() {
  local command_name="$1"
  local resolved
  resolved="$(command -v "$command_name")" \
    || die "Required command not found in PATH: $command_name"
  if [[ "$resolved" != /* ]]; then
    resolved="$(cd "$(dirname "$resolved")" && pwd)/$(basename "$resolved")"
  fi
  printf '%s\n' "$resolved"
}

require_mummer_help_option() {
  local executable="$1"
  local help_flag="$2"
  local option_pattern="$3"
  local option_label="$4"
  local install_guidance="$5"
  local help_output
  local help_line
  local found="false"

  help_output="$("$executable" "$help_flag" 2>&1 || true)"
  while IFS= read -r help_line; do
    if [[ "$help_line" =~ $option_pattern ]]; then
      found="true"
      break
    fi
  done <<<"$help_output"
  if [[ "$found" != "true" ]]; then
    die "Incompatible MUMmer tool '$executable': missing required option $option_label. $install_guidance"
  fi
}

validate_mummer4_capabilities() {
  local nucmer_path="$1"
  local delta_filter_path="$2"
  local show_coords_path="$3"
  local nucmer_guidance="Install a current MUMmer4 build with nucmer --batch and -t/--threads support."
  local utility_guidance="Install a complete MUMmer4 build whose delta-filter and show-coords utilities support the LGZ recipe."

  require_mummer_help_option \
    "$nucmer_path" --help '^[[:space:]]*--batch([=[:space:]]|$)' --batch \
    "$nucmer_guidance"
  require_mummer_help_option \
    "$nucmer_path" --help '^[[:space:]]*-t([|,[:space:]]|$)' -t/--threads \
    "$nucmer_guidance"
  require_mummer_help_option \
    "$delta_filter_path" -h '^[[:space:]]*-l([|,[:space:]]|$)' -l \
    "$utility_guidance"
  require_mummer_help_option \
    "$show_coords_path" -h '^[[:space:]]*-r([|,[:space:]]|$)' -r \
    "$utility_guidance"
  require_mummer_help_option \
    "$show_coords_path" -h '^[[:space:]]*-l([|,[:space:]]|$)' -l \
    "$utility_guidance"
}

copy_script_template() {
  local template_name="$1"
  local output_path="$2"
  local template_path="${SCRIPT_DIR}/templates/${template_name}"

  [[ -f "$template_path" ]] || die "Missing template: $template_path"
  cp -f "$template_path" "$output_path"
  python3 "${SCRIPT_DIR}/tools/workspace_layout.py" --server-dir "$WORK_ROOT" \
    --render-shell "$output_path" --logical-script "$template_name"
  make_executable_if_supported "$output_path"
}

write_package_scripts() {
  local work_root="$1"

  copy_script_template "package_full_zip.sh" "$(cgat_workspace_path "${work_root}" "package_full_zip.sh")"
  copy_script_template "package_light_zip.sh" "$(cgat_workspace_path "${work_root}" "package_light_zip.sh")"
}

write_export_final_path_fasta_script() {
  local work_root="$1"
  copy_script_template "export_final_path_fasta.sh" "$(cgat_workspace_path "${work_root}" "export_final_path_fasta.sh")"
}

write_prepare_lib() {
  local work_root="$1"
  local lib_src="${SCRIPT_DIR}/lib"
  local lib_dst="$(cgat_workspace_path "${work_root}" ".lib/lib")"
  local tools_src="${SCRIPT_DIR}/tools"
  local tools_dst="$(cgat_workspace_path "${work_root}" ".lib/tools")"
  local contracts_src="${SCRIPT_DIR}/contracts"
  local contracts_dst="$(cgat_workspace_path "${work_root}" ".lib/contracts")"

  [[ -d "$lib_src" ]] || die "Missing server library directory: $lib_src"
  [[ -d "$tools_src" ]] || die "Missing server tools directory: $tools_src"
  [[ -d "$tools_src/lgz_core" ]] || die "Missing LGZ core package: $tools_src/lgz_core"
  [[ -f "$tools_src/lgz_app_package.py" ]] || die "Missing App delivery package builder: $tools_src/lgz_app_package.py"
  [[ -d "$contracts_src" ]] || die "Missing server contracts directory: $contracts_src"
  rm -rf "$lib_dst"
  rm -rf "$tools_dst"
  rm -rf "$contracts_dst"
  mkdir -p "$(dirname "$lib_dst")"
  mkdir -p "$tools_dst"
  mkdir -p "$contracts_dst"
  cp -R "$lib_src" "$lib_dst"
  cp -f "$tools_src"/*.py "$tools_src/gapfill.default.toml" "$tools_dst"/
  cp -R "$tools_src/grt_core" "$tools_dst/grt_core"
  cp -R "$tools_src/lgz_core" "$tools_dst/lgz_core"
  cp -R "$tools_src/degap_core" "$tools_dst/degap_core"
  cp -R "$tools_src/long_cigar_recovery" "$tools_dst/long_cigar_recovery"
  find "$tools_dst/grt_core" "$tools_dst/lgz_core" "$tools_dst/degap_core" -type d -name '__pycache__' -prune -exec rm -rf {} +
  cp -f "$contracts_src"/*.json "$contracts_dst"/
  # Record the actual installation, not a guessed default, for later updates.
  printf '%s\n' "$SCRIPT_DIR" > "$(cgat_workspace_path "${work_root}" ".lib/server-tools.path")"
  if [[ -f "${SCRIPT_DIR}/SOURCE.json" ]]; then
    cp -f "${SCRIPT_DIR}/SOURCE.json" "$(cgat_workspace_path "${work_root}" ".lib/SOURCE.json")"
  fi
}

write_add_dataset_script() {
  local work_root="$1"
  copy_script_template "add_dataset.sh" "$(cgat_workspace_path "${work_root}" "add_dataset.sh")"
}

write_add_ctg_script() {
  local work_root="$1"
  copy_script_template "add_ctg.sh" "$(cgat_workspace_path "${work_root}" "add_ctg.sh")"
}

write_reference_segments_metadata() {
  local ref_fa="$1"
  local output_path="$2"
  local scanner="${SCRIPT_DIR}/tools/reference_segments.py"

  [[ -f "$scanner" ]] || die "Missing reference segment scanner: $scanner"
  python3 "$scanner" "$ref_fa" "$output_path"
}

collect_reference_chr_names() {
  local ref_fa="$1"
  local ref_fai="${ref_fa}.fai"
  if [[ -s "$ref_fai" && ! "$ref_fa" -nt "$ref_fai" ]]; then
    awk -F '\t' '$1 != "" { print $1 }' "$ref_fai"
    return 0
  fi
  awk '
    /^>/ {
      name = substr($0, 2)
      sub(/[[:space:]].*$/, "", name)
      print name
    }
  ' "$ref_fa"
}

stage_datasets_parallel() {
  local max_workers="$THREADS"
  if (( max_workers > 6 )); then
    max_workers=6
  fi
  if (( max_workers < 1 )); then
    max_workers=1
  fi

  local -a fifo_pids=()
  local active_count=0
  local stage_rc=0
  local use_wait_n=false
  if (( BASH_VERSINFO[0] > 4 || (BASH_VERSINFO[0] == 4 && BASH_VERSINFO[1] >= 3) )); then
    use_wait_n=true
  fi

  local i ds_name ds_src ds_dst worker_pid rc
  for i in "${!DATASET_NAMES[@]}"; do
    ds_name="${DATASET_NAMES[$i]}"
    ds_src="${DATASET_SRCS[$i]}"
    ds_dst="$(cgat_workspace_path "${WORK_ROOT}" "data/datasets/${ds_name}.fa")"
    (
      trap - EXIT
      set -euo pipefail
      child_pid=""
      cleanup_worker() {
        if [[ -n "$child_pid" ]]; then
          if command -v pkill >/dev/null 2>&1; then
            pkill -P "$child_pid" 2>/dev/null || true
          fi
          kill "$child_pid" 2>/dev/null || true
        fi
        exit 143
      }
      trap cleanup_worker TERM INT
      materialize_fasta_input "$ds_src" "$ds_dst" &
      child_pid=$!
      wait "$child_pid"
      ensure_fai "$ds_dst" &
      child_pid=$!
      wait "$child_pid"
    ) &
    worker_pid=$!
    fifo_pids+=("$worker_pid")
    active_count=$((active_count + 1))

    if (( active_count >= max_workers )); then
      rc=0
      if [[ "$use_wait_n" == "true" ]]; then
        wait -n || rc=$?
      else
        wait "${fifo_pids[0]}" || rc=$?
        fifo_pids=("${fifo_pids[@]:1}")
      fi
      active_count=$((active_count - 1))
      if (( rc != 0 )); then
        stage_rc="$rc"
        break
      fi
    fi
  done

  if (( stage_rc == 0 )); then
    if [[ "$use_wait_n" == "true" ]]; then
      while (( active_count > 0 )); do
        rc=0
        wait -n || rc=$?
        active_count=$((active_count - 1))
        if (( rc != 0 )); then
          stage_rc="$rc"
          break
        fi
      done
    else
      for worker_pid in "${fifo_pids[@]}"; do
        rc=0
        wait "$worker_pid" || rc=$?
        if (( rc != 0 )); then
          stage_rc="$rc"
          break
        fi
      done
    fi
  fi

  if (( stage_rc != 0 )); then
    local pid
    for pid in $(jobs -p); do
      kill "$pid" 2>/dev/null || true
    done
    wait 2>/dev/null || true
    die "Dataset staging/indexing failed (exit code ${stage_rc})"
  fi
}

write_package_metadata() {
  local output_path="$1"
  local package_mode="$2"
  local sequence_layout="$3"
  local preassigned_chr="$4"
  local self_alignment_scope="$5"
  local cross_alignment_scope="$6"
  local reads_qc_enabled="false"

  {
    printf 'workflow\tschema_version\tpackage_mode\tsequence_layout\tpreassigned_chr\tself_alignment_scope\tcross_alignment_scope\tchr_assignment_min_coverage_percent\tgrt_precompute_enabled\trecipe_locked\tfinal_path_schema_version\treads_qc_enabled\n'
    printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' \
      "gpm_grt_precomputed_v2" \
      "${PACKAGE_SCHEMA:-4}" \
      "$package_mode" \
      "$sequence_layout" \
      "$preassigned_chr" \
      "$self_alignment_scope" \
      "$cross_alignment_scope" \
      "$CHR_ASSIGNMENT_MIN_COVERAGE_PERCENT" \
      "true" \
      "true" \
      "1" \
      "$reads_qc_enabled"
  } > "$output_path"
}

write_prepare_options_metadata() {
  local output_path="$1"
  local package_mode="$2"
  local sequence_layout="$3"
  local preassigned_chr="$4"
  local self_alignment_scope="$5"
  local cross_alignment_scope="$6"
  local tel_enabled="false"
  local cen_enabled="false"
  local reads_qc_enabled="false"

  if [[ -s "$(cgat_workspace_path "${WORK_ROOT}" "tel/rules.tsv")" ]]; then tel_enabled="true"; fi
  if [[ -s "$(cgat_workspace_path "${WORK_ROOT}" "cen/reference.tsv")" ]]; then cen_enabled="true"; fi

  {
    printf 'key\tvalue\n'
    printf 'package_mode\t%s\n' "$package_mode"
    printf 'sequence_layout\t%s\n' "$sequence_layout"
    printf 'preassigned_chr\t%s\n' "$preassigned_chr"
    printf 'chr_assignment_min_coverage_percent\t%s\n' "$CHR_ASSIGNMENT_MIN_COVERAGE_PERCENT"
    printf 'alignment_engine\t%s\n' "minimap2"
    printf 'minimap_preset\t%s\n' "$MINIMAP_PRESET"
    printf 'minimap_batch\t%s\n' "$MINIMAP_BATCH"
    if [[ ${GPM_REPLAY_REFERENCE_ONLY_FILTER:-0} != 1 ]]; then printf 'minimap_filter_scope\tproject\n'; fi
    printf 'minimap_filter\t%s\n' "$MINIMAP_FILTER"
    printf 'self_min_chain_score\t%s\n' "$SELF_MIN_CHAIN_SCORE"
    printf 'self_minimizers\t%s\n' "$SELF_MINIMIZERS"
    printf 'threads\t%s\n' "$THREADS"
    printf 'archive_format\t%s\n' "$ARCHIVE_FORMAT"
    printf 'skip_self\t%s\n' "$SKIP_SELF"
    printf 'self_alignment_scope\t%s\n' "$self_alignment_scope"
    printf 'chr_assignment_policy\t%s\n' "$CHR_ASSIGNMENT_POLICY"
    printf 'donor_policy\t%s\n' "$DONOR_POLICY"
    printf 'donor_scope_policy\t%s\n' "$DONOR_SCOPE_POLICY"
    printf 'cross_alignment_scope\t%s\n' "$cross_alignment_scope"
    printf 'tel_enabled\t%s\n' "$tel_enabled"
    printf 'cen_enabled\t%s\n' "$cen_enabled"
    printf 'cen_min_len\t%s\n' "$CEN_MIN_LEN"
    printf 'cen_min_identity\t%s\n' "$CEN_MIN_IDENTITY"
    printf 'grt_workflow\t%s\n' "gpm_grt_precomputed_v2"
    printf 'grt_primary_dataset\t%s\n' "${DATASET_NAMES[0]}"
    printf 'reads_purpose\tpost_lgz_refinement_v1\n'
    printf 'grt_reads_qc_enabled\t%s\n' "$reads_qc_enabled"
    printf 'grt_reads_qc_mode\t%s\n' "$LGZ_READS_QC_MODE"
    printf 'grt_meryl\t%s\n' "$LGZ_MERYL"
    printf 'grt_merqury\t%s\n' "$LGZ_MERQURY"
    printf 'grt_craq\t%s\n' "$LGZ_CRAQ"
    printf 'grt_refill_max_length\t%s\n' "$LGZ_REFILL_MAX_LENGTH"
    printf 'grt_execution_profile\t%s\n' "$LGZ_EXECUTION_PROFILE"
    printf 'grt_step1_mummer_scope\t%s\n' "$LGZ_STEP1_MUMMER_SCOPE"
    printf 'grt_step2_mummer_scope\t%s\n' "$LGZ_STEP2_MUMMER_SCOPE"
    printf 'grt_qc_memory_gb\t%s\n' "$LGZ_QC_MEMORY_GB"
    printf 'grt_kmer_size\t%s\n' "$LGZ_KMER_SIZE"
  } > "$output_path"
}

write_ref_command_script() {
  local run_dir="$1"
  local ref_fa="$2"
  local ds_fa="$3"

  write_alignment_command_script "${run_dir}/command.sh" "$run_dir" "$ref_fa" "$ds_fa" false result.paf true
  if [[ "$MINIMAP_PRESET" == "asm10" ]]; then
    local runtime_threads="\"\${GPM_TASK_THREADS:-${THREADS}}\""
    {
      printf '#!/usr/bin/env bash\nset -euo pipefail\n'
      printf 'cd %s\n' "$(shell_quote "$run_dir")"
      printf '(minimap2 --version > tool_version.txt 2>&1 || printf %s > tool_version.txt)\n' "$(shell_quote $'unknown\n')"
      printf 'exec python3 %s --server-dir %s --run-dir %s --target %s --query %s --threads %s --preset asm10 --result result.paf > stdout.log 2> stderr.log\n' \
        "$(shell_quote "$(cgat_workspace_path "${WORK_ROOT}" ".lib/tools/long_cigar_recovery/server_alignment.py")")" \
        "$(shell_quote "$WORK_ROOT")" "$(shell_quote "$run_dir")" \
        "$(shell_quote "$ref_fa")" "$(shell_quote "$ds_fa")" "$runtime_threads"
    } > "${run_dir}/command.sh"
    make_executable_if_supported "${run_dir}/command.sh"
  fi
  python3 "${SCRIPT_DIR}/tools/alignment_tasks.py" --root "$WORK_ROOT" \
    --command "${run_dir}/command.sh" --query "$ds_fa" --engine minimap2 \
    --threads "$THREADS"
}

write_assignment_script() {
  local output_path="$1"
  local work_root="$2"
  local template_path="${SCRIPT_DIR}/templates/assign_chr_groups.sh"
  local renderer="${SCRIPT_DIR}/tools/render_template.py"

  [[ -f "$template_path" ]] || die "Missing template: $template_path"
  [[ -f "$renderer" ]] || die "Missing template renderer: $renderer"
  python3 "$renderer" \
    --template "$template_path" \
    --output "$output_path" \
    --allow GPM_FAST_WORK_ROOT \
    --allow GPM_FAST_THREADS \
    --allow GPM_FAST_MINIMAP_PRESET \
    --allow GPM_FAST_SELF_MIN_CHAIN_SCORE \
    --allow GPM_FAST_SELF_MINIMIZERS \
    --shell-var GPM_FAST_WORK_ROOT "$work_root" \
    --shell-var GPM_FAST_THREADS "$THREADS" \
    --shell-var GPM_FAST_MINIMAP_PRESET "$MINIMAP_PRESET" \
    --shell-var GPM_FAST_SELF_MIN_CHAIN_SCORE "$SELF_MIN_CHAIN_SCORE" \
    --shell-var GPM_FAST_SELF_MINIMIZERS "$SELF_MINIMIZERS"
  python3 "${SCRIPT_DIR}/tools/workspace_layout.py" --server-dir "$work_root" \
    --render-shell "$output_path" --logical-script "assign_chr_groups.sh"
  make_executable_if_supported "$output_path"
}

write_lgz_prepare_script() {
  local output_path="$1"
  local work_root="$2"
  shift 2

  {
    printf '#!/usr/bin/env bash\n'
    printf 'set -euo pipefail\n'
    printf 'python3 %s --server-dir %s --threads %s --memory-gb %s --kmer-size %s --meryl %s --merqury %s' \
      "$(shell_quote "$(cgat_workspace_path "${work_root}" ".lib/tools/lgz_prepare_inputs.py")")" \
      "$(shell_quote "$work_root")" \
      "$(shell_quote "$THREADS")" \
      "$(shell_quote "$LGZ_QC_MEMORY_GB")" \
      "$(shell_quote "$LGZ_KMER_SIZE")" \
      "$(shell_quote "$LGZ_MERYL")" \
      "$(shell_quote "$LGZ_MERQURY")"
    if [[ "$LGZ_READS_QC_MODE" == "full" ]]; then
      printf ' --reads-qc full --craq %s' "$(shell_quote "$LGZ_CRAQ")"
    fi
    while [[ $# -gt 0 ]]; do
      printf ' --reads %s' "$(shell_quote "$1")"
      shift
    done
    printf '\n'
  } > "$output_path"
  make_executable_if_supported "$output_path"
}

repair_entry() {
  local root="$1" stage="$2"
  if [[ -n "$BACKBONE" ]]; then
    printf '%s --stage %s' "$(shell_quote "$(cgat_workspace_path "$root" .lib/tools/backbone_repair.py)")" "$stage"
  else
    shell_quote "$(cgat_workspace_path "$root" ".lib/tools/lgz_step${stage}.py")"
  fi
}

write_lgz_step1_script() {
  local output_path="$1"
  local work_root="$2"

  {
    printf '#!/usr/bin/env bash\n'
    printf 'set -euo pipefail\n'
    printf 'python3 %s --server-dir %s --threads %s --minimap2 %s --nucmer %s --delta-filter %s --show-coords %s --execution-profile %s --step1-mummer-scope %s\n' \
      "$(repair_entry "$work_root" 1)" \
      "$(shell_quote "$work_root")" \
      "$(shell_quote "$THREADS")" \
      "$(shell_quote "$LGZ_MINIMAP2")" \
      "$(shell_quote "$LGZ_NUCMER")" \
      "$(shell_quote "$LGZ_DELTA_FILTER")" \
      "$(shell_quote "$LGZ_SHOW_COORDS")" \
      "$(shell_quote "$LGZ_EXECUTION_PROFILE")" \
      "$(shell_quote "$LGZ_STEP1_MUMMER_SCOPE")"
  } > "$output_path"
  make_executable_if_supported "$output_path"
}

write_lgz_step2_script() {
  local output_path="$1"
  local work_root="$2"

  {
    printf '#!/usr/bin/env bash\n'
    printf 'set -euo pipefail\n'
    printf 'python3 %s --server-dir %s --threads %s --minimap2 %s --nucmer %s --delta-filter %s --show-coords %s --max-fill %s --execution-profile %s --step2-mummer-scope %s\n' \
      "$(repair_entry "$work_root" 2)" \
      "$(shell_quote "$work_root")" \
      "$(shell_quote "$THREADS")" \
      "$(shell_quote "$LGZ_MINIMAP2")" \
      "$(shell_quote "$LGZ_NUCMER")" \
      "$(shell_quote "$LGZ_DELTA_FILTER")" \
      "$(shell_quote "$LGZ_SHOW_COORDS")" \
      "$(shell_quote "$LGZ_REFILL_MAX_LENGTH")" \
      "$(shell_quote "$LGZ_EXECUTION_PROFILE")" \
      "$(shell_quote "$LGZ_STEP2_MUMMER_SCOPE")"
  } > "$output_path"
  make_executable_if_supported "$output_path"
}

write_lgz_step3_script() {
  local output_path="$1"
  local work_root="$2"

  {
    printf '#!/usr/bin/env bash\n'
    printf 'set -euo pipefail\n'
    printf 'python3 %s --server-dir %s --threads %s --minimap2 %s --nucmer %s --delta-filter %s --show-coords %s\n' \
      "$(repair_entry "$work_root" 3)" \
      "$(shell_quote "$work_root")" \
      "$(shell_quote "$THREADS")" \
      "$(shell_quote "$LGZ_MINIMAP2")" \
      "$(shell_quote "$LGZ_NUCMER")" \
      "$(shell_quote "$LGZ_DELTA_FILTER")" \
      "$(shell_quote "$LGZ_SHOW_COORDS")"
  } > "$output_path"
  make_executable_if_supported "$output_path"
}

write_lgz_evidence_package_script() {
  local output_path="$1"
  local work_root="$2"

  {
    printf '#!/usr/bin/env bash\n'
    printf 'set -euo pipefail\n'
    printf 'python3 %s --server-dir %s --threads %s --minimap2 %s\n' \
      "$(shell_quote "$(cgat_workspace_path "${work_root}" ".lib/tools/lgz_evidence_package.py")")" \
      "$(shell_quote "$work_root")" \
      "$(shell_quote "$THREADS")" \
      "$(shell_quote "$LGZ_MINIMAP2")"
  } > "$output_path"
  make_executable_if_supported "$output_path"
}

write_chr_placeholder_script() {
  local run_dir="$1"
  local chr_name="$2"

  cat > "${run_dir}/command.sh" <<EOF
#!/usr/bin/env bash
set -euo pipefail
cd $(shell_quote "$run_dir")
generated_command="./generated_command.sh"
[[ -f "\${generated_command}" ]] || {
  echo "missing chr-local generated command for ${chr_name}; run assign_chr_groups.sh first" >&2
  exit 1
}
bash "\${generated_command}"
EOF
  make_executable_if_supported "${run_dir}/command.sh"
  cat > "${run_dir}/q0_command.sh" <<EOF
#!/usr/bin/env bash
set -euo pipefail
cd $(shell_quote "$run_dir")
[[ -f ./q0_generated_command.sh ]] || {
  echo "missing q0 chr-local command for ${chr_name}; run assign_chr_groups.sh first" >&2
  exit 1
}
exec python3 $(shell_quote "$(cgat_workspace_path "${WORK_ROOT}" ".lib/tools/run_outer_checkpoints.py")") --server-dir $(shell_quote "$WORK_ROOT") --run-q0-chr $(shell_quote "$chr_name")
EOF
  make_executable_if_supported "${run_dir}/q0_command.sh"
}

write_self_command_script() {
  local run_dir="$1"
  local ds_fa="$2"

  write_alignment_command_script "${run_dir}/command.sh" "$run_dir" "$ds_fa" "$ds_fa" true
}

write_ds_pair_command_script() {
  local run_dir="$1"
  local left_ds_fa="$2"
  local right_ds_fa="$3"

  write_alignment_command_script "${run_dir}/command.sh" "$run_dir" "$left_ds_fa" "$right_ds_fa" false
}

print_ref_command() {
  local index="$1"
  local total="$2"
  local run_label="$3"
  local run_dir="$4"
  local ref_fa="$5"
  local ds_fa="$6"

  printf '[%s/%s] %s\n' "$index" "$total" "$run_label"
  printf 'cd %s\n' "$run_dir"
  sed '1,3d' "${run_dir}/command.sh"
  printf '\n'
}

print_self_command() {
  local index="$1"
  local total="$2"
  local run_label="$3"
  local run_dir="$4"
  local ds_fa="$5"

  printf '[%s/%s] %s\n' "$index" "$total" "$run_label"
  printf 'cd %s\n' "$run_dir"
  sed '1,3d' "${run_dir}/command.sh"
  printf '\n'
}

print_ds_pair_command() {
  local index="$1"
  local total="$2"
  local run_label="$3"
  local run_dir="$4"
  local left_ds_fa="$5"
  local right_ds_fa="$6"

  printf '[%s/%s] %s\n' "$index" "$total" "$run_label"
  printf 'cd %s\n' "$run_dir"
  sed '1,3d' "${run_dir}/command.sh"
  printf '\n'
}

append_run_all_unit() {
  local unit_id="$1"
  local command_relpath="$2"
  local detail_log_relpath="$3"
  command_relpath="$(cgat_workspace_relative "$WORK_ROOT" "$command_relpath")"
  detail_log_relpath="$(cgat_workspace_relative "$WORK_ROOT" "$detail_log_relpath")"

  printf '%s\t%s\t%s\n' \
    "$unit_id" \
    "$command_relpath" \
    "$detail_log_relpath" >> "$RUN_ALL_PLAN"
}

BACKBONE=""
PACKAGE_SCHEMA=4
EXPLICIT_MAX_FILL=false
REF_NAME=""
REF_SRC=""
declare -a DATASET_NAMES=()
declare -a DATASET_SRCS=()
declare -a TEL_RULE_ARGS=()
declare -a HIFI_SRCS=()
declare -a ONT_SRCS=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    -b|--backbone)
      [[ $# -ge 2 && "$2" != -* && -z "$BACKBONE" ]] || die "--backbone requires exactly one FASTA and may occur only once"
      BACKBONE="$(resolve_path "$2")"; shift 2 ;;
    --ref)
      [[ $# -ge 2 ]] || die "--ref requires <reference_fasta_path> or <reference_name> <reference_fasta_path>"
      [[ -z "$REF_NAME" ]] || die "--ref may only be provided once"
      if [[ $# -ge 3 && "$3" != -* ]]; then
        REF_NAME="$2"
        REF_SRC="$3"
        shift 3
      else
        REF_SRC="$2"
        REF_NAME="$(infer_fasta_name "$REF_SRC")"
        shift 2
      fi
      ;;
    --ds)
      [[ $# -ge 2 ]] || die "--ds requires <dataset_fasta_path> or <dataset_name> <dataset_fasta_path>"
      if [[ $# -ge 3 && "$3" != -* ]]; then
        DATASET_NAMES+=("$2")
        DATASET_SRCS+=("$3")
        shift 3
      else
        DATASET_SRCS+=("$2")
        DATASET_NAMES+=("$(infer_fasta_name "$2")")
        shift 2
      fi
      ;;
    -o|--out|--output)
      [[ $# -ge 2 ]] || die "$1 requires <gpm_server_output_dir>"
      [[ -n "$2" ]] || die "$1 requires a non-empty output path"
      WORK_ROOT="$(resolve_path "$2")"
      shift 2
      ;;
    --score|-s)
      [[ $# -ge 2 ]] || die "$1 requires <chr_assignment_min_coverage_percent>"
      validate_score "$2"
      CHR_ASSIGNMENT_MIN_COVERAGE_PERCENT="$2"
      shift 2
      ;;
    --archive-format)
      [[ $# -ge 2 ]] || die "--archive-format requires tar.gz or zip"
      case "$2" in tar.gz|zip) ARCHIVE_FORMAT="$2" ;; *) die "--archive-format requires tar.gz or zip" ;; esac
      shift 2
      ;;
    --chr-assignment-policy)
      [[ $# -ge 2 ]] || die "$1 requires v1 or v2"
      case "$2" in v1|v2) CHR_ASSIGNMENT_POLICY="$2" ;; *) die "Invalid $1 '$2'. Use v1 or v2." ;; esac
      shift 2
      ;;
    --donor-policy)
      [[ $# -ge 2 ]] || die "$1 requires v1 or v2"
      case "$2" in v1|donor_assignment_policy_v1) DONOR_POLICY="donor_assignment_policy_v1" ;;
        v2|donor_locus_policy_v2) DONOR_POLICY="donor_locus_policy_v2" ;; *) die "Invalid $1 '$2'. Use v1 or v2." ;; esac
      shift 2
      ;;
    --donor-scope)
      [[ $# -ge 2 ]] || die "$1 requires pool or global"
      case "$2" in pool|safe_donor_pool_v2) DONOR_SCOPE_POLICY="safe_donor_pool_v2" ;; global) DONOR_SCOPE_POLICY="global" ;;
        *) die "Invalid $1 '$2'. Use pool or global." ;; esac
      shift 2
      ;;
    --skip-self)
      SKIP_SELF=true
      shift
      ;;
    --minimap-preset)
      [[ $# -ge 2 ]] || die "--minimap-preset requires asm10 or asm5"
      validate_minimap_preset "$2"
      MINIMAP_PRESET="$2"
      shift 2
      ;;
    --minimap-batch|-K)
      [[ $# -ge 2 ]] || die "$1 requires a base count, e.g. 1G or 500M"
      MINIMAP_BATCH="$(PYTHONPATH="${SCRIPT_DIR}/tools" python3 -c 'import sys; from long_cigar_recovery.minimap_options import batch_size; print(batch_size(sys.argv[1]))' "$2")" || die "Invalid $1 value"
      shift 2
      ;;
    --minimap-filter|-f)
      [[ $# -ge 2 ]] || die "$1 requires a fraction, e.g. 0.01"
      MINIMAP_FILTER="$(PYTHONPATH="${SCRIPT_DIR}/tools" python3 -c 'import sys; from long_cigar_recovery.minimap_options import seed_fraction; print(seed_fraction(sys.argv[1]))' "$2")" || die "Invalid $1 value"
      shift 2
      ;;
    --self-m|-sm)
      [[ $# -ge 2 ]] || die "$1 requires <min_chain_score>"
      validate_self_alignment_integer "$1" "$2"
      SELF_MIN_CHAIN_SCORE="$2"
      shift 2
      ;;
    --self-n|-sn)
      [[ $# -ge 2 ]] || die "$1 requires <min_minimizers>"
      validate_self_alignment_integer "$1" "$2"
      SELF_MINIMIZERS="$2"
      shift 2
      ;;
    --lgz-execution-profile|--grt-execution-profile)
      [[ $# -ge 2 ]] || die "$1 requires optimized or baseline"
      case "$2" in optimized|baseline) LGZ_EXECUTION_PROFILE="$2" ;; *) die "Invalid $1 '$2'." ;; esac
      shift 2
      ;;
    --lgz-step1-mummer-scope|--grt-step1-mummer-scope)
      [[ $# -ge 2 ]] || die "$1 requires gap-screen or full"
      case "$2" in gap-screen|full) LGZ_STEP1_MUMMER_SCOPE="$2" ;; *) die "Invalid $1 '$2'." ;; esac
      shift 2
      ;;
    --lgz-step2-mummer-scope|--grt-step2-mummer-scope)
      [[ $# -ge 2 ]] || die "$1 requires gap-screen or full"
      case "$2" in gap-screen|full) LGZ_STEP2_MUMMER_SCOPE="$2" ;; *) die "Invalid $1 '$2'." ;; esac
      shift 2
      ;;
    --max-fill|-m)
      EXPLICIT_MAX_FILL=true
      [[ $# -ge 2 ]] || die "--max-fill requires <bp>"
      [[ "$2" =~ ^[1-9][0-9]*$ ]] || die "Invalid --max-fill '$2'. Use a positive integer."
      LGZ_REFILL_MAX_LENGTH="$2"
      shift 2
      ;;
    --threads|-t)
      [[ $# -ge 2 ]] || die "$1 requires <thread_budget>"
      validate_threads "$2"
      THREADS="$2"
      shift 2
      ;;
    --tel)
      [[ $# -ge 3 ]] || die "--tel requires <motif> <min_repeat>"
      validate_tel_motif "$2"
      validate_tel_repeat "$3"
      TEL_RULE_ARGS+=("${2^^}" "$3")
      shift 3
      ;;
    --cen)
      [[ $# -ge 2 ]] || die "--cen requires <centromere_repeat_fasta>"
      [[ -z "$CEN_SRC" ]] || die "--cen may only be provided once"
      CEN_SRC="$2"
      shift 2
      ;;
    --cen-min-len)
      [[ $# -ge 2 ]] || die "--cen-min-len requires <min_supported_region_bp>"
      validate_cen_min_len "$2"
      CEN_MIN_LEN="$2"
      shift 2
      ;;
    --cen-min-identity)
      [[ $# -ge 2 ]] || die "--cen-min-identity requires <min_identity_percent>"
      validate_cen_min_identity "$2"
      CEN_MIN_IDENTITY="$2"
      shift 2
      ;;
    --tel-tools|-tt|--telomere-tools)
      [[ $# -ge 2 && -n "$2" ]] || die "$1 requires a value"
      TEL_OPTIONS+=("$1" "$2"); shift 2 ;;
    --gap-tools|-gt|--gapfill-tools)
      [[ "$#" -ge 2 ]] || die "--gapfill-tools requires a value"
      GAPFILL_TOOLS="$2"
      shift 2
      ;;
    --hifi|--ont)
      reads_option="$1"
      shift
      [[ $# -gt 0 && "$1" != -* ]] || die "$reads_option requires at least one reads file"
      while [[ $# -gt 0 && "$1" != -* ]]; do
        if [[ "$reads_option" == "--hifi" ]]; then HIFI_SRCS+=("$1"); else ONT_SRCS+=("$1"); fi
        shift
      done
      ;;
    --reads|--reads-type|--reads-qc)
      die "$1 is legacy-only; new workspaces use --hifi and/or --ont for post-LGZ DEGAP; resume old workspaces with run.sh"
      ;;
    --lgz-qc-memory-gb|--grt-qc-memory-gb)
      [[ $# -ge 2 ]] || die "--lgz-qc-memory-gb requires <memory_gb>"
      validate_positive_integer "--lgz-qc-memory-gb" "$2"
      LGZ_QC_MEMORY_GB="$2"
      shift 2
      ;;
    --lgz-kmer-size|--grt-kmer-size)
      [[ $# -ge 2 ]] || die "--lgz-kmer-size requires <kmer_size>"
      validate_positive_integer "--lgz-kmer-size" "$2"
      LGZ_KMER_SIZE="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      die "Unknown argument: $1"
      ;;
  esac
done

if [[ -n "$BACKBONE" ]]; then
  PACKAGE_SCHEMA=6
  EXTERNAL_SRC="$REF_SRC"; EXTERNAL_NAME="$REF_NAME"
  INTAKE_ARGS=()
  if [[ -n "$EXTERNAL_SRC" ]]; then INTAKE_ARGS+=(--external "$EXTERNAL_SRC" --label "$EXTERNAL_NAME"); fi
  if (( ${#DATASET_NAMES[@]} == 0 && ${#HIFI_SRCS[@]} == 0 && ${#ONT_SRCS[@]} == 0 )); then die "--backbone without --ds requires --hifi and/or --ont"; fi
  for i in "${!DATASET_NAMES[@]}"; do
    [[ "${DATASET_NAMES[$i],,}" != cgat_backbone && ! "${DATASET_SRCS[$i]}" -ef "$BACKBONE" ]] || die "Backbone cannot also be an explicit donor"
    INTAKE_ARGS+=(--donor "${DATASET_NAMES[$i]}")
  done
  if (( ${#DATASET_NAMES[@]} == 0 )) && [[ "$EXPLICIT_MAX_FILL" == true ]]; then die "--max-fill requires donor LGZ"; fi
  for file in "${HIFI_SRCS[@]}" "${ONT_SRCS[@]}"; do ensure_readable_file "$file"; done
  python3 -B "$SCRIPT_DIR/tools/backbone_entry.py" "$BACKBONE"
  REF_NAME=Initial_user_backbone; REF_SRC="$BACKBONE"
  DATASET_NAMES=(cgat_backbone "${DATASET_NAMES[@]}"); DATASET_SRCS=("$BACKBONE" "${DATASET_SRCS[@]}")
fi
[[ -n "$REF_NAME" ]] || die "Missing --ref"
[[ "${#DATASET_NAMES[@]}" -gt 0 ]] || die "At least one --ds is required"

require_cmd samtools
require_cmd zip
require_cmd gzip
if [[ "$ARCHIVE_FORMAT" == "tar.gz" ]]; then require_cmd pigz; fi
require_cmd python3
if [[ ${#TEL_OPTIONS[@]} -gt 0 ]]; then
  # Shape-only validation: native dependencies are checked after the sealed motif census.
  python3 -B - "${SCRIPT_DIR}/tools" "${TEL_OPTIONS[-1]}" <<'PYTELSELECT'
import sys
sys.path.insert(0, sys.argv[1])
from telomere_config import selection
selection(sys.argv[2])
PYTELSELECT
fi
LGZ_MINIMAP2="$(resolve_required_command minimap2)"
if [[ -z "$BACKBONE" || ${#DATASET_NAMES[@]} -gt 1 ]]; then
LGZ_NUCMER="$(resolve_required_command nucmer)"
LGZ_DELTA_FILTER="$(resolve_required_command delta-filter)"
LGZ_SHOW_COORDS="$(resolve_required_command show-coords)"
validate_mummer4_capabilities \
  "$LGZ_NUCMER" "$LGZ_DELTA_FILTER" "$LGZ_SHOW_COORDS"
fi
require_cmd minimap2
REFINEMENT_CHECK_ARGS=(--check-environment --server-dir "$WORK_ROOT")
if [[ "${#HIFI_SRCS[@]}" -gt 0 ]]; then REFINEMENT_CHECK_ARGS+=(--hifi "${HIFI_SRCS[@]}"); fi
if [[ "${#ONT_SRCS[@]}" -gt 0 ]]; then REFINEMENT_CHECK_ARGS+=(--ont "${ONT_SRCS[@]}"); fi
if [[ -n "$GAPFILL_TOOLS" ]]; then REFINEMENT_CHECK_ARGS+=(--gapfill-tools "$GAPFILL_TOOLS"); fi
if [[ -n "$BACKBONE" ]]; then REFINEMENT_CHECK_ARGS+=(--defer-native-check); fi
python3 "${SCRIPT_DIR}/tools/post_lgz_refinement.py" "${REFINEMENT_CHECK_ARGS[@]}"


validate_name "$REF_NAME"
ensure_readable_file "$REF_SRC"
if [[ -n "$CEN_SRC" ]]; then
  ensure_readable_file "$CEN_SRC"
fi

declare -A SEEN_DATASET_NAMES=()
for i in "${!DATASET_NAMES[@]}"; do
  validate_name "${DATASET_NAMES[$i]}"
  ensure_readable_file "${DATASET_SRCS[$i]}"

  if [[ -n "${SEEN_DATASET_NAMES[${DATASET_NAMES[$i]}]:-}" ]]; then
    die "Duplicate dataset name: ${DATASET_NAMES[$i]}"
  fi
  SEEN_DATASET_NAMES["${DATASET_NAMES[$i]}"]=1
done


# Never reinterpret an existing prepared job as the other entry mode.
if [[ -f "$WORK_ROOT/.runtime/metadata/backbone_entry.json" || ( -n "$BACKBONE" && -f "$WORK_ROOT/.runtime/metadata/package.tsv" ) ]]; then
  [[ -n "$BACKBONE" && -n "${GPM_SERVER_PREPARE_RUN_ID:-}" && -f "$WORK_ROOT/.runtime/metadata/backbone_entry.json" ]] || die "Resume the prepared workspace with run.sh -o or use a new output directory"
fi
# A brand-new preparation uses real numbered paths from its first write.
[[ -e "$WORK_ROOT/.runtime/workspace.json" || -e "$WORK_ROOT/run_all.sh" ]] || TEL_FRESH=1
python3 - "$WORK_ROOT" "${SCRIPT_DIR}/tools" <<'PYLAYOUT'
import sys
from pathlib import Path
root = Path(sys.argv[1])
sys.path.insert(0, sys.argv[2])
from workspace_layout import WorkspaceLayout, initialize_workspace
if not root.exists() or not any(root.iterdir()):
    initialize_workspace(root, prepared_runtime=".lib", job_outputs=True, project_delivery=True)
elif WorkspaceLayout.detect(root).version != 2:
    sys.exit("ERROR: existing legacy output is not a new workspace; resume/migrate it instead of running prepare.sh over it")
PYLAYOUT

# A run.sh preparation inherits its parent's workspace lock. Standalone
# preparation must not overwrite a workspace while a workflow is running.
python3 - "$WORK_ROOT" "${GPM_SERVER_PREPARE_RUN_ID:-}" "$PPID" "${SCRIPT_DIR}/tools" <<'PYLOCK'
import json
import sys
from pathlib import Path
root, run_id, parent, tools = sys.argv[1:]
sys.path.insert(0, tools)
from workspace_layout import workspace_path
lock = workspace_path(Path(root), ".run_all/lock")
if lock.exists() or run_id:
    owner = json.loads((lock / "owner.json").read_text())
    if not run_id or owner.get("run_id") != run_id or str(owner.get("pid")) != parent:
        sys.exit("ERROR: workspace is locked; use run.sh to resume after the current run finishes")
PYLOCK

if [[ -f "$WORK_ROOT/.runtime/workspace.json" ]]; then
  mkdir -p "$WORK_ROOT/.runtime/commands"
fi

mkdir -p \
  "$(cgat_workspace_path "${WORK_ROOT}" "metadata")" \
  "$(cgat_workspace_path "${WORK_ROOT}" "data/reference")" \
  "$(cgat_workspace_path "${WORK_ROOT}" "data/datasets")" \
  "$(cgat_workspace_path "${WORK_ROOT}" "runs")"

python3 "${SCRIPT_DIR}/tools/server_report.py" prepare-start --server-dir "$WORK_ROOT" -- "${PREPARE_REPORT_ARGS[@]}"
finish_prepare_report() {
  local prepare_exit_code=$?
  trap - EXIT
  if ! python3 "${SCRIPT_DIR}/tools/server_report.py" prepare-finish \
    --server-dir "$WORK_ROOT" --exit-code "$prepare_exit_code"; then
    echo "ERROR: Could not finish the server preparation report" >&2
    [[ "$prepare_exit_code" -ne 0 ]] || prepare_exit_code=1
  fi
  exit "$prepare_exit_code"
}
trap finish_prepare_report EXIT

# Merge and freeze installation libraries plus this invocation. Neither a later
# Server update nor a resume reads live installation library contents.
LIBRARY_ARGS=(--server-root "$SCRIPT_DIR" snapshot --workspace "$WORK_ROOT"
  --cen-min-len "$CEN_MIN_LEN" --cen-min-identity "$CEN_MIN_IDENTITY")
for ((i=0; i<${#TEL_RULE_ARGS[@]}; i+=2)); do
  LIBRARY_ARGS+=(--tel "${TEL_RULE_ARGS[$i]}" "${TEL_RULE_ARGS[$((i+1))]}")
done
if [[ -n "$CEN_SRC" ]]; then LIBRARY_ARGS+=(--cen "$CEN_SRC"); fi
python3 "${SCRIPT_DIR}/tools/annotation_library.py" "${LIBRARY_ARGS[@]}"

if [[ -n "$BACKBONE" ]]; then
  python3 -B "$SCRIPT_DIR/tools/backbone_entry.py" "$BACKBONE" --root "$WORK_ROOT" "${INTAKE_ARGS[@]}"
  REF_SRC="$WORK_ROOT/.runtime/backbone/targets.fa"; DATASET_SRCS[0]="$REF_SRC"
fi
REF_DST="$(cgat_workspace_path "${WORK_ROOT}" "data/reference/${REF_NAME}.fa")"
materialize_fasta_input "$REF_SRC" "$REF_DST"
ref_segments_dst="$(cgat_workspace_path "${WORK_ROOT}" "metadata/reference_segments.tsv")"
if (( THREADS >= 2 )); then
  ( trap - EXIT; set -euo pipefail; ensure_fai "$REF_DST" ) &
  ref_fai_pid=$!
  ( trap - EXIT; set -euo pipefail; write_reference_segments_metadata "$REF_DST" "$ref_segments_dst" ) &
  ref_seg_pid=$!
  ref_fai_rc=0
  ref_seg_rc=0
  wait "$ref_fai_pid" || ref_fai_rc=$?
  wait "$ref_seg_pid" || ref_seg_rc=$?
  (( ref_fai_rc == 0 )) || die "Failed to index reference FASTA: $REF_DST"
  (( ref_seg_rc == 0 )) || die "Failed to scan reference segments: $REF_DST"
else
  ensure_fai "$REF_DST"
  write_reference_segments_metadata "$REF_DST" "$ref_segments_dst"
fi

{
  printf 'reference_name\tspecies_name\tassembly_label\tfasta_relpath\tfai_relpath\n'
  printf '%s\t%s\t%s\t%s\t%s\n' \
    "$REF_NAME" \
    "unknown" \
    "$REF_NAME" \
    "data/reference/${REF_NAME}.fa" \
    "data/reference/${REF_NAME}.fa.fai"
} > "$(cgat_workspace_path "${WORK_ROOT}" "metadata/reference.tsv")"
REFINEMENT_CONFIG_ARGS=(--configure-prepare --server-dir "$WORK_ROOT")
if [[ "${#HIFI_SRCS[@]}" -gt 0 ]]; then REFINEMENT_CONFIG_ARGS+=(--hifi "${HIFI_SRCS[@]}"); fi
if [[ "${#ONT_SRCS[@]}" -gt 0 ]]; then REFINEMENT_CONFIG_ARGS+=(--ont "${ONT_SRCS[@]}"); fi
if [[ -n "$GAPFILL_TOOLS" ]]; then REFINEMENT_CONFIG_ARGS+=(--gapfill-tools "$GAPFILL_TOOLS"); fi
if [[ -z "$BACKBONE" || -z "${GPM_SERVER_PREPARE_RUN_ID:-}" ]]; then
  python3 "${SCRIPT_DIR}/tools/post_lgz_refinement.py" "${REFINEMENT_CONFIG_ARGS[@]}"
fi
if [[ -z "${GPM_SERVER_PREPARE_RUN_ID:-}" ]]; then
  python3 "${SCRIPT_DIR}/tools/post_lgz_telomere_refinement.py" --configure-prepare --server-dir "$WORK_ROOT" --fresh "$TEL_FRESH" "${REFINEMENT_CONFIG_ARGS[@]:3}" "${TEL_OPTIONS[@]}"
fi



package_mode="fast"
sequence_layout="partitioned"
preassigned_chr="true"
self_alignment_scope="chr_partition"
cross_alignment_scope="chr_partition"
if [[ "$SKIP_SELF" == "true" ]]; then
  self_alignment_scope="none"
fi
write_package_metadata \
  "$(cgat_workspace_path "${WORK_ROOT}" "metadata/package.tsv")" \
  "$package_mode" \
  "$sequence_layout" \
  "$preassigned_chr" \
  "$self_alignment_scope" \
  "$cross_alignment_scope"
write_prepare_options_metadata \
  "$(cgat_workspace_path "${WORK_ROOT}" "metadata/prepare_options.tsv")" \
  "$package_mode" \
  "$sequence_layout" \
  "$preassigned_chr" \
  "$self_alignment_scope" \
  "$cross_alignment_scope"

stage_datasets_parallel

{
  printf 'dataset_name\tassembler\tassembler_version\tfasta_relpath\tfai_relpath\tself_alignment_available\n'
  for i in "${!DATASET_NAMES[@]}"; do
    ds_name="${DATASET_NAMES[$i]}"
    self_alignment_available="true"
    if [[ "$SKIP_SELF" == "true" ]]; then
      self_alignment_available="false"
    fi

    printf '%s\t%s\t%s\t%s\t%s\t%s\n' \
      "$ds_name" \
      "$ds_name" \
      "" \
      "data/datasets/${ds_name}.fa" \
      "data/datasets/${ds_name}.fa.fai" \
      "$self_alignment_available"
  done
} > "$(cgat_workspace_path "${WORK_ROOT}" "metadata/datasets.tsv")"

if [[ -n "$BACKBONE" ]]; then python3 -B "$SCRIPT_DIR/tools/backbone_entry.py" "$BACKBONE" --root "$WORK_ROOT" --seal-datasets; fi
RUN_ALL="$(cgat_workspace_path "${WORK_ROOT}" "run_all.sh")"
RUN_ALL_STATE_DIR="$(cgat_workspace_path "${WORK_ROOT}" ".run_all")"
RUN_ALL_PLAN="${RUN_ALL_STATE_DIR}/plan.tsv"
if [[ -z "${GPM_SERVER_PREPARE_RUN_ID:-}" ]]; then
  rm -rf "$RUN_ALL_STATE_DIR" "$(cgat_workspace_path "${WORK_ROOT}" "logs")"
fi
mkdir -p "$RUN_ALL_STATE_DIR"
cp -f "${SCRIPT_DIR}/lib/run_all_launcher.sh" "$RUN_ALL"
printf 'unit_id\tcommand_relpath\tdetail_log_relpath\n' > "$RUN_ALL_PLAN"

DATASET_COUNT=${#DATASET_NAMES[@]}
mapfile -t REFERENCE_CHR_NAMES < <(collect_reference_chr_names "$REF_DST")
[[ "${#REFERENCE_CHR_NAMES[@]}" -gt 0 ]] \
  || die "Reference FASTA contains no sequence records: $REF_DST"

TOTAL_COMMANDS=$(( DATASET_COUNT + 9 + 2 * ${#REFERENCE_CHR_NAMES[@]} ))
COMMAND_INDEX=1

for ((i = 0; i < DATASET_COUNT; i++)); do
  ds_name="${DATASET_NAMES[$i]}"
  ds_fa="$(cgat_workspace_path "${WORK_ROOT}" "data/datasets/${ds_name}.fa")"
  run_ref_dir="$(cgat_workspace_path "${WORK_ROOT}" "runs/${ds_name}_vs_ref")"
  mkdir -p "$run_ref_dir"
  write_ref_command_script "$run_ref_dir" "$REF_DST" "$ds_fa"
  append_run_all_unit \
    "ref:${ds_name}" \
    "runs/${ds_name}_vs_ref/command.sh" \
    "runs/${ds_name}_vs_ref/stderr.log"
  print_ref_command "$COMMAND_INDEX" "$TOTAL_COMMANDS" "${ds_name}_vs_ref" "$run_ref_dir" "$REF_DST" "$ds_fa"
  COMMAND_INDEX=$((COMMAND_INDEX + 1))
done

write_assignment_script "$(cgat_workspace_path "${WORK_ROOT}" "assign_chr_groups.sh")" "$WORK_ROOT" "${DATASET_NAMES[@]}"
append_run_all_unit "assign" "assign_chr_groups.sh" "logs/run_all.log"
printf '[%s/%s] %s\n' "$COMMAND_INDEX" "$TOTAL_COMMANDS" "assign_chr_groups"
printf 'cd %s\n' "$WORK_ROOT"
printf 'bash %s\n\n' "$(cgat_workspace_path "${WORK_ROOT}" "assign_chr_groups.sh")"
COMMAND_INDEX=$((COMMAND_INDEX + 1))

for chr_name in "${REFERENCE_CHR_NAMES[@]}"; do
  run_chr_dir="$(cgat_workspace_path "${WORK_ROOT}" "runs/chr_${chr_name}")"
  mkdir -p "$run_chr_dir"
  write_chr_placeholder_script "$run_chr_dir" "$chr_name"
  append_run_all_unit "q0_chr:${chr_name}" "runs/chr_${chr_name}/q0_command.sh" "logs/run_all.log"
  printf '[%s/%s] %s\n' "$COMMAND_INDEX" "$TOTAL_COMMANDS" "q0_alignments_${chr_name}"
  printf 'cd %s\n' "$run_chr_dir"
  printf 'bash %s\n\n' "${run_chr_dir}/q0_command.sh"
  COMMAND_INDEX=$((COMMAND_INDEX + 1))
done

append_backbone_unit() {
  local unit="$1" operation="$2" script
  script="${WORK_ROOT}/.runtime/commands/${unit}.sh"
  printf '#!/usr/bin/env bash\nset -eu\nexec python3 -B %q %q %q\n' \
    "$(cgat_workspace_path "$WORK_ROOT" .lib/tools/backbone_plan.py)" "$WORK_ROOT" "$operation" > "$script"
  make_executable_if_supported "$script"
  append_run_all_unit "$unit" ".runtime/commands/${unit}.sh" "logs/run_all.log"
}
if [[ -n "$BACKBONE" ]]; then
  append_backbone_unit backbone_q0 freeze
  if [[ ${#DATASET_NAMES[@]} -eq 1 ]]; then append_backbone_unit backbone_baseline baseline; fi
else
write_lgz_prepare_script "$(cgat_workspace_path "${WORK_ROOT}" "prepare_lgz_inputs.sh")" "$WORK_ROOT"
append_run_all_unit "lgz_prepare" "prepare_lgz_inputs.sh" "logs/run_all.log"
printf '[%s/%s] %s\n' "$COMMAND_INDEX" "$TOTAL_COMMANDS" "prepare_lgz_inputs"
printf 'cd %s\n' "$WORK_ROOT"
printf 'bash %s\n\n' "$(cgat_workspace_path "${WORK_ROOT}" "prepare_lgz_inputs.sh")"
COMMAND_INDEX=$((COMMAND_INDEX + 1))

fi

if [[ -z "$BACKBONE" || ${#DATASET_NAMES[@]} -gt 1 ]]; then
write_lgz_step1_script "$(cgat_workspace_path "${WORK_ROOT}" "run_lgz_step1.sh")" "$WORK_ROOT"
append_run_all_unit "grt_step1" "run_lgz_step1.sh" "logs/run_all.log"
printf '[%s/%s] %s\n' "$COMMAND_INDEX" "$TOTAL_COMMANDS" "run_lgz_step1"
printf 'cd %s\n' "$WORK_ROOT"
printf 'bash %s\n\n' "$(cgat_workspace_path "${WORK_ROOT}" "run_lgz_step1.sh")"
COMMAND_INDEX=$((COMMAND_INDEX + 1))

write_lgz_step2_script "$(cgat_workspace_path "${WORK_ROOT}" "run_lgz_step2.sh")" "$WORK_ROOT"
append_run_all_unit "grt_step2" "run_lgz_step2.sh" "logs/run_all.log"
printf '[%s/%s] %s\n' "$COMMAND_INDEX" "$TOTAL_COMMANDS" "run_lgz_step2"
printf 'cd %s\n' "$WORK_ROOT"
printf 'bash %s\n\n' "$(cgat_workspace_path "${WORK_ROOT}" "run_lgz_step2.sh")"
COMMAND_INDEX=$((COMMAND_INDEX + 1))

write_lgz_step3_script "$(cgat_workspace_path "${WORK_ROOT}" "run_lgz_step3.sh")" "$WORK_ROOT"
append_run_all_unit \
  "grt_step3" \
  "run_lgz_step3.sh" \
  "logs/run_all.log"
printf '[%s/%s] %s\n' "$COMMAND_INDEX" "$TOTAL_COMMANDS" "run_lgz_step3"
printf 'cd %s\n' "$WORK_ROOT"
printf 'bash %s\n\n' "$(cgat_workspace_path "${WORK_ROOT}" "run_lgz_step3.sh")"
COMMAND_INDEX=$((COMMAND_INDEX + 1))



fi

for chr_name in "${REFERENCE_CHR_NAMES[@]}"; do
  run_chr_dir="$(cgat_workspace_path "${WORK_ROOT}" "runs/chr_${chr_name}")"
  append_run_all_unit \
    "chr:${chr_name}" \
    "runs/chr_${chr_name}/command.sh" \
    "logs/run_all.log"
  printf '[%s/%s] %s\n' "$COMMAND_INDEX" "$TOTAL_COMMANDS" "chr_${chr_name}"
  printf 'cd %s\n' "$run_chr_dir"
  printf 'bash %s\n\n' "${run_chr_dir}/command.sh"
  COMMAND_INDEX=$((COMMAND_INDEX + 1))
done

if [[ -n "$BACKBONE" ]]; then append_backbone_unit backbone_comparison compare; fi
write_lgz_evidence_package_script "$(cgat_workspace_path "${WORK_ROOT}" "finalize_lgz_evidence.sh")" "$WORK_ROOT"
append_run_all_unit "finalize_evidence" "finalize_lgz_evidence.sh" "logs/run_all.log"
printf '[%s/%s] %s\n' "$COMMAND_INDEX" "$TOTAL_COMMANDS" "finalize_lgz_evidence"
printf 'cd %s\n' "$WORK_ROOT"
printf 'bash %s\n\n' "$(cgat_workspace_path "${WORK_ROOT}" "finalize_lgz_evidence.sh")"
COMMAND_INDEX=$((COMMAND_INDEX + 1))

# This stage always exists, including LGZ-only: it publishes the explicit
# baseline and allows saved/new downstream reads to be appended on resume.
python3 - "$WORK_ROOT" "${SCRIPT_DIR}/tools" <<'PYREFINEMENT'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[2])
from refinement_config import ensure_plan
ensure_plan(Path(sys.argv[1]))
from telomere_config import ensure_plan as ensure_tel
ensure_tel(Path(sys.argv[1]))
PYREFINEMENT
printf '[%s/%s] post_lgz_refinement (saved/new reads; default DEGAP)\nbash %s\n\n' "$COMMAND_INDEX" "$TOTAL_COMMANDS" "$WORK_ROOT/.runtime/commands/run_refinement.sh"
COMMAND_INDEX=$((COMMAND_INDEX + 1))

append_run_all_unit "package_full" "package_full_zip.sh" "logs/run_all.log"
printf '[%s/%s] %s\n' "$COMMAND_INDEX" "$TOTAL_COMMANDS" "package_full_zip"
printf 'cd %s\n' "$WORK_ROOT"
printf 'bash %s\n\n' "$(cgat_workspace_path "${WORK_ROOT}" "package_full_zip.sh")"
COMMAND_INDEX=$((COMMAND_INDEX + 1))

append_run_all_unit "package_light" "package_light_zip.sh" "logs/run_all.log"
printf '[%s/%s] %s\n' "$COMMAND_INDEX" "$TOTAL_COMMANDS" "package_light_zip"
printf 'cd %s\n' "$WORK_ROOT"
printf 'bash %s\n\n' "$(cgat_workspace_path "${WORK_ROOT}" "package_light_zip.sh")"
COMMAND_INDEX=$((COMMAND_INDEX + 1))

make_executable_if_supported "$RUN_ALL"
write_package_scripts "$WORK_ROOT"
write_prepare_lib "$WORK_ROOT"

write_export_final_path_fasta_script "$WORK_ROOT"
write_add_dataset_script "$WORK_ROOT"
write_add_ctg_script "$WORK_ROOT"

echo "Prepared GPM2.0 server workspace at: ${WORK_ROOT}"
echo "Generated:"
echo "  - $(cgat_workspace_path "$WORK_ROOT" "metadata/package.tsv")"
echo "  - $(cgat_workspace_path "$WORK_ROOT" "metadata/prepare_options.tsv")"
echo "  - $(cgat_workspace_path "$WORK_ROOT" "metadata/reference.tsv")"
echo "  - $(cgat_workspace_path "$WORK_ROOT" "metadata/reference_segments.tsv")"
echo "  - $(cgat_workspace_path "$WORK_ROOT" "metadata/datasets.tsv")"
echo "  - $(cgat_workspace_path "$WORK_ROOT" "run_all.sh")"
echo "  - $(cgat_workspace_path "$WORK_ROOT" ".run_all/plan.tsv")"
echo "  - $(cgat_workspace_path "$WORK_ROOT" "tel/rules.tsv")"
echo "  - $(cgat_workspace_path "$WORK_ROOT" "cen/reference.tsv")"
echo "  - $(cgat_workspace_path "$WORK_ROOT" "metadata/annotation_library_snapshot.json")"
echo "  - $(cgat_workspace_path "$WORK_ROOT" "add_dataset.sh")"
echo "  - $(cgat_workspace_path "$WORK_ROOT" "add_ctg.sh")"
if [[ -n "$BACKBONE" ]]; then
  echo "  - ${WORK_ROOT}/.runtime/commands/backbone_q0.sh (declared chromosomes)"
  if [[ ${#DATASET_NAMES[@]} -eq 1 ]]; then echo "  - Direct refinement: backbone_baseline; no donor LGZ"; fi
else
echo "  - $(cgat_workspace_path "$WORK_ROOT" "prepare_lgz_inputs.sh")"
echo "  - $(cgat_workspace_path "$WORK_ROOT" "run_lgz_step1.sh")"
echo "  - $(cgat_workspace_path "$WORK_ROOT" "run_lgz_step2.sh")"
echo "  - $(cgat_workspace_path "$WORK_ROOT" "run_lgz_step3.sh")"
fi
echo "  - $(cgat_workspace_path "$WORK_ROOT" "finalize_lgz_evidence.sh")"
echo "  - $(cgat_workspace_path "$WORK_ROOT" "export_final_path_fasta.sh")"
echo "  - $(cgat_workspace_path "$WORK_ROOT" ".lib/lib")"
echo "  - $(cgat_workspace_path "$WORK_ROOT" ".lib/tools")"
echo "  - $(cgat_workspace_path "$WORK_ROOT" "package_full_zip.sh")"
echo "  - $(cgat_workspace_path "$WORK_ROOT" "package_light_zip.sh")"
echo
# Compatibility entry points; the plan itself uses only canonical LGZ scripts.
for pair in \
  prepare_grt_inputs:prepare_lgz_inputs \
  run_grt_step1:run_lgz_step1 \
  run_grt_step2:run_lgz_step2 \
  run_grt_step3:run_lgz_step3 \
  finalize_grt_evidence:finalize_lgz_evidence; do
  legacy="${pair%%:*}"
  canonical="${pair#*:}"
  if [[ -n "$BACKBONE" && ! -f "$(cgat_workspace_path "$WORK_ROOT" "${canonical}.sh")" ]]; then continue; fi
  {
    printf '#!/usr/bin/env bash\nset -euo pipefail\n'
    printf 'exec bash "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/%s.sh" "$@"\n' "$canonical"
  } > "$(cgat_workspace_path "${WORK_ROOT}" "${legacy}.sh")"
  make_executable_if_supported "$(cgat_workspace_path "${WORK_ROOT}" "${legacy}.sh")"
done

echo "Next:"
echo "  1. Run: bash $(cgat_workspace_path "$WORK_ROOT" "run_all.sh")"
echo "     - This automatically creates both the full and light delivery archives"
echo "  2. Or execute the staged commands printed above one by one, including the final two package commands"
echo "  3. Execution order is strict: finish all *_vs_ref jobs first, then assignment, LGZ q0/D0/Dtel, LGZ Step1, LGZ Step2, LGZ telomere/q3 finalization, chr-local jobs, evidence finalization, full packaging, and light packaging"
if [[ "$SKIP_SELF" == "true" ]]; then
  echo "     - chr-local same-dataset self alignments remain skipped"
fi
echo "  4. Output archives:"
echo "     - Full package (FASTA + report): $(python3 "${SCRIPT_DIR}/tools/delivery_archive.py" path --server-dir "$WORK_ROOT" --kind full)"
echo "     - Light package (report included, FASTA omitted): $(python3 "${SCRIPT_DIR}/tools/delivery_archive.py" path --server-dir "$WORK_ROOT" --kind light)"
echo "  5. To add a dataset later, run:"
echo "     - bash $(cgat_workspace_path "$WORK_ROOT" "add_dataset.sh") --ds /path/to/dataset.fa"
echo "     - Or set an explicit name: bash $(cgat_workspace_path "$WORK_ROOT" "add_dataset.sh") --ds <dataset_name> /path/to/dataset.fa"
echo "  6. To add a derived ctg later, run:"
echo "     - bash $(cgat_workspace_path "$WORK_ROOT" "add_ctg.sh") --ctg <ctg_name> --chr <chr_name> --track <dataset_name> -i /path/to/final.fa"
echo "  7. To export final path FASTA on the server, run:"
echo "     - bash $(cgat_workspace_path "$WORK_ROOT" "export_final_path_fasta.sh") --tsv /path/to/final_path.tsv -o /path/to/final_path.fa"
echo
echo "Delivery reminder:"
echo "  - gpm_next importer does not require metadata/alignments.tsv"
echo "  - Both archives contain top-level $(basename "$WORK_ROOT")/{metadata,data,runs,report}"
