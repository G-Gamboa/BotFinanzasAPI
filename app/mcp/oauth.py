"""OAuth de un solo usuario para el conector de Claude.

Claude se registra solo (registro dinámico de clientes) y, al conectarse, abre
la página /mcp/login: ahí se escribe MCP_PASSWORD una sola vez. Después Claude
usa tokens que se renuevan solos.

Clientes, códigos y tokens se guardan en la base, así un reinicio o un deploy no
obliga a volver a conectar. De los códigos y tokens solo se guarda el hash.
"""
import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from datetime import datetime, timezone
from html import escape
from typing import Callable
from urllib.parse import parse_qs, urlparse

import anyio.to_thread
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import AnyUrl
from sqlalchemy import delete
from sqlalchemy.orm import Session

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    RegistrationError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from app.db.models import McpOAuthClient, McpOAuthGrant
from app.limiter import limiter

logger = logging.getLogger(__name__)

ACCESS_TTL = 60 * 60              # 1 hora
REFRESH_TTL = 60 * 60 * 24 * 30   # 30 días; se renueva en cada uso
CODE_TTL = 5 * 60
LOGIN_TTL = 10 * 60

# A dónde puede volver la autorización: el callback de Claude (web, escritorio, móvil)
ALLOWED_REDIRECT_URIS = {
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
}


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class BotOAuthProvider:
    """Implementa OAuthAuthorizationServerProvider del SDK de MCP sobre la base del bot."""

    def __init__(self, session_factory: Callable[[], Session], password: str, login_url: str):
        self._session_factory = session_factory
        self._password = password
        self.login_url = login_url
        self._login_key = hashlib.sha256(b"botfinanzas-mcp-login|" + password.encode()).digest()

    # ── Base de datos ──────────────────────────────────────────────────────────

    def _run(self, fn):
        db = self._session_factory()
        try:
            result = fn(db)
            db.commit()
            return result
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    async def _db(self, fn):
        return await anyio.to_thread.run_sync(self._run, fn)

    def _issue(self, db: Session, kind: str, client_id: str, scopes: list[str], ttl: int,
               data: dict | None = None) -> tuple[str, int]:
        value = secrets.token_urlsafe(32)
        expires_at = int(time.time()) + ttl
        db.add(McpOAuthGrant(
            token_hash=_hash(value), kind=kind, client_id=client_id, scopes=" ".join(scopes),
            expires_at=expires_at, data=json.dumps(data) if data else None,
            created_at=datetime.now(timezone.utc),
        ))
        return value, expires_at

    def _grant(self, db: Session, value: str, kind: str) -> McpOAuthGrant | None:
        grant = db.get(McpOAuthGrant, _hash(value))
        if grant is None or grant.kind != kind:
            return None
        if grant.expires_at < int(time.time()):
            db.delete(grant)
            return None
        return grant

    def _token_pair(self, db: Session, client_id: str, scopes: list[str]) -> OAuthToken:
        # Limpieza de lo vencido de paso, para que la tabla no crezca
        db.execute(delete(McpOAuthGrant).where(McpOAuthGrant.expires_at < int(time.time())))
        access, _ = self._issue(db, "access", client_id, scopes, ACCESS_TTL)
        refresh, _ = self._issue(db, "refresh", client_id, scopes, REFRESH_TTL)
        return OAuthToken(
            access_token=access, token_type="Bearer", expires_in=ACCESS_TTL,
            refresh_token=refresh, scope=" ".join(scopes) or None,
        )

    # ── Clientes ───────────────────────────────────────────────────────────────

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        def fn(db: Session):
            row = db.get(McpOAuthClient, client_id)
            return OAuthClientInformationFull.model_validate_json(row.info) if row else None
        return await self._db(fn)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        # Solo Claude puede conectarse: así nadie arma un enlace de "autorizar" que mande
        # el código a otro sitio.
        uris = [str(u) for u in (client_info.redirect_uris or [])]
        if not uris or any(u not in ALLOWED_REDIRECT_URIS for u in uris):
            raise RegistrationError(
                error="invalid_redirect_uri",
                error_description="Este servidor solo acepta conexiones desde Claude.",
            )

        def fn(db: Session):
            db.merge(McpOAuthClient(
                client_id=client_info.client_id, info=client_info.model_dump_json(exclude_none=True),
                created_at=datetime.now(timezone.utc),
            ))
        await self._db(fn)
        logger.info("MCP: cliente OAuth registrado (%s).", client_info.client_name or client_info.client_id)

    # ── Autorización ───────────────────────────────────────────────────────────

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        """Manda a la página donde se escribe la clave, con la solicitud firmada en la URL."""
        payload = {
            "client_id": client.client_id,
            "client_name": client.client_name,
            "redirect_uri": str(params.redirect_uri),
            "explicit": params.redirect_uri_provided_explicitly,
            "code_challenge": params.code_challenge,
            "state": params.state,
            "scopes": params.scopes or [],
            "resource": params.resource,
            "exp": int(time.time()) + LOGIN_TTL,
        }
        return f"{self.login_url}?req={self.sign(payload)}"

    def sign(self, payload: dict) -> str:
        body = _b64(json.dumps(payload, separators=(",", ":")).encode())
        mac = _b64(hmac.new(self._login_key, body.encode(), hashlib.sha256).digest())
        return f"{body}.{mac}"

    def unsign(self, token: str) -> dict | None:
        body, _, mac = (token or "").partition(".")
        expected = _b64(hmac.new(self._login_key, body.encode(), hashlib.sha256).digest())
        if not body or not hmac.compare_digest(mac, expected):
            return None
        try:
            payload = json.loads(_unb64(body))
        except ValueError:
            return None
        if payload.get("exp", 0) < time.time():
            return None
        return payload

    def check_password(self, password: str) -> bool:
        return hmac.compare_digest(password.encode(), self._password.encode())

    def create_code(self, request: dict) -> str:
        """Emite el código de autorización de una solicitud ya aprobada con la clave."""
        data = {k: request[k] for k in ("redirect_uri", "explicit", "code_challenge", "resource")}

        def fn(db: Session):
            code, _ = self._issue(db, "code", request["client_id"], request["scopes"], CODE_TTL, data)
            return code
        return self._run(fn)

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str,
    ) -> AuthorizationCode | None:
        def fn(db: Session):
            grant = self._grant(db, authorization_code, "code")
            if grant is None or grant.client_id != client.client_id:
                return None
            data = json.loads(grant.data or "{}")
            return AuthorizationCode(
                code=authorization_code, scopes=grant.scopes.split(), expires_at=float(grant.expires_at),
                client_id=grant.client_id, code_challenge=data["code_challenge"],
                redirect_uri=AnyUrl(data["redirect_uri"]),
                redirect_uri_provided_explicitly=bool(data.get("explicit")), resource=data.get("resource"),
            )
        return await self._db(fn)

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode,
    ) -> OAuthToken:
        def fn(db: Session):
            # Un código sirve una sola vez
            db.execute(delete(McpOAuthGrant).where(McpOAuthGrant.token_hash == _hash(authorization_code.code)))
            return self._token_pair(db, client.client_id, authorization_code.scopes)
        token = await self._db(fn)
        logger.info("MCP: Claude quedó conectado (cliente %s).", client.client_id)
        return token

    # ── Tokens ─────────────────────────────────────────────────────────────────

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        def fn(db: Session):
            grant = self._grant(db, refresh_token, "refresh")
            if grant is None or grant.client_id != client.client_id:
                return None
            return RefreshToken(token=refresh_token, client_id=grant.client_id,
                                scopes=grant.scopes.split(), expires_at=grant.expires_at)
        return await self._db(fn)

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str],
    ) -> OAuthToken:
        def fn(db: Session):
            # Rotación: el refresh usado deja de servir
            db.execute(delete(McpOAuthGrant).where(McpOAuthGrant.token_hash == _hash(refresh_token.token)))
            return self._token_pair(db, client.client_id, scopes or refresh_token.scopes)
        return await self._db(fn)

    async def load_access_token(self, token: str) -> AccessToken | None:
        def fn(db: Session):
            grant = self._grant(db, token, "access")
            if grant is None:
                return None
            return AccessToken(token=token, client_id=grant.client_id,
                               scopes=grant.scopes.split(), expires_at=grant.expires_at)
        return await self._db(fn)

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        def fn(db: Session):
            db.execute(delete(McpOAuthGrant).where(McpOAuthGrant.token_hash == _hash(token.token)))
        await self._db(fn)


# ── Página donde se escribe la clave ───────────────────────────────────────────

_PAGE = """<!doctype html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Conectar Claude - Bot Finanzas</title>
<style>
  body {{ font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; background: #f4f4f5;
         color: #18181b; display: flex; min-height: 100vh; align-items: center; justify-content: center; margin: 0; }}
  main {{ background: #fff; border-radius: 12px; padding: 28px; width: min(380px, 92vw);
          box-shadow: 0 1px 3px rgba(0,0,0,.08); }}
  h1 {{ font-size: 1.15rem; margin: 0 0 8px; }}
  p {{ font-size: .9rem; color: #52525b; line-height: 1.45; margin: 0 0 16px; }}
  label {{ font-size: .85rem; font-weight: 600; display: block; margin-bottom: 6px; }}
  input {{ width: 100%; box-sizing: border-box; padding: 10px 12px; font-size: 1rem;
           border: 1px solid #d4d4d8; border-radius: 8px; }}
  button {{ margin-top: 16px; width: 100%; padding: 11px; font-size: 1rem; font-weight: 600;
            border: 0; border-radius: 8px; background: #18181b; color: #fff; cursor: pointer; }}
  .error {{ color: #b91c1c; font-size: .85rem; margin: 10px 0 0; }}
  .muted {{ font-size: .8rem; color: #71717a; margin-top: 14px; }}
</style>
</head>
<body>
<main>
  <h1>Conectar con Bot Finanzas</h1>
  <p>{client} pide acceso para leer y editar tu calendario financiero.</p>
  <form method="post">
    <input type="hidden" name="req" value="{req}">
    <label for="password">Clave MCP</label>
    <input id="password" name="password" type="password" autocomplete="current-password" required autofocus>
    {error}
    <button type="submit">Autorizar</button>
  </form>
  <p class="muted">Al autorizar vuelves a {host}.</p>
</main>
</body>
</html>"""


def _page(request_payload: dict, req: str, error: str | None = None, status: int = 200) -> HTMLResponse:
    client = escape(request_payload.get("client_name") or "Claude")
    host = escape(urlparse(request_payload["redirect_uri"]).netloc or request_payload["redirect_uri"])
    error_html = f'<p class="error">{escape(error)}</p>' if error else ""
    return HTMLResponse(_PAGE.format(client=client, req=escape(req), error=error_html, host=host),
                        status_code=status, headers={"Cache-Control": "no-store"})


def _expired() -> HTMLResponse:
    return HTMLResponse(
        "<!doctype html><meta charset='utf-8'><title>Bot Finanzas</title>"
        "<p style='font-family:system-ui;padding:24px'>Esta solicitud venció o no es válida. "
        "Vuelve a Claude y conecta otra vez.</p>",
        status_code=400,
    )


def build_login_router(provider: BotOAuthProvider) -> APIRouter:
    router = APIRouter(tags=["mcp"])

    @router.get("/mcp/login", include_in_schema=False)
    def login_form(req: str = ""):
        payload = provider.unsign(req)
        if payload is None:
            return _expired()
        return _page(payload, req)

    @router.post("/mcp/login", include_in_schema=False)
    @limiter.limit("5/minute")
    async def login_submit(request: Request):
        form = parse_qs((await request.body()).decode(), keep_blank_values=True)
        req = (form.get("req") or [""])[0]
        password = (form.get("password") or [""])[0]
        payload = provider.unsign(req)
        if payload is None:
            return _expired()
        if not provider.check_password(password):
            logger.warning("MCP: clave incorrecta al conectar Claude.")
            return _page(payload, req, error="La clave no es correcta.", status=401)
        code = await anyio.to_thread.run_sync(provider.create_code, payload)
        target = construct_redirect_uri(payload["redirect_uri"], code=code, state=payload.get("state"))
        return RedirectResponse(target, status_code=302)

    return router
