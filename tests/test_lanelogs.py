# SPDX-License-Identifier: Apache-2.0
# © 2026 SZL Holdings — CTO seat
"""Offline tests for the layered lanelogs schema. Stdlib unittest only.

Fail-closed is asserted, never assumed: every validation rule has a negative
test, the sha256 chain detects tampering, and the OTel attribute bridge only
renders verifiable written entries.
"""
import json
import os
import tempfile
import unittest

from vsp_otel import lanelogs


def _calibration_record(**overrides):
    record = {
        "schema_version": lanelogs.SCHEMA_VERSION,
        "lane_id": "vsp-export-lane",
        "layer": "calibration",
        "status_label": "MEASURED",
        "observed_at": "2026-11-30T00:30:00Z",
        "source": "vsp-otel collector soak",
        "metric": "spans_bound_fraction",
        "value": 0.98,
        "n": 100,
        "method": "dsse-binding counter over exported spans",
    }
    record.update(overrides)
    return record


def _gen_eval_record(**overrides):
    record = {
        "schema_version": lanelogs.SCHEMA_VERSION,
        "lane_id": "vsp-export-lane",
        "layer": "generation_eval",
        "status_label": "MEASURED",
        "observed_at": "2026-11-30T00:31:00Z",
        "source": "vsp-otel exporter check",
        "eval_name": "otlp-roundtrip",
        "score": 1.0,
        "n": 50,
        "decision": "admit",
        "reason": "collector acked every span",
    }
    record.update(overrides)
    return record


def _infra_record(**overrides):
    record = {
        "schema_version": lanelogs.SCHEMA_VERSION,
        "lane_id": "vsp-export-lane",
        "layer": "infra_trace",
        "status_label": "MEASURED",
        "observed_at": "2026-11-30T00:32:00Z",
        "source": "vsp-otel otlp exporter",
        "component": "exporter",
        "event": "otlp_flush",
        "outcome": "ok",
        "duration_ms": 1200,
        "detail": "50 spans sealed",
    }
    record.update(overrides)
    return record


class LanelogsSchemaTests(unittest.TestCase):
    def test_all_three_layers_validate(self):
        for record in (_calibration_record(), _gen_eval_record(), _infra_record()):
            clean = lanelogs.validate(record)
            self.assertEqual(clean["schema_version"], "lanelogs/1.0")
            self.assertIn(clean["status_label"], lanelogs.STATUS_LABELS)

    def test_layer_join_keys_present(self):
        for record in (_calibration_record(), _gen_eval_record(), _infra_record()):
            clean = lanelogs.validate(record)
            self.assertIn("lane_id", clean)
            self.assertIn("layer", clean)
            self.assertIn("observed_at", clean)

    def test_unknown_layer_refused(self):
        with self.assertRaises(ValueError):
            lanelogs.validate(_calibration_record(layer="calibration_v2"))

    def test_missing_required_field_refused(self):
        bad = _calibration_record()
        del bad["metric"]
        with self.assertRaises(ValueError):
            lanelogs.validate(bad)

    def test_wrong_type_refused(self):
        with self.assertRaises(ValueError):
            lanelogs.validate(_calibration_record(value="0.98"))
        with self.assertRaises(ValueError):
            lanelogs.validate(_gen_eval_record(score=True))

    def test_bad_status_label_refused(self):
        with self.assertRaises(ValueError):
            lanelogs.validate(_calibration_record(status_label="VERIFIED"))

    def test_non_utc_timestamp_refused(self):
        with self.assertRaises(ValueError):
            lanelogs.validate(_calibration_record(observed_at="2026-11-30T00:30:00+01:00"))
        with self.assertRaises(ValueError):
            lanelogs.validate(_calibration_record(observed_at="not-a-time"))

    def test_credential_shapes_refused_everywhere(self):
        cases = (
            (_infra_record(), "source", "token abc123"),
            (_calibration_record(), "method", "Authorization: Bearer xyz"),
            (_infra_record(), "detail", "password=hunter2"),
            (_gen_eval_record(), "reason", "client api_key leaked"),
        )
        for base, field, value in cases:
            base[field] = value
            with self.assertRaises(ValueError):
                lanelogs.validate(base)

    def test_optional_fields_pass_through_and_absence_ok(self):
        self.assertIn("duration_ms", lanelogs.validate(_infra_record()))
        without = _infra_record()
        del without["duration_ms"]
        clean = lanelogs.validate(without)
        self.assertNotIn("duration_ms", clean)

    def test_deterministic_serialization(self):
        a = lanelogs.canonical(lanelogs.validate(_calibration_record()))
        b = lanelogs.canonical(lanelogs.validate(_calibration_record()))
        self.assertEqual(a, b)
        self.assertTrue(a.endswith(b"\n") is False)

    def test_span_id_optional_on_every_layer(self):
        for record in (_calibration_record(), _gen_eval_record(), _infra_record()):
            record["span_id"] = "0af7651916cd43dd8448eb211c80319d"
            clean = lanelogs.validate(record)
            self.assertEqual(clean["span_id"], "0af7651916cd43dd8448eb211c80319d")
            absent = lanelogs.validate(
                {k: v for k, v in record.items() if k != "span_id"}
            )
            self.assertNotIn("span_id", absent)

    def test_empty_or_non_string_span_id_refused(self):
        with self.assertRaises(ValueError):
            lanelogs.validate(_infra_record(span_id=""))
        with self.assertRaises(ValueError):
            lanelogs.validate(_infra_record(span_id=12345))


class LanelogsChainTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lanelogs_")
        self.path = os.path.join(self.tmp, "lane.jsonl")

    def test_chain_writes_and_reads_back(self):
        first = lanelogs.write_event(self.path, _calibration_record())
        second = lanelogs.write_event(self.path, _gen_eval_record())
        third = lanelogs.write_event(self.path, _infra_record())
        self.assertEqual(first["prev_sha256"], lanelogs.GENESIS)
        self.assertEqual(second["prev_sha256"], first["entry_sha256"])
        self.assertEqual(third["prev_sha256"], second["entry_sha256"])
        records = lanelogs.read_chain(self.path)
        self.assertEqual(len(records), 3)
        self.assertEqual([r["layer"] for r in records], ["calibration", "generation_eval", "infra_trace"])

    def test_tampered_line_detected(self):
        lanelogs.write_event(self.path, _calibration_record())
        lanelogs.write_event(self.path, _gen_eval_record())
        with open(self.path, "r") as f:
            lines = f.readlines()
        tampered = json.loads(lines[1])
        tampered["score"] = 0.99
        lines[1] = json.dumps(tampered, sort_keys=True, separators=(",", ":")) + "\n"
        with open(self.path, "w") as f:
            f.writelines(lines)
        with self.assertRaises(ValueError):
            lanelogs.read_chain(self.path)

    def test_refuses_to_extend_broken_chain(self):
        lanelogs.write_event(self.path, _calibration_record())
        with open(self.path, "r") as f:
            lines = f.readlines()
        tampered = json.loads(lines[0])
        tampered["value"] = 0.99  # breaks entry_sha256, prev link still genesis
        lines[0] = json.dumps(tampered, sort_keys=True, separators=(",", ":")) + "\n"
        with open(self.path, "w") as f:
            f.writelines(lines)
        with self.assertRaises(ValueError):
            lanelogs.write_event(self.path, _gen_eval_record())

    def test_validation_failure_writes_nothing(self):
        try:
            lanelogs.write_event(self.path, _calibration_record(status_label="NOPE"))
        except ValueError:
            pass
        self.assertFalse(os.path.exists(self.path))

    def test_seq_stamped_gapless_and_log_id_bound(self):
        first = lanelogs.write_event(self.path, _calibration_record())
        second = lanelogs.write_event(self.path, _gen_eval_record())
        self.assertEqual(first["seq"], 1)
        self.assertEqual(second["seq"], 2)
        self.assertEqual(first["log_id"], os.path.basename(self.path))
        records = lanelogs.read_chain(self.path)
        self.assertEqual([r["seq"] for r in records], [1, 2])

    def test_seq_tamper_detected(self):
        lanelogs.write_event(self.path, _calibration_record())
        lanelogs.write_event(self.path, _gen_eval_record())
        with open(self.path, "r") as f:
            lines = f.readlines()
        tampered = json.loads(lines[1])
        tampered["seq"] = 99  # gapless rule broken
        lines[1] = json.dumps(tampered, sort_keys=True, separators=(",", ":")) + "\n"
        with open(self.path, "w") as f:
            f.writelines(lines)
        with self.assertRaises(ValueError):
            lanelogs.read_chain(self.path)

    def test_controlled_vocabularies_refuse_unknowns(self):
        with self.assertRaises(ValueError):
            lanelogs.validate(_gen_eval_record(decision="ship-it"))
        with self.assertRaises(ValueError):
            lanelogs.validate(_infra_record(outcome="maybe"))

    def test_non_finite_numbers_refused(self):
        with self.assertRaises(ValueError):
            lanelogs.validate(_calibration_record(value=float("inf")))
        with self.assertRaises(ValueError):
            lanelogs.validate(_gen_eval_record(score=float("nan")))

    def test_bad_semantics_refused(self):
        with self.assertRaises(ValueError):
            lanelogs.validate(_calibration_record(n=0))
        with self.assertRaises(ValueError):
            lanelogs.validate(_calibration_record(ci95_pm=-0.1))
        with self.assertRaises(ValueError):
            lanelogs.validate(_infra_record(duration_ms=-5))

    def test_oversized_string_field_refused(self):
        with self.assertRaises(ValueError):
            lanelogs.validate(_infra_record(detail="x" * (lanelogs.MAX_FIELD_CHARS + 1)))

    def test_duplicate_json_keys_refused_on_read(self):
        lanelogs.write_event(self.path, _calibration_record())
        with open(self.path, "r") as f:
            raw = f.readlines()[0].strip()
        dup = raw[:-1] + ',"layer":"calibration"}'
        with open(self.path, "w") as f:
            f.write(dup + "\n")
        with self.assertRaises(ValueError):
            lanelogs.read_chain(self.path)

    def test_head_anchor_returns_verifiable_triple(self):
        lanelogs.write_event(self.path, _calibration_record())
        lanelogs.write_event(self.path, _gen_eval_record())
        anchor = lanelogs.head_anchor(self.path)
        self.assertEqual(anchor["log_id"], os.path.basename(self.path))
        self.assertEqual(anchor["seq"], 2)
        self.assertEqual(anchor["entry_sha256"], lanelogs.read_chain(self.path)[-1]["entry_sha256"])

    def test_empty_chain_has_no_head_anchor(self):
        open(self.path, "w").close()
        with self.assertRaises(ValueError):
            lanelogs.head_anchor(self.path)


class LanelogOtelBridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lanelogs_")
        self.path = os.path.join(self.tmp, "lane.jsonl")

    def test_written_entry_renders_flat_string_attributes(self):
        written = lanelogs.write_event(self.path, _infra_record())
        attrs = lanelogs.render_lanelog_otel_attributes(written)
        self.assertTrue(all(isinstance(v, str) for v in attrs.values()))
        self.assertEqual(attrs["vsp.lanelog.log_id"], os.path.basename(self.path))
        self.assertEqual(attrs["vsp.lanelog.layer"], "infra_trace")
        self.assertEqual(attrs["vsp.lanelog.entry_sha256"], written["entry_sha256"])
        self.assertNotIn("vsp.lanelog.span_id", attrs)

    def test_span_id_renders_when_present(self):
        written = lanelogs.write_event(
            self.path, _infra_record(span_id="0af7651916cd43dd8448eb211c80319d")
        )
        attrs = lanelogs.render_lanelog_otel_attributes(written)
        self.assertEqual(attrs["vsp.lanelog.span_id"], "0af7651916cd43dd8448eb211c80319d")

    def test_unwritten_record_refused(self):
        with self.assertRaises(ValueError):
            lanelogs.render_lanelog_otel_attributes(lanelogs.validate(_infra_record()))

    def test_tampered_entry_refused_on_render(self):
        written = lanelogs.write_event(self.path, _infra_record())
        tampered = dict(written)
        tampered["outcome"] = "error"  # content changed, entry_sha256 stale
        with self.assertRaises(ValueError):
            lanelogs.render_lanelog_otel_attributes(tampered)

    def test_attributes_never_carry_payload_content(self):
        written = lanelogs.write_event(self.path, _infra_record(detail="50 spans sealed"))
        attrs = lanelogs.render_lanelog_otel_attributes(written)
        for fragment in ("password", "token", "secret", "api_key"):
            for value in attrs.values():
                self.assertNotIn(fragment, value.lower())


if __name__ == "__main__":
    unittest.main()
