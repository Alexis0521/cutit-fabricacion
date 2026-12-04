from fastapi import FastAPI

from app.api.routes import fabricaciones, health, notificaciones
from app.core.exceptions import register_exception_handlers

app = FastAPI(title="CUTIT - Fabricación", version="1.0.0")
register_exception_handlers(app)
app.include_router(fabricaciones.router)
app.include_router(notificaciones.router)
app.include_router(health.router)
