"""Apply approved additive migrations without printing credential-bearing errors."""
import json
import os


def main():
    try:
        from alembic import command
        from alembic.config import Config
        command.upgrade(Config("alembic.ini"), "head")
        os.environ.setdefault("DJANGO_SETTINGS_MODULE", "django_project.settings")
        import django
        django.setup()
        from django.core.management import call_command
        call_command("migrate", interactive=False, verbosity=0)
        print(json.dumps({"alembic": "up_to_date", "django": "up_to_date"}))
    except Exception as error:
        print(json.dumps({"migrations_ok": False, "error_type": type(error).__name__}))
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
