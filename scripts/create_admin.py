import getpass
import re

from email_validator import EmailNotValidError, validate_email
from sqlalchemy import select

from app.auth.security import hash_password
from app.database.database import SessionLocal
from app.models.admin import Admin
from app.models.admin_audit_log import AdminAuditLog


def normalize_admin_email(value: str) -> str:
    try:
        return validate_email(value.strip(), check_deliverability=False).normalized.lower()
    except EmailNotValidError as exc:
        raise ValueError("Enter a valid administrator email address.") from exc


def validate_admin_password(value: str) -> None:
    if (len(value) < 14 or len(value) > 1024 or not re.search(r"[a-z]", value)
            or not re.search(r"[A-Z]", value) or not re.search(r"[0-9]", value)
            or not re.search(r"[^A-Za-z0-9]", value)):
        raise ValueError("Use at least 14 characters with upper/lowercase letters, a number, and a symbol.")


def main():
    print("=== Alpha Galaxy Admin Creation ===")

    try:
        email = normalize_admin_email(input("Admin email: "))
    except ValueError as exc:
        print(f"Error: {exc}")
        return
    first_name = input("First name: ").strip()
    last_name = input("Last name: ").strip()
    if not first_name or not last_name or len(first_name) > 100 or len(last_name) > 100:
        print("Error: enter a first and last name of at most 100 characters each.")
        return

    password = getpass.getpass("Admin password: ")
    confirm_password = getpass.getpass("Confirm password: ")

    if password != confirm_password:
        print("Error: passwords do not match.")
        return
    try:
        validate_admin_password(password)
    except ValueError as exc:
        print(f"Error: {exc}")
        return

    try:
        with SessionLocal.begin() as db:
            if db.scalar(select(Admin.id).where(Admin.email == email)):
                raise ValueError("An admin with this email already exists.")

            admin = Admin(email=email, password_hash=hash_password(password),
                          first_name=first_name, last_name=last_name,
                          role="super_admin", is_active=True)
            db.add(admin)
            db.flush()
            db.add(AdminAuditLog(
                admin_id=admin.id,
                action="bootstrap_create_super_admin",
                resource_type="admin",
                resource_id=str(admin.id),
                description="Super administrator provisioned using the local bootstrap command.",
                extra_data={"role": "super_admin", "is_active": True},
            ))
            # Materialize only scalar values before the transaction closes. ORM
            # instances are detached at this point and may have expired fields.
            created_admin = {
                "id": admin.id,
                "email": admin.email,
                "role": admin.role,
                "is_active": admin.is_active,
            }

        print()
        print("Admin created successfully.")
        print(f"ID: {created_admin['id']}")
        print(f"Email: {created_admin['email']}")
        print(f"Role: {created_admin['role']}")
        print(f"Active: {created_admin['is_active']}")

    except ValueError as exc:
        print(f"Error: {exc}")


if __name__ == "__main__":
    main()
