from typing import List
from uuid import UUID
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.deps import require_admin

from app.core.database import get_db
from app.core.rate_limit import rate_limiter
from app.features.report_export.service import build_report_pdf, BUILDERS
from app.features.report_export.analytics_pdf import ANALYSIS_KINDS, build_analysis_pdf
from app.features.plm.models import Plm

# PDF rendering is CPU-bound; one factory NAT address can host several devices, so the cap is generous.
router = APIRouter(prefix='/reports', tags=['Canonical Printable Reports'],
                   dependencies=[Depends(rate_limiter('report_pdf', 60, 60))])


@router.get('/pdf/analysis/{kind}')
def analysis_pdf(
    kind: str,
    year: int | None = None,
    month: int | None = None,
    buyer_id: UUID | None = None,
    supplier_id: UUID | None = None,
    db: Session = Depends(get_db),
):
    if kind not in ANALYSIS_KINDS:
        raise HTTPException(status_code=404, detail='Unknown analysis report')
    try:
        pdf = build_analysis_pdf(db, kind, year=year, month=month, buyer_id=buyer_id, supplier_id=supplier_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    filename = f"interfab-{kind}-{year or 'all'}-{month or 'all'}.pdf"
    return Response(
        content=pdf,
        media_type='application/pdf',
        headers={'Content-Disposition': f'inline; filename="{filename}"'},
    )


class TablePdfIn(BaseModel):
    title: str = Field(max_length=200)
    note: str = Field(default='', max_length=600)
    header: List[str] = Field(min_length=1, max_length=40)
    rows: List[List[str]] = Field(max_length=2000)
    filename: str = Field(default='report', max_length=80)


@router.post('/pdf/table')
def table_pdf(payload: TablePdfIn, _=Depends(require_admin())):
    """Print an Analysis Report table (e.g. supplier-wise correlation) exactly as the Dashboard shows it."""
    from app.features.report_export.paper_forms import table_report_pdf

    pdf = table_report_pdf(payload.title, payload.header, payload.rows, payload.note)
    safe = ''.join(ch if ch.isalnum() or ch in ('-', '_') else '-' for ch in payload.filename) or 'report'
    return Response(content=pdf, media_type='application/pdf',
                    headers={'Content-Disposition': f'inline; filename="{safe}.pdf"'})


@router.get('/pdf/{module}/{plm_id}')
def report_pdf(module: str, plm_id: UUID, db: Session = Depends(get_db)):
    if module not in BUILDERS:
        raise HTTPException(status_code=404, detail='Unknown report module')
    try:
        pdf = build_report_pdf(db, module, plm_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    plm = db.query(Plm).get(plm_id)
    safe_code = ''.join(ch if ch.isalnum() or ch in ('-','_') else '-' for ch in ((plm.plm_code if plm else None) or 'PLM'))
    return Response(
        content=pdf,
        media_type='application/pdf',
        headers={'Content-Disposition': f'inline; filename="{module}-{safe_code}.pdf"'},
    )
