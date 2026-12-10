# Radar de Empleo

[![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Docker](https://img.shields.io/badge/Docker-ready-2496ED?logo=docker&logoColor=white)](https://www.docker.com/)
[![SQLite](https://img.shields.io/badge/SQLite-embedded-003B57?logo=sqlite&logoColor=white)](https://www.sqlite.org/)
[![Telegram](https://img.shields.io/badge/Telegram-alerts-26A5E4?logo=telegram&logoColor=white)](https://telegram.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

**Radar de Empleo** es una aplicación personal de automatización que recopila ofertas desde múltiples portales y sistemas ATS, elimina duplicados, calcula su encaje con un perfil configurable y envía alertas solo cuando una oportunidad merece atención.

El proyecto combina scraping e integración con APIs, reglas deterministas, scoring asistido por IA opcional, persistencia SQLite, un panel web y notificaciones por Telegram. Está pensado para ejecutarse como servicio ligero en Docker, por ejemplo en un VPS o en un homelab.

![Panel demo de Radar de Empleo](docs/screenshots/panel-demo.svg)

> La imagen es una ilustración generada para documentación con empresas, cifras y ofertas ficticias. Reproduce el lenguaje visual del panel sin exponer datos reales.

## Qué hace

- **Recolecta ofertas** desde portales de empleo y tablones ATS de empresas, con fuentes configurables.
- **Descubre empresas automáticamente** con la semilla [remote-es/remotes](https://github.com/remote-es/remotes): extrae los tablones ATS de las empresas que contratan 100 % remoto con contrato laboral español y los sondea junto a los configurados a mano.
- **Normaliza y deduplica** anuncios repetidos entre plataformas.
- **Filtra por elegibilidad**: modalidad, ubicación, salario, seniority, exclusiones y empresas silenciadas.
- **Puntúa el encaje** mediante reglas transparentes sobre título, habilidades, experiencia y condiciones.
- **Refina con IA opcional** las ofertas cercanas al umbral de alerta, con control de presupuesto.
- **Avisa por Telegram** solo de oportunidades con puntuación alta.
- **Permite revisar y gestionar** ofertas, fuentes, perfil y estado de candidaturas desde un panel web.
- **Guarda el estado localmente** en SQLite y en archivos de configuración fuera de la imagen Docker.

## Arquitectura

```mermaid
flowchart LR
    A[Portales y ATS] --> B[Recolectores]
    B --> C[Normalización]
    C --> D[Deduplicación]
    D --> E[Filtros de elegibilidad]
    E --> F[Scoring por reglas]
    F --> G{¿Cerca del umbral?}
    G -- Sí --> H[Revisión IA opcional]
    G -- No --> I[(SQLite)]
    H --> I
    I --> J[Panel web]
    I --> K{Score alto}
    K -- Sí --> L[Alerta Telegram]
    K -- No --> M[Sin aviso]
```

### Componentes principales

| Componente | Responsabilidad |
| --- | --- |
| `radar/sources*.py` | Integración con portales y ATS |
| `radar/crawler.py` | Coordinación de recolección |
| `radar/filters.py` | Elegibilidad y exclusiones |
| `radar/matching.py` | Scoring determinista |
| `radar/ai.py` | Evaluación opcional con IA |
| `radar/db.py` | Persistencia SQLite y deduplicación |
| `radar/web.py` | Panel web FastAPI/Jinja2 |
| `radar/telegram.py`, `radar/bot.py` | Alertas y comandos de Telegram |
| `radar/templates/`, `radar/static/` | Interfaz web |

### Fuentes

| Tipo | Fuentes |
| --- | --- |
| Portales y agregadores | LinkedIn, Indeed, Glassdoor, InfoJobs, Tecnoempleo, Himalayas, Ticjob, Manfred, Hacker News («Who is hiring?») |
| Remoto internacional | [We Work Remotely](https://weworkremotely.com/) (RSS por categoría), [Working Nomads](https://www.workingnomads.com/) (API JSON), [Remote OK](https://remoteok.com/) (API JSON), [Remotive](https://remotive.com/) (API JSON), Jobicy |
| Tablones ATS de empresas | Greenhouse, Lever, Ashby, Workable, SmartRecruiters, Personio, Teamtailor, Workday, SAP SuccessFactors y la API pública de Amazon |
| Semilla automática | [remote-es/remotes](https://github.com/remote-es/remotes): empresas que contratan remoto con contrato español; sus tablones ATS se descubren y fusionan con `companies.yaml` una vez al día (desactivable con `remote_es_seed: false`) |

## Stack

- **Lenguaje:** Python 3.12
- **Backend:** FastAPI y Jinja2
- **Datos:** SQLite
- **HTTP:** httpx
- **Configuración:** YAML y variables de entorno
- **Notificaciones:** Telegram Bot API
- **IA opcional:** Anthropic o Gemini
- **Despliegue:** Docker

## Puesta en marcha

### 1. Preparar la configuración

```bash
cp .env.example .env
cp profile.example.yaml profile.yaml
cp companies.example.yaml companies.yaml
```

Edita `.env` con tus credenciales y ajusta `profile.yaml` y `companies.yaml` a tus criterios. Los ejemplos incluidos son genéricos.

### 2. Construir y ejecutar con Docker

```bash
docker build -t radar-empleo .
docker run -d \
  --name radar-empleo \
  --env-file .env \
  -v "$PWD/data:/app/data" \
  -p 8765:8765 \
  radar-empleo
```

Después abre `http://localhost:8765`.

### 3. Ejecutar en desarrollo

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.lock
.venv/bin/python -m radar.main
```

Consulta `.env.example` para conocer las variables disponibles. La IA y Telegram son opcionales: el scoring por reglas y el panel pueden funcionar sin servicios externos.

## Configuración

| Archivo | Uso |
| --- | --- |
| `.env` | Tokens, claves y ajustes de ejecución |
| `profile.yaml` | Habilidades, zonas aceptadas, salario mínimo y umbrales |
| `companies.yaml` | Empresas y tablones ATS a consultar |
| `data/` | Base SQLite, CVs y estado persistente |

Los datos personales y secretos no deben versionarse. El repositorio incluye ejemplos seguros y `.gitignore` para mantener fuera la configuración real.

## Estructura del repositorio

```text
.
├── radar/
│   ├── ai.py
│   ├── bot.py
│   ├── crawler.py
│   ├── db.py
│   ├── filters.py
│   ├── matching.py
│   ├── sources.py
│   ├── sources_es.py
│   ├── static/
│   ├── templates/
│   ├── telegram.py
│   └── web.py
├── docs/screenshots/
├── companies.example.yaml
├── profile.example.yaml
├── .env.example
├── Dockerfile
└── requirements.lock
```

## Qué demuestra este proyecto

- Integración con múltiples fuentes heterogéneas y sistemas ATS.
- Diseño de pipelines de datos: extracción, normalización, deduplicación, filtrado y scoring.
- Automatización útil con reglas explicables y uso prudente de IA.
- Desarrollo de una aplicación web completa con persistencia local.
- Operación como servicio en Docker, apto para VPS y homelab.
- Gestión segura de secretos mediante variables de entorno y configuración externa.

## Seguridad y privacidad

- No incluye credenciales ni perfiles reales.
- Las claves se cargan desde variables de entorno.
- La base de datos y los CVs viven fuera de la imagen y del repositorio.
- Las alertas solo se envían a los destinos configurados por la persona usuaria.

## Licencia

Distribuido bajo licencia [MIT](LICENSE).
