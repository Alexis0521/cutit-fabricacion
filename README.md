# CUTIT – Módulo de Fabricación

Arquetipo básico basado en Python 3.11, FastAPI y PostgreSQL 16.

## Alcance

Implementa el flujo básico de registro, validación, inicio, consulta de fórmula, cierre y reintento de sincronización. Incluye listado paginado, detalle, healthcheck y creación desde callback autenticado con API Key.

## Requisitos

- Docker y Docker Compose.
- Un archivo `.env` con los valores requeridos.
- Contratos reales de Materiales, Inventario y Notificaciones para conectar el modo HTTP.

## Ejecución local

1. Copia `.env.example` a `.env`.
2. Completa las variables obligatorias. Para Docker Compose también define `POSTGRES_DB`, `POSTGRES_USER` y `POSTGRES_PASSWORD`.
3. Ejecuta `docker compose up --build`.
4. Consulta la documentación interactiva de FastAPI en `http://localhost:8000/docs`.
5. Token JWT: `docker compose exec api python -c "import os,jwt,time; print(jwt.encode({'sub':'usuario-prueba','role':'FABRICANTE','exp':int(time.time())+3600}, os.environ['JWT_SECRET'], algorithm=os.getenv('JWT_ALGORITHM','HS256')))"`

Los puertos y credenciales se configuran mediante variables de entorno; no se deben reutilizar los valores de ejemplo en producción.

## Ejecución de pruebas y validación de calidad

1. Ejecuta las pruebas automatizadas: `py -m pytest`.
2. Genera el reporte de cobertura: `py -m pytest --cov=app --cov-report=term-missing`.
3. Ejecuta el análisis estático con Ruff: `py -m ruff check app tests`.
4. Verifica los tipos con Mypy: `py -m mypy --disallow-untyped-defs app`.
5. Ejecutar todas las comprobaciones de cobertura, incluyendo el mínimo del 80 %: `py -m pytest --cov=app --cov-report=term-missing --cov-fail-under=80`

## Modo mock

`EXTERNAL_MODE=mock` habilita respuestas locales simplificadas para probar el flujo sin disponer de los servicios externos. El mock no representa los contratos reales ni simula faltantes de inventario.

## Modo HTTP

`EXTERNAL_MODE=http` utiliza las URLs configuradas:

- Materiales: `GET {MATERIALES_BASE_URL}/materiales/{id}` consulta un material. `GET {MATERIALES_BASE_URL}/formulas/{id}` consulta una fórmula; Fabricación solo permite iniciar una orden cuando el estado recibido es `APROBADA`.
- Inventario (API de Inventario, Equipo 4; Swagger en `{INVENTARIO_BASE_URL}/swagger-ui.html`, contrato en `/v3/api-docs`; la IP no es fija). Todas las llamadas llevan la cabecera `X-API-Key` y el módulo limita a 60 peticiones/minuto por consumidor (429 con `Retry-After`). Fechas en formato `DD/MM/AAAA` (hora de Bogotá; Inventario rechaza fechas futuras o de más de 30 días de antigüedad).
  - Disponibilidad (`POST /validacion`): `GET /inventario/articulos/{codigo}` → `existencias` y `unidadMedida` (404 sin cuerpo si el artículo no existe).
  - Cierre de fabricación (HU_CSFAB_02) hace **dos operaciones** en Inventario:
    1. **Ingreso del producto terminado**: `POST /inventario/ingresos/fabricacion` con `codigo` (código `PT-00000` del producto = `referenciaProducto` de la orden), `cantidad` (producida), `fecha` (de cierre) y `referenciaFabricacion` (id de la orden, máx. 30 caracteres).
    2. **Descuento de materiales e insumos**: `POST /inventario/salidas/fabricacion` con `referenciaFabricacion`, `fecha` y `lineas` (`codigo`, `cantidad`; máx. 50 por solicitud, se envían en lotes). Fabricación calcula las líneas: cada componente de la fórmula aprobada (`formula_snapshot`) × cantidad producida, más los insumos de terceros declarados en la orden tal cual (se asume consumo exacto). El nombre de un insumo de terceros se resuelve a su código `AT-00000` con `GET /inventario/existencias?criterio=` (coincidencia exacta de nombre; si el insumo ya viene como código `AT-00000` se usa directo).
  - Confirmación: 201 en ambas. En la salida, `lineasRechazadas` no vacío cuenta como no confirmado.
  - Idempotencia: Inventario no tiene endpoint para anular ni deduplica, por eso la orden recuerda el progreso (`inventario_ingreso_confirmado`, `inventario_salida_pendiente`) y un reintento envía **solo lo que falta**: no repite el ingreso ni las líneas ya descontadas.
- Autenticación con Inventario: `INVENTARIO_API_KEY` se envía en la cabecera `INVENTARIO_API_KEY_HEADER` (`X-API-Key`). Defínala solo por variable de entorno/secreto; nunca en el repositorio.
- Notificaciones: se envía `POST {NOTIFICACIONES_BASE_URL}/eventos`; el contrato de este servicio no fue proporcionado.

**Bloqueo de integración con Materiales:** el modelo, esquema y API de Fabricación solo contienen `referenciaProducto`/`referencia_material`; no contienen el ID de fórmula ni una relación para obtenerlo. Tampoco se sabe si `referenciaProducto` es el ID del material o su SKU. No se debe tratar esa referencia como ID de `GET /materiales/{id}` ni de `GET /formulas/{id}`. En modo HTTP, registro, validación y consulta/inicio de fórmula quedan bloqueados con 503 hasta que Materiales confirme ambos vínculos y Fabricación reciba o pueda resolver esos identificadores. El modo mock no valida estas relaciones.

**Pendiente con Inventario/Materiales:**
- `referenciaProducto` debe ser el código `PT-00000` del producto en Inventario para que el ingreso se acepte (404/400 si no existe o no es producto terminado); y los códigos de la fórmula deben ser `MP-00000`/`AT-00000`. Si no coinciden, el cierre queda `No Sincronizado`.
- Unidades: la cantidad de la fórmula se envía sin convertir; debe estar en la misma unidad de medida con que el artículo está registrado en Inventario.
- Inventario rechaza fechas de cierre de más de 30 días de antigüedad; la HU solo exige que no sea futura, por lo que un cierre así queda `No Sincronizado` y no podrá sincronizarse.
- Los mensajes de `lineasRechazadas` se interpretan buscando el código de la línea; si no lo mencionan, todo el lote se conserva como pendiente.
- La validación de disponibilidad (`POST /validacion`) sigue rechazando órdenes con insumos de terceros (409) hasta definir con el equipo si se aceptan por nombre o por código.

**Patent Sweep:** Fabricación no llama directamente a Patent Sweep ni añade endpoints para ese servicio. Materiales es responsable de solicitar la evaluación y recibir el dictamen; Fabricación consume el estado de la fórmula desde Materiales y rechaza el inicio con 409 si no es `APROBADA`.

Los nombres JSON documentados aquí para filtros, cantidades y campos se usan según el contrato disponible. Confirme con los equipos los esquemas OpenAPI exactos (incluidos nombres/capitalización, envoltura de las listas, componentes de fórmula, unidades y formato de `fecha`). Notificaciones sigue sin contrato adjunto.

## Autenticación

La API espera un JWT firmado con `JWT_SECRET` y `JWT_ALGORITHM`. El token debe incluir el claim `role` con uno de estos valores:

- `FABRICANTE`
- `GERENTE_FABRICACION`
- `ENCARGADO_ENSAMBLAJE`

La emisión y renovación de tokens corresponde al proveedor central de identidad, fuera del alcance de este módulo.

El claim `sub` identifica al usuario. Al registrar una orden, un `FABRICANTE` queda asignado automáticamente a ella mediante su `sub`; el campo `fabricante_id` del body no se utiliza para asignar identidades. Como no hay un servicio confiable para verificar otros fabricantes, las órdenes registradas por un `GERENTE_FABRICACION` quedan sin fabricante asignado. El gerente puede iniciar cualquier orden validada; un fabricante solo puede iniciar órdenes asignadas a su `sub`.

## Endpoints principales

- `POST /fabricaciones`
- `PATCH /fabricaciones/{id}`
- `POST /fabricaciones/{id}/validacion`
- `PATCH /fabricaciones/{id}/inicio`
- `GET /fabricaciones/{id}/formula`
- `POST /fabricaciones/{id}/cierre` (rol `FABRICANTE`)
- `POST /fabricaciones/{id}/sincronizacion` (roles `ENCARGADO_ENSAMBLAJE`, `GERENTE_FABRICACION`, `FABRICANTE`)
- `GET /fabricaciones?page=1`
- `GET /fabricaciones/{id}`
- `POST /fabricaciones/desde-notificacion` (requiere `X-API-Key`)
- `GET /health`

La modificación de órdenes acepta cantidad, especificaciones técnicas, insumos de terceros y observaciones. Las órdenes validadas regresan a Registrada si cambian datos que requieren revalidación; cambiar solo observaciones conserva el estado.

## Decisiones y limitaciones conocidas

- **Cierre (HU_CSFAB_02)**: el cierre es irreversible. `POST /fabricaciones/{id}/cierre` con `{"cantidadProducida": 20, "fechaCierre": "2026-10-20"}` valida en este orden: orden existente (404 `No se encontró la orden`), estado `En Proceso` (409), `cantidadProducida` obligatoria/entera > 0/igual a la cantidad de la orden (422) y `fechaCierre` obligatoria/`AAAA-MM-DD`/no futura (422). Luego **guarda el cierre** (estado `Cerrada`, sincronización `Pendiente`, `cantidad_producida`, `fecha_cierre`, `closed_at` como fecha de registro) y recién entonces llama a Inventario (ingreso y luego descuentos): si confirma ambos → `Sincronizado` y 200 `Orden cerrada correctamente: ...`; si no responde o no confirma → `No Sincronizado` y 200 `Orden cerrada; pendiente de sincronización con Inventario`, sin perder la información. Un error inesperado responde 500 (la orden queda `Cerrada`/`Pendiente` y puede reintentarse).
- **Sincronización**: `POST /fabricaciones/{id}/sincronizacion` reenvía a Inventario el cierre ya guardado. 200 `Orden sincronizada con Inventario`; 503 `El módulo de Inventario no está disponible por el momento` (la orden sigue `No Sincronizado`); 404 si no existe; 409 si la orden no está cerrada o ya está sincronizada.
- La fecha de cierre "futura" se evalúa con la fecha de negocio `UTC_OFFSET_HOURS` (por defecto `-5`, Colombia) para no rechazar cierres válidos de la noche.
- En estas dos rutas el `{id}` no se valida por formato: un id inexistente (aunque no tenga la forma `ORD-000123`) responde 404 y no 422.
- No se envía una cabecera `Idempotency-Key`: el contrato disponible no la define.
- La cola persistente no está implementada. La consulta de fórmula es asíncrona a nivel HTTP, pero no utiliza un broker ni un worker durable.
- `modo=urgencia` aún no ordena por existencia física de producto terminado: requiere el contrato correspondiente de Inventario.
- La integración real debe validarse contra los OpenAPI de los tres servicios.
- El bootstrap crea tablas automáticamente para facilitar la ejecución inicial. En entornos administrados se deben ejecutar migraciones Alembic; la migración `20261130_ensure_fabricaciones_table` crea la tabla principal si aún no existe.
- Los callbacks HTTPS deben terminar en una infraestructura TLS confiable; la API Key es una autenticación básica y debe rotarse.
- Este arquetipo no afirma cumplir 85%/100% de cobertura todavía. Ejecuta `pytest --cov=app --cov-report=term-missing` y amplía las pruebas hasta alcanzar los umbrales requeridos.
