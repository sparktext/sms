"""Audit trail for team management (invites, roles, languages, removals, availability, routing).

Every significant step is recorded twice:
  1. an AccountEvent row (permanent, searchable in Django admin -> Account events), and
  2. one line in the app log ("team.<event> ..."), which ends up in the container logs.

metadata always holds who did it (by_id / by_email) and the workspace (org_id). Never raises:
a failed audit write must not break the action itself.
"""
import logging

logger = logging.getLogger(__name__)


def team_event(request, event_type: str, subject=None, org=None, **meta) -> None:
    try:
        actor = getattr(request, "user", None)
        if actor is not None and not actor.is_authenticated:
            actor = None
        org = org or getattr(actor, "organization", None) or getattr(subject, "organization", None)
        meta = {
            "org_id": getattr(org, "id", None),
            "by_id": getattr(actor, "id", None),
            "by_email": getattr(actor, "email", "") or "",
            **meta,
        }
        details = " ".join(f"{k}={v}" for k, v in meta.items() if k not in ("org_id", "by_id", "by_email"))
        logger.info(
            "team.%s org=%s by=%s subject=%s %s",
            event_type, meta["org_id"], meta["by_email"] or "-", getattr(subject, "email", "-"), details,
        )
        from accounts.signals import log_event
        log_event(subject or actor, event_type, request=request, **meta)
    except Exception:
        logger.exception("Could not record team event %s", event_type)
