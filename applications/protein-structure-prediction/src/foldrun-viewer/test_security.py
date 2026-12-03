# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Security unit tests for FoldRun Viewer (Findings 4.44 and 4.45)."""

import json
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

os.environ.setdefault("PROJECT_ID", "test-project")
os.environ.setdefault("BUCKET_NAME", "allowed-foldrun-bucket")
os.environ.setdefault("REGION", "us-central1")

with (
    patch("google.auth.default", return_value=(MagicMock(), "test-project")),
    patch("google.cloud.storage.Client", return_value=MagicMock()),
):
    sys.path.insert(0, os.path.dirname(__file__))
    import app as viewer_app


class TestFinding444GcsUriValidation(unittest.TestCase):
    """Tests for Finding 4.44: Unrestricted Cloud Storage Object Read via Arbitrary GCS URIs."""

    def setUp(self):
        self.client = viewer_app.app.test_client()

    def test_parse_gcs_uri_rejects_foreign_bucket(self):
        """parse_gcs_uri must reject buckets that do not match BUCKET_NAME."""
        with self.assertRaises(ValueError):
            viewer_app.parse_gcs_uri(
                "gs://attacker-bucket/pipeline_runs/20260215_153755/ranked_0.pdb"
            )

    def test_parse_gcs_uri_rejects_path_traversal(self):
        """parse_gcs_uri must reject path traversal sequences ('..')."""
        with self.assertRaises(ValueError):
            viewer_app.parse_gcs_uri(
                "gs://allowed-foldrun-bucket/pipeline_runs/20260215_153755/../../secrets.pdb"
            )

    def test_parse_gcs_uri_rejects_disallowed_prefix(self):
        """parse_gcs_uri must reject paths outside allowed prefixes."""
        with self.assertRaises(ValueError):
            viewer_app.parse_gcs_uri("gs://allowed-foldrun-bucket/etc/passwd.pdb")

    def test_parse_gcs_uri_rejects_disallowed_extension(self):
        """parse_gcs_uri must reject disallowed file extensions when specified."""
        with self.assertRaises(ValueError):
            viewer_app.parse_gcs_uri(
                "gs://allowed-foldrun-bucket/pipeline_runs/20260215_153755/secret.env",
                allowed_extensions=(".pdb",),
            )

    def test_parse_gcs_uri_accepts_valid_uri(self):
        """parse_gcs_uri must accept valid bucket, prefix, and extension."""
        bucket, path = viewer_app.parse_gcs_uri(
            "gs://allowed-foldrun-bucket/pipeline_runs/20260215_153755/ranked_0.pdb",
            allowed_extensions=(".pdb",),
        )
        self.assertEqual(bucket, "allowed-foldrun-bucket")
        self.assertEqual(path, "pipeline_runs/20260215_153755/ranked_0.pdb")

    def test_viewer_endpoints_reject_foreign_bucket_and_traversal(self):
        """Viewer endpoints (/api/pdb, /api/cif, /api/analysis, /api/image) must reject malicious URIs."""
        malicious_uris = [
            "gs://other-bucket/pipeline_runs/run1/model.pdb",
            "gs://allowed-foldrun-bucket/pipeline_runs/../../secret.pdb",
            "gs://allowed-foldrun-bucket/arbitrary_dir/model.pdb",
        ]
        for uri in malicious_uris:
            for endpoint, param in [
                ("/api/pdb", "uri"),
                ("/api/cif", "uri"),
                ("/api/analysis", "summary_uri"),
                ("/api/image", "uri"),
            ]:
                resp = self.client.get(f"{endpoint}?{param}={uri}")
                self.assertEqual(
                    resp.status_code,
                    400,
                    f"Expected 400 for {endpoint} with URI {uri}, got {resp.status_code}",
                )


class TestFinding445JobIdValidation(unittest.TestCase):
    """Tests for Finding 4.45: Vertex AI API Path Traversal via Unvalidated job_id in /api/analyze."""

    def setUp(self):
        self.client = viewer_app.app.test_client()

    def test_trigger_analysis_rejects_path_traversal_job_id(self):
        """POST /api/analyze must reject job_ids containing traversal or invalid characters."""
        malicious_job_ids = [
            "../otherEndpoint",
            "job123/../../customJobs/456",
            "job123?alt=media",
            "job123#fragment",
            "job 123",
        ]
        for bad_id in malicious_job_ids:
            resp = self.client.post("/api/analyze", json={"job_id": bad_id})
            self.assertEqual(
                resp.status_code,
                400,
                f"Expected 400 for malicious job_id '{bad_id}', got {resp.status_code}",
            )

    def test_index_and_job_viewer_reject_invalid_job_id_redirect(self):
        """GET /?job_id=... and /job/<job_id> must reject invalid job_ids and allow valid local redirects."""
        valid_id = "alphafold-inference-pipeline-20260215153755"
        for url in (f"/?job_id={valid_id}", f"/job/{valid_id}"):
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 302)
            self.assertEqual(resp.headers["Location"], f"/combined?job_id={valid_id}")

        malicious_ids = [
            "https://evil.example.com",
            "//evil.example.com",
            "../otherEndpoint",
            "job 123",
            "job123?redirect=https://evil.example.com",
        ]
        for bad_id in malicious_ids:
            resp = self.client.get(f"/?job_id={bad_id}")
            self.assertEqual(
                resp.status_code,
                400,
                f"Expected 400 for GET /?job_id={bad_id}, got {resp.status_code}",
            )
            resp_combined = self.client.get(f"/combined?job_id={bad_id}")
            self.assertEqual(
                resp_combined.status_code,
                400,
                f"Expected 400 for GET /combined?job_id={bad_id}, got {resp_combined.status_code}",
            )


class TestGenerateSvgsDefusedXml(unittest.TestCase):
    """Verify scripts/generate-svgs.py uses defusedxml.ElementTree instead of xml.etree.ElementTree."""

    def test_generate_svgs_uses_defusedxml(self):
        script_path = os.path.abspath(
            os.path.join(
                os.path.dirname(__file__), "..", "..", "scripts", "generate-svgs.py"
            )
        )
        with open(script_path, encoding="utf-8") as f:
            source = f.read()
        self.assertIn("import defusedxml.ElementTree as ET", source)
        self.assertNotIn("xml.etree.ElementTree", source)


class TestArtifactDownloadEndpoints(unittest.TestCase):
    """Tests for isolated artifact download endpoints (/api/download/bundle and /api/download/file)."""

    def setUp(self):
        self.client = viewer_app.app.test_client()
        self.sample_summary = {
            "job_id": "alphafold-inference-pipeline-20260215153755",
            "model_type": "alphafold2",
            "analyzed_at": "2026-02-15T15:40:00Z",
            "artifacts_bundle_uri": "gs://allowed-foldrun-bucket/pipeline_runs/20260215_153755/analysis/artifacts_bundle.zip",
            "summary": {
                "quality_metrics": {
                    "quality_assessment": "very_high_confidence",
                    "best_model": "model_1_pred_0",
                    "best_model_plddt": 93.1,
                }
            },
            "all_predictions_summary": [
                {
                    "rank": 1,
                    "model_name": "model_1_pred_0",
                    "uri": "gs://allowed-foldrun-bucket/pipeline_runs/20260215_153755/predict/model_1_pred_0/raw_prediction.pkl",
                    "plots": {
                        "plddt_plot": "gs://allowed-foldrun-bucket/pipeline_runs/20260215_153755/analysis/plddt_plot_0.png",
                    },
                }
            ],
            "expert_analysis": {
                "status": "success",
                "model": "gemini-4-argon",
                "analysis": "High confidence prediction.",
            },
        }

    def test_download_endpoints_reject_malicious_inputs(self):
        """/api/download/bundle and /api/download/file must reject foreign buckets, path traversal, and bad job_ids."""
        for endpoint in ("/api/download/bundle", "/api/download/file"):
            resp_missing = self.client.get(endpoint)
            self.assertEqual(resp_missing.status_code, 400)

            for bad_uri in (
                "gs://foreign-bucket/pipeline_runs/run1/analysis/summary.json",
                "gs://allowed-foldrun-bucket/pipeline_runs/../../secret.json",
                "gs://allowed-foldrun-bucket/etc/summary.json",
            ):
                resp = self.client.get(f"{endpoint}?summary_uri={bad_uri}")
                self.assertEqual(resp.status_code, 400)

            for bad_id in ("../traversal", "job 123", "job?foo=bar"):
                resp = self.client.get(f"{endpoint}?job_id={bad_id}")
                self.assertEqual(resp.status_code, 400)

    def test_download_bundle_redirects_to_signed_url_when_available(self):
        """/api/download/bundle redirects (302) to https://storage.googleapis.com/... when V4 signing succeeds."""
        summary_uri = "gs://allowed-foldrun-bucket/pipeline_runs/20260215_153755/analysis/summary.json"
        signed = "https://storage.googleapis.com/allowed-foldrun-bucket/pipeline_runs/20260215_153755/analysis/artifacts_bundle.zip?X-Goog-Expires=3600"
        with (
            patch.object(
                viewer_app,
                "_resolve_summary_and_uri",
                return_value=(self.sample_summary, summary_uri),
            ),
            patch.object(
                viewer_app,
                "_ensure_bundle_in_gcs",
                return_value=self.sample_summary["artifacts_bundle_uri"],
            ),
            patch.object(
                viewer_app, "_generate_signed_url_or_none", return_value=signed
            ),
        ):
            resp = self.client.get(f"/api/download/bundle?summary_uri={summary_uri}")
            self.assertEqual(resp.status_code, 302)
            self.assertEqual(resp.headers["Location"], signed)

    def test_download_file_report_returns_markdown_attachment(self):
        """/api/download/file?type=report returns standalone Markdown attachment."""
        summary_uri = "gs://allowed-foldrun-bucket/pipeline_runs/20260215_153755/analysis/summary.json"
        with patch.object(
            viewer_app,
            "_resolve_summary_and_uri",
            return_value=(self.sample_summary, summary_uri),
        ):
            resp = self.client.get(
                f"/api/download/file?summary_uri={summary_uri}&type=report"
            )
            self.assertEqual(resp.status_code, 200)
            self.assertIn("attachment;", resp.headers.get("Content-Disposition", ""))
            self.assertIn(
                "alphafold-inference-pipeline-20260215153755_expert_analysis.md",
                resp.headers.get("Content-Disposition", ""),
            )
            body = resp.get_data(as_text=True)
            self.assertIn("# Protein Structure Analysis Report:", body)
            self.assertIn("High confidence prediction.", body)

    def test_download_file_structure_streams_when_local_adc_cannot_sign(self):
        """/api/download/file?type=structure&rank=1 streams PDB with attachment header when V4 signing returns None."""
        summary_uri = "gs://allowed-foldrun-bucket/pipeline_runs/20260215_153755/analysis/summary.json"
        mock_blob = MagicMock()
        mock_blob.exists.return_value = True
        mock_blob.download_as_bytes.return_value = b"HEADER MOCK PDB\nEND\n"
        mock_bucket = MagicMock()
        mock_bucket.blob.return_value = mock_blob

        with (
            patch.object(
                viewer_app,
                "_resolve_summary_and_uri",
                return_value=(self.sample_summary, summary_uri),
            ),
            patch.object(viewer_app, "_generate_signed_url_or_none", return_value=None),
            patch.object(viewer_app.storage_client, "bucket", return_value=mock_bucket),
        ):
            resp = self.client.get(
                f"/api/download/file?summary_uri={summary_uri}&type=structure&rank=1"
            )
            self.assertEqual(resp.status_code, 200)
            self.assertIn("attachment;", resp.headers.get("Content-Disposition", ""))
            self.assertIn(
                "_rank_01_model_1_pred_0.pdb",
                resp.headers.get("Content-Disposition", ""),
            )
            self.assertEqual(resp.get_data(), b"HEADER MOCK PDB\nEND\n")


class TestScientificIntegrityAndBfactors(unittest.TestCase):
    """Tests for strict RFC 8259 NaN/Inf sanitization, .zst decompression, and CIF B-factors."""

    def setUp(self):
        self.client = viewer_app.app.test_client()

    def test_sanitize_data_converts_nonfinite_floats_to_none(self):
        payload = {
            "plddt_mean": float("nan"),
            "std": float("nan"),
            "iptm": float("inf"),
            "delta_g": float("-inf"),
            "valid": 91.5,
            "nested": [1.0, float("nan"), float("inf")],
        }
        cleaned = viewer_app._sanitize_json_floats(payload)
        self.assertIsNone(cleaned["plddt_mean"])
        self.assertIsNone(cleaned["std"])
        self.assertIsNone(cleaned["iptm"])
        self.assertIsNone(cleaned["delta_g"])
        self.assertEqual(cleaned["valid"], 91.5)
        self.assertEqual(cleaned["nested"], [1.0, None, None])

    def test_load_gcs_file_json_maps_nan_constants_to_none(self):
        mock_bucket = MagicMock()
        mock_blob = MagicMock()
        mock_blob.download_as_bytes.return_value = (
            b'{"plddt_mean": NaN, "iptm": Infinity, "neg": -Infinity, "ptm": 0.88}'
        )
        mock_bucket.blob.return_value = mock_blob
        with patch.object(
            viewer_app.storage_client, "bucket", return_value=mock_bucket
        ):
            res = viewer_app.load_gcs_file(
                "gs://allowed-foldrun-bucket/pipeline_runs/run1/analysis/summary.json",
                as_json=True,
                allowed_extensions=(".json",),
            )
        self.assertIsNone(res["plddt_mean"])
        self.assertIsNone(res["iptm"])
        self.assertIsNone(res["neg"])
        self.assertEqual(res["ptm"], 0.88)

    def test_cif_endpoint_sanitizes_bfactors_to_zero_and_preserves_nan_ligand(self):
        cif_text = (
            "data_design\n"
            "loop_\n"
            "_atom_site.group_PDB\n"
            "_atom_site.id\n"
            "_atom_site.type_symbol\n"
            "_atom_site.label_atom_id\n"
            "_atom_site.label_alt_id\n"
            "_atom_site.label_comp_id\n"
            "_atom_site.label_asym_id\n"
            "_atom_site.label_entity_id\n"
            "_atom_site.label_seq_id\n"
            "_atom_site.pdbx_PDB_ins_code\n"
            "_atom_site.Cartn_x\n"
            "_atom_site.Cartn_y\n"
            "_atom_site.Cartn_z\n"
            "_atom_site.occupancy\n"
            "_atom_site.B_iso_or_equiv\n"
            "ATOM 1 C CA . ALA A 1 1 ? 1.000 2.000 3.000 1.00 NaN\n"
            "HETATM 2 C C1 . NAN B 2 . ? 4.000 5.000 6.000 1.00 Inf\n"
        )
        mock_bucket = MagicMock()
        mock_blob = MagicMock()
        mock_blob.download_as_bytes.return_value = cif_text.encode("utf-8")
        mock_bucket.blob.return_value = mock_blob
        with patch.object(
            viewer_app.storage_client, "bucket", return_value=mock_bucket
        ):
            resp = self.client.get(
                "/api/cif?uri=gs://allowed-foldrun-bucket/pipeline_runs/run1/design_0.cif"
            )
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertNotIn("NaN", body)
        self.assertNotIn("Inf", body)
        self.assertIn("ATOM 1 C CA . ALA A 1 1 ? 1.000 2.000 3.000 1.00 0.00", body)
        self.assertIn("HETATM 2 C C1 . NAN B 2 . ? 4.000 5.000 6.000 1.00 0.00", body)

    def test_cif_endpoint_accepts_cif_zst(self):
        mock_bucket = MagicMock()
        mock_blob = MagicMock()
        mock_blob.download_as_bytes.return_value = b"compressed-zst-bytes"
        mock_bucket.blob.return_value = mock_blob
        decompressed = (
            b"ATOM 1 N N . MET A 1 1 ? 1.0 2.0 3.0 1.00 94.50 ? 1 MET A N 1\n"
        )
        with (
            patch.object(viewer_app.storage_client, "bucket", return_value=mock_bucket),
            patch.object(
                viewer_app, "_decompress_zst_bytes", return_value=decompressed
            ),
        ):
            resp = self.client.get(
                "/api/cif?uri=gs://allowed-foldrun-bucket/pipeline_runs/af3_run/seed-1_sample-0/model.cif.zst"
            )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("94.50", resp.get_data(as_text=True))


class TestCustomSlugResolutionAndAnalyzeRouting(unittest.TestCase):
    """Tests for custom pipeline_runs/<slug>/ resolution, model_type normalization, and taskCount cap."""

    def setUp(self):
        self.client = viewer_app.app.test_client()

    def test_normalize_model_type_aliases(self):
        self.assertEqual(viewer_app._normalize_model_type("af2"), "alphafold2")
        self.assertEqual(viewer_app._normalize_model_type("alphafold2"), "alphafold2")
        self.assertEqual(viewer_app._normalize_model_type("af3"), "alphafold3")
        self.assertEqual(viewer_app._normalize_model_type("alphafold3"), "alphafold3")
        self.assertEqual(viewer_app._normalize_model_type("of3"), "openfold3")
        self.assertEqual(viewer_app._normalize_model_type("boltz"), "boltz2")
        self.assertEqual(viewer_app._normalize_model_type("esmfold2"), "esmfold2")
        self.assertEqual(viewer_app._normalize_model_type("esmfold2_fast"), "esmfold2")
        self.assertNotEqual(
            viewer_app._normalize_model_type("esmfold2-fast"), "esmfold2"
        )
        self.assertNotEqual(viewer_app._normalize_model_type("esmfold"), "esmfold2")
        self.assertNotEqual(viewer_app._normalize_model_type("esm2"), "esmfold2")

    def test_resolve_summary_and_uri_via_runtime_config_custom_slug(self):
        mock_authed = MagicMock()
        pj_resp = MagicMock()
        pj_resp.ok = True
        pj_resp.json.return_value = {
            "runtimeConfig": {
                "gcsOutputDirectory": "gs://allowed-foldrun-bucket/pipeline_runs/custom-boltz2-slug"
            }
        }
        mock_authed.get.return_value = pj_resp

        mock_bucket = MagicMock()
        af3_blob = MagicMock()
        af3_blob.exists.return_value = False
        summary_blob = MagicMock()
        summary_blob.download_as_bytes.return_value = (
            b'{"job_id": "custom-job-42", "model_type": "boltz2"}'
        )

        def _blob_side_effect(path):
            if path.startswith("af3_predictions/"):
                return af3_blob
            return summary_blob

        mock_bucket.blob.side_effect = _blob_side_effect

        with (
            patch.object(viewer_app, "_get_authed_session", return_value=mock_authed),
            patch.object(viewer_app.storage_client, "bucket", return_value=mock_bucket),
        ):
            summary, uri = viewer_app._resolve_summary_and_uri(job_id="custom-job-42")

        self.assertEqual(
            uri,
            "gs://allowed-foldrun-bucket/pipeline_runs/custom-boltz2-slug/analysis/summary.json",
        )
        self.assertEqual(summary["job_id"], "custom-job-42")

    def test_resolve_summary_and_uri_unanalyzed_job_does_not_leak_unrelated_summary(
        self,
    ):
        """Unanalyzed timestamped jobs must raise FileNotFoundError instead of returning an older job's summary.json."""
        # Case A: Step 2 PipelineJob lookup succeeds, but analysis/summary.json does not exist yet
        mock_authed = MagicMock()
        pj_resp = MagicMock()
        pj_resp.ok = True
        pj_resp.json.return_value = {
            "runtimeConfig": {
                "gcsOutputDirectory": "gs://allowed-foldrun-bucket/pipeline_runs/20261102_120000"
            }
        }
        mock_authed.get.return_value = pj_resp

        mock_bucket = MagicMock()
        missing_blob = MagicMock()
        missing_blob.exists.return_value = False
        mock_bucket.blob.return_value = missing_blob

        with (
            patch.object(viewer_app, "_get_authed_session", return_value=mock_authed),
            patch.object(viewer_app.storage_client, "bucket", return_value=mock_bucket),
        ):
            with self.assertRaises(FileNotFoundError):
                viewer_app._resolve_summary_and_uri(
                    job_id="alphafold-inference-pipeline-20261102120000"
                )
        mock_bucket.list_blobs.assert_not_called()

        # Case B: Step 2 fails, Step 3 date_prefix scan is empty and widens to pipeline_runs/
        # where an unrelated older job's summary.json exists.
        pj_resp_fail = MagicMock()
        pj_resp_fail.ok = False
        mock_authed.get.return_value = pj_resp_fail

        older_blob = MagicMock()
        older_blob.name = "pipeline_runs/20261001_090000/analysis/summary.json"
        older_blob.download_as_bytes.return_value = b'{"job_id": "alphafold-inference-pipeline-20261001090000", "model_type": "af2"}'

        def _list_blobs_side_effect(prefix=None, match_glob=None):
            if prefix == "pipeline_runs/20261102":
                return []
            if prefix == "pipeline_runs/":
                return [older_blob]
            return []

        mock_bucket.list_blobs.side_effect = _list_blobs_side_effect
        with (
            patch.object(viewer_app, "_get_authed_session", return_value=mock_authed),
            patch.object(viewer_app.storage_client, "bucket", return_value=mock_bucket),
        ):
            with self.assertRaises(FileNotFoundError):
                viewer_app._resolve_summary_and_uri(
                    job_id="alphafold-inference-pipeline-20261102120000"
                )

    def test_trigger_analysis_rejects_unknown_model_type(self):
        resp = self.client.post(
            "/api/analyze",
            json={"job_id": "valid-job-123", "model_type": "nonexistent_model"},
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("Unsupported model_type", resp.get_json()["error"])

    def test_trigger_analysis_af3_discovers_zst_samples_and_caps_task_count(self):
        mock_authed = MagicMock()
        pj_resp = MagicMock()
        pj_resp.status_code = 200
        pj_resp.raise_for_status.return_value = None
        pj_resp.json.return_value = {
            "name": "projects/test-project/locations/us-central1/pipelineJobs/af3-job-1",
            "labels": {"model_type": "af3", "managed_by": "foldrun"},
            "runtimeConfig": {
                "gcsOutputDirectory": "gs://allowed-foldrun-bucket/pipeline_runs/af3-run-01"
            },
        }
        cr_resp = MagicMock()
        cr_resp.raise_for_status.return_value = None
        mock_authed.get.return_value = pj_resp
        mock_authed.post.return_value = cr_resp

        blob_list = []
        for idx in range(30):
            sample_dir = f"pipeline_runs/af3-run-01/seed-1_sample-{idx}"
            for suffix in (
                "model.cif.zst",
                "summary_confidences.json.zst",
                "confidences.json.zst",
            ):
                b = MagicMock()
                b.name = f"{sample_dir}/{suffix}"
                blob_list.append(b)

        mock_bucket = MagicMock()
        mock_bucket.list_blobs.side_effect = [
            [],  # af3_predictions/ check
            blob_list,  # pipeline_runs/af3-run-01 check
            [],  # stale analysis blob cleanup check
        ]
        mock_bucket.blob.return_value = MagicMock()

        with (
            patch.object(viewer_app, "_get_authed_session", return_value=mock_authed),
            patch.object(viewer_app.storage_client, "bucket", return_value=mock_bucket),
        ):
            resp = self.client.post(
                "/api/analyze", json={"job_id": "af3-job-1", "model_type": "af3"}
            )

        self.assertEqual(resp.status_code, 200)
        payload = resp.get_json()
        self.assertEqual(payload["model_type"], "alphafold3")
        self.assertEqual(payload["total_predictions"], 30)
        self.assertEqual(payload["task_count"], 25)
        cr_call_json = mock_authed.post.call_args.kwargs["json"]
        self.assertEqual(cr_call_json["overrides"]["taskCount"], 25)

    def test_trigger_analysis_boltz2_includes_affinity_query_yaml_and_cleans_stale_blobs(
        self,
    ):
        mock_authed = MagicMock()
        pj_resp = MagicMock()
        pj_resp.status_code = 200
        pj_resp.raise_for_status.return_value = None
        pj_resp.json.return_value = {
            "name": "projects/test-project/locations/us-central1/pipelineJobs/boltz-job-1",
            "displayName": "boltz-kinase-01",
            "labels": {
                "model_type": "boltz2",
                "query_name": "boltz-kinase-01",
                "managed_by": "foldrun",
            },
            "runtimeConfig": {
                "gcsOutputDirectory": "gs://allowed-foldrun-bucket/pipeline_runs/boltz-run-01",
                "parameterValues": {
                    "query_json_path": "gs://allowed-foldrun-bucket/boltz2_queries/boltz-kinase-01.yaml"
                },
            },
        }
        cr_resp = MagicMock()
        cr_resp.raise_for_status.return_value = None
        mock_authed.get.return_value = pj_resp
        mock_authed.post.return_value = cr_resp

        conf_blob = MagicMock()
        conf_blob.name = "pipeline_runs/boltz-run-01/predict-boltz2/predictions/q/confidence_q_model_0.json"
        aff_blob = MagicMock()
        aff_blob.name = (
            "pipeline_runs/boltz-run-01/predict-boltz2/predictions/q/affinity_q.json"
        )

        stale_pred = MagicMock()
        stale_pred.name = (
            "pipeline_runs/boltz-run-01/analysis/prediction_0_analysis.json"
        )
        stale_summary = MagicMock()
        stale_summary.name = "pipeline_runs/boltz-run-01/analysis/summary.json"
        keep_meta = MagicMock()
        keep_meta.name = "pipeline_runs/boltz-run-01/analysis/analysis_metadata.json"

        mock_bucket = MagicMock()
        mock_bucket.list_blobs.side_effect = [
            [conf_blob, aff_blob],
            [stale_pred, stale_summary, keep_meta],
        ]
        tc_blob_mock = MagicMock()
        mock_bucket.blob.return_value = tc_blob_mock

        with (
            patch.object(viewer_app, "_get_authed_session", return_value=mock_authed),
            patch.object(viewer_app.storage_client, "bucket", return_value=mock_bucket),
        ):
            resp = self.client.post(
                "/api/analyze", json={"job_id": "boltz-job-1", "model_type": "boltz2"}
            )

        self.assertEqual(resp.status_code, 200)
        stale_pred.delete.assert_called_once()
        stale_summary.delete.assert_called_once()
        keep_meta.delete.assert_not_called()

        uploaded_json = json.loads(
            tc_blob_mock.upload_from_string.call_args_list[0].args[0]
        )
        self.assertEqual(
            uploaded_json["affinity_uri"],
            "gs://allowed-foldrun-bucket/pipeline_runs/boltz-run-01/predict-boltz2/predictions/q/affinity_q.json",
        )
        self.assertEqual(
            uploaded_json["query_yaml_uri"],
            "gs://allowed-foldrun-bucket/boltz2_queries/boltz-kinase-01.yaml",
        )

    def test_resolve_boltz2_query_yaml_uri_rejects_cross_bucket_and_traversal(self):
        bad_pj = {
            "runtimeConfig": {
                "parameterValues": {
                    "query_json_path": "gs://evil-bucket/boltz2_queries/q.yaml"
                }
            },
            "labels": {"query_name": "../secret"},
        }
        self.assertIsNone(viewer_app._resolve_boltz2_query_yaml_uri(bad_pj))

    def test_trigger_analysis_esmfold2_discovers_samples_and_resolves_query_json(self):
        mock_authed = MagicMock()
        pj_resp = MagicMock()
        pj_resp.status_code = 200
        pj_resp.raise_for_status.return_value = None
        pj_resp.json.return_value = {
            "name": "projects/test-project/locations/us-central1/pipelineJobs/esmfold2-job-1",
            "displayName": "esmfold2-ubq-01",
            "labels": {
                "model_type": "esmfold2",
                "query_name": "esmfold2-ubq-01",
                "managed_by": "foldrun",
            },
            "runtimeConfig": {
                "gcsOutputDirectory": "gs://allowed-foldrun-bucket/pipeline_runs/esmfold2-run-01",
                "parameterValues": {
                    "query_json_path": "gs://allowed-foldrun-bucket/esmfold2_queries/esmfold2-ubq-01.json"
                },
            },
        }
        cr_resp = MagicMock()
        cr_resp.raise_for_status.return_value = None
        mock_authed.get.return_value = pj_resp
        mock_authed.post.return_value = cr_resp

        conf_blob = MagicMock()
        conf_blob.name = (
            "pipeline_runs/esmfold2-run-01/seed_1/ubq_seed_1_sample_0_confidences.json"
        )
        pae_blob = MagicMock()
        pae_blob.name = (
            "pipeline_runs/esmfold2-run-01/seed_1/ubq_seed_1_sample_0_pae.npz"
        )
        pae_blob.exists.return_value = True

        mock_bucket = MagicMock()
        mock_bucket.list_blobs.side_effect = [
            [conf_blob, pae_blob],
            [],
        ]
        tc_blob_mock = MagicMock()
        tc_blob_mock.exists.return_value = True
        mock_bucket.blob.return_value = tc_blob_mock

        with (
            patch.object(viewer_app, "_get_authed_session", return_value=mock_authed),
            patch.object(viewer_app.storage_client, "bucket", return_value=mock_bucket),
        ):
            resp = self.client.post(
                "/api/analyze",
                json={"job_id": "esmfold2-job-1", "model_type": "esmfold2_fast"},
            )

        self.assertEqual(resp.status_code, 200)
        payload = resp.get_json()
        self.assertEqual(payload["model_type"], "esmfold2")
        self.assertEqual(payload["total_predictions"], 1)
        uploaded_json = json.loads(
            tc_blob_mock.upload_from_string.call_args_list[0].args[0]
        )
        self.assertEqual(
            uploaded_json["query_json_uri"],
            "gs://allowed-foldrun-bucket/esmfold2_queries/esmfold2-ubq-01.json",
        )


class TestViewerDiscoveryAndCaching(unittest.TestCase):
    """Tests for O(page) analysis discovery, AF3 match_glob listing, pooled sessions, and Cache-Control."""

    def setUp(self):
        self.client = viewer_app.app.test_client()
        viewer_app._reset_authed_session_cache()

    def tearDown(self):
        viewer_app._reset_authed_session_cache()

    def test_list_jobs_uses_parallel_exists_checks_and_af3_match_glob(self):
        """GET /api/jobs must not scan pipeline_runs/ and must filter af3_predictions/ via match_glob."""
        mock_authed = MagicMock()
        primary_resp = MagicMock()
        primary_resp.raise_for_status.return_value = None
        primary_resp.json.return_value = {
            "pipelineJobs": [
                {
                    "name": "projects/p/locations/r/pipelineJobs/af2-analyzed",
                    "displayName": "af2-analyzed",
                    "labels": {"model_type": "alphafold2"},
                    "state": "PIPELINE_STATE_SUCCEEDED",
                    "createTime": "2026-11-20T12:00:00Z",
                    "runtimeConfig": {
                        "gcsOutputDirectory": "gs://allowed-foldrun-bucket/pipeline_runs/20261120_120000"
                    },
                },
                {
                    "name": "projects/p/locations/r/pipelineJobs/of3-running",
                    "displayName": "of3-running",
                    "labels": {"model_type": "openfold3"},
                    "state": "PIPELINE_STATE_SUCCEEDED",
                    "createTime": "2026-11-20T11:00:00Z",
                    "runtimeConfig": {
                        "gcsOutputDirectory": "gs://allowed-foldrun-bucket/pipeline_runs/custom-of3-slug/"
                    },
                },
                {
                    "name": "projects/p/locations/r/pipelineJobs/boltz-foreign",
                    "displayName": "boltz-foreign",
                    "labels": {"model_type": "boltz2"},
                    "state": "PIPELINE_STATE_SUCCEEDED",
                    "createTime": "2026-11-20T10:00:00Z",
                    "runtimeConfig": {
                        "gcsOutputDirectory": "gs://foreign-bucket/pipeline_runs/evil"
                    },
                },
            ],
            "nextPageToken": "page-2-token",
        }
        legacy_resp = MagicMock()
        legacy_resp.ok = True
        legacy_resp.json.return_value = {"pipelineJobs": []}
        mock_authed.get.side_effect = [primary_resp, legacy_resp]

        existing_paths = {
            "pipeline_runs/20261120_120000/analysis/summary.json",
            "pipeline_runs/custom-of3-slug/analysis/analysis_metadata.json",
        }
        probed_paths: list[str] = []

        def _fake_blob(path: str):
            probed_paths.append(path)
            b = MagicMock()
            b.exists.return_value = path in existing_paths
            return b

        af3_blob = MagicMock()
        af3_blob.name = "af3_predictions/af3_standalone_1/analysis/summary.json"
        af3_blob.time_created = None

        mock_bucket = MagicMock()
        mock_bucket.blob.side_effect = _fake_blob
        mock_bucket.list_blobs.return_value = [af3_blob]

        with (
            patch.object(viewer_app, "_get_authed_session", return_value=mock_authed),
            patch.object(viewer_app.storage_client, "bucket", return_value=mock_bucket),
        ):
            resp = self.client.get("/api/jobs")

        self.assertEqual(resp.status_code, 200)
        payload = resp.get_json()
        self.assertEqual(payload["next_page_token"], "page-2-token")
        by_id = {j["job_id"]: j for j in payload["jobs"]}

        self.assertTrue(by_id["af2-analyzed"]["has_analysis"])
        self.assertFalse(by_id["af2-analyzed"]["analysis_running"])
        self.assertFalse(by_id["of3-running"]["has_analysis"])
        self.assertTrue(by_id["of3-running"]["analysis_running"])
        # Foreign bucket is ignored without probing GCS
        self.assertFalse(by_id["boltz-foreign"]["has_analysis"])
        self.assertFalse(by_id["boltz-foreign"]["analysis_running"])
        self.assertNotIn("pipeline_runs/evil/analysis/summary.json", probed_paths)
        # Analyzed AF2 job short-circuits after summary.json exists() check
        self.assertNotIn(
            "pipeline_runs/20261120_120000/analysis/analysis_metadata.json",
            probed_paths,
        )
        # No internal temporary keys leaked in JSON response
        for job in payload["jobs"]:
            self.assertNotIn("_gcs_output_dir", job)
            self.assertNotIn("_gcs_ts", job)
        # Standalone AF3 job included via server-side match_glob
        self.assertTrue(by_id["af3_standalone_1"]["has_analysis"])
        mock_bucket.list_blobs.assert_called_once_with(
            prefix="af3_predictions/",
            match_glob="af3_predictions/*/analysis/{summary,analysis_metadata}.json",
        )

    def test_list_jobs_paginated_checks_af3_dir_directly_without_listing(self):
        """Subsequent pages must skip bucket.list_blobs while resolving AF3 KFP jobs directly."""
        mock_authed = MagicMock()
        page_resp = MagicMock()
        page_resp.raise_for_status.return_value = None
        page_resp.json.return_value = {
            "pipelineJobs": [
                {
                    "name": "projects/p/locations/r/pipelineJobs/af3-kfp-2",
                    "displayName": "af3_target_page2",
                    "labels": {"model_type": "alphafold3"},
                    "state": "PIPELINE_STATE_SUCCEEDED",
                    "createTime": "2026-11-18T08:00:00Z",
                    "runtimeConfig": {
                        "gcsOutputDirectory": "gs://allowed-foldrun-bucket/pipeline_runs/af3_p2"
                    },
                }
            ]
        }
        mock_authed.get.return_value = page_resp

        existing = {"af3_predictions/af3_target_page2/analysis/summary.json"}
        mock_bucket = MagicMock()
        mock_bucket.blob.side_effect = lambda p: MagicMock(
            exists=MagicMock(return_value=p in existing)
        )

        with (
            patch.object(viewer_app, "_get_authed_session", return_value=mock_authed),
            patch.object(viewer_app.storage_client, "bucket", return_value=mock_bucket),
        ):
            resp = self.client.get("/api/jobs?page_token=tok2")

        self.assertEqual(resp.status_code, 200)
        jobs = resp.get_json()["jobs"]
        self.assertEqual(len(jobs), 1)
        self.assertTrue(jobs[0]["has_analysis"])
        self.assertFalse(jobs[0]["analysis_running"])
        mock_bucket.list_blobs.assert_not_called()

    def test_get_authed_session_is_cached_per_thread(self):
        """_get_authed_session must reuse one session per thread without calling google.auth.default."""
        import threading

        created: list[object] = []

        def _make_session(_creds):
            obj = MagicMock()
            created.append(obj)
            return obj

        with (
            patch(
                "google.auth.transport.requests.AuthorizedSession",
                side_effect=_make_session,
            ),
            patch("google.auth.default") as mock_auth_default,
        ):
            s1 = viewer_app._get_authed_session()
            s2 = viewer_app._get_authed_session()
            self.assertIs(s1, s2)

            other_thread_sessions: list[object] = []

            def _worker():
                other_thread_sessions.append(viewer_app._get_authed_session())

            t = threading.Thread(target=_worker)
            t.start()
            t.join()

        self.assertEqual(len(created), 2)
        self.assertIsNot(s1, other_thread_sessions[0])
        mock_auth_default.assert_not_called()

    def test_list_jobs_paginated_skips_non_succeeded_af3_shared_dir(self):
        """Non-SUCCEEDED jobs sharing an AF3 display_name must not inherit stale analysis state."""
        mock_authed = MagicMock()
        page_resp = MagicMock()
        page_resp.raise_for_status.return_value = None
        page_resp.json.return_value = {
            "pipelineJobs": [
                {
                    "name": "projects/p/locations/r/pipelineJobs/af3-failed-retry",
                    "displayName": "af3_shared_target",
                    "labels": {"model_type": "alphafold3"},
                    "state": "PIPELINE_STATE_FAILED",
                    "createTime": "2026-11-17T08:00:00Z",
                    "runtimeConfig": {
                        "gcsOutputDirectory": "gs://allowed-foldrun-bucket/pipeline_runs/af3_failed"
                    },
                },
                {
                    "name": "projects/p/locations/r/pipelineJobs/af3-cancelled-retry",
                    "displayName": "af3_shared_target",
                    "labels": {"model_type": "alphafold3"},
                    "state": "PIPELINE_STATE_CANCELLED",
                    "createTime": "2026-11-17T09:00:00Z",
                    "runtimeConfig": {
                        "gcsOutputDirectory": "gs://allowed-foldrun-bucket/pipeline_runs/af3_cancelled"
                    },
                },
                {
                    "name": "projects/p/locations/r/pipelineJobs/af3-running-stage4",
                    "displayName": "af3_shared_target",
                    "labels": {"model_type": "alphafold3"},
                    "state": "PIPELINE_STATE_RUNNING",
                    "createTime": "2026-11-18T08:00:00Z",
                    "runtimeConfig": {
                        "gcsOutputDirectory": "gs://allowed-foldrun-bucket/pipeline_runs/af3_running"
                    },
                },
            ]
        }
        mock_authed.get.return_value = page_resp

        existing = {
            "af3_predictions/af3_shared_target/analysis/summary.json",
            "pipeline_runs/af3_failed/analysis/task_config.json",
            "pipeline_runs/af3_running/analysis/task_config.json",
        }
        probed_paths: list[str] = []

        def _fake_blob(path: str):
            probed_paths.append(path)
            return MagicMock(exists=MagicMock(return_value=path in existing))

        mock_bucket = MagicMock()
        mock_bucket.blob.side_effect = _fake_blob

        with (
            patch.object(viewer_app, "_get_authed_session", return_value=mock_authed),
            patch.object(viewer_app.storage_client, "bucket", return_value=mock_bucket),
        ):
            resp = self.client.get("/api/jobs?page_token=tok2")

        self.assertEqual(resp.status_code, 200)
        by_id = {j["job_id"]: j for j in resp.get_json()["jobs"]}
        self.assertFalse(by_id["af3-failed-retry"]["has_analysis"])
        self.assertFalse(by_id["af3-failed-retry"]["analysis_running"])
        self.assertFalse(by_id["af3-cancelled-retry"]["has_analysis"])
        self.assertFalse(by_id["af3-cancelled-retry"]["analysis_running"])
        # Running pipeline reports its own run dir's in-progress analysis, never the shared AF3 summary
        self.assertFalse(by_id["af3-running-stage4"]["has_analysis"])
        self.assertTrue(by_id["af3-running-stage4"]["analysis_running"])
        # Zero probes against failed/cancelled dirs or the shared AF3 dir
        self.assertFalse(any("af3_failed" in p for p in probed_paths))
        self.assertFalse(any("af3_cancelled" in p for p in probed_paths))
        self.assertFalse(any("af3_predictions/" in p for p in probed_paths))

    def test_tune_storage_http_pool_preserves_mtls_and_swallows_channel_errors(self):
        """Pool tuning must fail closed on MutualTLSChannelError and keep mTLS untouched."""
        import google.auth.exceptions
        import requests
        from requests.adapters import HTTPAdapter

        # Mirror google-cloud-core's Client._http: populates _http_internal BEFORE
        # configure_mtls_channel() raises MutualTLSChannelError.
        closed_sessions: list[bool] = []

        class _TrackedSession(requests.Session):
            def close(self):
                closed_sessions.append(True)
                super().close()

        class _BrokenClient:
            def __init__(self):
                self._http_internal = None

            @property
            def _http(self):
                if self._http_internal is None:
                    self._http_internal = _TrackedSession()
                    raise google.auth.exceptions.MutualTLSChannelError(
                        "missing apihelper"
                    )
                return self._http_internal

        broken = _BrokenClient()
        viewer_app._tune_storage_http_pool(broken)
        # Must reset _http_internal and close the partial plain-TLS session so the
        # next real GCS request still fails closed with MutualTLSChannelError.
        self.assertIsNone(broken._http_internal)
        self.assertEqual(len(closed_sessions), 1)
        with self.assertRaises(google.auth.exceptions.MutualTLSChannelError):
            _ = broken._http
        if broken._http_internal is not None:
            broken._http_internal.close()

        # Plain session gets resized adapter preserving max_retries / pool_block
        plain_session = requests.Session()
        orig_adapter = HTTPAdapter(
            pool_connections=10, pool_maxsize=10, max_retries=3, pool_block=True
        )
        orig_close = MagicMock(side_effect=orig_adapter.close)
        orig_adapter.close = orig_close  # type: ignore[method-assign]
        plain_session.adapters["https://"] = orig_adapter
        plain_client = MagicMock(_http=plain_session)
        viewer_app._tune_storage_http_pool(plain_client)
        orig_close.assert_called_once()
        new_adapter = plain_session.adapters["https://"]
        self.assertEqual(new_adapter._pool_connections, 16)
        self.assertEqual(new_adapter._pool_maxsize, 32)
        self.assertEqual(new_adapter.max_retries.total, 3)
        self.assertTrue(new_adapter._pool_block)
        plain_session.close()

        # Active mTLS session leaves existing adapter intact without re-invoking cert auth
        mtls_session = requests.Session()
        mtls_orig = MagicMock()
        mtls_session.adapters["https://"] = mtls_orig
        mtls_session.is_mtls = True  # type: ignore[attr-defined]
        mtls_session.configure_mtls_channel = MagicMock()  # type: ignore[attr-defined]
        viewer_app._tune_storage_http_pool(MagicMock(_http=mtls_session))
        self.assertIs(mtls_session.adapters["https://"], mtls_orig)
        mtls_orig.close.assert_not_called()
        mtls_session.configure_mtls_channel.assert_not_called()

    def test_artifact_routes_emit_private_cache_control(self):
        """Immutable structures cache for 1h; mutable plots use no-cache + ETag/304."""
        mock_bucket = MagicMock()
        pdb_blob = MagicMock()
        pdb_blob.download_as_bytes.return_value = b"ATOM      1  N   MET A   1       1.0   2.0   3.0  1.00 90.00           N\n"
        mock_bucket.blob.return_value = pdb_blob

        with patch.object(
            viewer_app.storage_client, "bucket", return_value=mock_bucket
        ):
            pdb_resp = self.client.get(
                "/api/pdb?uri=gs://allowed-foldrun-bucket/pipeline_runs/run1/model.pdb"
            )
            cif_resp = self.client.get(
                "/api/cif?uri=gs://allowed-foldrun-bucket/pipeline_runs/run1/model.cif"
            )
            img_blob = MagicMock()
            img_blob.download_as_bytes.return_value = b"\x89PNG\r\n\x1a\nv1"
            mock_bucket.blob.return_value = img_blob
            img_url = "/api/image?uri=gs://allowed-foldrun-bucket/pipeline_runs/run1/analysis/plot.png"
            img_resp = self.client.get(img_url)
            etag = img_resp.headers.get("ETag")
            img_304_strong = self.client.get(img_url, headers={"If-None-Match": etag})
            img_304_weak = self.client.get(
                img_url, headers={"If-None-Match": f"W/{etag}"}
            )
            img_304_star = self.client.get(img_url, headers={"If-None-Match": "*"})
            # Re-analysis overwrites PNG bytes -> must return 200 with a new ETag
            img_blob.download_as_bytes.return_value = b"\x89PNG\r\n\x1a\nv2"
            img_updated = self.client.get(img_url, headers={"If-None-Match": etag})

        for r in (pdb_resp, cif_resp):
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.headers.get("Cache-Control"), "private, max-age=3600")
        self.assertEqual(img_resp.status_code, 200)
        self.assertEqual(img_resp.headers.get("Cache-Control"), "private, no-cache")
        self.assertIsNotNone(etag)
        assert etag is not None
        self.assertTrue(etag.startswith('"') and etag.endswith('"'))
        for r304 in (img_304_strong, img_304_weak, img_304_star):
            self.assertEqual(r304.status_code, 304)
            self.assertEqual(r304.data, b"")
            self.assertEqual(r304.headers.get("ETag"), etag)
            self.assertEqual(r304.headers.get("Cache-Control"), "private, no-cache")
        self.assertEqual(img_updated.status_code, 200)
        self.assertEqual(img_updated.data, b"\x89PNG\r\n\x1a\nv2")
        self.assertNotEqual(img_updated.headers.get("ETag"), etag)

        # Uppercase .JPG must resolve to image/jpeg content-type
        with patch.object(
            viewer_app.storage_client, "bucket", return_value=mock_bucket
        ):
            jpg_resp = self.client.get(
                "/api/image?uri=gs://allowed-foldrun-bucket/pipeline_runs/run1/analysis/PLOT.JPG"
            )
        self.assertEqual(jpg_resp.status_code, 200)
        self.assertEqual(jpg_resp.content_type, "image/jpeg")

    def test_list_jobs_stays_fail_closed_when_mtls_remains_broken(self):
        """After a startup MutualTLSChannelError, GET /api/jobs must not pin a plain-TLS session."""
        import google.auth.exceptions
        import requests

        closed_count = 0

        class _TrackedSession(requests.Session):
            def close(self):
                nonlocal closed_count
                closed_count += 1
                super().close()

        class _BrokenStorageClient:
            def __init__(self):
                self._http_internal = None
                self.bucket_calls = 0

            @property
            def _http(self):
                if self._http_internal is None:
                    self._http_internal = _TrackedSession()
                    raise google.auth.exceptions.MutualTLSChannelError(
                        "cert agent down"
                    )
                return self._http_internal

            def bucket(self, _name):
                self.bucket_calls += 1
                raise AssertionError("bucket() should be skipped while mTLS fails")

        broken_client = _BrokenStorageClient()
        mock_authed = MagicMock()
        primary_resp = MagicMock()
        primary_resp.raise_for_status.return_value = None
        primary_resp.json.return_value = {
            "pipelineJobs": [
                {
                    "name": "projects/p/locations/r/pipelineJobs/af2-cold-1",
                    "displayName": "af2-cold-1",
                    "labels": {"model_type": "alphafold2"},
                    "state": "PIPELINE_STATE_SUCCEEDED",
                    "createTime": "2026-11-20T12:00:00Z",
                    "runtimeConfig": {
                        "gcsOutputDirectory": "gs://allowed-foldrun-bucket/pipeline_runs/20261120_120000"
                    },
                },
                {
                    "name": "projects/p/locations/r/pipelineJobs/af2-cold-2",
                    "displayName": "af2-cold-2",
                    "labels": {"model_type": "alphafold2"},
                    "state": "PIPELINE_STATE_SUCCEEDED",
                    "createTime": "2026-11-20T11:00:00Z",
                    "runtimeConfig": {
                        "gcsOutputDirectory": "gs://allowed-foldrun-bucket/pipeline_runs/20261120_110000"
                    },
                },
            ]
        }
        legacy_resp = MagicMock()
        legacy_resp.ok = True
        legacy_resp.json.return_value = {"pipelineJobs": []}
        mock_authed.get.side_effect = [primary_resp, legacy_resp]

        with (
            patch.object(viewer_app, "storage_client", broken_client),
            patch.object(viewer_app, "_get_authed_session", return_value=mock_authed),
        ):
            resp = self.client.get("/api/jobs")

        self.assertEqual(resp.status_code, 200)
        jobs = resp.get_json()["jobs"]
        self.assertEqual(len(jobs), 2)
        self.assertTrue(
            all(not j["has_analysis"] and not j["analysis_running"] for j in jobs)
        )
        # Both _check_analysis_states_parallel and the af3_predictions fallback stay fail-closed
        self.assertIsNone(broken_client._http_internal)
        self.assertEqual(broken_client.bucket_calls, 0)
        self.assertEqual(closed_count, 2)

    def test_data_routes_fail_closed_without_poisoning_subsequent_list_jobs(self):
        """A failing GET /api/image must not pin plain TLS for subsequent /api/jobs calls."""
        import google.auth.exceptions
        import requests

        closed_count = 0

        class _TrackedSession(requests.Session):
            def close(self):
                nonlocal closed_count
                closed_count += 1
                super().close()

        class _BrokenStorageClient:
            def __init__(self):
                self._http_internal = None
                self.bucket_calls = 0

            @property
            def _http(self):
                if self._http_internal is None:
                    self._http_internal = _TrackedSession()
                    raise google.auth.exceptions.MutualTLSChannelError(
                        "cert agent down"
                    )
                return self._http_internal

            def bucket(self, _name):
                self.bucket_calls += 1
                raise AssertionError("bucket() must not be called while mTLS fails")

        broken_client = _BrokenStorageClient()
        mock_authed = MagicMock()
        primary_resp = MagicMock()
        primary_resp.raise_for_status.return_value = None
        primary_resp.json.return_value = {"pipelineJobs": []}
        legacy_resp = MagicMock()
        legacy_resp.ok = True
        legacy_resp.json.return_value = {"pipelineJobs": []}
        mock_authed.get.side_effect = [primary_resp, legacy_resp]

        with (
            patch.object(viewer_app, "storage_client", broken_client),
            patch.object(viewer_app, "_get_authed_session", return_value=mock_authed),
        ):
            img_resp = self.client.get(
                "/api/image?uri=gs://allowed-foldrun-bucket/pipeline_runs/run1/analysis/plot.png"
            )
            self.assertEqual(img_resp.status_code, 500)
            self.assertIsNone(broken_client._http_internal)

            jobs_resp = self.client.get("/api/jobs")
            self.assertEqual(jobs_resp.status_code, 200)
            self.assertIsNone(broken_client._http_internal)

        self.assertEqual(broken_client.bucket_calls, 0)
        self.assertEqual(closed_count, 2)

    def test_trigger_analysis_af2_extracts_model_names_and_ranking_confidences(self):
        """POST /api/analyze for AF2 extracts model_name & ranking_confidence from PipelineJob taskDetails."""
        mock_authed = MagicMock()
        pj_resp = MagicMock()
        pj_resp.status_code = 200
        pj_resp.raise_for_status.return_value = None
        pj_resp.json.return_value = {
            "name": "projects/test-project/locations/us-central1/pipelineJobs/af2-job-1",
            "displayName": "crambin-run",
            "labels": {"model_type": "alphafold2", "managed_by": "foldrun"},
            "runtimeConfig": {
                "gcsOutputDirectory": "gs://allowed-foldrun-bucket/pipeline_runs/af2-run-01"
            },
            "jobDetail": {
                "taskDetails": [
                    {
                        "taskName": "predict",
                        "execution": {"metadata": {"input:model_name": "model_1"}},
                        "outputs": {
                            "raw_prediction": {
                                "artifacts": [
                                    {
                                        "uri": "gs://allowed-foldrun-bucket/pipeline_runs/af2-run-01/predict_1/raw_prediction.pkl",
                                        "metadata": {"ranking_confidence": 88.5},
                                    }
                                ]
                            }
                        },
                    },
                    {
                        "taskName": "predict",
                        "execution": {"metadata": {"input:model_name": "model_3"}},
                        "outputs": {
                            "raw_prediction": {
                                "artifacts": [
                                    {
                                        "uri": "gs://allowed-foldrun-bucket/pipeline_runs/af2-run-01/predict_3/raw_prediction.pkl",
                                        "metadata": {"ranking_confidence": 92.4},
                                    }
                                ]
                            }
                        },
                    },
                    {
                        # Cross-bucket URI must be rejected
                        "taskName": "predict",
                        "execution": {"metadata": {"input:model_name": "evil_model"}},
                        "outputs": {
                            "raw_prediction": {
                                "artifacts": [
                                    {
                                        "uri": "gs://evil-bucket/pipeline_runs/af2-run-01/raw_prediction.pkl",
                                        "metadata": {"ranking_confidence": 99.9},
                                    }
                                ]
                            }
                        },
                    },
                ]
            },
        }
        cr_resp = MagicMock()
        cr_resp.raise_for_status.return_value = None
        mock_authed.get.return_value = pj_resp
        mock_authed.post.return_value = cr_resp

        mock_bucket = MagicMock()
        mock_bucket.list_blobs.return_value = []
        tc_blob_mock = MagicMock()
        mock_bucket.blob.return_value = tc_blob_mock

        with (
            patch.object(viewer_app, "_get_authed_session", return_value=mock_authed),
            patch.object(viewer_app.storage_client, "bucket", return_value=mock_bucket),
        ):
            resp = self.client.post(
                "/api/analyze", json={"job_id": "af2-job-1", "model_type": "alphafold2"}
            )

        self.assertEqual(resp.status_code, 200)
        uploaded_json = json.loads(
            tc_blob_mock.upload_from_string.call_args_list[0].args[0]
        )
        preds = uploaded_json["predictions"]
        self.assertEqual([p["model_name"] for p in preds], ["model_3", "model_1"])
        self.assertEqual([p["ranking_confidence"] for p in preds], [92.4, 88.5])


if __name__ == "__main__":
    unittest.main()
