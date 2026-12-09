use std::collections::BTreeMap;
use std::io::Write;

use anyhow::{Context, Result, anyhow, bail};
#[cfg(test)]
use serde_json::Value;

const MAX_JSON_DEPTH: usize = 128;

enum CanonicalJson<'a> {
    Null,
    Bool(bool),
    Integer(&'a str),
    Float(f64),
    String(String),
    Array(Vec<CanonicalJson<'a>>),
    Object(BTreeMap<String, CanonicalJson<'a>>),
}

/// Canonicalize raw JSON text using the exact serialization contract of Python's
/// `json.dumps(obj, sort_keys=True, separators=(",", ":"))` (default `ensure_ascii=True`).
///
/// Crucially, floats are parsed from the raw JSON token using Rust's exact `str::parse::<f64>()`
/// (Eisel-Lemire + arbitrary-precision fallback), avoiding `serde_json`'s default 1-ULP float
/// parsing drift when `float_roundtrip` is disabled (e.g. `20/22 = 0.9090909090909091` parsed as
/// `0.9090909090909092`).
pub(super) fn canonical_python_json_from_raw(raw: &str) -> Result<Vec<u8>> {
    let mut parser = RawJsonParser::new(raw);
    let value = parser.parse_value(0)?;
    parser.skip_ws();
    if !parser.is_eof() {
        bail!("trailing characters in JSON document");
    }
    let mut out = Vec::with_capacity(raw.len());
    encode_canonical_json(&value, &mut out)?;
    Ok(out)
}

/// Canonicalize an already-parsed `serde_json::Value` using the same Python `json.dumps`
/// contract (`sort_keys=True`, `separators=(",", ":")`, `ensure_ascii=True`).
#[cfg(test)]
pub(super) fn canonical_python_json_from_value(value: &Value) -> Result<Vec<u8>> {
    let mut out = Vec::new();
    encode_serde_value(value, &mut out)?;
    Ok(out)
}

fn encode_canonical_json(value: &CanonicalJson<'_>, out: &mut Vec<u8>) -> Result<()> {
    match value {
        CanonicalJson::Null => out.extend_from_slice(b"null"),
        CanonicalJson::Bool(true) => out.extend_from_slice(b"true"),
        CanonicalJson::Bool(false) => out.extend_from_slice(b"false"),
        CanonicalJson::Integer(raw) => {
            if *raw == "-0" {
                out.push(b'0');
            } else {
                out.extend_from_slice(raw.as_bytes());
            }
        }
        CanonicalJson::Float(f) => write_python_f64(out, *f)?,
        CanonicalJson::String(s) => write_python_string(out, s),
        CanonicalJson::Array(items) => {
            out.push(b'[');
            for (index, item) in items.iter().enumerate() {
                if index > 0 {
                    out.push(b',');
                }
                encode_canonical_json(item, out)?;
            }
            out.push(b']');
        }
        CanonicalJson::Object(entries) => {
            out.push(b'{');
            for (index, (key, val)) in entries.iter().enumerate() {
                if index > 0 {
                    out.push(b',');
                }
                write_python_string(out, key);
                out.push(b':');
                encode_canonical_json(val, out)?;
            }
            out.push(b'}');
        }
    }
    Ok(())
}

#[cfg(test)]
fn encode_serde_value(value: &Value, out: &mut Vec<u8>) -> Result<()> {
    match value {
        Value::Null => out.extend_from_slice(b"null"),
        Value::Bool(true) => out.extend_from_slice(b"true"),
        Value::Bool(false) => out.extend_from_slice(b"false"),
        Value::Number(number) => {
            if let Some(i) = number.as_i64() {
                write!(out, "{i}").unwrap();
            } else if let Some(u) = number.as_u64() {
                write!(out, "{u}").unwrap();
            } else if let Some(f) = number.as_f64() {
                write_python_f64(out, f)?;
            } else {
                bail!("unsupported JSON number: {number}");
            }
        }
        Value::String(s) => write_python_string(out, s),
        Value::Array(items) => {
            out.push(b'[');
            for (index, item) in items.iter().enumerate() {
                if index > 0 {
                    out.push(b',');
                }
                encode_serde_value(item, out)?;
            }
            out.push(b']');
        }
        Value::Object(map) => {
            // Sort explicitly so key order stays deterministic even if another crate enables
            // `serde_json/preserve_order`.
            let sorted: BTreeMap<&str, &Value> = map.iter().map(|(k, v)| (k.as_str(), v)).collect();
            out.push(b'{');
            for (index, (key, val)) in sorted.into_iter().enumerate() {
                if index > 0 {
                    out.push(b',');
                }
                write_python_string(out, key);
                out.push(b':');
                encode_serde_value(val, out)?;
            }
            out.push(b'}');
        }
    }
    Ok(())
}

fn write_python_string(out: &mut Vec<u8>, value: &str) {
    out.push(b'"');
    for ch in value.chars() {
        match ch {
            '"' => out.extend_from_slice(b"\\\""),
            '\\' => out.extend_from_slice(b"\\\\"),
            '\u{0008}' => out.extend_from_slice(b"\\b"),
            '\u{000c}' => out.extend_from_slice(b"\\f"),
            '\n' => out.extend_from_slice(b"\\n"),
            '\r' => out.extend_from_slice(b"\\r"),
            '\t' => out.extend_from_slice(b"\\t"),
            c if (c as u32) < 0x20 => {
                write!(out, "\\u{:04x}", c as u32).unwrap();
            }
            c if (c as u32) <= 0x7e => {
                out.push(c as u8);
            }
            c => {
                let mut buf = [0u16; 2];
                for unit in c.encode_utf16(&mut buf) {
                    write!(out, "\\u{unit:04x}").unwrap();
                }
            }
        }
    }
    out.push(b'"');
}

/// Format an `f64` identically to CPython's `json.dumps(float)` (`PyOS_double_to_string(..., 'r')`).
///
/// Uses `serde_json::to_string(&abs)` (which delegates to `zmij` / shortest round-trip decimal
/// with IEEE-754 round-half-to-even tie-breaking, matching CPython's David Gay `dtoa` — unlike
/// Rust's `format!("{:e}")` which breaks exact halfway ties such as `2^-25` away from zero) and
/// then applies CPython's fixed-vs-scientific notation thresholds (`1e-4 <= |x| < 1e16`) and
/// two-digit signed exponent formatting (`e+XX` / `e-XX`).
fn write_python_f64(out: &mut Vec<u8>, value: f64) -> Result<()> {
    if !value.is_finite() {
        bail!("non-finite float in canonical JSON");
    }
    if value == 0.0 {
        if value.is_sign_negative() {
            out.extend_from_slice(b"-0.0");
        } else {
            out.extend_from_slice(b"0.0");
        }
        return Ok(());
    }
    if value.is_sign_negative() {
        out.push(b'-');
    }
    let abs = value.abs();
    let shortest = serde_json::to_string(&abs)?;
    let (digits, exp) = split_shortest_decimal(&shortest)?;
    let decpt = exp + 1;

    if !(-4..16).contains(&exp) {
        out.push(digits.as_bytes()[0]);
        if digits.len() > 1 {
            out.push(b'.');
            out.extend_from_slice(&digits.as_bytes()[1..]);
        }
        let sign = if exp >= 0 { '+' } else { '-' };
        write!(out, "e{sign}{:02}", exp.unsigned_abs()).unwrap();
    } else if decpt <= 0 {
        out.extend_from_slice(b"0.");
        for _ in 0..(-decpt) {
            out.push(b'0');
        }
        out.extend_from_slice(digits.as_bytes());
    } else if (decpt as usize) < digits.len() {
        let split = decpt as usize;
        out.extend_from_slice(&digits.as_bytes()[..split]);
        out.push(b'.');
        out.extend_from_slice(&digits.as_bytes()[split..]);
    } else {
        out.extend_from_slice(digits.as_bytes());
        for _ in 0..((decpt as usize) - digits.len()) {
            out.push(b'0');
        }
        out.extend_from_slice(b".0");
    }
    Ok(())
}

/// Decompose a positive decimal float string (e.g. `"0.0001"`, `"95.0"`, `"2.9802322387695312e-8"`)
/// into `(significant_digits, exp10)` such that `value = d0.d1... * 10^exp10`, with no leading or
/// trailing zeroes in `significant_digits`.
fn split_shortest_decimal(text: &str) -> Result<(String, i32)> {
    let (mantissa, raw_exp) = match text.split_once(['e', 'E']) {
        Some((m, e)) => (m, e.parse::<i32>().context("invalid float exponent")?),
        None => (text, 0),
    };
    let (int_part, frac_part) = match mantissa.split_once('.') {
        Some((i, f)) => (i, f),
        None => (mantissa, ""),
    };
    let mut all_digits = String::with_capacity(int_part.len() + frac_part.len());
    all_digits.push_str(int_part);
    all_digits.push_str(frac_part);
    let first_nonzero = all_digits
        .bytes()
        .position(|b| b != b'0')
        .ok_or_else(|| anyhow!("unexpected zero mantissa in '{text}'"))?;
    let last_nonzero = all_digits
        .bytes()
        .rposition(|b| b != b'0')
        .ok_or_else(|| anyhow!("unexpected zero mantissa in '{text}'"))?;
    let exp = raw_exp + (int_part.len() as i32) - (first_nonzero as i32) - 1;
    Ok((all_digits[first_nonzero..=last_nonzero].to_string(), exp))
}

struct RawJsonParser<'a> {
    src: &'a str,
    bytes: &'a [u8],
    pos: usize,
}

impl<'a> RawJsonParser<'a> {
    fn new(src: &'a str) -> Self {
        Self {
            src,
            bytes: src.as_bytes(),
            pos: 0,
        }
    }

    fn is_eof(&self) -> bool {
        self.pos >= self.bytes.len()
    }

    fn peek(&self) -> Option<u8> {
        self.bytes.get(self.pos).copied()
    }

    fn skip_ws(&mut self) {
        while let Some(b) = self.peek() {
            if matches!(b, b' ' | b'\t' | b'\n' | b'\r') {
                self.pos += 1;
            } else {
                break;
            }
        }
    }

    fn expect_bytes(&mut self, expected: &[u8]) -> Result<()> {
        if self.bytes.get(self.pos..self.pos + expected.len()) == Some(expected) {
            self.pos += expected.len();
            Ok(())
        } else {
            bail!("unexpected token at byte {}", self.pos);
        }
    }

    fn parse_value(&mut self, depth: usize) -> Result<CanonicalJson<'a>> {
        if depth > MAX_JSON_DEPTH {
            bail!("JSON nesting depth exceeds {MAX_JSON_DEPTH}");
        }
        self.skip_ws();
        let Some(b) = self.peek() else {
            bail!("unexpected end of JSON input");
        };
        match b {
            b'n' => {
                self.expect_bytes(b"null")?;
                Ok(CanonicalJson::Null)
            }
            b't' => {
                self.expect_bytes(b"true")?;
                Ok(CanonicalJson::Bool(true))
            }
            b'f' => {
                self.expect_bytes(b"false")?;
                Ok(CanonicalJson::Bool(false))
            }
            b'"' => Ok(CanonicalJson::String(self.parse_string()?)),
            b'[' => self.parse_array(depth + 1),
            b'{' => self.parse_object(depth + 1),
            b'-' | b'0'..=b'9' => self.parse_number(),
            _ => bail!("unexpected byte 0x{b:02x} at byte {}", self.pos),
        }
    }

    fn parse_array(&mut self, depth: usize) -> Result<CanonicalJson<'a>> {
        self.pos += 1; // '['
        let mut items = Vec::new();
        self.skip_ws();
        if self.peek() == Some(b']') {
            self.pos += 1;
            return Ok(CanonicalJson::Array(items));
        }
        loop {
            items.push(self.parse_value(depth)?);
            self.skip_ws();
            match self.peek() {
                Some(b',') => self.pos += 1,
                Some(b']') => {
                    self.pos += 1;
                    return Ok(CanonicalJson::Array(items));
                }
                _ => bail!("expected ',' or ']' in JSON array at byte {}", self.pos),
            }
        }
    }

    fn parse_object(&mut self, depth: usize) -> Result<CanonicalJson<'a>> {
        self.pos += 1; // '{'
        let mut map = BTreeMap::new();
        self.skip_ws();
        if self.peek() == Some(b'}') {
            self.pos += 1;
            return Ok(CanonicalJson::Object(map));
        }
        loop {
            self.skip_ws();
            if self.peek() != Some(b'"') {
                bail!("expected object key string at byte {}", self.pos);
            }
            let key = self.parse_string()?;
            self.skip_ws();
            if self.peek() != Some(b':') {
                bail!("expected ':' after object key at byte {}", self.pos);
            }
            self.pos += 1;
            let value = self.parse_value(depth)?;
            map.insert(key, value);
            self.skip_ws();
            match self.peek() {
                Some(b',') => self.pos += 1,
                Some(b'}') => {
                    self.pos += 1;
                    return Ok(CanonicalJson::Object(map));
                }
                _ => bail!("expected ',' or '}}' in JSON object at byte {}", self.pos),
            }
        }
    }

    fn parse_string(&mut self) -> Result<String> {
        self.pos += 1; // opening '"'
        let mut out = String::new();
        let mut chunk_start = self.pos;
        while let Some(b) = self.peek() {
            match b {
                b'"' => {
                    out.push_str(&self.src[chunk_start..self.pos]);
                    self.pos += 1;
                    return Ok(out);
                }
                b'\\' => {
                    out.push_str(&self.src[chunk_start..self.pos]);
                    self.pos += 1;
                    let esc = self.peek().ok_or_else(|| {
                        anyhow!("unterminated string escape at byte {}", self.pos)
                    })?;
                    self.pos += 1;
                    match esc {
                        b'"' => out.push('"'),
                        b'\\' => out.push('\\'),
                        b'/' => out.push('/'),
                        b'b' => out.push('\u{0008}'),
                        b'f' => out.push('\u{000c}'),
                        b'n' => out.push('\n'),
                        b'r' => out.push('\r'),
                        b't' => out.push('\t'),
                        b'u' => {
                            let code = self.parse_hex4()?;
                            let ch = if (0xD800..=0xDBFF).contains(&code) {
                                self.expect_bytes(b"\\u")
                                    .context("unpaired high surrogate in JSON string")?;
                                let low = self.parse_hex4()?;
                                if !(0xDC00..=0xDFFF).contains(&low) {
                                    bail!("invalid low surrogate 0x{low:04x} in JSON string");
                                }
                                let scalar = 0x10000
                                    + (((code as u32 - 0xD800) << 10) | (low as u32 - 0xDC00));
                                char::from_u32(scalar)
                                    .ok_or_else(|| anyhow!("invalid surrogate scalar"))?
                            } else if (0xDC00..=0xDFFF).contains(&code) {
                                bail!("unpaired low surrogate 0x{code:04x} in JSON string");
                            } else {
                                char::from_u32(code as u32)
                                    .ok_or_else(|| anyhow!("invalid unicode escape"))?
                            };
                            out.push(ch);
                        }
                        _ => bail!("invalid JSON string escape '\\{}'", esc as char),
                    }
                    chunk_start = self.pos;
                }
                0x00..=0x1f => {
                    bail!("unescaped control character 0x{b:02x} in JSON string");
                }
                _ => {
                    self.pos += 1;
                }
            }
        }
        bail!("unterminated JSON string")
    }

    fn parse_hex4(&mut self) -> Result<u16> {
        let Some(slice) = self.src.get(self.pos..self.pos + 4) else {
            bail!("truncated \\uXXXX escape at byte {}", self.pos);
        };
        if !slice.bytes().all(|b| b.is_ascii_hexdigit()) {
            bail!("invalid \\uXXXX hex digits '{slice}' at byte {}", self.pos);
        }
        self.pos += 4;
        u16::from_str_radix(slice, 16).context("failed to decode \\uXXXX escape")
    }

    fn parse_number(&mut self) -> Result<CanonicalJson<'a>> {
        let start = self.pos;
        if self.peek() == Some(b'-') {
            self.pos += 1;
        }
        match self.peek() {
            Some(b'0') => {
                self.pos += 1;
            }
            Some(b'1'..=b'9') => {
                self.pos += 1;
                while matches!(self.peek(), Some(b'0'..=b'9')) {
                    self.pos += 1;
                }
            }
            _ => bail!("invalid JSON number at byte {start}"),
        }
        let mut is_float = false;
        if self.peek() == Some(b'.') {
            is_float = true;
            self.pos += 1;
            if !matches!(self.peek(), Some(b'0'..=b'9')) {
                bail!("invalid fractional JSON number at byte {start}");
            }
            while matches!(self.peek(), Some(b'0'..=b'9')) {
                self.pos += 1;
            }
        }
        if matches!(self.peek(), Some(b'e' | b'E')) {
            is_float = true;
            self.pos += 1;
            if matches!(self.peek(), Some(b'+' | b'-')) {
                self.pos += 1;
            }
            if !matches!(self.peek(), Some(b'0'..=b'9')) {
                bail!("invalid exponent in JSON number at byte {start}");
            }
            while matches!(self.peek(), Some(b'0'..=b'9')) {
                self.pos += 1;
            }
        }
        let token = &self.src[start..self.pos];
        if is_float {
            let value: f64 = token
                .parse()
                .with_context(|| format!("invalid JSON float '{token}'"))?;
            if !value.is_finite() {
                bail!("non-finite JSON float '{token}'");
            }
            Ok(CanonicalJson::Float(value))
        } else {
            Ok(CanonicalJson::Integer(token))
        }
    }
}
