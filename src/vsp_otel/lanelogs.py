# SPDX-License-Identifier: Apache-2.0
# © 2026 SZL Holdings — CTO seat
# Doctrine v11 LOCKED — 749 declarations / 14 unique axioms / 163 sorries
# Λ = Conjecture 1 (NEVER a theorem)
"""Layered lanelogs for vsp-otel: calibration -> generation eval -> infra trace.

Additive migration of the layered-LLM-observability leader row (arXiv
2604.26152; MLflow LLM observability pipelines; OTel LLM traces) into the
estate's operational OTel layer. vsp-otel emits verifiable span provenance;
this module gives those lanes the same layered evidence discipline already
landed in szl-warehouse (``lanelogs/1.0``) and agents-studio, plus the OTel
attribute bridge an operational telemetry package owes:

  * layered records: every value carries a status label
    MEASURED / REPORTED / MODELED / UNKNOWN, a UTC ``observed_at``
    timestamp, and a source. No exceptions.
  * fail-closed: unknown layer, missing keys, wrong types, non-UTC
    timestamps, non-finite numbers, credential-shaped strings, duplicate
    JSON keys, and size overflow are REFUSED, never coerced.
  * deterministic: the same record serializes to the same bytes, every time.
  * tamper-evident: sha256-chained JSONL with gapless per-log ``seq``,
    ``log_id`` binding, and an external ``head_anchor`` triple
    (log_id, seq, entry_sha256) for publication outside the log.
  * OTel-bridgeable: ``render_lanelog_otel_attributes`` turns one written
    chain entry into flat string span attributes, so a lanelog entry can
    travel on the same OTLP wire as the VSP spans it corroborates; records
    may carry an optional ``span_id`` linking a layer entry to the VSP span
    that observed it.

This module touches no existing behavior: no exporter, processor, or
middleware code is modified, and it performs no network calls, no LLM
invocation, and no redaction (credential-shaped content is refused at the
door; it never enters a lane log).
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from typing import Any, Dict, List

SCHEMA_VERSION = "lanelogs/1.0"
LAYERS = ("calibration", "generation_eval", "infra_trace")
STATUS_LABELS = ("MEASURED", "REPORTED", "MODELED", "UNKNOWN")
DECISIONS = ("admit", "quarantine", "defer", "hold")
OUTCOMES = ("ok", "error")
MAX_FIELD_CHARS = 2048

# OTel attribute namespace for the bridge renderer.
OTEL_ATTR_PREFIX = "vsp.lanelog"

# Fields shared by every layer (beyond the common envelope).
_LAYER_FIELDS: Dict[str, Dict[str, type]] = {
    "calibration": {"metric": str, "value": float, "n": int, "method": str},
    "generation_eval": {"eval_name": str, "score": float, "n": int, "decision": str},
    "infra_trace": {"component": str, "event": str, "outcome": str},
}
_OPTIONAL_FIELDS: Dict[str, Dict[str, type]] = {
    "calibration": {"ci95_pm": float},
    "generation_eval": {"reason": str},
    "infra_trace": {"duration_ms": int, "detail": str},
}
# vsp extension: any layer may link its entry to the VSP span that observed it.
_COMMON_OPTIONAL_FIELDS: Dict[str, type] = {"span_id": str}

# Credential-shaped fragments refused in ANY string value (fail-closed scrub).
_FORBIDDEN_FRAGMENTS = (
    "token", "password", "passwd", "secret", "bearer ", "authorization:", "api_key",
    "apikey", "-----begin",
)

GENESIS = "0" * 64


def _refuse_credential_shapes(record: Dict[str, Any]) -> None:
    for key, value in record.items():
        if isinstance(value, str):
            if len(value) > MAX_FIELD_CHARS:
                raise ValueError(
                    f"field {key!r} exceeds {MAX_FIELD_CHARS} chars; "
                    f"lane log fields are size-bounded"
                )
            lowered = value.lower()
            for fragment in _FORBIDDEN_FRAGMENTS:
                if fragment in lowered:
                    raise ValueError(
                        f"credential-shaped string refused in field {key!r} "
                        f"(fragment {fragment!r}); lane logs never carry credentials"
                    )


def _check_types(record: Dict[str, Any], fields: Dict[str, type], layer: str) -> None:
    for key, expected in fields.items():
        value = record[key]
        if expected is float and isinstance(value, bool):
            raise ValueError(f"field {key!r} of layer {layer!r} must be float, got bool")
        if not isinstance(value, expected):
            raise ValueError(
                f"field {key!r} of layer {layer!r} must be {expected.__name__}, "
                f"got {type(value).__name__}"
            )


def _check_semantics(record: Dict[str, Any], layer: str) -> None:
    """Semantic (not just syntactic) invariants. Fail-closed."""
    for numeric_key in ("value", "score", "ci95_pm"):
        if numeric_key in record and not math.isfinite(record[numeric_key]):
            raise ValueError(f"field {numeric_key!r} must be a finite number (NaN/inf refused)")
    if "n" in record and record["n"] < 1:
        raise ValueError(f"field 'n' of layer {layer!r} must be >= 1, got {record['n']}")
    if "ci95_pm" in record and record["ci95_pm"] < 0:
        raise ValueError("field 'ci95_pm' must be >= 0")
    if "duration_ms" in record and record["duration_ms"] < 0:
        raise ValueError("field 'duration_ms' must be >= 0")
    if "decision" in record and record["decision"] not in DECISIONS:
        raise ValueError(f"decision must be one of {DECISIONS}, got {record['decision']!r}")
    if "outcome" in record and record["outcome"] not in OUTCOMES:
        raise ValueError(f"outcome must be one of {OUTCOMES}, got {record['outcome']!r}")
    if "span_id" in record and not record["span_id"]:
        raise ValueError("field 'span_id' must be a non-empty string when present")


def _no_duplicates(pairs: List[Any]) -> Dict[str, Any]:
    seen: Dict[str, Any] = {}
    for key, value in pairs:
        if key in seen:
            raise ValueError(f"duplicate JSON key {key!r} refused")
        seen[key] = value
    return seen


def _no_constants(const: str) -> Any:
    raise ValueError(f"non-finite JSON constant {const!r} refused")


def strict_loads(line: bytes) -> Dict[str, Any]:
    """Parse one chain line: duplicate keys and NaN/Infinity are refused."""
    return json.loads(
        line.decode("ascii"),
        object_pairs_hook=_no_duplicates,
        parse_constant=_no_constants,
    )


def validate(record: Dict[str, Any]) -> Dict[str, Any]:
    """Validate and normalize one lane log record. Fail-closed: raises ValueError."""
    if not isinstance(record, dict):
        raise ValueError("record must be a dict")
    layer = record.get("layer")
    if layer not in LAYERS:
        raise ValueError(f"layer must be one of {LAYERS}, got {layer!r}")
    envelope = {
        "schema_version": record.get("schema_version"),
        "lane_id": record.get("lane_id"),
        "layer": layer,
        "status_label": record.get("status_label"),
        "observed_at": record.get("observed_at"),
        "source": record.get("source"),
    }
    if envelope["schema_version"] != SCHEMA_VERSION:
        raise ValueError(f"schema_version must be {SCHEMA_VERSION!r}, got {envelope['schema_version']!r}")
    if not isinstance(envelope["lane_id"], str) or not envelope["lane_id"]:
        raise ValueError("lane_id must be a non-empty string")
    if envelope["status_label"] not in STATUS_LABELS:
        raise ValueError(f"status_label must be one of {STATUS_LABELS}, got {envelope['status_label']!r}")
    observed = envelope["observed_at"]
    if not isinstance(observed, str) or not (observed.endswith("Z") and "T" in observed):
        raise ValueError(f"observed_at must be a UTC ISO-8601 string ending in Z, got {observed!r}")
    if not isinstance(envelope["source"], str) or not envelope["source"]:
        raise ValueError("source must be a non-empty string")

    out: Dict[str, Any] = dict(envelope)
    required = _LAYER_FIELDS[layer]
    optional = _OPTIONAL_FIELDS[layer]
    for key in required:
        if key not in record:
            raise ValueError(f"layer {layer!r} requires field {key!r} (missing)")
    _check_types(record, required, layer)
    for key, expected in optional.items():
        if key in record:
            _check_types({key: record[key]}, {key: expected}, layer)
            out[key] = record[key]
    for key in required:
        out[key] = record[key]
    for key, expected in _COMMON_OPTIONAL_FIELDS.items():
        if key in record:
            _check_types({key: record[key]}, {key: expected}, layer)
            out[key] = record[key]
    _check_semantics(out, layer)
    _refuse_credential_shapes(out)
    return out


def canonical(record: Dict[str, Any]) -> bytes:
    """Deterministic canonical serialization (same record, same bytes)."""
    return json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def entry_sha256(record: Dict[str, Any]) -> str:
    """Hash of the canonical record without entry_sha256 itself."""
    inner = {k: v for k, v in record.items() if k != "entry_sha256"}
    return hashlib.sha256(canonical(inner)).hexdigest()


def write_event(path: str, record: Dict[str, Any]) -> Dict[str, Any]:
    """Validate, chain onto the current tail, and append one JSONL event.

    Returns the full record as written (with prev_sha256 + entry_sha256).
    Fail-closed: any validation error propagates and NOTHING is written.
    Single-writer contract: the tail is re-verified before every append, so
    a broken or foreign log is never extended.
    """
    clean = validate(record)
    log_id = os.path.basename(path)
    prev = GENESIS
    seq = 1
    if os.path.exists(path) and os.path.getsize(path) > 0:
        with open(path, "rb") as f:
            tail = f.readlines()[-1]
        tail_record = strict_loads(tail)
        if tail_record.get("entry_sha256") != entry_sha256(tail_record):
            raise ValueError("existing lane log tail hash mismatch; refusing to extend a broken chain")
        if tail_record.get("log_id") != log_id:
            raise ValueError("existing lane log tail log_id mismatch; refusing to mix logs")
        prev = tail_record["entry_sha256"]
        seq = tail_record["seq"] + 1
    clean["log_id"] = log_id
    clean["seq"] = seq
    clean["prev_sha256"] = prev
    clean["entry_sha256"] = entry_sha256(clean)
    line = canonical(clean) + b"\n"
    with open(path, "ab") as f:
        f.write(line)
    return clean


def read_chain(path: str) -> List[Dict[str, Any]]:
    """Read and verify a full lane log chain. Fail-closed on any tamper."""
    records: List[Dict[str, Any]] = []
    expected_prev = GENESIS
    expected_seq = 1
    log_id = os.path.basename(path)
    with open(path, "rb") as f:
        for lineno, line in enumerate(f, start=1):
            if not line.endswith(b"\n"):
                raise ValueError(f"line {lineno}: not newline-terminated")
            record = strict_loads(line)
            if record.get("log_id") != log_id:
                raise ValueError(f"line {lineno}: log_id mismatch (mixed or renamed log)")
            if record.get("seq") != expected_seq:
                raise ValueError(
                    f"line {lineno}: seq broken (expected {expected_seq}, "
                    f"got {record.get('seq')}); gapless strictly-increasing seq required"
                )
            if record.get("prev_sha256") != expected_prev:
                raise ValueError(f"line {lineno}: chain link broken (prev_sha256 mismatch)")
            if record.get("entry_sha256") != entry_sha256(record):
                raise ValueError(f"line {lineno}: entry_sha256 mismatch (tampered)")
            records.append(record)
            expected_prev = record["entry_sha256"]
            expected_seq += 1
    return records


def head_anchor(path: str) -> Dict[str, Any]:
    """External head anchor (log_id, seq, entry_sha256) for publication outside the log.

    The in-file chain alone detects mid-file tampering but a wholesale rewrite
    can be recomputed; anchoring the head outside the JSONL closes rollback,
    truncation, and full-rewrite. Publish this triple, then verify against it.
    """
    records = read_chain(path)
    if not records:
        raise ValueError("empty lane log has no head to anchor")
    head = records[-1]
    return {"log_id": head["log_id"], "seq": head["seq"], "entry_sha256": head["entry_sha256"]}


def render_lanelog_otel_attributes(record: Dict[str, Any]) -> Dict[str, str]:
    """Flat string OTel span attributes for one WRITTEN chain entry.

    Fail-closed: the record must be a full written entry (carrying its chain
    fields) whose entry_sha256 recomputes, so only verifiable entries ever
    travel on the OTLP wire. Values are all strings (OTel attribute shape);
    no payload content is rendered, only the envelope + receipt digest.
    """
    for key in ("log_id", "seq", "prev_sha256", "entry_sha256", "lane_id", "layer", "status_label"):
        if key not in record:
            raise ValueError(f"not a written chain entry: missing {key!r}")
    if record["entry_sha256"] != entry_sha256(record):
        raise ValueError("entry_sha256 mismatch; refusing to render a tampered entry")
    if record["schema_version"] != SCHEMA_VERSION:
        raise ValueError(f"schema_version must be {SCHEMA_VERSION!r}")
    attributes: Dict[str, str] = {
        f"{OTEL_ATTR_PREFIX}.schema_version": str(record["schema_version"]),
        f"{OTEL_ATTR_PREFIX}.log_id": str(record["log_id"]),
        f"{OTEL_ATTR_PREFIX}.seq": str(record["seq"]),
        f"{OTEL_ATTR_PREFIX}.lane_id": str(record["lane_id"]),
        f"{OTEL_ATTR_PREFIX}.layer": str(record["layer"]),
        f"{OTEL_ATTR_PREFIX}.status_label": str(record["status_label"]),
        f"{OTEL_ATTR_PREFIX}.entry_sha256": str(record["entry_sha256"]),
    }
    if "span_id" in record:
        attributes[f"{OTEL_ATTR_PREFIX}.span_id"] = str(record["span_id"])
    return attributes
