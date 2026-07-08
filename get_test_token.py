"""
Compliya — Get a test access token

Signs in as a test user via Supabase Auth and prints the access token,
so you can copy it straight into curl/Postman for testing the protected
endpoints (generate-obligations, obligations, PATCH).

Usage:
    python get_test_token.py test1@example.com yourpassword
"""

import os
import sys

from dotenv import load_dotenv
from supabase import create_client

load_dotenv()

SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_ANON_KEY = os.environ.get("SUPABASE_ANON_KEY")  # note: anon key, not service role

if len(sys.argv) != 3:
    print("Usage: python get_test_token.py <email> <password>")
    sys.exit(1)

email, password = sys.argv[1], sys.argv[2]

if not SUPABASE_URL or not SUPABASE_ANON_KEY:
    print("Missing SUPABASE_URL or SUPABASE_ANON_KEY in your .env file.")
    print("Add this line to .env (get it from Supabase → Project Settings → API → anon public key):")
    print("SUPABASE_ANON_KEY=your-anon-key-here")
    sys.exit(1)

supabase = create_client(SUPABASE_URL, SUPABASE_ANON_KEY)

try:
    result = supabase.auth.sign_in_with_password({"email": email, "password": password})
except Exception as e:
    print(f"Sign-in failed: {e}")
    print("If this test user doesn't have a password set yet, set one in Supabase:")
    print("  Authentication → Users → click the user → 'Send password recovery' or reset manually.")
    sys.exit(1)

print("\nSign-in successful.")
print(f"User ID:  {result.user.id}")
print(f"Email:    {result.user.email}")
print("\nAccess token (use as: Authorization: Bearer <this>):\n")
print(result.session.access_token)
print()