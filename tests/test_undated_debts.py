"""Tipos de deuda: cuotas iguales, sin fecha fija (abonos) y plan de pagos con montos distintos."""
from datetime import date, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from app.calendar_seed import convert_undated_debts
from app.db.models import AppSeed, Debt, DebtPayment, Movement
from app.schemas.debts import DebtCreateRequest, PlanInstallment
from app.services.calendar_service import build_calendar
from app.services.debt_service import create_debt, debt_remaining, pay_debt, update_debt
from app.services.finance_db_service import build_debts, build_neto, today_gt
from app.services.history_service import void_debt_payment

USER_TID = 999_999_999


def _fund(db, user, account, amount=5000):
    db.add(Movement(user_id=user.id, movement_type="ING", movement_date=date(2026, 6, 1), amount=amount,
                    target_account_id=account.id, payment_method="cash", is_void=False))
    db.commit()


def _pay(db, debt, amount=None, when="2026-06-15"):
    return pay_debt(db, USER_TID, debt_id=debt.id, payment_date=when, payment_method="cash",
                    account_name="Efectivo", amount=amount)


def _item(db, debt_id):
    return next(d for d in build_debts(db, USER_TID)["items"] if d["id"] == debt_id)


# ── Esquema ──────────────────────────────────────────────────────────────────

def test_schema_rules_by_type():
    base = dict(telegram_user_id=1, name="X", creditor="Y")
    assert DebtCreateRequest(**base, debt_type="monto", total_amount=900).due_date is None
    with pytest.raises(ValidationError):
        DebtCreateRequest(**base, debt_type="monto")
    with pytest.raises(ValidationError):
        DebtCreateRequest(**base, debt_type="plan", installments=[])
    with pytest.raises(ValidationError):
        DebtCreateRequest(**base, installment_amount=10, total_installments=2)  # cuotas sin fecha
    # Compatibilidad: cuotas "sin fecha fija" se registran como abonos con el mismo saldo
    old = DebtCreateRequest(**base, installment_amount=200, total_installments=3, paid_installments=1,
                            payment_frequency="none")
    assert old.debt_type == "monto" and old.total_amount == 400


# ── Sin fecha fija: abonos ───────────────────────────────────────────────────

def test_monto_debt_accepts_partial_abonos_and_void(db, test_user, user_accounts):
    _fund(db, test_user, user_accounts["efectivo"])
    debt = create_debt(db, USER_TID, name="Equipo", creditor="Tienda", due_date=None,
                       debt_type="monto", total_amount=600)
    assert _item(db, debt.id)["saldo_pendiente"] == 600

    _pay(db, debt, amount=150.25)
    item = _item(db, debt.id)
    assert item["saldo_pendiente"] == 449.75 and item["paid_amount"] == 150.25 and item["status"] == "active"

    with pytest.raises(ValueError, match="más de lo que debes"):
        _pay(db, debt, amount=500)

    _pay(db, debt)  # sin monto: abona todo lo que falta
    assert _item(db, debt.id)["status"] == "paid"

    last = db.query(DebtPayment).filter(DebtPayment.debt_id == debt.id).order_by(DebtPayment.id.desc()).first()
    void_debt_payment(db, USER_TID, last.id, "prueba")
    item = _item(db, debt.id)
    assert item["status"] == "active" and item["saldo_pendiente"] == 449.75


def test_monto_debt_edit_total_and_networth(db, test_user, user_accounts):
    _fund(db, test_user, user_accounts["efectivo"])
    debt = create_debt(db, USER_TID, name="Ugly", creditor="Cash", due_date=None,
                       debt_type="monto", total_amount=900)
    _pay(db, debt, amount=300)
    with pytest.raises(ValueError, match="no puede ser menor"):
        update_debt(db, USER_TID, debt.id, name="Ugly", creditor="Cash", due_date=None, total_amount=200)
    update_debt(db, USER_TID, debt.id, name="Ugly", creditor="Cash", due_date="2026-12-20", total_amount=1000)
    item = _item(db, debt.id)
    assert item["saldo_pendiente"] == 700 and item["due_date"] == "2026-12-20"
    neto = build_neto(db, USER_TID, 7.7)
    assert neto["pasivos"] == 700  # sin tarjetas: solo la deuda


def test_monto_debt_in_calendar(db, test_user, user_accounts):
    debt = create_debt(db, USER_TID, name="Sonido", creditor="Tienda", due_date=None,
                       debt_type="monto", total_amount=450)
    today = today_gt()
    cal = build_calendar(db, USER_TID, today.year, today.month)
    row = next(r for r in cal["undated"] if r.get("debt_id") == debt.id)
    assert row["debt_type"] == "monto" and row["amount"] == 450 and row["remaining"] == 450
    assert row["concept"] == "Abono a Sonido" and row["action"] == "confirm"
    assert not any(r.get("debt_id") == debt.id for r in cal["items"])  # sin fecha no entra a la proyección

    due = today + timedelta(days=3)
    update_debt(db, USER_TID, debt.id, name="Sonido", creditor="Tienda", due_date=due.isoformat(), total_amount=450)
    cal = build_calendar(db, USER_TID, due.year, due.month)
    assert any(r.get("debt_id") == debt.id and r["date"] == due.isoformat() for r in cal["items"])


# ── Plan de pagos con montos distintos ───────────────────────────────────────

def _plan(amounts_dates):
    return [PlanInstallment(amount=a, due_date=d) for a, d in amounts_dates]


def test_plan_debt_pays_each_installment_with_its_amount(db, test_user, user_accounts):
    _fund(db, test_user, user_accounts["efectivo"])
    debt = create_debt(db, USER_TID, name="Zigi", creditor="Zigi", due_date=None, debt_type="plan",
                       installments=_plan([(400, "2026-07-01"), (312.5, "2026-08-01"), (150, None)]))
    item = _item(db, debt.id)
    assert item["saldo_pendiente"] == 862.5 and item["installment_amount"] == 400
    assert item["due_date"] == "2026-07-01" and item["total_installments"] == 3

    _pay(db, debt)
    item = _item(db, debt.id)
    assert item["installment_amount"] == 312.5 and item["due_date"] == "2026-08-01"
    assert item["saldo_pendiente"] == 462.5 and [i["paid"] for i in item["installments"]] == [True, False, False]

    paid = db.query(DebtPayment).filter(DebtPayment.debt_id == debt.id).first()
    assert float(paid.amount) == 400
    void_debt_payment(db, USER_TID, paid.id, None)
    item = _item(db, debt.id)
    assert item["installment_amount"] == 400 and item["saldo_pendiente"] == 862.5


def test_plan_edit_keeps_paid_and_replaces_pending(db, test_user, user_accounts):
    _fund(db, test_user, user_accounts["efectivo"])
    debt = create_debt(db, USER_TID, name="Zigi", creditor="Zigi", due_date=None, debt_type="plan",
                       installments=_plan([(100, "2026-07-01"), (200, "2026-08-01")]))
    _pay(db, debt)
    update_debt(db, USER_TID, debt.id, name="Zigi", creditor="Zigi", due_date=None,
                installments=_plan([(250, "2026-08-15"), (50, "2026-09-15")]))
    item = _item(db, debt.id)
    assert [(i["amount"], i["paid"]) for i in item["installments"]] == [(100, True), (250, False), (50, False)]
    assert item["saldo_pendiente"] == 300 and item["due_date"] == "2026-08-15"


def test_plan_debt_calendar_rows_use_each_amount(db, test_user):
    today = today_gt()
    first = today + timedelta(days=2)
    debt = create_debt(db, USER_TID, name="Zigi", creditor="Zigi", due_date=None, debt_type="plan",
                       installments=_plan([(400, first.isoformat()), (150, None)]))
    cal = build_calendar(db, USER_TID, first.year, first.month)
    dated = [r for r in cal["items"] if r.get("debt_id") == debt.id]
    assert [(r["amount"], r["action"]) for r in dated] == [(400, "confirm")]
    undated = [r for r in cal["undated"] if r.get("debt_id") == debt.id]
    assert [(r["amount"], r["action"]) for r in undated] == [(150, None)]  # va después de la primera


# ── Conversión de las deudas "sin fecha fija" que ya existían ────────────────

def test_convert_existing_undated_debts_keeps_balance(db, test_user, user_accounts):
    old = Debt(user_id=test_user.id, name="Equipo Sonido", creditor="Tienda", due_date=None,
               installment_amount=200, total_installments=3, paid_installments=1, status="active",
               payment_frequency="none")
    periodic = Debt(user_id=test_user.id, name="Moto", creditor="Banco", due_date=date(2026, 12, 24),
                    installment_amount=312.5, total_installments=6, paid_installments=2, status="active",
                    payment_frequency="monthly")
    db.add_all([old, periodic])
    db.flush()
    db.add(DebtPayment(debt_id=old.id, user_id=test_user.id, amount=200, payment_date=date(2026, 6, 1),
                       account_id=user_accounts["efectivo"].id))
    db.commit()
    before = debt_remaining(old)

    assert convert_undated_debts(db) == 1
    db.refresh(old)
    db.refresh(periodic)
    assert old.debt_type == "monto" and debt_remaining(old) == before == 400
    assert float(old.total_amount) == 600 and float(old.paid_amount) == 200
    assert periodic.debt_type == "cuotas"
    assert convert_undated_debts(db) == 0  # una sola vez
    assert db.get(AppSeed, "debts_undated_to_monto_v1") is not None
