"""
One-time iCloud login for the Reminders MCP server.

Asks for the Apple ID password (hidden) and the 2FA code, then saves a
*trusted* iCloud session in ICLOUD_SESSION_DIR. The password is used only
for this login and is never written to disk.

Usage:
    python login.py            # interactive login
    python login.py --check    # exit 0 if the saved session still works
"""

import os

os.environ.setdefault("PYTHON_KEYRING_BACKEND", "keyring.backends.null.Keyring")

import getpass
import sys

from pyicloud import PyiCloudService
from pyicloud.exceptions import PyiCloudException, PyiCloudFailedLoginException

APPLE_ID = os.environ.get("APPLE_ID", "").strip().lower()
SESSION_DIR = os.environ.get("ICLOUD_SESSION_DIR", os.path.expanduser("~/.reminders-mcp"))


def check() -> int:
    try:
        api = PyiCloudService(APPLE_ID, None, cookie_directory=SESSION_DIR, refresh_interval=None)
        if api.requires_2fa or api.requires_2sa or not api.is_trusted_session:
            print("SESSION_EXPIRED: not trusted")
            return 1
        n = sum(1 for l in api.reminders.lists() if not l.deleted)
        print(f"SESSION_OK: {n} lists")
        return 0
    except PyiCloudException as e:
        print(f"SESSION_EXPIRED: {type(e).__name__}")
        return 1


def login() -> int:
    apple_id = APPLE_ID or input("Apple ID: ").strip().lower()
    print(f"Apple ID: {apple_id}")
    password = getpass.getpass("Contraseña de Apple (la normal, no se ve al teclear): ")
    try:
        api = PyiCloudService(apple_id, password, cookie_directory=SESSION_DIR, refresh_interval=None)
    except PyiCloudFailedLoginException:
        print("Apple rechazó el correo o la contraseña. Nada guardado.")
        return 1
    finally:
        password = None  # noqa: F841 — drop the reference as soon as possible

    if api.security_key_names:
        print("Tu cuenta pide llave de seguridad física; este script no la soporta.")
        return 1

    if api.requires_2fa:
        api.request_2fa_code()
        code = input("Código de 6 dígitos que te llegó al iPhone/Mac: ").strip().replace(" ", "")
        if not api.validate_2fa_code(code):
            print("Código incorrecto o vencido. Vuelve a correr el comando.")
            return 1
    elif api.requires_2sa:
        print("Tu cuenta usa verificación en dos pasos antigua (2SA); no soportada.")
        return 1

    if not api.is_trusted_session and not api.trust_session():
        print("Apple no marcó la sesión como confiable; puede pedir 2FA otra vez pronto.")

    lists = [l.title for l in api.reminders.lists() if not l.deleted and not l.is_group]
    print("OK. Tus listas de Recordatorios: " + (", ".join(lists) or "(ninguna)"))
    return 0


if __name__ == "__main__":
    sys.exit(check() if "--check" in sys.argv else login())
