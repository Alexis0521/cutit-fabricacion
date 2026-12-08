from fastapi import APIRouter, HTTPException
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.api import openapi as docs
from app.infrastructure.database.connection import engine

router = APIRouter(tags=["Health"])


@router.get(
    "/health",
    summary="Comprobar disponibilidad de PostgreSQL",
    description="Ruta pública. En ambos modos solo comprueba PostgreSQL.",
    responses={
        200: docs.ejemplo({"status": "ok"}),
        503: docs.error("PostgreSQL no responde", "Base de datos no disponible"),
    },
)
def health() -> dict[str, str]:
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail="Base de datos no disponible") from None
    return {"status": "ok"}
