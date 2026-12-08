# Auth-course review and reuse boundaries

## Provenance and compatibility

Static review on 2026-10-18 of `C:/Users/ysson/Downloads/next-auth-course-wip-main.zip`. Source paths below are relative to the archive's `next-auth-course-wip-main/` prefix. They identify reference entries, not Confoli implementation. No application scripts, dependency installation, authentication requests, database changes or emails were run.

The manifest and lockfile record Next `15.0.1`, `next-auth` `5.0.0-beta.25`, React `18.3.1`, TypeScript `5.5.4` and Zod `3.23.8`. The package uses `eslint-config-next` `14.2.5` alongside Next 15. It has a `next lint` script but no declared typecheck/test scripts or Vitest/Playwright setup. Treat these as course-era source facts; verify compatible maintained versions before implementation rather than copying pins or claiming a successful build.

## Useful patterns

| Archive entry | Pattern |
| --- | --- |
| `auth.ts` | One NextAuth config exports `handlers`, `signIn`, `signOut`, `auth`; callbacks map the user ID into JWT/session data. |
| `app/api/auth/[...nextauth]/route.ts` | Small GET/POST handler export from central configuration. |
| `app/(logged-in)/layout.tsx` | Server-side session check and login redirect for the page shell. |
| `app/(logged-out)/login/actions.ts`, `app/(logged-in)/logout-button/actions.ts` | Server entry points call the framework's sign-in/sign-out helpers. |
| `app/(logged-in)/change-password/change-password-form/actions.ts` | The mutation checks its own session, validates form data and compares the current password before updating. |
| `app/(logged-out)/password-reset/actions.ts` | Cryptographically random reset token, expiry and a generic UI response for unknown accounts. These are useful ingredients; the handling below needs correction. |

The course uses a custom Credentials flow with direct user/password tables, not a configured Auth.js database adapter. Its registration, reset email and TOTP code are application responsibilities. Do not assume that selecting Auth.js supplies them. [Auth.js Credentials guidance](https://authjs.dev/getting-started/authentication/credentials) explains this boundary.

## Findings to address before reuse

| Finding and source | Required adaptation for the affected feature |
| --- | --- |
| Reset request logs the raw bearer token (`app/(logged-out)/password-reset/actions.ts`, line 61); token values are stored directly in `db/passwordResetTokensSchema.ts`. | Remove sensitive logs. Store a reset-token digest and compare safely; bound and validate requests and keep the account-existence response generic. |
| Reset action validates the token, updates the password, then deletes the token in separate operations (`app/(logged-out)/update-password/update-password-form/actions.ts`, lines 44-77). | Atomically consume an unexpired, unused token and commit the password change so concurrent submissions cannot both succeed. Document existing-session revocation behavior. |
| `get2faSecret` returns an existing seed as a provisioning URI to any valid session; `disable2fa` requires only a session (`app/(logged-in)/my-account/two-factor-auth-form/actions.ts`, lines 10-61 and 107-122). | Do not re-expose an enrolled seed. Protect replacement/disable with recent verification of an enrolled factor or a designed recovery path; rotate/retire seeds appropriately. Store recoverable TOTP seeds encrypted using server-controlled key material. |
| `auth.ts` casts credential fields and token identity; no runtime credential schema or application-level attempt limiting appears in the reviewed login/reset/TOTP flows. | Validate at the authoritative provider/action boundary, enforce bounded attempts and type session claims with module augmentation plus runtime identity checks. UI validation and the pre-login check cannot establish a session. |
| `activate2fa` can return without an explicit success/error when no seed exists; the UI treats absent responses as success and ignores the disable result. | Use discriminated outcomes and update the UI only after confirmed success. Test missing seed, expired session, rejected factor and thrown transport failures. |

`app/(logged-out)/layout.tsx` also logs the whole session, and the factor action logs unused demonstration secrets. Exclude session bodies and all authentication secrets from logs. The course's five-character password minimum is an example, not Confoli's production policy.

`middleware.ts` only re-exports `auth`; the config has no `authorized` policy. Do not infer a global deny rule from that file. Layout redirects improve page navigation, while protected actions/APIs and the Flask data layer still need independent authentication and ownership checks. See [Auth.js resource protection](https://authjs.dev/getting-started/session-management/protecting) and [TypeScript augmentation](https://authjs.dev/getting-started/typescript).

## Confoli integration decisions

Keep one identity authority and canonical account ID across web, Flask, collection records, jobs and future mobile access. Decide how the Python API verifies an authenticated caller and how sessions expire/revoke before exposing private data. An Auth.js session cookie is not automatically valid for Supabase APIs/RLS or Flask; do not forward an unverified browser user ID as authority. If a privileged backend database role bypasses RLS, enforce ownership explicitly.

The source's Neon connection, Drizzle migrations, SMTP provider and custom account features are not selected by this review. Supabase Cloud remains Confoli's database choice. Compare actual implementation/maintenance costs when choosing auth; avoid adding duplicate identity systems. Recovery and MFA safeguards apply if those features are implemented, not as new MVP features.

For custom recovery, verify invalid/expired/replayed tokens and simultaneous submissions; for factor changes, verify recent-auth requirements, seed lifecycle and failed updates. Guidance: [OWASP password recovery](https://cheatsheetseries.owasp.org/cheatsheets/Forgot_Password_Cheat_Sheet.html), [OWASP MFA changes](https://cheatsheetseries.owasp.org/cheatsheets/Multifactor_Authentication_Cheat_Sheet.html). These references guide adaptation; this static review does not certify production readiness.
