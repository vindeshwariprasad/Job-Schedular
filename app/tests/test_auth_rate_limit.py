"""Auth rate-limit tests.

Auth rate limiting was moved from inline code in api/auth.py to the
centralized RateLimitMiddleware in main.py (Step 9).

Tests for auth-endpoint rate limiting now live in test_rate_limit_headers.py
(TestAuthEndpoints class).  This file is kept as a placeholder to avoid
breaking any CI references.
"""
