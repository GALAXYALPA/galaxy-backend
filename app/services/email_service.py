import smtplib
import ssl
from email.message import EmailMessage

from app.core.config import settings


def send_password_reset_email(
    recipient_email: str,
    reset_token: str,
) -> None:
    reset_url = (
        f"{settings.FRONTEND_URL.rstrip('/')}"
        f"/reset-password?token={reset_token}"
    )

    message = EmailMessage()

    message["Subject"] = "Reset your Alpha Galaxy password"
    message["From"] = (
        f"{settings.SMTP_FROM_NAME} "
        f"<{settings.SMTP_FROM_EMAIL}>"
    )
    message["To"] = recipient_email

    message.set_content(
        f"""Hello,

We received a request to reset your Alpha Galaxy password.

Use the link below to create a new password:

{reset_url}

This link expires in 30 minutes and can only be used once.

If you did not request a password reset, you can safely ignore this email.

Regards,
Alpha Galaxy
"""
    )

    send_message(message)


def send_email_change_challenge(recipient: str, challenge: str) -> None:
    message = EmailMessage()
    message["Subject"] = "Verify your ALPA GALAXY email address"
    message["From"] = settings.SMTP_FROM_EMAIL
    message["To"] = recipient
    message.set_content(f"Enter this code in your signed-in ALPA GALAXY profile: {challenge}\nIt expires in 15 minutes.")
    send_message(message)


def send_message(message: EmailMessage) -> None:
    with smtplib.SMTP(
        settings.SMTP_HOST,
        settings.SMTP_PORT,
        timeout=30,
    ) as smtp:
        smtp.starttls(context=ssl.create_default_context())

        smtp.login(
            settings.SMTP_USERNAME,
            settings.SMTP_PASSWORD,
        )

        smtp.send_message(message)