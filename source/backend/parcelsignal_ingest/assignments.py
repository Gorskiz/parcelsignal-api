"""Account-owned appraisal drafts with optimistic concurrency and honest outcomes."""
from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import date
from typing import Any, Iterator, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from . import db

MAX_DOCUMENT_BYTES = 2_000_000
DDL = """
CREATE TABLE IF NOT EXISTS appraisal_assignments (
    account_email TEXT NOT NULL,
    assignment_id UUID NOT NULL,
    revision BIGINT NOT NULL CHECK (revision > 0),
    document JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (account_email, assignment_id)
)
"""


class WorkflowEvaluation(BaseModel):
    model_config = ConfigDict(extra='forbid')
    usable: bool
    researchMinutes: float | None = Field(default=None, ge=0, le=100_000)
    formattingMinutes: float | None = Field(default=None, ge=0, le=100_000)
    usualMinutes: float | None = Field(default=None, gt=0, le=100_000)
    corrections: int | None = Field(default=None, ge=0, le=10_000)
    recordedAt: str | None = None


class AssignmentDocument(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: UUID
    subject: dict[str, Any]
    fileRef: str = Field(default='', max_length=160)
    effectiveDate: date
    workflow: Literal['residential_resale', 'small_income'] = 'residential_resale'
    notes: str = Field(default='', max_length=100_000)
    reviewed: list[str] = Field(default_factory=list, max_length=200)
    income: dict[str, str] = Field(default_factory=dict, max_length=30)
    comparableDraft: dict[str, Any] | None = None
    evaluation: WorkflowEvaluation | None = None
    updatedAt: str | None = None
    revision: int | None = None
    createdAt: str | None = None

    @field_validator('subject')
    @classmethod
    def validate_subject(cls, value):
        has_pid = isinstance(value.get('pid'), str) and 1 <= len(value['pid']) <= 64
        has_aan = isinstance(value.get('id'), str) and len(value['id']) == 8 and value['id'].isascii() and value['id'].isdigit()
        if not has_pid and not has_aan:
            raise ValueError('A subject PID or eight-digit AAN is required.')
        if not isinstance(value.get('address'), str) or not 1 <= len(value['address']) <= 2000:
            raise ValueError('A subject address is required.')
        return value


class AssignmentSave(BaseModel):
    model_config = ConfigDict(extra='forbid')
    expectedRevision: int = Field(ge=0)
    document: AssignmentDocument


class AssignmentConflict(Exception):
    def __init__(self, current):
        self.current = current


@contextmanager
def assignment_db() -> Iterator[Any]:
    with db.connection() as con:
        con.execute(DDL)
        con.execute('CREATE INDEX IF NOT EXISTS appraisal_assignments_account_updated ON appraisal_assignments (account_email, updated_at DESC)')
        yield con


def row_document(row):
    if not row:
        return None
    document = dict(row['document'])
    return {**document, 'revision': int(row['revision']), 'updatedAt': row['updated_at'].isoformat(), 'createdAt': row['created_at'].isoformat()}


def list_assignments(email):
    # Search results and logos are fetched only when an assignment is resumed.
    with assignment_db() as con:
        rows = con.execute("SELECT assignment_id, revision, created_at, updated_at, document - 'comparableDraft' AS document FROM appraisal_assignments WHERE account_email = %s ORDER BY updated_at DESC", (email,)).fetchall()
    return [row_document(row) for row in rows]


def get_assignment(email, assignment_id):
    with assignment_db() as con:
        return row_document(con.execute('SELECT * FROM appraisal_assignments WHERE account_email = %s AND assignment_id = %s', (email, assignment_id)).fetchone())


def save_assignment(email, assignment_id, request: AssignmentSave):
    document = request.document.model_dump(mode='json', exclude={'revision', 'createdAt', 'updatedAt'})
    encoded = json.dumps(document, allow_nan=False)
    if len(encoded.encode('utf-8')) > MAX_DOCUMENT_BYTES:
        raise ValueError('Assignment exceeds the 2 MB save limit. Reduce the embedded logo or imported evidence.')
    with assignment_db() as con, con.transaction():
        if request.expectedRevision == 0:
            row = con.execute('INSERT INTO appraisal_assignments (account_email, assignment_id, revision, document) VALUES (%s, %s, 1, %s::jsonb) ON CONFLICT DO NOTHING RETURNING *', (email, assignment_id, encoded)).fetchone()
        else:
            row = con.execute('UPDATE appraisal_assignments SET document = %s::jsonb, revision = revision + 1, updated_at = now() WHERE account_email = %s AND assignment_id = %s AND revision = %s RETURNING *', (encoded, email, assignment_id, request.expectedRevision)).fetchone()
        if row:
            return row_document(row)
        current = row_document(con.execute('SELECT * FROM appraisal_assignments WHERE account_email = %s AND assignment_id = %s', (email, assignment_id)).fetchone())
        # Retrying an unknown response is safe when this exact document won.
        if current and {k: v for k, v in current.items() if k not in {'revision', 'createdAt', 'updatedAt'}} == document:
            return current
        raise AssignmentConflict(current)


def summarize_evaluations(documents):
    evaluations = [d['evaluation'] for d in documents if d.get('evaluation')]
    usable = [e for e in evaluations if e['usable']]
    measured = [e['researchMinutes'] + e['formattingMinutes'] for e in usable if e.get('researchMinutes') is not None and e.get('formattingMinutes') is not None]
    paired = [e['usualMinutes'] - e['researchMinutes'] - e['formattingMinutes'] for e in usable if e.get('usualMinutes') is not None and e.get('researchMinutes') is not None and e.get('formattingMinutes') is not None]
    def median(values):
        values = sorted(values)
        n = len(values)
        return (values[(n-1)//2] + values[n//2])/2 if n else None
    return {'evaluatedCount': len(evaluations), 'usableCount': len(usable), 'timedCount': len(measured), 'pairedCount': len(paired), 'medianWorkMinutes': median(measured), 'medianSavedMinutes': median(paired), 'basis': 'Optional, self-reported completed assignments. Work time includes research and reformatting; savings require a user-supplied comparison time.'}
