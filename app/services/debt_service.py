"""Deudas: cuotas iguales, sin fecha fija (abonos) y plan de pagos con montos distintos.

Campos que se mantienen al día para que el resto de la app no tenga que distinguir tipos:
- ``installment_amount`` y ``due_date``: la próxima cuota y su fecha (en abonos, lo que se debe).
- ``paid_installments`` / ``total_installments``: avance en cuotas (en abonos, 0 o 1).
- ``total_amount`` / ``paid_amount``: en abonos y planes, lo que se debía y lo que ya se pagó.
El saldo de cualquier deuda sale de ``debt_remaining``.
"""
from datetime import datetime, timedelta, timezone
from dateutil.relativedelta import relativedelta
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import User, Debt, Account, DebtInstallment, DebtPayment
from app.services.finance_db_service import build_saldos_map


LIQUID_TYPES = {"cash", "bank"}


def _usable_card(account: Account) -> bool:
    # Una cuota en quetzales solo puede cargarse a una tarjeta que lleva saldo en quetzales
    return account.account_type == "credit_card" and (account.tc_type or "GTQ") in ("GTQ", "MIXTO")


def parse_iso_date(value: str):
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        raise ValueError("La fecha debe usar formato YYYY-MM-DD.")


def parse_optional_date(value: str | None):
    """Fecha de la deuda: vacía significa sin fecha."""
    if value is None or not str(value).strip():
        return None
    return parse_iso_date(str(value).strip())


def get_user_or_raise(db: Session, telegram_user_id: int) -> User:
    user = db.scalar(select(User).where(User.telegram_user_id == telegram_user_id))
    if not user:
        raise ValueError("Usuario no encontrado.")
    return user


def _payment_account_id(db: Session, user_id: int, account_name: str | None) -> int | None:
    if not account_name:
        return None
    account = db.scalar(select(Account).where(
        Account.user_id == user_id, Account.name == account_name.strip(), Account.is_active == True,
    ))
    if not account or not (account.account_type in LIQUID_TYPES or _usable_card(account)):
        raise ValueError("Se paga desde una cuenta líquida activa o una tarjeta en quetzales.")
    return account.id


def advance_due_date(current: object, frequency: str):
    """Return the next due_date based on payment_frequency."""
    if frequency == "weekly":
        return current + timedelta(weeks=1)
    if frequency == "biweekly":
        return current + timedelta(weeks=2)
    if frequency == "monthly":
        return current + relativedelta(months=1)
    return current  # "none" — no change


def reverse_due_date(current: object, frequency: str):
    """Revert a due_date by one period (inverse of advance_due_date)."""
    if frequency == "weekly":
        return current - timedelta(weeks=1)
    if frequency == "biweekly":
        return current - timedelta(weeks=2)
    if frequency == "monthly":
        return current - relativedelta(months=1)
    return current  # "none" — no change


# ── Saldo y estado ───────────────────────────────────────────────────────────

def debt_type(debt: Debt) -> str:
    return debt.debt_type or "cuotas"


def debt_remaining(debt: Debt) -> float:
    """Lo que falta por pagar de la deuda, en quetzales."""
    if debt_type(debt) in ("monto", "plan") and debt.total_amount is not None:
        return round(max(float(debt.total_amount) - float(debt.paid_amount or 0), 0.0), 2)
    pending = max(debt.total_installments - debt.paid_installments, 0)
    return round(pending * float(debt.installment_amount), 2)


def debt_pending_installments(debt: Debt) -> int:
    if debt_type(debt) == "monto":
        return 1 if debt_remaining(debt) > 0.005 else 0
    return max(debt.total_installments - debt.paid_installments, 0)


def _plan_rows(db: Session, debt: Debt) -> list[DebtInstallment]:
    return list(db.scalars(
        select(DebtInstallment).where(DebtInstallment.debt_id == debt.id).order_by(DebtInstallment.number)
    ).all())


def sync_debt(db: Session, debt: Debt) -> None:
    """Recalcula la próxima cuota, su fecha y el estado a partir de lo pagado."""
    kind = debt_type(debt)
    if kind == "monto":
        remaining = debt_remaining(debt)
        debt.total_installments = 1
        debt.paid_installments = 0 if remaining > 0.005 else 1
        debt.installment_amount = remaining if remaining > 0.005 else float(debt.total_amount or 0)
        debt.status = "active" if remaining > 0.005 else "paid"
        return
    if kind == "plan":
        rows = _plan_rows(db, debt)
        debt.total_installments = len(rows)
        debt.paid_installments = min(debt.paid_installments, len(rows))
        debt.total_amount = round(sum(float(r.amount) for r in rows), 2)
        debt.paid_amount = round(sum(float(r.amount) for r in rows[:debt.paid_installments]), 2)
        upcoming = rows[debt.paid_installments] if debt.paid_installments < len(rows) else None
        if upcoming is not None:
            debt.installment_amount = float(upcoming.amount)
            debt.due_date = upcoming.due_date
        elif rows:
            debt.installment_amount = float(rows[-1].amount)
        debt.status = "active" if upcoming is not None else "paid"
        return
    debt.status = "paid" if debt.paid_installments >= debt.total_installments else "active"


def _replace_plan(db: Session, debt: Debt, user_id: int, installments: list, keep_paid: int) -> None:
    """Deja las cuotas ya pagadas y reemplaza las que faltan por las nuevas, en orden."""
    rows = _plan_rows(db, debt)
    for row in rows[keep_paid:]:
        db.delete(row)
    db.flush()
    now = datetime.now(timezone.utc)
    for i, inst in enumerate(installments, start=keep_paid + 1):
        db.add(DebtInstallment(
            debt_id=debt.id, user_id=user_id, number=i, amount=round(float(inst.amount), 2),
            due_date=parse_optional_date(inst.due_date), created_at=now,
        ))
    db.flush()


# ── Crear y editar ───────────────────────────────────────────────────────────

def create_debt(
    db: Session,
    telegram_user_id: int,
    name: str,
    creditor: str,
    due_date: str | None,
    installment_amount: float | None = None,
    total_installments: int | None = None,
    paid_installments: int = 0,
    payment_frequency: str = "monthly",
    payment_account_name: str | None = None,
    debt_type: str = "cuotas",
    total_amount: float | None = None,
    installments: list | None = None,
) -> Debt:
    user = get_user_or_raise(db, telegram_user_id)
    payment_account_id = _payment_account_id(db, user.id, payment_account_name)
    due = parse_optional_date(due_date)

    debt = Debt(
        user_id=user.id, name=name.strip(), creditor=creditor.strip(), debt_type=debt_type,
        payment_account_id=payment_account_id, paid_amount=0, status="active",
    )
    if debt_type == "cuotas":
        if installment_amount is None or total_installments is None:
            raise ValueError("Escribe la cuota y el total de cuotas.")
        if due is None:
            raise ValueError("Pon la fecha del próximo pago.")
        debt.due_date = due
        debt.installment_amount = installment_amount
        debt.total_installments = total_installments
        debt.paid_installments = paid_installments
        debt.payment_frequency = payment_frequency
    elif debt_type == "monto":
        if not total_amount or total_amount <= 0:
            raise ValueError("Escribe cuánto debes.")
        debt.due_date = due  # fecha límite, opcional
        debt.total_amount = round(total_amount, 2)
        debt.installment_amount = round(total_amount, 2)
        debt.total_installments = 1
        debt.paid_installments = 0
        debt.payment_frequency = "none"
    elif debt_type == "plan":
        if not installments:
            raise ValueError("Agrega al menos una cuota al plan.")
        debt.installment_amount = float(installments[0].amount)
        debt.total_installments = len(installments)
        debt.paid_installments = 0
        debt.payment_frequency = payment_frequency if payment_frequency != "none" else "monthly"
    else:
        raise ValueError("Tipo de deuda inválido.")

    db.add(debt)
    db.flush()
    if debt_type == "plan":
        _replace_plan(db, debt, user.id, installments, keep_paid=0)
    sync_debt(db, debt)
    db.commit()
    db.refresh(debt)
    return debt


def update_debt(
    db: Session,
    telegram_user_id: int,
    debt_id: int,
    name: str,
    creditor: str,
    due_date: str | None,
    installment_amount: float | None = None,
    total_installments: int | None = None,
    payment_frequency: str = "monthly",
    payment_account_name: str | None = None,
    total_amount: float | None = None,
    installments: list | None = None,
) -> Debt:
    user = get_user_or_raise(db, telegram_user_id)
    debt = db.scalar(select(Debt).where(Debt.id == debt_id, Debt.user_id == user.id))
    if not debt:
        raise ValueError("Deuda no encontrada.")

    debt.name = name.strip()
    debt.creditor = creditor.strip()
    debt.payment_account_id = _payment_account_id(db, user.id, payment_account_name)
    due = parse_optional_date(due_date)
    kind = debt_type(debt)

    if kind == "cuotas":
        if installment_amount is None or total_installments is None:
            raise ValueError("Escribe la cuota y el total de cuotas.")
        if payment_frequency == "none":
            raise ValueError("Una deuda de cuotas necesita frecuencia; para abonos libres crea una deuda sin fecha fija.")
        if due is None:
            raise ValueError("Pon la fecha del próximo pago.")
        debt.due_date = due
        debt.installment_amount = installment_amount
        debt.total_installments = total_installments
        debt.payment_frequency = payment_frequency
    elif kind == "monto":
        if total_amount is not None:
            paid = float(debt.paid_amount or 0)
            if total_amount + 0.005 < paid:
                raise ValueError(f"Ya abonaste Q {paid:,.2f}: el total no puede ser menor.")
            debt.total_amount = round(total_amount, 2)
        debt.due_date = due
    elif kind == "plan":
        if installments is not None:
            if not installments and debt.paid_installments == 0:
                raise ValueError("El plan necesita al menos una cuota.")
            _replace_plan(db, debt, user.id, installments, keep_paid=debt.paid_installments)

    sync_debt(db, debt)
    db.commit()
    db.refresh(debt)
    return debt


# ── Pagar ────────────────────────────────────────────────────────────────────

def pay_debt(
    db: Session,
    telegram_user_id: int,
    debt_id: int,
    payment_date: str,
    payment_method: str,
    account_name: str,
    note: str | None = None,
    amount: float | None = None,
) -> Debt:
    user = get_user_or_raise(db, telegram_user_id)

    debt = db.scalar(
        select(Debt).where(Debt.id == debt_id, Debt.user_id == user.id)
    )
    if not debt:
        raise ValueError("Deuda no encontrada.")
    if debt.status == "paid" or debt_pending_installments(debt) == 0:
        raise ValueError("La deuda ya está pagada.")

    kind = debt_type(debt)
    if kind == "monto":
        remaining = debt_remaining(debt)
        needed = round(amount if amount is not None else remaining, 2)
        if needed <= 0:
            raise ValueError("Escribe cuánto abonas.")
        if needed > remaining:
            raise ValueError(f"Abonas más de lo que debes. Saldo: Q {remaining:,.2f}.")
    else:
        # Cuotas y plan: se paga la cuota que sigue, completa
        needed = round(float(debt.installment_amount), 2)

    accounts = db.scalars(select(Account).where(Account.user_id == user.id)).all()
    account_by_name = {a.name.lower(): a for a in accounts}

    account = account_by_name.get(account_name.strip().lower())
    if not account or not account.is_active:
        raise ValueError("La cuenta no existe.")
    pay_date = parse_iso_date(payment_date)

    if account.account_type == "credit_card":
        # Pagar con la tarjeta: la cuota sube el saldo de la tarjeta en quetzales
        if not _usable_card(account):
            raise ValueError(f"{account.name} lleva su saldo en dólares: la cuota en quetzales no se puede cargar ahí.")
        if account.credit_limit is not None:
            from app.services.finance_db_service import build_cc_balances
            card = next((c for c in build_cc_balances(db, user.telegram_user_id) if c["id"] == account.id), None)
            used = float(card["balance_gtq"]) if card else 0.0
            free = round(float(account.credit_limit) - used, 2)
            if needed > free:
                raise ValueError(
                    f"No alcanza el disponible de {account.name}. "
                    f"Disponible: Q {max(free, 0):,.2f} · Necesario: Q {needed:,.2f}."
                )
    elif account.account_type in LIQUID_TYPES:
        saldos = build_saldos_map(db, user.telegram_user_id)
        # Los saldos salen de sumar montos: se redondea a centavos para que 312.4999 cuente como 312.50
        available = round(saldos.get(account.name, 0.0), 2)
        if needed > available:
            raise ValueError(
                f"Saldo insuficiente en {account.name}. "
                f"Disponible: Q {available:,.2f} · Necesario: Q {needed:,.2f}."
            )
    else:
        raise ValueError("La cuota se paga desde una cuenta líquida o una tarjeta de crédito.")

    db.add(DebtPayment(
        debt_id=debt.id,
        user_id=user.id,
        amount=needed,
        payment_date=pay_date,
        account_id=account.id,
        note=note or (f"Abono a deuda: {debt.name}" if kind == "monto" else f"Pago de deuda: {debt.name}"),
    ))

    if kind == "monto":
        debt.paid_amount = round(float(debt.paid_amount or 0) + needed, 2)
    elif kind == "plan":
        debt.paid_installments += 1
    else:
        debt.paid_installments += 1
        if debt.paid_installments < debt.total_installments and debt.due_date is not None:
            debt.due_date = advance_due_date(debt.due_date, debt.payment_frequency)
    sync_debt(db, debt)

    db.commit()
    db.refresh(debt)
    return debt


def revert_payment(db: Session, debt: Debt, payment: DebtPayment) -> None:
    """Deshace en la deuda el efecto de un pago anulado."""
    kind = debt_type(debt)
    if kind == "monto":
        debt.paid_amount = round(max(float(debt.paid_amount or 0) - float(payment.amount), 0.0), 2)
    elif kind == "plan":
        if debt.paid_installments > 0:
            debt.paid_installments -= 1
    elif debt.paid_installments > 0:
        # due_date was advanced when payment was made AND debt wasn't fully paid yet
        was_active = debt.paid_installments < debt.total_installments
        debt.paid_installments -= 1
        if was_active and debt.due_date is not None:
            debt.due_date = reverse_due_date(debt.due_date, debt.payment_frequency)
    sync_debt(db, debt)
