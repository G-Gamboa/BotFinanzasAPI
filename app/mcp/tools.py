"""Herramientas MCP sobre el calendario del bot.

Cada herramienta abre su propia sesión de base, usa los mismos servicios que la
Mini App y, si cambia algo, avisa por Telegram y refresca la Mini App abierta.
"""
import logging
from datetime import date
from typing import Annotated, Any, Callable, Literal

from pydantic import Field, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from app.db.models import ScheduledOccurrence
from app.schemas.calendar import ConfirmDebt, ConfirmScheduled, ScheduledItemCreate, ScheduledItemUpdate
from app.schemas.transactions import CreditCardPaymentRequest, MovementCreateRequest
from app.services import calendar_service as svc
from app.services.calendar_reminders import KIND_LABEL, _q, _short
from app.services.finance_context import FinanceContext
from app.services.finance_db_service import build_cc_balances, build_saldos_map, today_gt
from app.services.history_service import build_history, void_debt_payment, void_loan_payment
from app.services.transaction_service import (
    create_movement,
    create_tc_payment,
    update_movement,
    void_movement,
    void_tc_payment,
)

logger = logging.getLogger(__name__)

LIQUID_TYPES = {"cash", "bank"}
CARD_KINDS = {"cargo_tc", "abono"}

Kind = Literal["ingreso", "pago", "abono", "cargo_tc", "recordatorio"]
Recurrence = Literal["none", "weekly", "biweekly", "monthly"]
Currency = Literal["GTQ", "USD"]
PayMethod = Literal["cash", "transfer", "credit_card"]

MovKind = Literal["ingreso", "egreso", "transferencia"]
MovSubtype = Literal["normal", "ahorro", "inversion", "prestamo"]
MovDirection = Literal["GUARDAR", "RETIRAR", "INVERTIR", "RETIRAR_INV", "MOVER_INV", "DAR", "DAR_TC", "COBRAR"]
RecordKind = Literal["movimiento", "abono_tarjeta", "cobro", "pago_deuda"]

Notifier = Callable[[int, str], None]

INSTRUCTIONS = """\
Calendario financiero del bot de finanzas en Telegram (montos en quetzales, Guatemala).
- Usa ver_mes para ver lo planeado del mes, el efectivo proyectado y los item_id antes de editar.
- ver_historial muestra lo que ya está registrado; úsalo para revisar antes de marcar algo como hecho.
- Tipos: ingreso (entra dinero), pago (sale en efectivo o transferencia), cargo_tc (consumo con tarjeta),
  abono (pago a la tarjeta) y recordatorio (solo aviso, no mueve dinero).
- Las filas con "origen" (cuotas de deudas, cortes y pagos de tarjeta, visacuotas, cobros) las calcula el bot:
  no tienen item_id y no se editan con estas herramientas.
- Fechas siempre en formato AAAA-MM-DD.
- marcar_hecho registra el movimiento real en el bot (salvo registrar=false): úsalo solo cuando el usuario
  confirme que el movimiento ya ocurrió.
- Para un gasto, ingreso o transferencia que no estaba planeado usa registrar_movimiento (directo, sin
  calendario); abonar_tarjeta y pagar_deuda para pagos a la tarjeta y a deudas; editar_movimiento y
  anular_registro para corregir.
"""


# ── Aviso por Telegram ─────────────────────────────────────────────────────────

def telegram_notifier(telegram_user_id: int, text: str) -> None:
    """Refresca la Mini App abierta y manda el cambio por Telegram. Nunca falla hacia afuera."""
    from app.config import get_settings
    from app.services.calendar_reminders import _send_plain
    from app.ws.manager import manager

    try:
        manager.broadcast_from_sync(telegram_user_id, {"event": "invalidate", "scope": "financial"})
    except Exception as exc:  # pragma: no cover - el refresco es opcional
        logger.warning("MCP: no se pudo refrescar la Mini App: %s", exc)
    try:
        _send_plain(get_settings().telegram_bot_token, telegram_user_id, text)
    except Exception as exc:
        logger.warning("MCP: no se pudo avisar por Telegram: %s", exc)


# ── Ayudantes ──────────────────────────────────────────────────────────────────

def _describe(kind: str, concept: str, amount: float | None, currency: str, when: date | None) -> str:
    parts = [f"{KIND_LABEL.get(kind, kind)}: {concept}"]
    if amount is not None:
        parts.append(f"${amount:,.2f}" if currency == "USD" else _q(amount))
    parts.append(_short(when) if when else "sin fecha")
    return " · ".join(parts)


def _active_cards(ctx: FinanceContext) -> list:
    return [a for a in ctx.accounts if a.account_type == "credit_card" and a.is_active]


def _card_id(ctx: FinanceContext, tarjeta: str | None, needs_card: bool) -> int | None:
    """Tarjeta por id o nombre. Si hace falta una y solo hay una tarjeta activa, usa esa."""
    cards = _active_cards(ctx)
    if tarjeta is None or not str(tarjeta).strip():
        return cards[0].id if needs_card and len(cards) == 1 else None
    wanted = str(tarjeta).strip().lower()
    for card in cards:
        if str(card.id) == wanted or card.name.lower() == wanted:
            return card.id
    partial = [c for c in cards if wanted in c.name.lower()]
    if len(partial) == 1:
        return partial[0].id
    names = ", ".join(c.name for c in cards) or "ninguna"
    raise ValueError(f"No encontré la tarjeta '{tarjeta}'. Tarjetas activas: {names}.")


def _row(r: dict) -> dict:
    out: dict[str, Any] = {
        "fecha": r.get("date"),
        "tipo": r["kind"],
        "concepto": r["concept"],
        "monto_q": r.get("amount_gtq"),
        "hecho": bool(r.get("done")),
    }
    if r.get("source") == "scheduled":
        out["item_id"] = r["item_id"]
    else:
        out["origen"] = r.get("source")
    if r.get("debt_id"):
        out["deuda_id"] = r["debt_id"]
    if r.get("currency") == "USD" and r.get("amount") is not None:
        out["monto_usd"] = r["amount"]
    if r.get("late"):
        out["atrasado"] = True
    if r.get("needs_amount"):
        out["falta_monto"] = True
    if r.get("recurring"):
        out["repite"] = r.get("recurrence")
    if r.get("note"):
        out["nota"] = r["note"]
    if r.get("credit_card_name"):
        out["tarjeta"] = r["credit_card_name"]
    if r.get("payment_method"):
        out["metodo_pago"] = r["payment_method"]
    if r.get("category_name"):
        out["categoria"] = r["category_name"]
    if r.get("account_name"):
        out["cuenta"] = r["account_name"]
    return out


_HISTORY_FIELDS = (
    ("movement_type", "tipo"), ("subtype", "subtipo"), ("amount", "monto_q"),
    ("destination_amount", "monto_destino"), ("source_account", "desde"), ("target_account", "hacia"),
    ("transfer_account", "cuenta_transferencia"), ("category_name", "categoria"),
    ("loan_person_name", "persona"), ("debt_name", "deuda"), ("payment_method", "metodo_pago"),
    ("credit_card_account_name", "tarjeta"), ("note", "nota"),
)


_RECORD_LABEL = {"movement": "movimiento", "loan_payment": "cobro", "debt_payment": "pago_deuda"}


def _history_row(item: dict) -> dict:
    out: dict[str, Any] = {
        "id": item["id"],
        "registro": _RECORD_LABEL.get(item.get("record_type", "movement"), item.get("record_type")),
        "fecha": item["movement_date"],
    }
    for key, label in _HISTORY_FIELDS:
        if item.get(key) not in (None, ""):
            out[label] = item[key]
    return out


# ── Herramientas ───────────────────────────────────────────────────────────────

class CalendarTools:
    """Lógica de cada herramienta, separada del registro para poder probarla directo."""

    def __init__(self, session_factory: Callable[[], Session], telegram_user_id: int,
                 notifier: Notifier | None = None):
        self._session_factory = session_factory
        self.uid = telegram_user_id
        self._notify = notifier or telegram_notifier

    def _run(self, fn):
        db = self._session_factory()
        try:
            return fn(db)
        except (ValueError, ValidationError) as exc:
            db.rollback()
            if isinstance(exc, ValidationError):
                err = exc.errors()[0]
                field = ".".join(str(p) for p in err.get("loc", ()))
                message = f"{field}: {err['msg']}" if field else err["msg"]
            else:
                message = str(exc)
            raise ToolError(message) from exc
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def _changed(self, line: str) -> str:
        self._notify(self.uid, f"Claude actualizó tu calendario:\n- {line}")
        return line

    # Lectura

    def ver_mes(self, anio: int | None = None, mes: int | None = None) -> dict:
        today = today_gt()
        year, month = anio or today.year, mes or today.month
        if not 1 <= month <= 12:
            raise ToolError("El mes va de 1 a 12.")

        def fn(db: Session):
            cal = svc.build_calendar(db, self.uid, year, month)
            projection = cal.get("projection") or {}
            lowest = projection.get("lowest")
            return {
                "mes": f"{year}-{month:02d}",
                "hoy": cal["today"],
                "efectivo_actual_q": cal["summary"]["cash_now"],
                "por_entrar_q": cal["summary"]["pending_in"],
                "por_salir_q": cal["summary"]["pending_out"],
                "saldo_fin_de_mes_q": cal["summary"]["projected_end"],
                "punto_mas_bajo": {"fecha": lowest["date"], "saldo_q": lowest["balance"]} if lowest else None,
                "primer_dia_en_negativo": projection.get("first_negative"),
                "movimientos": [_row(r) for r in cal["items"]],
                "sin_fecha": [_row(r) for r in cal["undated"]],
                "tarjetas": [
                    {
                        "nombre": c["name"], "corte": c["close_date"], "fecha_pago": c["payment_date"],
                        "pendiente_q": c["pending_gtq"], "abonos_planeados_q": c["planned_gtq"],
                        "falta_planear_q": c["gap_gtq"],
                    }
                    for c in cal["cards"]
                ],
                "notas": [n["text"] for n in cal["notes"]],
            }
        return self._run(fn)

    def ver_saldos(self) -> dict:
        def fn(db: Session):
            ctx = FinanceContext(db, self.uid)
            types = {a.name: a.account_type for a in ctx.accounts if a.is_active}
            saldos = build_saldos_map(db, self.uid, ctx)
            cuentas = {name: round(v, 2) for name, v in saldos.items() if types.get(name) in LIQUID_TYPES}
            tarjetas = []
            for c in build_cc_balances(db, self.uid, ctx):
                limit = c.get("credit_limit")
                tarjetas.append({
                    "id": c["id"], "nombre": c["name"], "saldo_q": c["balance_gtq"], "limite_q": limit,
                    "disponible_q": round(limit - c["balance_gtq"], 2) if limit is not None else None,
                    "contado_pendiente_q": c.get("pending_to_pay_gtq"),
                    "ultimo_corte": c.get("last_close_date"), "dia_de_pago": c.get("payment_due_day"),
                })
            return {"efectivo_total_q": round(sum(cuentas.values()), 2), "cuentas": cuentas, "tarjetas": tarjetas}
        return self._run(fn)

    def ver_cuentas_y_categorias(self) -> dict:
        def fn(db: Session):
            ctx = FinanceContext(db, self.uid)
            cats = [c for c in ctx.categories if c.is_active]
            return {
                "cuentas": [a.name for a in ctx.accounts if a.is_active and a.account_type in LIQUID_TYPES],
                "tarjetas": [{"id": int(a.id), "nombre": a.name, "moneda": a.tc_type or "GTQ"}
                             for a in _active_cards(ctx)],
                "categorias_ingreso": sorted(c.name for c in cats if c.kind == "ING"),
                "categorias_egreso": sorted(c.name for c in cats if c.kind == "EGR"),
            }
        return self._run(fn)

    def ver_historial(self, desde: str | None = None, hasta: str | None = None,
                      tipo: Literal["ING", "EGR", "MOV"] | None = None, categoria: str | None = None,
                      texto: str | None = None, monto_min: float | None = None, monto_max: float | None = None,
                      limite: int = 50, pagina: int = 1) -> dict:
        limite = max(1, min(limite, 200))
        pagina = max(1, pagina)

        def fn(db: Session):
            res = build_history(
                db, self.uid, date_from=desde, date_to=hasta, movement_type=tipo, category_name=categoria,
                note=texto, amount_min=monto_min, amount_max=monto_max,
                limit=limite, offset=(pagina - 1) * limite,
            )
            return {
                "movimientos": [_history_row(i) for i in res["items"]],
                "en_esta_pagina": res["total"],
                "total": res["total_count"],
                "pagina": pagina,
                "hay_mas": pagina * limite < res["total_count"],
            }
        return self._run(fn)

    # Escritura

    def agregar_programado(self, tipo: Kind, concepto: str, fecha: str | None = None,
                           monto: float | None = None, moneda: Currency = "GTQ",
                           repeticion: Recurrence = "none", fecha_fin: str | None = None,
                           nota: str | None = None, cuenta: str | None = None, categoria: str | None = None,
                           metodo_pago: PayMethod | None = None, tarjeta: str | None = None) -> dict:
        def fn(db: Session):
            ctx = FinanceContext(db, self.uid)
            card_id = _card_id(ctx, tarjeta, tipo in CARD_KINDS or metodo_pago == "credit_card")
            item = svc.create_item(db, self.uid, ScheduledItemCreate(
                telegram_user_id=self.uid, kind=tipo, concept=concepto, amount=monto, currency=moneda,
                start_date=fecha, recurrence=repeticion, end_date=fecha_fin, note=nota,
                account_name=cuenta, category_name=categoria, payment_method=metodo_pago,
                credit_card_account_id=card_id,
            ))
            amount = float(item.amount) if item.amount is not None else None
            return int(item.id), _describe(item.kind, item.concept, amount, item.currency, item.start_date)
        item_id, line = self._run(fn)
        return {"ok": True, "item_id": item_id, "mensaje": self._changed(f"Agregado: {line}")}

    def editar_programado(self, item_id: int, concepto: str | None = None, monto: float | None = None,
                          moneda: Currency | None = None, fecha: str | None = None,
                          repeticion: Recurrence | None = None, fecha_fin: str | None = None,
                          nota: str | None = None, cuenta: str | None = None, categoria: str | None = None,
                          metodo_pago: PayMethod | None = None, tarjeta: str | None = None) -> dict:
        def fn(db: Session):
            ctx = FinanceContext(db, self.uid)
            fields: dict[str, Any] = {}
            for key, value in (("concept", concepto), ("amount", monto), ("currency", moneda),
                               ("recurrence", repeticion)):
                if value is not None:
                    fields[key] = value
            # En estos, "" borra el valor
            for key, value in (("start_date", fecha), ("end_date", fecha_fin), ("note", nota),
                               ("account_name", cuenta), ("category_name", categoria)):
                if value is not None:
                    fields[key] = value or None
            if metodo_pago is not None:
                fields["payment_method"] = metodo_pago
            if tarjeta is not None:
                fields["credit_card_account_id"] = _card_id(ctx, tarjeta, False) if tarjeta.strip() else None
            if not fields:
                raise ValueError("No indicaste nada que cambiar.")
            item = svc.update_item(db, self.uid, item_id, ScheduledItemUpdate(telegram_user_id=self.uid, **fields))
            amount = float(item.amount) if item.amount is not None else None
            return _describe(item.kind, item.concept, amount, item.currency, item.start_date)
        line = self._run(fn)
        return {"ok": True, "item_id": item_id, "mensaje": self._changed(f"Editado: {line}")}

    def ajustar_fecha(self, item_id: int, fecha: str | None = None, monto: float | None = None,
                      omitir: bool | None = None, desmarcar: bool = False) -> dict:
        def fn(db: Session):
            ctx = FinanceContext(db, self.uid)
            item = svc._get_item(db, ctx.user.id, item_id)
            label = KIND_LABEL.get(item.kind, item.kind)
            when = _short(date.fromisoformat(fecha)) if fecha else "sin fecha"
            if desmarcar:
                svc.undo_reminder(db, self.uid, item_id, fecha)
                return f"Vuelve a pendiente: {label}: {item.concept} · {when}"
            if monto is None and omitir is None:
                raise ValueError("Indica el monto de esa fecha, omitir o desmarcar.")
            svc.set_occurrence(db, self.uid, item_id, fecha, amount=monto,
                               set_amount=monto is not None, skip=omitir)
            if omitir:
                return f"Omitido solo el {when}: {label}: {item.concept}"
            if omitir is False and monto is None:
                return f"Activado otra vez el {when}: {label}: {item.concept}"
            return f"Monto del {when}: {label}: {item.concept} · {_q(monto)}"
        line = self._run(fn)
        return {"ok": True, "item_id": item_id, "mensaje": self._changed(line)}

    def marcar_hecho(self, item_id: int, fecha: str | None = None, fecha_pago: str | None = None,
                     monto: float | None = None, registrar: bool = True, cuenta: str | None = None,
                     categoria: str | None = None, metodo_pago: PayMethod | None = None,
                     tarjeta: str | None = None, moneda_cargo: Currency | None = None,
                     dolares_abonados: float | None = None, nota: str | None = None) -> dict:
        def fn(db: Session):
            ctx = FinanceContext(db, self.uid)
            item = svc._get_item(db, ctx.user.id, item_id)
            due = fecha
            if due is None and item.start_date is not None:
                if item.recurrence != "none":
                    raise ValueError("Este programado se repite: indica la fecha que quieres marcar.")
                due = item.start_date.isoformat()
            due_date = date.fromisoformat(due) if due else None

            # Lo que no se indica sale de lo planeado y de lo que el bot ya sugiere
            amount = monto
            if amount is None:
                occ = db.scalar(select(ScheduledOccurrence).where(
                    ScheduledOccurrence.item_id == item.id,
                    ScheduledOccurrence.due_date.is_(None) if due_date is None
                    else ScheduledOccurrence.due_date == due_date,
                ))
                planned = occ.amount if occ is not None and occ.amount is not None else item.amount
                amount = float(planned) if planned is not None else None
            category_name = categoria
            if category_name is None and item.category_id:
                cat = next((c for c in ctx.categories if c.id == item.category_id), None)
                category_name = cat.name if cat else None
            account_name = cuenta
            if account_name is None and item.account_id and item.account_id in ctx.account_by_id:
                account_name = ctx.account_by_id[item.account_id].name
            method = metodo_pago or item.payment_method
            card_id = _card_id(ctx, tarjeta, item.kind in CARD_KINDS or method == "credit_card") if tarjeta \
                else (item.credit_card_account_id or _card_id(ctx, None, item.kind in CARD_KINDS))

            svc.confirm_scheduled(db, self.uid, ConfirmScheduled(
                telegram_user_id=self.uid, item_id=item_id, due_date=due,
                payment_date=fecha_pago or today_gt().isoformat(), amount=amount,
                charge_currency=moneda_cargo, usd_paid=dolares_abonados, account_name=account_name,
                category_name=category_name, payment_method=method, credit_card_account_id=card_id,
                note=nota, create_record=registrar,
            ))
            return _describe(item.kind, item.concept, amount, moneda_cargo or item.currency, due_date)
        line = self._run(fn)
        return {"ok": True, "item_id": item_id, "mensaje": self._changed(f"Hecho: {line}")}

    def quitar_programado(self, item_id: int) -> dict:
        def fn(db: Session):
            ctx = FinanceContext(db, self.uid)
            item = svc._get_item(db, ctx.user.id, item_id)
            amount = float(item.amount) if item.amount is not None else None
            line = _describe(item.kind, item.concept, amount, item.currency, item.start_date)
            svc.delete_item(db, self.uid, item_id)
            return line
        line = self._run(fn)
        return {"ok": True, "item_id": item_id, "mensaje": self._changed(f"Quitado: {line}")}


    # Registro directo (sin pasar por el calendario)

    def registrar_movimiento(self, tipo: MovKind, monto: float, fecha: str | None = None,
                             categoria: str | None = None, cuenta: str | None = None,
                             metodo_pago: PayMethod | None = None, tarjeta: str | None = None,
                             moneda: Currency = "GTQ", nota: str | None = None,
                             subtipo: MovSubtype = "normal", direccion: MovDirection | None = None,
                             desde: str | None = None, hacia: str | None = None,
                             monto_destino: float | None = None, persona: str | None = None,
                             meta_ahorro_id: int | None = None) -> dict:
        when = fecha or today_gt().isoformat()

        def fn(db: Session):
            ctx = FinanceContext(db, self.uid)
            fields: dict[str, Any] = dict(telegram_user_id=self.uid, movement_date=when, note=nota)
            if tipo == "transferencia":
                direction = direccion or "NORMAL"
                if subtipo != "normal" and direction == "NORMAL":
                    raise ValueError("Indica la dirección: ahorro GUARDAR o RETIRAR; inversión INVERTIR, "
                                     "RETIRAR_INV o MOVER_INV; préstamo DAR, DAR_TC o COBRAR.")
                card_id = _card_id(ctx, tarjeta, direction == "DAR_TC") if direction == "DAR_TC" else None
                fields.update(
                    movement_type="MOV", amount=monto, mov_subtype=subtipo.upper(), mov_direction=direction,
                    source_account_name=desde, target_account_name=hacia, destination_amount=monto_destino,
                    loan_person_name=persona, savings_goal_id=meta_ahorro_id, credit_card_account_id=card_id,
                )
                label = {"normal": "Transferencia", "ahorro": "Ahorro", "inversion": "Inversión",
                         "prestamo": "Préstamo"}[subtipo]
                detail = " -> ".join(x for x in (desde, hacia) if x) or (persona or "")
            else:
                if not categoria:
                    raise ValueError("Indica la categoría (ver_cuentas_y_categorias da las válidas).")
                use_card = metodo_pago == "credit_card" or (tarjeta and metodo_pago is None)
                if tipo == "egreso" and use_card:
                    card_id = _card_id(ctx, tarjeta, True)
                    card = ctx.account_by_id.get(card_id) if card_id else None
                    if card is None:
                        raise ValueError("Indica la tarjeta.")
                    amount, amount_foreign = svc.card_charge(card, monto, moneda, svc._Lookups(ctx).rate_default)
                    fields.update(movement_type="EGR", amount=amount, amount_foreign=amount_foreign,
                                  category_name=categoria, payment_method="credit_card",
                                  credit_card_account_id=card.id)
                    detail = card.name
                else:
                    if moneda != "GTQ":
                        raise ValueError("Sin tarjeta, el monto va en quetzales.")
                    method, account_name = svc._liquid_payment(metodo_pago, cuenta)
                    fields.update(movement_type="ING" if tipo == "ingreso" else "EGR", amount=monto,
                                  category_name=categoria, payment_method=method, account_name=account_name)
                    detail = account_name
                label = "Ingreso" if tipo == "ingreso" else "Egreso"
                detail = f"{categoria} · {detail}"
            movement = create_movement(db, MovementCreateRequest(**fields))
            shown = f"${monto:,.2f}" if moneda == "USD" else _q(monto)
            parts = [label, nota or "", shown, detail, _short(date.fromisoformat(when))]
            return int(movement.id), " · ".join(p for p in parts if p)
        movement_id, line = self._run(fn)
        return {"ok": True, "id": movement_id, "registro": "movimiento",
                "mensaje": self._changed(f"Registrado: {line}")}

    def abonar_tarjeta(self, monto: float, cuenta: str, fecha: str | None = None, tarjeta: str | None = None,
                       dolares: float | None = None, nota: str | None = None) -> dict:
        when = fecha or today_gt().isoformat()

        def fn(db: Session):
            ctx = FinanceContext(db, self.uid)
            card_id = _card_id(ctx, tarjeta, True)
            if card_id is None:
                raise ValueError("Indica la tarjeta.")
            payment = create_tc_payment(db, CreditCardPaymentRequest(
                telegram_user_id=self.uid, credit_card_account_id=card_id, amount=monto, amount_usd=dolares,
                payment_date=when, account_name=cuenta, note=nota,
            ))
            card = ctx.account_by_id[card_id].name
            usd = f" (${dolares:,.2f})" if dolares else ""
            return int(payment.id), f"Abono a {card} · {_q(monto)}{usd} desde {cuenta} · {_short(date.fromisoformat(when))}"
        payment_id, line = self._run(fn)
        return {"ok": True, "id": payment_id, "registro": "abono_tarjeta", "mensaje": self._changed(line)}

    def pagar_deuda(self, deuda_id: int, fecha: str | None = None, monto: float | None = None,
                    metodo_pago: PayMethod | None = None, cuenta: str | None = None, nota: str | None = None) -> dict:
        when = fecha or today_gt().isoformat()

        def fn(db: Session):
            result = svc.confirm_debt(db, self.uid, ConfirmDebt(
                telegram_user_id=self.uid, debt_id=deuda_id, payment_date=when, account_name=cuenta,
                payment_method=metodo_pago, amount=monto, note=nota,
            ))
            from app.db.models import Debt
            debt = db.get(Debt, result["debt_id"])
            amount = f" · {_q(monto)}" if monto else ""
            return f"Pago de deuda: {debt.name if debt else deuda_id}{amount} · {_short(date.fromisoformat(when))}"
        line = self._run(fn)
        return {"ok": True, "deuda_id": deuda_id, "mensaje": self._changed(line)}

    def editar_movimiento(self, id: int, fecha: str | None = None, monto: float | None = None,
                          nota: str | None = None, categoria: str | None = None,
                          metodo_pago: PayMethod | None = None, tarjeta: str | None = None) -> dict:
        if all(v is None for v in (fecha, monto, nota, categoria, metodo_pago, tarjeta)):
            raise ToolError("No indicaste nada que cambiar.")

        def fn(db: Session):
            ctx = FinanceContext(db, self.uid)
            card_id = _card_id(ctx, tarjeta, False) if tarjeta else None
            movement = update_movement(
                db=db, telegram_user_id=self.uid, movement_id=id, movement_date=fecha, amount=monto,
                note=nota, category_name=categoria, payment_method=metodo_pago, credit_card_account_id=card_id,
            )
            db.commit()
            return f"Movimiento editado: {movement.note or ''} · {_q(float(movement.amount))} · " \
                   f"{_short(movement.movement_date)}".replace(":  · ", ": ")
        line = self._run(fn)
        return {"ok": True, "id": id, "mensaje": self._changed(line)}

    def anular_registro(self, registro: RecordKind, id: int, motivo: str | None = None) -> dict:
        def fn(db: Session):
            if registro == "movimiento":
                rec = void_movement(db, self.uid, id, motivo)
                desc = f"movimiento {_q(float(rec.amount))} del {_short(rec.movement_date)}"
            elif registro == "abono_tarjeta":
                rec = void_tc_payment(db, self.uid, id, motivo)
                desc = f"abono a tarjeta {_q(float(rec.amount))} del {_short(rec.payment_date)}"
            elif registro == "cobro":
                rec = void_loan_payment(db, self.uid, id, motivo)
                desc = f"cobro {_q(float(rec.amount))} del {_short(rec.payment_date)}"
            else:
                rec = void_debt_payment(db, self.uid, id, motivo)
                desc = f"pago de deuda {_q(float(rec.amount))} del {_short(rec.payment_date)}"
            db.commit()
            return f"Anulado: {desc}" + (f" ({motivo})" if motivo else "")
        line = self._run(fn)
        return {"ok": True, "id": id, "registro": registro, "mensaje": self._changed(line)}


# ── Registro en el servidor MCP ────────────────────────────────────────────────

_READ = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
_WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
_DELETE = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)

FechaParam = Annotated[str | None, Field(description="Fecha en formato AAAA-MM-DD.")]
TarjetaParam = Annotated[str | None, Field(
    description="Nombre o id de la tarjeta. Si hay una sola tarjeta activa no hace falta.")]


def register_tools(server: MCPServer, tools: CalendarTools) -> None:
    @server.tool(annotations=_READ)
    def ver_mes(
        anio: Annotated[int | None, Field(description="Año, por defecto el actual.")] = None,
        mes: Annotated[int | None, Field(description="Mes de 1 a 12, por defecto el actual.")] = None,
    ) -> dict:
        """Calendario de un mes: cada movimiento planeado o hecho con su item_id, el efectivo actual,
        lo que falta por entrar y salir, el punto más bajo del efectivo y lo pendiente de cada tarjeta."""
        return tools.ver_mes(anio, mes)

    @server.tool(annotations=_READ)
    def ver_saldos() -> dict:
        """Saldo actual de cada cuenta de efectivo o banco, y de cada tarjeta: saldo, límite, disponible
        y pago de contado pendiente."""
        return tools.ver_saldos()

    @server.tool(annotations=_READ)
    def ver_cuentas_y_categorias() -> dict:
        """Nombres válidos de cuentas, tarjetas y categorías, para usarlos al agregar o marcar movimientos."""
        return tools.ver_cuentas_y_categorias()

    @server.tool(annotations=_READ)
    def ver_historial(
        desde: Annotated[str | None, Field(description="Desde esta fecha, AAAA-MM-DD.")] = None,
        hasta: Annotated[str | None, Field(description="Hasta esta fecha, AAAA-MM-DD.")] = None,
        tipo: Annotated[Literal["ING", "EGR", "MOV"] | None, Field(
            description="ING ingresos, EGR egresos, MOV transferencias entre cuentas.")] = None,
        categoria: str | None = None,
        texto: Annotated[str | None, Field(description="Busca en la nota del movimiento.")] = None,
        monto_min: float | None = None,
        monto_max: float | None = None,
        limite: Annotated[int, Field(description="Cuántos por página, hasta 200.")] = 50,
        pagina: int = 1,
    ) -> dict:
        """Movimientos registrados en el bot (ingresos, egresos, transferencias, cobros y pagos de deudas),
        del más reciente al más viejo. No incluye los anulados."""
        return tools.ver_historial(desde, hasta, tipo, categoria, texto, monto_min, monto_max, limite, pagina)

    @server.tool(annotations=_WRITE)
    def agregar_programado(
        tipo: Annotated[Kind, Field(description="ingreso, pago, cargo_tc (consumo con tarjeta), "
                                                "abono (pago a la tarjeta) o recordatorio.")],
        concepto: Annotated[str, Field(description="Descripción corta, como aparece en el calendario.")],
        fecha: FechaParam = None,
        monto: Annotated[float | None, Field(description="Monto en la moneda indicada. Vacío si aún no se "
                                                         "sabe (queda por anotar).")] = None,
        moneda: Currency = "GTQ",
        repeticion: Annotated[Recurrence, Field(description="none, weekly, biweekly o monthly.")] = "none",
        fecha_fin: Annotated[str | None, Field(description="Última fecha si se repite, AAAA-MM-DD.")] = None,
        nota: str | None = None,
        cuenta: Annotated[str | None, Field(description="Cuenta de efectivo o banco sugerida.")] = None,
        categoria: Annotated[str | None, Field(description="Categoría sugerida para cuando se confirme.")] = None,
        metodo_pago: Annotated[PayMethod | None, Field(description="cash, transfer o credit_card.")] = None,
        tarjeta: TarjetaParam = None,
    ) -> dict:
        """Agrega un movimiento planeado al calendario del bot. El usuario recibe un aviso por Telegram."""
        return tools.agregar_programado(tipo, concepto, fecha, monto, moneda, repeticion, fecha_fin,
                                        nota, cuenta, categoria, metodo_pago, tarjeta)

    @server.tool(annotations=_WRITE)
    def editar_programado(
        item_id: Annotated[int, Field(description="item_id que devuelve ver_mes.")],
        concepto: str | None = None,
        monto: float | None = None,
        moneda: Currency | None = None,
        fecha: Annotated[str | None, Field(description="Nueva fecha AAAA-MM-DD; \"\" lo deja sin fecha.")] = None,
        repeticion: Recurrence | None = None,
        fecha_fin: Annotated[str | None, Field(description="AAAA-MM-DD; \"\" quita el fin.")] = None,
        nota: Annotated[str | None, Field(description="\"\" borra la nota.")] = None,
        cuenta: Annotated[str | None, Field(description="\"\" quita la cuenta sugerida.")] = None,
        categoria: Annotated[str | None, Field(description="\"\" quita la categoría sugerida.")] = None,
        metodo_pago: PayMethod | None = None,
        tarjeta: Annotated[str | None, Field(description="Nombre o id; \"\" quita la tarjeta.")] = None,
    ) -> dict:
        """Cambia un movimiento planeado completo (todas sus fechas si se repite). Solo cambia lo que indiques.
        Para cambiar una sola fecha de algo que se repite usa ajustar_fecha."""
        return tools.editar_programado(item_id, concepto, monto, moneda, fecha, repeticion, fecha_fin,
                                       nota, cuenta, categoria, metodo_pago, tarjeta)

    @server.tool(annotations=_WRITE)
    def ajustar_fecha(
        item_id: Annotated[int, Field(description="item_id que devuelve ver_mes.")],
        fecha: Annotated[str | None, Field(description="La fecha concreta, AAAA-MM-DD. Vacía solo si el "
                                                       "movimiento no tiene fecha.")] = None,
        monto: Annotated[float | None, Field(description="Monto real de esa fecha (por ejemplo, la luz "
                                                         "de este mes).")] = None,
        omitir: Annotated[bool | None, Field(description="true omite solo esa fecha; false la activa "
                                                         "otra vez.")] = None,
        desmarcar: Annotated[bool, Field(description="true regresa a pendiente una fecha marcada como hecha "
                                                     "sin registro.")] = False,
    ) -> dict:
        """Cambia una sola fecha de un movimiento planeado: anota su monto, la omite, la activa otra vez
        o la regresa a pendiente."""
        return tools.ajustar_fecha(item_id, fecha, monto, omitir, desmarcar)

    @server.tool(annotations=_WRITE)
    def marcar_hecho(
        item_id: Annotated[int, Field(description="item_id que devuelve ver_mes.")],
        fecha: Annotated[str | None, Field(description="Fecha planeada que se marca, AAAA-MM-DD. Obligatoria "
                                                       "si el movimiento se repite.")] = None,
        fecha_pago: Annotated[str | None, Field(description="Día en que ocurrió de verdad, AAAA-MM-DD. "
                                                            "Por defecto hoy.")] = None,
        monto: Annotated[float | None, Field(description="Monto real. Por defecto el planeado.")] = None,
        registrar: Annotated[bool, Field(description="true crea el movimiento real en el bot; false solo lo "
                                                     "marca como hecho (ya se registró por otro lado).")] = True,
        cuenta: Annotated[str | None, Field(description="Cuenta de donde sale o a donde entra. En un abono, "
                                                        "la cuenta con la que se paga la tarjeta.")] = None,
        categoria: Annotated[str | None, Field(description="Categoría del movimiento. Por defecto la "
                                                           "sugerida.")] = None,
        metodo_pago: PayMethod | None = None,
        tarjeta: TarjetaParam = None,
        moneda_cargo: Annotated[Currency | None, Field(description="Moneda del cargo a tarjeta, si no es "
                                                                   "la planeada.")] = None,
        dolares_abonados: Annotated[float | None, Field(description="Solo abonos a la porción en dólares "
                                                                    "de la tarjeta.")] = None,
        nota: str | None = None,
    ) -> dict:
        """Marca como hecho un movimiento planeado y, salvo registrar=false, crea el movimiento real en el bot
        (afecta saldos). Úsalo solo cuando el usuario confirme que ya ocurrió."""
        return tools.marcar_hecho(item_id, fecha, fecha_pago, monto, registrar, cuenta, categoria,
                                  metodo_pago, tarjeta, moneda_cargo, dolares_abonados, nota)

    @server.tool(annotations=_DELETE)
    def quitar_programado(
        item_id: Annotated[int, Field(description="item_id que devuelve ver_mes.")],
    ) -> dict:
        """Quita un movimiento planeado del calendario (todas sus fechas). Lo ya registrado no se toca."""
        return tools.quitar_programado(item_id)


    @server.tool(annotations=_WRITE)
    def registrar_movimiento(
        tipo: Annotated[MovKind, Field(description="ingreso, egreso o transferencia (entre cuentas, a ahorro, "
                                                   "inversión o préstamos).")],
        monto: Annotated[float, Field(description="Monto en la moneda indicada.", gt=0)],
        fecha: Annotated[str | None, Field(description="AAAA-MM-DD. Por defecto hoy.")] = None,
        categoria: Annotated[str | None, Field(description="Obligatoria en ingresos y egresos.")] = None,
        cuenta: Annotated[str | None, Field(description="Cuenta de efectivo o banco del ingreso o egreso. Sin "
                                                        "cuenta ni método, va a Efectivo.")] = None,
        metodo_pago: Annotated[PayMethod | None, Field(description="cash, transfer o credit_card.")] = None,
        tarjeta: TarjetaParam = None,
        moneda: Annotated[Currency, Field(description="USD solo para cargos en dólares a la tarjeta.")] = "GTQ",
        nota: Annotated[str | None, Field(description="Descripción, como aparece en el historial.")] = None,
        subtipo: Annotated[MovSubtype, Field(description="Solo transferencias: normal, ahorro, inversion o "
                                                         "prestamo.")] = "normal",
        direccion: Annotated[MovDirection | None, Field(
            description="Solo transferencias que no son normales: GUARDAR o RETIRAR (ahorro); INVERTIR, "
                        "RETIRAR_INV o MOVER_INV (inversión); DAR, DAR_TC o COBRAR (préstamo).")] = None,
        desde: Annotated[str | None, Field(description="Cuenta de origen de la transferencia.")] = None,
        hacia: Annotated[str | None, Field(description="Cuenta de destino de la transferencia.")] = None,
        monto_destino: Annotated[float | None, Field(description="Si llega otro monto (por ejemplo, cambio de "
                                                                 "moneda).")] = None,
        persona: Annotated[str | None, Field(description="Persona del préstamo (DAR, DAR_TC, COBRAR).")] = None,
        meta_ahorro_id: Annotated[int | None, Field(description="Meta de ahorro (GUARDAR o RETIRAR).")] = None,
    ) -> dict:
        """Registra un movimiento real en el bot, directo, sin pasar por el calendario (afecta saldos).
        Úsalo cuando el usuario diga que ya gastó, recibió o movió dinero."""
        return tools.registrar_movimiento(tipo, monto, fecha, categoria, cuenta, metodo_pago, tarjeta, moneda,
                                          nota, subtipo, direccion, desde, hacia, monto_destino, persona,
                                          meta_ahorro_id)

    @server.tool(annotations=_WRITE)
    def abonar_tarjeta(
        monto: Annotated[float, Field(description="Quetzales que salen de la cuenta.", gt=0)],
        cuenta: Annotated[str, Field(description="Cuenta de efectivo o banco con la que se paga.")],
        fecha: Annotated[str | None, Field(description="AAAA-MM-DD. Por defecto hoy.")] = None,
        tarjeta: TarjetaParam = None,
        dolares: Annotated[float | None, Field(description="Solo si el abono va a la porción en dólares.")] = None,
        nota: str | None = None,
    ) -> dict:
        """Registra un pago (abono) a la tarjeta de crédito, directo, sin pasar por el calendario."""
        return tools.abonar_tarjeta(monto, cuenta, fecha, tarjeta, dolares, nota)

    @server.tool(annotations=_WRITE)
    def pagar_deuda(
        deuda_id: Annotated[int, Field(description="deuda_id que aparece en ver_mes.")],
        fecha: Annotated[str | None, Field(description="AAAA-MM-DD. Por defecto hoy.")] = None,
        monto: Annotated[float | None, Field(description="Solo deudas de abonos libres; las de cuotas pagan la "
                                                         "cuota.")] = None,
        metodo_pago: PayMethod | None = None,
        cuenta: Annotated[str | None, Field(description="Cuenta con la que se paga (o la tarjeta si el método "
                                                        "es credit_card).")] = None,
        nota: str | None = None,
    ) -> dict:
        """Registra el pago de una cuota o un abono a una deuda del bot."""
        return tools.pagar_deuda(deuda_id, fecha, monto, metodo_pago, cuenta, nota)

    @server.tool(annotations=_WRITE)
    def editar_movimiento(
        id: Annotated[int, Field(description="id del movimiento (registro movimiento en ver_historial).")],
        fecha: Annotated[str | None, Field(description="AAAA-MM-DD.")] = None,
        monto: float | None = None,
        nota: str | None = None,
        categoria: str | None = None,
        metodo_pago: PayMethod | None = None,
        tarjeta: TarjetaParam = None,
    ) -> dict:
        """Corrige un movimiento ya registrado. Solo cambia lo que indiques."""
        return tools.editar_movimiento(id, fecha, monto, nota, categoria, metodo_pago, tarjeta)

    @server.tool(annotations=_DELETE)
    def anular_registro(
        registro: Annotated[RecordKind, Field(description="movimiento, abono_tarjeta, cobro o pago_deuda (el "
                                                          "campo registro de ver_historial).")],
        id: Annotated[int, Field(description="id del registro.")],
        motivo: str | None = None,
    ) -> dict:
        """Anula un registro (deja de contar en los saldos; queda en la base como anulado)."""
        return tools.anular_registro(registro, id, motivo)
