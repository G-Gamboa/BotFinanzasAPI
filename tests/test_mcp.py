"""Servidor MCP: herramientas del calendario y conexión OAuth de Claude."""
import base64
import hashlib
import json
import secrets
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient
from sqlalchemy import select
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from sqlalchemy.orm import sessionmaker

from mcp.server.mcpserver.exceptions import ToolError

from app.config import Settings
from app.db.models import Account, Debt, McpOAuthGrant, Movement, ScheduledItem
from app.limiter import limiter
from app.mcp.server import attach_mcp
from app.mcp.tools import CalendarTools
from app.services.finance_db_service import today_gt

USER_ID = 999_999_999
REDIRECT = "https://claude.ai/api/mcp/auth_callback"


@pytest.fixture
def factory(db_engine):
    return sessionmaker(bind=db_engine, autoflush=False, autocommit=False)


@pytest.fixture
def sent():
    return []


@pytest.fixture
def tools(factory, test_user, user_accounts, user_categories, sent):
    return CalendarTools(factory, USER_ID, notifier=lambda uid, text: sent.append((uid, text)))


@pytest.fixture
def card(db, test_user):
    acc = Account(user_id=test_user.id, name="Visa BI", account_type="credit_card", currency="GTQ",
                  is_active=True, is_system=False, sort_order=3, credit_limit=5000,
                  billing_close_day=13, payment_due_day=7, tc_type="GTQ")
    db.add(acc)
    db.commit()
    return acc


def _day(offset: int) -> str:
    return (today_gt() + timedelta(days=offset)).isoformat()


# ── Herramientas ───────────────────────────────────────────────────────────────

def test_agregar_aparece_en_el_mes_y_avisa(tools, sent):
    res = tools.agregar_programado("pago", "Luisa", fecha=_day(2), monto=150, categoria="Alimentación")
    assert res["ok"] and res["item_id"]
    assert sent and sent[0][0] == USER_ID
    assert "Agregado: Pago: Luisa · Q150.00" in sent[0][1]

    target = today_gt() + timedelta(days=2)
    mes = tools.ver_mes(target.year, target.month)
    row = next(r for r in mes["movimientos"] if r.get("item_id") == res["item_id"])
    assert row["concepto"] == "Luisa" and row["monto_q"] == 150 and row["hecho"] is False
    assert row["categoria"] == "Alimentación"


def test_cargo_tc_usa_la_unica_tarjeta(tools, card, factory):
    res = tools.agregar_programado("cargo_tc", "Servicio moto", fecha=_day(1), monto=500)
    with factory() as db:
        item = db.get(ScheduledItem, res["item_id"])
        assert item.credit_card_account_id == card.id


def test_tarjeta_desconocida_da_error_claro(tools, card):
    with pytest.raises(ToolError, match="No encontré la tarjeta 'Master'"):
        tools.agregar_programado("cargo_tc", "X", fecha=_day(1), monto=10, tarjeta="Master")


def test_fecha_mal_escrita_da_error_claro(tools):
    with pytest.raises(ToolError, match="YYYY-MM-DD"):
        tools.agregar_programado("pago", "X", fecha="07/12/2026", monto=10)


def test_editar_cambia_solo_lo_indicado_y_borra_con_vacio(tools, factory):
    res = tools.agregar_programado("pago", "Internet", fecha=_day(3), monto=160, nota="Se paga desde Bi")
    tools.editar_programado(res["item_id"], monto=175, nota="")
    with factory() as db:
        item = db.get(ScheduledItem, res["item_id"])
        assert float(item.amount) == 175
        assert item.note is None
        assert item.concept == "Internet"


def test_editar_sin_cambios_da_error(tools):
    res = tools.agregar_programado("pago", "X", fecha=_day(3), monto=10)
    with pytest.raises(ToolError, match="nada que cambiar"):
        tools.editar_programado(res["item_id"])


def test_ajustar_fecha_anota_monto_de_una_sola_fecha(tools):
    start = today_gt() + timedelta(days=1)
    res = tools.agregar_programado("pago", "Luz", fecha=start.isoformat(), repeticion="monthly")
    tools.ajustar_fecha(res["item_id"], fecha=start.isoformat(), monto=208.86)
    mes = tools.ver_mes(start.year, start.month)
    row = next(r for r in mes["movimientos"] if r.get("item_id") == res["item_id"])
    assert row["monto_q"] == 208.86


def test_marcar_hecho_registra_con_lo_sugerido(tools, factory, sent):
    sueldo = tools.agregar_programado("ingreso", "Sueldo", fecha=today_gt().isoformat(), monto=1000,
                                      categoria="Salario", metodo_pago="cash")
    tools.marcar_hecho(sueldo["item_id"])
    res = tools.agregar_programado("pago", "Luisa", fecha=today_gt().isoformat(), monto=150,
                                   categoria="Alimentación", metodo_pago="cash")
    out = tools.marcar_hecho(res["item_id"])
    assert out["mensaje"].startswith("Hecho: Pago: Luisa · Q150.00")
    with factory() as db:
        mov = db.scalar(select(Movement).where(Movement.note == "Luisa"))
        assert mov is not None and float(mov.amount) == 150 and mov.movement_type == "EGR"
    mes = tools.ver_mes()
    row = next(r for r in mes["movimientos"] if r.get("item_id") == res["item_id"])
    assert row["hecho"] is True
    assert tools.ver_saldos()["cuentas"]["Efectivo"] == 850
    assert len(sent) == 4


def test_historial_muestra_lo_registrado(tools):
    sueldo = tools.agregar_programado("ingreso", "Sueldo", fecha=today_gt().isoformat(), monto=1000,
                                      categoria="Salario", metodo_pago="cash")
    tools.marcar_hecho(sueldo["item_id"])
    pago = tools.agregar_programado("pago", "Luisa", fecha=today_gt().isoformat(), monto=150,
                                    categoria="Alimentación", metodo_pago="cash")
    tools.marcar_hecho(pago["item_id"])

    todo = tools.ver_historial()
    assert todo["total"] == 2 and todo["hay_mas"] is False
    assert todo["movimientos"][0]["fecha"] == today_gt().isoformat()
    egresos = tools.ver_historial(tipo="EGR")
    assert [m["nota"] for m in egresos["movimientos"]] == ["Luisa"]
    assert egresos["movimientos"][0]["monto_q"] == 150
    assert egresos["movimientos"][0]["desde"] == "Efectivo"
    assert tools.ver_historial(texto="sueldo")["movimientos"][0]["tipo"] == "ING"
    pagina = tools.ver_historial(limite=1)
    assert pagina["en_esta_pagina"] == 1 and pagina["hay_mas"] is True


def test_historial_fechas_al_reves_da_error(tools):
    with pytest.raises(ToolError, match="date_from no puede ser mayor"):
        tools.ver_historial(desde="2026-12-31", hasta="2026-12-01")


def test_pago_sin_saldo_devuelve_el_error_del_bot(tools):
    res = tools.agregar_programado("pago", "Kristy", fecha=today_gt().isoformat(), monto=329,
                                   categoria="Alimentación", metodo_pago="cash")
    with pytest.raises(ToolError, match="Saldo insuficiente en Efectivo"):
        tools.marcar_hecho(res["item_id"])


def test_limite_de_intentos_de_clave(mcp_client):
    reg = mcp_client.post("/register", json={
        "redirect_uris": [REDIRECT], "token_endpoint_auth_method": "none", "client_name": "Claude",
    }).json()
    auth = mcp_client.get("/authorize", params={
        "response_type": "code", "client_id": reg["client_id"], "redirect_uri": REDIRECT,
        "code_challenge": "x" * 43, "code_challenge_method": "S256", "state": "s",
    })
    req = parse_qs(urlparse(auth.headers["location"]).query)["req"][0]
    codes = [mcp_client.post("/mcp/login", data={"req": req, "password": "mal"}).status_code for _ in range(6)]
    assert codes == [401] * 5 + [429]


def test_marcar_hecho_de_algo_que_se_repite_pide_fecha(tools):
    res = tools.agregar_programado("pago", "Cabello", fecha=_day(1), monto=100, repeticion="monthly")
    with pytest.raises(ToolError, match="indica la fecha"):
        tools.marcar_hecho(res["item_id"])


def test_marcar_hecho_sin_registro(tools, factory):
    res = tools.agregar_programado("pago", "Ya registrado", fecha=today_gt().isoformat(), monto=50)
    tools.marcar_hecho(res["item_id"], registrar=False)
    with factory() as db:
        assert db.scalar(select(Movement).where(Movement.note == "Ya registrado")) is None


def test_quitar(tools, factory):
    res = tools.agregar_programado("recordatorio", "Revisar corte", fecha=_day(5))
    out = tools.quitar_programado(res["item_id"])
    assert out["mensaje"].startswith("Quitado: Recordatorio: Revisar corte")
    with factory() as db:
        assert db.get(ScheduledItem, res["item_id"]).is_active is False


def test_saldos_y_catalogos(tools, card):
    saldos = tools.ver_saldos()
    assert "Efectivo" in saldos["cuentas"]
    assert saldos["tarjetas"][0]["nombre"] == "Visa BI"
    assert saldos["tarjetas"][0]["disponible_q"] == 5000
    cat = tools.ver_cuentas_y_categorias()
    assert cat["cuentas"] == ["Efectivo"]
    assert cat["categorias_egreso"] == ["Alimentación"]
    assert cat["tarjetas"][0]["nombre"] == "Visa BI"


# ── Registro directo ───────────────────────────────────────────────────────────

@pytest.fixture
def banco(db, test_user):
    acc = Account(user_id=test_user.id, name="Zigi", account_type="bank", currency="GTQ",
                  is_active=True, is_system=False, sort_order=2)
    db.add(acc)
    db.commit()
    return acc


def test_registrar_ingreso_y_egreso_en_efectivo(tools, factory, sent):
    ing = tools.registrar_movimiento("ingreso", 1000, categoria="Salario", nota="Sueldo")
    assert ing["registro"] == "movimiento" and ing["id"]
    egr = tools.registrar_movimiento("egreso", 150, categoria="Alimentación", nota="Luisa")
    assert egr["mensaje"].startswith("Registrado: Egreso · Luisa · Q150.00 · Alimentación · Efectivo")
    assert tools.ver_saldos()["cuentas"]["Efectivo"] == 850
    # No crea nada en el calendario y avisa una sola vez por registro
    with factory() as db:
        assert db.scalar(select(ScheduledItem)) is None
    assert len(sent) == 2


def test_registrar_gasto_con_tarjeta(tools, card, factory):
    res = tools.registrar_movimiento("egreso", 50, categoria="Alimentación", tarjeta="Visa", nota="Gasolina")
    with factory() as db:
        mov = db.get(Movement, res["id"])
        assert mov.payment_method == "credit_card" and mov.credit_card_account_id == card.id
    assert tools.ver_saldos()["tarjetas"][0]["disponible_q"] == 4950


def test_tarjeta_en_quetzales_rechaza_dolares(tools, card):
    with pytest.raises(ToolError, match="quetzales"):
        tools.registrar_movimiento("egreso", 5, categoria="Alimentación", tarjeta="Visa BI", moneda="USD")


def test_egreso_sin_categoria_pide_categoria(tools):
    with pytest.raises(ToolError, match="categoría"):
        tools.registrar_movimiento("egreso", 10)


def test_transferencia_entre_cuentas(tools, banco):
    tools.registrar_movimiento("ingreso", 500, categoria="Salario", metodo_pago="transfer", cuenta="Zigi")
    res = tools.registrar_movimiento("transferencia", 200, desde="Zigi", hacia="Efectivo", nota="Retiro")
    assert "Transferencia" in res["mensaje"] and "Zigi -> Efectivo" in res["mensaje"]
    cuentas = tools.ver_saldos()["cuentas"]
    assert cuentas["Zigi"] == 300 and cuentas["Efectivo"] == 200


def test_transferencia_especial_pide_direccion(tools):
    with pytest.raises(ToolError, match="Indica la dirección"):
        tools.registrar_movimiento("transferencia", 100, subtipo="ahorro", desde="Efectivo")


def test_abonar_tarjeta_y_anular(tools, card):
    tools.registrar_movimiento("ingreso", 1000, categoria="Salario")
    tools.registrar_movimiento("egreso", 300, categoria="Alimentación", tarjeta="Visa BI")
    abono = tools.abonar_tarjeta(200, cuenta="Efectivo")
    assert abono["registro"] == "abono_tarjeta"
    saldos = tools.ver_saldos()
    assert saldos["tarjetas"][0]["disponible_q"] == 4900 and saldos["cuentas"]["Efectivo"] == 800
    tools.anular_registro("abono_tarjeta", abono["id"], motivo="prueba")
    saldos = tools.ver_saldos()
    assert saldos["tarjetas"][0]["disponible_q"] == 4700 and saldos["cuentas"]["Efectivo"] == 1000


def test_editar_y_anular_movimiento(tools):
    tools.registrar_movimiento("ingreso", 1000, categoria="Salario")
    egr = tools.registrar_movimiento("egreso", 150, categoria="Alimentación", nota="Cena")
    tools.editar_movimiento(egr["id"], monto=120)
    assert tools.ver_saldos()["cuentas"]["Efectivo"] == 880
    hist = tools.ver_historial(tipo="EGR")["movimientos"][0]
    assert hist["id"] == egr["id"] and hist["registro"] == "movimiento" and hist["monto_q"] == 120
    tools.anular_registro("movimiento", egr["id"])
    assert tools.ver_saldos()["cuentas"]["Efectivo"] == 1000
    assert tools.ver_historial(tipo="EGR")["total"] == 0


def test_pagar_deuda_aparece_con_su_id(tools, db, test_user):
    tools.registrar_movimiento("ingreso", 1000, categoria="Salario")
    debt = Debt(user_id=test_user.id, name="Moto", creditor="Banco", due_date=today_gt() + timedelta(days=3),
                installment_amount=312.5, total_installments=6, paid_installments=2,
                status="active", payment_frequency="monthly")
    db.add(debt)
    db.commit()
    due = today_gt() + timedelta(days=3)
    mes = tools.ver_mes(due.year, due.month)
    row = next(r for r in mes["movimientos"] if r.get("deuda_id") == debt.id)
    assert row["origen"] == "debt"
    res = tools.pagar_deuda(debt.id, metodo_pago="cash")
    assert "Pago de deuda: Moto" in res["mensaje"]
    assert tools.ver_saldos()["cuentas"]["Efectivo"] == 687.5
    pago = tools.ver_historial(tipo="EGR")["movimientos"][0]
    assert pago["registro"] == "pago_deuda" and pago["deuda"] == "Moto"


# ── Conexión de Claude: OAuth completo y llamadas MCP ─────────────────────────

@pytest.fixture
def mcp_client(factory, test_user, user_accounts, user_categories, sent):
    settings = Settings(
        DATABASE_URL="sqlite://", TELEGRAM_BOT_TOKEN="x", MCP_PUBLIC_URL="https://testserver",
        MCP_PASSWORD="clave-secreta", MCP_TELEGRAM_USER_ID=str(USER_ID),
    )
    # Cada test arma su propia app: se limpia el límite de intentos de la página de clave
    # para que no se acumule de un test a otro (en producción la ruta se registra una vez).
    for key in [k for k in limiter._route_limits if k.endswith("login_submit")]:
        del limiter._route_limits[key]
    limiter.reset()
    # Mismos middlewares que app.main, para probar las rutas como corren en producción
    app = FastAPI()
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
    app.add_middleware(SlowAPIMiddleware)
    app.add_middleware(CORSMiddleware, allow_origins=["https://g-gamboa.github.io"], allow_credentials=False,
                       allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
                       allow_headers=["Authorization", "Content-Type"])
    server = attach_mcp(app, settings, factory, notifier=lambda uid, text: sent.append((uid, text)))
    holder = {}

    async def start():
        holder["cm"] = server.session_manager.run()
        await holder["cm"].__aenter__()

    async def stop():
        await holder["cm"].__aexit__(None, None, None)

    app.router.on_startup.append(start)
    app.router.on_shutdown.append(stop)
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as client:
        yield client


def _connect(client) -> dict:
    """Hace lo mismo que Claude al agregar el conector: registro, autorización y token."""
    reg = client.post("/register", json={
        "redirect_uris": [REDIRECT], "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
        "client_name": "Claude",
    })
    assert reg.status_code == 201, reg.text
    client_id = reg.json()["client_id"]

    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    auth = client.get("/authorize", params={
        "response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT,
        "code_challenge": challenge, "code_challenge_method": "S256", "state": "abc",
    })
    assert auth.status_code == 302, auth.text
    login = urlparse(auth.headers["location"])
    assert login.path == "/mcp/login"
    req = parse_qs(login.query)["req"][0]

    page = client.get("/mcp/login", params={"req": req})
    assert page.status_code == 200 and "Clave MCP" in page.text

    wrong = client.post("/mcp/login", data={"req": req, "password": "otra"})
    assert wrong.status_code == 401 and "no es correcta" in wrong.text

    ok = client.post("/mcp/login", data={"req": req, "password": "clave-secreta"})
    assert ok.status_code == 302
    back = urlparse(ok.headers["location"])
    assert f"{back.scheme}://{back.netloc}{back.path}" == REDIRECT
    query = parse_qs(back.query)
    assert query["state"] == ["abc"]

    token = client.post("/token", data={
        "grant_type": "authorization_code", "code": query["code"][0], "redirect_uri": REDIRECT,
        "client_id": client_id, "code_verifier": verifier,
    })
    assert token.status_code == 200, token.text
    return {"client_id": client_id, **token.json()}


def _rpc(client, token: str, method: str, params: dict | None = None, rid: int = 1):
    return client.post("/mcp", headers={
        "Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json", "MCP-Protocol-Version": "2025-11-25",
    }, content=json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}))


def test_sin_token_pide_autorizacion(mcp_client):
    res = mcp_client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert res.status_code == 401
    assert "resource_metadata" in res.headers["www-authenticate"]
    meta = mcp_client.get("/.well-known/oauth-protected-resource/mcp").json()
    assert meta["resource"] == "https://testserver/mcp"
    asm = mcp_client.get("/.well-known/oauth-authorization-server").json()
    assert asm["registration_endpoint"] == "https://testserver/register"


def test_solicitud_de_acceso_alterada_se_rechaza(mcp_client):
    assert mcp_client.get("/mcp/login", params={"req": "abc.def"}).status_code == 400


def test_solo_acepta_el_callback_de_claude(mcp_client):
    res = mcp_client.post("/register", json={
        "redirect_uris": ["https://sitio-raro.example/callback"], "token_endpoint_auth_method": "none",
    })
    assert res.status_code == 400
    assert res.json()["error"] == "invalid_redirect_uri"


def test_monto_negativo_da_error_con_el_campo(tools):
    with pytest.raises(ToolError, match="amount"):
        tools.agregar_programado("pago", "X", fecha=_day(1), monto=-5)


def test_flujo_completo_y_herramientas(mcp_client, factory, sent):
    tokens = _connect(mcp_client)

    init = _rpc(mcp_client, tokens["access_token"], "initialize", {
        "protocolVersion": "2025-11-25", "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"},
    })
    assert init.status_code == 200, init.text

    listed = _rpc(mcp_client, tokens["access_token"], "tools/list", rid=2)
    assert listed.status_code == 200, listed.text
    names = {t["name"] for t in listed.json()["result"]["tools"]}
    assert names == {"ver_mes", "ver_saldos", "ver_cuentas_y_categorias", "ver_historial", "agregar_programado",
                     "editar_programado", "ajustar_fecha", "marcar_hecho", "quitar_programado",
                     "registrar_movimiento", "abonar_tarjeta", "pagar_deuda", "editar_movimiento",
                     "anular_registro"}

    call = _rpc(mcp_client, tokens["access_token"], "tools/call", {
        "name": "agregar_programado",
        "arguments": {"tipo": "pago", "concepto": "Flores", "fecha": _day(4), "monto": 250},
    }, rid=3)
    assert call.status_code == 200, call.text
    result = call.json()["result"]
    assert not result.get("isError"), result
    with factory() as db:
        assert db.scalar(select(ScheduledItem).where(ScheduledItem.concept == "Flores")) is not None
    assert any("Flores" in text for _, text in sent)

    # Los errores del bot llegan como resultado con isError, con el mensaje en español
    bad = _rpc(mcp_client, tokens["access_token"], "tools/call", {
        "name": "quitar_programado", "arguments": {"item_id": 987654},
    }, rid=4)
    assert bad.json()["result"]["isError"] is True
    assert "Programado no encontrado" in json.dumps(bad.json()["result"], ensure_ascii=False)


def test_refresh_rota_y_el_viejo_deja_de_servir(mcp_client, factory):
    tokens = _connect(mcp_client)
    fresh = mcp_client.post("/token", data={
        "grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": tokens["client_id"],
    })
    assert fresh.status_code == 200, fresh.text
    assert fresh.json()["access_token"] != tokens["access_token"]
    again = mcp_client.post("/token", data={
        "grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": tokens["client_id"],
    })
    assert again.status_code == 400
    # En la base solo hay hashes, nunca el token
    with factory() as db:
        hashes = {g.token_hash for g in db.scalars(select(McpOAuthGrant))}
    assert fresh.json()["access_token"] not in hashes
    assert hashlib.sha256(fresh.json()["access_token"].encode()).hexdigest() in hashes


def test_codigo_sirve_una_sola_vez(mcp_client):
    reg = mcp_client.post("/register", json={
        "redirect_uris": [REDIRECT], "token_endpoint_auth_method": "none", "client_name": "Claude",
    }).json()
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    auth = mcp_client.get("/authorize", params={
        "response_type": "code", "client_id": reg["client_id"], "redirect_uri": REDIRECT,
        "code_challenge": challenge, "code_challenge_method": "S256", "state": "s",
    })
    req = parse_qs(urlparse(auth.headers["location"]).query)["req"][0]
    ok = mcp_client.post("/mcp/login", data={"req": req, "password": "clave-secreta"})
    code = parse_qs(urlparse(ok.headers["location"]).query)["code"][0]
    body = {"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
            "client_id": reg["client_id"], "code_verifier": verifier}
    assert mcp_client.post("/token", data=body).status_code == 200
    assert mcp_client.post("/token", data=body).status_code == 400


def test_apagado_si_falta_configuracion(factory):
    settings = Settings(DATABASE_URL="sqlite://", TELEGRAM_BOT_TOKEN="x", MCP_PUBLIC_URL="", MCP_PASSWORD="x")
    app = FastAPI()
    assert attach_mcp(app, settings, factory) is None
    assert not any(getattr(r, "path", "") == "/mcp" for r in app.router.routes)
