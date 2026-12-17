# AGENTS.md — Gestión de Viajes DAFREQ


## 1. Protocolo de Ahorro de Tokens (Estricto)

• No leer AI_CONTEXT.md ni Docs/ por defecto. Consúltalos solo si la tarea exige validar una regla de negocio compleja o desconocida.
• Lectura quirúrgica: Lee únicamente los archivos del dominio afectado (ej. si la tarea es de frontend, no leas backend/).
• Edición mínima: Entrega y aplica solo los cambios puntuales solicitados. No reescribas archivos completos ni hagas refactorizaciones no pedidas.
• Sin comandos automáticos: No ejecutes docker, npm run build ni pytest a menos que se te pida explícitamente validar el cambio.

## 2. Stack y Arquitectura

• Backend (backend/app/): Python, FastAPI, SQLAlchemy, Pydantic, PostgreSQL 16 (Psycopg). Flujo estricto: api/ → crud/ → models/. Esquema gestionado al arranque (sin migraciones). Errores vía HTTPException.
• Frontend (frontend/src/): Next.js 15 (App Router), React 19, TypeScript estricto, Tailwind CSS 3, Leaflet. Peticiones centralizadas en services/api-client.ts. Errores vía ApiError. Alias interno: @/.
• Archivos base: backend/app/bootstrap/app_factory.py, backend/app/bootstrap/routers.py, backend/app/crud/crud_viajes.py, frontend/src/services/api-client.ts.

## 3. Convenciones y Restricciones

• Nomenclatura: Dominios en español. Estados y roles en UPPER_CASE. Python en snake_case (clases PascalCase). TypeScript en camelCase (componentes/tipos PascalCase, archivos kebab-case).
• Frontend SSR: Usa "use client" solo si es indispensable. Aísla Leaflet y APIs del navegador del renderizado SSR. Prohibido usar any.
• Prohibiciones: No alterar tablas/columnas de BD, roles, permisos, dependencias (requirements.txt / package.json) ni realizar commits sin autorización expresa.

## 4. Exclusiones de Contexto (Ignorar siempre)

**/node_modules/**, **/.next/**, **/dist/**, **/build/**, **/.venv/**, **/venv/**, **/__pycache__/**, **/.pytest_cache/**, **/.git/**, **/coverage/**, **/*.pyc, **/*.log, **/*.dump, **/package-lock.json, **/*.tsbuildinfo, Docs/**, .env (usar .env.example).