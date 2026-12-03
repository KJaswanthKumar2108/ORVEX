from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import case, func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, joinedload

from app.db.models import Alert, Machine


class AlertRepositoryError(RuntimeError):
    """Raised when an alert database operation fails."""


class AlertNotFoundError(AlertRepositoryError):
    """Raised when an alert does not exist."""


class AlertRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def get_by_id(self, alert_id: UUID) -> Alert | None:
        stmt = (
            select(Alert)
            .options(joinedload(Alert.machine))
            .where(Alert.id == alert_id)
        )
        return self._session.scalar(stmt)

    def get_by_event_id(self, event_id: UUID) -> Alert | None:
        stmt = (
            select(Alert)
            .options(joinedload(Alert.machine))
            .where(Alert.event_id == event_id)
        )
        return self._session.scalar(stmt)

    def create(self, alert: Alert) -> Alert:
        self._session.add(alert)
        try:
            self._session.commit()
            self._session.refresh(alert)
            return alert
        except SQLAlchemyError as error:
            self._session.rollback()
            raise AlertRepositoryError("Failed to persist alert.") from error

    def create_or_get_for_event(self, alert: Alert) -> tuple[Alert, bool]:
        """Idempotently insert an alert for an event or return the existing one."""
        if alert.event_id is not None:
            existing = self.get_by_event_id(alert.event_id)
            if existing is not None:
                return existing, False

        # Also check by deterministic ID
        existing_by_id = self.get_by_id(alert.id)
        if existing_by_id is not None:
            return existing_by_id, False

        self._session.add(alert)
        try:
            self._session.commit()
            self._session.refresh(alert)
            return alert, True
        except IntegrityError:
            self._session.rollback()
            # Concurrent insert or duplicate occurred; fetch existing
            if alert.event_id is not None:
                existing = self.get_by_event_id(alert.event_id)
                if existing is not None:
                    return existing, False
            existing_by_id = self.get_by_id(alert.id)
            if existing_by_id is not None:
                return existing_by_id, False
            raise AlertRepositoryError("Integrity error persisting alert.")
        except SQLAlchemyError as error:
            self._session.rollback()
            raise AlertRepositoryError("Failed to create alert.") from error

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
    ) -> tuple[list[Alert], int]:
        filters = []
        if machine_id is not None:
            filters.append(Alert.machine_id == machine_id)
        if severity is not None:
            filters.append(Alert.severity == severity.lower())
        if alert_type is not None:
            filters.append(Alert.alert_type.ilike(f"%{alert_type}%"))
        if status is not None:
            filters.append(Alert.status == status.lower())
        if start_time is not None:
            filters.append(Alert.occurred_at >= start_time)
        if end_time is not None:
            filters.append(Alert.occurred_at <= end_time)

        # Count total
        count_stmt = select(func.count(Alert.id)).where(*filters)
        total = self._session.scalar(count_stmt) or 0

        # Ordering
        if sort_by == "occurred_asc":
            order_clauses = (Alert.occurred_at.asc(), Alert.id.asc())
        elif sort_by == "severity":
            severity_weight = case(
                (Alert.severity == "critical", 5),
                (Alert.severity == "high", 4),
                (Alert.severity == "medium", 3),
                (Alert.severity == "low", 2),
                (Alert.severity == "info", 1),
                else_=0,
            )
            order_clauses = (severity_weight.desc(), Alert.occurred_at.desc(), Alert.id.desc())
        else:
            order_clauses = (Alert.occurred_at.desc(), Alert.id.desc())

        # Query items
        stmt = (
            select(Alert)
            .options(joinedload(Alert.machine))
            .where(*filters)
            .order_by(*order_clauses)
            .limit(limit)
            .offset(offset)
        )
        items = list(self._session.scalars(stmt).all())
        return items, total

    def get_summary_counts(
        self,
        *,
        machine_id: UUID | None = None,
        alert_type: str | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
    ) -> tuple[dict[str, int], dict[str, int]]:
        """Computes actual persisted status and severity counts for the given scope."""
        base_filters = []
        if machine_id is not None:
            base_filters.append(Alert.machine_id == machine_id)
        if alert_type is not None:
            base_filters.append(Alert.alert_type.ilike(f"%{alert_type}%"))
        if start_time is not None:
            base_filters.append(Alert.occurred_at >= start_time)
        if end_time is not None:
            base_filters.append(Alert.occurred_at <= end_time)

        status_counts: dict[str, int] = {"open": 0, "acknowledged": 0, "resolved": 0, "dismissed": 0}
        for row_status, cnt in self._session.execute(
            select(Alert.status, func.count(Alert.id)).where(*base_filters).group_by(Alert.status)
        ):
            status_counts[str(row_status)] = int(cnt)

        severity_counts: dict[str, int] = {"critical": 0, "high": 0, "medium": 0, "low": 0, "info": 0}
        active_filters = [*base_filters, Alert.status.in_(["open", "acknowledged"])]
        for row_sev, cnt in self._session.execute(
            select(Alert.severity, func.count(Alert.id)).where(*active_filters).group_by(Alert.severity)
        ):
            severity_counts[str(row_sev)] = int(cnt)

        return status_counts, severity_counts

    def update_status(
        self,
        alert_id: UUID,
        new_status: str,
        resolved_at: datetime | None = None,
        *,
        assigned_to: str | None = None,
        acknowledged_at: datetime | None = None,
        acknowledged_by: str | None = None,
        triage_notes: str | None = None,
        resolution_notes: str | None = None,
    ) -> Alert | None:
        alert = self.get_by_id(alert_id)
        if alert is None:
            return None

        alert.status = new_status
        alert.resolved_at = resolved_at
        if assigned_to is not None:
            alert.assigned_to = assigned_to
        if acknowledged_at is not None:
            alert.acknowledged_at = acknowledged_at
        if acknowledged_by is not None:
            alert.acknowledged_by = acknowledged_by
        if triage_notes is not None:
            alert.triage_notes = triage_notes
        if resolution_notes is not None:
            alert.resolution_notes = resolution_notes
        try:
            self._session.commit()
            self._session.refresh(alert)
            return alert
        except SQLAlchemyError as error:
            self._session.rollback()
            raise AlertRepositoryError(f"Failed to update alert {alert_id} status.") from error

    def update_assignment(
        self,
        alert_id: UUID,
        *,
        assigned_to: str,
        triage_notes: str | None = None,
    ) -> Alert | None:
        alert = self.get_by_id(alert_id)
        if alert is None:
            return None

        alert.assigned_to = assigned_to
        if triage_notes is not None:
            alert.triage_notes = triage_notes
        try:
            self._session.commit()
            self._session.refresh(alert)
            return alert
        except SQLAlchemyError as error:
            self._session.rollback()
            raise AlertRepositoryError(f"Failed to assign alert {alert_id}.") from error

