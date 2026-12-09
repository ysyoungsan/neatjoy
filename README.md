# NeatJoy Cleaning

NeatJoy Cleaning is a website-first residential bathroom-cleaning business for north-west Sydney. The software is designed to handle quotes, one-off and recurring bookings, payments, and customer updates, with exceptions sent to the owner for review.

See the [product and technical specification](docs/spec.md) for MVP scope, architecture, and open decisions.

## Repository layout

| Path | Purpose |
| --- | --- |
| `services/web/` | Next.js customer website and owner dashboard |
| `services/api/` | Flask API and webhook endpoints |
| `services/worker/` | Independent Python Worker for durable CrewAI workflows |
| `packages/backend_core/` | Shared Python business operations, contracts, and database access |
| `migrations/database/` | Alembic history for the application schema |
| `infra/local/` | [Local Docker Compose setup for NeatJoy and Supabase](infra/local/README.md) |
| `docs/` | Product and technical documentation |

The application is at the scaffold stage. See the [local setup guide](infra/local/README.md) to run and verify PostgreSQL, Storage, and Studio. See the [repository instructions](AGENTS.md) for development and verification conventions.
