#!/usr/bin/env bash
set -Eeuo pipefail

if [[ ! "${IMAGE_TAG:-}" =~ ^[0-9a-f]{40}$ ]]; then
  echo "IMAGE_TAG debe ser el SHA completo del commit." >&2
  exit 1
fi

persist_deployment_state() {
  python3 - "$1" <<'PYTHON'
import os
import re
import stat
import sys
import tempfile
from pathlib import Path

ready = sys.argv[1] == "confirm"
updates = {b"DEPLOYMENT_READY": b"1" if ready else b""}
if ready:
    updates[b"IMAGE_TAG"] = os.environ["IMAGE_TAG"].encode("ascii")

path = Path(".env").resolve(strict=True)
metadata = path.stat()
content = path.read_bytes()
bom = b"\xef\xbb\xbf" if content.startswith(b"\xef\xbb\xbf") else b""
newline = b"\r\n" if b"\r\n" in content else b"\n"
assignment = re.compile(rb"^[ \t]*(?:export[ \t]+)?([^ \t#:=]+)[ \t]*[:=][ \t]*(.*)")
lines = []
quote = None
discard = False
for line in content[len(bom):].splitlines(keepends=True):
    if quote is None:
        match = assignment.match(line)
        bare_key = re.fullmatch(
            rb"[ \t]*(?:export[ \t]+)?([^ \t#:=\r\n]+)[ \t]*(?:#[^\r\n]*)?\r?\n?", line
        )
        key = match[1] if match else bare_key[1] if bare_key else None
        discard = key in updates
        value = match[2] if match else b""
        if value[:1] in (b"'", b'"'):
            quote, value = value[:1], value[1:]
    else:
        value = line
    if quote is not None and re.match(rb"(?:\\.|[^\\" + quote + rb"])*" + quote, value):
        quote = None
    if not discard:
        lines.append(line)

if quote is not None:
    raise SystemExit("No se pudo actualizar el estado del despliegue: valor entre comillas sin cerrar en .env.")

updated = b"".join(lines)
if updated and not updated.endswith(b"\n"):
    updated += newline
updated = bom + updated + b"".join(key + b"=" + value + newline for key, value in updates.items())

fd, temporary = tempfile.mkstemp(prefix=".env-deploy.", dir=path.parent)
try:
    with os.fdopen(fd, "wb") as stream:
        owner = os.fstat(stream.fileno())
        if (owner.st_uid, owner.st_gid) != (metadata.st_uid, metadata.st_gid):
            os.fchown(stream.fileno(), metadata.st_uid, metadata.st_gid)
        os.fchmod(stream.fileno(), stat.S_IMODE(metadata.st_mode))
        stream.write(updated)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
finally:
    Path(temporary).unlink(missing_ok=True)
PYTHON
}

project_dir="$(realpath "$1")"
compose_source="$(realpath "$2")"
cd "$project_dir"

# Serializa tambien las ejecuciones directas de este script en el servidor.
exec 9>.deploy.lock
flock -x 9

candidate="$(mktemp "$project_dir/.compose-deploy.XXXXXX")"
trap 'rm -f -- "$candidate"' EXIT
install -m 644 -- "$compose_source" "$candidate"
export DEPLOYMENT_READY=1
compose=(docker compose --project-directory "$project_dir" --env-file .env -f "$candidate")

"${compose[@]}" config --quiet
"${compose[@]}" pull api

# Instala la configuracion que exige la marca antes de tocar la base de datos.
mv -fT -- "$candidate" docker-compose.yml
persist_deployment_state block
compose=(docker compose --project-directory "$project_dir" --env-file .env -f docker-compose.yml)

# Evita que una API de la version anterior escriba mientras cambia el esquema.
if ! "${compose[@]}" stop api; then
  echo "No se pudo detener la API anterior. No se ejecuto Alembic y el bloqueo sigue activo." >&2
  exit 1
fi

if ! "${compose[@]}" run --rm --no-deps api alembic upgrade head; then
  echo "Fallo la migracion. No se recreo la API y el bloqueo sigue activo." >&2
  exit 1
fi

if ! "${compose[@]}" up -d --no-deps --no-build --wait --wait-timeout 90 api; then
  "${compose[@]}" ps api || true
  "${compose[@]}" stop api || true
  echo "La imagen no quedo saludable. El bloqueo sigue activo; revisar el despliegue." >&2
  exit 1
fi

# Confirma el SHA y desbloquea las recreaciones con una sola escritura atomica.
if ! persist_deployment_state confirm; then
  echo "La API respondio a /health, pero fallo la confirmacion. El bloqueo sigue activo." >&2
  exit 1
fi
echo "Despliegue saludable. SHA guardado: $IMAGE_TAG"
