"""PII field encryption: PANs (AES-SIV, exact matches still work) and bank account numbers (Fernet,
last four in clear)

Widens the five columns to text, then encrypts every plain value in batches and masks PANs in stored
import logs. Re-running is a no-op. Unlike the other revisions this one imports the app, because the
encryption keys and ciphers live there (app/crypto_fields.py, app/scripts/encrypt_pii.py): set
PII_SIV_KEYS and DATA_KEYS in staging and production before it runs (ALLOW_DEV_KEYS=1 derives them
on a developer machine). It is strict: it stops if any row would stay plain.

Revision ID: b7c2e91f4a10
Revises: 87ad25900e9c
Create Date: 2026-12-01 10:30:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b7c2e91f4a10'
down_revision: Union[str, Sequence[str], None] = '87ad25900e9c'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

COLUMNS = (
    ("clients", "pan", sa.String(length=10), True),
    ("bank_accounts", "account_no", sa.String(length=30), False),
    ("folio_details", "pan", sa.String(length=10), True),
    ("folio_details", "guardian_pan", sa.String(length=10), True),
    ("folio_joint_holders", "pan", sa.String(length=10), True),
)


def upgrade() -> None:
    for table, column, old, nullable in COLUMNS:
        op.alter_column(table, column, existing_type=old, type_=sa.Text(), existing_nullable=nullable)
    from app.scripts.encrypt_pii import encrypt_existing

    encrypt_existing(op.get_bind())


def downgrade() -> None:
    from app.scripts.encrypt_pii import decrypt_existing

    decrypt_existing(op.get_bind())
    for table, column, old, nullable in COLUMNS:
        op.alter_column(table, column, existing_type=sa.Text(), type_=old, existing_nullable=nullable)
