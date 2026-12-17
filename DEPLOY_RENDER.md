# Deploy en Render

## Servicio

Crear un **Web Service** desde el repo del proyecto usando el archivo `render.yaml`.

Render debe ejecutar:

- Build command: `cd backend && pip install --upgrade pip && pip install --no-cache-dir --force-reinstall -r requirements.txt`
- Start command: `cd backend && uvicorn main:app --host 0.0.0.0 --port $PORT`
- Health check: `/api/health`

## Variables obligatorias

Configurar en Render:

- `MONGO_URI`: string de conexion a MongoDB Atlas.
- `MONGO_DB`: `Life_Projects` o la base que quieras usar.
- `OPENAI_API_KEY`: clave de OpenAI para las funciones IA.
- `APP_BASE_URL`: URL final de Render, por ejemplo `https://qa-doc-analyzer.onrender.com`.
- `BOOTSTRAP_ADMIN_PASSWORD`: password inicial del usuario lider si la coleccion `Users` esta vacia.
- `BOOTSTRAP_ADMIN_EMAIL`: email del usuario lider inicial.

## Variables opcionales para mails

- `SMTP_HOST`
- `SMTP_PORT`
- `SMTP_USER`
- `SMTP_PASSWORD`
- `SMTP_FROM`
- `SMTP_TLS`

## Perfiles de IA

Con GPT-5.4 cada operación toma sus parámetros de la sección `metadata` de su
`SKILL.md`. La temperatura solo se envía si el esfuerzo es `none`. Las llamadas
sin skill y las de otros modelos GPT-5 conservan `OPENAI_REASONING_EFFORT` como
valor general. No hace falta cambiar las variables de entorno del servicio.

El chat SQL eleva el esfuerzo para varias tablas candidatas o al corregir una
consulta inválida. SQL para automatizaciones lo eleva si el lote requiere una
regla funcional. No se agregan llamadas para decidir el perfil ni se modifican
los límites de tokens. Un cambio en los perfiles requiere reiniciar el servicio
y se refleja en `skills_revision` de `/api/health`. El registro `ai_usage` permite
comparar esfuerzo y consumo sin incluir los documentos o las respuestas.

## Seguridad de archivos

Las cargas de archivos de la API se revisan en el servidor antes de procesar el lote.
Si falla un archivo, se interrumpe el envío entero. La respuesta indica el motivo y, en
envíos múltiples, la posición del archivo. No se ejecutan macros ni se siguen enlaces.

- **Bloqueo de seguridad**: se detectó un riesgo concreto, por ejemplo un ejecutable,
  macros de Office, un control ActiveX, una acción de lanzamiento en PDF o una
  orden DDE. No significa necesariamente que el archivo esté infectado.
- **Carga rechazada**: formato incompatible, contenido ilegible o protegido, límites
  de tamaño o imposibilidad de completar la revisión. No se marca como amenaza.

El registro de auditoría conserva la operación, el perfil declarado, la fecha, el
estado y los motivos por posición y extensión. No guarda nombres ni contenidos de
los archivos rechazados. El análisis estático no garantiza detectar todo el malware.

Opcional: para sumar un antivirus local, configurar `QA_CLAMD_SOCKET` con la ruta
del socket Unix de un servicio clamd ya instalado, actualizado y accesible desde
el proceso de la API. Ajustar los límites del motor a las cargas admitidas (incluidos
videos de hasta 120 MB). No configurar la variable en un servicio sin clamd: si
está definida y el motor no responde, la API devuelve 503 y no procesa el archivo.
No se envían muestras a servicios externos de análisis.

## Notas

- Render ya incluye `ffmpeg` en el runtime nativo, por eso el modo video de Playwright puede extraer frames sin Docker.
- El filesystem de Render es efimero si no se agrega un disco persistente. MongoDB conserva usuarios, tareas y registros, pero archivos guardados en `backend/data` pueden perderse en redeploys o reinicios.
- Si el equipo necesita conservar descargas generadas, adjuntos o videos por mucho tiempo, agregar un disco persistente en Render o mover esos archivos a almacenamiento externo.
