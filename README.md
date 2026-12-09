# CUTIT Fabricación

Microservicio de gestión de órdenes de fabricación para CUTIT. Registra, consulta y modifica órdenes, valida disponibilidad, controla el inicio y el cierre de producción y sincroniza los movimientos con Inventario. También permite consultar alertas de bajo stock y recibir callbacks firmados de Notificaciones.

## Procesos y alcance

| Proceso | Registro | Validación, inicio y cierre |
| --- | --- | --- |
| **Cuchilla** | Código de producto terminado de Inventario y `formulaId` de una fórmula `APROBADA` en Materiales. | Valida existencias, comprueba la fórmula y el plan de consumo al iniciar y usa la captura persistida al cerrar. |
| **Cadena** | Código de producto terminado de Inventario, sin fórmula propia. | Las órdenes nuevas se pueden registrar, consultar y modificar antes de producir. Validar, iniciar, cerrar y resincronizar requiere una composición confirmada por modelo y una operación de Inventario que permita consumir cuchillas. En HTTP el bloqueo también protege las órdenes históricas. |

Quien registra una cuchilla confirma el par producto–fórmula. Inventario y Materiales validan sus respectivos identificadores. La combinación queda fija en la orden y el detalle expone `formulaId`. El tipo de producto lo declara el solicitante.

Una orden avanza de `Registrada` a `Validada`, `En Proceso` y `Cerrada`. Cambiar cantidad, especificaciones o insumos de terceros invalida una validación previa. Cambiar solo las observaciones conserva el estado. El cierre exige la cantidad original completa y una fecha no futura. Es irreversible y su sincronización con Inventario se registra por separado.

## Arquitectura y tecnologías

Python 3.11, FastAPI y Uvicorn, esquemas Pydantic, SQLAlchemy con psycopg, PostgreSQL 16.8 y migraciones Alembic. La aplicación se organiza en capas:

- [API](app/api) aplica permisos, valida el contrato HTTP y traduce los resultados a respuestas.
- [Aplicación](app/application) coordina los casos de uso y las integraciones.
- [Dominio](app/domain) define órdenes, estados y reglas de negocio.
- [Infraestructura](app/infrastructure) implementa repositorios, modelos y clientes HTTP.

## Configuración y ejecución local

Requisitos: Docker y Docker Compose. Copia [`.env.example`](.env.example) a `.env` y completa los valores para tu entorno. Mantén los secretos fuera del repositorio y de los logs.

| Configuración | Variables |
| --- | --- |
| Base de datos | `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `DATABASE_URL`. Dentro de Compose el host de PostgreSQL es `db`. |
| API y fecha de negocio | `API_HOST`, `API_PORT`, `UTC_OFFSET_HOURS` (por defecto `-5`). |
| JWT | `JWT_SECRET`, `JWT_ALGORITHM` (por defecto `HS256`). |
| Integraciones | `EXTERNAL_MODE`, `EXTERNAL_TIMEOUT_SECONDS`, las URLs base de los tres módulos y sus claves para HTTP. Conserva `CALLBACK_API_KEY` para la configuración heredada. |
| Compose local | `IMAGE_TAG=latest` y `DEPLOYMENT_READY=1`. |

```sh
docker compose up -d --wait db
docker compose build api
docker compose run --rm --no-deps api alembic upgrade head
docker compose up -d --wait api
```

Alembic crea y actualiza el esquema. Ejecuta `alembic upgrade head` antes de iniciar la API en una base nueva y al actualizar una existente. El arranque de Uvicorn no crea tablas. Con el puerto de ejemplo, Swagger está en [`/docs`](http://localhost:8000/docs) y el OpenAPI en [`/openapi.json`](http://localhost:8000/openapi.json).

### Modos de integración

- **`mock`** usa respuestas locales. Sirve para probar las rutas y el flujo de cuchillas sin llamar a otros módulos. Las existencias simuladas no representan stock real. Se pueden registrar cadenas nuevas, pero su ensamblaje sigue bloqueado. Las órdenes históricas conservan su simulación previa cuando corresponde.
- **`http`** usa los módulos configurados con `X-API-Key`. La validación y el inicio registran el modo usado. Una orden validada en mock o de origen desconocido debe revalidarse antes de iniciar en HTTP. El cierre y la resincronización con efectos reales quedan bloqueados si una orden en proceso o cerrada carece de evidencia de producción HTTP.

## Autenticación y API

Envía `Authorization: Bearer <token>`. El JWT requiere `sub` no vacío, `exp` numérico vigente y un `role` reconocido. Para una prueba local, genera un token de una hora con la clave de ese entorno:

```sh
docker compose exec api python -c "import os,jwt,time; print(jwt.encode({'sub':'usuario-prueba','role':'FABRICANTE','exp':int(time.time())+3600}, os.environ['JWT_SECRET'], algorithm=os.getenv('JWT_ALGORITHM','HS256')))"
```

En Swagger usa **Authorize** con ese token. Para probar otro rol, cambia `role` en el comando local. La API responde `401` ante credenciales inválidas y `403` cuando el usuario carece de permiso.

| Método y ruta | Acceso | Uso |
| --- | --- | --- |
| `POST /fabricaciones` | Fabricante | Registra la orden y asigna el fabricante desde `sub`. |
| `GET /fabricaciones` | Fabricante, Gerente | Lista órdenes con filtros combinables y paginación. |
| `GET /fabricaciones/{id}` | Fabricante, Gerente, Ensamblaje | Consulta especificaciones, fórmula asociada, materiales previstos, consumidos y estado de sincronización. |
| `PATCH /fabricaciones/{id}` | Fabricante, Gerente | Modifica cantidad, especificaciones, terceros u observaciones antes de iniciar. |
| `GET /fabricaciones/{id}/formula` | Fabricante, Gerente, Ensamblaje | Consulta los componentes por unidad. Una cadena nueva devuelve `404` porque carece de fórmula propia. |
| `POST /fabricaciones/{id}/validacion` | Fabricante, Gerente | Comprueba existencias sin reservarlas y devuelve los faltantes cuando corresponde. |
| `PATCH /fabricaciones/{id}/inicio` | Fabricante asignado, Gerente | Comprueba que la validación y el plan siguen vigentes antes de iniciar. |
| `POST /fabricaciones/{id}/cierre` | Fabricante | Recibe `cantidadProducida` y `fechaCierre` en formato `AAAA-MM-DD`. |
| `POST /fabricaciones/{id}/sincronizacion` | Fabricante, Gerente, Ensamblaje | Reintenta únicamente los movimientos pendientes aptos para reenvío. |
| `GET /fabricaciones/notificaciones/stock-bajo` | Gerente | Lista alertas por urgencia. Admite `leida`, `desde` y `hasta`. |
| `PATCH /fabricaciones/notificaciones/{id}/leida` | Gerente | Marca como leída por UUID. Sin cuerpo, idempotente y con respuesta `204`. |
| `POST /fabricaciones/desde-notificacion` | Gerente | Recibe `{"notificacionId":"<uuid>"}`. El alta en HTTP sigue bloqueada. |
| `POST /notificaciones/callbacks` | Firma HMAC de Notificaciones | Recibe y deduplica entregas por UUID. |
| `GET /health` | Público | Comprueba la conexión a PostgreSQL. Devuelve `503` si falla. |

Los valores JWT correspondientes son `FABRICANTE`, `GERENTE_FABRICACION` y `ENCARGADO_ENSAMBLAJE`. El listado devuelve `items`, `pagina`, `tamano` y `total`. Admite `page` como alias de `pagina`, filtros por estado, tipo, referencia y rango de fechas, y `modo=urgencia` para ordenar órdenes Registradas y Validadas por existencias del producto. En el detalle, `tipoInsumo` filtra los terceros declarados por `Motosierra` o `Kit complementario`.

### Ejemplos de registro

Cadena:

```json
{
  "tipoProducto": "Cadena",
  "referenciaProducto": "<codigo-PT-confirmado-de-la-cadena>",
  "cantidad": 2,
  "especificaciones": {"paso": "3/8", "calibre": "0.050"}
}
```

Cuchilla:

```json
{
  "tipoProducto": "Cuchilla",
  "referenciaProducto": "<codigo-PT-confirmado-de-la-cuchilla>",
  "formulaId": "<formulaId-aprobado>",
  "cantidad": 2,
  "especificaciones": {"espesor": "2 mm"}
}
```

## Integraciones HTTP

| Módulo | Configuración y contrato |
| --- | --- |
| **Materiales** | `MATERIALES_BASE_URL`, `MATERIALES_API_KEY`. Consulta `GET /formulas/{id}` para la versión, estado y componentes. El SKU identifica el insumo en Inventario. En órdenes históricas sin asociación explícita, la búsqueda paginada `GET /formulas?buscar=...` conserva los mapeos confirmados de `MATERIALES_FORMULA_POR_REFERENCIA` o la convención explícita `MATERIALES_NOMBRE_FORMULA_ES_REFERENCIA`. Materiales gestiona la evaluación de patentes. |
| **Inventario** | `INVENTARIO_BASE_URL`, `INVENTARIO_API_KEY`. Consulta `GET /inventario/articulos/{codigo}` y registra movimientos mediante `POST /inventario/ingresos/fabricacion` y `POST /inventario/salidas/fabricacion`. Configura `INVENTARIO_PRODUCTO_POR_REFERENCIA` cuando el flujo heredado use una referencia distinta del código de Inventario, e `INVENTARIO_TERCERO_POR_TIPO` para terceros. Ambos son objetos JSON con equivalencias confirmadas. |
| **Notificaciones v0.10.0** | `NOTIFICACIONES_BASE_URL`, `NOTIFICACIONES_API_KEY` del rol `fabricacion` y `EXTERNAL_TIMEOUT_SECONDS`. Usa el listado paginado `GET /notificaciones/estado`, el detalle `GET /notificaciones/estado/{id}` y el marcado `PATCH /notificaciones/estado/{id}/leida`. Registra callbacks explícitamente mediante `PUT /notificaciones/callbacks`, con `FABRICACION_CALLBACK_URL` pública HTTPS y `NOTIFICACIONES_CALLBACK_SECRET` persistido de forma segura. |

Los callbacks verifican HMAC-SHA256 sobre la marca de tiempo y el cuerpo original, con una ventana de cinco minutos. La consulta de alertas ordena por `stockActual / stockMinimo`; un mínimo de cero impide calcular la urgencia y devuelve `503`. El detalle por UUID distingue el estado de lectura (`leida` y `fechaLectura`) del ciclo de vida de la alerta. El marcado confirma la lectura mediante el detalle en HTTP y actualiza en memoria el escenario mock. La respuesta es `404` si el UUID no es visible para Fabricación y `503` si el servicio falla o la lectura no se confirma.

El listado, la consulta por UUID y el marcado como leída funcionan bajo demanda con la API Key de Notificaciones. Se pueden usar desde un despliegue HTTP sin registrar un callback ni configurar su secreto. La entrega automática sí requiere una URL pública HTTPS registrada y el secreto HMAC del callback.

HU09 exige una alerta activa, sin resolución y sin vencimiento alcanzado cuando existe `fechaExpiracion`. Compara las existencias con `umbralMinimo` del artículo de Inventario, redondea el déficit hacia arriba y resta la cobertura de órdenes abiertas aptas de la misma referencia. Las cadenas con ensamblaje bloqueado quedan excluidas. En HTTP se cuentan cuchillas con asociación explícita a fórmula. Las órdenes validadas o en proceso requieren además una captura de fórmula y evidencia compatible con el modo activo. Si las órdenes cubren el déficit, el `409` incluye `ordenId` y `ordenesId`. Si el stock ya alcanza el umbral, incluye el código del producto. Si Inventario no entrega un umbral válido, responde `503`.

En mock, el UUID `123e4567-e89b-42d3-a456-426614174000` tiene un plan simulado de cadena. En HTTP, una demanda pendiente devuelve `422` hasta disponer del tipo y las especificaciones autorizadas del producto, y de un `formulaId` aprobado si es cuchilla. Tras persistir, Fabricación intenta marcar la notificación como leída. Si falla, mantiene el `201` y registra el fallo en logs. El gerente puede usar el PATCH de lectura por separado. El mismo UUID nunca genera otra orden.

El cliente `NotificacionesClient.notificar(...)` envía condiciones urgentes mediante `POST /notificaciones` con el tipo `CONDICION_URGENTE`. Fabricación aún no tiene un disparador automático definido para llamar a ese cliente.

### Consumo, sincronización e históricos

- La validación calcula con `Decimal`, multiplica por las unidades de la orden y consolida por SKU antes de aplicar `ROUND_HALF_UP` a dos decimales. Por ejemplo, `0.335 × 3` da `1.01`. Rechaza totales inferiores a `0.01`, valores no finitos y fracciones de `und`. Los terceros se calculan por el total declarado. Las unidades de fórmula e Inventario deben coincidir.
- El plan normalizado se conserva en la captura de fórmula. El inicio comprueba su vigencia, el cierre lo utiliza y el detalle distingue materiales previstos de salidas confirmadas. Los históricos conservan su evidencia y sus referencias. Una captura histórica incompatible con la precisión vigente requiere conciliación.
- Inventario recibe cantidades como cadenas y fechas en formato `DD/MM/AAAA`. El ingreso HTTP admite hasta 30 días de antigüedad según la fecha de Bogotá. Las salidas se dividen en lotes de hasta 50 líneas.
- Un ingreso nuevo tiene una referencia `FI-` y cada lote de salida una `FS-`, seguidas de un UUID codificado en Base64 URL sin relleno. Tienen 25 caracteres y se persisten antes del envío. Un reintento apto conserva la referencia y el subconjunto pendiente de su lote.
- La concurrencia y la evidencia por movimiento impiden reenvíos locales duplicados. La referencia sirve para rastrear el movimiento. Inventario no garantiza idempotencia. Los resultados inciertos, incluidas escrituras con respuesta ambigua, requieren conciliación manual. No hay un endpoint de historial confirmado para recuperarlos.

### Limitaciones conocidas

- El ensamblaje de cadenas requiere confirmar los componentes y cantidades por modelo y la operación de Inventario para consumir cuchillas.
- El alta desde alertas en HTTP requiere un plan de fabricación autorizado. Registrar la atención y resolver la alerta son operaciones distintas de la lectura y quedan fuera de este flujo.
- Los movimientos inciertos se concilian manualmente. Inventario carece de idempotencia documentada y de un endpoint de historial confirmado para este fin.

## Pruebas y calidad

Instala las dependencias locales y ejecuta las comprobaciones:

```sh
python -m pip install -r requirements.txt
python -m pip install ruff mypy
python -m pytest --cov=app --cov-report=term-missing --cov-fail-under=80
python -m ruff check app tests
python -m mypy --disallow-untyped-defs app
git diff --check
```

Para incluir migraciones y concurrencia, define `FABRICACION_TEST_POSTGRES_URL` con una base **aislada de PostgreSQL 16.8**, por ejemplo `postgresql+psycopg://<usuario>:<clave>@127.0.0.1:<puerto>/fabricacion_test`. Las pruebas crean esquemas temporales en esa base. En CI PostgreSQL es obligatorio. **Última verificación local registrada: 678 pruebas aprobadas y 95,92 % de cobertura**, con integraciones HTTP simuladas y PostgreSQL local.

Antes de los últimos ajustes se completó con éxito el flujo de fabricación de cuchillas contra las APIs reales de Materiales e Inventario. La verificación automatizada anterior corresponde a respuestas HTTP simuladas y no revalida ese entorno real.

## CI/CD y despliegue

[GitHub Actions](.github/workflows/ci.yml) ejecuta Ruff, Mypy y Pytest con PostgreSQL 16.8, exige cobertura mínima del 80 % y construye la imagen. SonarCloud analiza el código para detectar problemas de calidad y seguridad. Los pushes a `main` esperan que se apruebe su Quality Gate antes de publicar la imagen en Docker Hub y habilitar el despliegue a EC2. En `develop` y en los PR admitidos, el análisis se ejecuta sin esperar el Quality Gate. CI requiere el secreto `CI_POSTGRES_PASSWORD`.

El [script de despliegue](.github/scripts/deploy-production.sh) descarga la imagen por SHA, bloquea la recreación manual con `DEPLOYMENT_READY` y **detiene la API anterior antes de migrar**. Luego ejecuta Alembic con la imagen candidata, inicia Uvicorn con un usuario sin privilegios y espera `/health`. Si la API queda saludable, persiste `IMAGE_TAG` y levanta el bloqueo en una sola escritura. El primer despliegue puede empezar sin esas variables en el `.env` del servidor porque el pipeline las proporciona a sus comandos.

Reserva una ventana de indisponibilidad. Si falla la migración, el arranque o el guardado del SHA, revisa el estado de Alembic y los logs del contenedor antes de repetir el despliegue con una imagen compatible. El bloqueo permanece activo y el script no hace downgrades automáticos. `/health` comprueba PostgreSQL. La disponibilidad de Materiales, Inventario y Notificaciones se verifica por separado.
