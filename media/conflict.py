from enum import Enum


class ConflictReason(Enum):
    CONFLICT = 'delivery-conflict'
    PENDING = 'pending'


class DeliveryConflict(Exception):
    """A switch was blocked because an old response might still write differing bytes."""

    status = 409

    def __init__(self, reason: ConflictReason, message: str | None = None):
        self.reason = reason
        if message is None:
            if reason is ConflictReason.PENDING:
                message = '仍有未写出的旧正文可能发出异文，请稍后重试接替'
            else:
                message = '旧响应已经或可能写出异文，接替与已有交付冲突'
        super().__init__(message)
