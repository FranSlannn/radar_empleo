# Radar de Empleo

Herramienta personal que agrega ofertas de empleo de múltiples portales y tablones de empresas, las deduplica, puntúa su encaje con un perfil configurable (reglas + IA opcional) y avisa por Telegram solo de las que superan un umbral. Incluye panel web para revisar ofertas, gestionar el perfil y seguir candidaturas.

## Qué hace

- **Fuentes:** portales remotos e internacionales, portales españoles y ATS de empresas (Greenhouse, Lever, Ashby, Workable, SmartRecruiters, Personio, Workday, SuccessFactors, Teamtailor…), configurables en `companies.yaml`.
- **Filtrado:** elegibilidad por ubicación/modalidad, salario mínimo, exclusiones por título y empresas silenciadas.
- **Scoring:** reglas deterministas sobre título, skills, seniority y salario; scoring con IA opcional (Anthropic o Gemini) con presupuesto mensual y revisión ciega de las ofertas a punto de alertar.
- **Alertas:** Telegram solo para ofertas con score alto; bot de comandos para consultar estado.
- **Panel web:** tablero de ofertas, ficha de detalle, gestión de fuentes y perfil, pipeline de candidaturas.

## Puesta en marcha

```bash
cp .env.example .env            # rellena tus claves
cp profile.example.yaml profile.yaml
cp companies.example.yaml companies.yaml
docker build -t radar-empleo .
docker run -d --env-file .env -v "$PWD/data:/app/data" -p 8765:8765 radar-empleo
```

Los datos (SQLite, `profile.yaml`, `companies.yaml`, CVs) viven en el directorio de datos (`RADAR_DATA`), nunca en la imagen ni en el repo.

## Configuración

- `.env`: tokens y claves (ver `.env.example`).
- `profile.yaml`: keywords, skills, zonas aceptadas, salario mínimo, umbrales.
- `companies.yaml`: tablones de empresas a consultar directamente.

## Stack

Python 3.12 · SQLite · FastAPI/Jinja2 · httpx · Docker. Sin servicios externos obligatorios: la IA y Telegram son opcionales.
