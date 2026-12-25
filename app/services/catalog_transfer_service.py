"""
Catálogos da plataforma, de uma instalação para outra (Configurações > Catálogos > «Exportar» / «Importar»).

A new installation (the client's server) starts with empty reference catalogs; restoring a company only brings the
entries that company uses. «Exportar catálogos» writes every reference catalog of this installation (countries,
provinces, municipalities, currencies, banks, VAT codes, units...) to one JSON file; «Importar catálogos» adds to
another installation what it lacks - an entry already there (same id, or same code / name / acronym) is kept as it is,
never duplicated nor overwritten. Platform settings (AI key, Telegram token, AGT keys), plans, modules, permissions,
the AGT test taxpayers (their private keys), users and companies are never in the file.
"""
import json
import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.company_backup_service import (_fk_target, _natural_match, _row_json, _tables, _typed,
                                                 software_version)

FORMAT = "rmsoft-catalogos"

# the reference catalogs carried, with the name shown in the import report
CATALOG_LABELS: dict[str, str] = {
    "currencies": "Moedas",
    "countries": "Países",
    "provinces": "Províncias",
    "municipalities": "Municípios",
    "banks": "Bancos",
    "denominations": "Denominações",
    "payment_method_catalog": "Métodos de pagamento",
    "payment_terms": "Condições de pagamento",
    "vat_codes": "Códigos IVA",
    "legal_vat_rates": "Taxas legais de IVA",
    "fiscal_regimes": "Regimes fiscais",
    "withholding_taxes": "Retenções",
    "unit_of_measure_catalog": "Unidades",
    "document_types": "Tipos de documento",
    "movement_types": "Tipos de movimento",
    "reference_products": "Catálogo de referência",
    "reference_product_units": "Catálogo de referência (unidades)",
}


class CatalogTransferError(Exception):
    """A file that is not a catalog export, or that cannot go into this installation."""


def _catalog_tables():
    """The carried catalogs, a table after the ones it points to (provinces after countries...)."""
    return [t for t in _tables()[2] if t.name in CATALOG_LABELS]


async def export_catalogs(db: AsyncSession) -> tuple[bytes, str]:
    """The catalogs file (.json) and its name."""
    tables: dict[str, list[dict]] = {}
    for table in _catalog_tables():
        rows = (await db.execute(select(table))).mappings().all()
        tables[table.name] = [_row_json(dict(r)) for r in rows]
    now = datetime.now()
    content = json.dumps({"format": FORMAT, "version": software_version(), "exported_at": now.isoformat(timespec="seconds"),
                          "tables": tables}, ensure_ascii=False, indent=1).encode()
    return content, f"rmsoft_catalogos_{now:%Y%m%d_%H%M}.json"


def _required_missing(table, row: dict) -> str | None:
    """A column this installation needs that the file's row does not have (a file of an older version)."""
    for column in table.c:
        if (not column.nullable and column.name not in row and column.default is None
                and column.server_default is None and not column.primary_key):
            return column.name
    return None


async def import_catalogs(db: AsyncSession, content: bytes) -> dict:
    """Adds the file's entries missing here. Returns the totals and, per catalog, how many were added / already here."""
    try:
        data = json.loads(content.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise CatalogTransferError("Ficheiro inválido: escolha o ficheiro .json feito com «Exportar catálogos»")
    if not isinstance(data, dict) or data.get("format") != FORMAT or not isinstance(data.get("tables"), dict):
        raise CatalogTransferError("Este ficheiro não é uma exportação de catálogos do RM SOFT")

    mapped: dict[str, dict] = {}
    report: list[dict] = []
    for table in _catalog_tables():
        added = existing = 0
        for raw in data["tables"].get(table.name) or []:
            row = _typed(table, raw)
            if row.get("id") is None:
                continue
            if (await db.execute(select(table.c.id).where(table.c.id == row["id"]))).first():
                match = row["id"]
            else:
                match = await _natural_match(db, table, row, mapped)
            if match is not None:
                existing += 1
            else:
                for column in table.c:  # its links to the other catalogs, as they are here
                    target = _fk_target(column)
                    if target and row.get(column.name) is not None:
                        row[column.name] = mapped.get(target, {}).get(row[column.name], row[column.name])
                missing = _required_missing(table, row)
                if missing:
                    raise CatalogTransferError(f"{CATALOG_LABELS[table.name]}: falta «{missing}» no ficheiro - exporte de "
                                               f"novo com a mesma versão do RM SOFT")
                await db.execute(table.insert().values(**row))
                match = row["id"]
                added += 1
            mapped.setdefault(table.name, {})[row["id"]] = match
        if added or existing:
            report.append({"catalog": CATALOG_LABELS[table.name], "added": added, "existing": existing})
    await db.commit()
    return {"added": sum(r["added"] for r in report), "existing": sum(r["existing"] for r in report),
            "catalogs": report}
