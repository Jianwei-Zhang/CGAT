"""Package DEGAP (TelSeeker) native HTML reports into an offline-safe Server view."""
from __future__ import annotations

from html import escape
from html.parser import HTMLParser
import json
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit

try:
    from render_refinement_report import REPORT_CSP
    from run_orchestration import sha256_file
    from workspace_migration import durable_json
except ModuleNotFoundError:
    from .render_refinement_report import REPORT_CSP
    from .run_orchestration import sha256_file
    from .workspace_migration import durable_json

NATIVE_VIEW_SCHEMA = "cgat.telomere-native-report-view.v1"
MAX_NATIVE_VIEW_BYTES = 32 * 1024 * 1024
SAFE_PAGE_NAME = re.compile(r"^[A-Za-z0-9._+-]+\.html$")


def _safe_page_filename(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._+-]", "_", name)
    if not cleaned.endswith(".html"):
        cleaned += ".html"
    return cleaned


def _detach_and_harden_html(
    raw_html: str,
    allowed_pages: dict[str, str],
    private_paths: tuple[str, ...] = (),
) -> str:
    """Ensure strict CSP, redact private paths, and detach links outside native_visualization/pages/."""
    text = raw_html
    for secret in sorted((p for p in private_paths if p and p != "[private reads]"), key=len, reverse=True):
        text = text.replace(secret, "[private reads]")

    # Rewrite or detach <a ... href="..."> links so every link stays inside pages/ or becomes disabled text.
    anchor_re = re.compile(r"<a\b([^>]*?)\bhref=([\"'])(.*?)\2([^>]*)>(.*?)</a>", re.IGNORECASE | re.DOTALL)

    def _replace_anchor(match: re.Match[str]) -> str:
        pre, quote_char, href_val, post, inner = match.groups()
        raw_target = href_val.strip()
        if raw_target.startswith("#"):
            return match.group(0)
        parsed = urlsplit(raw_target)
        if parsed.scheme or parsed.netloc or parsed.path.startswith("/"):
            return (
                f'<span class="detached-artifact muted" aria-disabled="true" '
                f'title="Detached workspace artifact">{inner}</span>'
            )
        rel_path = unquote(parsed.path)
        base_name = Path(rel_path).name
        if rel_path == base_name and base_name in allowed_pages:
            mapped = allowed_pages[base_name]
            frag = f"#{parsed.fragment}" if parsed.fragment else ""
            return f"<a{pre}href={quote_char}{escape(mapped, quote=True)}{frag}{quote_char}{post}>{inner}</a>"
        return (
            f'<span class="detached-artifact muted" aria-disabled="true" '
            f'title="Server workspace artifact (not bundled in portable HTML)">{inner}</span>'
        )

    text = anchor_re.sub(_replace_anchor, text)

    # Detach any non-data: <img src="..."> that would escape pages/
    img_re = re.compile(r"<img\b([^>]*?)\bsrc=([\"'])(.*?)\2([^>]*)>", re.IGNORECASE | re.DOTALL)

    def _replace_img(match: re.Match[str]) -> str:
        _pre, _q, src_val, _post = match.groups()
        if src_val.strip().startswith("data:image/"):
            return match.group(0)
        return '<span class="detached-artifact muted" aria-disabled="true">[Plot stored in workspace]</span>'

    text = img_re.sub(_replace_img, text)

    # Mark inline scripts with data-cgat-ui="1" and inject strict offline CSP if absent
    text = re.sub(r"<script(\s|>)", lambda m: '<script data-cgat-ui="1"' + m.group(1), text)
    if 'http-equiv="Content-Security-Policy"' not in text and "http-equiv='Content-Security-Policy'" not in text:
        csp_meta = f'<meta http-equiv="Content-Security-Policy" content="{escape(REPORT_CSP, quote=True)}">'
        if "<head>" in text:
            text = text.replace("<head>", "<head>\n" + csp_meta, 1)
        else:
            text = csp_meta + "\n" + text

    return text


class _LinkAuditParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.urls: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag in ("a", "link", "script", "img", "source", "iframe"):
            for key in ("href", "src"):
                val = values.get(key)
                if val:
                    self.urls.append(val)


def build_telomere_native_views(
    native_dir: Path | None,
    tool_report_dir: Path,
    private_paths: list[str] | tuple[str, ...] = (),
) -> dict:
    """Copy and sanitize DEGAP TelSeeker visual.report HTML pages into tool_report_dir/native_visualization."""
    if native_dir is None or not Path(native_dir).is_dir():
        return {"status": "not_generated", "global_href": None, "end_hrefs": {}, "files": {}}

    native_root = Path(native_dir)
    vis_dir = None
    for candidate_name in ("visual.report", "visualization.report"):
        cand = native_root / candidate_name
        if cand.is_dir() and (cand / "Global.report.html").is_file():
            vis_dir = cand
            break
    if vis_dir is None:
        return {"status": "not_generated", "global_href": None, "end_hrefs": {}, "files": {}}

    html_sources = sorted(
        p for p in vis_dir.iterdir()
        if p.is_file() and p.suffix.lower() == ".html" and not p.name.startswith(".")
    )
    if not html_sources:
        return {"status": "not_generated", "global_href": None, "end_hrefs": {}, "files": {}}

    allowed_pages = {p.name: _safe_page_filename(p.name) for p in html_sources if SAFE_PAGE_NAME.match(_safe_page_filename(p.name))}
    if "Global.report.html" not in allowed_pages:
        return {"status": "not_generated", "global_href": None, "end_hrefs": {}, "files": {}}

    nv_dir = tool_report_dir / "native_visualization"
    pages_dir = nv_dir / "pages"
    pages_dir.mkdir(parents=True, exist_ok=True)

    total_bytes = 0
    written_files: dict[str, str] = {}
    end_hrefs: dict[str, str] = {}
    private_tuple = tuple(private_paths or ())

    for src in html_sources:
        if src.name not in allowed_pages:
            continue
        dst_name = allowed_pages[src.name]
        raw_text = src.read_text(encoding="utf-8", errors="replace")
        hardened = _detach_and_harden_html(raw_text, allowed_pages, private_tuple)
        encoded = hardened.encode("utf-8")
        if total_bytes + len(encoded) > MAX_NATIVE_VIEW_BYTES:
            if src.name == "Global.report.html":
                return {"status": "size_exceeded", "global_href": None, "end_hrefs": {}, "files": {}}
            continue
        dst_file = pages_dir / dst_name
        dst_file.write_bytes(encoded)
        total_bytes += len(encoded)

        # Verify zero escaping links
        audit = _LinkAuditParser()
        audit.feed(hardened)
        for u in audit.urls:
            if u.startswith(("data:", "#")):
                continue
            sp = urlsplit(u)
            if sp.scheme or sp.netloc or sp.path.startswith("/"):
                dst_file.unlink(missing_ok=True)
                raise ValueError(f"unsafe URL remained in detached telomere native report: {u}")

        rel_from_tool = f"native_visualization/pages/{dst_name}"
        written_files[rel_from_tool] = sha256_file(dst_file)
        if src.name != "Global.report.html" and src.name.endswith(".report.html"):
            end_key = src.name[: -len(".report.html")]
            end_hrefs[end_key] = rel_from_tool

    global_href = "native_visualization/pages/" + allowed_pages["Global.report.html"]
    manifest_payload = {
        "schema": NATIVE_VIEW_SCHEMA,
        "tool": "degap",
        "status": "available",
        "global_href": global_href,
        "end_hrefs": end_hrefs,
        "files": written_files,
    }
    durable_json(nv_dir / "manifest.json", manifest_payload)
    return {
        "status": "available",
        "global_href": global_href,
        "end_hrefs": end_hrefs,
        "files": written_files,
    }


def load_telomere_native_views(tool_report_dir: Path) -> dict:
    """Load an already-packaged native_visualization directory when re-rendering a batch."""
    manifest_file = Path(tool_report_dir) / "native_visualization" / "manifest.json"
    if not manifest_file.is_file():
        return {"status": "not_generated", "global_href": None, "end_hrefs": {}, "files": {}}
    try:
        data = json.loads(manifest_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"status": "not_generated", "global_href": None, "end_hrefs": {}, "files": {}}
    global_href = data.get("global_href")
    if not isinstance(global_href, str) or not (Path(tool_report_dir) / global_href).is_file():
        return {"status": "not_generated", "global_href": None, "end_hrefs": {}, "files": {}}
    end_hrefs = {
        str(k): str(v)
        for k, v in (data.get("end_hrefs") or {}).items()
        if isinstance(v, str) and (Path(tool_report_dir) / v).is_file()
    }
    return {
        "status": "available",
        "global_href": global_href,
        "end_hrefs": end_hrefs,
        "files": dict(data.get("files") or {}),
    }
