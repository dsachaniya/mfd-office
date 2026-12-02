"""SMS (package P39): the firm's DLT-registered templates.

In India every commercial SMS must match a template registered on a DLT platform (Jio, Airtel,
Vodafone Idea, BSNL …) under the sender's principal entity id; the operator drops a text that does
not match. `sms_templates` keeps the firm's registered templates: the DLT template id, the text with
`{#var#}` where a value goes, its DLT category and the kinds of message it may carry. The SMS channel
picks the template whose text matches the message (app/integrations/sms.py).
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, CheckConstraint, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base

DLT_CATEGORIES = ("transactional", "service_implicit", "service_explicit", "promotional")


class SmsTemplate(Base):
    __tablename__ = "sms_templates"
    __table_args__ = (
        UniqueConstraint("firm_id", "dlt_template_id", name="uq_sms_templates_firm_dlt_template"),
        CheckConstraint(f"category IN ({', '.join(repr(c) for c in DLT_CATEGORIES)})", name="ck_sms_templates_category"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    dlt_template_id: Mapped[str] = mapped_column(String(30))
    body: Mapped[str] = mapped_column(Text)  # the registered text with {#var#} for each value
    category: Mapped[str] = mapped_column(String(20), default="service_implicit")
    uses: Mapped[list] = mapped_column(JSON, default=list)  # campaign, greeting, reminder, report
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
