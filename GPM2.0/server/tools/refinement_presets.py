"""Local editable refinement settings, separate from the authenticated tool lock."""
from __future__ import annotations

import hashlib
import math
import os
from pathlib import Path
from stat import S_ISREG
from tempfile import NamedTemporaryFile
import tomllib

try:
    from workspace_layout import WorkspaceLayout
except ModuleNotFoundError:
    from .workspace_layout import WorkspaceLayout

FILENAME = 'gapfill.toml'
TEMPLATE = Path(__file__).with_name('gapfill.default.toml')
_LEGACY_DEFAULT_TEMPLATE_SHAS = frozenset({
    '241455fb2c6300c5c95d2e63acd4e12e3a95542cc6bb53c1d0760645cbeb8bd8',  # 31dc2399be
    'eeab8d1a85e215fbd027ac46a72e2410716bb00ce58259ec29d0d72437694ad3',  # 65642b4e2e
    '30d9b29779828fb611dce7877760ad61834081edb9d36272a13503c87d7581b7',  # 605cfe2c20
    '2db9198426360661e62e46cff04ba9b2f6b75a1e1b9e52a704be2df77014c564',  # 2c32af65 (40.0 GiB default)
    '0123f48cff1f0172d189fd7bd6eb8591af4d0692b47cde231eafb208fb8ff86e',  # 4.0 GiB + 10 rounds default
})
LIMITS = {'max_extension_rounds': '--MaximumExtensionRound', 'max_extension_bp': '--MaximumExtensionLength'}
KMER_MODES = ('auto', 'on', 'off')
READ_SUBTRACTION_MODES = ('off', 'shadow', 'auto')
DEFAULT_READ_SUBTRACTION = 'auto'
DEFAULT_READ_SUBTRACTION_ONT_MIN_TARGETS = 1
PUBLIC_KEYS = set(LIMITS) | {'kmer_filter', 'kmer_mode', 'kmer_auto_max_gb'}
ALL_KEYS = PUBLIC_KEYS | {'read_subtraction'}
ENV_KMER_MODE = 'CGAT_DEGAP_KMER_MODE'
ENV_KMER_AUTO_MAX_GB = 'CGAT_DEGAP_KMER_AUTO_MAX_GB'
ENV_READ_SUBTRACTION = 'CGAT_DEGAP_READ_SUBTRACTION'
ENV_READ_SUBTRACTION_HIFI = 'CGAT_DEGAP_READ_SUBTRACTION_HIFI'
ENV_READ_SUBTRACTION_ONT = 'CGAT_DEGAP_READ_SUBTRACTION_ONT'
ENV_READ_SUBTRACTION_ONT_MIN_TARGETS = 'CGAT_DEGAP_READ_SUBTRACTION_ONT_MIN_TARGETS'


def regular_bytes(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not S_ISREG(info.st_mode) or info.st_size > 64 * 1024:
        raise ValueError(f'{path}: expected a small regular configuration file')
    with path.open('rb') as stream:
        data = stream.read(64 * 1024 + 1)
    if len(data) > 64 * 1024:
        raise ValueError(f'{path}: configuration file is too large')
    return data


def _validate_nonnegative_gb(value, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise ValueError(f'{name} must be a nonnegative finite number')
    return float(value)


def _parse_table(values):
    if not isinstance(values, dict) or set(values) - ALL_KEYS:
        raise ValueError('unknown section or DEGAP setting')
    parsed = {}
    for name, value in values.items():
        if name == 'kmer_filter':
            if type(value) is not bool:
                raise ValueError(f'{name} must be true or false')
            parsed[name] = value
        elif name == 'kmer_mode':
            if not isinstance(value, str) or value not in KMER_MODES:
                raise ValueError(f'{name} must be one of {", ".join(KMER_MODES)}')
            parsed[name] = value
        elif name == 'kmer_auto_max_gb':
            parsed[name] = _validate_nonnegative_gb(value, name)
        elif name == 'read_subtraction':
            # Algorithm-internal only: validate legacy gapfill.toml entries so corrupt files
            # still fail closed, but do not allow user config files to override internal scheduling.
            if not isinstance(value, str) or value not in READ_SUBTRACTION_MODES:
                raise ValueError(f'{name} must be one of {", ".join(READ_SUBTRACTION_MODES)}')
        elif value != 'unlimited' and (type(value) is not int or value < 1):
            raise ValueError(f'{name} must be a positive integer or "unlimited"')
        else:
            parsed[name] = value
    return parsed


def parse_sections(data, path):
    try:
        config = tomllib.loads(data.decode('utf-8'))
        values = config.get('degap', {})
        if set(config) - {'degap'} or not isinstance(values, dict) or set(values) - (ALL_KEYS | {'telomere'}):
            raise ValueError('unknown section or DEGAP setting')
        gap_raw = {k: v for k, v in values.items() if k != 'telomere'}
        gap_parsed = _parse_table(gap_raw)
        if 'telomere' in values:
            telomere_raw = values['telomere']
            if not isinstance(telomere_raw, dict):
                raise ValueError('telomere section must be a table')
            telomere_parsed = _parse_table(telomere_raw)
        else:
            telomere_parsed = {}
        return gap_parsed, telomere_parsed
    except (ValueError, UnicodeError) as error:
        raise ValueError(f'{path}: {error}') from error


def parse(data, path):
    gap, _ = parse_sections(data, path)
    return gap


def apply_env_overrides(values):
    result = dict(values)
    raw_kmer = os.environ.get(ENV_KMER_MODE)
    if raw_kmer is not None and raw_kmer.strip():
        mode = raw_kmer.strip().lower()
        if mode not in KMER_MODES:
            raise ValueError(f'{ENV_KMER_MODE}: must be one of {", ".join(KMER_MODES)}')
        result['kmer_mode'] = mode
        result['kmer_filter'] = mode != 'off'
    raw_max_gb = os.environ.get(ENV_KMER_AUTO_MAX_GB)
    if raw_max_gb is not None and raw_max_gb.strip():
        try:
            parsed_gb = float(raw_max_gb.strip())
        except ValueError as exc:
            raise ValueError(f'{ENV_KMER_AUTO_MAX_GB}: invalid float') from exc
        result['kmer_auto_max_gb'] = _validate_nonnegative_gb(parsed_gb, ENV_KMER_AUTO_MAX_GB)
    raw_sub = os.environ.get(ENV_READ_SUBTRACTION)
    if raw_sub is not None and raw_sub.strip():
        sub = raw_sub.strip().lower()
        if sub not in READ_SUBTRACTION_MODES:
            raise ValueError(f'{ENV_READ_SUBTRACTION}: must be one of {", ".join(READ_SUBTRACTION_MODES)}')
        result['read_subtraction'] = sub
    return result


def merge_overrides(base, override):
    """Merge explicit caller/tool overrides over base DEGAP presets.

    Explicit ``kmer_filter`` overrides without an accompanying ``kmer_mode``
    take precedence over ``kmer_mode`` (deriving ``"on"`` / ``"off"``).
    """
    merged = dict(base)
    if not override:
        return merged
    merged.update(override)
    if 'kmer_filter' in override and 'kmer_mode' not in override:
        merged['kmer_mode'] = 'on' if override['kmer_filter'] else 'off'
    elif 'kmer_mode' in override and 'kmer_filter' not in override:
        merged['kmer_filter'] = override['kmer_mode'] != 'off'
    return merged


def _merge_layer(base, override):
    merged = {**base, **override}
    if 'kmer_filter' in override and 'kmer_mode' not in override:
        if override['kmer_filter'] is False:
            merged['kmer_mode'] = 'off'
        elif merged.get('kmer_mode') == 'off':
            merged['kmer_mode'] = 'auto'
    elif 'kmer_mode' in override and 'kmer_filter' not in override:
        merged['kmer_filter'] = override['kmer_mode'] != 'off'
    return merged


def _merge(base, override):
    return apply_env_overrides(_merge_layer(base, override))


def _packaged_sections():
    pkg_gap, pkg_tel = parse_sections(TEMPLATE.read_bytes(), TEMPLATE)
    if set(pkg_gap) != PUBLIC_KEYS:
        raise ValueError(f'{TEMPLATE}: missing a packaged DEGAP default')
    pkg_gap['read_subtraction'] = DEFAULT_READ_SUBTRACTION
    return pkg_gap, pkg_tel


def defaults(*, include_env: bool = True):
    values, _ = _packaged_sections()
    return apply_env_overrides(values) if include_env else values


def defaults_telomere(*, include_env: bool = True):
    pkg_gap, pkg_tel = _packaged_sections()
    values = _merge_layer(pkg_gap, pkg_tel)
    return apply_env_overrides(values) if include_env else values


def workspace_file(layout):
    return layout.path(f'.prepare_lib/tools/{FILENAME}')


def effective(root):
    path = workspace_file(WorkspaceLayout.detect(root))
    data = regular_bytes(path)
    base = defaults(include_env=False)
    if data is None or _is_legacy_default_template(data):
        return apply_env_overrides(base)
    return _merge(base, parse(data, path))


def _is_legacy_default_template(data):
    return data is not None and hashlib.sha256(data).hexdigest() in _LEGACY_DEFAULT_TEMPLATE_SHAS


def effective_telomere(root):
    path = workspace_file(WorkspaceLayout.detect(root))
    data = regular_bytes(path)
    base = defaults_telomere(include_env=False)
    if data is None or _is_legacy_default_template(data):
        return apply_env_overrides(base)
    user_gap, user_tel = parse_sections(data, path)
    merged = _merge_layer(base, user_gap)
    merged = _merge_layer(merged, user_tel)
    return apply_env_overrides(merged)


def sync_workspace(root):
    """Called under the workflow lock; no writes to the installation or completed runs."""
    layout = WorkspaceLayout.detect(root)
    link = layout.path('.prepare_lib/server-tools.path')
    binding = regular_bytes(link)
    if binding is None:
        return effective(root)
    installed = Path(os.fsdecode(binding).rstrip('\n'))
    if not installed.is_absolute():
        raise ValueError(f'{link}: installation path must be absolute')
    if not (installed / 'run.sh').is_file():
        return effective(root)
    path = installed / 'tools' / FILENAME
    data = regular_bytes(path)
    source = path
    if data is None or _is_legacy_default_template(data):
        data = TEMPLATE.read_bytes()
        source = TEMPLATE
    user_gap, _ = parse_sections(data, source)
    final = _merge(defaults(include_env=False), user_gap)
    copy = workspace_file(layout)
    if regular_bytes(copy) != data:
        copy.parent.mkdir(parents=True, exist_ok=True)
        # Same-dir atomic replacement; later runs never alter the stored recipe.
        with NamedTemporaryFile(dir=copy.parent, prefix='.gapfill.', delete=False) as stream:
            tmp = Path(stream.name)
            try:
                stream.write(data)
                stream.flush()
                stream.close()
                os.replace(tmp, copy)
            finally:
                tmp.unlink(missing_ok=True)
    return final


def needs_degap_parts(values, pool_path=None) -> bool:
    """Return True only when physical 100k-record shards are genuinely needed."""
    mode = values.get('kmer_mode')
    if values.get('kmer_filter') is False and mode != 'on':
        return False
    if mode == 'off' or (mode is None and values.get('kmer_filter') is False):
        return False
    if mode == 'auto':
        if pool_path is None:
            return False
        path = Path(pool_path)
        if not path.is_file():
            return False
        threshold = float(values.get('kmer_auto_max_gb', 4.0)) * (2 ** 30)
        return path.stat().st_size > threshold
    return True


def degap_args(values, *, read_subtraction_override: str | None = None):
    args = []
    for name, flag in LIMITS.items():
        args.extend((flag, str(values[name])))
    mode = values.get('kmer_mode')
    if values.get('kmer_filter') is False and mode != 'on':
        args.append('--no-kmer-filter')
    elif mode in KMER_MODES:
        if mode == 'off':
            args.append('--no-kmer-filter')
        else:
            args.extend(('--kmer-mode', mode))
            if mode == 'auto' and 'kmer_auto_max_gb' in values:
                args.extend(('--kmer-auto-max-gb', str(values['kmer_auto_max_gb'])))
    else:
        args.append('--kmer_filter' if values.get('kmer_filter', True) else '--no-kmer-filter')
    sub_mode = read_subtraction_override if read_subtraction_override is not None else values.get('read_subtraction')
    if sub_mode in READ_SUBTRACTION_MODES and (read_subtraction_override is not None or sub_mode != 'off'):
        args.extend(('--read-subtraction', sub_mode))
    return args
