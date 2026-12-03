//! Shared refinement policy contract, canonical UTF-8 JSON hashing, and election helpers.
//!
//! Embeds the language-neutral JSON contract from `server/contracts/refinement-policy.json`
//! so Python, Rust, and JS enforce identical tool ordering, alias canonicalization, and
//! canonical generation hashes.

use std::collections::{BTreeMap, HashSet};
use std::sync::OnceLock;

use anyhow::{Context, Result, bail};
use serde::Deserialize;
use serde_json::Value;
use sha2::{Digest, Sha256};

const CONTRACT_JSON: &str = include_str!("../../../server/contracts/refinement-policy.json");

pub const DEFAULT_POLICY_ID: &str = "locus-priority-v2";
pub const LEGACY_POLICY_ID: &str = "locus-priority-v1";
pub const GENERATION_SCHEMA: &str = "cgat.refinement-generation.v2";

#[derive(Debug, Clone, Deserialize)]
pub struct PolicyContract {
    pub schema: String,
    pub schema_version: u32,
    pub default_policy_id: String,
    pub legacy_policy_id: String,
    pub policies: BTreeMap<String, BTreeMap<String, Vec<String>>>,
    pub aliases: BTreeMap<String, BTreeMap<String, String>>,
    #[serde(default)]
    pub tool_labels: BTreeMap<String, String>,
}

static POLICY: OnceLock<PolicyContract> = OnceLock::new();

pub fn load_policy() -> &'static PolicyContract {
    POLICY.get_or_init(|| {
        let parsed: PolicyContract = serde_json::from_str(CONTRACT_JSON)
            .expect("embedded server/contracts/refinement-policy.json must parse");
        assert_eq!(parsed.schema, "cgat.refinement-policy");
        assert_eq!(parsed.schema_version, 1);
        assert_eq!(parsed.default_policy_id, DEFAULT_POLICY_ID);
        assert!(parsed.policies.contains_key(DEFAULT_POLICY_ID));
        assert!(parsed.policies.contains_key(LEGACY_POLICY_ID));
        parsed
    })
}

pub fn is_known_policy(policy_id: &str) -> bool {
    load_policy().policies.contains_key(policy_id)
}

pub fn family_for_kind(kind: &str) -> Result<&'static str> {
    match kind {
        "gap" => Ok("gap"),
        "tel_left" | "tel_right" | "tel" => Ok("tel"),
        other => bail!("unknown locus kind: {other}"),
    }
}

pub fn policy_order(family: &str, policy_id: &str) -> Result<&'static [String]> {
    if !matches!(family, "gap" | "tel") {
        bail!("unknown refinement family: {family}");
    }
    let policy = load_policy()
        .policies
        .get(policy_id)
        .with_context(|| format!("unknown refinement policy_id: {policy_id}"))?;
    let order = policy
        .get(family)
        .with_context(|| format!("missing tool order for {policy_id}:{family}"))?;
    if order.is_empty() {
        bail!("empty tool order for {policy_id}:{family}");
    }
    Ok(order.as_slice())
}

pub fn canonical_tool(family: &str, name: &str, allow_alias: bool) -> Result<String> {
    if !matches!(family, "gap" | "tel") || name.is_empty() {
        bail!("invalid tool identifier: {family}:{name}");
    }
    if let Some(aliases) = load_policy().aliases.get(family)
        && let Some(canon) = aliases.get(name)
    {
        if !allow_alias {
            bail!("non-canonical tool alias rejected: {name}");
        }
        return Ok(canon.clone());
    }
    Ok(name.to_owned())
}

pub fn validate_tool_list(
    family: &str,
    tools: &[String],
    policy_id: &str,
    allow_alias: bool,
    require_order: bool,
) -> Result<Vec<String>> {
    if tools.is_empty() {
        bail!("empty tool selection for {family}");
    }
    let order = policy_order(family, policy_id)?;
    let allowed: HashSet<&str> = order.iter().map(String::as_str).collect();
    let mut normalized = Vec::with_capacity(tools.len());
    let mut seen = HashSet::with_capacity(tools.len());
    for raw in tools {
        let canon = canonical_tool(family, raw, allow_alias)?;
        if !allowed.contains(canon.as_str()) {
            bail!("tool '{raw}' is not allowed for {family} under {policy_id}");
        }
        if !seen.insert(canon.clone()) {
            bail!("duplicate or aliased tool '{raw}' in {family} election");
        }
        normalized.push(canon);
    }
    let expected: Vec<String> = order
        .iter()
        .filter(|tool| seen.contains(tool.as_str()))
        .cloned()
        .collect();
    if require_order && normalized != expected {
        bail!("tools {tools:?} do not follow {policy_id} order for {family}");
    }
    Ok(if require_order { expected } else { normalized })
}

fn write_canonical_value(out: &mut Vec<u8>, value: &Value, allow_floats: bool) -> Result<()> {
    match value {
        Value::Null => out.extend_from_slice(b"null"),
        Value::Bool(true) => out.extend_from_slice(b"true"),
        Value::Bool(false) => out.extend_from_slice(b"false"),
        Value::Number(num) => {
            if let Some(i) = num.as_i64() {
                out.extend_from_slice(i.to_string().as_bytes());
            } else if let Some(u) = num.as_u64() {
                out.extend_from_slice(u.to_string().as_bytes());
            } else if let Some(f) = num.as_f64() {
                if !allow_floats {
                    bail!("floating-point values are forbidden in canonical identity descriptors");
                }
                if !f.is_finite() {
                    bail!("NaN or infinite float forbidden in canonical JSON");
                }
                out.extend_from_slice(serde_json::to_string(num)?.as_bytes());
            } else {
                bail!("unsupported JSON number in canonical serializer");
            }
        }
        Value::String(s) => {
            // serde_json preserves raw UTF-8 (unescaped non-ASCII) and escapes only JSON control/quote/backslash.
            out.extend_from_slice(serde_json::to_string(s)?.as_bytes());
        }
        Value::Array(items) => {
            out.push(b'[');
            for (idx, item) in items.iter().enumerate() {
                if idx > 0 {
                    out.push(b',');
                }
                write_canonical_value(out, item, allow_floats)?;
            }
            out.push(b']');
        }
        Value::Object(map) => {
            out.push(b'{');
            let sorted: BTreeMap<&str, &Value> = map.iter().map(|(k, v)| (k.as_str(), v)).collect();
            for (idx, (k, v)) in sorted.into_iter().enumerate() {
                if idx > 0 {
                    out.push(b',');
                }
                out.extend_from_slice(serde_json::to_string(k)?.as_bytes());
                out.push(b':');
                write_canonical_value(out, v, allow_floats)?;
            }
            out.push(b'}');
        }
    }
    Ok(())
}

/// Serialize to canonical UTF-8 JSON: sorted object keys, no whitespace, unescaped UTF-8.
pub fn canonical_utf8_json(value: &Value, allow_floats: bool) -> Result<Vec<u8>> {
    let mut out = Vec::new();
    write_canonical_value(&mut out, value, allow_floats)?;
    Ok(out)
}

pub fn canonical_sha256(value: &Value, allow_floats: bool) -> Result<String> {
    let bytes = canonical_utf8_json(value, allow_floats)?;
    Ok(format!("{:x}", Sha256::digest(&bytes)))
}

pub fn generation_id(descriptor: &Value) -> Result<String> {
    if descriptor.get("schema").and_then(Value::as_str) != Some(GENERATION_SCHEMA) {
        bail!("descriptor is not {GENERATION_SCHEMA}");
    }
    let policy_id = descriptor
        .get("policy_id")
        .and_then(Value::as_str)
        .context("missing descriptor policy_id")?;
    if !is_known_policy(policy_id) {
        bail!("unsupported generation policy_id: {policy_id}");
    }
    canonical_sha256(descriptor, false)
}

pub fn is_candidate_eligible(family: &str, candidate: &Value) -> Result<bool> {
    if !candidate.is_object() {
        return Ok(false);
    }
    match family {
        "gap" => Ok(
            candidate.get("status").and_then(Value::as_str) == Some("closed")
                && candidate
                    .get("eligible")
                    .and_then(Value::as_bool)
                    .unwrap_or(true),
        ),
        "tel" => {
            if let Some(flag) = candidate.get("eligible").and_then(Value::as_bool) {
                return Ok(flag);
            }
            Ok(
                candidate.get("status").and_then(Value::as_str) == Some("extended")
                    || (candidate.get("decision").and_then(Value::as_str) == Some("accepted")
                        && candidate.get("reason").and_then(Value::as_str)
                            == Some("verified_terminal_addition")
                        && candidate
                            .get("accepted_delta_bp")
                            .and_then(Value::as_i64)
                            .is_some_and(|n| n > 0)),
            )
        }
        other => bail!("unknown family: {other}"),
    }
}

/// Presence first, then fixed tool priority among eligible candidates.
pub fn select_winner(
    family: &str,
    candidates_by_tool: &BTreeMap<String, Value>,
    enabled_tools: Option<&HashSet<String>>,
    policy_id: &str,
) -> Result<Option<String>> {
    let order = policy_order(family, policy_id)?;
    let mut canonicalized = BTreeMap::<String, &Value>::new();
    for (raw_tool, cand) in candidates_by_tool {
        let canon = canonical_tool(family, raw_tool, true)?;
        if canonicalized.insert(canon.clone(), cand).is_some() {
            bail!("conflicting alias/canonical candidate for {family}:{canon}");
        }
    }
    for tool in order {
        if let Some(enabled) = enabled_tools
            && !enabled.contains(tool)
        {
            continue;
        }
        if let Some(cand) = canonicalized.get(tool)
            && is_candidate_eligible(family, cand)?
        {
            return Ok(Some(tool.clone()));
        }
    }
    Ok(None)
}

#[cfg(test)]
mod tests {
    use super::*;

    const VECTORS_JSON: &str = include_str!(
        "../../../server/tests/fixtures/unified_refinement/canonical_generation_vectors.json"
    );
    const INVALID_JSON: &str =
        include_str!("../../../server/tests/fixtures/unified_refinement/invalid_fixtures.json");

    #[test]
    fn canonical_vectors_and_non_ascii_match_python_exact_bytes() -> Result<()> {
        let vectors: Value = serde_json::from_str(VECTORS_JSON)?;
        let uni = &vectors["unicode_canonical"];
        let encoded = canonical_utf8_json(&uni["input"], false)?;
        assert_eq!(
            std::str::from_utf8(&encoded)?,
            uni["canonical_utf8"].as_str().unwrap()
        );
        assert_eq!(
            canonical_sha256(&uni["input"], false)?,
            uni["sha256"].as_str().unwrap()
        );

        for case in vectors["auto_descriptors"].as_array().unwrap() {
            let desc = &case["descriptor"];
            let raw = canonical_utf8_json(desc, false)?;
            assert_eq!(
                raw.len() as u64,
                case["canonical_len_bytes"].as_u64().unwrap(),
                "{}",
                case["name"]
            );
            assert_eq!(
                generation_id(desc)?,
                case["generation"].as_str().unwrap(),
                "{}",
                case["name"]
            );
        }

        for case in vectors["priority_elections"].as_array().unwrap() {
            let cands: BTreeMap<String, Value> =
                serde_json::from_value(case["candidates"].clone())?;
            let winner = select_winner(
                case["family"].as_str().unwrap(),
                &cands,
                None,
                case["policy_id"].as_str().unwrap(),
            )?;
            assert_eq!(
                winner.as_deref(),
                case["expected_winner"].as_str(),
                "{}",
                case["name"]
            );
        }
        Ok(())
    }

    #[test]
    fn invalid_fixtures_fail_closed() -> Result<()> {
        let invalid: Value = serde_json::from_str(INVALID_JSON)?;
        for case in invalid["cases"].as_array().unwrap() {
            let name = case["name"].as_str().unwrap();
            match case["kind"].as_str().unwrap() {
                "policy_order" => {
                    assert!(
                        policy_order(
                            case["family"].as_str().unwrap(),
                            case["policy_id"].as_str().unwrap()
                        )
                        .is_err(),
                        "{name}"
                    );
                }
                "validate_tool_list" => {
                    let tools: Vec<String> = serde_json::from_value(case["tools"].clone())?;
                    assert!(
                        validate_tool_list(
                            case["family"].as_str().unwrap(),
                            &tools,
                            case["policy_id"].as_str().unwrap_or(DEFAULT_POLICY_ID),
                            case["allow_alias"].as_bool().unwrap_or(false),
                            true,
                        )
                        .is_err(),
                        "{name}"
                    );
                }
                "canonical_json" => {
                    assert!(
                        canonical_utf8_json(&case["value"], false).is_err(),
                        "{name}"
                    );
                }
                "generation_id" => {
                    assert!(generation_id(&case["descriptor"]).is_err(), "{name}");
                }
                "select_winner" => {
                    let cands: BTreeMap<String, Value> =
                        serde_json::from_value(case["candidates"].clone())?;
                    assert!(
                        select_winner(
                            case["family"].as_str().unwrap(),
                            &cands,
                            None,
                            DEFAULT_POLICY_ID
                        )
                        .is_err(),
                        "{name}"
                    );
                }
                other => panic!("unhandled invalid fixture kind: {other}"),
            }
        }
        Ok(())
    }
}
