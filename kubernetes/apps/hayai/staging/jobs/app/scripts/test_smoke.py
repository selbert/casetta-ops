"""Unit tests for staging smoke Mailpit recovery capture.

Run from this directory with:
    python3 -m unittest test_smoke.py

Intentionally not listed in the jobs kustomization ConfigMap
generator, so it is not deployed to the cluster.
"""
import unittest

import smoke


class PortalAdminPkTest(unittest.TestCase):
    def test_existing_user_pk(self):
        users = [{"username": "staging-company-01-viewer",
                  "authentikUserPk": 11},
                 {"username": "staging-company-01-admin",
                  "authentikUserPk": 12}]
        self.assertEqual(smoke.portal_admin_pk(users), 12)

    def test_missing_user(self):
        self.assertIsNone(smoke.portal_admin_pk([]))
        self.assertIsNone(smoke.portal_admin_pk({"code": "X"}))


class MailpitRecipientCountTest(unittest.TestCase):
    def test_counts_only_recipient(self):
        messages = [
            {"To": [{"Address": "staging-company-01-admin@staging.invalid"}]},
            {"To": [{"Address": "staging-company-02-admin@staging.invalid"}]},
            {"To": [{"Address": "staging-company-01-admin@staging.invalid"}]},
        ]
        self.assertEqual(smoke.mailpit_recipient_count(messages), 2)
        self.assertEqual(smoke.mailpit_recipient_count([]), 0)


class MailpitClearedTest(unittest.TestCase):
    def test_cleared_empty_inbox(self):
        self.assertTrue(smoke.mailpit_cleared(200, 200, []))

    def test_delete_failure_fails_closed(self):
        self.assertFalse(smoke.mailpit_cleared(500, 200, []))

    def test_nonempty_inbox_fails_closed(self):
        # Regression: 50 accumulated recovery mails cap the count.
        messages = [{"To": [{"Address":
                     "staging-company-01-admin@staging.invalid"}]}] * 50
        self.assertFalse(smoke.mailpit_cleared(200, 200, messages))

    def test_list_failure_fails_closed(self):
        self.assertFalse(smoke.mailpit_cleared(200, 503, []))


if __name__ == "__main__":
    unittest.main()
