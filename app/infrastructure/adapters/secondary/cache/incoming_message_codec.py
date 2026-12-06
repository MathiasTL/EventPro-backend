"""JSON de un mensaje entrante guardado en el buffer de agrupación (sin dependencias de Redis)."""

import json
from datetime import datetime
from typing import Any

from app.application.dtos.gateway_event_dto import (
    ConversationSnapshot,
    IncomingClientMessage,
    MessageDetails,
)
from app.application.dtos.messaging_dto import (
    ConversationLifecycle,
    ConversationStatus,
    MessageAttachment,
    MessageSender,
)
from app.application.ports.output.incoming_message_buffer_port import BufferedMessage
from app.domain.value_objects.outbox import DeliveryStatus
from app.domain.value_objects.phone_number import PhoneNumber


def encode_entry(message: IncomingClientMessage, received_at: datetime) -> str:
    return json.dumps(
        {
            "received_at": received_at.isoformat(),
            "external_message_id": message.external_message_id,
            "conversation_id": message.conversation_id,
            "conversation_status": message.conversation_status.value,
            "sender_phone": message.sender_phone.value,
            "content": message.content,
            "is_private": message.is_private,
            "snapshot": _encode_snapshot(message.snapshot),
            "details": _encode_details(message.details),
        },
        ensure_ascii=False,
    )


def decode_entry(raw: str | bytes) -> BufferedMessage:
    """Lanza ``ValueError``, ``KeyError`` o ``TypeError`` si el texto no es una entrada válida."""

    data = json.loads(raw)
    message = IncomingClientMessage(
        external_message_id=data["external_message_id"],
        conversation_id=data["conversation_id"],
        conversation_status=ConversationStatus(data["conversation_status"]),
        sender_phone=PhoneNumber(data["sender_phone"]),
        content=data["content"],
        is_private=data["is_private"],
        snapshot=_decode_snapshot(data["snapshot"]),
        details=_decode_details(data["details"]),
    )
    return BufferedMessage(message, datetime.fromisoformat(data["received_at"]))


def _encode_snapshot(snapshot: ConversationSnapshot | None) -> dict[str, Any] | None:
    if snapshot is None:
        return None
    return {
        "lifecycle": snapshot.lifecycle.value,
        "unread_count": snapshot.unread_count,
        "can_reply": snapshot.can_reply,
        "contact_phone": snapshot.contact_phone.value if snapshot.contact_phone else None,
        "contact_name": snapshot.contact_name,
    }


def _decode_snapshot(data: dict[str, Any] | None) -> ConversationSnapshot | None:
    if data is None:
        return None
    phone = data["contact_phone"]
    return ConversationSnapshot(
        lifecycle=ConversationLifecycle(data["lifecycle"]),
        unread_count=data["unread_count"],
        can_reply=data["can_reply"],
        contact_phone=PhoneNumber(phone) if phone is not None else None,
        contact_name=data["contact_name"],
    )


def _encode_details(details: MessageDetails) -> dict[str, Any]:
    return {
        "sent_at": details.sent_at.isoformat() if details.sent_at else None,
        "sender": details.sender.value if details.sender else None,
        "sender_name": details.sender_name,
        "attachments": [
            {
                "attachment_id": item.attachment_id,
                "file_type": item.file_type,
                "content_type": item.content_type,
                "extension": item.extension,
                "file_size": item.file_size,
                "filename": item.filename,
            }
            for item in details.attachments
        ],
        "delivery_status": details.delivery_status.value if details.delivery_status else None,
        "error": details.error,
    }


def _decode_details(data: dict[str, Any]) -> MessageDetails:
    sent_at = data["sent_at"]
    sender = data["sender"]
    status = data["delivery_status"]
    return MessageDetails(
        sent_at=datetime.fromisoformat(sent_at) if sent_at is not None else None,
        sender=MessageSender(sender) if sender is not None else None,
        sender_name=data["sender_name"],
        attachments=tuple(MessageAttachment(**item) for item in data["attachments"]),
        delivery_status=DeliveryStatus(status) if status is not None else None,
        error=data["error"],
    )
