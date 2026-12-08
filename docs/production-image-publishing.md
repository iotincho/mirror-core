# Publicación de imágenes de producción

El workflow `Publish production image` se ejecuta únicamente cuando un pull request
queda mergeado en `main`. Construye `Dockerfile.prod`, publica la imagen en Docker
Hub y crea un tag Git apuntando al commit de merge.

Antes de publicar, el build importa los entrypoints de API, administración,
worker, dispatcher y mantenimiento, comprueba revisiones Alembic y el nombre de
la tarea `processing.execute`. También ejecuta `GET /health` en la API pública por
ASGI y exige HTTP 200. Estos chequeos se ejecutan sin servicios externos y deben
pasar para publicar la imagen.

El backend fija `opentelemetry-api==1.45.3` porque FastAPI 0.165.1 llama a
`get_logger()` con argumentos posicionales que OpenTelemetry 1.46 ya exige por
nombre. Al actualizar la restricción, verificar primero el chequeo HTTP con
las versiones que instalará la imagen.

## Configuración requerida

En GitHub, abrir **Settings → Secrets and variables → Actions** y definir:

| Tipo | Nombre | Valor |
| --- | --- | --- |
| Variable | `DOCKERHUB_IMAGE` | Repositorio completo, por ejemplo `iotincho/el-espejo-core` |
| Secret | `DOCKERHUB_USERNAME` | Usuario de Docker Hub que posee o puede publicar en el repositorio |
| Secret | `DOCKERHUB_TOKEN` | Access token de Docker Hub con permiso de lectura y escritura |

El token reemplaza la contraseña de Docker Hub y no debe guardarse como variable ni
en el repositorio.

## Versionado

Las imágenes se publican con un tag inmutable `YYYY.MM.DD-NNN`, por ejemplo
`2026.10.02-001`, y el mismo tag se crea en Git. También se actualiza `latest` como
referencia de conveniencia. Un despliegue de producción debe indicar siempre el tag
versionado, nunca `latest`.

El workflow también incorpora ese tag en `SENTRY_RELEASE=mirror-core@<tag>` al
construir la imagen. Ver [Sentry](sentry.md) para la configuración del despliegue.

La PWA se publica como estáticos compilados. El runtime que la despliegue debe
enrutar `/api/*` al backend: la imagen de la PWA no contiene ni conoce las
credenciales del backend.
