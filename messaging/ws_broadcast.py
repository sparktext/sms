import asyncio
import logging
import threading
from contextlib import contextmanager
from typing import Any

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer

logger = logging.getLogger(__name__)

# If the channel layer (Redis) can't be reached, each send waits seconds for the connection to fail. After one
# failure, live updates are skipped for a short while instead, so a missing Redis never slows saving or sending.
LAYER_RETRY_AFTER = 30.0
_layer_down_until = 0.0
_layer_lock = threading.Lock()


def send_to_group(channel_layer, group: str, message: dict) -> None:
    """group_send from sync code, skipped while the channel layer is known to be down. Raises on a fresh failure
    (callers log it); later calls within LAYER_RETRY_AFTER seconds return at once."""
    global _layer_down_until
    import time
    if time.monotonic() < _layer_down_until:
        return
    try:
        async_to_sync(channel_layer.group_send)(group, message)
    except Exception:
        with _layer_lock:
            _layer_down_until = time.monotonic() + LAYER_RETRY_AFTER
        logger.warning("Channel layer unreachable: live updates paused for %ds (is Redis running?)",
                       int(LAYER_RETRY_AFTER))
        raise


def broadcast_chat_event(conversation_id: int, payload: dict[str, Any]) -> None:
    """
    Broadcasts a real-time event to all WebSocket clients connected to `chat_<conversation_id>`.
    Works seamlessly from both synchronous code (Django views, workers) and async event loops.

    Example payloads:
    1. New message:
       {
           "event": "new_message",
           "message": {
               "id": 101,
               "body": "Hello!",
               "direction": "inbound",
               "sender_type": "customer",
               "created_at": "10:30 AM",
               "status": "received"
           }
       }

    2. Delivery status update:
       {
           "event": "status_update",
           "message_id": 101,
           "status": "delivered"
       }
    """
    try:
        channel_layer = get_channel_layer()
        if not channel_layer:
            return

        message_dict = {
            "type": "chat_message",
            "payload": payload,
        }

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop and loop.is_running():
            # Running inside an active asyncio event loop
            asyncio.create_task(channel_layer.group_send(f"chat_{conversation_id}", message_dict))
        else:
            # Synchronous Django view or thread
            send_to_group(channel_layer, f"chat_{conversation_id}",
                message_dict,
            )
    except Exception as exc:
        logger.warning(
            "WebSocket broadcast error for conversation %s: %s",
            conversation_id,
            exc,
            exc_info=False,
        )


async def async_broadcast_chat_event(conversation_id: int, payload: dict[str, Any]) -> None:
    """
    Direct coroutine broadcast for async views and consumers.
    """
    try:
        channel_layer = get_channel_layer()
        if not channel_layer:
            return

        await channel_layer.group_send(
            f"chat_{conversation_id}",
            {
                "type": "chat_message",
                "payload": payload,
            },
        )
    except Exception as exc:
        logger.warning(
            "Async WebSocket broadcast error for conversation %s: %s",
            conversation_id,
            exc,
            exc_info=False,
        )


def broadcast_inbox_event(org_id: int, payload: dict[str, Any]) -> None:
    """
    Broadcasts an inbox update event to all connected sidebar clients in `inbox_<org_id>`.
    """
    try:
        channel_layer = get_channel_layer()
        if not channel_layer:
            return

        message_dict = {
            "type": "inbox_update",
            "payload": payload,
        }

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop and loop.is_running():
            asyncio.create_task(channel_layer.group_send(f"inbox_{org_id}", message_dict))
        else:
            send_to_group(channel_layer, f"inbox_{org_id}",
                message_dict,
            )
    except Exception as exc:
        logger.warning(
            "WebSocket broadcast error for inbox %s: %s",
            org_id,
            exc,
            exc_info=False,
        )


async def async_broadcast_inbox_event(org_id: int, payload: dict[str, Any]) -> None:
    """
    Direct coroutine broadcast for inbox updates.
    """
    try:
        channel_layer = get_channel_layer()
        if not channel_layer:
            return

        await channel_layer.group_send(
            f"inbox_{org_id}",
            {
                "type": "inbox_update",
                "payload": payload,
            },
        )
    except Exception as exc:
        logger.warning(
            "Async WebSocket broadcast error for inbox %s: %s",
            org_id,
            exc,
            exc_info=False,
        )


def broadcast_user_event(user_id: int, payload: dict[str, Any]) -> None:
    """
    Broadcasts a personal notification event directly to a specific user across any of their open browser tabs.
    Delivered via group `user_<user_id>`.
    """
    try:
        channel_layer = get_channel_layer()
        if not channel_layer:
            return

        message_dict = {
            "type": "inbox_update",
            "payload": payload,
        }

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop and loop.is_running():
            asyncio.create_task(channel_layer.group_send(f"user_{user_id}", message_dict))
        else:
            send_to_group(channel_layer, f"user_{user_id}",
                message_dict,
            )
    except Exception as exc:
        logger.warning(
            "WebSocket broadcast error for user %s: %s",
            user_id,
            exc,
            exc_info=False,
        )


async def async_broadcast_user_event(user_id: int, payload: dict[str, Any]) -> None:
    """
    Async coroutine broadcast for personal user events.
    """
    try:
        channel_layer = get_channel_layer()
        if not channel_layer:
            return

        await channel_layer.group_send(
            f"user_{user_id}",
            {
                "type": "inbox_update",
                "payload": payload,
            },
        )
    except Exception as exc:
        logger.warning(
            "Async WebSocket broadcast error for user %s: %s",
            user_id,
            exc,
            exc_info=False,
        )




_refresh_batch = threading.local()


@contextmanager
def batched_dashboard_refresh():
    """Inside this block, dashboard refreshes are collected and sent once per workspace at the end, e.g. when a
    sync imports many leads (one refresh instead of one per lead, and no waiting on the channel layer per lead)."""
    outer = getattr(_refresh_batch, "orgs", None)
    if outer is not None:                      # already batching: the outermost block sends
        yield
        return
    _refresh_batch.orgs = set()
    try:
        yield
    finally:
        orgs, _refresh_batch.orgs = _refresh_batch.orgs, None
        for org_id in orgs:
            try:
                broadcast_inbox_event(org_id, {"event": "dashboard_refresh"})
            except Exception as exc:
                logger.warning("Dashboard refresh broadcast failed for org %s: %s", org_id, exc)


def broadcast_dashboard_refresh(org_id) -> None:
    """Tell open dashboards something they show changed (an opt-out, availability, leads deleted): they re-fetch.
    Sent after the change is saved, so the dashboard reads the new numbers."""
    if not org_id:
        return
    batch = getattr(_refresh_batch, "orgs", None)
    if batch is not None:
        batch.add(org_id)
        return
    from django.db import transaction

    def _send():
        try:
            broadcast_inbox_event(org_id, {"event": "dashboard_refresh"})
        except Exception as exc:
            logger.warning("Dashboard refresh broadcast failed for org %s: %s", org_id, exc)

    transaction.on_commit(_send)
