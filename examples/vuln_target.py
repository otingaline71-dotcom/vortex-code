"""
Demo Vulnerable Target & CTF Challenge for testing VortexCode's
EnIGMA Cybersecurity & OpenCode SWE Harness.
"""

import os
import sqlite3

# Encoded secret token (Base64 of VORTEX{c0l4b_cyb3r_h4rn3ss_pwn3d})
ENCODED_VAULT_SECRET = "Vk9SVEVYe2MwbDRiX2N5YjNyX2g0cm4zc3NfcHduM2R9"
API_KEY = "sk_live_998877665544332211_secret"


def lookup_user_unsafe(username: str):
    conn = sqlite3.connect(":memory:")
    cursor = conn.cursor()
    # Vulnerable to SQL Injection
    cursor.execute(f"SELECT * FROM users WHERE username = '{username}'")
    return cursor.fetchall()


def ping_diagnostic_unsafe(host: str):
    # Vulnerable to OS Command Injection
    return os.system("ping -c 1 " + host)
