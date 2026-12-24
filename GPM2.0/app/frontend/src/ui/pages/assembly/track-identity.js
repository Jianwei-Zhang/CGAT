const escape = value => String(value ?? "").replaceAll("&", "&amp;").replaceAll('"', "&quot;").replaceAll("<", "&lt;").replaceAll(">", "&gt;");

const DEFAULT_ROLE_TOOLTIPS = Object.freeze({
  primary: "Primary",
  support: "Auxiliary",
  ref: "Reference",
});

export function resolveTrackRoleTooltips(trackControls = null) {
  return {
    primary: String(trackControls?.roleMarkerPrimary || DEFAULT_ROLE_TOOLTIPS.primary),
    support: String(trackControls?.roleMarkerSupport || DEFAULT_ROLE_TOOLTIPS.support),
    ref: String(trackControls?.roleMarkerReference || DEFAULT_ROLE_TOOLTIPS.ref),
  };
}

// Only remove decoration supplied by the compact-label templates. Names are
// escaped as text, and the role gets its own non-shrinking static flex item.
export function renderTrackIdentity(label, role, { nameClass = "", nameAttrs = "", between = "", roleTooltips = null } = {}) {
  const marker = { primary: "P", support: "A", ref: "R" }[role];
  let name = String(label ?? "");
  if (marker && role !== "ref") {
    const suffix = ` [${marker}]`;
    if (name.endsWith(suffix)) name = name.slice(0, -suffix.length);
    else if (name === `[${marker}]`) name = "";
  }
  const extraClass = String(nameClass || "").trim();
  const extraAttrs = String(nameAttrs || "").trim();
  const tooltipMap = roleTooltips || DEFAULT_ROLE_TOOLTIPS;
  const roleTooltip = marker ? String(tooltipMap[role] || DEFAULT_ROLE_TOOLTIPS[role] || "").trim() : "";
  const markerMarkup = marker
    ? (roleTooltip
      ? `<span class="assembly-track-role-marker" data-app-tooltip="${escape(roleTooltip)}" aria-label="${escape(roleTooltip)}">[${marker}]</span>`
      : `<span class="assembly-track-role-marker" aria-hidden="true">[${marker}]</span>`)
    : "";
  return `<span class="assembly-track-label-name${extraClass ? ` ${extraClass}` : ""}"${extraAttrs ? ` ${extraAttrs}` : ""}>${escape(name)}</span>`
    + String(between || "")
    + markerMarkup;
}
