#!/usr/bin/env bash

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SCRIPT="${REPO_ROOT}/server/prepare.sh"
PREPARE_BASH="$(command -v "${GPM_TEST_BASH:-bash}")" || {
  echo "prepare test Bash not found: ${GPM_TEST_BASH:-bash}" >&2
  exit 1
}

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

FAKE_BIN="${TMP_DIR}/bin"
mkdir -p "$FAKE_BIN"
REAL_PYTHON="$(command -v python3)"
cat > "${FAKE_BIN}/python3" <<EOF
#!/usr/bin/env bash
if [[ "\${1:-}" == */post_lgz_refinement.py && "\${2:-}" == --check-environment ]]; then
  # Exercise the real reads/tool validation, replacing only the locked runtime
  # probe because this preparation fixture supplies fake external commands.
  exec "$REAL_PYTHON" -c '
import sys
from pathlib import Path
sys.argv = sys.argv[1:]
sys.path.insert(0, str(Path(sys.argv[0]).parent))
import refinement_config
refinement_config.validate_runtime = lambda **kwargs: None
from post_lgz_refinement import main
sys.exit(main())
' "\$@"
fi
exec "$REAL_PYTHON" "\$@"
EOF
chmod +x "${FAKE_BIN}/python3"


cat > "${FAKE_BIN}/samtools" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
[[ "${1:-}" == "faidx" ]] || exit 1
fasta="$2"
seq_name="$(awk '/^>/ { sub(/^>/, "", $1); print $1; exit }' "$fasta")"
seq_len="$(awk 'BEGIN { n=0 } !/^>/ { gsub(/[[:space:]]/, ""); n += length($0) } END { print n }' "$fasta")"
printf '%s\t%s\t0\t%s\t%s\n' "$seq_name" "$seq_len" "$seq_len" "$((seq_len + 1))" > "${fasta}.fai"
EOF

cat > "${FAKE_BIN}/minimap2" <<'EOF'
#!/usr/bin/env bash
exit 0
EOF

for grt_tool in nucmer delta-filter show-coords merqury.sh craq; do
  cat > "${FAKE_BIN}/${grt_tool}" <<EOF
#!/usr/bin/env bash
case "${grt_tool}:\${1:-}" in
  nucmer:--help)
    printf '%s\n' '     --batch=BASES' ' -t, --threads=NUM'
    ;;
  delta-filter:-h|show-coords:-h)
    printf '%s\n' '-r    reference-order option' '-l    sequence-length option'
    ;;
esac
exit 0
EOF
done

cat > "${FAKE_BIN}/meryl" <<'EOF'
#!/usr/bin/env bash
exit 0
EOF

cat > "${FAKE_BIN}/zip" <<'EOF'
#!/usr/bin/env bash
exit 0
EOF

chmod +x "${FAKE_BIN}/samtools" "${FAKE_BIN}/minimap2" "${FAKE_BIN}/meryl" "${FAKE_BIN}/zip" \
  "${FAKE_BIN}/nucmer" "${FAKE_BIN}/delta-filter" "${FAKE_BIN}/show-coords" "${FAKE_BIN}/merqury.sh" "${FAKE_BIN}/craq"

write_multi_fasta() {
  local path="$1"
  shift
  : > "$path"
  while [[ $# -ge 2 ]]; do
    printf '>%s\n%s\n' "$1" "$2" >> "$path"
    shift 2
  done
}

assert_prepare_option() {
  local path="$1"
  local expected_key="$2"
  local expected_value="$3"
  awk -F '\t' -v expected_key="$expected_key" -v expected_value="$expected_value" '
    NR == 1 {
      if ($1 != "key" || $2 != "value" || NF != 2) {
        print "prepare_options.tsv must use key/value header" > "/dev/stderr"
        exit 1
      }
      next
    }
    $1 == expected_key {
      found = 1
      if ($2 != expected_value) {
        printf "expected %s=%s, got %s\n", expected_key, expected_value, $2 > "/dev/stderr"
        exit 1
      }
    }
    END {
      if (!found) {
        printf "missing prepare option: %s\n", expected_key > "/dev/stderr"
        exit 1
      }
    }
  ' "$path"
}

make_restricted_path() {
  local output_dir="$1"
  local missing_command="$2"
  mkdir -p "$output_dir"
  ln -s "${FAKE_BIN}/python3" "${output_dir}/python3"
  local command_name
  for command_name in awk basename bash cat chmod cp dirname find gzip mkdir rm sed; do
    ln -s "$(command -v "$command_name")" "${output_dir}/${command_name}"
  done
  for command_name in \
    samtools zip minimap2 nucmer delta-filter show-coords meryl merqury.sh craq
  do
    if [[ "$command_name" != "$missing_command" ]]; then
      ln -s "${FAKE_BIN}/${command_name}" "${output_dir}/${command_name}"
    fi
  done
}

ref="${TMP_DIR}/ref.fa"
ds="${TMP_DIR}/ds.fa"
cen="${TMP_DIR}/cen.fa"
output_root="${TMP_DIR}/gpm_server"
write_multi_fasta "$ref" "Chr01" "AAAAAAAAAAAAAAAAAAAA"
write_multi_fasta "$ds" "tig_add" "AAAAAAAAAAAAAAAAAAAA"
write_multi_fasta "$cen" "Chr01_centromere" "AAAAAAAAAA"

python3 "${REPO_ROOT}/server/tools/workspace_layout.py" --server-dir "$output_root" --initialize >/dev/null
mkdir -p "${output_root}/01_inputs/01_reference" "${output_root}/01_inputs/02_assemblies"
printf 'stale_ref\t1\t0\t1\t2\n' > "${output_root}/01_inputs/01_reference/ref_add_options.fa.fai"
printf 'stale_ds\t1\t0\t1\t2\n' > "${output_root}/01_inputs/02_assemblies/ds_add.fa.fai"

(
  cd "$TMP_DIR"
  PATH="${FAKE_BIN}:$PATH" "$PREPARE_BASH" "$SCRIPT" --archive-format zip \
    --ref ref_add_options "$ref" \
    --ds ds_add "$ds" \
    --skip-self \
    --score 71 \
    --minimap-preset asm5 \
    --tel TTAGGG 2 \
    --cen "$cen" \
    -o "$output_root" >/dev/null
)

metadata_path="${output_root}/.runtime/metadata/prepare_options.tsv"
[[ -f "$metadata_path" ]] || {
  echo "expected file: $metadata_path" >&2
  exit 1
}

assert_prepare_option "$metadata_path" chr_assignment_min_coverage_percent 71
assert_prepare_option "$metadata_path" alignment_engine minimap2
if grep -Eq '^(blastn_|winnowmap_)' "$metadata_path"; then
  echo "removed aligner options must not appear in prepare metadata" >&2
  exit 1
fi
assert_prepare_option "$metadata_path" minimap_preset asm5
if grep -q '^reference_schedule[[:space:]]' "$metadata_path"; then
  echo "internal scheduler must not be recorded as a prepare option" >&2
  exit 1
fi
assert_prepare_option "$metadata_path" threads 10
assert_prepare_option "$metadata_path" skip_self true
assert_prepare_option "$metadata_path" self_alignment_scope none
assert_prepare_option "$metadata_path" tel_enabled true
assert_prepare_option "$metadata_path" cen_enabled true
assert_prepare_option "$metadata_path" cen_min_len 10000
assert_prepare_option "$metadata_path" cen_min_identity 80
assert_prepare_option "$metadata_path" grt_reads_qc_enabled false
assert_prepare_option "$metadata_path" grt_reads_qc_mode standard
! grep -F -- " --reads " "${output_root}/.runtime/commands/prepare_lgz_inputs.sh" >/dev/null || {
  echo "no-reads prepare generated an unexpected --reads argument" >&2
  exit 1
}

auto_ref_raw="${TMP_DIR}/reference-source.fa"
auto_ref="${TMP_DIR}/Reference Sample.FASTA.GZ"
auto_primary="${TMP_DIR}/primary assembly.fa"
auto_explicit="${TMP_DIR}/explicit source.fna"
auto_support="${TMP_DIR}/support-v1.FNA"
auto_output_root="${TMP_DIR}/auto_names_gpm_server"
write_multi_fasta "$auto_ref_raw" "Chr01" "AAAAAAAAAAAAAAAAAAAA"
gzip -c "$auto_ref_raw" > "$auto_ref"
write_multi_fasta "$auto_primary" "primary_ctg" "AAAAAAAAAAAAAAAAAAAA"
write_multi_fasta "$auto_explicit" "explicit_ctg" "AAAAAAAAAAAAAAAAAAAA"
write_multi_fasta "$auto_support" "support_ctg" "AAAAAAAAAAAAAAAAAAAA"

PATH="${FAKE_BIN}:$PATH" "$PREPARE_BASH" "$SCRIPT" --archive-format zip \
  --ref "$auto_ref" \
  --ds "$auto_primary" \
  --ds manual.support "$auto_explicit" \
  --ds "$auto_support" \
  --skip-self \
  -o "$auto_output_root" >/dev/null

grep -q $'^Reference_Sample\t' "${auto_output_root}/.runtime/metadata/reference.tsv" || {
  echo "reference name was not inferred from the FASTA filename" >&2
  exit 1
}
awk -F '\t' '
  NR == 2 && $1 != "primary_assembly" { bad = 1 }
  NR == 3 && $1 != "manual.support" { bad = 1 }
  NR == 4 && $1 != "support-v1" { bad = 1 }
  END { exit (!bad && NR == 4) ? 0 : 1 }
' "${auto_output_root}/.runtime/metadata/datasets.tsv" || {
  echo "inferred and explicit dataset names did not preserve input order" >&2
  cat "${auto_output_root}/.runtime/metadata/datasets.tsv" >&2
  exit 1
}
[[ -f "${auto_output_root}/01_inputs/01_reference/Reference_Sample.fa" ]] || {
  echo "inferred reference name was not used for the packaged FASTA" >&2
  exit 1
}
[[ -f "${auto_output_root}/01_inputs/02_assemblies/primary_assembly.fa" ]] || {
  echo "inferred primary dataset name was not used for the packaged FASTA" >&2
  exit 1
}

duplicate_dir_a="${TMP_DIR}/duplicate-a"
duplicate_dir_b="${TMP_DIR}/duplicate-b"
duplicate_output_root="${TMP_DIR}/duplicate_names_gpm_server"
mkdir -p "$duplicate_dir_a" "$duplicate_dir_b"
write_multi_fasta "${duplicate_dir_a}/same.fa" "same_a" "AAAAAAAAAAAAAAAAAAAA"
write_multi_fasta "${duplicate_dir_b}/same.fasta" "same_b" "AAAAAAAAAAAAAAAAAAAA"
if PATH="${FAKE_BIN}:$PATH" "$PREPARE_BASH" "$SCRIPT" --archive-format zip \
  --ref "$auto_ref" \
  --ds "${duplicate_dir_a}/same.fa" \
  --ds "${duplicate_dir_b}/same.fasta" \
  -o "$duplicate_output_root" \
  >/dev/null 2>"${TMP_DIR}/duplicate-inferred-name.err"; then
  echo "duplicate inferred dataset names should fail" >&2
  exit 1
fi
grep -F "Duplicate dataset name: same" "${TMP_DIR}/duplicate-inferred-name.err" >/dev/null || {
  echo "expected duplicate inferred dataset name error" >&2
  cat "${TMP_DIR}/duplicate-inferred-name.err" >&2
  exit 1
}
[[ ! -e "$duplicate_output_root" ]] || {
  echo "duplicate inferred dataset names created an output workspace" >&2
  exit 1
}

plan_path="${output_root}/.runtime/run_all/plan.tsv"
[[ -f "$plan_path" ]] || {
  echo "expected generated run_all plan: $plan_path" >&2
  exit 1
}
grep -F $'unit_id\tcommand_relpath\tdetail_log_relpath' "$plan_path" >/dev/null
[[ "$(tail -n +2 "$plan_path" | wc -l)" -eq 12 ]] || {
  echo "expected 12 units in generated run_all plan" >&2
  exit 1
}
expected_plan="$(cat <<'EOF'
unit_id	command_relpath	detail_log_relpath
ref:ds_add	02_alignments/ds_add_vs_ref/command.sh	02_alignments/ds_add_vs_ref/stderr.log
assign	.runtime/commands/assign_chr_groups.sh	.runtime/logs/run_all.log
q0_chr:Chr01	02_alignments/chr_Chr01/q0_command.sh	.runtime/logs/run_all.log
lgz_prepare	.runtime/commands/prepare_lgz_inputs.sh	.runtime/logs/run_all.log
grt_step1	.runtime/commands/run_lgz_step1.sh	.runtime/logs/run_all.log
grt_step2	.runtime/commands/run_lgz_step2.sh	.runtime/logs/run_all.log
grt_step3	.runtime/commands/run_lgz_step3.sh	.runtime/logs/run_all.log
chr:Chr01	02_alignments/chr_Chr01/command.sh	.runtime/logs/run_all.log
finalize_evidence	.runtime/commands/finalize_lgz_evidence.sh	.runtime/logs/run_all.log
refinement	.runtime/commands/run_refinement.sh	.runtime/logs/run_all.log
package_full	.runtime/commands/package_full_zip.sh	.runtime/logs/run_all.log
package_light	.runtime/commands/package_light_zip.sh	.runtime/logs/run_all.log
EOF
)"
[[ "$(cat "$plan_path")" == "$expected_plan" ]] || {
  echo "generated run_all plan does not match canonical order" >&2
  cat "$plan_path" >&2
  exit 1
}
cmp "${REPO_ROOT}/server/lib/run_all_launcher.sh" "${output_root}/run_all.sh"
! grep -q '^bash ' "${output_root}/run_all.sh" || {
  echo "generated run_all.sh still contains a static bash chain" >&2
  exit 1
}
[[ -f "${output_root}/.lib/tools/run_all_runner.py" ]] || {
  echo "generated workspace is missing run_all_runner.py" >&2
  exit 1
}
[[ -f "${output_root}/.lib/tools/reference_segments.py" ]] || {
  echo "generated workspace is missing reference_segments.py" >&2
  exit 1
}
[[ -f "${output_root}/.lib/lib/incremental_common.sh" ]] || {
  echo "generated workspace is missing incremental shell helpers" >&2
  exit 1
}
for tool_name in \
  add_dataset_stage.py \
  assign_chr_groups.py \
  cen_reference_metadata.py \
  promote_server_stage.py \
  render_template.py \
  validate_add_dataset_stage.py; do
  [[ -f "${output_root}/.lib/tools/${tool_name}" ]] || {
    echo "generated workspace is missing ${tool_name}" >&2
    exit 1
  }
done
for entry in add_dataset add_ctg; do
  rendered="${TMP_DIR}/expected-${entry}.sh"
  cp "${REPO_ROOT}/server/templates/${entry}.sh" "$rendered"
  python3 "${REPO_ROOT}/server/tools/workspace_layout.py" --server-dir "$output_root" \
    --render-shell "$rendered" --logical-script "${entry}.sh"
  cmp "$rendered" "${output_root}/.runtime/commands/${entry}.sh"
done
bash -n "${output_root}/.runtime/commands/add_dataset.sh"
bash -n "${output_root}/.runtime/commands/add_ctg.sh"
grep -F -- '.lib/tools/assign_chr_groups.py' "${output_root}/.runtime/commands/assign_chr_groups.sh" >/dev/null
! grep -Eq '__[A-Z][A-Z0-9_]*__' "${output_root}/.runtime/commands/assign_chr_groups.sh" || {
  echo "generated assignment script contains an unresolved template variable" >&2
  exit 1
}
[[ -f "${output_root}/.lib/tools/grt_core/__init__.py" ]] || {
  echo "generated workspace is missing the recursive grt_core package" >&2
  exit 1
}
[[ -f "${output_root}/.lib/tools/grt_core/stage_replay.py" ]] || {
  echo "generated workspace is missing grt_core stage services" >&2
  exit 1
}
[[ -f "${output_root}/.lib/tools/grt_core/contract/validator.py" ]] || {
  echo "generated workspace is missing the recursive grt_core contract package" >&2
  exit 1
}
python3 "${output_root}/.lib/tools/grt_prepare_inputs.py" --help >/dev/null

[[ ! -e "${output_root}/.lib/tools/grt_step12.py" ]]
[[ -f "${output_root}/.lib/tools/grt_core/step1_engine.py" ]]
[[ -f "${output_root}/.lib/tools/grt_core/step2_engine.py" ]]
python3 "${output_root}/.lib/tools/grt_step1.py" --help >/dev/null
python3 "${output_root}/.lib/tools/grt_step2.py" --help >/dev/null
python3 "${output_root}/.lib/tools/grt_step3.py" --help >/dev/null
python3 "${output_root}/.lib/tools/grt_evidence_package.py" --help >/dev/null
python3 "${output_root}/.lib/tools/grt_contract.py" --help >/dev/null

[[ -f "${output_root}/.runtime/commands/run_lgz_step1.sh" ]]
grep -F -- "--minimap2 ${FAKE_BIN}/minimap2 --nucmer ${FAKE_BIN}/nucmer --delta-filter ${FAKE_BIN}/delta-filter --show-coords ${FAKE_BIN}/show-coords" \
  "${output_root}/.runtime/commands/run_lgz_step1.sh" "${output_root}/.runtime/commands/run_lgz_step2.sh" >/dev/null

no_chmod_bin="${TMP_DIR}/no-chmod-bin"
no_chmod_log="${TMP_DIR}/no-chmod.log"
no_chmod_output="${TMP_DIR}/no-chmod-gpm_server"
mkdir -p "$no_chmod_bin"
cat > "${no_chmod_bin}/chmod" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "${GPM_TEST_CHMOD_LOG:?}"
exit 1
EOF
chmod +x "${no_chmod_bin}/chmod"

GPM_TEST_CHMOD_LOG="$no_chmod_log" PATH="${no_chmod_bin}:${FAKE_BIN}:$PATH" \
  "$PREPARE_BASH" "$SCRIPT" --archive-format zip \
  --ref ref_no_chmod "$ref" \
  --ds ds_no_chmod "$ds" \
  --skip-self \
  -o "$no_chmod_output" >/dev/null

[[ -s "$no_chmod_log" ]] || {
  echo "expected prepare to attempt best-effort executable-bit updates" >&2
  exit 1
}
[[ ! -x "${no_chmod_output}/run_all.sh" ]] || {
  echo "run_all.sh unexpectedly became executable through failing chmod" >&2
  exit 1
}
bash "${no_chmod_output}/run_all.sh" --help >/dev/null
while IFS= read -r generated_script; do
  bash -n "$generated_script"
done < <(find "$no_chmod_output" -type f -name '*.sh' | LC_ALL=C sort)
! grep -q '\.chmod(0o755)' "$SCRIPT" || {
  echo "prepare.sh still embeds mandatory Python chmod calls" >&2
  exit 1
}
! grep -q '\.chmod(0o755)' "${REPO_ROOT}/server/tools/add_ctg_stage.py" || {
  echo "add_ctg_stage.py still requires generated command scripts to be executable" >&2
  exit 1
}

help_output="$("$PREPARE_BASH" "$SCRIPT" --help)"
grep -F -- '--ref [<reference_name>] <reference_fasta_path>' <<<"$help_output" >/dev/null
grep -F -- '--ds [<dataset_name>] <dataset_fasta_path>' <<<"$help_output" >/dev/null
for removed_option in \
  --reference-schedule \
  --grt-meryl \
  --grt-merqury \
  --grt-craq \
  --grt-minimap2 \
  --grt-nucmer \
  --grt-delta-filter \
  --grt-show-coords
do
  if grep -F -- "$removed_option" <<<"$help_output" >/dev/null; then
    echo "prepare.sh --help still advertises removed option: ${removed_option}" >&2
    exit 1
  fi
  error_path="${TMP_DIR}/${removed_option#--}.err"
  if PATH="${FAKE_BIN}:$PATH" "$PREPARE_BASH" "$SCRIPT" --archive-format zip \
    --ref ref_removed_grt_option "$ref" \
    --ds ds_removed_grt_option "$ds" \
    "$removed_option" "${FAKE_BIN}/minimap2" \
    >/dev/null 2>"$error_path"; then
    echo "expected removed option to fail: ${removed_option}" >&2
    exit 1
  fi
  grep -F "Unknown argument: ${removed_option}" "$error_path" >/dev/null || {
    echo "expected unknown-argument error for ${removed_option}" >&2
    cat "$error_path" >&2
    exit 1
  }
done

reads="${TMP_DIR}/reads.fastq"
reads_output_root="${TMP_DIR}/reads_gpm_server"
printf 'reads\n' > "$reads"
PATH="${FAKE_BIN}:$PATH" "$PREPARE_BASH" "$SCRIPT" --archive-format zip \
  --ref ref_reads_qc "$ref" \
  --ds ds_reads_qc "$ds" \
  -tt none \
  --hifi "$reads" \
  -o "$reads_output_root" >/dev/null
reads_metadata_path="${reads_output_root}/.runtime/metadata/prepare_options.tsv"
assert_prepare_option "$reads_metadata_path" grt_reads_qc_enabled false
! grep -F -- " --reads " "${reads_output_root}/.runtime/commands/prepare_lgz_inputs.sh" >/dev/null
python3 - "$reads_output_root" "$reads" <<'PYREADS'
import json, sys
from pathlib import Path
root = Path(sys.argv[1])
config = json.loads((root / ".runtime/refinement/config.json").read_text())
assert config["schema"] == "cgat.refinement-config" and config["schema_version"] == 1
assert config["tools"] is None  # The configured default is DEGAP when reads exist.
assert config["groups"]["hifi"] == [sys.argv[2]]
assert config["groups"]["ont"] == []
units = [line.split("\t")[0] for line in (root / ".runtime/run_all/plan.tsv").read_text().splitlines()[1:]]
assert units.index("refinement") == units.index("finalize_evidence") + 1
assert units.index("package_full") == units.index("refinement") + 1
assert "degap_gapfill" not in units
assert (root / ".lib/tools/post_lgz_refinement.py").is_file()
PYREADS

for invalid_args in "missing" "invalid" "orphan" "empty-hifi" "empty-ont"; do
  args=(--ref ref_invalid "$ref" --ds ds_invalid "$ds")
  case "$invalid_args" in
    missing) args+=(--reads "$reads");;
    invalid) args+=(--reads "$reads" --reads-type guess);;
    orphan) args+=(--reads-type hifi);;
    empty-hifi) args+=(--hifi);;
    empty-ont) args+=(--ont --hifi "$reads");;
  esac
  if PATH="${FAKE_BIN}:$PATH" "$PREPARE_BASH" "$SCRIPT" "${args[@]}" -o "${TMP_DIR}/invalid-${invalid_args}" > /dev/null 2>&1; then
    echo "expected invalid reads arguments to fail: $invalid_args" >&2; exit 1
  fi
done
reads_second="${TMP_DIR}/reads-second.fastq"
multiple_reads_output_root="${TMP_DIR}/multiple-reads-gpm-server"
printf 'reads-second\n' > "$reads_second"
PATH="${FAKE_BIN}:$PATH" "$PREPARE_BASH" "$SCRIPT" --archive-format zip \
  --ref ref_multiple_reads_qc "$ref" \
  --ds ds_multiple_reads_qc "$ds" \
  --hifi "$reads" \
  --hifi "$reads_second" \
  -o "$multiple_reads_output_root" >/dev/null
assert_prepare_option "${multiple_reads_output_root}/.runtime/metadata/prepare_options.tsv" grt_reads_qc_enabled false
! grep -F -- " --reads " "${multiple_reads_output_root}/.runtime/commands/prepare_lgz_inputs.sh" >/dev/null
python3 - "${multiple_reads_output_root}/.runtime/refinement/config.json" "$reads" "$reads_second" <<'PYREADS'
import json, sys
assert json.load(open(sys.argv[1]))["groups"]["hifi"] == sys.argv[2:]
PYREADS

mixed_output_root="${TMP_DIR}/mixed-reads-gpm-server"
PATH="${FAKE_BIN}:$PATH" "$PREPARE_BASH" "$SCRIPT" --archive-format zip \
  --ref ref_mixed "$ref" --ds ds_mixed "$ds" --hifi "$reads" --ont "$reads_second" \
  -o "$mixed_output_root" >/dev/null
python3 - "${mixed_output_root}/.runtime/refinement/config.json" "$reads" "$reads_second" <<'PYREADS'
import json, sys
value = json.load(open(sys.argv[1]))
assert value["groups"]["hifi"] == [sys.argv[2]] and value["groups"]["ont"] == [sys.argv[3]]
PYREADS
! "$PREPARE_BASH" "$SCRIPT" --help | grep -F 'shared Meryl database' >/dev/null

for missing_command in minimap2 nucmer delta-filter show-coords; do
  restricted_bin="${TMP_DIR}/missing-${missing_command}-bin"
  error_path="${TMP_DIR}/missing-${missing_command}.err"
  make_restricted_path "$restricted_bin" "$missing_command"
  if PATH="$restricted_bin" "$PREPARE_BASH" "$SCRIPT" --archive-format zip \
    --ref ref_missing_grt_tool "$ref" \
    --ds ds_missing_grt_tool "$ds" \
    -o "${TMP_DIR}/missing-${missing_command}-output" \
    >/dev/null 2>"$error_path"; then
    echo "expected missing ${missing_command} to fail" >&2
    exit 1
  fi
  grep -F "Required command not found in PATH: ${missing_command}" "$error_path" >/dev/null || {
    echo "expected missing-command error for ${missing_command}" >&2
    cat "$error_path" >&2
    exit 1
  }
done

capability_stub="${TMP_DIR}/mummer-capability-stub"
cat > "$capability_stub" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "${GPM_TEST_MUMMER_HELP:-}"
EOF
chmod +x "$capability_stub"

capability_commands=(nucmer nucmer delta-filter show-coords)
capability_help=(
  $' -t, --threads=NUM'
  $'     --batch=BASES'
  $'-r    reference-order option'
  $'-l    sequence-length option'
)
capability_missing=(--batch -t/--threads -l -r)

for capability_index in "${!capability_commands[@]}"; do
  capability_command="${capability_commands[$capability_index]}"
  restricted_bin="${TMP_DIR}/incompatible-${capability_index}-bin"
  output_path="${TMP_DIR}/incompatible-${capability_index}-output"
  error_path="${TMP_DIR}/incompatible-${capability_index}.err"
  make_restricted_path "$restricted_bin" ""
  rm -f "${restricted_bin}/${capability_command}"
  cp "$capability_stub" "${restricted_bin}/${capability_command}"

  if GPM_TEST_MUMMER_HELP="${capability_help[$capability_index]}" \
    PATH="$restricted_bin" "$PREPARE_BASH" "$SCRIPT" --archive-format zip \
    --ref ref_incompatible_mummer "$ref" \
    --ds ds_incompatible_mummer "$ds" \
    -o "$output_path" \
    >/dev/null 2>"$error_path"; then
    echo "expected incompatible ${capability_command} to fail" >&2
    exit 1
  fi
  grep -F "Incompatible MUMmer tool '${restricted_bin}/${capability_command}': missing required option ${capability_missing[$capability_index]}." \
    "$error_path" >/dev/null || {
      echo "expected missing MUMmer capability error for ${capability_command}" >&2
      cat "$error_path" >&2
      exit 1
    }
  [[ ! -e "$output_path" ]] || {
    echo "incompatible MUMmer preflight created output workspace: $output_path" >&2
    exit 1
  }
done

delta_l_only_bin="${TMP_DIR}/delta-l-only-bin"
delta_l_only_output="${TMP_DIR}/delta-l-only-output"
make_restricted_path "$delta_l_only_bin" ""
rm -f "${delta_l_only_bin}/delta-filter"
cp "$capability_stub" "${delta_l_only_bin}/delta-filter"
GPM_TEST_MUMMER_HELP=$'-l    sequence-length option' \
  PATH="$delta_l_only_bin" "$PREPARE_BASH" "$SCRIPT" --archive-format zip \
  --ref ref_delta_l_only "$ref" \
  --ds ds_delta_l_only "$ds" \
  -o "$delta_l_only_output" \
  >/dev/null
[[ -f "${delta_l_only_output}/.runtime/metadata/package.tsv" ]] || {
  echo "delta-filter with required -l but no unused -r did not pass preflight" >&2
  exit 1
}

for missing_command in meryl merqury.sh; do
  no_reads_bin="${TMP_DIR}/no-reads-missing-${missing_command}-bin"
  make_restricted_path "$no_reads_bin" "$missing_command"
  PATH="$no_reads_bin" "$PREPARE_BASH" "$SCRIPT" --archive-format zip \
    --ref ref_no_reads_qc_tool "$ref" \
    --ds ds_no_reads_qc_tool "$ds" \
    -o "${TMP_DIR}/no-reads-missing-${missing_command}-output" \
    >/dev/null

  restricted_bin="${TMP_DIR}/missing-${missing_command}-bin"
  error_path="${TMP_DIR}/missing-${missing_command}.err"
  make_restricted_path "$restricted_bin" "$missing_command"
  PATH="$restricted_bin" "$PREPARE_BASH" "$SCRIPT" --archive-format zip \
    --ref ref_missing_grt_qc "$ref" --ds ds_missing_grt_qc "$ds" \
    --ont "$reads" \
    -o "${TMP_DIR}/missing-${missing_command}-output" >/dev/null

done

missing_craq_bin="${TMP_DIR}/missing-craq-bin"
make_restricted_path "$missing_craq_bin" craq
PATH="$missing_craq_bin:/usr/bin:/bin" "$PREPARE_BASH" "$SCRIPT" --archive-format zip \
  --ref ref_standard_without_craq "$ref" \
  --ds ds_standard_without_craq "$ds" \
  --hifi "$reads" \
  -o "${TMP_DIR}/standard-without-craq-output" \
  >/dev/null
if PATH="$missing_craq_bin:/usr/bin:/bin" "$PREPARE_BASH" "$SCRIPT" --archive-format zip \
  --ref ref_full_missing_craq "$ref" \
  --ds ds_full_missing_craq "$ds" \
  --hifi "$reads" \
  --reads-qc full \
  -o "${TMP_DIR}/full-missing-craq-output" \
  >/dev/null 2>"${TMP_DIR}/full-missing-craq.err"; then
  echo "expected new preparations to reject legacy --reads-qc full" >&2
  exit 1
fi
grep -F 'legacy-only' \
  "${TMP_DIR}/full-missing-craq.err" >/dev/null

grep -q $'^Chr01\t20\t' "${output_root}/01_inputs/01_reference/ref_add_options.fa.fai" || {
  echo "reference .fai was not regenerated from the current FASTA" >&2
  exit 1
}
grep -q $'^tig_add\t20\t' "${output_root}/01_inputs/02_assemblies/ds_add.fa.fai" || {
  echo "dataset .fai was not regenerated from the current FASTA" >&2
  exit 1
}

PATH="${FAKE_BIN}:$PATH" "$PREPARE_BASH" "$SCRIPT" \
  --ref default_tar_ref "$ref" --ds default_tar_ds "$ds" \
  -t 7 -o "${TMP_DIR}/default-tar-output" >"${TMP_DIR}/default-tar.stdout"
assert_prepare_option "${TMP_DIR}/default-tar-output/.runtime/metadata/prepare_options.tsv" archive_format tar.gz
assert_prepare_option "${TMP_DIR}/default-tar-output/.runtime/metadata/prepare_options.tsv" threads 7
for mode in full light; do
  grep -F "${TMP_DIR}/default-tar-output/07_delivery/default-tar-output.${mode}.tar.gz" "${TMP_DIR}/default-tar.stdout" >/dev/null
done
if PATH="${FAKE_BIN}:$PATH" "$PREPARE_BASH" "$SCRIPT" --archive-format unknown >/dev/null 2>&1; then
  echo "expected invalid archive format to fail" >&2
  exit 1
fi

assert_prepare_option "${TMP_DIR}/default-tar-output/.runtime/metadata/prepare_options.tsv" grt_refill_max_length 1000000
assert_prepare_option "${TMP_DIR}/default-tar-output/.runtime/metadata/prepare_options.tsv" grt_execution_profile optimized
assert_prepare_option "${TMP_DIR}/default-tar-output/.runtime/metadata/prepare_options.tsv" grt_step1_mummer_scope full
assert_prepare_option "${TMP_DIR}/default-tar-output/.runtime/metadata/prepare_options.tsv" grt_step2_mummer_scope gap-screen
grep -F -- "--execution-profile optimized --step1-mummer-scope full" "${TMP_DIR}/default-tar-output/.runtime/commands/run_lgz_step1.sh" >/dev/null
grep -F -- "--execution-profile optimized --step2-mummer-scope gap-screen" "${TMP_DIR}/default-tar-output/.runtime/commands/run_lgz_step2.sh" >/dev/null
PATH="${FAKE_BIN}:$PATH" "$PREPARE_BASH" "$SCRIPT" \
  --ref refill_ref "$ref" --ds refill_ds "$ds" --max-fill 2000000 \
  --grt-execution-profile baseline --grt-step1-mummer-scope gap-screen --grt-step2-mummer-scope full \
  -o "${TMP_DIR}/refill-output" >/dev/null
assert_prepare_option "${TMP_DIR}/refill-output/.runtime/metadata/prepare_options.tsv" grt_refill_max_length 2000000
assert_prepare_option "${TMP_DIR}/refill-output/.runtime/metadata/prepare_options.tsv" grt_execution_profile baseline
assert_prepare_option "${TMP_DIR}/refill-output/.runtime/metadata/prepare_options.tsv" grt_step2_mummer_scope full
grep -F -- "--execution-profile baseline --step2-mummer-scope full" "${TMP_DIR}/refill-output/.runtime/commands/run_lgz_step2.sh" >/dev/null
grep -F -- "--max-fill 2000000" "${TMP_DIR}/refill-output/.runtime/commands/run_lgz_step2.sh" >/dev/null
assert_prepare_option "${TMP_DIR}/refill-output/.runtime/metadata/prepare_options.tsv" grt_step1_mummer_scope gap-screen
grep -F -- "--step1-mummer-scope gap-screen" "${TMP_DIR}/refill-output/.runtime/commands/run_lgz_step1.sh" >/dev/null
PATH="${FAKE_BIN}:$PATH" "$PREPARE_BASH" "$SCRIPT" --backbone "$ref" --ds explicit "$ds" \
  --lgz-step1-mummer-scope gap-screen -o "${TMP_DIR}/backbone-screen" >/dev/null
assert_prepare_option "${TMP_DIR}/backbone-screen/.runtime/metadata/prepare_options.tsv" grt_step1_mummer_scope gap-screen
grep -F -- "backbone_repair.py --stage 1" "${TMP_DIR}/backbone-screen/.runtime/commands/run_lgz_step1.sh" >/dev/null
grep -F -- "--step1-mummer-scope gap-screen" "${TMP_DIR}/backbone-screen/.runtime/commands/run_lgz_step1.sh" >/dev/null
for invalid_scope in bogus ''; do
  if PATH="${FAKE_BIN}:$PATH" "$PREPARE_BASH" "$SCRIPT" --lgz-step1-mummer-scope "$invalid_scope" >/dev/null 2>&1; then
    echo "invalid Step1 scope accepted" >&2; exit 1
  fi
done
for invalid_limit in 0 -1 1.5 nope; do
  if PATH="${FAKE_BIN}:$PATH" "$PREPARE_BASH" "$SCRIPT" --max-fill "$invalid_limit" >/dev/null 2>&1; then
    echo "expected invalid refill limit to fail: $invalid_limit" >&2
    exit 1
  fi
done

# Exercise the real preparation script under the single-command entry lock.
PATH="${FAKE_BIN}:$PATH" PYTHONPATH="${REPO_ROOT}/server/tools" python3 - "$REPO_ROOT/server" "$ref" "$ds" "$TMP_DIR" <<'PYENTRY'
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch
import server_run
from run_all_runner import Runner
source, ref, ds, temp = sys.argv[1:]
root = Path(temp) / "entry-workspace"
argv = ["--ref", "ref", ref, "--ds", "ds", ds, "-o", str(root)]
def run_checked(runner):
    owner = json.loads((root / ".runtime/run_all/lock/owner.json").read_text())
    assert runner.workspace_lock.acquired and runner.workspace_lock.owner == owner
    assert runner.run_id == owner["run_id"] and runner.contract_channel.parent.is_dir()
    assert json.loads((root / ".runtime/run_all/launch.json").read_text())["prepared"]
    assert (root / ".runtime/logs/prepare.log").stat().st_size > 0
    rejected = subprocess.run(["bash", str(Path(source) / "prepare.sh"), *argv], capture_output=True)
    assert rejected.returncode != 0 and b"workspace is locked" in rejected.stderr
    return 7
with patch.object(Runner, "run", run_checked):
    assert server_run.execute(argv, Path(source)) == 7
    manifest = (root / ".runtime/run_all/launch.json").read_bytes()
    with patch.object(server_run, "prepare_workspace", side_effect=AssertionError("must resume")):
        assert server_run.execute(argv, Path(source)) == 7
    assert (root / ".runtime/run_all/launch.json").read_bytes() == manifest
assert not (root / ".runtime/run_all/lock").exists()
PYENTRY

echo "gpm_server_prepare_metadata_test.sh: ok"
