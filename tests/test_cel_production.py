from dataclasses import replace
import os
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.api import create_app
from app.config import Settings


PRODUCTION = Settings(
    "production", "postgresql://unused", "webhook-test", True, {}, 32768, "CRITICAL",
    cel_replay_enabled=True, cel_publisher_enabled=True, operator_password="operator-test",
)
AUTH = ("operator", "operator-test")
CHECKPOINT = "/api/symbols/CAT/evidence-checkpoints"


class ProductionCelAccessTests(unittest.TestCase):
    def test_feature_requires_distinct_operator_and_webhook_credentials(self):
        env = {
            "APP_ENV": "production", "DATABASE_URL": "postgresql://unused",
            "WEBHOOK_SECRET": "webhook-test", "EDGE2_CEL_REPLAY_ENABLED": "true",
            "EDGE2_CEL_PUBLISHER_ENABLED": "true", "EDGE2_OPERATOR_PASSWORD": "operator-test",
            "EDGE2_MIGRATION_REGIME_CANDIDATE": "true",
        }
        with patch.dict(os.environ, env, clear=True):
            self.assertTrue(Settings.from_env().production_cel_reads)
            self.assertTrue(Settings.from_env().migration_regime_candidate)
        for variable, value in (
            ("EDGE2_OPERATOR_PASSWORD", ""), ("EDGE2_OPERATOR_PASSWORD", "webhook-test"),
            ("REQUIRE_WEBHOOK_SECRET", "false"), ("EDGE2_CEL_REPLAY_ENABLED", "false"),
        ):
            with self.subTest(variable=variable, value=value), patch.dict(os.environ, {**env, variable: value}, clear=True):
                with self.assertRaises(ValueError):
                    Settings.from_env()

    def test_opted_in_migration_regime_preserves_operator_and_cel_gates(self):
        path = "/api/mss-intelligence/BTCUSDT"
        settings = replace(PRODUCTION, migration_regime_candidate=True)
        with patch("app.api.UnifiedMssEvidence") as reader:
            client = TestClient(create_app(settings))
            self.assertEqual(client.get(path).status_code, 401)
            reader.assert_not_called()
            reader.return_value.read.return_value = {"migration_regime": {"code": "descending"}}
            self.assertEqual(client.get(path, auth=AUTH).json()["migration_regime"]["code"], "descending")
            self.assertTrue(reader.return_value.read.call_args.kwargs["include_regime"])
            gated = TestClient(create_app(replace(settings, cel_replay_enabled=False, cel_publisher_enabled=False)))
            self.assertEqual(gated.get(path, auth=AUTH).status_code, 404)
            self.assertEqual(reader.call_count, 1)

    def test_public_and_webhook_credentials_do_not_open_operator_evidence(self):
        client = TestClient(create_app(PRODUCTION))
        for path in (CHECKPOINT, "/api/group-radar", "/api/symbols/BTCUSDT/live-workspace", "/api/group-structure-breadth", "/api/group-opportunities",
                     "/api/opportunities/CAT?checkpoint=latest", "/api/notifications/inbox",
                     "/mrz/watchlists", "/mrz/symbols?symbol=CAT"):
            with self.subTest(path=path):
                response = client.get(path, headers={"x-edge2-webhook-secret": "webhook-test"})
                self.assertEqual(response.status_code, 401)
                self.assertIn("Basic", response.headers["www-authenticate"])
        self.assertEqual(client.get("/docs", auth=AUTH).status_code, 404)
        self.assertEqual(client.get("/service-worker.js").status_code, 200)

    def test_authenticated_production_read_uses_ledger_and_exact_lookup(self):
        client = TestClient(create_app(PRODUCTION))
        with patch("app.api.CanonicalEvidenceLedger") as ledger:
            ledger.return_value.current_checkpoint.return_value = None
            response = client.get(CHECKPOINT, auth=AUTH)
            self.assertEqual((response.status_code, response.json()["detail"]), (404, "checkpoint_not_found"))
            ledger.return_value.current_checkpoint.assert_called_once()
        response = client.get("/api/symbols/CAT/history?checkpoint=invalid", auth=AUTH)
        self.assertEqual((response.status_code, response.json()["detail"]), (400, "invalid_checkpoint"))
        response = client.get("/api/symbols/CAT/canonical-evidence?history=true", auth=AUTH)
        self.assertEqual((response.status_code, response.json()["detail"]), (404, "checkpoint_audit_unavailable"))

    def test_disabled_replay_and_cross_origin_operator_writes_fail_closed(self):
        client = TestClient(create_app(replace(PRODUCTION, cel_replay_enabled=False, cel_publisher_enabled=False)))
        response = client.get(CHECKPOINT, auth=AUTH)
        self.assertEqual((response.status_code, response.json()["detail"]), (404, "checkpoint_replay_unavailable"))
        response = client.put("/api/notifications/preferences", json={}, auth=AUTH,
                              headers={"origin": "https://example.test", "sec-fetch-site": "cross-site"})
        self.assertEqual(response.status_code, 403)

    def test_liveness_remains_distinct_from_stalled_publication(self):
        client = TestClient(create_app(PRODUCTION))
        with patch("app.api.EdgeRepository.health", return_value={"status": "ok", "database": "ok"}), \
             patch("app.api.CanonicalEvidenceLedger.publication_health",
                   return_value={"status": "backlogged", "pending_captures": 3}):
            response = client.get("/health")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["status"], "degraded")
            self.assertEqual(response.json()["cel"]["pending_captures"], 3)
