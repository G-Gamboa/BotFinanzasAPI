# BotFinanzas - API

Este repositorio contiene el backend de BotFinanzas, una API RESTful construida con Python y FastAPI diseñada para la gestión integral de finanzas personales. El sistema se encarga de la persistencia de datos, la lógica de presupuestos y la seguridad de la información del usuario.

## Propósito del Proyecto

La API funciona como el núcleo de procesamiento de datos para la plataforma BotFinanzas. Su arquitectura está orientada a gestionar transacciones financieras, categorización de gastos y el seguimiento de presupuestos mensuales, asegurando que el frontend tenga una interfaz de datos consistente y segura.

## Características Técnicas

### Gestión de Entidades Financieras
El sistema permite el control total sobre las operaciones básicas de finanzas personales:
*   **Transacciones:** Registro y seguimiento de ingresos y egresos.
*   **Categorías:** Organización personalizada de movimientos financieros.
*   **Presupuestos (Budgets):** Definición de límites de gasto por categoría y periodo.

### Seguridad y Autenticación
Implementación de un sistema de seguridad basado en estándares de la industria:
*   Autenticación de usuarios mediante **OAuth2** con tokens **JWT**.
*   Protección de credenciales utilizando hashing con `bcrypt`.
*   Middleware para la gestión de CORS, permitiendo la integración segura con el frontend.

### Estructura de Datos y Validación
*   **SQLAlchemy:** Uso de este ORM para la definición de modelos relacionales y la gestión de la base de datos.
*   **Pydantic:** Validación rigurosa de datos de entrada y salida mediante esquemas, garantizando que la API sea robusta ante datos mal formados.

## Stack Tecnológico

*   **Lenguaje:** Python 3.x
*   **Framework:** FastAPI
*   **Base de Datos / ORM:** SQLAlchemy
*   **Validación de Datos:** Pydantic
*   **Seguridad:** Passlib (bcrypt) y PyJWT

## Organización del Código

El proyecto sigue una estructura limpia y modular para facilitar su mantenimiento:

*   `models.py`: Definición de las tablas de la base de datos (SQLAlchemy).
*   `schemas.py`: Modelos de datos para las peticiones y respuestas (Pydantic).
*   `crud.py`: Lógica de acceso a datos y operaciones de base de datos.
*   `auth.py`: Lógica de generación y validación de tokens de acceso.
*   `main.py`: Punto de entrada de la aplicación y configuración de rutas.

## Conector de Claude (MCP)

La API incluye un servidor MCP para conectar Claude como conector personalizado. Con él, Claude registra movimientos, lee el historial y edita el calendario del bot: ver el mes, agregar, editar o quitar movimientos planeados, anotar el monto de una fecha y marcarlos como hechos. Cada cambio llega como mensaje de Telegram y la Mini App se actualiza sola.

Se enciende con tres variables de entorno (si falta una, el servidor MCP queda apagado):

| Variable | Qué es |
|---|---|
| `MCP_PUBLIC_URL` | Dirección pública de la API, con https y sin `/` al final |
| `MCP_PASSWORD` | Clave que se escribe una sola vez al conectar Claude |
| `MCP_TELEGRAM_USER_ID` | Usuario del bot sobre el que trabaja Claude |

En Claude: **Customize > Connectors > Add custom connector**, con la URL `MCP_PUBLIC_URL/mcp`. Claude abre una página donde se escribe `MCP_PASSWORD` y queda conectado; los tokens se renuevan solos y sobreviven a los deploys.

Herramientas de lectura: `ver_mes`, `ver_saldos`, `ver_cuentas_y_categorias` y `ver_historial`. Calendario: `agregar_programado`, `editar_programado`, `ajustar_fecha`, `marcar_hecho` y `quitar_programado`. Registro directo: `registrar_movimiento` (ingresos, egresos y transferencias, incluidos ahorro, inversión y préstamos), `abonar_tarjeta`, `pagar_deuda`, `editar_movimiento` y `anular_registro`. El código está en `app/mcp/`.

## Próximos Objetivos Técnicos

*   Implementación de reportes agregados para análisis mensual automático.
*   Integración de lógica de procesamiento de lenguaje natural para la funcionalidad de "Bot".

---

**Autor:** [G-Gamboa](https://github.com/G-Gamboa)  
**Repositorio:** [BotFinanzasAPI](https://github.com/G-Gamboa/BotFinanzasAPI)
