# NeatJoy Cleaning — Product & Technical Specification

**Document version:** 0.7\
**Date:** 10 December 2026\
**Status:** Consolidated design baseline and proposed MVP scope; not a final database migration or production implementation.  
**Website:** `neatjoycleaning.com.au`

## 1. Purpose and how to use this specification

NeatJoy Cleaning is an AI-powered residential cleaning business. The owner performs the physical cleaning; software manages routine customer communication, assessment, quotes, appointments, payments and follow-up. Uncertain, sensitive or exceptional decisions are referred to the owner. The ambition is to automate approximately 99% of administrative operations, not to replace the cleaner or remove human accountability.

Start with specialised bathroom cleaning in north-west Sydney, NSW. Establish a profitable, reliable local service before expanding to general house cleaning, move-in/move-out cleaning or a separate software product for other cleaning businesses.

This specification is the common reference for website, database, backend, Worker and business-process discussions. It consolidates the earlier design rather than replacing it.

**Decision labels used in this document:**

- **Agreed:** an architectural or relationship decision from our discussions. Preserve it unless a change is discussed and accepted.
- **MVP:** a proposed essential feature for a useful first release, including basic recurring service management. The scope prioritisation is new to this specification; it is not a claim that every business rule is already agreed.
- **Proposed:** an implementation suggestion or illustrative example that still needs review.
- **Open:** a decision to make before the affected feature is released.
- **Expansion:** useful later, but not required for the initial launch.

### 1.1 Source and precedence

1. `NeatJoy_Cleaning_Master_Architecture_v0.7.pdf` (6 December 2026, 31 pages) — reviewed for State, Workflow, context, outputs, execution, transitions and the technology stack.
2. Subsequent database and recurring-service discussions (7 December 2026, including the v0.9 entity baseline and v1.2 relationship decisions) — extend and, where necessary, supersede the earlier PDF's business model. These discussions add Complaint, Feedback, RecurringService and RecurringServiceRevision.
3. Earlier NeatJoy / Basin & Beam business-planning discussions — business scope, service packages and automation goals. Basin & Beam was a temporary name and must not be used as the current brand.
4. Technology-stack table supplied by the owner (8 December 2026) — adds the development, validation, database-access, migration and testing choices in section 4.1. The supplied table is from Confoli; NeatJoy-specific boundaries are adapted below. Confoli-specific collection, retrieval, inference-selection and account-spending rules do not automatically apply to NeatJoy.
5. Subsequent conversational AI discussions (8 December 2026) — select ElevenAgents in Custom mode for future text and voice conversations, with OpenAI as the intended conversational LLM provider and NeatJoy-controlled knowledge retrieval when needed.
6. MyCleaning decision (10 December 2026) — adds the customer portal and sign-in requirements described in section 10.
7. Joy customer interface clarification — establishes website chat as the MVP entry point for customer access, quotes, booking and service management. Section 10 describes how Joy and MyCleaning work together.
8. Worker redesign — Section 6 describes immutable State versions. Sections 9.1 and 9.4 cover resumption. Section 9.5 records the simplified recovery design and database review before the Worker refactor.

The later v1.2 PDF itself was not accessible for direct inspection in this channel. Its relationship decisions are incorporated from the retrieved discussion summaries. Exact final columns and any relationship details not established by those summaries remain provisional. If the original newer ER diagram is available, reconcile it before freezing the physical schema.

## 2. Product scope

### 2.1 Essential MVP features

| ID | Feature | Minimum behaviour / acceptance requirement |
| --- | --- | --- |
| MVP-01 | Public website | Explain services, inclusions, exclusions, indicative prices, service area, contact method and customer policies. Works on mobile and desktop. |
| MVP-02 | Customer and property | Capture customer contact details and an authorised service address; support multiple addresses and shared properties through CustomerProperty. |
| MVP-03 | Cleaning request and assessment | Accept a one-off or recurring bathroom-cleaning request through Joy chat. Collect room count, service type, condition, access details, preferred times and optional photos. Ask for missing information or route exceptions to the owner. |
| MVP-04 | Quotes and acceptance | Calculate a quote from versioned pricing rules; show exact scope and total; issue revisions when needed. Record customer acceptance of the exact offer. Obtain owner approval when required. |
| MVP-05 | Appointment scheduling | Check service area, availability, duration and travel buffers; create a hold if required by policy; confirm a valid appointment. Prevent overlapping bookings for the same cleaner. |
| MVP-06 | Payments | Use hosted payment collection with verified provider callbacks. Show payment status and receipts. Handle duplicate callbacks, failures and approved refund operations. Final payment timing remains open. |
| MVP-07 | Recurring services | Create an ongoing service arrangement with accepted, effective-dated terms; generate individual appointments automatically; prevent duplicates; support weekly, fortnightly and monthly schedules, subject to agreed calendar rules. |
| MVP-08 | Manage existing bookings | Let customers use Joy to request rescheduling or cancellation of a one-off appointment, one recurring occurrence or the recurring arrangement. Support pause/resume and changes effective from an agreed date. Confirm changes only after the required checks and approvals. |
| MVP-09 | Customer communications | Send quote and appointment confirmations, appointment reminders, change/cancellation messages, receipts and completion/feedback requests. At least one reliable channel (proposed: email). |
| MVP-10 | Service delivery | Owner views today's appointments and access notes, records start/completion, actual duration and any issue; optional before/after evidence. Cleaning takes place in person. |
| MVP-11 | Exceptions, complaints and feedback | Owner reviews pending approvals, unanswered questions, failed work, scheduling/payment conflicts and complaints. Record and resolve refund requests; collect customer feedback. |
| MVP-12 | Durable workflow execution | Ticket, State, Job, Workflow, JobAttempt, StepRun and JobOutput work together. Recover from interruption without repeating completed side effects. |
| MVP-13 | Owner dashboard | View calendar, upcoming/recurring visits, customer details, quotes, payments, outstanding actions, execution history and service completion. Provide basic revenue, duration and rebooking summaries. |
| MVP-14 | Security and operational readiness | Protect customer data and photos, verify external events, enforce access rules, maintain backups and logs, and complete the launch checks in section 12. |
| MVP-15 | MyCleaning | Start passwordless email sign-in in Joy and link the verified session to `Customer.id`. Show quotes, upcoming appointments, recurring services, payment status and receipts in MyCleaning. Open Joy with the relevant record when a customer starts an action. |

**MVP boundary:** website-first customer interaction, one cleaner, one operating business and a small set of supported workflows. AI assistance can be introduced safely behind owner review; an advanced photo-assessment agent, voice agent and fully autonomous exception resolution are not launch blockers. Recurring appointments are essential to the proposed MVP, but their scheduler details must be agreed and tested before recurring bookings are enabled.

### 2.2 Features for expansion

| Feature | Intended direction |
| --- | --- |
| General house cleaning | Add service packages and pricing/scope rules without changing the core execution model. |
| Move-in/move-out cleaning | Larger service scopes, inspection, multi-room estimates and exceptional quotes. |
| ElevenAgents conversational AI | Extend Joy with ElevenAgents in Custom mode and an OpenAI conversational LLM (model TBD) for natural-language enquiries, bookings, cancellations, changes and FAQ support. Reuse the same authenticated Flask API and approved business rules. |
| Knowledge retrieval | Retain NeatJoy-controlled PostgreSQL full-text search and pgvector when needed. Share approved policies, service instructions and FAQ retrieval across text and voice conversations. Select and test the embedding model and dimensions before enabling semantic search. |
| Native mobile app | React Native, proposed later release. Reuse the same authenticated Flask API and business operations as the responsive website; not required for the web MVP. |
| AI phone/voice agent | ElevenAgents in Custom mode for real-time website voice and telephone conversations. ElevenLabs speech recognition, speech generation, model and voice selection are subject to testing; Twilio or SIP is a proposed telephone integration. Confirm critical details and hand off to the owner when necessary. No direct AI writes to payment or scheduling tables. |
| Advanced photo assessment | Structured condition, estimated time, confidence and review flags; compare predictions with actual durations. Avoid promising that photos detect hidden problems. |
| Before/after interactive media | Matched photographs, 360-degree views or interactive bathroom comparisons where useful and consented. |
| Advanced recurring billing | Stored payment methods under provider controls, subscription billing, packages, account credits and more flexible recurrence patterns. Initial design uses payment per appointment. |
| Calendar and route optimisation | Travel-time estimates, clustered routes, configurable buffers and improved capacity planning. |
| Multiple cleaners | Staff availability, skills, assignments, access controls and quality assurance. |
| Business analytics | Expenses/export, profitability per visit, AI usage/cost, marketing attribution and retention. |
| Workflow engine extensions | Optional-Step skipping, backward loops, parallel execution, richer conditional rules and configurable process planning. |
| Software commercialisation | Multi-business/tenant isolation, configurable branding and service catalogues, onboarding, billing and reusable integrations. Only after validating NeatJoy's own operations. |

## 3. Business rules and customer journeys

### 3.1 Initial services

- The [current local trial](../infra/local/README.md#trial-booking-rules) tests one comprehensive bathroom clean. Each bathroom follows the same checklist. Size, condition and features affect the estimated workload. The launch catalogue, service area and prices remain open decisions.
- Pricing must be based on a published and versioned service policy, not invented by an AI agent.
- Illustrative earlier trial prices: regular bathroom $89, two bathrooms $149, three bathrooms $209; deep bathroom $139, two $249, three $349. All AUD. These are examples, not final launch prices. Validate timing, tax treatment and costs before publishing.
- The system must distinguish heavy buildup, unusually large bathrooms, fragile surfaces, hazardous conditions and work outside the advertised scope. Request more information or owner review rather than automatically promising the service or charging extra.
- Agree any additional charge before performing chargeable additional work. Store exact accepted scope and price.

The [legacy booking drafts](../infra/local/booking-rules.sql) store the earlier package examples in two inactive ContextItems. For one-off requests, `service_rules` v1 limits automatic quotes to regular or deep cleaning of one to three bathrooms in a listed Australian postcode with no condition flags. The list is empty pending confirmation. Shower-only requests, larger jobs and flagged conditions need review. `pricing_rules` v1 uses exact service and bathroom-count matches in AUD cents. Only the two-bathroom regular example includes an estimated duration (120 minutes).

Previously stored Workflows use [LegacyBookingRequest](../packages/backend_core/schemas/booking.py). It requires `schema_version`, `frequency`, `service`, `bathroom_count` and `condition_flags`. An empty flag list confirms no special conditions. Omit unspecified `preferred_date`, `preferred_time` and `access_notes`. The [validation handler](../services/worker/README.md#booking-request-validation) checks coverage using the Property linked through the Ticket's CustomerProperty. An empty postcode list requires review. A postcode outside confirmed coverage is unsupported.

The [service catalogue schema](../packages/backend_core/schemas/service_rules.py) sets `schema_version` to 2 in the `service_rules` ContextItem's JSON. Each service lists its scope, supported frequency keys, eligibility criteria, assessment profile and pricing plan. The [catalogue tests](../services/worker/src/tests/test_service_rules.py) use fictional offerings. `ContextItem.version` tracks revisions independently of the JSON format.

The [assessment schema](../packages/backend_core/schemas/assessment_rules.py) uses `schema_version` 1 for the `assessment_rules` ContextItem. Each profile lists reusable questions in order. A `when` condition can depend on an earlier booking answer or an earlier answer for the same bathroom. Assess the booking once and each bathroom separately. Missing required answers need follow-up. Explicit answers listed in `review_on` flag that question for owner review. Correcting an answer excludes any follow-ups that no longer apply, including their review flags. The [assessment tests](../services/worker/src/tests/test_assessment_rules.py) use illustrative questions. The Worker checks the selected profile during validation and pricing.

The [pricing schema](../packages/backend_core/schemas/pricing_rules.py) uses `schema_version` 2 for the `pricing_rules` ContextItem. The service's `pricing_plan` selects a plan by key. A `fixed_rate` plan requires an exact bathroom count. A `workload` plan estimates each bathroom's cleaning minutes from a base and explicit adjustments, with a separate hourly rate in AUD cents. Only factors explicitly excluded by the assessment can be skipped. An unknown rate, unanswered pricing factor or unpriced selection blocks pricing.

Setup time applies once per booking. Booking adjustments run in list order, each with an optional `when` condition and one signed amount in cents, percentage or multiplier. Percentages and multipliers use decimal strings. Workload plans and fractional adjustments require a rounding increment in cents and an explicit mode. The minimum booking total is optional. The [pricing tests](../services/worker/src/tests/test_pricing_rules.py) use illustrative values.

The [combined booking contract](../packages/backend_core/schemas/booking_rules.py) validates the three ContextItems in memory. Each offered service must link to an assessment profile and pricing plan that work together. The Workflow currently supports frequencies of type `once`. The frequency key remains configurable. `frequency` comes from the service selection and `bathroom_count` from the assessed bathrooms.

Pricing questions must be required when applicable. Workload tables use bathroom answers. Booking adjustments use booking answers, frequency or bathroom count. Fixed rates must cover every count eligible for automatic quotes. Boolean and choice tables must cover all options eligible for automatic pricing, including explicit zero adjustments. An answer flagged for review can lack a rate, but approval alone cannot supply that rate. The [combined configuration tests](../services/worker/src/tests/test_booking_configuration.py) cover these rules. Validation does not publish any of the three revisions.

#### Publishing booking rules

The [setup-config command](../infra/local/README.md#publication-and-verification) reads booking rules, [Workflows](../infra/local/workflows/) and [TicketTypes](../infra/local/ticket-types/) from JSON. It resolves each ordered Job’s `workflow_key` to a specific Workflow ID and publishes all revisions in one transaction. Unchanged records keep their IDs. Run it separately from migrations and Worker startup.

Use [ContextItemRepository](../packages/backend_core/repositories/context_item.py) from a trusted backend transaction. `create_draft` accepts an explicit revision number and returns an inactive ContextItem ID. Repeating the same key, revision, kind and content preserves its ID and activation status. Conflicting content needs a new revision.

For the first publication, pass all three draft IDs keyed by `service_rules`, `assessment_rules` and `pricing_rules` to `publish_booking_rules`. Later publications can supply just the changed keys. The repository serializes publishers, checks the proposed combination against the remaining active revisions and rejects stale replacements. The caller commits all changes together. Before switching the active rules, allow any unclaimed legacy bookings to pin the original revisions. Publish the [updated Workflow](../infra/local/workflows/prepare_quote.json) and a corresponding TicketType as new revisions for new bookings.

`get_booking_rules()` returns the validated active rules and their exact IDs. Use `get_booking_rules(item_ids)` with a complete trusted selection to read earlier revisions without falling back to current prices. The [publication tests](../services/worker/src/tests/test_context_item.py) exercise atomic changes, retries and rollback.

#### Booking drafts and confirmation

The [booking contracts](../packages/backend_core/schemas/booking.py) separate partial customer input from the confirmed v2 request. `BookingDraft` accepts a service key, frequency key, requested bathroom count, assessment and preferences as they become known. Use `validate_against(rules)` to check supplied answers and remove follow-ups that no longer apply. Keep customer identity, property selection, prices and configuration references outside the draft.

Each open conversation can hold one draft. A [draft update](../packages/backend_core/schemas/booking_draft.py) supplies the last seen `booking_revision` and a nonempty list of `changes`. Use `set` with a value or `clear` without one. The scope is `draft` for preferences and selections, `booking` for shared answers or `bathroom` for an indexed answer. Indices start at zero. Omitting the key for a bathroom explicitly appends a room at the next index or removes the specified room. Reducing the requested count alone never deletes assessed rooms.

The [draft editor and service](../packages/backend_core/services/booking_draft_service.py) evaluate the active rules. The editor works in memory. The service checks conversation ownership and locks the row before applying a batch in the caller's transaction. A stale revision requires a refresh. A changed batch increments the revision once. Progress reports unanswered questions, missing rooms and fields, assessment completeness, draft completeness and readiness for confirmation. Readiness requires a complete draft and an eligible property linked to the signed-in customer. Owner review can still be required. Discarding the booking clears both the draft and the property selection.

Only signed-in customers can [list and select saved properties](../services/api/README.md#booking-property-selection) for their own open conversation. A selection identifies the customer's `CustomerProperty` link, even when another customer shares the same address. First selection keeps the whole draft. Switching properties keeps the service, frequency, preferred date and preferred time. It clears the bathroom count, assessment and access notes. Each change of property increments `booking_revision` once, including when the switch also changes the draft. Choosing the current property at the current revision leaves both unchanged.

[Property registration](../services/api/README.md#property-registration) saves the address and customer link together. Select the registered property only when the conversation has no selection. This preserves the draft and increments the revision once. If a property is already selected, keep the selection, draft and revision unchanged. Match addresses only among the customer's own links. The relationship to an address grants no business-owner permissions. Booking eligibility still depends on the active service rules.

For each unanswered message, [ConversationService](../packages/backend_core/services/conversation_service.py) loads the current draft, selected property link and revision separately from visible history. The customer message commits before Joy runs. Trusted booking tools can stage edits in memory. The first successful reply and its validated edits commit together. A failed save leaves the question pending. Retrying it loads the latest draft. Replaying an answered message returns the original pair without applying edits again.

[Joy’s booking tools](../services/api/README.md#joy-booking-tools) let guests and customers explore published services, prepare a draft and request an indicative estimate. Pricing requires a complete draft and an eligible postcode from the selected property or, when none is selected, from the visitor. Withhold the amount whenever owner review is required. An estimate creates no Ticket or Quote. The customer confirms separately after signing in and selecting a property.

[Joy’s website actions](../services/api/README.md#joy-website-actions) can invite a guest to sign in or offer a customer property selection, registration or booking review. A review requires a complete draft and eligible selected property. Flask records the action with the reply and supplies the resulting booking revision for customer actions. Display a control only for the current visitor and latest applicable reply. The visitor decides whether to proceed.

The signed-in customer [reviews and confirms](../services/api/README.md#booking-review-and-confirmation) the saved request. [BookingService](../packages/backend_core/services/booking_service.py) verifies the property link, reads the active rules together and builds a request with `BookingRequest.from_draft(draft, configuration)`. Each applicable required question must have an answer. `assessment.booking` holds shared answers and each entry in `assessment.bathrooms` holds its own `answers` and optional `label`. The collection must match any requested count. The confirmed count is derived from the collection. The backend supplies the three ContextItem UUIDs in `configuration`.

Confirmation rechecks the reviewed revision, address, answers and rule versions. A changed review requires renewed consent. The transaction creates a Ticket linked to the conversation, clears its draft and property selection and increments the revision once. The conversation stays open. Repeating a successful confirmation returns the original Ticket ID without affecting a subsequent draft. The Worker handles the submitted request through normal execution.

For stored v2 data, parse the request, load the exact referenced revisions and call `request.validate_against(configuration)` before use. The [contract tests](../services/worker/src/tests/test_booking_draft.py) cover partial drafts, corrections and confirmation. The [Workflow tests](../services/worker/src/tests/test_booking_workflow.py) cover changes before first claim, owner review, customer approval and missing rates.

#### Assessment results

[AssessmentService](../packages/backend_core/services/assessment_service.py) evaluates booking answers once and each bathroom independently. `draft.assess(rules)` returns no result until a service is selected. A confirmed request's `validate_against(configuration)` returns the assessment after verifying its pinned references and completeness.

The [assessment result](../packages/backend_core/schemas/assessment.py) separates applicable questions, unanswered questions and missing required answers. When rooms are still missing, the next room's initial questions are available without adding a room to the request. Optional answers do not block completion. Corrections remove obsolete follow-ups and their review reasons. Each flagged answer records its factor and value, plus a zero-based bathroom index for room-specific answers.

A complete assessment can still need owner review. Keep the reasons together for one booking decision. Only the question details are intended for Joy. Service eligibility, approval and pricing remain separate. The [assessment service tests](../services/worker/src/tests/test_assessment_service.py) cover these cases.

#### Booking price calculation

[`PricingService(configuration).calculate(request)`](../packages/backend_core/services/pricing_service.py) checks the confirmed revisions and assessment before selecting the service's plan. A false condition excludes the question and its dependent questions. An unanswered prerequisite leaves them unresolved. Pricing stops if an unresolved question affects the calculation.

Workload plans calculate each bathroom's minutes and hourly cost separately. Fixed plans use the exact booking rate for the bathroom count and leave the room breakdown empty. Setup minutes increase the known duration once per booking. A fixed rate without a duration leaves the estimate absent.

The plan's rounding mode applies to each bathroom cost and to the running total after each fractional adjustment, in cents. The configured rounding increment applies once after all adjustments. The minimum charge applies last, so rounding down cannot reduce the total below it.

The [internal result](../packages/backend_core/schemas/pricing_result.py) records the subtotal, signed changes, any rounding or minimum charge adjustment, and the final total. Calculation does not approve the booking or issue a Quote. The [pricing service tests](../services/worker/src/tests/test_pricing_service.py) use illustrative values.

### 3.2 Ticket types

Agreed business request categories: cleaning request, rescheduling request, cancellation request, complaint and refund request. The worked example uses `Booking` as the cleaning/appointment request type. The final enum names are open. A recurring setup or change can use the appropriate request category with scope/target information; do not add a Ticket type merely because recurrence exists without discussing it.

| Request | Expected business outcome |
| --- | --- |
| Booking / cleaning request | Produce an accepted quote and arrange the requested service. For the existing booking example, complete the Ticket after appointment confirmation and its required payment condition. |
| Recurring setup | Agree ongoing schedule, scope and price; create RecurringService and its initial Revision; arrange visits under those terms. |
| Rescheduling | Move one appointment, or agree a change to this and future recurring visits; update affected appointments and notifications. |
| Cancellation | Cancel one appointment or terminate remaining recurring service, applying the applicable agreed policy. |
| Complaint | Record concern, assess evidence and carry out an agreed resolution. |
| Refund | Evaluate the request, obtain approval where required, and reconcile the verified refund result. |

The Worker and authorised owners use a separate internal reconciliation Ticket to investigate an interrupted Step with an uncertain result. See section 9.5.

An Appointment can remain upcoming after a booking Ticket is complete. The complete service-delivery workflow (including which Ticket owns completion and reminders) is open; do not pretend the booking success example has already modelled physical cleaning. Capture service completion and actual times for MVP regardless of the eventual Ticket/Job allocation.

## 4. Architecture and technology stack

### 4.1 Technology stack and responsibilities

The table below combines the NeatJoy architecture we have already agreed with the owner's supplied development stack. The new development-tool choices are adopted as the intended stack for this specification. Integration details and exact dependency versions still require verification. Choices marked **Proposed**, **Open** or **Expansion** are not final requirements for the launch.

| Layer | Selected or intended choice | Implementation boundary |
| --- | --- | --- |
| Web | Next.js, React, TypeScript strict mode, Tailwind CSS, shadcn/ui | Build the responsive public website, Joy chat, MyCleaning portal and owner dashboard. Inspect the installed Tailwind version and generated components and use compatible framework conventions. Keep business rules and privileged database operations in the backend. |
| Contracts | Zod in TypeScript; Pydantic in Python | Maintain one documented wire contract across the web, Flask and future clients. Validate requests, responses and decoded AI/provider data. Check coercion, unknown fields, omitted versus null updates, safe errors, customer/property ownership, money and schedule invariants. Schema validity alone does not prove that a quote, assessment, payment or booking is correct. |
| Backend | Flask API and shared Python application services | Keep HTTP handlers thin, authenticate and authorise customer/owner actions, and save the original request and durable processing intent before acknowledging acceptance. Use the same business operations for Joy website requests, the Worker, recurring generation and future conversational integrations. Restart recovery must not rely on a web-process thread. |
| Event handlers | Flask endpoints, webhooks and internal handlers | Validate and record approvals, InputRequest responses, payment callbacks and other business events; make waiting work discoverable without creating duplicate operations. A webhook is one kind of event handler. |
| Worker | Separate durable Python background daemon | Find and claim eligible work, load or initialize State once, provision context, run CrewAI Flows and registered handlers, and commit execution results. The Worker runs independently of the Flask HTTP process. Recover unfinished work from the database after restarts. |
| Orchestration | CrewAI Flow: application-defined TicketFlow and JobFlow | TicketFlow runs ordered Jobs; JobFlow runs Steps using the pinned Workflow definition, registered handlers and conditional outcomes. Our code interprets JSONB and persists State, JobAttempt, StepRun and JobOutput. CrewAI is not the authoritative State store. Pin a version after passing the prototype tests. |
| Data and storage | Supabase Cloud PostgreSQL (production), local Supabase services in Docker Compose (development), and Supabase Storage proposed for private files | Persist the 22-entity business and execution model, JSONB State/Workflow, transaction-safe booking and recurring generation, constraints, access policies, views and database functions. Keep development data separate from live customer data. Protect private photos and documents; never expose privileged database or storage credentials to browsers. Storage access and retention details are open. |
| ORM and Python data access | SQLAlchemy 2 | Flask and the separate Worker share ORM models, repositories and reusable application operations against PostgreSQL. Next.js accesses business and execution data through Flask; it does not query application tables directly. Keep Pydantic contract models separate from ORM models. Use explicit transactions and keep PostgreSQL-specific constraints and functions where they provide stronger guarantees. |
| PostgreSQL driver | psycopg 3 | Use SQLAlchemy's explicit `postgresql+psycopg` dialect. Verify the Supabase connection mode for each service, TLS, pool limits, prepared-statement compatibility and transaction settings. Keep credentials server-side; do not keep a connection or transaction open while waiting for approval, payment or AI/provider responses. |
| Application schema migrations | Alembic | Maintain one reviewed migration history for NeatJoy application-owned tables, constraints, indexes, functions and policies. Include approved PostgreSQL extensions/indexes if needed. Exclude Supabase-managed schemas. Review autogenerated migrations and apply them as an explicit deployment operation, not at application startup. Use Docker Compose to provision the local Supabase services and document their platform configuration. |
| Supporting automation | n8n | Use for selected integrations and scheduled triggers, such as waking the recurrence generator, when appropriate. Do not duplicate the authoritative State, Job/Step routing or appointment-generation rules. The exact scheduler trigger and n8n boundary are open. |
| Worker AI inference | OpenAI API; exact model choice open | Use AI for approved Worker tasks such as condition assessment. Validate structured outputs, record useful execution/usage information, and refer uncertain or unsafe cases to the owner. Fixed business rules and current database facts control pricing, capacity, approvals and payments. Do not adopt Confoli's model names, model budgets or embedding configuration automatically. The Worker model may differ from the conversational LLM. |
| Conversational platform | ElevenAgents — Custom mode (selected for expansion) | Manage text and real-time voice conversations, turn-taking and authorised tool calls to Flask. Keep the conversation layer separate from business execution and persistent State. |
| Conversational LLM | OpenAI — Expansion, exact model TBD | Select an ElevenAgents-compatible OpenAI model for understanding requests, generating responses and reliable tool calling. Evaluate latency, accuracy, cost and tool-call reliability separately from Worker inference. |
| Speech-to-text (STT) | ElevenLabs via ElevenAgents Custom mode — model TBD | Convert spoken requests into text for the conversational LLM; test transcription accuracy and response latency. |
| Text-to-speech (TTS) | ElevenLabs via ElevenAgents Custom mode — model and voice TBD | Generate spoken responses. Select a suitable voice and verify intelligibility and latency. |
| Telephone integration | Twilio or SIP — Proposed / Expansion | Connect telephone calls to ElevenAgents; verify provider compatibility, call handling and secure customer verification before activation. |
| Business knowledge retrieval | PostgreSQL full-text search and pgvector — Expansion / when needed | Keep business knowledge and its retrieval under NeatJoy's control to support future software commercialisation. Text and voice conversations use the same approved rules, policies and FAQ retrieval through Flask, with access filters and source/version references. Ordinary customer, appointment and workflow lookups use relational queries and indexes. Choose an embedding model, dimensions, indexing and re-embedding strategy after measured testing; reuse valid embeddings to control cost. Neither semantic search nor embeddings are required for the initial booking or recurring-service MVP. |
| Payments | Stripe — Proposed | Hosted payment collection, verified webhooks, stable idempotency keys, payment/refund reconciliation and receipts. Do not store raw card details. Confirm provider and payment timing before launch. Recurring-service MVP uses per-appointment payments rather than requiring subscription billing. |
| Communications | Email provider open. SMS later or as approved. | Send quote/appointment confirmations, reminders, changes, cancellations and feedback requests. Reuse backend business operations, protect personal information and prevent duplicate sends. At least one reliable communication channel is required for MVP. |
| Infrastructure | Docker Compose for development; Railway for intended hosted application services; Supabase Cloud external in production | Run web, Flask and Worker in development. Define the local Supabase services in the [NeatJoy Docker Compose project](../infra/local/docker-compose.yml) and bind their published ports to localhost. For production, deploy the Flask API with a production WSGI entry point and the Worker as an independent service on Railway; deploy the web service there or on an approved compatible host. Keep secrets in environment-specific secure configuration. Exact Railway topology and n8n hosting remain open. |
| Verification | Vitest for TypeScript; pytest for Python; Playwright for repeatable browser flows | Test shared wire contracts, business rules, ORM/database operations, migrations, Worker recovery, approval/payment waits, recurring generation and customer/owner web journeys. Use a separate test database and provider sandbox/mocks where appropriate. Keep routine tests deterministic; real AI evaluations are explicit and bounded. Playwright MCP may support interactive browser checks; report these separately from repeatable automated tests. |
| Later mobile client | React Native — Expansion, proposed later release | Reuse the same authenticated Flask API, customer identity, appointment and recurring-service operations. No separate mobile business rules. Responsive web remains the launch requirement; native mobile is not a condition of the MVP. |

**Runtime boundary:** two backend application services initially — Flask API and the Python Worker — plus the website and supporting infrastructure. No separate Coordinator service or Ticket-level Workflow table. Shared application/database operations protect consistency. A scheduler can wake the backend/Worker; recurrence is controlled by application rules and database constraints, not a second source of truth in n8n.

**Development and production boundaries:** use the local Compose-managed Supabase database and separate test fixtures for development/testing; keep production on Supabase Cloud. Run migrations explicitly in the target environment after review, and verify migration and rollback/recovery procedures before deployment. Use separate credentials, webhook endpoints and payment sandbox/production settings. Never point local automated tests at live customer data or payment collection.

**MVP versus expansion:** the web stack, API contracts, Flask, Python Worker, CrewAI, PostgreSQL, ORM/driver, migrations, deployment and repeatable verification support the MVP, including recurring services. Full-text/semantic knowledge retrieval, embedding pipelines, native mobile, advanced AI photo assessment and ElevenAgents text/voice/telephone channels are deferred unless a concrete MVP requirement is agreed. The platform and Custom mode are selected for expansion; exact conversational, speech and Worker models remain open. Confoli-specific collection schemas, source/page retrieval, account-period allowance/charge-hold rules, the supplied GPT model selection and its 768-dimensional embedding configuration are not NeatJoy requirements. Model selection, inference hosting and any NeatJoy-specific cost-control policy remain open.

### 4.2 Agreed execution design

```mermaid
flowchart TD
    UI[Customer / Owner website] --> API[Flask API + event handlers]
    EXT[Verified provider events] --> API
    API --> DB[(Application database)]
    DB <--> TF[Worker: TicketFlow]
    TF --> JF[JobFlow: pinned Workflow]
    JF --> H[Registered Step handlers]
    H --> DB
    JF --> TF
```

- `Ticket` defines the overall request and groups Jobs.
- Each `State` records a complete, immutable snapshot of Ticket progress. The highest committed version is current.
- `Job` is a piece of work; it references a fixed, reusable Workflow version.
- `Workflow` defines how that Job executes. Its JSONB contains Step definitions, inputs, outputs and optional transitions.
- `JobAttempt` is one actual period of execution or continuation of one Job.
- `StepRun` records one actual execution of one Step; a retry/resume can create a new StepRun.
- `JobContext` selects inputs; `ContextItem` holds versioned rules, instructions and knowledge.
- `JobOutput` saves reusable results or references and identifies the producer.
- `Approval` and `InputRequest` are business records that support pausing Steps.

CrewAI supplies routing and runtime execution; it does not understand our database, JSONB format or Ticket hierarchy automatically. Our interpreter must perform deterministic rule checks and persist progress. The two-level Flow design is agreed in principle; prototype testing with a pinned CrewAI version is required before release.

### 4.3 Conversational AI and business knowledge (expansion)

**Selected direction:** use ElevenAgents in **Custom mode**, rather than OpenAI Realtime API as the conversational audio platform. Custom mode allows separate selection of the conversational LLM, speech recognition and speech generation. OpenAI is the intended LLM provider; the exact compatible LLM, STT model, TTS model and voice remain to be selected and tested. The conversational model and the CrewAI Worker's model do not need to be the same.

**Responsibility boundary:** In the expansion architecture, ElevenLabs manages conversations. CrewAI manages business execution. Supabase stores business information and execution progress. Flask provides the authenticated interface between the conversation layer and the existing business operations.

#### 4.3.1 Conversational system architecture

```mermaid
flowchart TD
    CHAT["Text chat"] --> EA
    VOICE["Voice chat"] --> EA
    PHONE["Phone call"] --> EA
    EA["ElevenAgents — Custom mode<br/>Conversation, speech recognition and voice generation"] --> API["Flask API<br/>Authenticated requests and business operations"]
    API --> KB["Knowledge retrieval<br/>PostgreSQL FTS + pgvector"]
    API --> EXEC["Execution engine<br/>Ticket + State + CrewAI Worker"]
    KB --> DB["Supabase PostgreSQL<br/>Business data and persistent execution State"]
    EXEC --> DB
```

The diagram shows the logical responsibilities and shared data layer. ElevenAgents uses the selected OpenAI conversational LLM; telephone connectivity via Twilio or SIP remains proposed. Flask records authorised requests, and the Worker discovers and processes saved work through the database rather than relying on a synchronous call from the conversational agent. Knowledge retrieval is used when needed.

#### 4.3.2 Conversation processing in ElevenAgents Custom mode

```mermaid
flowchart TD
    A[Text chat] --> D
    B[Voice chat / Phone call] --> C[ElevenLabs STT]
    C --> D[OpenAI conversational LLM]
    D <-->|Tool calls and results| E[Flask API]
    E <--> F[Knowledge retrieval: PostgreSQL FTS + pgvector]
    E <--> G[Saved Tickets and business results]
    G <--> W[CrewAI Worker]
    D --> H[Text response]
    D --> I[ElevenLabs TTS]
    I --> J[Voice response]
```

Unlike the system architecture diagram above, this diagram shows how a conversation is processed inside Custom mode. Text input bypasses speech-to-text (STT); spoken input uses STT. The selected OpenAI conversational model can request knowledge or business operations through authenticated Flask tools when needed. It produces text for a text conversation or uses ElevenLabs text-to-speech (TTS) for a spoken response. The two-way link through saved Tickets and business results represents database-backed work, not a synchronous Worker call: Flask can return a pending status while the Worker processes the request. A later status lookup or notification can provide the verified result. Exact model, telephony and tool contracts remain open.

- For spoken conversations, ElevenLabs supplies speech recognition and speech generation; text conversations do not require those audio components.
- Keep control of the business knowledge base and retrieval in NeatJoy. As the knowledge base grows, use PostgreSQL full-text search for keyword matching and pgvector for meaning-based search. This supports both text and audio channels and reduces dependency on ElevenLabs for business knowledge as the software expands to other businesses.
- For a small knowledge base, initially provide the relevant approved policies directly. Full-text search, embeddings and vector search are not prerequisites for a working conversational agent.
- Questions about specific appointments, payments or recurring arrangements must use authenticated, authoritative database operations through Flask, not semantic search over customer records.
- For bookings, changes and cancellations, the agent calls authorised Flask operations to create a Ticket or retrieve its current result. The existing State, Workflow, Job and Worker model controls execution. An agent must not independently write to business tables, invent pricing, approve exceptions or claim a request succeeded while its Ticket is still pending.
- Verify customer identity and authority for private information and consequential operations. Confirm critical details, handle uncertain requests safely, and escalate exceptions to the owner. Final telephony, transcript/recording consent and retention, authentication, model selection, usage controls and tool contracts must be reviewed before enabling the channels.

This is an agreed architectural direction for expansion, not a claim that ElevenAgents has already been integrated or tested. The web and recurring-service MVP scope and 22-entity model are unchanged.

## 5. Database model — 22 entities

This is the latest consolidated logical entity set. Column names below are proposed essentials unless explicitly identified as agreed. Every record has a stable ID; creation and update timestamps are added where appropriate. Production UUIDs, data types, indexes, exact nullability, enums and migration order require schema review. Example IDs such as T1 and RS1 are readable placeholders.

| # | Entity | Responsibility | Proposed essential fields / references |
| --- | --- | --- | --- |
| 1 | Customer | Customer identity and contact details | `name`, `email`, `phone` |
| 2 | Property | Service location | `address_line1`, `suburb`, `postcode`, `region`, `country_code`, `timezone`, `access_notes` |
| 3 | CustomerProperty | Customer's relationship to a property | `customer_id`, `property_id`, `role` |
| 4 | Ticket | Requested outcome and business context | `customer_property_id` (optional where not yet identified), `ticket_type_id`, `request_json`, unique `request_key`, nullable `execution_block` and the target references below. |
| 5 | State | Immutable Ticket progress snapshot | `id`, `ticket_id`, `version`, `data` JSONB, `created_at`. Unique pair `(ticket_id, version)`. |
| 6 | Workflow | Versioned reusable Job procedure | `key`, `name`, `description`, `version`, `definition` JSONB, `is_active` |
| 7 | Job | Work belonging to a Ticket | `ticket_id`, `workflow_id`, `name`, `creation_key`; persistent initial ordering mechanism open |
| 8 | JobAttempt | Actual execution segment of a Job | `job_id`, `attempt_no`, `status`, `started_at`, `ended_at`, `worker_id`, `lease_token`, `lease_expires_at`, `error_json`, nullable `recovery_json` in the target design. |
| 9 | StepRun | Actual Step execution | `job_attempt_id`, `step_key`, `status`, nullable `outcome`, `operation_key`, `started_at`, `ended_at`, `error_json`. |
| 10 | JobOutput | Saved reusable result or reference | `job_id`, `produced_by_step_run_id`, `key`, `type`, `value_json`. |
| 11 | ContextItem | Versioned rules, instructions or knowledge | `key`, `version`, `kind`, `content_json`, `is_active` |
| 12 | JobContext | Preserved input selection for a Job | Unique `job_id`. |
| 13 | JobContextItem | Link selecting an exact ContextItem version | `job_context_id`, `context_item_id`. |
| 14 | Approval | Request for a specific decision | `ticket_id`, `requested_by_step_run_id` where applicable, `target_type`, `target_id`, `decision_maker`, `decision`, `requested_at`, `decided_at`, `expires_at` |
| 15 | InputRequest | Request for missing information and response | `step_run_id`, `question`, `response_json`, `status`, `responded_at` |
| 16 | Quote | Exact proposed scope, price and terms | `ticket_id`, `revision`, `supersedes_quote_id`, `scope_json` (including `estimated_duration_minutes` when available), `terms_json`, `total_minor`, `currency`, `status`, `expires_at` |
| 17 | Appointment (Booking) | One dated physical cleaning visit | Creator Ticket reference, `quote_id` where applicable, `recurring_service_id` and `recurring_service_revision_id` for recurring visits, `starts_at`, `ends_at`, `status`, `hold_expires_at`, `creation_key`; proposed actual service timestamps; occurrence identity to be finalised |
| 18 | Payment | Payment operation associated with a visit | `appointment_id`, `provider`, `provider_reference`, `amount_minor`, `currency`, `purpose`, `status`, `idempotency_key`, `paid_at`; refund representation open |
| 19 | Complaint | Customer concern and resolution | CustomerProperty reference, optional Ticket reference, proposed `description`, `status`, evidence/reference fields |
| 20 | Feedback | Customer feedback about service | CustomerProperty reference, proposed `rating`, `comment`, submission time; exact Appointment link open |
| 21 | RecurringService | Stable identity and lifecycle of an ongoing arrangement | Creator Ticket and CustomerProperty reference (ownership fields to confirm), `status`, lifecycle dates; exact pause/cancel fields open |
| 22 | RecurringServiceRevision | Effective-dated agreed schedule, scope and price | `recurring_service_id`, creator Ticket reference, accepted `quote_id`, `revision_no`, proposed `effective_from`, `effective_to`, schedule configuration, scope/price references and revision status |

The 22-entity design is a logical baseline, not a requirement to populate every table at launch. Do not add a `Refund`, `RecurringServicePause`, `Schedule`, `ScheduleOccurrence`, `WorkflowStep` or other table without reviewing the need. Small supporting persistence for media, provider-event deduplication, notification delivery or auditing may be necessary; exact storage strategy is an open technical decision, not an agreed addition to the 22 entities.

**MyCleaning identity (agreed).** Link the verified passwordless email sign-in to `Customer.id`, which remains the stable identifier for the customer. The MVP schema excludes a separate `Account` table. The storage details for sign-in and sessions depend on the authentication implementation.

### 5.1 Relationships

Cardinalities below describe the current logical model. A child reference is required unless specified as optional. A parent can generally exist before any child rows are created.

| Relationship | Meaning |
| --- | --- |
| Customer 1 — 0..N CustomerProperty; Property 1 — 0..N CustomerProperty | Many-to-many customer/property relationship. |
| CustomerProperty 0..1 — 0..N Ticket | A Ticket can refer to one customer/property relationship, or none while unidentified. Remove the redundant direct Customer–Ticket link. Check authorisation before servicing a property. |
| Ticket 1 — 0..N State | Initialisation creates version 1. Each subsequent logical change adds a snapshot. Exactly one version is current. |
| Ticket 1 — 0..N Job | Ordered work for the request. |
| Workflow 1 — 0..N Job | Each Job uses one fixed Workflow version. |
| Job 1 — 0..N JobAttempt; JobAttempt 1 — 0..N StepRun | Actual execution history. |
| Job 1 — 0..N JobOutput; StepRun 1 — 0..N JobOutput | One producer per output; producer belongs to the same Job. |
| Job 1 — 0..1 JobContext | All Attempts of the same Job reuse its selected context. |
| JobContext 1 — 0..N JobContextItem; ContextItem 1 — 0..N JobContextItem | Links to selected, versioned context material. |
| Ticket 1 — 0..N Approval; Ticket 1 — 0..N Quote | Decisions and exact quote revisions. Approval is Ticket-owned even if requested by a Step. |
| StepRun 1 — 0..N InputRequest | Missing information requests from execution. |
| Appointment 1 — 0..N Payment | Visit-level payment records; refunds need detailed design. |
| Ticket 0..1 — 0..N Complaint | Optional direct Complaint–Ticket relationship (agreed Approach B). Complaint/Feedback also relate to CustomerProperty; their detailed optionality/visit links are to be confirmed. |
| Ticket 1 — 0..N Appointment | **Creates:** records the Ticket that originally created the appointment. |
| Ticket 0..N — 0..1 Appointment | **Targets:** a request can target one existing appointment, e.g. cancellation/rescheduling. Many Tickets may target that same appointment. |
| Ticket 1 — 0..1 RecurringService | **Creates:** a setup Ticket can create at most one recurring arrangement. |
| Ticket 0..N — 0..1 RecurringService | **Targets:** a request can target one existing recurring arrangement, e.g. schedule change or pause. |
| RecurringService 1 — 0..N RecurringServiceRevision | Stable identity and versioned terms. An active arrangement requires applicable accepted terms. |
| Ticket 1 — 0..N RecurringServiceRevision | **Creates:** records the Ticket responsible for a new revision. |
| Quote — RecurringServiceRevision | **Defines agreed terms:** the Revision uses the accepted Quote to identify the agreed terms; exact reuse cardinality/physical foreign key rules need final review. |
| RecurringService 0..1 — 0..N Appointment | **Contains visits:** one-off appointments have no recurring service. |
| RecurringServiceRevision 0..1 — 0..N Appointment | Each recurring Appointment references the applicable Revision. One-off appointments have no Revision. |

The **Creates** and **Targets** relationships have different meanings. A rescheduling Ticket targets an existing Appointment; it must not replace the identity of the Ticket that originally created it. A recurring-change Ticket targets the arrangement and can create a new Revision. Use distinct references/roles in the ERD and physical schema. Where the same recurring visit stores both service and revision IDs, enforce that the Revision belongs to that Service. A composite constraint is a proposed implementation.

## 6. State — immutable snapshots per Ticket (agreed Option B)

Each Ticket has one logical State represented by immutable versions. The Worker initialises the ordered plan once. Each `State.data` holds a complete snapshot of logical progress. The highest committed `version` for the Ticket is authoritative. Every resume uses that snapshot and the original pinned Workflows.

- Enforce `UNIQUE(ticket_id, version)` with versions starting at 1. Under the Ticket lock, compare the expected version with the latest committed version. On a mismatch, reload and reassess. Append version N+1 atomically with the execution and business changes it describes.
- Preserve all earlier snapshots. Recovery can append a verified correction. An old snapshot alone cannot establish whether a payment or another external operation succeeded.
- Record logical changes such as the first claim, Step start, Step result and Ticket closure. Lease renewals, Attempt release and recovery bookkeeping alone leave the version unchanged. A separate StateHistory table is unnecessary.
- Jobs and their Steps are represented in ordered arrays. The Worker follows the saved Job order and the fixed Workflow definitions. No `next_job`, `next_step` or root `waiting_for` is required for the agreed initial model.
- `steps` contains planned Workflow Step progress. An idle Step is not a StepRun. Set `step_run_id` when the Step actually executes. `StepRun` preserves all prior execution records; State references the current/relevant execution.
- `outputs` references JobOutput IDs, never Approval/Quote/etc. IDs directly. Keep the actual reusable contents and business records in their own tables.
- Use `outcome` only for conditional routing. A completed branching Step records the routing result. Normal completion also records it on the StepRun. A verified correction preserves the original failed StepRun and its null outcome (section 9.4).

**Implementation status.** The [State model](../packages/backend_core/db/models/state.py) and [migration 3472726fb279](../migrations/database/versions/3472726fb279_version_immutable_ticket_states.py) implement immutable versions. PostgreSQL locks the Ticket and checks that each insert supplies the next version. It rejects updates, deletes and truncation. Normal execution and [recovery](../packages/backend_core/repositories/recovery.py) use the [State repository](../packages/backend_core/repositories/state.py) to read the latest snapshot under the Ticket lock. First claim, acceptance of a wait response, Step start and Step finalisation each append a snapshot in the same transaction as their execution records. Claiming an already repaired running Job, lease renewal and Attempt finalisation preserve the current version.

### 6.1 Example State while waiting for quote acceptance

Illustrative booking Ticket T1. J1 and J2 are already created in this example. J1 has assessed the cleaning, generated a quote and sent it. The approval Step has yielded, and the Worker is not actively running.

```json
{
  "ticket": {"id": "T1", "type": "Booking", "status": "in_progress"},
  "jobs": [
    {
      "id": "J1", "workflow_id": "WF1", "job_context_id": "JC1",
      "status": "waiting",
      "steps": [
        {"key": "validate_request", "status": "completed", "step_run_id": "SR1"},
        {"key": "assess_condition", "status": "completed", "step_run_id": "SR2"},
        {"key": "generate_quote", "status": "completed", "step_run_id": "SR3"},
        {"key": "send_quote", "status": "completed", "step_run_id": "SR4"},
        {"key": "customer_approval", "status": "waiting", "step_run_id": "SR5", "outcome": null}
      ]
    },
    {
      "id": "J2", "workflow_id": "WF2", "job_context_id": null,
      "status": "idle",
      "steps": [
        {"key": "prepare_appointment", "status": "idle"},
        {"key": "request_payment", "status": "idle"},
        {"key": "await_payment", "status": "idle"},
        {"key": "confirm_appointment", "status": "idle"}
      ]
    }
  ],
  "outputs": {
    "condition_assessment": "OUT1",
    "quote": "OUT2",
    "approval": "OUT3"
  }
}
```

The short IDs stand for UUIDs. Flask records the decision on AP1 while this snapshot still shows J1 waiting. The Worker follows OUT3 to AP1, verifies the decision for quote Q1 and resumes the approval Step in a new Attempt with StepRun SR6. Later snapshots record the start and result of SR6. Only approval allows J2 to proceed after J1 succeeds and its Attempt ends.

## 7. Workflow — configuration and execution (agreed)

Each Job references one specific version of a reusable Workflow. `Workflow.definition` is JSONB. Do not create a separate WorkflowStep entity for the MVP. Published definitions used by active Jobs must remain available and compatible with their registered handlers.

### 7.1 Step definitions

| Field | Meaning |
| --- | --- |
| `key` | Unique Step identifier within the Workflow. |
| `name` | Human-readable Step name. |
| `type` | `function`, `agent`, `approval`, `input_request`, or `event`. |
| `handler` | Approved registered Python implementation. Never execute arbitrary database-provided code. |
| `inputs` | List of required/optional inputs and where to obtain them. |
| `outputs` | List of expected reusable outputs (zero, one or many). |
| `transitions` | Optional mapping from a conditional outcome to the next action. |

Ordinary Python functions handle deterministic rules, API calls, pricing, capacity and payments. Agents may assess conditions or generate a structured summary. An `approval`, `input_request` or `event` Step can pause until its required decision, answer or verified external event exists. A Step should not stay actively running while there is no executing Worker.

### 7.2 Input provisioning

At its first claim, each Job [selects context](../packages/backend_core/repositories/job_context.py) for all Steps in its pinned Workflow. A key is required if any Step requires it. For confirmed bookings the Worker requires the exact three rule IDs from the Ticket, even when those versions are inactive. Broken references prevent the claim. For other inputs, missing required keys or multiple active versions prevent the claim. The Worker saves the exact ContextItem links and the JobContext ID in the same transaction as the first JobAttempt and new State. Jobs without context inputs need no JobContext.

Retries and resumptions reuse the original selection, including any absent optional inputs. Later Jobs select their own inputs when first claimed, respecting the same confirmed booking references. The Worker loads shared context once per JobAttempt and checks current business facts when each Step needs them.

| Input `source` | Resolution |
| --- | --- |
| `ticket` | Original Ticket request and references. |
| `context` | `State.data.jobs[].job_context_id` → JobContext → JobContextItem → ContextItem. |
| `output` | `State.data.outputs[key]` → JobOutput → saved value, generic entity reference or file. |
| `state` | Relevant current State.data values. |
| `database` | Business records found through authorised, explicit references. |
| `approval`, `input_request` | The requested decision or answer, possibly loaded through a JobOutput reference. |

If a required input cannot be loaded, stop before running the handler. Wait, ask for information through a defined Step, or record a provisioning failure. The [Worker input resolvers](../services/worker/README.md#step-inputs) cover all seven sources. They use the selected JobContext versions and recheck reserved responses on resumption. Business handlers validate the pinned context against their own schemas before using it or performing any side effects. File access needs an authorised reader.

### 7.3 Output handling

A StepRun can produce zero, one or many JobOutputs. Output types are `value` (structured JSON), `reference` (generic record reference) and `file` (storage reference). For reference outputs, validate `entity` and `id` in `value_json`. Prevent invalid, cross-customer or cross-Ticket references except for deliberately authorised business relationships. The stored result is immutable. A replacement creates a new JobOutput. The target business record itself may change status.

`State.data.outputs` selects the relevant outputs. Example: `approval: OUT3` → JobOutput OUT3 → Approval AP1. An Approval output can exist while AP1 is pending; output existence alone does not mean its Step is complete. On resume, reuse OUT3/AP1. Do not create or send the same approval request again. For a newly issued quote, create a distinct Quote revision and a new Approval; never reuse acceptance of different terms.

### 7.4 Step and Job transitions

**Job transitions (agreed):** TicketFlow executes Jobs sequentially in `State.data.jobs` order. Run the first unfinished Job only if its predecessors succeeded. A waiting, interrupted, failed or declined Job cannot activate the next Job. All required Jobs must succeed for successful Ticket completion. There is no separate Job transition configuration. The pinned TicketType supplies the ordered Job plan at initialisation.

**Step transitions (agreed):** JobFlow follows `Workflow.definition.steps` order by default. Ordinary successful completion moves to the next Step. A conditional Step can have a `transitions` map. A waiting Step pauses; technical failures follow a bounded recovery policy (details open). Complete the Job only after the required Steps and business success conditions are satisfied.

```json
{
  "key": "customer_approval",
  "name": "Customer approval",
  "type": "approval",
  "handler": "request_quote_approval",
  "inputs": [
    {"key": "quote", "source": "output", "required": true},
    {"key": "customer", "source": "database", "required": true},
    {"key": "approval", "source": "output", "required": false}
  ],
  "outputs": [{"key": "approval", "type": "reference", "entity": "Approval", "required": true}],
  "transitions": {"approved": "$next", "declined": "$declined"}
}
```

`$next` means proceed to the next Step or successful Job completion at the end. `$declined` means stop the Job without business success and do not activate the next Job. `$` is our reserved instruction prefix, not JSON or CrewAI syntax. Named Step targets are reserved for supported and validated conditional routes; backward loops, optional skipping and parallelism are deferred for this MVP. Do not interpret an unknown outcome or target as success. Exact unsuccessful Ticket statuses and alternative business paths need definition.

Execution `status` is different from routing `outcome`. When a customer declines a Quote, the Step completes with `status: completed` and `outcome: declined`. Save State and StepRun outcome together. The [approval handler](../services/worker/README.md#customer-quote-approval) uses the decision recorded on the Approval for that Quote revision.

### 7.5 Consolidated illustrative Workflow definitions

These definitions carry forward the existing v0.7 booking example. They are application configuration, not native CrewAI definitions. Input resolver details and the full-payment/hold policy are illustrative.

The older WF1 example below predates the [three validation outcomes](../services/worker/README.md#booking-request-validation). The [current draft](../infra/local/workflows/prepare_quote.json) includes [owner review](../services/worker/README.md#owner-review) before pricing. An owner decision applies to the booking request. Customer acceptance applies to a specific Quote.

**WF1 — Prepare quote (version 1)**

```json
{
  "steps": [
    {"key":"validate_request","name":"Validate request","type":"function","handler":"validate_request",
     "inputs":[{"key":"booking_request","source":"ticket","required":true},{"key":"property","source":"database","required":true},{"key":"service_rules","source":"context","required":true}],"outputs":[]},
    {"key":"assess_condition","name":"Assess condition","type":"agent","handler":"assess_condition",
     "inputs":[{"key":"booking_request","source":"ticket","required":true},{"key":"service_rules","source":"context","required":true}],"outputs":[{"key":"condition_assessment","type":"value","required":true}]},
    {"key":"generate_quote","name":"Generate quote","type":"function","handler":"generate_quote",
     "inputs":[{"key":"booking_request","source":"ticket","required":true},{"key":"pricing_rules","source":"context","required":true},{"key":"condition_assessment","source":"output","required":true}],"outputs":[{"key":"quote","type":"reference","entity":"Quote","required":true}]},
    {"key":"send_quote","name":"Send quote","type":"function","handler":"send_quote",
     "inputs":[{"key":"quote","source":"output","required":true},{"key":"customer","source":"database","required":true}],"outputs":[]},
    {"key":"customer_approval","name":"Customer approval","type":"approval","handler":"request_quote_approval",
     "inputs":[{"key":"quote","source":"output","required":true},{"key":"customer","source":"database","required":true},{"key":"approval","source":"output","required":false}],"outputs":[{"key":"approval","type":"reference","entity":"Approval","required":true}],"transitions":{"approved":"$next","declined":"$declined"}}
  ]
}
```

The optional `approval` input is absent on the first run. On resume, resolve the existing OUT3 → AP1 and confirm that it targets Q1. When manual assessment is required, the Worker tracks the earlier owner decision separately through `owner_approval`.

**WF2 — Arrange appointment (version 1)**

```json
{
  "steps": [
    {"key":"prepare_appointment","name":"Prepare appointment","type":"function","handler":"prepare_appointment",
     "inputs":[{"key":"booking_request","source":"ticket","required":true},{"key":"quote","source":"output","required":true},{"key":"approval","source":"output","required":true},{"key":"booking_policy","source":"context","required":true},{"key":"availability_rules","source":"context","required":true}],"outputs":[{"key":"appointment","type":"reference","entity":"Appointment","required":true}]},
    {"key":"request_payment","name":"Request payment","type":"function","handler":"request_payment",
     "inputs":[{"key":"appointment","source":"output","required":true},{"key":"quote","source":"output","required":true},{"key":"booking_policy","source":"context","required":true}],"outputs":[{"key":"payment","type":"reference","entity":"Payment","required":true}]},
    {"key":"await_payment","name":"Await payment","type":"event","handler":"await_payment",
     "inputs":[{"key":"payment","source":"output","required":true}],"outputs":[]},
    {"key":"confirm_appointment","name":"Confirm appointment","type":"function","handler":"confirm_appointment",
     "inputs":[{"key":"appointment","source":"output","required":true},{"key":"payment","source":"output","required":true},{"key":"quote","source":"output","required":true},{"key":"approval","source":"output","required":true},{"key":"booking_policy","source":"context","required":true},{"key":"availability_rules","source":"context","required":true}],"outputs":[{"key":"confirmed_appointment","type":"reference","entity":"Appointment","required":true}]}
  ]
}
```

### 7.6 Worked example — one-off booking

The illustrative customer C1 requests two regular bathrooms at Property P1 through CustomerProperty CP1. Quote Q1 is $149 AUD (14900 minor units), estimated 120 minutes. Assume full payment before confirmation and a 30-minute slot hold for this example only.

| Record | Example |
| --- | --- |
| T1 | Booking request; CP1 identifies customer and property. |
| J1 / WF1 | Prepare quote; JC1 selects CI1 service rules and CI2 pricing rules. |
| J2 / WF2 | Arrange appointment; JC2 selects CI3 booking policy and CI4 availability rules. |
| Q1 / AP1 | Exact issued quote and customer approval of Q1. |
| A1 / PM1 | One-off appointment created by T1; payment of 14900 AUD minor units; recurring service/revision IDs null. |
| T1 State versions | Each snapshot preserves the same ordered J1 and J2 plan. |

| Attempt | StepRuns | Outcome |
| --- | --- | --- |
| AT1 (J1) | SR1 validate; SR2 assess; SR3 generate quote; SR4 send quote; SR5 customer approval | Yielded while AP1 pending. |
| AT2 (J1) | SR6 resumes customer approval using OUT3 | Completed, outcome `approved`; J1 succeeds. |
| AT3 (J2) | SR7 prepare appointment; SR8 request payment; SR9 await payment | Yielded while PM1 pending. |
| AT4 (J2) | SR10 resumes await payment; SR11 confirm appointment | Payment verified; A1 confirmed; J2 and booking Ticket succeed. |

| JobOutput | Producer | Key | Saved value / target |
| --- | --- | --- | --- |
| OUT1 | J1 / SR2 | `condition_assessment` | Value: regular clean, 120 minutes |
| OUT2 | J1 / SR3 | `quote` | Quote Q1 |
| OUT3 | J1 / SR5 | `approval` | Approval AP1 |
| OUT4 | J2 / SR7 | `appointment` | Appointment A1 |
| OUT5 | J2 / SR8 | `payment` | Payment PM1 |
| OUT6 | J2 / SR11 | `confirmed_appointment` | Appointment A1 |

OUT4 and OUT6 reference the same appointment but are results of different Steps. A1's own status is authoritative for the appointment. The final snapshot includes appointment=OUT4, payment=OUT5 and confirmed_appointment=OUT6. Both Jobs have completed and the Ticket is closed with reason `completed`.

## 8. Recurring service — agreed model and proposed behaviour

### 8.1 Stable identity and effective-dated terms (agreed)

Use **Approach A: RecurringService + RecurringServiceRevision**. Do not use a self-referencing revision chain as a substitute for the stable service identity.

- RecurringService identifies the ongoing agreement and its lifecycle (active, paused or cancelled are illustrative statuses).
- RecurringServiceRevision records the applicable schedule, service scope, agreed price/terms and effective period. A new agreement about schedule, scope or price creates a new revision; retain earlier terms.
- The accepted Quote defines the agreed terms of the Revision. A quote change requiring acceptance must not silently change previously accepted terms.
- Each recurring Appointment links to the RecurringService and the applicable Revision. Each Appointment is a real individual visit with its own date, status and payment records. One-off Appointment recurrence references are null.
- A Ticket can create an arrangement, create one or more Revisions, create visits, or target an existing appointment or arrangement. Keep creation and targeting roles separate (section 5.1).

```mermaid
erDiagram
    TICKET ||--o| RECURRING_SERVICE : Creates
    TICKET }o--o| RECURRING_SERVICE : Targets
    TICKET ||--o{ RECURRING_SERVICE_REVISION : Creates
    RECURRING_SERVICE ||--o{ RECURRING_SERVICE_REVISION : Has
    QUOTE ||..o{ RECURRING_SERVICE_REVISION : "Defines agreed terms"
    TICKET ||--o{ APPOINTMENT : Creates
    TICKET }o--o| APPOINTMENT : Targets
    RECURRING_SERVICE o|--o{ APPOINTMENT : "Contains visits"
    RECURRING_SERVICE_REVISION o|--o{ APPOINTMENT : "Applicable revision"
    APPOINTMENT ||--o{ PAYMENT : Has
```

This is a recurring-service-focused diagram, not the entire ERD. `Targets` allows many Tickets to reference the same existing Appointment or RecurringService; a Ticket can have at most one target of each kind. Quote reuse cardinality in the dotted line is illustrative and must be checked against the final ERD.

### 8.2 Required MVP recurrence behaviours

These behaviours were identified in the recurring-service discussions. The capability is in scope; the precise algorithms and policies below are proposals, not final agreements.

| Requirement | Proposed initial approach / decision needed |
| --- | --- |
| Automatic appointment generation | Periodically find eligible active arrangements, choose the applicable accepted revision for each due occurrence, and generate visits within a configurable rolling window. Proposed example: 28 days. The scheduling trigger, horizon and whether each generated visit has its own system-created Ticket are open. |
| Duplicate prevention | Every occurrence needs an identity independent of its current appointment time. Repeated/concurrent generation must not create another appointment for the same occurrence. Proposed database uniqueness on `(recurring_service_id, occurrence_key)` plus transaction checks. Exact key algorithm is open, especially across revision/schedule changes. |
| Effective dates | Proposed inclusive `effective_from`, exclusive `effective_to`; no overlapping accepted revision periods for one service. Apply revision creation and closing of the prior effective period atomically. Decide exact lifecycle names, future-dated revisions, time-of-day boundaries and validation. |
| One-appointment reschedule | Move the existing Appointment and preserve its occurrence identity. The repeating schedule and other appointments remain unchanged. Recheck availability and update reminders. |
| Change future recurrence | Obtain agreement to revised terms; create a new Revision effective from the agreed occurrence/date. Reconcile any already-generated affected future appointments instead of creating duplicates. Do not alter completed visits or silently overwrite their historical terms. Resolve conflicts/previous individual overrides with owner/customer review. |
| Cancel one appointment | Cancel the selected visit, retain its identity and cancellation history, and do not regenerate it. Keep the recurring arrangement active. |
| Pause | Suspend eligible future generation for the chosen period. Apply agreed policy to already-generated appointments, payments and reminders. A separate pause-history entity has been proposed but not accepted. |
| Resume | Restore generation from the agreed resume point; proposed preserve the original cadence and avoid automatic catch-up of skipped visits. Decide exact handling of previously cancelled/held occurrences. |
| Cancel recurring service | End the ongoing arrangement from the agreed effective point, stop future generation, handle affected future visits and payments under policy, retain history. Proposed: do not silently reactivate a cancelled arrangement. |
| Payment | Per-appointment payment for MVP; no requirement to implement subscription billing. Decide when each visit becomes confirmed, whether a new payment request is required each time and how failed payment affects future visits. |

Use the property's time zone (initially `Australia/Sydney`) and explicit local calendar rules. Store unambiguous appointment timestamps. Define weekly/fortnightly anchors, monthly handling when a day does not exist, daylight-saving changes, operating-hour restrictions, travel buffers, holidays, customer overrides and minimum notice before automatic generation goes live. Do not reserve a slot solely because an AI or scheduler suggested it; use the same availability transaction as a normal booking. Pending/conflicting occurrences must be visible to the owner.

### 8.3 Recurring example records (illustrative)

Customer C1 at CP1 requests two bathrooms every fortnight. Assume a normal service at $149 per visit. The dates, terms, generation-ticket choice and effective-date rule in this example are proposals, not customer policies.

| Entity | ID | Example |
| --- | --- | --- |
| Ticket | T10 | Setup recurring service; customer/property CP1; Creates RS1 and RV1. |
| Quote | Q10 | Accepted offer: fortnightly Monday 10:00–12:00, two bathrooms, $149 per visit. |
| Approval | AP10 | Customer accepts Q10. |
| RecurringService | RS1 | Stable arrangement; active; created by T10. |
| RecurringServiceRevision | RV1 | RS1; revision 1; Q10 defines terms; effective from 14 Dec 2026. |
| Ticket | T11 | Illustrative system generation Ticket; Creates A10, targets RS1 if needed by the agreed schema. |
| Appointment | A10 | RS1/RV1; 14 Dec 2026 10:00; creator T11; occurrence OCC1. |
| Ticket | T12 | Illustrative system generation Ticket; Creates A11. |
| Appointment | A11 | RS1/RV1; 28 Dec 2026 10:00; creator T12; occurrence OCC2. |
| Payment | PM10 | Payment for A10 only, not a payment covering the entire RecurringService. |

If the customer asks to move A11 to 29 December at 14:00, a new rescheduling Ticket T13 targets A11. Update its date after agreement and availability checks, but retain A11, T12, RS1, RV1 and OCC2. The following normal occurrence remains 11 January 2027.

If the customer instead wants all visits from 11 January onward moved to every second Tuesday, a different Ticket T14 targets RS1. Agree revised Quote Q11 (and Approval AP11). Create RV2 with terms for the new cadence, e.g. first Tuesday 12 January. Under the proposed half-open period rule, close RV1 at the agreed 11 January boundary and apply RV2 from that boundary. A10 and A11 keep RV1. Reconcile future generated visits explicitly; changing the date or revision must not generate a second copy of the same logical occurrence. How existing future appointments are reassigned to RV2 or replaced is a policy still to settle; never alter completed history.

The automatic generation process is expected to integrate with the existing Ticket/Job/Workflow model. Do not add a permanent active State to RecurringService or keep one setup Ticket running forever merely to wait for every future visit. The exact system Ticket granularity and Workflow definitions for generation, change, pause and cancellation are open.

## 9. Worker execution and reliability

### 9.1 Job eligibility for normal execution and resumption (proposed)

TicketFlow considers Jobs in saved order. JobFlowManager can claim a new execution Attempt only when **all common checks pass and exactly one entry condition matches**. Eligibility is a decision made from current facts. It can change while the State version stays the same.

#### Ticket creation and lifecycle

- [TicketService.create_ticket](../packages/backend_core/services/ticket_service.py) saves an authorised request in the caller's transaction. The caller selects the permitted type and supplies trusted references and a scoped request key. Matching retries return the original Ticket, even after a type version changes. A conflicting use of the same key fails.
- [TicketRepository.initialise_ticket](../packages/backend_core/repositories/ticket.py) locks the unblocked Ticket and validates the pinned [Job plan](../packages/backend_core/schemas/ticket.py). Each item in `job_plan.jobs` has a name and an exact Workflow UUID. The repository creates all Jobs in array order with keys `plan:0`, `plan:1` and so on, together with open State version 1. Jobs and Steps start idle. Repeating initialisation returns the current snapshot.
- [JobDiscoveryRepository.discover_tickets](../packages/backend_core/repositories/job_discovery.py) returns candidates for initialisation, execution and finalisation. The caller must confirm each action in a fresh transaction. No Ticket lease is needed.
- After confirmed release of the last Attempt, `finalise_ticket` verifies the saved route and history before appending one closed snapshot. A successful sequence closes as `completed`. A terminal business decline closes as `declined` and leaves later Jobs idle. Cancellation and inability to complete require a trusted decision check under the Ticket lock. A technical failure alone never closes the Ticket.

#### Common checks for a new Attempt

1. Lock the Ticket and read its latest committed State. Require the expected version and `Ticket.execution_block` equal to SQL NULL. Only the first Job of an untouched `open` Ticket at version 1 can start before the Ticket is `in_progress`. Initialise a new Ticket before assessing its Jobs. Stop on partial initialisation or invalid State.
2. Validate the ordered Jobs, pinned Workflows, saved outcomes and selected StepRuns and outputs against the persisted records. Consider only the first unfinished Job. Every predecessor must have succeeded and released ownership. A completed Job with outcome `declined` ends the sequence. Later Jobs must remain untouched.
3. Check execution history across the entire Ticket. No JobAttempt or StepRun may remain unfinished. A live owner keeps control. Expired ownership requires cleanup, including when a stopping result is already saved. Inconsistent history requires investigation.
4. Confirm the pinned route has work that is safe to perform. Recheck any business conditions required for entry, including the exact decision, input or payment associated with a wait. An unresolved external effect prevents replay.

#### Entry conditions

| Decision | Required evidence | First work in the new Attempt |
| --- | --- | --- |
| Start | The Job and all its Steps are `idle`, with no execution history for this Job. | Run the first eligible Step in the pinned Workflow. |
| Resume after a business wait | The Job and selected Step are `waiting`. The selected StepRun yielded, the previous Attempt ended and a valid response now satisfies this exact wait. | Re-enter the waiting Step with a new StepRun. Reuse the original request and outputs. This consumes no recovery budget. |
| Resume after repair | The Job is `running`, its next eligible Step is `idle` and the latest interrupted Attempt has a matching resolution under section 9.5. Any delay has elapsed and the policy, budget and evidence permit continuation. | Follow the saved route from the last verified result. For a retry, reuse the original request and operation identity. |

If no condition matches, leave the Job unclaimed. A pending response keeps the Job waiting. A failed Job requires an explicit resolution. A `running` Job without a live owner needs a verified resolution before it can resume. A completed Job never needs a new Attempt merely to release old ownership.

**Business waits.** A timely owner decision on the unchanged booking resumes its review Step. An authorised customer approval or decline for the exact quote revision makes the approval Step eligible to process the decision. Only approval permits the booking to proceed. A validated response must belong to the selected InputRequest. A verified payment resumes `await_payment` using the existing Payment. Recheck the appointment hold before confirmation. Duplicate notifications, a pending payment or an approval for a superseded quote cannot authorise another execution. If recovery only closed an abandoned Attempt after a wait was saved, the ordinary wait rules still apply.

#### Claim and continuation

Discovery and notifications identify candidates. JobFlowManager repeats the checks under the Ticket lock, reserves the exact wait response if applicable and creates the next numbered JobAttempt with a fresh lease in the same transaction. The new Attempt supersedes any claim based on the previous Attempt, even at the same State version. Commit and confirm lease renewal before invoking JobFlow. A competing Worker must reassess after acquiring the lock. If the commit result is uncertain, confirm the exact Attempt and live ownership before running any handler.

Within a live Attempt, the same Worker continues without another claim. JobFlow uses one routing loop for all three entries. It follows the pinned Workflow and committed progress. A resumed wait permits re-entry only at the selected waiting Step. A running Step alone never permits redispatch.

StepExecutionService checks the live execution lease and token, absence of a block, current version and Step eligibility before starting a StepRun. It commits the start before invoking the handler, then commits the result, outputs and next snapshot together. [Business handlers](../services/worker/README.md#business-handlers) receive resolved inputs and an immutable StepIdentity. Shared services are bound at Worker startup. Recheck mutable business facts before acting. The next routing decision uses the committed snapshot.

On `waiting`, `completed` or definitive `failed` progress, end the Attempt as `yielded`, `completed` or `failed` respectively. Only consider a successor after a successful result and confirmed release. If ownership is lost, stop new work and leave unfinished execution for recovery.

**Current Job discovery.** [JobFlowManager.discover_jobs](../services/worker/src/managers/job_flow_manager.py) reads a consistent, read-only [page of Tickets](../packages/backend_core/repositories/job_discovery.py) in Ticket ID order. It considers the first unfinished Job in the latest State of each unblocked `open` or `in_progress` Ticket. Active and expired unfinished Attempts both prevent discovery. A business wait needs a matching response. A repaired Job needs the latest resolution and the same evidence, retry policy and timing checks used by claiming.

Call `manager.discover_jobs(limit=50, after_ticket_id=cursor)` with an initial cursor of `None`. The limit counts Tickets inspected. Continue with `page.next_after_ticket_id` even if `page.candidates` is empty, until the cursor is `None`. Each candidate contains the arguments for `manager.run_job(**candidate)`. Discovery ends its transaction before returning and reserves nothing. If a claim is stale, rediscover current progress.

**Current claim implementation.** [JobAttemptRepository.claim_job](../packages/backend_core/repositories/job_attempt.py) accepts the expected State version for every claim. Resumption also requires `expected_previous_attempt_id`. The [claim checks](../packages/backend_core/repositories/claim.py) replay the pinned route and verify the execution history under the Ticket lock.

- A first claim creates Attempt 1 and changes the Job to `running`. When starting an open Ticket, this same transaction changes its status to `in_progress` in State version 2.
- A business wait requires `wait_response_id`. Supported evidence includes the recorded decision for the current Quote, a response to the selected InputRequest and a successful charge for the selected Payment and Appointment. The claim reserves that response by creating the next Attempt and appending a snapshot with the Job `running` and only the waiting Step reset to `idle`. The prior snapshot preserves the yielded StepRun ID. The [JobFlow router](../services/worker/src/flows/job_flow.py) can then select the same Step through normal routing. If the new Attempt expires before Step start, the next claim must verify the original reservation and response again after ownership repair.
- An already repaired Job requires a verified resolution on the latest interrupted Attempt. The claim preserves its State version. Automatic retries require the pinned policy, delay, remaining Step budget and the registered handler's retry capability. Claims relying on a reconciliation Ticket stay blocked until the caller provides a trusted verifier for its evidence.

The repository flushes the Attempt and any new snapshot together. The caller owns commit and rollback.

**Current JobFlow implementation.** [JobFlow](../services/worker/src/flows/job_flow.py) starts from a committed claim. [StepExecutionService](../services/worker/src/services/step_execution.py) reloads the pinned Workflow and latest State for that live Attempt, commits each StepRun start before invoking the handler and returns the committed result snapshot for routing. A fresh Flow can continue between Steps without repeating completed work. A Step still marked `running` requires recovery. The returned `JobResult.state_version` identifies the snapshot to check when ending the Attempt.

**Current JobFlowManager implementation.** [JobFlowManager.run_job](../services/worker/src/managers/job_flow_manager.py) runs one candidate using its Ticket ID, Job ID, expected State version and any required resumption evidence. It commits the claim, waits for [lease renewal](../services/worker/src/services/lease_renewal.py) to confirm ownership and starts JobFlow. It stops renewal before finalising the Attempt against the returned State version. A normal result is returned only after the finalisation commits. A `recovery_required` result leaves the Attempt open.

If ownership is lost or execution raises, the manager stops renewal and propagates the error. An unconfirmed claim or finalisation commit raises `JobAttemptCommitError`. Inspect the persisted Attempt before any further action. The manager never retries or starts a successor itself.

**Current TicketFlow implementation.** [TicketFlow](../services/worker/src/flows/ticket_flow.py) takes a Ticket ID and a JobFlowManager. It reads the current action for that Ticket and passes the exact claim arguments to `run_job`. After confirmed success it immediately checks the same Ticket again. A fresh Flow can resume a wait, continue after repair or request outstanding closure without repeating successful Jobs. A decline requests closure and prevents successors. Waiting, failure and recovery stop the Flow. A stale claim or lack of eligible work returns `no_work`. [`TicketResult.disposition`](../services/worker/src/schemas.py) communicates the runtime decision to the caller. The persisted `TicketProgress.status` remains one of `open`, `in_progress` or `closed`. Initialisation and finalisation writes belong to TicketFlowManager.

**Current TicketFlowManager implementation.** [TicketFlowManager](../services/worker/src/managers/ticket_flow_manager.py) wraps the existing JobFlowManager. `discover_tickets` returns a read-only page of candidates. Pass each Ticket ID to `run_ticket` to check current eligibility. For a new Ticket the manager commits the Jobs and open State together, then starts a fresh TicketFlow immediately. For a finalisation request it rechecks the State version and history under the Ticket lock. It returns `closed` with the committed version and reason only after the write succeeds. A restart can finish pending closure without running completed Jobs again. No Ticket transaction stays open during Job execution.

**Current Worker implementation.** Each [Worker](../services/worker/src/worker.py) sweep runs [recovery discovery](#recovery-discovery) first, checks the execution queue, then calls `TicketFlowManager.discover_tickets` from the beginning. Both discovery passes follow their own cursors through every page, including empty pages. Both queued and discovered Tickets go through `run_ticket`. A single sweep can repair a Job, resume it, run successive eligible Jobs and commit closure. A stale claim returns `no_work`. Shutdown lets the active recovery transaction or Job finish and prevents new work.

The [entry point](../services/worker/src/app.py) supports continuous polling and a single sweep. Both modes build the [central handler registry](../services/worker/src/handlers/registration.py) once at startup. Each entry uses a pinned Workflow handler key and can include a reconciliation handler paired with an independent evidence verifier. The registry includes `validate_request`, [request_owner_approval](../services/worker/README.md#owner-review), [generate_quote](../services/worker/README.md#draft-quote-generation) and [request_quote_approval](../services/worker/README.md#customer-quote-approval). Errors, new manual holds, a missing reconciliation Ticket type, `failed` and `recovery_required` mark a sweep unsuccessful while unrelated Tickets continue. Delayed retries and stale recovery candidates are normal. Without business handlers the Worker can still release expired ownership, initialise Tickets and finish pending closures.

#### Ticket queue publication and consumption

[Ticket creation](../packages/backend_core/services/ticket_service.py) publishes `ticket_created` for new business and reconciliation Tickets. The first [Approval decision](../packages/backend_core/services/approval_service.py) publishes `approval_decided` with the Ticket and Approval IDs. Each write, its PGMQ message and the empty notification commit together. A retry of the same request returns the original result without publishing again.

The [Worker](../services/worker/src/worker.py) listens on `notify_to_worker` and checks [pgmq_to_worker](../services/worker/src/services/execution_queue.py) on startup, reconnect and notification. Each message points to one Ticket. A response must match the current wait type and the saved Approval or InputRequest ID. The Worker commits the queue read before running the Ticket. It deletes handled or stale messages and archives invalid messages in separate transactions. Failed deliveries can be read again after the visibility timeout.

Notifications between sweeps trigger only queue reads. Periodic sweeps still cover missed signals, delayed retries, recovery and decisions received before the Step saved its wait. The `--once` command runs a single sweep without starting the listener.

The Worker sends [events for Flask](../packages/backend_core/schemas/queue_message.py) through `pgmq_to_api`. Each event and the corresponding change commit together. PostgreSQL sends an empty `notify_to_api` notification on commit. The event includes the Ticket ID and, where relevant, the Approval or InputRequest ID.

The [Flask consumer](../services/api/README.md#ticket-events) checks the queue on startup, after reconnecting, when notified and at regular intervals. It checks the linked customer or active owners using the saved records, without reading Worker State. It signals the local API process, deletes handled or stale events and archives invalid messages. Failed deliveries become available again after the visibility timeout.

Flask serves [authenticated event streams](../services/api/README.md#server-sent-events) at `GET /events/customer` and `GET /events/owner`. Each connection checks the caller's account and ends by token expiry. Flask forwards three updates from the Worker and sends `sync` on connection, when a tab falls behind and after a new Approval decision commits. The Next.js connection is planned.

Verify that a committed decision wakes an idle Worker before its next scheduled poll, a rollback publishes nothing, and a restart or duplicate delivery cannot repeat a completed Step. Also test a decision arriving before the Worker saves the waiting State.

### 9.2 Consistency and recovery requirements

- Initialise all planned Jobs and State version 1 together once per Ticket. An empty Job list cannot establish successful completion.
- Initially allow one active JobAttempt per Ticket. Different Tickets may run concurrently. Claim with a bounded lease, recover expired ownership and prevent an old Worker from publishing after losing ownership.
- Apply the snapshot rules in section 6 to every writer. Reload the latest committed snapshot on restart. CrewAI runtime state is temporary.
- Every external side effect needs a stable operation identity across retries. A StepRun retry is a new log record; it is not a new payment, appointment or notification. Verify uncertain provider effects before repeating them.
- Deduplicate and verify provider callbacks; handle events that arrive before the Worker saves a wait. A payment provider operation is not part of the local database transaction: use durable request identity, record outcomes and reconcile uncertainty.
- Waiting work must become discoverable once approval/input/payment is available. Discover uninitialized Tickets, eligible unfinished Jobs, waiting Steps whose conditions are met, scheduled due work and abandoned execution. Do not rely on an always-running Flow.
- Recheck live approval, expiry, availability, hold and payment facts before a consequential change. A versioned context preserves the inputs used, not a guarantee that mutable business records are still valid.
- On a technical failure, preserve the error and execution records. Use bounded retries or owner intervention. A Job with an unsuccessful business outcome cannot advance just because its StepRun executed successfully.

### 9.3 Proposed backend/database interfaces

| Interface | Responsibility |
| --- | --- |
| `create_ticket(...)` | Authorise and save an original request using a stable request identity. |
| `get_ready_tickets()` / `claim_ticket_work(...)` | Discover and reserve eligible work. |
| `load_state(ticket_id)` / `create_state_once(...)` | Read the latest committed snapshot or initialise version 1. |
| `load_attempt_bundle(...)` | Load Job, Workflow, context references and current State. |
| `get_job_context(...)` / `provision_inputs(...)` | Retrieve/validate shared and Step-specific inputs. |
| `complete_step(...)` / `append_ticket_state(...)` | Commit results and a new snapshot with version and ownership checks. |
| `record_quote_decision(...)` / `record_verified_payment(...)` | Record business facts and make waiting Steps discoverable. |
| `generate_due_appointments(...)` | Proposed recurrence entry point; validate lifecycle, terms, occurrence identity and capacity before creating visits. |
| `recover_expired_attempts(...)` | Recover abandoned execution, reconcile uncertain effects. |

These are interface ideas, not final REST paths or SQL function signatures. Read-only views can assemble information; database transactions/functions can enforce atomic writes. Flask and the Worker share SQLAlchemy 2 repositories and Python application operations; the database remains the authority for transactional constraints. Use a shared business operation for Joy on the website, future conversational integrations and scheduled actions so they obey the same rules. The Flask API exposes documented contracts validated by Pydantic; the web client validates them with Zod.

### 9.4 State and execution history after recovery (proposed)

For a Job that can resume immediately after repair, leave the **Job `running` and the next eligible Step `idle`**. The Job has already started. Its pinned Workflow and saved outcomes determine which Step comes next. `ready` is a routing decision. Only a live execution lease gives a Worker authority to act.

#### Valid combinations before a new claim

First inspect durable records under the Ticket lock, including the result of any uncertain commit. Confirm lease expiry before closing an abandoned JobAttempt as `failed` with an end time and diagnostics. Close any interrupted running StepRun the same way. Preserve every already-ended run, earlier snapshot, completed or skipped Step, recorded outcome and valid output. Never turn a saved result into a retry.

| Situation | Job in latest State | Relevant Step in latest State | Execution history and next action |
| --- | --- | --- | --- |
| Safe to continue before the first Step or between Steps | `running` | Next eligible Step stays `idle` | No unfinished run. Preserve the same snapshot and authorise continuation at the saved boundary. |
| Interrupted Step is safe and authorised to retry | `running` | Same Step becomes `idle` | Append a corrected snapshot with `step_run_id = null` and `outcome = null`. The failed source run remains in history. Only this Step can be retried. |
| Verified completion with more work | `running` | Interrupted Step becomes `completed`. The next Step on the pinned route is `idle`. | Publish the verified result once, including selected outputs and any skipped Steps. Resume at the next eligible Step. |
| Saved or verified terminal result | `completed` | Last executed Step is `completed` | Preserve the selected run and verified business outcome. No new Attempt for this Job. A `declined` Job outcome prevents later Jobs from starting. |
| Saved business wait | `waiting` | `waiting` | Keep the selected `yielded` run and its outputs. Only the matching response can resume the wait under section 9.1. |
| Saved definitive failure | `failed` | `failed` | Keep the selected failed run and diagnostics. Explicit resolution is required before further work. |
| Effect remains uncertain or replay is unsafe | `running` | Interrupted Step stays `running` | Keep the failed source run selected and the matching execution block in place. No normal execution. |
| Continuation delayed, disallowed or awaiting owner review | `running` | Preserve the last committed progress | Retain the block until resolved. Even an idle next Step cannot run while the Ticket is blocked. |

If the crash only interrupted Attempt release after a saved completion, wait or failure, close the expired Attempt alone. Leave the State version unchanged. Never reopen a closed Ticket.

#### Evidence and ownership

- **Safe retry.** Require the pinned policy, handler capability and remaining budget. For a retry-safe handler, verify that replay is safe even if the old call is still in flight. Where reconciliation is required, establish that no effect occurred and no delayed effect can still occur. Retain the original operation identity and request. A timeout or a failed run alone proves neither condition.
- **Verified completion.** Keep the original failed StepRun and diagnostics. A corrected State may mark the Step completed and select that run only when its JobAttempt records confirmed completion for the exact run and the reconciliation Ticket supplies matching evidence. Validate the full result, required outputs and routing outcome against the pinned Workflow. Reuse matching outputs or save verified original outputs once with the original run as producer. Keep the block if any required fact is missing.
- **Normal execution.** JobFlowManager rechecks section 9.1 under the Ticket lock. Verify the latest Attempt and its resolution even when the State version is unchanged. An idle Step with prior runs needs proof of a safe retry. Normal execution creates the next Attempt and starts the business StepRun.

**Example.** AT1 expires during `generate_quote` at SR2 in V5. A safe retry leaves the Job running and the Step idle in V6. AT1 and SR2 stay failed. If AT2 expires before starting a run, V6 stays current. Resolve AT2 separately and recheck the original AT1/SR2 retry decision. If recovery verifies that SR2 already produced the quote, record completion and its output instead of generating another quote.

### 9.5 Simplified recovery and database review

**Agreed direction.** Recovery fixes interrupted execution. JobFlow runs business Steps. Record the final resolution once on the interrupted JobAttempt. Use a separate reconciliation Ticket when the system or an authorised owner needs to investigate an uncertain result. This design needs no JobHandoff, RecoveryAttempt or StateHistory table and no `recovery_action_id` in State.

#### Database changes for the Worker refactor

Only the first three rows require structural changes. The 22 entities in section 5 are a logical baseline. The ORM now registers 28 tables.

| Model | Change |
| --- | --- |
| [JobAttempt](../packages/backend_core/db/models/job_attempt.py) | Revision `2f5169d95e06` adds nullable JSONB `recovery_json`. Revision `8482c6e65778` removes `purpose` and `ck_job_attempts_purpose`. Downgrade restores `reconciliation` for linked RecoveryAction targets and defaults all other attempts to `execution`. |
| [State](../packages/backend_core/db/models/state.py) | Revision `3472726fb279` replaces `uq_states_ticket_id` with `uq_states_ticket_version` on `(ticket_id, version)`. The JSON shape stays unchanged. Section 6 describes how the Worker reads and appends snapshots. |
| RecoveryAction | The model is retired. [Revision `636df00f59ee`](../migrations/database/versions/636df00f59ee_drop_recovery_actions.py) drops `neatjoy.recovery_actions` only when empty. Downgrade recreates the empty table with its original constraints, indexes, grants and access policy. |
| [Ticket](../packages/backend_core/db/models/ticket.py) | [ExecutionBlock](../packages/backend_core/schemas/execution_block.py) accepts an optional `not_before` at or after `created_at`. Omit it when there is no delay. Reaching that time leaves the Ticket blocked until recovery clears it. Use `request_json` and unique `request_key` for reconciliation. |
| [TicketType](../packages/backend_core/db/models/ticket_type.py) and [Workflow](../packages/backend_core/db/models/workflow.py) | Configure the reconciliation Ticket type, Job plan and pinned Workflow as data. Use the same definition for automatic and owner requests. |
| Job, [StepRun](../packages/backend_core/db/models/step_run.py) and [JobOutput](../packages/backend_core/db/models/job_output.py) | Keep their structures. Update history and output validation for the verified completion in section 9.4. |

#### Where recovery history lives

**Direct repair.** Store one [RecoveryResolution](../packages/backend_core/schemas/recovery_resolution.py) on the original failed Attempt. Leave `recovery_json` SQL NULL until the issue is resolved. For example, releasing an expired lease between Steps requires no StepRun or reconciliation Ticket.

```json
{
  "resolution": "expired_ownership_released",
  "resolved_at": "2026-12-20T10:10:00Z",
  "resolved_by": "system"
}
```

Both `step_retry_allowed` and `confirmed_completed` require `source_step_run_id`. Include `reconciliation_ticket_id` for an investigated retry and always for confirmed completion. A finding of `confirmed_no_effect` still requires the retry checks in section 9.4. Use a nonblank `resolved_by` and a timezone-aware `resolved_at`. Both JSON contracts store timestamps in UTC. Preserve `error_json` and log unsuccessful internal repair attempts separately.

**Reconciliation.** The original Ticket T1 stays blocked while the reconciliation Ticket T2 investigates. Store the original Ticket, Job, Attempt, StepRun, exact block ID and initiator in T2's request. Deduplicate requests using a stable key such as `reconciliation:<block_id>`. T2 uses normal execution and has its own State, JobAttempts, StepRuns and evidence. A manual block requires an authorised owner request. Reuse T2 for additional evidence and escalate unresolved failures without spawning a chain of Tickets.

[TicketService.create_reconciliation_ticket](../packages/backend_core/services/ticket_service.py) accepts the original Ticket ID and expected block ID. The backend selects `system` or `owner`. Owner requests require a verified owner ID and a trusted local `verify_owner(session, owner_id, ticket_id)` check, including on replay. The service locks T1, validates the interruption and builds the [request](../packages/backend_core/schemas/reconciliation.py) from persisted records. The first initiator and pinned Ticket type remain unchanged on replay. The [local setup script](../infra/local/reconciliation.sql) configures one investigation Job.

**Apply the decision once.** Collect external evidence outside the transaction. Lock the affected Tickets in a consistent order and recheck ownership, the exact block, original operation and current progress. Commit the resolution on T1's interrupted Attempt, any verified outputs, any corrected State and clearance of that exact block together. A duplicate must return the existing result or stop if superseded. T2 finishing alone cannot unblock T1. A confirmed absence of an effect still requires the safe retry checks in section 9.4.

#### Recovery discovery

Call [JobRecoveryService.discover_candidates](../services/worker/src/services/job_recovery.py) in a short read transaction with a positive `limit` and an initial `after_ticket_id` of `None`. The [repository](../packages/backend_core/repositories/recovery.py) returns at most one candidate per Ticket in ID order. Follow `next_after_ticket_id` until it is `None`, even when a page is empty.

- An unblocked Ticket with an unfinished JobAttempt whose lease has expired can require cleanup, including after a saved result. A live lease prevents discovery.
- An `open` or `in_progress` Ticket with no unfinished Attempt can have a due `retry` or `reconcile` block. PostgreSQL time must reach `not_before` or, when omitted, `created_at`. Manual, malformed and unidentified blocks stay on hold.

Discovery takes no row locks and changes no records. The Worker closes each page transaction and calls `JobRecoveryService.recover_candidate` in a fresh transaction for each candidate. Before changing anything, the service rechecks the Attempt or block ID and current evidence under the Ticket lock. A competing repair or renewed lease makes the candidate stale. A failed repair rolls back independently. Existing manual holds and retry blocks without a source StepRun stay in place. Discovery skips blocks with an existing reconciliation Ticket.

#### Interrupted Step recovery

The polling loop supplies `HandlerRegistry.supports_retry` to `JobRecoveryService`. A direct call to `finalise_expired_attempt_with_running_step` uses the same locked checks and also requires the Ticket ID, Attempt ID and expected State version. Recovery closes the original Attempt and StepRun as `failed` with `lease_expired` diagnostics. The pinned Workflow determines what happens next.

- A `retry` Step requires an explicitly retry-safe handler and remaining `max_retries`. A missing or unsafe handler, exhausted limit, manual policy or unrepresentable delay leaves a manual block. For a `reconcile` Step, the Worker records the hold and requests T2 in the same transaction. A missing active Ticket type leaves the hold in place for a later sweep. Disabling automatic reconciliation or interrupting the investigation itself sends the case to manual review.
- A zero delay permits repair in the same transaction. For a positive `retry_delay_seconds`, the retry block stores `not_before` measured from the failed StepRun's end time. When discovery finds a due block, call `resolve_step_retry(ticket_id=..., block_id=...)` in a fresh transaction. Both paths recheck the exact block, source, ownership, policy, handler, budget and PostgreSQL time before release.
- A successful repair records `step_retry_allowed` and the failed `source_step_run_id` on the original Attempt. It appends a State version resetting only that Step to `idle` and clears the block atomically. Normal execution rechecks eligibility and any reserved response before creating the next Attempt and StepRun with the original operation key.

#### Migration and verification

- Keep existing Alembic history. The State upgrade preserves each current row's ID, Ticket, version, data and creation time. It drops `updated_at` and its trigger and limits the application role to reading and inserting snapshots. Earlier overwritten versions cannot be reconstructed. Downgrade requires at most one snapshot per Ticket and restores `updated_at` from `created_at`.
- Keep the policies `retry`, `reconcile` and `manual`. Use the current block for scheduling, the original Attempt's resolution for Job recovery limits and T2's investigation history for reconciliation limits. For Step retries, count a new committed StepRun following a failed run of the same operation with a verified retry decision. Exclude ordinary waits, duplicate notifications and crashes before Step start.
- **Current Worker.** [JobRecoveryService](../services/worker/src/services/job_recovery.py) handles expired ownership and interrupted Step retries under the Ticket lock. Before or between Steps, or after a saved result, it records `lease_expired` and `expired_ownership_released` on the original failed Attempt. State, StepRuns and outputs stay unchanged in that case. Normal polling runs [investigations](../services/worker/src/services/reconciliation.py) on T2. Each probe has a separate StepRun and private `reconciliation_result` JobOutput. Inconclusive and failed probes can yield until the stored `not_before` time. Unverified results or exhausted limits require review. The [reconciliation repository](../packages/backend_core/repositories/reconciliation.py) saves a verified repair on T1 with T2's Step result in one transaction. Later discovery, claims and closure recheck the saved evidence. Each business integration must supply a read-only probe and independent evidence verifier.
- **Before deployment.** Verify recovery counts across repeated crashes at one version. Before retiring any legacy rows, preserve outstanding delays, used budgets and historical evidence, including reconciliation target links needed for a rollback of `8482c6e65778`. Resolve or safely transfer active investigations.

## 10. Website and dashboard requirements

### Customer-facing MVP

- Home, services/pricing, service area, FAQ, contact and published policies.

#### Joy chat (agreed MVP)

- Quote and booking entry points on the public site open Joy. Customers complete the request within the conversation. Joy collects the property, bathroom count, service type, condition, access details, optional photos, preferred dates and times, frequency for recurring service, and contact details. The conversation can include structured choices and inputs.
- Customers use Joy to review and respond to quotes, book appointments, provide requested information, manage visits and recurring arrangements, lodge complaints, request refunds and leave feedback. Service management covers rescheduling, cancellation, recurring schedule changes and pause/resume. Make the scope of a change explicit, such as “only this appointment” or “this and future appointments.”
- Joy sends structured requests to Flask and shows the status and next action reported by the backend. Show a booking or change as confirmed only when the backend confirms it. When payment is due, direct the customer to hosted payment collection.
- Joy is the MVP website chat interface. Its implementation is open. ElevenAgents conversational AI and voice are expansion features.

#### MyCleaning (agreed MVP)

Customers start sign-in in Joy and verify control of their email address without a password. Successful verification establishes a session linked to the correct `Customer.id`. Flask uses that ID to authorise each request to view or change a record, including when multiple customers share a property. Owner access requires separate role authorisation.

- View the exact quote scope, price, expiry and exclusions. Show when an owner decision or more information is needed.
- Review upcoming visits, appointment times, held and confirmed bookings, payment status, receipts and next actions.
- View recurring arrangements, request history and completion confirmation, and receive invitations to arrange repeat service.
- Open Joy from a record with the relevant quote, appointment or recurring arrangement already in context.

### Owner-facing MVP

- Today/upcoming appointments and calendar, with travel buffers and unavailable periods.
- Customer, property, quote, appointment, recurring arrangement/revision, payment and service-completion detail.
- Exception queue as a view of pending approvals, unanswered InputRequests, unresolved scheduling/payment conflicts, failed execution and complaints; no separate ExceptionQueue entity required.
- Inspect Ticket State and JobAttempt/StepRun/JobOutput timeline; retry/recover only when safe. Preserve evidence and require approval for consequential exceptions.
- Basic service configuration: approved service scope, price, operating hours, cancellation/refund and booking rules, maintained as versioned context/configuration. Exact administrative editor design is open.

## 11. Validation and acceptance tests

Before launch, test with an isolated PostgreSQL/Supabase environment matching production requirements and a pinned CrewAI version. Use Vitest for TypeScript unit/contract tests, pytest for Python unit/integration tests, and Playwright for repeatable browser flows. Interactive Playwright MCP checks and bounded real-model evaluations are separate from the routine automated test suite. No prototype, migration or deployment is claimed by this specification.

| Test | Expected result |
| --- | --- |
| API contracts | Zod/Pydantic accept the same valid wire data and reject malformed inputs, unauthorised references, unsafe coercion and ambiguous omitted/null updates. |
| Database and migrations | Apply reviewed Alembic migrations to a clean local database and an upgrade fixture; verify ORM mappings, database constraints and access policies. Confirm migration history excludes Supabase-managed schemas. |
| Web journeys | Playwright covers a quote request and acceptance in Joy, one-off and recurring booking, service management through Joy from the relevant MyCleaning record, and owner exception handling. Use test data and sandbox or mock payments. |
| MyCleaning sign-in | Sign-in starts in Joy. Successful email verification starts a session for the correct `Customer.id`. Repeat sign-in reaches the same customer record. Failed or expired verification leaves private records inaccessible. |
| First booking | One Ticket has ordered Jobs and immutable State versions. Verify the accepted quote, confirmed appointment and payment outcome. |
| Owner review | Wait for a decision on the original booking. An owner decline stops quoting. An approval permits pricing only with an exact pinned rate. Missing rates produce no Quote. Customer acceptance remains a separate decision. |
| Approval wait/resume | An unanswered AP1 leaves J1 waiting. An authorised decision recorded before or after the wait commit allows one resume using OUT3 and AP1, including after restart. No second approval is sent. |
| Stale response | A decision for an earlier quote revision or a response to a different InputRequest cannot resume the selected Step. |
| Customer declines | The Step records `declined` and the appointment Job stays idle. |
| Payment wait/resume | Verified payment wakes existing Job; no repeated charge; expired hold handled without false confirmation. |
| Failed/unknown outcome | Later Job is blocked; unknown transition fails safely; owner can see the error. |
| Worker interruption | An expired lease blocks a new claim until recovery resolves ownership. Preserve saved stopping results and verify uncertain effects before retrying. |
| Safe retry after repair | The latest snapshot selects no run for the idle Step. Two Workers observe the same resolution. Only one claims the Job and starts a new run with the original operation identity. The failed run remains intact. |
| Verified or uncertain payment | Verified completion publishes the correct Payment reference once and skips the charge. A pending, partial or inconclusive result retains the block and prevents another charge. |
| Direct repair | Preserve the failed Attempt and its diagnostics. Record one resolution on it and clear only its matching block. A rollback leaves the block in place. |
| Repeated interruption at one version | Resolve the newly expired Attempt separately. Preserve the original retry evidence. Only a committed retry StepRun consumes a Step retry. |
| Reconciliation Ticket | Automatic and owner requests for the same block produce one T2. A late T2 result cannot release a replacement block. A crash after applying a result cannot duplicate T1's outputs. |
| Verified completion history | A completed Step selecting a failed run requires the matching resolution and verified T2 evidence. T1's output belongs to its original run. No new T1 Attempt or StepRun is created by reconciliation. |
| Uncertain claim commit | Reload the exact Attempt and verify live ownership before continuing. A rolled-back claim leaves no new Attempt. A committed claim cannot create another owner. |
| Concurrent Workers/events | Two Workers observe the same ready wait. Only one claims it, even if the State version has not changed. Duplicate events cannot repeat a Step or charge. |
| State history | A stale write cannot append a conflicting version. A failed transaction leaves the prior snapshot current and rolls back its associated execution changes. |
| Booking conflict | Two simultaneous requests cannot reserve overlapping capacity; owner can resolve alternative slots. |
| Recurring setup | Accepted terms produce one Service and initial Revision, and expected eligible appointments with correct revision references. |
| Recurring generation rerun | Same occurrences create no duplicate appointments, including after restart and concurrent scheduler execution. |
| One-visit change/cancel | Same appointment/occurrence identity retained; unaffected future recurrence stays on its normal schedule; cancelled occurrence is not recreated. |
| Revision change | Effective periods valid, prior completed visits retain original terms, future generated visits reconciled without duplicate or overlapping bookings. |
| Pause/resume/cancel series | No generation during prohibited periods; resume/cancel respects agreed effective boundary; no unintended catch-up or charges. |
| Calendar edges | Fortnightly/monthly schedules, missing month day and daylight-saving transitions follow approved local calendar rules. |
| Refund, complaint, feedback | Record request/decision, authorised resolution and verified payment outcome; preserve original payment and appointment history. |
| Security | Verify that Flask rejects attempts to read or modify another customer's records or private photos, including when both customers share a property. Test webhook signatures, authorisation and privileged APIs. |
| CrewAI integration | Nested TicketFlow/JobFlow, repeated routing, fresh Flow resume, deterministic handlers and database commits work with the selected version. |

## 12. Launch requirements and non-functional safeguards

- Start with one cleaner and realistic travel/duration capacity. Do not promise a timeslot or instant service without checking current availability.
- Store money in integer minor units with currency. Preserve the agreed quote, payment evidence and applicable tax information. Use a compliant hosted payment flow; never store raw card details.
- Authorise access by customer/property and owner role; enforce server-side access controls and appropriate database row policies. Keep privileged Worker credentials away from browsers. Use HTTPS, protected secrets and limited privileges.
- Collect only necessary customer information and images. Restrict access, define retention/deletion policy and obtain separate permission for marketing use. Do not send unnecessary private data to AI providers.
- Record sufficient logs and error details without exposing secrets or unnecessary customer data. Maintain backups and verify recovery. Monitor stuck Jobs, recurring scheduler failures, payment discrepancies and pending approvals.
- Verify business registration, service-area/insurance requirements, safety, consumer/privacy policies, pricing/tax treatment and cancellation/refund terms before trading. These are launch checks, not legal advice or assertions of compliance.
- Test the first paid appointments and measure actual cleaning/travel time, average price, operating cost, cancellations and repeat demand before major feature expansion.

## 13. Open decisions — review one by one before implementation

| Topic | Decision needed |
| --- | --- |
| Initial Job planning | Whether an initialised plan can ever be extended. Current execution uses the saved plan unchanged. |
| Final schema | Reconcile all 22 entities against latest ERD, including optional links, generic output target validation, Complaint/Feedback relationships, Appointment/Quote references, constraints and indexes. |
| State and execution | Exact status enums, claim/lease design, work discovery, retry limits, version checks, outcome recording and unsuccessful Ticket endings. |
| Provisioning and outputs | Exact resolver keys and validation, multiple expected outputs and output key namespaces. |
| Approval and input requests | Expiry, reminders, repeated requests, decision authority, quote revisions, and what happens when a quote is declined or amended. |
| Appointment and payment | Service duration, travel buffers, cancellation notice/fees, hold expiry, deposit/full/after-service payment, refunds and reconciliation. |
| Recurring generation | Source of scheduled triggers, rolling horizon, exact occurrence identity, system Ticket granularity and conflict/exception handling. |
| Recurring revisions | Statuses and effective-date constraints, future revision activation, amendments to generated appointments, price/scope/schedule agreement. |
| Recurring lifecycle | Pause history storage, already-generated appointments during pause/cancel, resume anchor, monthly/DST rules, missed occurrences and payments. |
| Physical service and notifications | How service completion, reminders, receipts, review requests and recurring visits map onto Ticket plans/Jobs. Media and communication delivery storage details. |
| Joy website chat implementation | Define how the MVP conversation gathers structured inputs, presents actions and shows progress from Flask. |
| MyCleaning sign-in implementation | Choose the authentication provider and email verification mechanism (link or code). Define session expiry, initial linking to existing customer records, and email changes and recovery. |
| Website and integrations | Exact wire schemas and API endpoints, email provider, payment provider confirmation, Railway deployment topology, private storage and n8n boundaries. |
| Development stack | Confirm compatible dependency versions and lockfiles, Supabase connection mode and pool/TLS settings, Alembic migration ownership and deployment procedure, and isolated local/test environments. |
| AI and expansion | Choose and test separate OpenAI conversational and Worker models; ElevenLabs STT, TTS and voice in Custom mode; usage/cost controls; authorised Flask tool contracts; telephony and recording/privacy rules; and the future NeatJoy-controlled full-text/pgvector knowledge retrieval and embedding configuration. Confirm native mobile scope only if expansion is approved. |
| CrewAI prototype | Pin a version and prove the proposed reusable interpreter, nested Flows, approval/payment waits and safe recovery. |

## 14. Suggested build order (proposed)

1. **Foundation:** settle initial Job planning and the latest ERD; establish Docker Compose/local Supabase development, Next.js/TypeScript, Flask, shared SQLAlchemy/psycopg repositories, Alembic migrations, Zod/Pydantic contracts and repeatable tests. Define authorised backend operations and minimal website/owner interface.
2. Implement immutable State snapshots, Workflow interpretation, context loading, execution records, conditional routing, claims and safe pause/resume in the execution prototype. Pass the CrewAI tests.
3. **One-off booking:** deliver the request → quote → acceptance → appointment → payment path through Joy with hosted payment collection, completion, owner exception handling, notifications and reliable recovery. Start passwordless email sign-in in Joy and show booking records in MyCleaning.
4. **Recurring MVP:** finalise generation, revision and lifecycle rules. Implement setup, automatic generation, duplicate prevention, single-visit and future changes, cancellation and pause/resume. Show recurring arrangements in MyCleaning and handle customer actions through Joy. Test calendar and payment behaviour before enabling recurring bookings publicly.
5. **Launch readiness:** validate cancellation/refund/complaint cases, security, backup/recovery, operational policies and real service delivery. Verify reviewed migrations, Railway service deployment, connection limits, secrets, verified webhook configuration and the Vitest/pytest/Playwright checks. Release only the tested features.
6. **Expansion:** extend Joy with ElevenAgents Custom mode for conversational AI and voice, shared NeatJoy-controlled knowledge retrieval when needed, advanced image assessment and optimisations based on customer demand and operational results. Consider broader cleaning services and commercial software after validating the initial business.

The phases are an implementation recommendation, not an agreed calendar or estimate. A limited one-off pilot can precede recurring-service activation; recurring functionality remains part of the proposed MVP scope.

## 15. Cross-channel design contract

When starting another discussion, use this file together with the latest approved ERD if available. Follow section 9.5 for simplified recovery and its migration dependencies. Preserve immutable State snapshots per Ticket with one current version, a pinned Workflow per Job, JSONB Step definitions, registered handlers, inputs, outputs, optional transitions, hybrid provisioning and JobOutput references including Approval. Preserve sequential Jobs, sequential default Step execution with conditional outcomes and database-backed CrewAI TicketFlow/JobFlow. Retain the 22-entity baseline including separate RecurringService and RecurringServiceRevision, distinct Creates and Targets relationships, and the applicable revision on each recurring Appointment.

Use the intended technology stack in section 4.1 for development and the conversational architecture in section 4.3 for expansion. Preserve ElevenAgents Custom mode, the separation between conversational AI and CrewAI business execution, and NeatJoy-controlled knowledge retrieval when needed. Keep exact model selections and expansion-only features separate from the MVP. The selected tools do not replace our agreed execution design. Discuss changes before adopting them. Do not infer new tables, final payment policy, exact recurrence algorithm or a production-ready CrewAI implementation from illustrative examples. Keep the initial design simple, measurable and recoverable. Update this specification whenever new decisions are explicitly agreed.
