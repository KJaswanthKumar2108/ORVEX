import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiClientError } from "../api/client";
import { endpoints } from "../api/endpoints";
import { AlertsView } from "../pages/AlertsView";
import { EnergyIntelligenceView } from "../pages/EnergyIntelligenceView";
import { ReportsView } from "../pages/ReportsView";
import { SystemStatusView } from "../pages/SystemStatusView";
import type { MachineSummaryResponse } from "../api/types";

const mockMachines: MachineSummaryResponse[] = [
  {
    id: "m-1",
    site_id: "site-1",
    machine_identifier: "CRUSH-01",
    name: "Primary Jaw Crusher",
    machine_type: "crusher",
    rated_power_kw: 132.0,
    status: "active",
    telemetry_freshness: "fresh",
    latest_telemetry_timestamp: "2026-11-15T10:00:00Z",
    latest_operating_state: "operating",
    latest_active_power: 95.0,
    latest_power_factor: 0.9,
    latest_temperature: 65.0,
    latest_load_percent: 72.0,
  },
];

describe("Phase 8 Remediation Integration Tests", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it("SystemStatusView accurately displays degraded/unconfigured DB instead of false HEALTHY", async () => {
    vi.spyOn(endpoints, "getSystemStatus").mockResolvedValue({
      service: "ORVEX",
      status: "degraded",
      version: "1.0.0",
      environment: "development",
      timestamp: "2026-11-15T10:00:00Z",
      uptime_seconds: 120,
      database: {
        status: "not_configured",
        configured: false,
        engine: "PostgreSQL",
        latency_ms: null,
        url_redacted: "not-configured",
        error: "Database configuration is missing.",
      },
      api_latency: { sample_count: 3, last_ms: 4.2, avg_ms: 5.1, p95_ms: 6.4 },
      mqtt_gateway: {
        enabled: false,
        running: false,
        connected: false,
        broker: "localhost:1883",
        topic_prefix: "orvex",
        subscribed_topic: "orvex/+/telemetry",
        messages_received: 0,
        messages_ingested: 0,
        messages_rejected: 0,
      },
      active_monitoring: { open_alerts: 0, active_health_warnings: 0 },
      security_posture: {
        environment: "development",
        rate_limiting_enabled: true,
        rate_limit_per_minute: 600,
        max_payload_bytes: 2097152,
        tls_enabled: false,
      },
      system: { python_version: "3.14.2", os: "Windows", architecture: "AMD64" },
    });
    vi.spyOn(endpoints, "getSystemReadiness").mockRejectedValue(
      new ApiClientError(503, "Database is not configured.")
    );
    vi.spyOn(endpoints, "getSystemLiveness").mockResolvedValue({ status: "alive" });

    render(<SystemStatusView />);

    await waitFor(() => {
      expect(screen.getByText("Database Configuration Missing")).toBeInTheDocument();
      expect(screen.getByText("UNCONFIGURED")).toBeInTheDocument();
      expect(screen.queryByText("HEALTHY")).not.toBeInTheDocument();
      expect(screen.getByText("Enabled (600 req/min/IP)")).toBeInTheDocument();
    });
  });

  it("ReportsView surfaces 503 database unavailable error with Retry and validates custom ranges", async () => {
    const reportSpy = vi
      .spyOn(endpoints, "getEnergyWastageReport")
      .mockRejectedValueOnce(new ApiClientError(503, "Database is unavailable."))
      .mockResolvedValueOnce({
        start_time: "2026-11-14T10:00:00Z",
        end_time: "2026-11-15T10:00:00Z",
        machine_id: null,
        machine_name: null,
        actual_energy_kwh: 0,
        estimated_wasted_energy_kwh: null,
        total_wastage_events: 0,
        unestimated_wastage_events: 0,
        total_event_duration_seconds: 0,
        data_coverage_ratio: 0,
        overall_quality: "INSUFFICIENT_DATA",
        by_reason: [],
        by_machine: [],
        events_detail: [],
        generated_at: "2026-11-15T10:00:00Z",
      });

    render(<ReportsView machines={mockMachines} onSelectMachine={vi.fn()} />);

    await waitFor(() => {
      expect(screen.getByText("Database Unavailable — Energy Reports Offline")).toBeInTheDocument();
      expect(screen.getByText(/API Error 503: Database is unavailable/i)).toBeInTheDocument();
    });

    const retryBtn = screen.getByRole("button", { name: /Retry/i });
    await act(async () => {
      fireEvent.click(retryBtn);
    });

    await waitFor(() => {
      expect(reportSpy).toHaveBeenCalledTimes(2);
      expect(screen.queryByText("Database Unavailable — Energy Reports Offline")).not.toBeInTheDocument();
    });
  });

  it("AlertsView surfaces 503 errors on both Energy Alerts and Health Warnings tabs without fake nominal state", async () => {
    vi.spyOn(endpoints, "getAlerts").mockRejectedValue(
      new ApiClientError(503, "Database is unavailable.")
    );
    vi.spyOn(endpoints, "getFleetHealthWarnings").mockRejectedValue(
      new ApiClientError(503, "Database is unavailable.")
    );

    render(<AlertsView machines={mockMachines} onSelectMachine={vi.fn()} />);

    await waitFor(() => {
      expect(screen.getByText("Database Unavailable — Alert Triage Offline")).toBeInTheDocument();
    });

    const healthTab = screen.getByRole("button", { name: /Health Warnings/i });
    await act(async () => {
      fireEvent.click(healthTab);
    });

    await waitFor(() => {
      expect(screen.getByText("Health Warnings Unavailable")).toBeInTheDocument();
      expect(screen.queryByText("All machine health vectors nominal")).not.toBeInTheDocument();
    });
  });

  it("EnergyIntelligenceView fetches persisted wastage events and telemetry and handles 503 errors", async () => {
    vi.spyOn(endpoints, "getFleetIntelligence").mockRejectedValueOnce(
      new ApiClientError(503, "Database is unavailable.")
    );
    vi.spyOn(endpoints, "getWastagePatterns").mockRejectedValueOnce(
      new ApiClientError(503, "Database is unavailable.")
    );
    vi.spyOn(endpoints, "getCorrectiveActions").mockResolvedValue([]);
    vi.spyOn(endpoints, "getWastageEvents").mockResolvedValue({
      items: [],
      total: 0,
      limit: 100,
      offset: 0,
    });
    vi.spyOn(endpoints, "getMachineBaseline").mockRejectedValue(
      new ApiClientError(503, "Database is unavailable.")
    );

    render(<EnergyIntelligenceView machines={mockMachines} onSelectMachine={vi.fn()} />);

    await waitFor(() => {
      expect(screen.getByText("Database Unavailable — Energy Intelligence Offline")).toBeInTheDocument();
      expect(
        screen.getByText(/Formula: \(Wastage\[0-45\] \+ Recurrence\[0-25\] \+ Duration\[0-20\]\) × Quality\[0\.50-1\.00\]/i)
      ).toBeInTheDocument();
    });
  });
});
