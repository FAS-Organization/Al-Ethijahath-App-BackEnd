# Employee dashboard trial (sjd-branch)

The branch enables a Django Unfold employee admin using the existing Django
admin site, registrations, forms, permissions, workflow action URLs and
document storage. No schema or data migration is required.

From the directory containing manage.py:

    python -m pip install -r requirements.txt
    python manage.py check
    python manage.py collectstatic --noinput
    python manage.py runserver

Open http://127.0.0.1:8000/admin/ with an existing staff login.
The overview shows live, permission-scoped counts and recent active equipment
jobs. Open a workspace via the overview or the Service workspace list.
Existing model screens and the full application list remain available.
The workspace gathers existing related records and actions; business operations
continue to execute through the existing admin or workflow views.
Invoice sections refer to the parent job, not a single machine's invoice lines.
PDF downloads continue to use the authenticated staff-file handler.

## Switch back without a database change

Set STAFF_UNFOLD_ENABLED=False in backend/.env (or the process environment)
and restart Django. Remove the override or set it to True to re-enable the
experiment. Run collectstatic again if deploying with DEBUG=False.

## Verification

    python manage.py test web.test_staff_dashboard
    python manage.py test web

Test the classic admin in a separate process with STAFF_UNFOLD_ENABLED=False.
Run with a test database. Existing users, account permissions and records are
not reset. No frontend changes or new notification delivery behavior are needed.
