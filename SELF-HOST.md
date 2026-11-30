# Run the local API

Run these commands from the directory containing `compose.yaml`. The tested profile requires Docker Compose with Linux containers, outbound access to package and image registries on first build, and a free loopback port. Only the API port is published. The database lives in a project-specific volume. The test schema is the schema-only base used by upstream's backend tests.

1. Copy `.env.example` to `.env`. Generate two independent random 32-byte hex values, one each for `DB_PASSWORD` and `SESSION_SECRET`. For example, run `openssl rand -hex 32` twice. Save the values locally. The Compose file requires both. Change `API_PORT` if 18081 is occupied.
2. Start the services and wait for database initialization.

   ```sh
   docker compose -p parcel-local up -d --build
   docker compose -p parcel-local ps
   ```

3. Check the API and the database connection. Adjust the port below if changed.

   ```sh
   curl -fsS http://127.0.0.1:18081/healthz
   curl -fsS http://127.0.0.1:18081/api/runtime/status
   curl -fsS http://127.0.0.1:18081/api/sources
   ```

   Health is a process check. Runtime status should report mode `postgres`, database ready, and zero property rows on first start. Interactive API documentation is available at `/docs`. The sample has no collector schedule, payment key, outbound delivery configuration or private market mount. HTTP cookies in this profile are configured for loopback use.

4. To repeat the focused tests against this disposable local database, copy the test directory into the API container and point the fixture at the local DSN. The tests create and remove isolated schemas.

   ```sh
   docker compose -p parcel-local cp source/backend/tests api:/tmp/tests
   docker compose -p parcel-local exec -T api sh -c 'PARCELSIGNAL_TEST_DATABASE_URL="$PARCELSIGNAL_DATABASE_URL" PYTHONPATH=/app python -m pytest -q /tmp/tests/test_sources.py /tmp/tests/test_runtime.py'
   ```

5. Stop the stack with `docker compose -p parcel-local down`. The volume retains local state. For a repeat of first-start validation, use another Compose project name and a free port. The base schema is loaded only when PostgreSQL initializes a fresh volume.
