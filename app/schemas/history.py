from app.schemas import ResponseModel


class HistoryItem(ResponseModel):
    id: int
    movement_date: str
    movement_type: str
    subtype: str
    amount: float
    destination_amount: float | None = None

    source_account: str | None = None
    target_account: str | None = None
    transfer_account: str | None = None

    category_name: str | None = None
    loan_person_name: str | None = None
    debt_name: str | None = None
    payment_method: str | None = None
    credit_card_account_id: int | None = None
    credit_card_account_name: str | None = None
    # 'USD' cuando el cargo se hizo en dólares; amount_usd trae esos dólares
    currency: str = "GTQ"
    amount_usd: float | None = None
    # Movimiento entre monedas: moneda en que llega destination_amount
    destination_currency: str | None = None
    note: str | None = None

    is_void: bool
    record_type: str = "movement"  # 'movement' | 'loan_payment' | 'debt_payment'


class HistoryResponse(ResponseModel):
    items: list[HistoryItem]
    total: int        # items in this page
    total_count: int  # total matching records (for pagination)
