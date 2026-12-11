import unittest

from arena import security
from arena.core import ArenaError, AuthError, RateLimited
from arena.security import ValidationError
from arena.tests.util import PASSWORD, new_arena, user


class Passwords(unittest.TestCase):
    def test_hash_and_verify(self):
        h = security.hash_password(PASSWORD)
        scheme, n, r, p, salt, digest = h.split("$")
        self.assertEqual((scheme, n, r, p), ("scrypt", str(2 ** 14), "8", "1"))
        self.assertEqual(len(bytes.fromhex(salt)), 16)
        self.assertNotIn(PASSWORD, h)
        self.assertTrue(security.verify_password(PASSWORD, h))
        self.assertFalse(security.verify_password(PASSWORD + "x", h))
        self.assertFalse(security.verify_password("", h))

    def test_salt_is_per_user(self):
        self.assertNotEqual(security.hash_password(PASSWORD), security.hash_password(PASSWORD))

    def test_verify_never_raises_on_garbage(self):
        for bad in ("", "plain", "scrypt$x$y$z$00$00", "md5$1$1$1$00$00", "scrypt$16384$8$1$zz$zz"):
            self.assertFalse(security.verify_password(PASSWORD, bad))
        self.assertFalse(security.verify_password(None, security.hash_password(PASSWORD)))

    def test_password_rules(self):
        with self.assertRaises(ValidationError):
            security.clean_password("short")
        with self.assertRaises(ValidationError):
            security.clean_password("x" * 500)


class Tokens(unittest.TestCase):
    def test_csrf_is_bound_to_the_cookie(self):
        secret = b"k" * 32
        a, b = security.new_token(), security.new_token()
        self.assertNotEqual(a, b)
        self.assertTrue(security.csrf_ok(secret, a, security.csrf_token(secret, a)))
        self.assertFalse(security.csrf_ok(secret, b, security.csrf_token(secret, a)))
        self.assertFalse(security.csrf_ok(secret, a, None))
        self.assertFalse(security.csrf_ok(secret, None, "x"))
        self.assertFalse(security.csrf_ok(b"other" * 8, a, security.csrf_token(secret, a)))

    def test_sessions_are_stored_hashed(self):
        arena, _, cleanup = new_arena()
        self.addCleanup(cleanup)
        user(arena, "alice")
        token = arena.login("alice", PASSWORD)
        self.assertGreaterEqual(len(token), 43)             # 32 random bytes, base64url
        stored = [r["token_hash"] for r in arena.db.q("SELECT token_hash FROM sessions")]
        self.assertEqual(stored, [security.token_hash(token)])
        self.assertNotIn(token, stored)
        self.assertEqual(arena.session_user(token)["username"], "alice")
        self.assertIsNone(arena.session_user(token + "x"))
        arena.logout(token)
        self.assertIsNone(arena.session_user(token))

    def test_sessions_expire(self):
        arena, clock, cleanup = new_arena()
        self.addCleanup(cleanup)
        user(arena, "alice")
        token = arena.login("alice", PASSWORD)
        clock.tick(8 * 24 * 3600)
        self.assertIsNone(arena.session_user(token))


class Names(unittest.TestCase):
    def test_script_tag_display_name_is_rejected(self):
        for bad in ("<script>alert(1)</script>", "a<b", "x\" onload=\"y", "Bob&amp;", "=cmd|x", "a  b", " ab", "ab", "x" * 25,
                    "javascript:x", "a\nb", "Rob‮ert", "-dash", "tab\tname"):
            with self.assertRaises(ValidationError, msg=bad):
                security.clean_display_name(bad)
        self.assertEqual(security.clean_display_name("  Ada L. 2nd_try-x "), "Ada L. 2nd_try-x")

    def test_reserved_names(self):
        with self.assertRaises(ValidationError):
            security.clean_display_name("Matthiessen Admin")
        self.assertEqual(security.clean_display_name("Matthiessen Admin", admin=True), "Matthiessen Admin")

    def test_usernames(self):
        self.assertEqual(security.clean_username(" Alice_1 "), "alice_1")
        for bad in ("ab", "a b", "a'b", "x" * 21, "<script>", "a;b", None, 5):
            with self.assertRaises(ValidationError):
                security.clean_username(bad)

    def test_numbers(self):
        for bad in (True, "5", None, float("nan"), float("inf"), 0, 1.5, 10 ** 9):
            with self.assertRaises(ValidationError):
                security.clean_number(bad, what="qty", lo=1, hi=100_000, integer=True)
        self.assertEqual(security.clean_number(5.0, what="qty", lo=1, hi=10, integer=True), 5)


class Invites(unittest.TestCase):
    def setUp(self):
        self.arena, self.clock, cleanup = new_arena()
        self.addCleanup(cleanup)

    def signup(self, code, name):
        return self.arena.signup(code, name, f"Name {name}", PASSWORD, ip="1.2.3.4")

    def test_single_use(self):
        code = self.arena.create_invite(1)
        self.assertTrue(self.arena.session_user(self.signup(code, "alice")))
        with self.assertRaises(ArenaError):
            self.signup(code, "bob")
        self.assertIsNone(self.arena.db.one("SELECT 1 FROM users WHERE username = 'bob'"))

    def test_multi_use_stops_at_the_limit(self):
        code = self.arena.create_invite(2)
        self.signup(code, "alice")
        self.signup(code, "bob")
        with self.assertRaises(ArenaError):
            self.signup(code, "carol")
        self.assertEqual(self.arena.db.one("SELECT used FROM invites")["used"], 2)

    def test_unknown_revoked_and_malformed_codes(self):
        code = self.arena.create_invite(5)
        self.arena.revoke_invite(self.arena.db.one("SELECT id FROM invites")["id"])
        for bad in (code, "AAAA-BBBB-CCCC-DDDD", "nope", "", None, "' OR '1'='1"):
            with self.assertRaises((ArenaError, ValidationError)):
                self.signup(bad, "alice")
        self.assertEqual(self.arena.db.one("SELECT COUNT(*) n FROM users")["n"], 0)

    def test_a_failed_signup_does_not_burn_a_use(self):
        code = self.arena.create_invite(2)
        self.signup(code, "alice")
        with self.assertRaises(ArenaError):
            self.signup(code, "alice")                      # username taken
        self.assertEqual(self.arena.db.one("SELECT used FROM invites")["used"], 1)
        self.signup(code, "bob")

    def test_guessing_codes_is_rate_limited(self):
        for _ in range(20):
            with self.assertRaises(ArenaError):
                self.signup("AAAA-BBBB-CCCC-DDDD", "alice")
        code = self.arena.create_invite(1)
        with self.assertRaises(RateLimited):
            self.signup(code, "alice")
        self.clock.tick(3601)
        self.signup(code, "alice")

    def test_signed_up_users_are_never_admins(self):
        code = self.arena.create_invite(1)
        self.signup(code, "alice")
        self.assertEqual(self.arena.db.one("SELECT role FROM users")["role"], "user")


class Logins(unittest.TestCase):
    def setUp(self):
        self.arena, self.clock, cleanup = new_arena()
        self.addCleanup(cleanup)
        user(self.arena, "alice")

    def test_wrong_password_and_unknown_user_look_the_same(self):
        with self.assertRaises(AuthError) as a:
            self.arena.login("alice", "wrong password!")
        with self.assertRaises(AuthError) as b:
            self.arena.login("nobody", "wrong password!")
        self.assertEqual(str(a.exception), str(b.exception))

    def test_rate_limit_per_username(self):
        for i in range(8):
            with self.assertRaises(AuthError):
                self.arena.login("alice", "wrong password!", ip=f"10.0.0.{i}")     # a different address every time
        with self.assertRaises(RateLimited):
            self.arena.login("alice", PASSWORD, ip="10.9.9.9")                      # even the right password waits
        self.clock.tick(15 * 60 + 1)
        self.assertTrue(self.arena.login("alice", PASSWORD, ip="10.9.9.9"))

    def test_rate_limit_per_ip(self):
        for i in range(30):
            with self.assertRaises(AuthError):
                self.arena.login(f"user{i}", "wrong password!", ip="6.6.6.6")
        with self.assertRaises(RateLimited):
            self.arena.login("alice", PASSWORD, ip="6.6.6.6")
        self.assertTrue(self.arena.login("alice", PASSWORD, ip="7.7.7.7"))          # other addresses are unaffected

    def test_sql_injection_in_username_is_harmless(self):
        for evil in ("' OR '1'='1", "alice' --", "alice'; DROP TABLE users; --", "\" OR 1=1 --", "admin'/*"):
            with self.assertRaises(AuthError):
                self.arena.login(evil, PASSWORD, ip=evil)
            with self.assertRaises(ValidationError):
                self.arena.create_user(evil, "Fine Name", PASSWORD)
        self.assertEqual(self.arena.db.one("SELECT COUNT(*) n FROM users")["n"], 1)
        self.assertTrue(self.arena.login("alice", PASSWORD, ip="8.8.8.8"))          # table intact, real login still works
        # Text that is allowed to contain quotes is stored as data, not run.
        self.arena.create_invite(1, note="x'); DROP TABLE invites; --")
        self.assertEqual(self.arena.db.one("SELECT note FROM invites")["note"], "x'); DROP TABLE invites; --")

    def test_disabled_user_is_locked_out(self):
        token = self.arena.login("alice", PASSWORD)
        uid = self.arena.db.one("SELECT id FROM users")["id"]
        self.arena.set_disabled(uid, True)
        self.assertIsNone(self.arena.session_user(token))
        with self.assertRaises(AuthError):
            self.arena.login("alice", PASSWORD)
        self.arena.set_disabled(uid, False)
        self.assertTrue(self.arena.login("alice", PASSWORD))


if __name__ == "__main__":
    unittest.main()
