from typing import Literal
from pydantic import BaseModel, Field, field_validator, model_validator

PaymentFrequency = Literal["weekly", "biweekly", "monthly", "none"]
# cuotas: cuotas iguales · monto: sin fecha fija, se abona lo que quieras · plan: cada cuota con su monto y fecha
DebtType = Literal["cuotas", "monto", "plan"]

MAX_PLAN_INSTALLMENTS = 120


def _blank_to_none(value):
    if isinstance(value, str) and not value.strip():
        return None
    return value


class PlanInstallment(BaseModel):
    amount: float = Field(gt=0, le=10_000_000)
    due_date: str | None = Field(default=None, max_length=10)

    @field_validator("due_date", mode="before")
    @classmethod
    def blank_date(cls, value):
        return _blank_to_none(value)


def _check_by_type(m) -> None:
    """Reglas comunes a crear y editar, según el tipo de deuda."""
    if m.debt_type == "cuotas":
        if m.installment_amount is None or m.total_installments is None:
            raise ValueError("Escribe la cuota y el total de cuotas.")
        if m.payment_frequency == "none":
            raise ValueError("Una deuda sin fecha fija se registra como deuda de abonos.")
        if m.due_date is None:
            raise ValueError("Pon la fecha del próximo pago.")
    elif m.debt_type == "monto":
        if m.total_amount is None:
            raise ValueError("Escribe cuánto debes.")
    elif m.debt_type == "plan":
        if not m.installments:
            raise ValueError("Agrega al menos una cuota al plan.")
        if len(m.installments) > MAX_PLAN_INSTALLMENTS:
            raise ValueError(f"El plan admite hasta {MAX_PLAN_INSTALLMENTS} cuotas.")


class DebtCreateRequest(BaseModel):
    telegram_user_id: int
    name: str = Field(min_length=1, max_length=150)
    creditor: str = Field(min_length=1, max_length=150)
    debt_type: DebtType = "cuotas"
    due_date: str | None = Field(default=None, max_length=10)  # cuotas: próximo pago · monto: fecha límite opcional
    # Cuotas iguales
    installment_amount: float | None = Field(default=None, gt=0)
    total_installments: int | None = Field(default=None, gt=0)
    paid_installments: int = Field(default=0, ge=0)
    payment_frequency: PaymentFrequency = "monthly"
    # Abonos: cuánto debes hoy
    total_amount: float | None = Field(default=None, gt=0, le=100_000_000)
    # Plan: cada cuota pendiente con su monto y fecha (las ya pagadas no se anotan)
    installments: list[PlanInstallment] | None = None
    payment_account_name: str | None = Field(default=None, max_length=100)

    @field_validator("due_date", mode="before")
    @classmethod
    def blank_date(cls, value):
        return _blank_to_none(value)

    @model_validator(mode="after")
    def validate_by_type(self):
        # Compatibilidad: una deuda de cuotas "sin fecha fija" se registra como deuda de abonos
        if self.debt_type == "cuotas" and self.payment_frequency == "none":
            if self.installment_amount is None or self.total_installments is None:
                raise ValueError("Escribe cuánto debes.")
            pending = max(self.total_installments - self.paid_installments, 0)
            self.debt_type = "monto"
            self.total_amount = round(pending * self.installment_amount, 2)
        if self.debt_type == "cuotas" and self.total_installments is not None \
                and self.paid_installments > self.total_installments:
            raise ValueError("paid_installments no puede ser mayor que total_installments.")
        _check_by_type(self)
        return self


class DebtCreateResponse(BaseModel):
    id: int
    ok: bool
    message: str


class DebtPayRequest(BaseModel):
    telegram_user_id: int
    debt_id: int
    payment_date: str = Field(max_length=10)  # YYYY-MM-DD
    payment_method: str = Field(max_length=30)
    account_name: str = Field(min_length=1, max_length=100)
    # Solo para deudas de abonos: cuánto abonas (si falta, se abona todo lo que se debe)
    amount: float | None = Field(default=None, gt=0)
    note: str | None = Field(default=None, max_length=500)


class DebtPayResponse(BaseModel):
    debt_id: int
    ok: bool
    message: str
    paid_installments: int
    pending_installments: int
    status: str
    remaining: float | None = None


class DebtUpdateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=150)
    creditor: str = Field(min_length=1, max_length=150)
    due_date: str | None = Field(default=None, max_length=10)
    installment_amount: float | None = Field(default=None, gt=0)
    total_installments: int | None = Field(default=None, gt=0)
    payment_frequency: PaymentFrequency = "monthly"
    total_amount: float | None = Field(default=None, gt=0, le=100_000_000)
    # Plan: las cuotas que faltan por pagar, en orden (las pagadas no se tocan)
    installments: list[PlanInstallment] | None = None
    payment_account_name: str | None = Field(default=None, max_length=100)

    @field_validator("due_date", mode="before")
    @classmethod
    def blank_date(cls, value):
        return _blank_to_none(value)


class DebtUpdateResponse(BaseModel):
    id: int
    ok: bool
    message: str
