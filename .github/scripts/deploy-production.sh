#!/usr/bin/env bash
set -Eeuo pipefail

if [[ ! "${IMAGE_TAG:-}" =~ ^[0-9a-f]{40}$ ]]; then
  echo "IMAGE_TAG debe ser el SHA completo del commit." >&2
  exit 1
fi

project_dir="$(realpath "$1")"
compose_source="$(realpath "$2")"
cd "$project_dir"

# Serializa tambien las ejecuciones directas de este script en el servidor.
exec 9>.deploy.lock
flock -x 9

candidate="$(mktemp "$project_dir/.compose-deploy.XXXXXX")"
trap 'rm -f -- "$candidate"' EXIT
install -m 644 -- "$compose_source" "$candidate"
compose=(docker compose --project-directory "$project_dir" --env-file .env -f "$candidate")

"${compose[@]}" config --quiet
"${compose[@]}" pull api

if ! "${compose[@]}" run --rm --no-deps api alembic upgrade head; then
  echo "Fallo la migracion. La API no fue recreada. Revisar Alembic antes de reintentar." >&2
  exit 1
fi

if ! "${compose[@]}" up -d --no-deps --no-build --wait --wait-timeout 90 api; then
  "${compose[@]}" ps api || true
  echo "La imagen no quedo saludable. La base puede estar migrada; revisar y corregir hacia adelante." >&2
  exit 1
fi

mv -f -- "$candidate" docker-compose.yml

# Relee el archivo despues de la prueba de salud y conserva las demas lineas byte a byte.
python3 - <<'PYTHON'
import os
import re
import stat
import tempfile
from pathlib import Path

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
        discard = bool(match and match[1] == b"IMAGE_TAG") or bool(
            re.fullmatch(rb"[ \t]*(?:export[ \t]+)?IMAGE_TAG[ \t]*(?:#[^\r\n]*)?\r?\n?", line)
        )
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
    raise SystemExit("No se pudo actualizar IMAGE_TAG: valor entre comillas sin cerrar en .env.")

updated = b"".join(lines)
if updated and not updated.endswith(b"\n"):
    updated += newline
updated = bom + updated + b"IMAGE_TAG=" + os.environ["IMAGE_TAG"].encode("ascii") + newline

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
echo "Despliegue saludable. SHA guardado: $IMAGE_TAG"
