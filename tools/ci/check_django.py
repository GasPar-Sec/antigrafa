"""Django's own security checks ("manage.py check --deploy") on the web interface.

There is no manage.py: the settings are built from the [web] section of the
configuration (src/antigrafa/web/settings.py). This script builds them with the default
[web] section and a temporary data directory, then runs the checks. Any warning fails.

Usage: python tools/ci/check_django.py      (needs the web extra: pip install -e ".[web]")
"""

import sys
import tempfile
from pathlib import Path

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import SystemCheckError

from antigrafa.config import WebConfig
from antigrafa.web.settings import build

# Warnings that do not apply here, each with its reason
NOT_APPLICABLE = {
    # HSTS: the default certificate is self-signed, and a browser that remembers HSTS
    # refuses it with no way to accept it: the user would be locked out
    "security.W004",
    # Redirect HTTP to HTTPS: the server only listens in HTTPS (src/antigrafa/web/server.py)
    "security.W008",
}


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="antigrafa-django-") as tmp:
        web = WebConfig(data_dir=str(Path(tmp) / "web"))
        settings.configure(**build(web, "antigrafa.toml"), SILENCED_SYSTEM_CHECKS=sorted(NOT_APPLICABLE))
        import django

        django.setup()
        try:
            call_command("check", deploy=True, fail_level="WARNING")
        except SystemCheckError as exc:
            print(exc, file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
