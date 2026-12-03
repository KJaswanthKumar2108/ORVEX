from __future__ import annotations

from datetime import datetime, timezone
from uuid import NAMESPACE_URL, UUID, uuid5

from app.db.models import Alert, EnergyWastageEvent, Machine
from app.repositories.alert_repository import AlertNotFoundError, AlertRepository
from app.schemas.alert import AlertListResponse, AlertResponse

VALID_ALERT_SEVERITIES = {"info", "low", "medium", "high", "critical"}
VALID_ALERT_STATUSES = {"open", "acknowledged", "resolved", "dismissed"}
VALID_ALERT_SORTS = {"occurred_desc", "occurred_asc", "severity"}


class InvalidAlertFilterError(ValueError):
    """Raised when an invalid severity, status, or sort option is requested."""


class InvalidAlertTransitionError(ValueError):
    """Raised when a requested alert lifecycle transition is invalid."""

_RECOMMENDATIONS = {
    "IDLE_WASTAGE": (
        "Inspect whether the machine remains energized while idle and whether the shutdown procedure permits stopping it."
    ),
    "LOW_LOAD_WASTAGE": (
        "Review whether the equipment is appropriately sized or operating below its intended load."
    ),
    "ABNORMAL_POWER": (
        "Inspect load conditions, electrical measurements, and machine operating context."
    ),
    "START_STOP_CYCLING": (
        "Review operating schedules, control logic, and repeated start/stop behavior."
    ),
}

_DEFAULT_RECOMMENDATION = (
    "Inspect machine operating conditions, electrical telemetry, and control settings."
)


def get_recommendation_for_reason(reason_str: str) -> str:
    upper = (reason_str or "").upper()
    for key, rec in _RECOMMENDATIONS.items():
        if key in upper:
            return rec
    return _DEFAULT_RECOMMENDATION


def map_event_to_alert_attributes(
    event: EnergyWastageEvent,
    machine_name: str | None = None,
) -> tuple[str, str, str, str, str]:
    """Derive (alert_type, severity, title, description, recommendation) from an EnergyWastageEvent."""
    name = machine_name or str(event.machine_id)[:8]
    reason = event.detection_reason or "UNKNOWN"
    primary_reason = reason.split(";")[0].strip().upper()

    duration_sec = event.duration_seconds or 0.0
    duration_min = max(0.1, duration_sec / 60.0)
    wasted_kwh = float(event.estimated_wasted_energy_kwh) if event.estimated_wasted_energy_kwh is not None else None

    # Severity and text mapping
    if "START_STOP_CYCLING" in primary_reason:
        alert_type = "START_STOP_CYCLING"
        severity = "medium" if duration_min >= 10.0 else "low"
        title = "Repeated Start/Stop Cycling Candidate"
        description = (
            f"Machine '{name}' exhibited rapid start/stop cycling behavior over {duration_min:.1f} minutes. "
            "Start/stop cycling represents mechanical and thermal stress; wasted energy is not estimated."
        )
    elif "IDLE_WASTAGE" in primary_reason:
        alert_type = "IDLE_WASTAGE"
        wasted_val = wasted_kwh or 0.0
        if wasted_val >= 5.0:
            severity = "high"
        elif wasted_val >= 1.0:
            severity = "medium"
        else:
            severity = "low"
        title = "Sustained Idle Energy Wastage"
        description = (
            f"Machine '{name}' operated in IDLE state for {duration_min:.1f} minutes, "
            f"consuming an estimated {wasted_val:.2f} kWh of unnecessary energy."
        )
    elif "LOW_LOAD_WASTAGE" in primary_reason:
        alert_type = "LOW_LOAD_WASTAGE"
        wasted_val = wasted_kwh or 0.0
        if wasted_val >= 5.0:
            severity = "high"
        elif wasted_val >= 1.0:
            severity = "medium"
        else:
            severity = "low"
        title = "Low Load Inefficient Operation"
        description = (
            f"Machine '{name}' operated below minimum efficient loading for {duration_min:.1f} minutes "
            f"(estimated {wasted_val:.2f} kWh excess energy above benchmark)."
        )
    elif "ABNORMAL_POWER" in primary_reason:
        alert_type = "ABNORMAL_POWER"
        wasted_val = wasted_kwh or 0.0
        if wasted_val >= 5.0:
            severity = "high"
        elif wasted_val >= 1.0:
            severity = "medium"
        else:
            severity = "low"
        title = "Abnormal Power Consumption"
        description = (
            f"Machine '{name}' exhibited active power consumption exceeding baseline curve "
            f"for {duration_min:.1f} minutes (estimated {wasted_val:.2f} kWh excess)."
        )
    else:
        alert_type = primary_reason
        severity = "medium"
        title = f"Energy Anomaly: {primary_reason}"
        description = f"Machine '{name}' triggered {primary_reason} for {duration_min:.1f} minutes."

    recommendation = get_recommendation_for_reason(primary_reason)
    return alert_type, severity, title, description, recommendation


class AlertService:
    def __init__(self, repository: AlertRepository) -> None:
        self._repo = repository

    def create_or_get_for_event(
        self,
        event: EnergyWastageEvent,
        machine: Machine | None = None,
    ) -> tuple[Alert, bool]:
        """Idempotently creates an Alert for a persisted EnergyWastageEvent."""
        machine_name = machine.name if machine is not None else None
        alert_type, severity, title, description, _ = map_event_to_alert_attributes(
            event, machine_name=machine_name
        )

        deterministic_id = uuid5(NAMESPACE_URL, f"orvex:alert:{event.id}")
        occurred_at = (
            event.start_time
            if event.start_time.tzinfo is not None
            else event.start_time.replace(tzinfo=timezone.utc)
        )

        alert_record = Alert(
            id=deterministic_id,
            machine_id=event.machine_id,
            event_id=event.id,
            title=title,
            alert_type=alert_type,
            severity=severity,
            occurred_at=occurred_at,
            description=description,
            status="open",
            resolved_at=None,
        )

        return self._repo.create_or_get_for_event(alert_record)

    def get_alert_by_id(self, alert_id: UUID) -> AlertResponse:
        alert = self._repo.get_by_id(alert_id)
        if alert is None:
            raise AlertNotFoundError(f"Alert with ID {alert_id} not found.")
        return self._map_to_response(alert)

    def list_alerts(
        self,
        *,
        machine_id: UUID | None = None,
        severity: str | None = None,
        alert_type: str | None = None,
        status: str | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        sort_by: str = "occurred_desc",
        limit: int = 50,
        offset: int = 0,
    ) -> AlertListResponse:
        normalized_severity = severity.strip().lower() if severity else None
        if normalized_severity is not None and normalized_severity not in VALID_ALERT_SEVERITIES:
            raise InvalidAlertFilterError(
                f"Invalid severity '{severity}'. Allowed values: {sorted(VALID_ALERT_SEVERITIES)}."
            )

        normalized_status = status.strip().lower() if status else None
        if normalized_status is not None and normalized_status not in VALID_ALERT_STATUSES:
            raise InvalidAlertFilterError(
                f"Invalid status '{status}'. Allowed values: {sorted(VALID_ALERT_STATUSES)}."
            )

        normalized_sort = (sort_by or "occurred_desc").strip().lower()
        if normalized_sort not in VALID_ALERT_SORTS:
            raise InvalidAlertFilterError(
                f"Invalid sort_by '{sort_by}'. Allowed values: {sorted(VALID_ALERT_SORTS)}."
            )

        items, total = self._repo.list_alerts(
            machine_id=machine_id,
            severity=normalized_severity,
            alert_type=alert_type,
            status=normalized_status,
            start_time=start_time,
            end_time=end_time,
            sort_by=normalized_sort,
            limit=limit,
            offset=offset,
        )
        status_counts, severity_counts = self._repo.get_summary_counts(
            machine_id=machine_id,
            alert_type=alert_type,
            start_time=start_time,
            end_time=end_time,
        )
        return AlertListResponse(
            items=[self._map_to_response(a) for a in items],
            total=total,
            limit=limit,
            offset=offset,
            status_counts=status_counts,
            severity_counts=severity_counts,
        )

    def acknowledge_alert(
        self,
        alert_id: UUID,
        *,
        comment: str | None = None,
        assigned_to: str | None = None,
        acknowledged_by: str | None = None,
    ) -> AlertResponse:
        alert = self._repo.get_by_id(alert_id)
        if alert is None:
            raise AlertNotFoundError(f"Alert with ID {alert_id} not found.")

        if alert.status in {"resolved", "dismissed"}:
            raise InvalidAlertTransitionError(
                f"Cannot acknowledge alert in '{alert.status}' status."
            )

        now_utc = datetime.now(timezone.utc)
        cleaned_comment = comment.strip() if comment and comment.strip() else None
        cleaned_assignee = assigned_to.strip() if assigned_to and assigned_to.strip() else None
        cleaned_ack_by = acknowledged_by.strip() if acknowledged_by and acknowledged_by.strip() else None

        if alert.status == "open" or cleaned_comment or cleaned_assignee or cleaned_ack_by:
            updated = self._repo.update_status(
                alert_id,
                "acknowledged",
                resolved_at=None,
                assigned_to=cleaned_assignee or alert.assigned_to,
                acknowledged_at=alert.acknowledged_at or now_utc,
                acknowledged_by=cleaned_ack_by or alert.acknowledged_by,
                triage_notes=cleaned_comment if cleaned_comment is not None else alert.triage_notes,
            )
            if updated is not None:
                alert = updated

        return self._map_to_response(alert)

    def assign_alert(
        self,
        alert_id: UUID,
        *,
        assigned_to: str,
        notes: str | None = None,
    ) -> AlertResponse:
        alert = self._repo.get_by_id(alert_id)
        if alert is None:
            raise AlertNotFoundError(f"Alert with ID {alert_id} not found.")

        cleaned_assignee = assigned_to.strip()
        if not cleaned_assignee:
            raise InvalidAlertFilterError("assigned_to must not be empty.")
        if alert.status in {"resolved", "dismissed"}:
            raise InvalidAlertTransitionError(
                f"Cannot assign alert in '{alert.status}' status."
            )

        cleaned_notes = notes.strip() if notes and notes.strip() else None
        updated = self._repo.update_assignment(
            alert_id,
            assigned_to=cleaned_assignee,
            triage_notes=cleaned_notes if cleaned_notes is not None else alert.triage_notes,
        )
        if updated is not None:
            alert = updated
        return self._map_to_response(alert)

    def resolve_alert(self, alert_id: UUID, *, resolution_notes: str | None = None) -> AlertResponse:
        alert = self._repo.get_by_id(alert_id)
        if alert is None:
            raise AlertNotFoundError(f"Alert with ID {alert_id} not found.")

        if alert.status == "dismissed":
            raise InvalidAlertTransitionError("Cannot resolve a dismissed alert.")

        now_utc = datetime.now(timezone.utc)
        cleaned_notes = (
            resolution_notes.strip() if resolution_notes and resolution_notes.strip() else None
        )
        updated = self._repo.update_status(
            alert_id,
            "resolved",
            resolved_at=alert.resolved_at or now_utc,
            resolution_notes=cleaned_notes if cleaned_notes is not None else alert.resolution_notes,
        )
        if updated is not None:
            alert = updated

        return self._map_to_response(alert)

    def dismiss_alert(self, alert_id: UUID, *, reason: str | None = None) -> AlertResponse:
        alert = self._repo.get_by_id(alert_id)
        if alert is None:
            raise AlertNotFoundError(f"Alert with ID {alert_id} not found.")

        if alert.status == "resolved":
            raise InvalidAlertTransitionError("Cannot dismiss a resolved alert.")

        cleaned_reason = reason.strip() if reason and reason.strip() else None
        updated = self._repo.update_status(
            alert_id,
            "dismissed",
            resolved_at=None,
            triage_notes=cleaned_reason if cleaned_reason is not None else alert.triage_notes,
        )
        if updated is not None:
            alert = updated

        return self._map_to_response(alert)

    @staticmethod
    def _map_to_response(alert: Alert) -> AlertResponse:
        machine = alert.machine
        recommendation = get_recommendation_for_reason(alert.alert_type)
        return AlertResponse(
            id=alert.id,
            machine_id=alert.machine_id,
            machine_identifier=machine.machine_identifier if machine else None,
            machine_name=machine.name if machine else None,
            event_id=alert.event_id,
            alert_type=alert.alert_type,
            severity=alert.severity,
            title=alert.title or alert.alert_type,
            description=alert.description,
            recommendation=recommendation,
            status=alert.status,
            occurred_at=alert.occurred_at,
            resolved_at=alert.resolved_at,
            created_at=alert.created_at,
            assigned_to=getattr(alert, "assigned_to", None),
            acknowledged_at=getattr(alert, "acknowledged_at", None),
            acknowledged_by=getattr(alert, "acknowledged_by", None),
            triage_notes=getattr(alert, "triage_notes", None),
            resolution_notes=getattr(alert, "resolution_notes", None),
        )

