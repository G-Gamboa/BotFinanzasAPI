"""Arma el servidor MCP y lo cuelga de la app FastAPI.

Rutas que agrega (solo si MCP_PUBLIC_URL, MCP_PASSWORD y MCP_TELEGRAM_USER_ID están puestos):
- /mcp: el servidor MCP (Streamable HTTP), protegido con OAuth
- /mcp/login: página donde se escribe la clave al conectar Claude
- /authorize, /token, /register, /revoke y /.well-known/...: OAuth, del SDK de MCP
"""
import logging
from typing import Callable

from fastapi import FastAPI
from sqlalchemy.orm import Session
from starlette.routing import Route

from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings

from app.config import Settings
from app.mcp.oauth import BotOAuthProvider, build_login_router
from app.mcp.tools import INSTRUCTIONS, CalendarTools, Notifier, register_tools

logger = logging.getLogger(__name__)

MCP_PATH = "/mcp"


class _NamedASGI:
    """App ASGI con nombre.

    SlowAPIMiddleware identifica cada ruta por el __name__ de su endpoint, y las rutas del SDK
    de MCP usan objetos (middlewares) que no lo tienen: sin esto responden 500.
    """

    def __init__(self, app, name: str):
        self.app = app
        self.__name__ = name
        self.__module__ = __name__

    async def __call__(self, scope, receive, send):
        await self.app(scope, receive, send)


def build_mcp_server(settings: Settings, session_factory: Callable[[], Session],
                     notifier: Notifier | None = None) -> tuple[MCPServer, BotOAuthProvider]:
    base = settings.mcp_public_url
    provider = BotOAuthProvider(session_factory, settings.mcp_password, login_url=f"{base}{MCP_PATH}/login")
    server = MCPServer(
        name="bot-finanzas",
        title="Bot Finanzas",
        instructions=INSTRUCTIONS,
        auth_server_provider=provider,
        auth=AuthSettings(
            issuer_url=base,
            resource_server_url=f"{base}{MCP_PATH}",
            client_registration_options=ClientRegistrationOptions(enabled=True),
            revocation_options=RevocationOptions(enabled=True),
            # Los tokens son de este servidor y solo sirven aquí
            validate_token_resource=False,
        ),
    )
    register_tools(server, CalendarTools(session_factory, settings.mcp_telegram_user_id, notifier))
    return server, provider


def attach_mcp(app: FastAPI, settings: Settings, session_factory: Callable[[], Session],
               notifier: Notifier | None = None) -> MCPServer | None:
    """Agrega las rutas MCP a la app. Devuelve el servidor, o None si está apagado."""
    if not settings.mcp_enabled:
        logger.info("MCP apagado: faltan MCP_PUBLIC_URL, MCP_PASSWORD o MCP_TELEGRAM_USER_ID.")
        return None

    server, provider = build_mcp_server(settings, session_factory, notifier)
    sub_app = server.streamable_http_app(
        streamable_http_path=MCP_PATH,
        # Sin sesiones en memoria: un reinicio o deploy no corta la conexión de Claude
        stateless_http=True,
        json_response=True,
        # La protección contra DNS rebinding es para servidores locales; aquí protege OAuth
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    # Las rutas van directo en la app (no como Mount en "/"), para no cambiar las respuestas
    # del resto de la API. El middleware de autenticación del SDK envuelve solo /mcp.
    for route in sub_app.routes:
        if not isinstance(route, Route):  # pragma: no cover - el SDK solo arma Route
            app.router.routes.append(route)
            continue
        endpoint = route.endpoint
        if route.path == MCP_PATH:
            for middleware in reversed(sub_app.user_middleware):
                endpoint = middleware.cls(endpoint, *middleware.args, **middleware.kwargs)
        name = "mcp_" + (route.path.strip("/").replace("/", "_").replace(".", "").replace("-", "_") or "root")
        app.router.routes.append(Route(route.path, endpoint=_NamedASGI(endpoint, name), methods=route.methods))
    app.include_router(build_login_router(provider))
    logger.info("MCP encendido en %s%s", settings.mcp_public_url, MCP_PATH)
    return server
