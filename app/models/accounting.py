from sqlalchemy import JSON, Column, DateTime, ForeignKey, Table, Uuid, func

from app.database.base import Base

metadata = Base.metadata


def workflow_table(name, parent=None):
    keys = [ForeignKey(parent.c.id)] if parent is not None else []
    return Table(
        name, metadata, Column("id", Uuid, *keys, primary_key=True),
        Column("actor", Uuid, ForeignKey("admins.id"), nullable=False), Column("data", JSON, nullable=False),
        Column("created_at", DateTime(timezone=True), server_default=func.now()),
    )


evidence = workflow_table("accounting_evidence")
cases = workflow_table("accounting_cases")
evidence_reviews = workflow_table("accounting_evidence_reviews", evidence)
decisions = workflow_table("accounting_decisions", cases)
