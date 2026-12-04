# Live browser view

The run detail page opens a view-only WebSocket at
`/projects/{project_id}/environments/{environment_id}/runs/{run_id}/live`.
The backend verifies the user's session and project membership, confirms the
run is active, and relays CDP screencast frames from AIService. The AIService
WebSocket remains protected by the backend-to-AIService service token.

## Deployment requirements

- Apply the new migration with `alembic upgrade head`. It adds the encrypted
  AIService affinity cookie to `blindspot.dispatches`.
- Enable Cloud Run session affinity on AIService. The backend saves the
  affinity cookie returned when AIService accepts the job and reuses it when
  opening the viewer connection. Without affinity, Cloud Run may route the
  viewer to an instance that does not own the run's browser.
- Keep `AI_SERVICE_URL` configured to the AIService Cloud Run origin and keep
  `AI_SERVICE_TOKEN` identical in BE and AIService.
- Allow the frontend's exact origin in `AUTH_FRONTEND_ORIGINS`; the live
  WebSocket checks the `Origin` header as well as the user's session.

The stream is view-only. It is available only while the run is running and
stops when the run finishes, fails, is cancelled, or the viewer leaves.
