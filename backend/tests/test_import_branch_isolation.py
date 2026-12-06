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
