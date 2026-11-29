import hmac
import re
from datetime import datetime
from typing import List
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import require_admin, CurrentUser
from app.core.security import (
    access_code_lookup, hash_secret, verify_secret, generate_access_code, create_token,
)
from app.core.config import settings
from app.core.rate_limit import rate_limiter
from app.features.audit.service import record_audit
from app.features.auth import models, schemas

router = APIRouter(prefix="/auth", tags=["Auth"])

# Current code format always has a lookup digest, so it never needs the slow legacy bcrypt scan.
_NEW_CODE = re.compile(r"[A-Z]{2}-[A-HJ-NP-Z2-9]{8}")


# ---------------- Admin auth ----------------
@router.post("/admin/register", response_model=schemas.AccessCodeOut, include_in_schema=True,
             dependencies=[Depends(rate_limiter("admin_register", 5, 300))])
def register_admin(payload: schemas.AdminUserCreate, db: Session = Depends(get_db)):
    """
    Requires ADMIN_SETUP_SECRET (set in .env) - only someone who knows this secret can
    create an admin account, whether it's the first one or a later one. This route stays
    open (not behind a login) since there's no admin to log in as before the first one exists,
    but the secret keeps it from being public.
    """
    if not settings.admin_setup_enabled:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin registration is disabled on this server")
    if not hmac.compare_digest(payload.setup_secret.encode(), settings.ADMIN_SETUP_SECRET.encode()):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid setup secret")

    existing = db.query(models.AdminUser).filter(models.AdminUser.email == payload.email).first()
    if existing:
        raise HTTPException(status_code=400, detail="Email already registered")

    admin = models.AdminUser(
        email=payload.email,
        password_hash=hash_secret(payload.password),
        full_name=payload.full_name,
    )
    db.add(admin)
    db.commit()
    db.refresh(admin)
    return {
        "id": admin.id, "role": "admin", "label": admin.full_name,
        "is_active": True, "expires_at": None, "last_used_at": None, "created_at": admin.created_at,
    }


@router.post("/admin/login", response_model=schemas.TokenResponse, dependencies=[Depends(rate_limiter("admin_login", 10, 60, global_max_hits=200))])
def admin_login(payload: schemas.AdminLoginRequest, db: Session = Depends(get_db)):
    admin = db.query(models.AdminUser).filter(models.AdminUser.email == payload.email).first()
    if not admin or not verify_secret(payload.password, admin.password_hash) or not admin.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials")

    token = create_token(
        subject=str(admin.id),
        extra_claims={"role": "admin", "is_admin": True, "label": admin.full_name},
        expires_minutes=settings.ADMIN_TOKEN_EXPIRE_MINUTES,
    )
    return {"access_token": token, "role": "admin", "label": admin.full_name}


# ---------------- Access codes (admin manages, app logs in) ----------------
@router.post("/access-codes", response_model=schemas.AccessCodeCreated)
def create_access_code(
    payload: schemas.AccessCodeCreate,
    db: Session = Depends(get_db),
    admin: CurrentUser = Depends(require_admin()),
):
    plain_code = generate_access_code(prefix=payload.role[:2].upper())
    row = models.AccessCode(
        code_hash=hash_secret(plain_code),
        code_lookup=access_code_lookup(plain_code),
        role=payload.role,
        label=payload.label,
        expires_at=payload.expires_at,
        created_by_admin_id=UUID(admin.sub),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return {"id": row.id, "role": row.role, "label": row.label, "plain_code": plain_code}


@router.get("/access-codes", response_model=List[schemas.AccessCodeOut])
def list_access_codes(db: Session = Depends(get_db), admin: CurrentUser = Depends(require_admin())):
    return db.query(models.AccessCode).order_by(models.AccessCode.updated_at.desc(), models.AccessCode.created_at.desc()).all()


@router.delete("/access-codes/{code_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_access_code(code_id: UUID, db: Session = Depends(get_db), admin: CurrentUser = Depends(require_admin())):
    row = db.query(models.AccessCode).filter(models.AccessCode.id == code_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Access code not found")
    record_audit(db, admin, action="access_code_deleted", entity_type="access_code", entity_id=row.id,
                 summary=f"{row.role} code '{row.label or '-'}' deleted")
    db.delete(row)
    db.commit()


@router.patch("/access-codes/{code_id}/status", response_model=schemas.AccessCodeOut)
def set_access_code_status(
    code_id: UUID,
    payload: schemas.AccessCodeStatusUpdate,
    db: Session = Depends(get_db),
    admin: CurrentUser = Depends(require_admin()),
):
    """Active codes can log in; blocked codes are refused at login and on every authenticated request."""
    row = db.query(models.AccessCode).filter(models.AccessCode.id == code_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Access code not found")
    if row.is_active != payload.is_active:
        row.is_active = payload.is_active
        record_audit(db, admin, action="access_code_activated" if payload.is_active else "access_code_blocked",
                     entity_type="access_code", entity_id=row.id,
                     summary=f"{row.role} code '{row.label or '-'}' {'activated' if payload.is_active else 'blocked'}")
        db.commit()
        db.refresh(row)
    return row


@router.patch("/access-codes/{code_id}/deactivate", response_model=schemas.AccessCodeOut)
def deactivate_access_code(code_id: UUID, db: Session = Depends(get_db), admin: CurrentUser = Depends(require_admin())):
    """Legacy: prefer DELETE. Kept so older dashboard builds still work."""
    row = db.query(models.AccessCode).filter(models.AccessCode.id == code_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Access code not found")
    row.is_active = False
    db.commit()
    db.refresh(row)
    return row


@router.post("/app/login", response_model=schemas.TokenResponse, dependencies=[Depends(rate_limiter("app_login", 20, 60, global_max_hits=300))])
def app_login(payload: schemas.AppLoginRequest, db: Session = Depends(get_db)):
    """Flutter app calls this with the role-based code the admin generated."""
    lookup = access_code_lookup(payload.code)
    matched = None
    row = db.query(models.AccessCode).filter(models.AccessCode.code_lookup == lookup).first()
    if row and (verify_secret(payload.code.strip().upper(), row.code_hash) or verify_secret(payload.code, row.code_hash)):
        matched = row
    if matched is None and not _NEW_CODE.fullmatch(payload.code.strip().upper()):
        # Codes created before code_lookup existed: scan once, then backfill the digest.
        legacy = db.query(models.AccessCode).filter(
            models.AccessCode.is_active == True,  # noqa: E712
            models.AccessCode.code_lookup.is_(None),
        ).all()
        for c in legacy:
            if verify_secret(payload.code, c.code_hash) or verify_secret(payload.code.strip().upper(), c.code_hash):
                matched = c
                matched.code_lookup = lookup
                break

    if not matched:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or inactive code")

    if not matched.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This access code is blocked. Contact the admin.")

    if matched.expires_at and matched.expires_at < datetime.utcnow():
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="This code has expired")

    matched.last_used_at = datetime.utcnow()
    db.commit()

    token = create_token(
        subject=str(matched.id),
        extra_claims={"role": matched.role, "is_admin": False, "label": matched.label},
        expires_minutes=settings.APP_TOKEN_EXPIRE_MINUTES,
    )
    return {"access_token": token, "role": matched.role, "label": matched.label}
