from __future__ import annotations

import os
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import MagicMock, patch
from uuid import uuid4

from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from app.api.routes.alerts import get_alert_service
from app.core.config import (
    DatabaseConfigurationError,
    Settings,
    get_settings,
    redact_sensitive_text,
    redact_url,
    validate_database_configuration,
)
from app.db.dependencies import initialize_database_state
from app.db.models import Alert, EnergyWastageEvent, Machine, Telemetry
from app.db.session import normalize_database_url
from app.main import create_app
from app.repositories.alert_repository import AlertRepository
from app.services.alert_service import (
    AlertService,
    InvalidAlertFilterError,
    InvalidAlertTransitionError,
)
from app.services.energy_analytics_service import (
    EnergyAnalyticsService,
    deduplicate_event_wasted_energy,
)
from app.services.report_service import ReportService


class TestDatabaseConfigurationAndRecovery(unittest.TestCase):
    def test_validate_database_configuration_missing_raises(self) -> None:
        settings = Settings(
            database_url=None,
            mqtt_enabled=False,
            mqtt_host="localhost",
            mqtt_port=1883,
            mqtt_username=None,
            mqtt_password=None,
            mqtt_topic_prefix="orvex",
            mqtt_client_id="c",
            mqtt_keepalive=60,
            mqtt_reconnect_interval_seconds=5.0,
            mqtt_tls_enabled=False,
            mqtt_tls_ca_cert=None,
            mqtt_max_payload_bytes=65536,
        )
        with self.assertRaises(DatabaseConfigurationError) as ctx:
            validate_database_configuration(settings)
        self.assertIn("DATABASE_URL is not configured", str(ctx.exception))

    def test_normalize_database_url_converts_standard_postgres_schemes(self) -> None:
        self.assertEqual(
            normalize_database_url("postgres://user:pass@db.example.com:5432/orvex").drivername,
            "postgresql+psycopg",
        )
        self.assertEqual(
            normalize_database_url("postgresql://user:pass@db.example.com:5432/orvex").drivername,
            "postgresql+psycopg",
        )
        with self.assertRaises(ValueError):
            normalize_database_url("mysql://user:pass@localhost/orvex")

    def test_postgres_env_fallback_resolves_database_url(self) -> None:
        env_patch = {
            "POSTGRES_HOST": "db.internal",
            "POSTGRES_PORT": "5433",
            "POSTGRES_DB": "orvex",
            "POSTGRES_USER": "orvex_user",
            "POSTGRES_PASSWORD": "s@cret#password",
        }
        with (
            patch("app.core.config._load_env_files"),
            patch.dict(os.environ, env_patch, clear=False),
        ):
            os.environ.pop("DATABASE_URL", None)
            resolved = get_settings().database_url
        self.assertIsNotNone(resolved)
        assert resolved is not None
        self.assertTrue(resolved.startswith("postgresql+psycopg://orvex_user:"))
        self.assertIn("@db.internal:5433/orvex", resolved)
        self.assertNotIn("s@cret#password", redact_url(resolved))
        self.assertIn("***", redact_url(resolved))

    def test_redact_sensitive_text_masks_credentials(self) -> None:
        raw = "connection failed for postgresql+psycopg://admin:TopSecret99@host:5432/orvex"
        sanitized = redact_sensitive_text(raw)
        self.assertNotIn("TopSecret99", sanitized)
        self.assertIn("admin:***@", sanitized)

    def test_unconfigured_database_reports_503_and_unready_status(self) -> None:
        app = create_app()
        with TestClient(app) as client:
            resp_machines = client.get("/api/v1/machines")
            self.assertEqual(resp_machines.status_code, 503)
            self.assertIn("not configured", resp_machines.json()["detail"].lower())

            resp_status = client.get("/api/v1/system/status")
            self.assertEqual(resp_status.status_code, 200)
            status_body = resp_status.json()
            self.assertEqual(status_body["status"], "degraded")
            self.assertEqual(status_body["database"]["status"], "not_configured")
            self.assertNotIn("security_warning", status_body["security_posture"])
            self.assertIn("api_latency", status_body)

            resp_readiness = client.get("/api/v1/system/readiness")
            self.assertEqual(resp_readiness.status_code, 503)
            self.assertEqual(resp_readiness.json()["status"], "unready")

            resp_health = client.get("/health?details=true")
            self.assertEqual(resp_health.status_code, 200)
            self.assertEqual(resp_health.json()["status"], "degraded")

    def test_database_connection_failure_and_automatic_recovery(self) -> None:
        app = create_app()
        settings = Settings(
            database_url="postgresql+psycopg://orvex:secret@127.0.0.1:5433/orvex",
            mqtt_enabled=False,
            mqtt_host="localhost",
            mqtt_port=1883,
            mqtt_username=None,
            mqtt_password=None,
            mqtt_topic_prefix="orvex",
            mqtt_client_id="c",
            mqtt_keepalive=60,
            mqtt_reconnect_interval_seconds=5.0,
            mqtt_tls_enabled=False,
            mqtt_tls_ca_cert=None,
            mqtt_max_payload_bytes=65536,
            environment="test",
        )
        mock_engine = MagicMock()
        mock_session = MagicMock()
        mock_factory = MagicMock(return_value=mock_session)
        mock_session.__enter__.return_value = mock_session

        with (
            patch("app.db.dependencies.create_database_engine", return_value=mock_engine),
            patch("app.db.dependencies.create_session_factory", return_value=mock_factory),
            patch(
                "app.db.dependencies.verify_database_connection",
                side_effect=OperationalError("stmt", {}, Exception("connection refused")),
            ),
        ):
            initialize_database_state(app, settings)

        self.assertEqual(app.state.db_status, "unavailable")
        self.assertFalse(app.state.db_schema_initialized)

        client = TestClient(app)
        # While DB is still down -> 503 Database is unavailable (NOT "not configured")
        with patch(
            "app.db.dependencies.verify_database_connection",
            side_effect=OperationalError("stmt", {}, Exception("connection refused")),
        ):
            r_down = client.get("/api/v1/machines")
            self.assertEqual(r_down.status_code, 503)
            self.assertIn("unavailable", r_down.json()["detail"].lower())

            r_status_down = client.get("/api/v1/system/status")
            self.assertEqual(r_status_down.status_code, 200)
            self.assertEqual(r_status_down.json()["database"]["status"], "unhealthy")

        # Simulate DB coming online -> automatic recovery without server restart
        with (
            patch("app.db.dependencies.verify_database_connection", return_value=1.5),
            patch("app.db.dependencies.ensure_schema_initialized") as mock_schema_init,
        ):
            r_ready = client.get("/api/v1/system/readiness")
            self.assertEqual(r_ready.status_code, 200)
            self.assertEqual(r_ready.json(), {"status": "ready", "database": "connected"})
            mock_schema_init.assert_called_once()
            self.assertTrue(app.state.db_schema_initialized)
            self.assertEqual(app.state.db_status, "connected")


class TestWastageDeduplicationAndAlertLifecycle(unittest.TestCase):
    def test_sweep_line_deduplication_mixed_rates(self) -> None:
        mid = uuid4()
        t0 = datetime(2026, 11, 1, 10, 0, 0, tzinfo=timezone.utc)
        # Event 1: [0, 60s], 6.0 kWh -> 0.10 kWh/s
        ev1 = EnergyWastageEvent(
            id=uuid4(),
            machine_id=mid,
            start_time=t0,
            end_time=t0 + timedelta(seconds=60),
            estimated_energy_kwh=Decimal("10.0"),
            estimated_wasted_energy_kwh=Decimal("6.0"),
            detection_reason="IDLE_WASTAGE",
        )
        # Event 2: [30s, 120s] (90s), 0.9 kWh -> 0.01 kWh/s
        ev2 = EnergyWastageEvent(
            id=uuid4(),
            machine_id=mid,
            start_time=t0 + timedelta(seconds=30),
            end_time=t0 + timedelta(seconds=120),
            estimated_energy_kwh=Decimal("5.0"),
            estimated_wasted_energy_kwh=Decimal("0.9"),
            detection_reason="ABNORMAL_POWER",
        )
        # Expected: [0,30]*0.10 + [30,60]*max(0.10,0.01) + [60,120]*0.01 = 3.0 + 3.0 + 0.6 = 6.6 kWh
        total = deduplicate_event_wasted_energy([ev1, ev2], t0, t0 + timedelta(seconds=120))
        self.assertAlmostEqual(total, 6.6, places=3)

    def test_alert_service_validation_and_transitions(self) -> None:
        mock_repo = MagicMock(spec=AlertRepository)
        svc = AlertService(mock_repo)
        aid = uuid4()
        mid = uuid4()
        now = datetime(2026, 11, 1, 12, 0, 0, tzinfo=timezone.utc)

        with self.assertRaises(InvalidAlertFilterError):
            svc.list_alerts(severity="invalid_sev")

        with self.assertRaises(InvalidAlertFilterError):
            svc.list_alerts(sort_by="random")

        resolved_alert = Alert(
            id=aid,
            machine_id=mid,
            alert_type="IDLE_WASTAGE",
            severity="high",
            occurred_at=now,
            description="desc",
            status="resolved",
            resolved_at=now,
            created_at=now,
        )
        mock_repo.get_by_id.return_value = resolved_alert

        with self.assertRaises(InvalidAlertTransitionError):
            svc.acknowledge_alert(aid, comment="Trying to reopen")

        with self.assertRaises(InvalidAlertTransitionError):
            svc.dismiss_alert(aid)

        open_alert = Alert(
            id=aid,
            machine_id=mid,
            alert_type="IDLE_WASTAGE",
            severity="high",
            occurred_at=now,
            description="desc",
            status="open",
            resolved_at=None,
            created_at=now,
        )
        assigned_alert = Alert(
            id=aid,
            machine_id=mid,
            alert_type="IDLE_WASTAGE",
            severity="high",
            occurred_at=now,
            description="desc",
            status="open",
            resolved_at=None,
            created_at=now,
            assigned_to="Operator Alice",
            triage_notes="Inspect motor",
        )
        mock_repo.get_by_id.return_value = open_alert
        mock_repo.update_assignment.return_value = assigned_alert

        res = svc.assign_alert(aid, assigned_to="Operator Alice", notes="Inspect motor")
        self.assertEqual(res.assigned_to, "Operator Alice")
        self.assertEqual(res.triage_notes, "Inspect motor")

    def test_alert_assign_api_endpoint_and_409_conflict(self) -> None:
        app = create_app()
        mock_svc = MagicMock(spec=AlertService)
        app.dependency_overrides[get_alert_service] = lambda: mock_svc
        client = TestClient(app)

        aid = uuid4()
        mid = uuid4()
        now = datetime(2026, 11, 1, 12, 0, 0, tzinfo=timezone.utc)
        mock_svc.assign_alert.return_value = {
            "id": str(aid),
            "machine_id": str(mid),
            "alert_type": "IDLE_WASTAGE",
            "severity": "medium",
            "title": "Idle Wastage",
            "description": "Idle",
            "recommendation": "Stop",
            "status": "open",
            "occurred_at": now.isoformat(),
            "resolved_at": None,
            "created_at": now.isoformat(),
            "assigned_to": "Tech Bob",
            "triage_notes": "Check relay",
        }
        resp = client.post(
            f"/api/v1/alerts/{aid}/assign",
            json={"assigned_to": "Tech Bob", "notes": "Check relay"},
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.json()["assigned_to"], "Tech Bob")

        mock_svc.acknowledge_alert.side_effect = InvalidAlertTransitionError("Already resolved")
        resp_conflict = client.post(f"/api/v1/alerts/{aid}/acknowledge")
        self.assertEqual(resp_conflict.status_code, status.HTTP_409_CONFLICT)


if __name__ == "__main__":
    unittest.main()
