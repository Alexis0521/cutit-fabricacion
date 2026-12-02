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
- Inventario: se consulta `GET {INVENTARIO_BASE_URL}/inventario/materias-primas` y `GET {INVENTARIO_BASE_URL}/inventario/articulos-terceros`, enviando el filtro opcional `Buscar`. Se espera una lista de artículos con `codigo` y `existencias`; materias primas también pueden incluir `unidadMedida`.
- Salidas de fabricación: `POST {INVENTARIO_BASE_URL}/inventario/salidas/fabricacion` envía `referenciaFabricacion`, `fecha` y `articulos` (`codigo` y `cantidad`). Las cantidades se calculan multiplicando cada componente de la fórmula por la cantidad de unidades de la orden.
- Notificaciones: se envía `POST {NOTIFICACIONES_BASE_URL}/eventos`; el contrato de este servicio no fue proporcionado.

**Bloqueo de integración con Materiales:** el modelo, esquema y API de Fabricación solo contienen `referenciaProducto`/`referencia_material`; no contienen el ID de fórmula ni una relación para obtenerlo. Tampoco se sabe si `referenciaProducto` es el ID del material o su SKU. No se debe tratar esa referencia como ID de `GET /materiales/{id}` ni de `GET /formulas/{id}`. En modo HTTP, registro, validación y consulta/inicio de fórmula quedan bloqueados con 503 hasta que Materiales confirme ambos vínculos y Fabricación reciba o pueda resolver esos identificadores. El modo mock no valida estas relaciones.

**Bloqueo de integración con Inventario:** `insumosTerceros` solo contiene `tipo` y `cantidad`, no el código de artículo requerido por Inventario; las órdenes con esos insumos no se validan ni se cierran hasta acordar el campo/mapeo. El contrato recibido tampoco describe el formato del resultado de `POST /salidas/fabricacion`; como un 201 puede incluir líneas rechazadas, el cierre y el reintento quedan bloqueados en modo HTTP (503, sin mutar la orden) hasta recibir el esquema de respuesta que permita comprobar todas las líneas y conciliar reintentos. No se afirma idempotencia porque no está en el contrato.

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
- `POST /fabricaciones/{id}/cierre`
- `POST /fabricaciones/{id}/sincronizacion`
- `GET /fabricaciones?page=1`
- `GET /fabricaciones/{id}`
- `POST /fabricaciones/desde-notificacion` (requiere `X-API-Key`)
- `GET /health`

La modificación de órdenes acepta cantidad, especificaciones técnicas, insumos de terceros y observaciones. Las órdenes validadas regresan a Registrada si cambian datos que requieren revalidación; cambiar solo observaciones conserva el estado.

## Decisiones y limitaciones conocidas

- `No Sincronizado` es un estado de sincronización independiente. Como convención del arquetipo, la orden permanece `En Proceso` hasta que Inventario confirme el descuento; entonces pasa a `Cerrada`.
- No se envía una cabecera `Idempotency-Key`: el contrato disponible no la define.
- La cola persistente no está implementada. La consulta de fórmula es asíncrona a nivel HTTP, pero no utiliza un broker ni un worker durable.
- `modo=urgencia` aún no ordena por existencia física de producto terminado: requiere el contrato correspondiente de Inventario.
- El cierre captura fallos de Inventario y marca `No Sincronizado`; el reintento manual vuelve a enviar la salida. La garantía contra duplicados depende de confirmar la semántica de la referencia y el comportamiento ante salidas parciales en Inventario.
- La integración real debe validarse contra los OpenAPI de los tres servicios.
- El bootstrap crea tablas automáticamente para facilitar la ejecución inicial. En entornos administrados se deben ejecutar migraciones Alembic; la migración `20261130_ensure_fabricaciones_table` crea la tabla principal si aún no existe.
- Los callbacks HTTPS deben terminar en una infraestructura TLS confiable; la API Key es una autenticación básica y debe rotarse.
- Este arquetipo no afirma cumplir 85%/100% de cobertura todavía. Ejecuta `pytest --cov=app --cov-report=term-missing` y amplía las pruebas hasta alcanzar los umbrales requeridos.
