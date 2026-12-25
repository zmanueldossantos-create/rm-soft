"""
Catálogos da plataforma de uma instalação para outra (Configurações > Catálogos > «Exportar» / «Importar»): the new
installation gets what it lacks, nothing twice, nothing overwritten, and never a setting or a key.
"""
import json
import uuid

import httpx
import pytest
from sqlalchemy import delete, func, select

from app.core.database import get_db
from app.core.security import create_access_token, hash_password
from app.main import app
from app.models.bank import Bank
from app.models.country import Country
from app.models.currency import Currency
from app.models.municipality import Municipality
from app.models.province import Province
from app.models.user import User, UserRole
from app.services.catalog_transfer_service import CatalogTransferError, export_catalogs, import_catalogs


async def _count(db, model, *where):
    return (await db.execute(select(func.count()).select_from(model).where(*where))).scalar_one()


async def test_export_then_import_into_another_installation(db):
    tag = uuid.uuid4().hex[:6].upper()
    currency = Currency(code=tag[:3], name="Moeda " + tag)
    db.add(currency)
    await db.flush()
    country = Country(code=tag[3:6], name="País " + tag, default_currency_id=currency.id)
    db.add(country)
    await db.flush()
    province = Province(country_id=country.id, name="Província " + tag)
    db.add(province)
    await db.flush()
    db.add(Municipality(province_id=province.id, name="Município " + tag))
    db.add(Bank(acronym="B" + tag, full_name="Banco " + tag))
    await db.commit()
    currency_id, province_id = currency.id, province.id

    content, filename = await export_catalogs(db)
    assert filename.startswith("rmsoft_catalogos_") and filename.endswith(".json")
    data = json.loads(content)
    assert "platform_settings" not in data["tables"] and "agt_test_taxpayers" not in data["tables"]
    assert any(r["name"] == "Província " + tag for r in data["tables"]["provinces"])

    # the other installation: no province / municipality / bank yet, and its own id for the same currency
    await db.execute(delete(Municipality).where(Municipality.province_id == province_id))
    await db.execute(delete(Province).where(Province.id == province_id))
    await db.execute(delete(Bank).where(Bank.acronym == "B" + tag))
    await db.commit()
    other = str(uuid.uuid4())
    content = content.replace(str(currency_id).encode(), other.encode())

    result = await import_catalogs(db, content)
    assert result["added"] == 3  # the province, its municipality, the bank
    assert await _count(db, Currency, Currency.code == tag[:3]) == 1  # found by its code, not added twice
    assert await _count(db, Bank, Bank.acronym == "B" + tag) == 1
    again = (await db.execute(select(Province).where(Province.name == "Província " + tag))).scalar_one()
    assert again.country_id == country.id
    assert await _count(db, Municipality, Municipality.province_id == again.id) == 1

    # a second time: nothing to add
    assert (await import_catalogs(db, content))["added"] == 0


async def test_a_file_that_is_not_a_catalog_export(db):
    with pytest.raises(CatalogTransferError, match="inválido"):
        await import_catalogs(db, b"nada")
    with pytest.raises(CatalogTransferError, match="não é uma exportação"):
        await import_catalogs(db, json.dumps({"format": "rmsoft-copia"}).encode())


async def test_the_routes_are_the_platforms(db, company_with_essentials):
    ctx = company_with_essentials

    async def same_session():
        yield db
    app.dependency_overrides[get_db] = same_session
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            admin = User(company_id=None, full_name="Admin", phone_number="+244923888013",
                         password_hash=hash_password("Teste@2026"), role=UserRole.SUPER_ADMIN)
            db.add(admin)
            await db.commit()
            admin_h = {"Authorization": "Bearer " + create_access_token(subject=str(admin.id), company_id="None", role="SUPER_ADMIN")}
            gestor_h = {"Authorization": "Bearer " + create_access_token(subject=str(ctx["gestor"].id),
                                                                         company_id=str(ctx["company"].id), role="GESTOR")}
            assert (await client.get("/api/v1/admin/catalogs/export", headers=gestor_h)).status_code == 403
            got = await client.get("/api/v1/admin/catalogs/export", headers=admin_h)
            assert got.status_code == 200 and "rmsoft_catalogos_" in got.headers["content-disposition"]
            done = await client.post("/api/v1/admin/catalogs/import", headers=admin_h,
                                     files={"file": ("c.json", got.content, "application/json")})
            assert done.status_code == 200 and done.json()["added"] == 0
            bad = await client.post("/api/v1/admin/catalogs/import", headers=admin_h,
                                    files={"file": ("c.json", b"nada", "application/json")})
            assert bad.status_code == 422 and "inválido" in bad.json()["detail"]
    finally:
        app.dependency_overrides.pop(get_db, None)
