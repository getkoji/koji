/**
 * A fresh, migrated Postgres database for one test file.
 *
 * With `KOJI_TEST_DATABASE_URL` set, the database is created on that server and
 * dropped by `stop()`. Set it where tests run without Docker; its user must be
 * a superuser. Without the variable, a Postgres container is started through
 * Testcontainers, which needs Docker.
 *
 * Each file gets its own database either way, so files that run in parallel
 * never see each other's rows. The `app_user` role belongs to the whole server,
 * so it is created here, under a lock, before the database is migrated: two
 * files creating it at the same moment would otherwise collide.
 *
 *     const pg = await startTestDatabase();
 *     const db = createDb(pg.url);        // superuser: RLS does not apply
 *     const appDb = createDb(pg.appUrl);  // app_user: RLS applies
 *     ...
 *     await pg.stop();
 */
import { randomUUID } from "node:crypto";

import postgres from "postgres";

import { runMigrations } from "./migrate";

export interface TestDatabase {
  /** The database as a superuser. */
  url: string;
  /** The same database as the non-superuser `app_user`. */
  appUrl: string;
  /** Drop the database, or stop the container. */
  stop(): Promise<void>;
}

const APP_USER = "app_user";

/** An arbitrary key for the lock that serialises role setup across files. */
const ROLE_LOCK = 4_271_903;

export async function startTestDatabase(): Promise<TestDatabase> {
  const server = process.env.KOJI_TEST_DATABASE_URL;
  const test = server ? await createOn(server) : await startContainer();
  try {
    await runMigrations(test.url);
  } catch (err) {
    await test.stop();
    throw err;
  }
  return test;
}

async function createOn(server: string): Promise<TestDatabase> {
  const name = `koji_test_${randomUUID().replace(/-/g, "")}`;
  const admin = postgres(server, { max: 1, prepare: false, onnotice: () => {} });
  try {
    const rows = await admin<{ superuser: string }[]>`
      SELECT current_setting('is_superuser') AS superuser`;
    if (rows[0]?.superuser !== "on") {
      throw new Error("KOJI_TEST_DATABASE_URL must connect as a superuser");
    }
    await ensureAppUser(admin);
    await admin.unsafe(`CREATE DATABASE ${name}`);
  } finally {
    await admin.end({ timeout: 5 });
  }
  const url = withDatabase(server, name);
  return {
    url,
    appUrl: asAppUser(url),
    async stop() {
      const drop = postgres(server, { max: 1, prepare: false, onnotice: () => {} });
      try {
        await drop.unsafe(`DROP DATABASE IF EXISTS ${name} WITH (FORCE)`);
      } finally {
        await drop.end({ timeout: 5 });
      }
    },
  };
}

async function startContainer(): Promise<TestDatabase> {
  const { PostgreSqlContainer } = await import("@testcontainers/postgresql");
  const container = await new PostgreSqlContainer("postgres:17-alpine")
    .withDatabase("koji_test")
    .withUsername("postgres")
    .withPassword("postgres")
    .start();
  const url = container.getConnectionUri();
  const admin = postgres(url, { max: 1, prepare: false, onnotice: () => {} });
  try {
    await ensureAppUser(admin);
  } finally {
    await admin.end({ timeout: 5 });
  }
  return {
    url,
    appUrl: asAppUser(url),
    async stop() {
      await container.stop();
    },
  };
}

/**
 * Create `app_user` if it is missing and let the superuser act as it. An
 * advisory lock is held by one session of the server at a time, so files
 * starting together take turns. Roles are server-wide, and `IF NOT EXISTS`
 * alone still lets two sessions both see no role and both create it.
 */
async function ensureAppUser(admin: ReturnType<typeof postgres>): Promise<void> {
  await admin.begin(async (tx) => {
    await tx`SELECT pg_advisory_xact_lock(${ROLE_LOCK})`;
    await tx.unsafe(`
      DO $$ BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '${APP_USER}') THEN
          CREATE ROLE ${APP_USER} LOGIN PASSWORD '${APP_USER}' NOSUPERUSER NOINHERIT NOCREATEDB NOCREATEROLE;
        END IF;
      END $$;
      GRANT ${APP_USER} TO CURRENT_USER;
    `);
  });
}

function withDatabase(server: string, name: string): string {
  const u = new URL(server);
  u.pathname = `/${name}`;
  return u.toString();
}

function asAppUser(url: string): string {
  const u = new URL(url);
  u.username = APP_USER;
  u.password = APP_USER;
  return u.toString();
}
