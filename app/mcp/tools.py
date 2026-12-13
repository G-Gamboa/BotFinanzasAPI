"""Herramientas MCP sobre el calendario y los movimientos del bot.

Cada herramienta abre su propia sesión de base, usa los mismos servicios que la
Mini App y, si cambia algo, avisa por Telegram y refresca la Mini App abierta.
"""
import logging
from collections import defaultdict
from datetime import date, timedelta
from typing import Annotated, Any, Callable, Literal

from pydantic import Field, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from app.db.models import ScheduledOccurrence
from app.schemas.calendar import ConfirmScheduled, ScheduledItemCreate, ScheduledItemUpdate
from app.schemas.transactions import CreditCardPaymentRequest, MovementCreateRequest
from app.services import calendar_service as svc
from app.services.calendar_reminders import KIND_LABEL, _q, _short
from app.services.finance_context import FinanceContext
from app.services.finance_db_service import build_cc_balances, build_saldos_map, today_gt
from app.services.history_service import build_history
from app.services.loan_collection_service import list_collections
from app.services.transaction_service import create_movement, create_tc_payment

logger = logging.getLogger(__name__)

LIQUID_TYPES = {"cash", "bank"}
CARD_KINDS = {"cargo_tc", "abono"}

Kind = Literal["ingreso", "pago", "abono", "cargo_tc", "recordatorio"]
Recurrence = Literal["none", "weekly", "biweekly", "monthly"]
Currency = Literal["GTQ", "USD"]
PayMethod = Literal["cash", "transfer", "credit_card"]
MovKind = Literal["ingreso", "gasto", "transferencia", "abono_tc"]

MOV_LABEL = {"ingreso": "Ingreso", "gasto": "Gasto", "transferencia": "Transferencia",
             "abono_tc": "Abono a tarjeta"}
FREQ_LABEL = {"weekly": "semanal", "biweekly": "quincenal", "monthly": "mensual"}

Notifier = Callable[[int, str], None]

INSTRUCTIONS = """\
Calendario financiero y movimientos del bot de finanzas en Telegram (montos en quetzales, Guatemala).
- Usa ver_mes para ver lo planeado del mes, el efectivo proyectado y los item_id antes de editar.
- ver_historial muestra lo que ya está registrado; úsalo para revisar antes de marcar algo como hecho
  o de registrar algo nuevo, para no duplicarlo.
- Tipos del calendario: ingreso (entra dinero), pago (sale en efectivo o transferencia), cargo_tc (consumo
  con tarjeta), abono (pago a la tarjeta) y recordatorio (solo aviso, no mueve dinero).
- Las filas con "origen" (cuotas de deudas, cortes y pagos de tarjeta, visacuotas, cobros) las calcula el bot:
  no tienen item_id y no se editan con estas herramientas.
- Fechas siempre en formato AAAA-MM-DD.
- marcar_hecho registra el movimiento real de algo que está en el calendario (salvo registrar=false).
- registrar_movimiento registra directo en el bot algo que no está en el calendario (un gasto del día,
  un ingreso suelto, una transferencia o un abono a tarjeta), sin crear nada en el calendario. Si el
  movimiento sí está planeado en ver_mes, usa marcar_hecho en su lugar para no registrarlo dos veces.
- Registra o marca como hecho solo cuando el usuario confirme que el movimiento ya ocurrió.
- ver_prestamos muestra lo que otras personas te deben. Los préstamos con "tarjeta" son consumos de
  otras personas con tus tarjetas: forman parte del saldo de esa tarjeta pero los paga esa persona.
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


def _history_row(item: dict) -> dict:
    out: dict[str, Any] = {"fecha": item["movement_date"]}
    for key, label in _HISTORY_FIELDS:
        if item.get(key) not in (None, ""):
            out[label] = item[key]
    return out


def _movement_date(fecha: str | None) -> date:
    """Fecha de un movimiento real: por defecto hoy, hasta 7 días adelante como en la Mini App."""
    if not fecha:
        return today_gt()
    try:
        when = date.fromisoformat(fecha)
    except ValueError:
        raise ValueError("La fecha debe usar formato AAAA-MM-DD.")
    if when > today_gt() + timedelta(days=7):
        raise ValueError("La fecha no puede ser más de 7 días en el futuro.")
    return when


def _card(ctx: FinanceContext, tarjeta: str | None):
    card_id = _card_id(ctx, tarjeta, True)
    if card_id is None:
        names = ", ".join(c.name for c in _active_cards(ctx)) or "ninguna"
        raise ValueError(f"Indica la tarjeta. Tarjetas activas: {names}.")
    return ctx.account_by_id[card_id]


def _money(amount: float, currency: str) -> str:
    return f"${amount:,.2f}" if currency == "USD" else _q(amount)


def _collection_row(item: dict) -> dict:
    out: dict[str, Any] = {"persona": item["person"], "concepto": item["concept"], "saldo_q": item["balance"]}
    if item["upcoming"] > 0:
        out["visacuotas_por_cargar_q"] = item["upcoming"]
    if item["is_tc"]:
        out["tarjeta"] = item["card_name"]
    if item["is_visacuota"]:
        out["cuota_mensual_q"] = item["default_amount"]
    plan = item.get("plan")
    if plan:
        out["plan_de_cobro"] = {
            "cuota_q": plan["installment_amount"],
            "frecuencia": FREQ_LABEL.get(plan["frequency"], plan["frequency"]),
            "proximo_cobro": plan["next_due_date"],
        }
    return out


def _loans_by_card(items: list[dict]) -> dict[str, dict]:
    """Por tarjeta: cuánto de su saldo es de otras personas y cuánto falta por cargar en visacuotas."""
    cards: dict[str, dict] = defaultdict(lambda: {"saldo_q": 0.0, "visacuotas_por_cargar_q": 0.0, "personas": []})
    for item in items:
        if not item["is_tc"] or not item["card_name"]:
            continue
        card = cards[item["card_name"]]
        card["saldo_q"] += item["balance"]
        card["visacuotas_por_cargar_q"] += item["upcoming"]
        if item["person"] not in card["personas"]:
            card["personas"].append(item["person"])
    for card in cards.values():
        card["saldo_q"] = round(card["saldo_q"], 2)
        card["visacuotas_por_cargar_q"] = round(card["visacuotas_por_cargar_q"], 2)
    return dict(cards)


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

    def _changed(self, line: str, header: str = "Claude actualizó tu calendario:") -> str:
        self._notify(self.uid, f"{header}\n- {line}")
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
            lent = _loans_by_card(list_collections(db, self.uid, ctx)["items"])
            tarjetas = []
            for c in build_cc_balances(db, self.uid, ctx):
                limit = c.get("credit_limit")
                row = {
                    "id": c["id"], "nombre": c["name"], "saldo_q": c["balance_gtq"], "limite_q": limit,
                    "disponible_q": round(limit - c["balance_gtq"], 2) if limit is not None else None,
                    "contado_pendiente_q": c.get("pending_to_pay_gtq"),
                    "ultimo_corte": c.get("last_close_date"), "dia_de_pago": c.get("payment_due_day"),
                }
                if c["name"] in lent:
                    row["de_prestamos_q"] = lent[c["name"]]["saldo_q"]
                tarjetas.append(row)
            return {"efectivo_total_q": round(sum(cuentas.values()), 2), "cuentas": cuentas, "tarjetas": tarjetas}
        return self._run(fn)

    def ver_prestamos(self) -> dict:
        def fn(db: Session):
            items = list_collections(db, self.uid)["items"]
            return {
                "total_por_cobrar_q": round(sum(i["balance"] for i in items), 2),
                "visacuotas_por_cargar_q": round(sum(i["upcoming"] for i in items), 2),
                "prestamos": [_collection_row(i) for i in items],
                "por_tarjeta": [{"tarjeta": name, **data} for name, data in _loans_by_card(items).items()],
            }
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

    def registrar_movimiento(self, tipo: MovKind, monto: float, fecha: str | None = None,
                             categoria: str | None = None, cuenta: str | None = None,
                             cuenta_destino: str | None = None, metodo_pago: PayMethod | None = None,
                             tarjeta: str | None = None, moneda: Currency = "GTQ",
                             monto_destino: float | None = None, dolares_abonados: float | None = None,
                             nota: str | None = None) -> dict:
        def fn(db: Session):
            ctx = FinanceContext(db, self.uid)
            when = _movement_date(fecha)
            day = when.isoformat()
            note = (nota or "").strip() or None
            with_card = tipo == "gasto" and (metodo_pago == "credit_card" or (metodo_pago is None and bool(tarjeta)))
            if moneda != "GTQ" and not with_card:
                raise ValueError("moneda solo aplica a gastos con tarjeta; lo demás va en quetzales.")
            if monto_destino is not None and tipo != "transferencia":
                raise ValueError("monto_destino solo aplica a transferencias.")
            if dolares_abonados is not None and tipo != "abono_tc":
                raise ValueError("dolares_abonados solo aplica a abonos a tarjeta.")
            shown = _q(monto)

            if tipo in ("ingreso", "gasto"):
                if not categoria:
                    raise ValueError("Indica la categoría (ver_cuentas_y_categorias da los nombres).")
                if tipo == "ingreso" and (metodo_pago == "credit_card" or tarjeta):
                    raise ValueError("Un ingreso entra a una cuenta, no a una tarjeta.")
                if not (cuenta or metodo_pago or tarjeta):
                    raise ValueError("Indica la cuenta, o la tarjeta si fue con tarjeta.")
                if with_card:
                    card = _card(ctx, tarjeta)
                    amount, amount_foreign = svc.card_charge(card, monto, moneda, svc._Lookups(ctx).rate_default)
                    req = MovementCreateRequest(
                        telegram_user_id=self.uid, movement_type="EGR", movement_date=day, amount=amount,
                        amount_foreign=amount_foreign, note=note, category_name=categoria,
                        payment_method="credit_card", credit_card_account_id=card.id,
                    )
                    where, shown = card.name, _money(monto, moneda)
                else:
                    method, account_name = svc._liquid_payment(metodo_pago, cuenta)
                    req = MovementCreateRequest(
                        telegram_user_id=self.uid, movement_type="ING" if tipo == "ingreso" else "EGR",
                        movement_date=day, amount=monto, note=note, category_name=categoria,
                        payment_method=method, account_name=account_name,
                    )
                    where = account_name
                record, record_type, concept = create_movement(db, req), "movimiento", note or categoria

            elif tipo == "transferencia":
                if not cuenta or not cuenta_destino:
                    raise ValueError("Indica la cuenta de origen (cuenta) y la de destino (cuenta_destino).")
                record = create_movement(db, MovementCreateRequest(
                    telegram_user_id=self.uid, movement_type="MOV", movement_date=day, amount=monto, note=note,
                    mov_subtype="NORMAL", mov_direction="NORMAL", source_account_name=cuenta,
                    target_account_name=cuenta_destino, destination_amount=monto_destino,
                ))
                record_type, concept, where = "movimiento", note or "Entre cuentas", f"{cuenta} a {cuenta_destino}"

            else:  # abono_tc
                card = _card(ctx, tarjeta)
                if not cuenta:
                    raise ValueError("Indica la cuenta de donde sale el abono.")
                svc.check_card_payment(card, dolares_abonados)
                record = create_tc_payment(db, CreditCardPaymentRequest(
                    telegram_user_id=self.uid, credit_card_account_id=card.id, amount=monto,
                    amount_usd=dolares_abonados, payment_date=day, account_name=cuenta, note=note,
                ))
                record_type, concept, where = "abono_tc", card.name, f"desde {cuenta}"
                if dolares_abonados:
                    shown += f" ({_money(dolares_abonados, 'USD')})"

            line = " · ".join([f"{MOV_LABEL[tipo]}: {concept}", shown, where, _short(when)])
            return record_type, int(record.id), line
        record_type, record_id, line = self._run(fn)
        return {"ok": True, "registro": record_type, "id": record_id,
                "mensaje": self._changed(line, "Claude registró un movimiento:")}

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

    @server.tool(annotations=_READ)
    def ver_prestamos() -> dict:
        """Préstamos dados que siguen pendientes, por persona y concepto: saldo por cobrar, tarjeta con la que
        se dio (préstamos en TC), visacuotas que aún no se cargan, cuota mensual y plan de cobro. Incluye un
        resumen por tarjeta de cuánto de su saldo es de otras personas."""
        return tools.ver_prestamos()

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

    @server.tool(annotations=_WRITE)
    def registrar_movimiento(
        tipo: Annotated[MovKind, Field(description="ingreso, gasto, transferencia (entre cuentas propias) "
                                                   "o abono_tc (pago a una tarjeta).")],
        monto: Annotated[float, Field(gt=0, description="Monto en quetzales. En un gasto con tarjeta, en la "
                                                        "moneda indicada. En un abono_tc, los quetzales que "
                                                        "salen de la cuenta.")],
        fecha: Annotated[str | None, Field(description="Día en que ocurrió, AAAA-MM-DD. Por defecto hoy.")] = None,
        categoria: Annotated[str | None, Field(description="Obligatoria en ingreso y gasto.")] = None,
        cuenta: Annotated[str | None, Field(description="Ingreso: a dónde entra. Gasto: de dónde sale (si no "
                                                        "fue con tarjeta). Transferencia: cuenta de origen. "
                                                        "Abono_tc: cuenta con la que se paga.")] = None,
        cuenta_destino: Annotated[str | None, Field(description="Solo transferencia: cuenta que recibe.")] = None,
        metodo_pago: Annotated[PayMethod | None, Field(description="cash, transfer o credit_card. Si se omite, "
                                                                   "sale de la cuenta o la tarjeta.")] = None,
        tarjeta: Annotated[str | None, Field(description="Gasto con tarjeta o abono_tc: nombre o id. Si hay una "
                                                         "sola tarjeta activa no hace falta.")] = None,
        moneda: Annotated[Currency, Field(description="Solo gasto con tarjeta: moneda del cargo.")] = "GTQ",
        monto_destino: Annotated[float | None, Field(description="Solo transferencia: lo que llega, si es "
                                                                 "distinto (cambio de moneda).")] = None,
        dolares_abonados: Annotated[float | None, Field(description="Solo abono_tc a la porción en dólares "
                                                                    "de la tarjeta.")] = None,
        nota: Annotated[str | None, Field(description="Descripción, como se verá en el historial.")] = None,
    ) -> dict:
        """Registra un movimiento real directo en el bot (afecta saldos) sin agregar nada al calendario.
        Para algo que ya está planeado en ver_mes usa marcar_hecho, para no registrarlo dos veces. Úsalo solo
        cuando el usuario confirme que el movimiento ya ocurrió. El usuario recibe un aviso por Telegram."""
        return tools.registrar_movimiento(tipo, monto, fecha, categoria, cuenta, cuenta_destino, metodo_pago,
                                          tarjeta, moneda, monto_destino, dolares_abonados, nota)

    @server.tool(annotations=_DELETE)
    def quitar_programado(
        item_id: Annotated[int, Field(description="item_id que devuelve ver_mes.")],
    ) -> dict:
        """Quita un movimiento planeado del calendario (todas sus fechas). Lo ya registrado no se toca."""
        return tools.quitar_programado(item_id)
