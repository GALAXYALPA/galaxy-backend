import unittest

from scripts.create_admin import normalize_admin_email, validate_admin_password


class AdminBootstrapValidationTests(unittest.TestCase):
    def test_email_is_normalized_and_invalid_email_rejected(self):
        self.assertEqual(normalize_admin_email("  Owner@Example.com  "), "owner@example.com")
        with self.assertRaises(ValueError):
            normalize_admin_email("not-an-email")

    def test_bootstrap_password_requires_length_and_character_classes(self):
        validate_admin_password("VerySecure-Passphrase-2026!")
        for value in ("shortA1!", "lowercase-password-only", "NoNumbers-Password!", "NoSymbols2026Password"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_admin_password(value)


if __name__ == "__main__":
    unittest.main()
