# Radar Empleo - imagen de produccion para el VPS (EasyPanel / Docker)
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1     PYTHONDONTWRITEBYTECODE=1     PIP_NO_CACHE_DIR=1     PIP_DISABLE_PIP_VERSION_CHECK=1     TZ=Europe/Madrid     RADAR_DATA=/app/data     RADAR_HOST=0.0.0.0     RADAR_PORT=8765

WORKDIR /app

# Dependencias fijadas desde el entorno local (requirements.lock)
COPY requirements.lock ./requirements.lock
RUN python -m pip install --upgrade pip &&     python -m pip install -r requirements.lock

# Solo codigo y assets; los datos NO van en la imagen
COPY radar ./radar

# El volumen se monta aqui: radar.db, backups/, models/, cv/, radar.log, *.yaml
RUN mkdir -p /app/data

EXPOSE 8765

HEALTHCHECK --interval=60s --timeout=10s --start-period=40s --retries=3   CMD python -c "import urllib.request as u; r=u.Request('http://127.0.0.1:8765/', headers={'Host':'localhost:8765'}); u.urlopen(r, timeout=8).read(1)" || exit 1

CMD ["python", "-m", "radar.web"]
