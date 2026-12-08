# CUTIT – Módulo de Fabricación

Arquetipo básico basado en Python 3.11, FastAPI y PostgreSQL 16.

## Alcance

Implementa el flujo básico de registro, validación, inicio, consulta de fórmula, cierre y reintento de sincronización. Incluye listado paginado, detalle, healthcheck y recepción idempotente de callbacks firmados.

## Requisitos

- Docker y Docker Compose.
- Un archivo `.env` con los valores requeridos.
- Contratos reales de Materiales, Inventario y Notificaciones para conectar el modo HTTP.

## Ejecución local

1. Copia `.env.example` a `.env`.
2. Completa las variables obligatorias. Para Docker Compose también define `POSTGRES_DB`, `POSTGRES_USER` y `POSTGRES_PASSWORD`.
3. Levanta PostgreSQL con `docker compose up -d --wait db`, construye con `docker compose build api`, aplica el esquema con `docker compose run --rm --no-deps api alembic upgrade head` y arranca con `docker compose up -d --wait api`.
4. Consulta la documentación interactiva de FastAPI en `http://localhost:8000/docs`.
5. Token JWT: `docker compose exec api python -c "import os,jwt,time; print(jwt.encode({'sub':'usuario-prueba','role':'FABRICANTE','exp':int(time.time())+3600}, os.environ['JWT_SECRET'], algorithm=os.getenv('JWT_ALGORITHM','HS256')))"`

Los puertos y credenciales se configuran mediante variables de entorno; no se deben reutilizar los valores de ejemplo en producción.

## Ejecución de pruebas y validación de calidad

1. Ejecuta las pruebas automatizadas: `py -m pytest`.
2. Genera el reporte de cobertura: `py -m pytest --cov=app --cov-report=term-missing`.
3. Ejecuta el análisis estático con Ruff: `py -m ruff check app tests`.
4. Verifica los tipos con Mypy: `py -m mypy --disallow-untyped-defs app`.
5. Ejecutar todas las comprobaciones de cobertura, incluyendo el mínimo del 80 %: `py -m pytest --cov=app --cov-report=term-missing --cov-fail-under=80`

## Despliegue en AWS

El pipeline publica las imágenes tras las pruebas, la cobertura y el análisis de SonarCloud. Los pushes a `main` también deben aprobar el Quality Gate antes de publicar y desplegar en EC2. En `develop` y en los pull requests admitidos, SonarCloud analiza el código sin que el workflow espere el resultado del Quality Gate. El servidor usa el SHA para descargar la imagen, ejecutar `alembic upgrade head` y esperar a que la API responda en `/health`. Tras esa comprobación, el script persiste un solo `IMAGE_TAG` en el `.env` del servidor. Una recreación manual desde el directorio de despliegue usa ese SHA. Para desarrollo local, configura `IMAGE_TAG=latest` y `DEPLOYMENT_READY=1` como indica `.env.example`.

Antes de migrar, el script instala la configuración de Compose, deja `DEPLOYMENT_READY` vacía en el `.env` y detiene la API anterior. Reserva una ventana de indisponibilidad para la migración y el arranque. El primer despliegue puede empezar con un `.env` sin `IMAGE_TAG` ni `DEPLOYMENT_READY` porque el pipeline suministra ambos a sus comandos. Cuando `/health` confirma la conexión a PostgreSQL, el script guarda el SHA y levanta el bloqueo en una escritura atómica. La sonda solo comprueba la aplicación y la base local. Si la base no responde devuelve 503; la disponibilidad de Materiales, Inventario y Notificaciones se comprueba por separado.

Si una migración o el arranque falla, conserva el bloqueo, revisa la revisión de Alembic y reanuda el despliegue con un SHA compatible. El script no intenta un downgrade ni reactiva la versión anterior. Si el contenedor está saludable pero falla el guardado del SHA, el bloqueo impide que una recreación normal use la etiqueta anterior. Comprueba la imagen activa y el estado de la base antes de repetir el despliegue. La API se ejecuta con un usuario sin privilegios y Alembic es quien crea y actualiza el esquema.

Alembic se ejecuta con la imagen candidata mientras la API anterior sigue activa. Las migraciones deben ser compatibles con ambas versiones durante esa transición. Si falla la migración, la API no se recrea. Si falla el arranque, la salud o la escritura final, se mantiene el bloqueo y el último SHA confirmado. Usa `docker ps` y `docker logs` para diagnosticar el contenedor y vuelve a ejecutar el despliegue tras corregir el fallo. El pipeline no ejecuta downgrades ni arranca automáticamente una imagen anterior.

## Modo mock

`EXTERNAL_MODE=mock` habilita respuestas locales simplificadas para probar el flujo sin disponer de los servicios externos. El mock no representa los contratos reales ni simula faltantes de inventario.

## Modo HTTP

`EXTERNAL_MODE` admite exclusivamente `mock` y `http`. La validación y el inicio registran el modo utilizado. Las órdenes históricas conservan el modo desconocido. En HTTP, una orden Validada de origen desconocido o mock requiere revalidación antes de iniciar. Para una orden ya En Proceso o Cerrada de ese origen, el cierre o reintento con efectos reales queda bloqueado hasta conciliación. No se deduce el origen a partir de una fórmula o referencia histórica.

### Registro de cadenas

En `POST /fabricaciones`, declara `tipoProducto: Cadena` y envía el código de producto terminado confirmado por Inventario. El registro conserva las especificaciones técnicas y no consulta Materiales ni admite `formulaId`.

```json
{
  "tipoProducto": "Cadena",
  "referenciaProducto": "<codigo-PT-confirmado-de-la-cadena>",
  "cantidad": 2,
  "especificaciones": {"paso": "3/8", "calibre": "0.050"}
}
```

Las cadenas nuevas se pueden registrar, listar, consultar y modificar antes de producir. La consulta de fórmula devuelve 404 porque el ensamblaje no tiene fórmula propia. Validación, inicio, cierre y resincronización permanecen bloqueados con 409 hasta contar con la composición por modelo y una operación confirmada para consumir cuchillas. En HTTP el bloqueo incluye cadenas históricas; sus capturas y movimientos se conservan. En mock los escenarios históricos conservan su simulación previa. Registrar una cadena nueva en mock tampoco simula componentes ni completa su ensamblaje.

### Registro de cuchillas

En `POST /fabricaciones`, envía el código exacto del producto terminado de Inventario y el `formulaId` de Materiales. Fabricación comprueba el tipo de artículo y la aprobación de la fórmula. La combinación debe confirmarla quien registra la orden, porque los servicios no publican la correspondencia entre ambos identificadores. El tipo `Cuchilla` se declara al registrar.

```json
{
  "tipoProducto": "Cuchilla",
  "referenciaProducto": "PT-00002",
  "formulaId": "form-042",
  "cantidad": 2,
  "especificaciones": {"espesor": "2 mm"}
}
```

`form-042` es ilustrativo. Usa el identificador confirmado para el producto en tu entorno. La asociación queda fija en la orden y el detalle devuelve `formulaId`. El cierre consume el snapshot capturado al iniciar. Las órdenes anteriores mantienen `formulaId` nulo y conservan el flujo heredado. HU10 no cambia producto ni fórmula mediante PATCH. El flujo HTTP de HU09 sigue bloqueado mientras falte un plan de fabricación autorizado.

`EXTERNAL_MODE=http` utiliza las URLs configuradas:

- Materiales: para consultas heredadas de órdenes históricas sin asociación explícita, Fabricación busca con `GET /formulas?buscar=<referenciaProducto>` y lee todas las páginas. Al registrar, consultar, validar insumos o iniciar una orden, obtiene el detalle mediante `GET /formulas/{id}` con el `formulaId` de la búsqueda. El registro y el inicio requieren estado `APROBADA`. La matriz autoriza también `GET /formulas/aprobadas`, que el Swagger pagina con `pagina` y `tamanoPagina`, pero ese listado solo contiene aprobadas y no proporciona un vínculo producto–fórmula. El flujo conserva la búsqueda general y el detalle para distinguir fórmulas pendientes, rechazadas y ausentes. El detalle usa una versión entera y las unidades exactas `und`, `g`, `kg`, `mL`, `L` y `m`.
- Inventario: configura `INVENTARIO_BASE_URL` y `INVENTARIO_API_KEY`. Las llamadas HTTP envían `X-API-Key`. Consulta `GET /inventario/articulos/{codigo}` para verificar existencias, tipo de artículo y unidad de materias primas. Los SKU de los componentes aprobados por Materiales son los códigos de Inventario.
- Movimientos: `POST /inventario/ingresos/fabricacion` envía `codigo`, `cantidad`, `fecha` y `referenciaFabricacion`. `POST /inventario/salidas/fabricacion` envía `lineas` con código y cantidad, la misma fecha y referencia. Las cantidades son cadenas y la fecha externa usa DD/MM/AAAA. Las materias primas se calculan con `formula_snapshot` y la cantidad producida. Los terceros se descuentan por el total declarado, sin multiplicarlo por las unidades producidas.
- Notificaciones: se envía `POST {NOTIFICACIONES_BASE_URL}/notificaciones` con `X-API-Key`, `tipo=CONDICION_URGENTE`, `evento`, `codigoCondicion` y `descripcion`. El registro del callback se realiza con `PUT {NOTIFICACIONES_BASE_URL}/notificaciones/callbacks`; configure `FABRICACION_CALLBACK_URL` con la URL pública HTTPS que termina en `/notificaciones/callbacks`.
- HU_CSFAB_08: `GET /fabricaciones/notificaciones/stock-bajo` exige un JWT con rol `GERENTE_FABRICACION`. En HTTP consulta `GET /notificaciones/estado` con la API Key de rol `fabricacion`, el filtro fijo `tipo=STOCK_BAJO_PRODUCTO` y los filtros opcionales combinables `leida=true|false`, `desde` y `hasta` (UTC ISO 8601, inclusivos). Fabricación recorre todas las páginas y devuelve `{"items":[...]}` en orden ascendente de `stockActual / stockMinimo`, o `{"items":[]}` si no hay coincidencias. Si el rango es inválido devuelve 422. Si Notificaciones falla, incluida una API Key rechazada, o un umbral cero impide calcular la urgencia, devuelve 503. El módulo de Inventario emite las alertas y configura los umbrales. El modo mock ofrece el mismo contrato de consulta.
- HU_CSFAB_09: `POST /fabricaciones/desde-notificacion` recibe `{"notificacionId":"<uuid>"}` y exige un JWT con rol `GERENTE_FABRICACION`. Usa `GET /notificaciones/estado` con `X-API-Key`, filtro `tipo=STOCK_BAJO_PRODUCTO` y paginación `pagina`/`tamano`. Busca el UUID exacto en `items`. Si el filtro no encuentra el UUID, repite la consulta sin filtro para distinguir un tipo incorrecto de un UUID ausente.

Configura `NOTIFICACIONES_API_KEY` con la clave del rol `fabricacion`. El alta del callback es una operación explícita mediante `NotificacionesClient.registrar_callback()` con `FABRICACION_CALLBACK_URL`; el arranque de Fabricación no la ejecuta. Notificaciones muestra el secreto solo al darlo de alta. La operación lo deja disponible en el entorno del mismo proceso. Guárdalo en el gestor de secretos y configura `NOTIFICACIONES_CALLBACK_SECRET` en cada instancia receptora antes de operar. Para modificar un callback existente, el cliente exige que ese secreto ya esté configurado y conserva el secreto remoto. Mantén ambos secretos fuera del repositorio y de los logs.

El arquetipo no contiene actualmente una regla de negocio que determine cuándo una condición es urgente. El cliente `NotificacionesClient.notificar(...)` implementa el envío para que el servicio que detecte esa condición lo invoque; no se agregó un disparador basado en observaciones ni otro criterio inventado.

El callback comprueba `X-Signature` como HMAC-SHA256 hexadecimal sobre `X-Timestamp`, un punto (`.`) y el cuerpo HTTP original; compara el resultado en tiempo constante y rechaza timestamps a más de cinco minutos. `X-Notification-Id` debe coincidir con el UUID del JSON; los IDs recibidos se guardan para que reintentos no vuelvan a procesarse. El callback valida los datos de la notificación en el objeto `datos`, según el OpenAPI publicado por Notificaciones.

**HU_CSFAB_09 en Swagger.** Con `EXTERNAL_MODE=mock`, autoriza un JWT con rol `GERENTE_FABRICACION` y envía `{"notificacionId":"123e4567-e89b-42d3-a456-426614174000"}`. La alerta simulada del listado tiene `productoId=PT-00001`, nombre Cadena diamantada, stock actual 2 y mínimo 10. El plan local del escenario configura por separado la referencia `CAD-1`, tipo Cadena, cantidad 8, paso `3/8` y calibre `0.050`. Sin demanda ya cubierta, el resultado es 201 con el ID de la orden y estado `Registrada`. Otro intento con el mismo UUID devuelve 409 incluso si la orden ya se cerró. Aplica `alembic upgrade head` en bases existentes para guardar el UUID de origen. Los registros antiguos no tienen un UUID de origen que pueda reconstruirse.

**Bloqueo de HU_CSFAB_09 en HTTP.** El OpenAPI v0.6.0 entrega `productoId`, `nombre`, `stockActual` y `stockMinimo` como campos planos. Inventario permite comprobar que `productoId` identifica un artículo terminado. Fabricación no consulta Materiales sin saber si el producto es cadena o cuchilla. Los contratos no definen el tipo, la cantidad de la orden ni sus especificaciones técnicas. Un plan de cuchilla también debe identificar su fórmula aprobada. Hasta contar con una fuente autorizada para esos datos, el registro devuelve 422 y no crea una orden. Un UUID ausente del listado visible devuelve 404. La API v0.6.0 solo expone `leida` como dato y filtro. Hace falta un contrato de Notificaciones para cambiar la lectura y para registrar o consultar la atención si existe como operación separada. Fabricación conserva el UUID de origen para impedir duplicados. La creación de una orden no acredita reposición efectiva. Los eventos de resolución de stock requieren confirmación de Inventario según su propio flujo.

**Configuración de Materiales.** En modo HTTP configura `MATERIALES_BASE_URL` y `MATERIALES_API_KEY`. El cliente envía la clave mediante `X-API-Key`. La búsqueda encuentra coincidencias por código o nombre de fórmula y no expone una relación explícita con el producto. Si el equipo confirma que `nombre` de la fórmula contiene la referencia completa del producto, habilita `MATERIALES_NOMBRE_FORMULA_ES_REFERENCIA=true`. Fabricación exige un solo nombre exacto, sin distinguir mayúsculas, y vuelve a comprobar el nombre y el ID en el detalle. Si los nombres de las fórmulas no son referencias de producto, configura los pares confirmados en `MATERIALES_FORMULA_POR_REFERENCIA` como un objeto JSON de referencia a `formulaId`. Fabricación intenta la búsqueda y comprueba en el detalle el ID configurado, incluso si la búsqueda no encuentra la referencia o la rechaza con 400. Si la búsqueda arroja resultados pero el vínculo es ambiguo o la convención no está habilitada, devuelve 409. El modo mock funciona sin esta configuración.

**Verificación pendiente de HU_CSFAB_01.** El registro se ejecuta con el rol `FABRICANTE` y comprueba el estado en el detalle de la fórmula antes de guardar. El criterio 3 del backlog cita `GET /materiales/{id}`, cuyo contrato consulta insumos por `materialId`. En HTTP la referencia se valida mediante la relación producto-fórmula. Queda pendiente confirmar con el equipo de Materiales la fuente de esa relación y si existe un catálogo independiente de referencias de producto. Con una `MATERIALES_API_KEY` válida y referencias verificadas, se debe probar el listado y el detalle autenticados y comprobar que el POST devuelve 201 para una fórmula aprobada y 409, sin crear una orden, para las fórmulas pendientes o rechazadas. El OpenAPI público respondió 200 y las rutas consultadas sin clave devolvieron 401. Los insumos de terceros se guardan con su tipo y cantidad.


**Cierre y conciliación de HU_CSFAB_02.** El Fabricante envía `cantidadProducida` (entero igual a la cantidad de la orden) y `fechaCierre` (AAAA-MM-DD, no futura). El cierre registra la fecha declarada y una referencia persistente de hasta 30 caracteres. La orden queda `Cerrada` aunque la sincronización quede `No Sincronizado`. Aplica `alembic upgrade head` antes de usar este flujo sobre una base existente.

Para ingresos se acepta la referencia de producto si la ficha de Inventario la confirma como código de producto terminado. Si difiere, configura los pares confirmados en `INVENTARIO_PRODUCTO_POR_REFERENCIA`. Configura `INVENTARIO_TERCERO_POR_TIPO` con los pares confirmados de tipo declarado a código de artículo de terceros. Ambos valores son objetos JSON. Confirma esos pares con Inventario y la relación producto-fórmula con Materiales. Si falta un código verificable, el cierre permanece pendiente y la sincronización se puede reintentar tras corregirlo.

Fabricación calcula los totales con `Decimal`. Multiplica por las unidades de la orden y consolida por SKU antes de normalizar con `ROUND_HALF_UP` a dos decimales. Un total de `0.335 × 3` se envía como `1.01`; un total inferior a `0.01` o fraccionario en `und` se rechaza. La validación conserva el plan normalizado en la captura de la fórmula, incluido el total declarado de terceros. El inicio comprueba el plan y el cierre utiliza esa evidencia. Una captura histórica sin plan solo puede operar si sus cantidades originales se representan exactamente en Inventario. El detalle conserva las cantidades y evidencias históricas.

Para cierres nuevos, el ingreso usa `FI-<UUID en Base64 URL sin relleno>` y cada lote usa `FS-<UUID en Base64 URL sin relleno>`. Ambas referencias tienen 25 caracteres. Se guardan con la orden antes de enviar el movimiento. Un reintento autorizado conserva la referencia y se limita a las líneas del mismo lote que aún corresponden. Los reintentos históricos autorizados conservan su referencia original. Inventario puede registrar más de un movimiento con la misma referencia. Los movimientos inciertos siguen bloqueados hasta conciliación.

Fabricación guarda el ingreso y la salida por separado. Una actualización condicionada por la revisión de la orden persiste el intento y el lote exacto antes de cada POST. El bloqueo de la fila termina antes de llamar a Inventario. Un 201 de salida con `lineasRechazadas` vacía confirma todas las líneas. Si los rechazos se identifican con el formato numerado `Línea N:`, solo esas líneas y los lotes aún no enviados quedan pendientes. El historial de cada movimiento conserva lo enviado, las líneas confirmadas, los rechazos y los errores de transporte. El detalle puede devolver el nuevo valor `rechazado` en `estadoIngreso` o `estadoSalida`.

El reintento manual requiere un rol Fabricante, Gerente de Fabricación o Encargado de Ensamblaje, y una orden cerrada sin sincronizar. Se puede reintentar tras un rechazo explícito o un fallo de conexión previo al envío. Un resultado ambiguo, una interrupción tras reclamar un movimiento, un cambio de modo o un cierre histórico sin evidencia suficiente devuelven 503 y requieren conciliación. Un cierre histórico puede tener fecha y referencia aunque no se pueda establecer qué se envió. La referencia permite rastrear movimientos, e Inventario admite varias escrituras con esa misma referencia. La fecha declarada se conserva en cada reintento. Antes de un ingreso HTTP, Fabricación verifica la ventana de hoy a 30 días de antigüedad según la fecha de Bogotá. Si queda fuera, conserva el cierre local y registra el motivo sin enviar el ingreso. Este control no se aplica a una salida pendiente si el ingreso ya está confirmado. Inventario documenta 60 peticiones por minuto por consumidor. Ante un 429, Fabricación conserva el `Retry-After` en segundos cuando está presente. Una consulta rechazada puede volver a intentarse manualmente después del intervalo. Una escritura con 429 queda incierta hasta que Inventario acredite que no se ejecutó. No hay reintento automático. Confirma con Inventario la numeración y la presencia de una lista vacía en salidas completas, así como un mecanismo para consultar qué movimientos se aplicaron ante una respuesta incierta. También queda por acordar la conciliación de ingresos cuya fecha excede la ventana y el tratamiento de cantidades que requieren conversión o superan su precisión. Las escrituras se verifican con respuestas simuladas.

**Patent Sweep:** Fabricación no llama directamente a Patent Sweep ni añade endpoints para ese servicio. Materiales es responsable de solicitar la evaluación y recibir el dictamen; Fabricación consume el estado de la fórmula desde Materiales y rechaza el registro y el inicio con 409 si no es `APROBADA`.

Los nombres JSON documentados aquí para filtros, cantidades y campos se usan según el contrato disponible. Confirme con los equipos los esquemas OpenAPI exactos (incluidos nombres/capitalización, envoltura de las listas, componentes de fórmula, unidades y formato de `fecha`). El contrato del backlog de Notificaciones especifica los campos principales de los callbacks, pero no define la canonicalización de firma ni el TTL de `X-Timestamp`.

## Autenticación

La API espera un JWT firmado con `JWT_SECRET` y `JWT_ALGORITHM`. El token debe incluir `exp` numérico vigente, `sub` de texto no vacío y `role` con uno de estos valores:

- `FABRICANTE`
- `GERENTE_FABRICACION`
- `ENCARGADO_ENSAMBLAJE`

La emisión y renovación de tokens corresponde al proveedor central de identidad. Confirma con ese equipo si el servicio debe aceptar tokens con `aud` y qué valores de audiencia y emisor le corresponden. Proporciona las claves mediante el entorno o el gestor de secretos.

El claim `sub` identifica al usuario. Al registrar una orden, un `FABRICANTE` queda asignado automáticamente a ella mediante su `sub`; el campo `fabricante_id` del body no se utiliza para asignar identidades. Como no hay un servicio confiable para verificar otros fabricantes, las órdenes registradas por un `GERENTE_FABRICACION` quedan sin fabricante asignado. El gerente puede iniciar cualquier orden validada; un fabricante solo puede iniciar órdenes asignadas a su `sub`.

## Endpoints principales

- `POST /fabricaciones`
- `PATCH /fabricaciones/{id}`
- `POST /fabricaciones/{id}/validacion`
- `PATCH /fabricaciones/{id}/inicio`
- `GET /fabricaciones/{id}/formula`
- `POST /fabricaciones/{id}/cierre`
- `POST /fabricaciones/{id}/sincronizacion`
- `GET /fabricaciones?pagina=1&estado=&tipoProducto=&referenciaProducto=&fechaDesde=&fechaHasta=&modo=urgencia`
- `GET /fabricaciones/{id}?tipoInsumo=`
- `POST /fabricaciones/desde-notificacion` (requiere JWT con rol `GERENTE_FABRICACION`; cuerpo `{"notificacionId":"<uuid>"}`)
- `GET /fabricaciones/notificaciones/stock-bajo` (lista alertas por urgencia para Gerencia de Fabricación)
- `POST /notificaciones/callbacks` (recibe webhook firmado de Notificaciones)
- `GET /health`

El detalle conserva los campos anteriores y añade los nombres del backlog. `tipoInsumo` acepta `Motosierra` o `Kit complementario` y filtra solo los terceros declarados. `materialesPrevistos` se calcula con la fórmula guardada y la cantidad de la orden, si existe una captura completa. `materialesConsumidos` contiene solo las líneas de salida confirmadas que quedaron guardadas. Las cantidades se devuelven como cadenas decimales. La descripción y la unidad pueden ser nulas si la fórmula no permite identificarlas.

`movimientosInventario` muestra el modo guardado y el estado de ingreso y salida. En una salida incierta, el lote reclamado se distingue de las líneas aún pendientes. En cierres históricos sin registro detallado, las líneas antiguas se muestran en `lineasSinEvidencia`; un estado global Sincronizado no permite deducir qué insumos salieron. El detalle no consulta sistemas externos.

La modificación de órdenes acepta cantidad, especificaciones técnicas, insumos de terceros y observaciones. Las órdenes validadas regresan a Registrada si cambian datos que requieren revalidación; cambiar solo observaciones conserva el estado.

## Decisiones y limitaciones conocidas

- El cierre devuelve cantidad producida, fecha declarada y fecha de registro del servidor. Cierre y resincronización responden 404 para una orden inexistente, incluso si el identificador carece del formato habitual.
- La migración `20261204_merge_cierre` une el historial publicado de `develop` con el de Inventario. Conserva las cantidades ya registradas y recupera la cantidad producida de cierres de `develop` cuya referencia y fecha ya estaban guardadas.
- La fecha de negocio usa `UTC_OFFSET_HOURS` (por defecto `-5`).
- Las salidas con más de 50 líneas se dividen en lotes. Se registra cada lote antes de enviar el siguiente. Los cierres anteriores al registro de movimientos requieren conciliación cuando todavía están pendientes.
- Los insumos de terceros pueden indicar un código AT verificado por la ficha de Inventario o un tipo resuelto mediante `INVENTARIO_TERCERO_POR_TIPO`.
- Las pruebas de calidad exigen el 80 % de cobertura (`py -m pytest --cov=app --cov-report=term-missing --cov-fail-under=80`).

- No se envía una cabecera `Idempotency-Key`: el contrato disponible no la define.
- La consulta al tomar una orden de la cola queda pendiente de definir esa acción en el frontend o en un contrato de backend. La UI puede invocar el GET de fórmula existente en el evento que se acuerde. Validación e inicio ya consultan Materiales directamente.
- La validación suma el consumo de materias primas por SKU y multiplica por la cantidad de la orden. Para terceros verifica la cantidad total declarada. Solo consulta existencias. Si las unidades de Materiales e Inventario difieren, rechaza la validación; para convertirlas hace falta una regla documentada por ambos equipos. Si la fórmula aprobada cambió desde la validación, se requiere volver a validar antes de iniciar.
- El listado devuelve `items`, `pagina`, `tamano` y `total` en ambos modos. `page` se conserva como alias de `pagina`; los consumidores de la antigua lista plana deben leer `items`. Los filtros se combinan y las fechas AAAA-MM-DD abarcan días completos de la zona de negocio. Si se indican ambos parámetros de página, deben coincidir.
- `modo=urgencia` pagina después de ordenar las órdenes Registradas y Validadas por existencias del producto terminado. Usa un código confirmado en `GET /inventario/articulos/{codigo}`: si la referencia de Fabricación no es ese código, configura su mapeo en `INVENTARIO_PRODUCTO_POR_REFERENCIA`. Cuando no se puede verificar un producto, la consulta por urgencia devuelve 503. En mock las existencias son uniformes; en ambos modos los empates se ordenan por fecha de registro descendente.
- La integración real debe validarse contra los OpenAPI de los tres servicios.
- El bootstrap crea tablas automáticamente para facilitar la ejecución inicial. En entornos administrados se deben ejecutar migraciones Alembic; la migración `20261130_ensure_fabricaciones_table` crea la tabla principal si aún no existe.
- Los callbacks HTTPS deben terminar en una infraestructura TLS confiable; la API Key es una autenticación básica y debe rotarse.
- Este arquetipo no afirma cumplir 85%/100% de cobertura todavía. Ejecuta `pytest --cov=app --cov-report=term-missing` y amplía las pruebas hasta alcanzar los umbrales requeridos.
