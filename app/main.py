import logging
import logging.config
from contextlib import AsyncExitStack

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware

from sqlalchemy import text

from app.config import get_settings
from app.db.database import SessionLocal, engine
from app.limiter import limiter
from app.mcp.server import attach_mcp
from app.routers.admin import router as admin_router
from app.routers.health import router as health_router
from app.routers.registration import router as registration_router
from app.routers.dashboard import router as dashboard_router
from app.routers.catalogs import router as catalogs_router
from app.routers.accounts import router as accounts_router
from app.routers.categories import router as categories_router
from app.routers.loan_people import router as loan_people_router
from app.routers.movements import router as movements_router
from app.routers.debts import router as debts_router
from app.routers.history import router as history_router
from app.routers.savings import router as savings_router
from app.routers.preferences import router as preferences_router
from app.routers.tc import router as tc_router
from app.routers.ws import router as ws_router
from app.routers.budget import router as budget_router
from app.routers.vault import router as vault_router
from app.routers.bootstrap import router as bootstrap_router
from app.routers.calendar import router as calendar_router
from app.routers.shared_goals import router as shared_goals_router

logging.config.dictConfig({
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "default": {
            "format": "%(asctime)s %(levelname)s %(name)s %(message)s",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "default",
        },
    },
    "root": {
        "level": "INFO",
        "handlers": ["console"],
    },
})

logger = logging.getLogger(__name__)

settings = get_settings()

# ── Migraciones incrementales al arrancar ────────────────────────────────────
# Cada sentencia usa IF NOT EXISTS / DO NOTHING para ser idempotente.
# Añade aquí cualquier ALTER TABLE futuro; nunca borres los existentes.
_STARTUP_MIGRATIONS = [
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS subscription_expires_at TIMESTAMPTZ",
    "ALTER TABLE user_settings ADD COLUMN IF NOT EXISTS tab_order TEXT",
    # Préstamos desde TC
    "ALTER TABLE movements ADD COLUMN IF NOT EXISTS is_third_party BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE loans ADD COLUMN IF NOT EXISTS source_tc_account_id BIGINT REFERENCES accounts(id)",
    # Presupuesto mensual por categoría
    """
    CREATE TABLE IF NOT EXISTS budgets (
        id          BIGSERIAL PRIMARY KEY,
        user_id     BIGINT NOT NULL REFERENCES users(id),
        category_id BIGINT NOT NULL REFERENCES categories(id),
        monthly_amount NUMERIC(14,2) NOT NULL,
        UNIQUE (user_id, category_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_budgets_user_id ON budgets (user_id)",
    # Vault zero-knowledge
    """
    CREATE TABLE IF NOT EXISTS vault_config (
        id          BIGSERIAL PRIMARY KEY,
        user_id     BIGINT NOT NULL UNIQUE REFERENCES users(id),
        salt        TEXT NOT NULL,
        dek_wrapped TEXT NOT NULL,
        created_at  TIMESTAMPTZ DEFAULT NOW(),
        updated_at  TIMESTAMPTZ DEFAULT NOW()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS vault_items (
        id         BIGSERIAL PRIMARY KEY,
        user_id    BIGINT NOT NULL REFERENCES users(id),
        ciphertext TEXT NOT NULL,
        created_at TIMESTAMPTZ DEFAULT NOW(),
        updated_at TIMESTAMPTZ DEFAULT NOW()
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_vault_items_user_id ON vault_items(user_id)",
    # Visacuotas: plan de préstamo TC + categoría propia
    "ALTER TABLE cc_installment_plans ADD COLUMN IF NOT EXISTS is_loan BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE cc_installment_plans ADD COLUMN IF NOT EXISTS loan_person_id BIGINT REFERENCES loan_people(id)",
    "ALTER TABLE cc_installment_plans ADD COLUMN IF NOT EXISTS category_id BIGINT REFERENCES categories(id)",
    # Calendario: programados, estado por fecha, notas y marca de cargas iniciales
    """
    CREATE TABLE IF NOT EXISTS scheduled_items (
        id          BIGSERIAL PRIMARY KEY,
        user_id     BIGINT NOT NULL REFERENCES users(id),
        kind        TEXT NOT NULL,
        concept     TEXT NOT NULL,
        amount      NUMERIC(14,2),
        currency    TEXT NOT NULL DEFAULT 'GTQ',
        start_date  DATE,
        recurrence  TEXT NOT NULL DEFAULT 'none',
        end_date    DATE,
        note        TEXT,
        account_id  BIGINT REFERENCES accounts(id),
        category_id BIGINT REFERENCES categories(id),
        payment_method TEXT,
        credit_card_account_id BIGINT REFERENCES accounts(id),
        is_active   BOOLEAN NOT NULL DEFAULT TRUE,
        created_at  TIMESTAMPTZ DEFAULT NOW()
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_scheduled_items_user ON scheduled_items (user_id, is_active)",
    """
    CREATE TABLE IF NOT EXISTS scheduled_occurrences (
        id          BIGSERIAL PRIMARY KEY,
        item_id     BIGINT NOT NULL REFERENCES scheduled_items(id),
        user_id     BIGINT NOT NULL REFERENCES users(id),
        due_date    DATE,
        status      TEXT NOT NULL DEFAULT 'pending',
        amount      NUMERIC(14,2),
        record_type TEXT,
        record_id   BIGINT,
        done_at     TIMESTAMPTZ
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_scheduled_occ_user ON scheduled_occurrences (user_id)",
    "CREATE INDEX IF NOT EXISTS idx_scheduled_occ_item ON scheduled_occurrences (item_id)",
    """
    CREATE TABLE IF NOT EXISTS calendar_notes (
        id         BIGSERIAL PRIMARY KEY,
        user_id    BIGINT NOT NULL REFERENCES users(id),
        text       TEXT NOT NULL,
        created_at TIMESTAMPTZ DEFAULT NOW()
    )
    """,
    "ALTER TABLE debts ADD COLUMN IF NOT EXISTS payment_account_id BIGINT REFERENCES accounts(id)",
    # Deudas sin fecha fija: la fecha puede quedar vacía
    "ALTER TABLE debts ALTER COLUMN due_date DROP NOT NULL",
    # Pago de contado ajustado a mano por corte
    """
    CREATE TABLE IF NOT EXISTS card_statement_overrides (
        id                     BIGSERIAL PRIMARY KEY,
        user_id                BIGINT NOT NULL REFERENCES users(id),
        credit_card_account_id BIGINT NOT NULL REFERENCES accounts(id),
        close_date             DATE NOT NULL,
        amount_q               NUMERIC(14,2),
        amount_usd             NUMERIC(14,2),
        created_at             TIMESTAMPTZ DEFAULT NOW()
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_card_statement_overrides_acc ON card_statement_overrides (credit_card_account_id, close_date)",
    "UPDATE debts SET payment_frequency = 'none', due_date = NULL WHERE payment_frequency IS NULL OR payment_frequency = ''",
    # Tipos de deuda: cuotas iguales, abonos (sin fecha fija) y plan con montos distintos
    "ALTER TABLE debts ADD COLUMN IF NOT EXISTS debt_type TEXT NOT NULL DEFAULT 'cuotas'",
    "ALTER TABLE debts ADD COLUMN IF NOT EXISTS total_amount NUMERIC(14,2)",
    "ALTER TABLE debts ADD COLUMN IF NOT EXISTS paid_amount NUMERIC(14,2) NOT NULL DEFAULT 0",
    """
    CREATE TABLE IF NOT EXISTS debt_installments (
        id         BIGSERIAL PRIMARY KEY,
        debt_id    BIGINT NOT NULL REFERENCES debts(id),
        user_id    BIGINT NOT NULL REFERENCES users(id),
        number     INTEGER NOT NULL,
        amount     NUMERIC(14,2) NOT NULL,
        due_date   DATE,
        created_at TIMESTAMPTZ DEFAULT NOW()
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_debt_installments_debt ON debt_installments (debt_id, number)",
    "ALTER TABLE user_settings ADD COLUMN IF NOT EXISTS min_cash_buffer NUMERIC(14,2) NOT NULL DEFAULT 500",
    # Planes de cobro de préstamos
    """
    CREATE TABLE IF NOT EXISTS loan_collection_plans (
        id                 BIGSERIAL PRIMARY KEY,
        user_id            BIGINT NOT NULL REFERENCES users(id),
        loan_person_id     BIGINT NOT NULL REFERENCES loan_people(id),
        concept            TEXT NOT NULL,
        installment_amount NUMERIC(14,2) NOT NULL,
        frequency          TEXT NOT NULL DEFAULT 'monthly',
        next_due_date      DATE NOT NULL,
        is_active          BOOLEAN NOT NULL DEFAULT TRUE,
        created_at         TIMESTAMPTZ DEFAULT NOW()
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_loan_collection_plans_user ON loan_collection_plans (user_id, is_active)",
    # Metas de ahorro conjuntas
    """
    CREATE TABLE IF NOT EXISTS shared_goals (
        id            BIGSERIAL PRIMARY KEY,
        name          TEXT NOT NULL,
        target_amount NUMERIC(14,2) NOT NULL,
        target_date   DATE,
        created_by    BIGINT NOT NULL REFERENCES users(id),
        is_active     BOOLEAN NOT NULL DEFAULT TRUE,
        created_at    TIMESTAMPTZ DEFAULT NOW()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS shared_goal_members (
        id      BIGSERIAL PRIMARY KEY,
        goal_id BIGINT NOT NULL REFERENCES shared_goals(id),
        user_id BIGINT NOT NULL REFERENCES users(id),
        UNIQUE (goal_id, user_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_shared_goal_members_user ON shared_goal_members (user_id)",
    "ALTER TABLE movements ADD COLUMN IF NOT EXISTS shared_goal_id BIGINT REFERENCES shared_goals(id)",
    "CREATE INDEX IF NOT EXISTS idx_movements_shared_goal ON movements (shared_goal_id) WHERE shared_goal_id IS NOT NULL",
    """
    CREATE TABLE IF NOT EXISTS app_seeds (
        key        TEXT PRIMARY KEY,
        applied_at TIMESTAMPTZ DEFAULT NOW()
    )
    """,
    # Servidor MCP: clientes OAuth de Claude y códigos/tokens emitidos (solo su hash)
    """
    CREATE TABLE IF NOT EXISTS mcp_oauth_clients (
        client_id  TEXT PRIMARY KEY,
        info       TEXT NOT NULL,
        created_at TIMESTAMPTZ DEFAULT NOW()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mcp_oauth_grants (
        token_hash TEXT PRIMARY KEY,
        kind       TEXT NOT NULL,
        client_id  TEXT NOT NULL,
        scopes     TEXT NOT NULL DEFAULT '',
        expires_at BIGINT NOT NULL,
        data       TEXT,
        created_at TIMESTAMPTZ DEFAULT NOW()
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_mcp_oauth_grants_client ON mcp_oauth_grants (client_id)",
]

async def _store_event_loop() -> None:
    import asyncio
    from app.ws.manager import set_event_loop
    set_event_loop(asyncio.get_event_loop())


def _run_startup_migrations() -> None:
    try:
        with engine.begin() as conn:
            for stmt in _STARTUP_MIGRATIONS:
                conn.execute(text(stmt))
        logger.info("Startup migrations OK (%d statements).", len(_STARTUP_MIGRATIONS))
    except Exception:
        logger.exception("Startup migration failed — check DB connection.")
        raise


def _run_calendar_seed() -> None:
    from app.calendar_seed import convert_undated_debts, seed_admin_calendar, seed_salary_igss
    from app.db.database import SessionLocal

    db = SessionLocal()
    try:
        seed_admin_calendar(db)
        seed_salary_igss(db)
        convert_undated_debts(db)
    except Exception:
        db.rollback()
        logger.exception("No se pudo aplicar la carga inicial del calendario.")
    finally:
        db.close()


_mcp_stack = AsyncExitStack()


async def _start_mcp() -> None:
    """El servidor MCP (si está encendido) necesita su administrador de sesiones corriendo."""
    mcp_server = getattr(app.state, "mcp_server", None)
    if mcp_server is not None:
        await _mcp_stack.enter_async_context(mcp_server.session_manager.run())


async def _stop_mcp() -> None:
    await _mcp_stack.aclose()


app = FastAPI(
    title="Bot Finanzas API",
    version="2.0.0",
    on_startup=[_store_event_loop, _run_startup_migrations, _run_calendar_seed, _start_mcp],
    on_shutdown=[_stop_mcp],
)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
app.add_middleware(SlowAPIMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)

app.include_router(health_router)
app.include_router(registration_router)
app.include_router(dashboard_router)
app.include_router(catalogs_router)
app.include_router(accounts_router)
app.include_router(categories_router)
app.include_router(loan_people_router)
app.include_router(movements_router)
app.include_router(debts_router)
app.include_router(history_router)
app.include_router(savings_router)
app.include_router(preferences_router)
app.include_router(tc_router)
app.include_router(ws_router)
app.include_router(admin_router)
app.include_router(budget_router)
app.include_router(vault_router)
app.include_router(bootstrap_router)
app.include_router(calendar_router)
app.include_router(shared_goals_router)

# Conector de Claude (MCP). Va al final: sus rutas no tapan ninguna de la API.
app.state.mcp_server = attach_mcp(app, settings, SessionLocal)
