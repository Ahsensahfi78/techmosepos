"""Regression tests for product import branch isolation.

Covers:
- Branch A user can only import to Branch A (stock seeded in Branch A only)
- Branch B user can only import to Branch B (stock seeded in Branch B only)
- Admin can import to any branch or globally
- Cross-branch import is blocked with 403
- Direct API manipulation cannot fetch another branch's products without permission
- Branch-scoped users see only their branch's products in list endpoint
"""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from jose import jwt
from datetime import datetime, timedelta

from app import models
from app.database import Base, engine, SessionLocal, get_db
from app.main import app
from app.auth import hash_password, create_access_token


# ── Test database setup ──────────────────────────────────────────────────

test_engine = create_engine(
    "sqlite://",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)

TestingSessionLocal = sessionmaker(
    autocommit=False, autoflush=False, bind=test_engine
)


@pytest.fixture()
def db():
    Base.metadata.create_all(bind=test_engine)
    session = TestingSessionLocal()
    yield session
    session.close()
    Base.metadata.drop_all(bind=test_engine)


@pytest.fixture()
def client():
    def override_get_db():
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[SessionLocal] = lambda: TestingSessionLocal()
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


# ── Helpers ──────────────────────────────────────────────────────────────

def _make_branch(db, code: str, name: str, btype: str = "store") -> models.Branch:
    b = models.Branch(name=name, code=code, type=btype, is_active=True)
    db.add(b)
    db.flush()
    return b


def _make_product(db, name: str, stock: int = 100) -> models.Product:
    p = models.Product(name=name, price=10.0, stock=stock, is_active=True)
    db.add(p)
    db.flush()
    return p


def _make_user(db, username: str, branch_code: str, role: str = "cashier") -> models.User:
    branch = db.query(models.Branch).filter(models.Branch.code == branch_code).first()
    if not branch:
        branch = _make_branch(db, branch_code, branch_code.title())
    u = models.User(
        username=username,
        email=f"{username}@test.local",
        full_name=username.title(),
        hashed_password=hash_password("password123"),
        role=role,
        branch=branch.code,
        is_active=True,
    )
    db.add(u)
    db.flush()
    return u


def _auth_header(user: models.User) -> dict:
    token = create_access_token(user_id=user.id, role=user.role)
    return {"Authorization": f"Bearer {token}"}


def _import_csv(client, file_content: str, headers: dict, branch_id=None):
    """Helper to POST a CSV import with optional branch_id."""
    import io
    files = {"file": ("products.csv", io.BytesIO(file_content.encode("utf-8")), "text/csv")}
    data = {}
    if branch_id is not None:
        data["branch_id"] = str(branch_id)
    return client.post("/backup/import/products", files=files, data=data, headers=headers)


# ── Tests ──────────────────────────────────────────────────────────────

def test_branch_a_user_imports_only_branch_a_products(client, db):
    """Branch A cashier imports products; stock seeded only in Branch A."""
    branch_a = _make_branch(db, "klm", "Kalmunai")
    branch_b = _make_branch(db, "klv", "Kaluvanchikuti")
    user_a = _make_user(db, "cashier_klm", "klm")

    csv_content = """name,sku,category,price,cost_price,stock,min_stock
Widget A,WIDGET-001,Electronics,100,50,10,5
Widget B,WIDGET-002,Electronics,200,100,20,10
"""

    headers = _auth_header(user_a)
    res = _import_csv(client, csv_content, headers, branch_id=branch_a.id)
    assert res.status_code == 200, f"Import failed: {res.text}"
    result = res.json()
    assert result["created"] == 2

    # Verify stock exists only in Branch A via products list with branch filter
    res_a = client.get(f"/products?branch_id={branch_a.id}", headers=headers)
    assert res_a.status_code == 200
    products_a = res_a.json()
    product_names_a = {p["name"] for p in products_a}
    assert "Widget A" in product_names_a
    assert "Widget B" in product_names_a
    for p in products_a:
        assert p["stock"] > 0, f"Product {p['name']} should have stock in Branch A"

    # Branch B should NOT see these products (no stock seeded there)
    user_b = _make_user(db, "cashier_klv", "klv")
    headers_b = _auth_header(user_b)
    res_b = client.get(f"/products?branch_id={branch_b.id}", headers=headers_b)
    assert res_b.status_code == 200
    products_b = res_b.json()
    product_names_b = {p["name"] for p in products_b}
    assert "Widget A" not in product_names_b
    assert "Widget B" not in product_names_b


def test_branch_b_user_imports_only_branch_b_products(client, db):
    """Branch B cashier imports products; stock seeded only in Branch B."""
    branch_a = _make_branch(db, "klm", "Kalmunai")
    branch_b = _make_branch(db, "klv", "Kaluvanchikuti")
    user_b = _make_user(db, "cashier_klv", "klv")

    csv_content = """name,sku,category,price,cost_price,stock,min_stock
Gadget X,GADGET-001,Electronics,300,150,5,2
Gadget Y,GADGET-002,Electronics,400,200,15,5
"""

    headers = _auth_header(user_b)
    res = _import_csv(client, csv_content, headers, branch_id=branch_b.id)
    assert res.status_code == 200, f"Import failed: {res.text}"
    result = res.json()
    assert result["created"] == 2

    # Verify stock exists only in Branch B
    res_b = client.get(f"/products?branch_id={branch_b.id}", headers=headers)
    assert res_b.status_code == 200
    products_b = res_b.json()
    product_names_b = {p["name"] for p in products_b}
    assert "Gadget X" in product_names_b
    assert "Gadget Y" in product_names_b

    # Branch A should NOT see these products
    user_a = _make_user(db, "cashier_klm", "klm")
    headers_a = _auth_header(user_a)
    res_a = client.get(f"/products?branch_id={branch_a.id}", headers=headers_a)
    assert res_a.status_code == 200
    products_a = res_a.json()
    product_names_a = {p["name"] for p in products_a}
    assert "Gadget X" not in product_names_a
    assert "Gadget Y" not in product_names_a


def test_branch_scoped_user_cannot_import_to_another_branch(client, db):
    """Branch A cashier attempting to import to Branch B gets 403."""
    branch_a = _make_branch(db, "klm", "Kalmunai")
    branch_b = _make_branch(db, "klv", "Kaluvanchikuti")
    user_a = _make_user(db, "cashier_klm", "klm")

    csv_content = """name,sku,category,price,cost_price,stock
Widget X,WIDGET-X,Electronics,100,50,10
"""

    headers = _auth_header(user_a)
    res = _import_csv(client, csv_content, headers, branch_id=branch_b.id)
    assert res.status_code == 403, f"Expected 403 for cross-branch import, got {res.status_code}: {res.text}"


def test_admin_can_import_to_any_branch(client, db):
    """Admin can import products to a specific branch."""
    branch_a = _make_branch(db, "klm", "Kalmunai")
    branch_b = _make_branch(db, "klv", "Kaluvanchikuti")
    admin = _make_user(db, "admin_klm", "klm", role="admin")

    csv_content = """name,sku,category,price,cost_price,stock
Admin Widget,ADMIN-001,Electronics,500,250,50,10
"""

    headers = _auth_header(admin)
    # Admin imports to Branch A
    res = _import_csv(client, csv_content, headers, branch_id=branch_a.id)
    assert res.status_code == 200, f"Admin import to Branch A failed: {res.text}"
    result = res.json()
    assert result["created"] == 1

    # Admin imports to Branch B without specifying branch_id (global)
    csv_content_b = """name,sku,category,price,cost_price,stock
Admin Gadget,ADMIN-002,Electronics,600,300,30,5
"""
    res_b = _import_csv(client, csv_content_b, headers, branch_id=None)
    assert res_b.status_code == 200, f"Admin global import failed: {res_b.text}"


def test_admin_can_import_without_branch_id(client, db):
    """Admin can import without specifying a branch (global import, no stock seeding)."""
    admin = _make_user(db, "admin_global", "klm", role="super_admin")

    csv_content = """name,sku,category,price,cost_price
Global Product,GLOBAL-001,Electronics,100,50
"""

    headers = _auth_header(admin)
    res = _import_csv(client, csv_content, headers, branch_id=None)
    assert res.status_code == 200, f"Admin global import failed: {res.text}"
    result = res.json()
    assert result["created"] == 1


def test_branch_a_sees_only_branch_a_products_in_list(client, db):
    """Branch A user's product list shows only Branch A products."""
    branch_a = _make_branch(db, "klm", "Kalmunai")
    branch_b = _make_branch(db, "klv", "Kaluvanchikuti")
    product_a = _make_product(db, "Product A", stock=100)
    product_b = _make_product(db, "Product B", stock=100)

    user_a = _make_user(db, "cashier_klm", "klm")
    headers = _auth_header(user_a)

    from app.services.stock_service import StockService
    StockService.purchase_receipt(db=db, branch_id=branch_a.id, deltas={product_a.id: 100}, user_id=1)
    StockService.purchase_receipt(db=db, branch_id=branch_b.id, deltas={product_b.id: 100}, user_id=1)

    res = client.get(f"/products?branch_id={branch_a.id}", headers=headers)
    assert res.status_code == 200
    products = res.json()
    product_names = {p["name"] for p in products}
    assert "Product A" in product_names
    assert "Product B" not in product_names


def test_branch_b_sees_only_branch_b_products_in_list(client, db):
    """Branch B user's product list shows only Branch B products."""
    branch_a = _make_branch(db, "klm", "Kalmunai")
    branch_b = _make_branch(db, "klv", "Kaluvanchikuti")
    product_a = _make_product(db, "Product A", stock=100)
    product_b = _make_product(db, "Product B", stock=100)

    user_b = _make_user(db, "cashier_klv", "klv")
    headers = _auth_header(user_b)

    from app.services.stock_service import StockService
    StockService.purchase_receipt(db=db, branch_id=branch_a.id, deltas={product_a.id: 100}, user_id=1)
    StockService.purchase_receipt(db=db, branch_id=branch_b.id, deltas={product_b.id: 100}, user_id=1)

    res = client.get(f"/products?branch_id={branch_b.id}", headers=headers)
    assert res.status_code == 200
    products = res.json()
    product_names = {p["name"] for p in products}
    assert "Product B" in product_names
    assert "Product A" not in product_names


def test_admin_sees_all_products_in_list(client, db):
    """Admin product list shows products from all branches (admin with no branch)."""
    branch_a = _make_branch(db, "klm", "Kalmunai")
    branch_b = _make_branch(db, "klv", "Kaluvanchikuti")
    product_a = _make_product(db, "Product A", stock=100)
    product_b = _make_product(db, "Product B", stock=100)

    # Admin with NO branch assigned — sees all branches
    admin = models.User(
        username="admin_all",
        email="admin_all@test.local",
        full_name="Admin All",
        hashed_password=hash_password("password123"),
        role="admin",
        branch=None,  # No branch = sees all
        is_active=True,
    )
    db.add(admin)
    db.flush()
    headers = _auth_header(admin)

    from app.services.stock_service import StockService
    StockService.purchase_receipt(db=db, branch_id=branch_a.id, deltas={product_a.id: 100}, user_id=1)
    StockService.purchase_receipt(db=db, branch_id=branch_b.id, deltas={product_b.id: 100}, user_id=1)

    # Admin without branch_id filter sees all
    res = client.get("/products", headers=headers)
    assert res.status_code == 200
    products = res.json()
    product_names = {p["name"] for p in products}
    assert "Product A" in product_names
    assert "Product B" in product_names


def test_cross_branch_api_access_blocked(client, db):
    """Direct API manipulation cannot access another branch's products."""
    branch_a = _make_branch(db, "klm", "Kalmunai")
    branch_b = _make_branch(db, "klv", "Kaluvanchikuti")
    product_a = _make_product(db, "Product A", stock=100)

    user_a = _make_user(db, "cashier_klm", "klm")
    user_b = _make_user(db, "cashier_klv", "klv")

    from app.services.stock_service import StockService
    StockService.purchase_receipt(db=db, branch_id=branch_a.id, deltas={product_a.id: 100}, user_id=1)

    headers_b = _auth_header(user_b)
    # Branch B user tries to access Branch A's products via explicit branch_id — should be 403
    res = client.get(f"/products?branch_id={branch_a.id}", headers=headers_b)
    assert res.status_code == 403, f"Expected 403 for cross-branch access, got {res.status_code}"

    # Branch B user accessing their own branch works fine
    res_b = client.get(f"/products?branch_id={branch_b.id}", headers=headers_b)
    assert res_b.status_code == 200
    products_b = res_b.json()
    product_names_b = {p["name"] for p in products_b}
    assert "Product A" not in product_names_b


# ── Complete flow tests: Add Product -> Invoice -> Stock Deduction ──


def test_admin_add_product_with_branch_seeds_branch_stock(client, db):
    """Admin adds product with branch_id; BranchStock row created with correct quantity."""
    branch_a = _make_branch(db, "klm", "Kalmunai")
    admin = _make_user(db, "admin_klm", "klm", role="admin")

    from app.schemas import ProductCreate
    data = ProductCreate(
        name="Test Charger",
        sku="CHARGER-001",
        price=1800.0,
        stock=50,
        category="Electronics",
        branch_id=branch_a.id,
    )
    headers = _auth_header(admin)
    res = client.post("/products", json=data.model_dump(), headers=headers)
    assert res.status_code == 201, f"Create failed: {res.text}"
    result = res.json()
    assert result["id"] is not None

    # Verify BranchStock row exists with correct quantity in Branch A
    bs = (
        db.query(models.BranchStock)
        .filter(
            models.BranchStock.product_id == result["id"],
            models.BranchStock.branch_id == branch_a.id,
        )
        .first()
    )
    assert bs is not None, "BranchStock row should exist for Branch A"
    assert bs.quantity == 50, f"Expected quantity 50, got {bs.quantity}"

    # Verify Branch B has NO stock for this product
    branch_b = _make_branch(db, "klv", "Kaluvanchikuti")
    bs_b = (
        db.query(models.BranchStock)
        .filter(
            models.BranchStock.product_id == result["id"],
            models.BranchStock.branch_id == branch_b.id,
        )
        .first()
    )
    assert bs_b is None or bs_b.quantity == 0, "Branch B should have no stock"


def test_admin_create_sale_deducts_from_selected_branch_only(client, db):
    """Admin creates sale with branch_id; stock deducted only from that branch."""
    branch_a = _make_branch(db, "klm", "Kalmunai")
    branch_b = _make_branch(db, "klv", "Kaluvanchikuti")
    product = _make_product(db, "Test Product", stock=0)
    admin = _make_user(db, "admin_klm", "klm", role="admin")

    # Seed stock in Branch A only
    from app.services.stock_service import StockService
    StockService.purchase_receipt(
        db=db, branch_id=branch_a.id, deltas={product.id: 100}, user_id=1
    )

    from app.schemas import SaleIn, SaleItemIn
    headers = _auth_header(admin)
    res = client.post(
        "/sales",
        json={
            "items": [{"product_id": product.id, "qty": 5, "price": 100, "item_type": "STOCK"}],
            "payment_method": "cash",
            "paid_amount": 500,
            "branch_id": branch_a.id,
        },
        headers=headers,
    )
    assert res.status_code == 201, f"Sale failed: {res.text}"

    # Verify stock deducted from Branch A
    bs_a = (
        db.query(models.BranchStock)
        .filter(
            models.BranchStock.product_id == product.id,
            models.BranchStock.branch_id == branch_a.id,
        )
        .first()
    )
    assert bs_a is not None
    assert bs_a.quantity == 95, f"Expected 95 in Branch A, got {bs_a.quantity}"

    # Verify Branch B stock unchanged (0)
    bs_b = (
        db.query(models.BranchStock)
        .filter(
            models.BranchStock.product_id == product.id,
            models.BranchStock.branch_id == branch_b.id,
        )
        .first()
    )
    assert bs_b is None or bs_b.quantity == 0, "Branch B should still have 0 stock"


def test_sale_without_branch_id_returns_400(client, db):
    """Admin creating sale without branch_id gets 400."""
    admin = models.User(
        username="admin_nobranch",
        email="admin_nobranch@test.local",
        full_name="Admin No Branch",
        hashed_password=hash_password("password123"),
        role="admin",
        branch=None,
        is_active=True,
    )
    db.add(admin)
    db.flush()
    headers = _auth_header(admin)
    res = client.post(
        "/sales",
        json={
            "items": [{"product_id": 1, "qty": 1, "price": 100, "item_type": "STOCK"}],
            "payment_method": "cash",
            "paid_amount": 100,
        },
        headers=headers,
    )
    assert res.status_code == 400, f"Expected 400, got {res.status_code}"
    assert "branch" in res.text.lower()


def test_insufficient_stock_rejected(client, db):
    """Sale requesting more than available stock is rejected."""
    branch_a = _make_branch(db, "klm", "Kalmunai")
    product = _make_product(db, "Low Stock Item", stock=0)
    admin = _make_user(db, "admin_low", "klm", role="admin")

    # Seed only 3 units in Branch A
    from app.services.stock_service import StockService
    StockService.purchase_receipt(
        db=db, branch_id=branch_a.id, deltas={product.id: 3}, user_id=1
    )

    from app.schemas import SaleIn, SaleItemIn
    headers = _auth_header(admin)
    res = client.post(
        "/sales",
        json={
            "items": [{"product_id": product.id, "qty": 5, "price": 100, "item_type": "STOCK"}],
            "payment_method": "cash",
            "paid_amount": 500,
            "branch_id": branch_a.id,
        },
        headers=headers,
    )
    assert res.status_code == 400, f"Expected 400 for insufficient stock, got {res.status_code}"
    assert "stock" in res.text.lower() or "insufficient" in res.text.lower()

    # Verify stock was NOT deducted (atomic rollback)
    bs_a = (
        db.query(models.BranchStock)
        .filter(
            models.BranchStock.product_id == product.id,
            models.BranchStock.branch_id == branch_a.id,
        )
        .first()
    )
    assert bs_a.quantity == 3, f"Stock should remain 3 after failed sale, got {bs_a.quantity}"


def test_branch_scoped_user_sees_only_own_branch_products(client, db):
    """Branch-scoped user's product list shows only their branch's products."""
    branch_a = _make_branch(db, "klm", "Kalmunai")
    branch_b = _make_branch(db, "klv", "Kaluvanchikuti")
    product_a = _make_product(db, "Product A", stock=0)
    product_b = _make_product(db, "Product B", stock=0)

    from app.services.stock_service import StockService
    StockService.purchase_receipt(db=db, branch_id=branch_a.id, deltas={product_a.id: 100}, user_id=1)
    StockService.purchase_receipt(db=db, branch_id=branch_b.id, deltas={product_b.id: 100}, user_id=1)

    user_a = _make_user(db, "cashier_klm", "klm")
    headers = _auth_header(user_a)

    res = client.get(f"/products?branch_id={branch_a.id}", headers=headers)
    assert res.status_code == 200
    products = res.json()
    product_names = {p["name"] for p in products}
    assert "Product A" in product_names
    assert "Product B" not in product_names

    # Verify stock shown is branch-specific
    product_a_data = next(p for p in products if p["name"] == "Product A")
    assert product_a_data["stock"] == 100, f"Expected stock 100, got {product_a_data['stock']}"


def test_stock_service_apply_requires_branch_id(db):
    """StockService.apply() raises ValueError when branch_id is None."""
    from app.services.stock_service import StockService
    try:
        StockService.apply(
            db=db,
            branch_id=None,
            deltas={1: -5},
            movement_type="sale",
        )
        assert False, "Expected ValueError for None branch_id"
    except ValueError as e:
        assert "branch_id is required" in str(e)


def test_stock_page_reads_from_branch_stock(client, db):
    """Stock page endpoint returns BranchStock data filtered by branch."""
    branch_a = _make_branch(db, "klm", "Kalmunai")
    branch_b = _make_branch(db, "klv", "Kaluvanchikuti")
    product = _make_product(db, "Stock Test Product", stock=0)
    admin = _make_user(db, "admin_stock", "klm", role="admin")

    # Seed different quantities in each branch
    from app.services.stock_service import StockService
    StockService.purchase_receipt(
        db=db, branch_id=branch_a.id, deltas={product.id: 42}, user_id=1
    )
    StockService.purchase_receipt(
        db=db, branch_id=branch_b.id, deltas={product.id: 7}, user_id=1
    )

    headers = _auth_header(admin)

    # Query Branch A stocks
    res_a = client.get(f"/branches/{branch_a.id}/stocks", headers=headers)
    assert res_a.status_code == 200
    stocks_a = res_a.json()
    product_stocks_a = [s for s in stocks_a if s["product_id"] == product.id]
    assert len(product_stocks_a) == 1
    assert product_stocks_a[0]["quantity"] == 42

    # Query Branch B stocks
    res_b = client.get(f"/branches/{branch_b.id}/stocks", headers=headers)
    assert res_b.status_code == 200
    stocks_b = res_b.json()
    product_stocks_b = [s for s in stocks_b if s["product_id"] == product.id]
    assert len(product_stocks_b) == 1
    assert product_stocks_b[0]["quantity"] == 7


# ── Additional required tests ──


def test_cashier_with_assigned_branch_invoices_success(client, db):
    """Cashier with assigned branch invoices → succeeds, stock deducted from that branch only."""
    branch_a = _make_branch(db, "klm", "Kalmunai")
    branch_b = _make_branch(db, "klv", "Kaluvanchikuti")
    product = _make_product(db, "Cashier Product", stock=0)
    cashier = _make_user(db, "cashier_klm", "klm", role="cashier")

    # Seed stock in Branch A only
    from app.services.stock_service import StockService
    StockService.purchase_receipt(
        db=db, branch_id=branch_a.id, deltas={product.id: 100}, user_id=1
    )

    from app.schemas import SaleIn, SaleItemIn
    headers = _auth_header(cashier)
    res = client.post(
        "/sales",
        json={
            "items": [{"product_id": product.id, "qty": 5, "price": 100, "item_type": "STOCK"}],
            "payment_method": "cash",
            "paid_amount": 500,
            # Cashier does NOT send branch_id — backend uses their assigned branch
        },
        headers=headers,
    )
    assert res.status_code == 201, f"Sale failed: {res.text}"

    # Verify stock deducted from Branch A (cashier's assigned branch)
    bs_a = (
        db.query(models.BranchStock)
        .filter(
            models.BranchStock.product_id == product.id,
            models.BranchStock.branch_id == branch_a.id,
        )
        .first()
    )
    assert bs_a is not None
    assert bs_a.quantity == 95, f"Expected 95 in Branch A, got {bs_a.quantity}"

    # Verify Branch B stock unchanged (0)
    bs_b = (
        db.query(models.BranchStock)
        .filter(
            models.BranchStock.product_id == product.id,
            models.BranchStock.branch_id == branch_b.id,
        )
        .first()
    )
    assert bs_b is None or bs_b.quantity == 0, "Branch B should still have 0 stock"


def test_cashier_with_null_branch_blocked(client, db):
    """Cashier with null branch → clear error, no invoice created."""
    # Create a cashier with NO branch assigned
    cashier = models.User(
        username="cashier_nobranch",
        email="cashier_nobranch@test.local",
        full_name="Cashier No Branch",
        hashed_password=hash_password("password123"),
        role="cashier",
        branch=None,
        is_active=True,
    )
    db.add(cashier)
    db.flush()

    headers = _auth_header(cashier)
    res = client.post(
        "/sales",
        json={
            "items": [{"product_id": 1, "qty": 1, "price": 100, "item_type": "STOCK"}],
            "payment_method": "cash",
            "paid_amount": 100,
        },
        headers=headers,
    )
    assert res.status_code == 400, f"Expected 400, got {res.status_code}"
    assert "branch" in res.text.lower()


def test_cashier_sends_wrong_branch_id_ignored(client, db):
    """Cashier sends a different branch_id in request → ignored, never deducts from another branch."""
    branch_a = _make_branch(db, "klm", "Kalmunai")
    branch_b = _make_branch(db, "klv", "Kaluvanchikuti")
    product = _make_product(db, "Cashier Product 2", stock=0)
    cashier = _make_user(db, "cashier_klm2", "klm", role="cashier")

    # Seed stock in Branch A (cashier's assigned branch) only
    from app.services.stock_service import StockService
    StockService.purchase_receipt(
        db=db, branch_id=branch_a.id, deltas={product.id: 100}, user_id=1
    )
    # Branch B has no stock for this product

    headers = _auth_header(cashier)
    # Cashier tries to specify Branch B (not their branch) in the request
    res = client.post(
        "/sales",
        json={
            "items": [{"product_id": product.id, "qty": 5, "price": 100, "item_type": "STOCK"}],
            "payment_method": "cash",
            "paid_amount": 500,
            "branch_id": branch_b.id,  # Cashier's request — should be IGNORED
        },
        headers=headers,
    )
    assert res.status_code == 201, f"Sale failed: {res.text}"

    # Verify stock deducted from Branch A (cashier's ACTUAL branch), NOT Branch B
    bs_a = (
        db.query(models.BranchStock)
        .filter(
            models.BranchStock.product_id == product.id,
            models.BranchStock.branch_id == branch_a.id,
        )
        .first()
    )
    assert bs_a is not None
    assert bs_a.quantity == 95, f"Expected 95 in Branch A (cashier's branch), got {bs_a.quantity}"

    # Verify Branch B stock still 0 (cashier cannot deduct from another branch)
    bs_b = (
        db.query(models.BranchStock)
        .filter(
            models.BranchStock.product_id == product.id,
            models.BranchStock.branch_id == branch_b.id,
        )
        .first()
    )
    assert bs_b is None or bs_b.quantity == 0, "Branch B should still have 0 stock"


def test_old_admin_after_transfer_behaves_as_cashier(client, db):
    """After admin power transferred, old admin (now cashier) uses their own branch."""
    branch_a = _make_branch(db, "klm", "Kalmunai")
    branch_b = _make_branch(db, "klv", "Kaluvanchikuti")
    product = _make_product(db, "Transferred Product", stock=0)

    # Old admin is now a cashier assigned to Branch A
    old_admin = models.User(
        username="old_admin_now_cashier",
        email="old_admin@test.local",
        full_name="Old Admin Now Cashier",
        hashed_password=hash_password("password123"),
        role="cashier",  # Downgraded from admin to cashier
        branch="klm",    # Assigned to Kalmunai branch
        is_active=True,
    )
    db.add(old_admin)
    db.flush()

    # Seed stock in Branch A only
    from app.services.stock_service import StockService
    StockService.purchase_receipt(
        db=db, branch_id=branch_a.id, deltas={product.id: 100}, user_id=1
    )

    headers = _auth_header(old_admin)
    res = client.post(
        "/sales",
        json={
            "items": [{"product_id": product.id, "qty": 3, "price": 100, "item_type": "STOCK"}],
            "payment_method": "cash",
            "paid_amount": 300,
            # No branch_id sent — cashier uses their assigned branch
        },
        headers=headers,
    )
    assert res.status_code == 201, f"Sale failed: {res.text}"

    # Verify stock deducted from Branch A (old admin's assigned branch as cashier)
    bs_a = (
        db.query(models.BranchStock)
        .filter(
            models.BranchStock.product_id == product.id,
            models.BranchStock.branch_id == branch_a.id,
        )
        .first()
    )
    assert bs_a is not None
    assert bs_a.quantity == 97, f"Expected 97 in Branch A, got {bs_a.quantity}"

