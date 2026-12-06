import csv
import io
import sqlite3
from pathlib import Path

from fastapi import APIRouter, Depends, Form, HTTPException, UploadFile
from fastapi.responses import Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import models
from ..database import engine, get_db
from ..permissions import require_permission
from ..repositories.audit_repo import AuditLogRepository
from ..services import product_code_service
from ..services.stock_service import StockService

router = APIRouter(prefix="/backup", tags=["backup"])


def _db_path() -> Path:
    url = str(engine.url)
    if url.startswith("sqlite:///"):
        return Path(url.replace("sqlite:///", "", 1))
    raise HTTPException(status_code=400, detail="Backup only supports SQLite")


def _sqlite_bytes(db_path: Path) -> bytes:
    """Create a consistent snapshot of the DB using SQLite's online backup."""
    dst_path = db_path.parent / f".pos-backup-{db_path.stem}.tmp"
    dst_path.unlink(missing_ok=True)
    try:
        src = sqlite3.connect(db_path)
        dst = sqlite3.connect(dst_path)
        try:
            src.backup(dst)
            dst.commit()
        finally:
            dst.close()
            src.close()
        return dst_path.read_bytes()
    finally:
        dst_path.unlink(missing_ok=True)


@router.get("/download")
def download_backup(
    _: models.User = Depends(require_permission("backup.manage")),
):
    db_path = _db_path()
    if not db_path.exists():
        raise HTTPException(status_code=404, detail="Database file not found")
    data = _sqlite_bytes(db_path)
    return Response(
        content=data,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": f'attachment; filename="pos-backup-{db_path.name}"'
        },
    )


@router.post("/restore", response_model=dict)
async def restore_backup(
    file: UploadFile,
    db: Session = Depends(get_db),
    current: models.User = Depends(require_permission("backup.manage")),
):
    db_path = _db_path()
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="Empty upload")

    tmp_path = db_path.parent / ".pos-restore-upload.tmp"
    tmp_path.write_bytes(data)
    try:
        probe = sqlite3.connect(tmp_path)
        try:
            count = probe.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type IN ('table','index')"
            ).fetchone()[0]
            if count == 0:
                raise HTTPException(
                    status_code=400, detail="Not a valid SQLite backup (no tables)"
                )
        finally:
            probe.close()

        live = sqlite3.connect(db_path)
        mem = sqlite3.connect(tmp_path)
        try:
            mem.backup(live)
            live.commit()
        finally:
            mem.close()
            live.close()
    except HTTPException:
        raise
    except sqlite3.Error as exc:
        raise HTTPException(status_code=400, detail=f"Not a valid SQLite backup: {exc}")
    finally:
        tmp_path.unlink(missing_ok=True)

    db.rollback()
    AuditLogRepository(db).log(
        action="backup.restore",
        entity_type="database",
        user_id=current.id,
        details=f"Restored database from '{file.filename}'",
    )
    return {"success": True, "message": "Database restored"}


@router.get("/export/products")
def export_products_csv(
    _: models.User = Depends(require_permission("export.view")),
):
    from ..database import SessionLocal

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        [
            "name",
            "sku",
            "barcode",
            "category",
            "department",
            "brand",
            "model",
            "price",
            "wholesale_price",
            "cost_price",
            "stock",
            "min_stock",
            "warranty_months",
            "track_imei",
        ]
    )
    session = SessionLocal()
    try:
        rows = session.query(models.Product).all()
        for row in rows:
            writer.writerow(
                [
                    row.name,
                    row.sku or "",
                    row.barcode or "",
                    row.category or "",
                    row.department.name if row.department else "",
                    row.brand.name if row.brand else "",
                    row.model or "",
                    row.price,
                    row.wholesale_price or "",
                    row.cost_price or "",
                    row.stock,
                    row.min_stock or 0,
                    row.warranty_months or "",
                    1 if row.track_imei else 0,
                ]
            )
    finally:
        session.close()
    return Response(
        content=buffer.getvalue().encode("utf-8-sig"),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="products-export.csv"'},
    )


def _resolve_import_branch(
    db: Session,
    current: models.User,
    branch_id: int | None,
) -> int | None:
    """Resolve and validate the target branch for product import.

    - Admins/super_admins: may import to any branch (or None for global import).
    - Branch-scoped users: may only import to their own branch; if a branch_id
      was explicitly provided, it must match their resolved branch.
    Returns the target branch_id, or None for admin global import.
    """
    is_admin = current.role in ("super_admin", "admin")

    if branch_id is not None:
        if not is_admin:
            # Branch-scoped user explicitly chose a branch — verify it matches theirs
            user_branch_row = (
                db.query(models.Branch)
                .filter(models.Branch.code.ilike(current.branch or ""))
                .first()
            )
            user_branch_id = user_branch_row.id if user_branch_row else None
            if user_branch_id is None or branch_id != user_branch_id:
                raise HTTPException(
                    status_code=403,
                    detail="Cannot import products to another branch",
                )
        return branch_id

    # No explicit branch_id provided
    if is_admin:
        return None  # Admin global import — no stock seeding

    # Branch-scoped user without explicit branch — resolve from their account
    branch_row = (
        db.query(models.Branch).filter(models.Branch.code.ilike(current.branch or "")).first()
    )
    return branch_row.id if branch_row else None


@router.post("/import/products", response_model=dict)
async def import_products_csv(
    file: UploadFile,
    branch_id: int | None = Form(default=None),
    db: Session = Depends(get_db),
    current: models.User = Depends(require_permission("product.manage")),
):
    # Resolve and enforce target branch server-side
    target_branch_id = _resolve_import_branch(db, current, branch_id)

    data = (await file.read()).decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(data))
    if reader.fieldnames is None or "name" not in reader.fieldnames:
        raise HTTPException(status_code=400, detail="CSV must include a 'name' column")
    created = 0
    updated = 0
    stock_deltas: dict[int, int] = {}  # product_id -> qty for target branch
    for row_num, line in enumerate(reader, start=2):
        name = (line.get("name") or "").strip()
        if not name:
            continue
        product = db.query(models.Product).filter(models.Product.name == name).first()
        is_new = product is None
        if is_new:
            product = models.Product(name=name)
            db.add(product)
            created += 1
        else:
            updated += 1
        sku = (line.get("sku") or "").strip() or None
        barcode = (line.get("barcode") or "").strip() or None
        if is_new and sku is None:
            sku = product_code_service.next_product_code(db, commit=False)
            if barcode is None:
                barcode = sku
        db.flush()
        try:
            product_code_service.validate_product_codes(
                db, sku=sku, barcode=barcode, exclude_id=product.id
            )
        except HTTPException as exc:
            db.rollback()
            raise HTTPException(
                status_code=400, detail=f"Row {row_num}: {exc.detail}"
            )
        try:
            product.sku = sku or product.sku
            product.barcode = barcode or product.barcode
            product.category = line.get("category") or product.category
            product.model = line.get("model") or product.model
            product.price = float(line.get("price") or 0 or product.price or 0)
            wholesale = _opt_float(line.get("wholesale_price"))
            if wholesale is not None:
                product.wholesale_price = wholesale
            cost = _opt_float(line.get("cost_price"))
            if cost is not None:
                product.cost_price = cost
            # Stock is managed exclusively through StockService per (product, branch).
            # Seed opening stock in the target branch if a stock value is provided.
            import_stock = _opt_int(line.get("stock"))
            if import_stock is not None and import_stock > 0 and target_branch_id is not None:
                stock_deltas[product.id] = stock_deltas.get(product.id, 0) + import_stock
            product.min_stock = int(line.get("min_stock") or 0 or product.min_stock or 0)
            months = _opt_int(line.get("warranty_months"))
            if months is not None:
                product.warranty_months = months
            if line.get("track_imei") in {"1", "true", "yes", "True", "Yes"}:
                product.track_imei = True
        except (ValueError, TypeError):
            db.rollback()
            raise HTTPException(
                status_code=400, detail=f"Bad numeric value in row for '{name}'"
            )

    # Seed opening stock in the target branch via StockService (single write path)
    if stock_deltas and target_branch_id is not None:
        StockService.adjustment(
            db=db,
            branch_id=target_branch_id,
            deltas=stock_deltas,
            reference_type="backup.import_products",
            reference_id=None,
            user_id=current.id,
            reason="import_opening_stock",
            note="Opening stock seeded from product CSV import",
            allow_negative=False,
        )

    AuditLogRepository(db).log(
        action="backup.import_products",
        entity_type="product",
        user_id=current.id,
        details=(
            f"Imported products CSV from '{file.filename}' "
            f"({created} created, {updated} updated) "
            f"branch_id={target_branch_id}"
        ),
    )
    return {"success": True, "created": created, "updated": updated}


def _opt_float(value) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (ValueError, TypeError):
        return None


def _opt_int(value) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(float(value))
    except (ValueError, TypeError):
        return None
