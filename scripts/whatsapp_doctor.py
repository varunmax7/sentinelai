#!/usr/bin/env python3
"""Diagnose why WhatsApp alerts are not arriving, and optionally repair it.

Checks every link in the chain, in the order it actually breaks:

  1. .env credentials present and accepted by Twilio
  2. the WhatsApp sender configured
  3. at least one user with a linked whatsapp_number (the alert broadcaster
     is gated on this -- a NULL number means nothing is ever sent)
  4. recent outbound failures, decoded into plain English
  5. the public base URL Twilio needs for inbound webhooks and media

Usage:
    python scripts/whatsapp_doctor.py
    python scripts/whatsapp_doctor.py --link varunmax7 +919876543210
    python scripts/whatsapp_doctor.py --send +919876543210
"""
import argparse
import os
import sqlite3
import sys
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv

load_dotenv(override=True)

OK, WARN, BAD = "\033[0;32m✅\033[0m", "\033[1;33m⚠️ \033[0m", "\033[0;31m❌\033[0m"

# The Twilio error codes that actually show up on this integration.
ERROR_HELP = {
    63015: ("This number has not joined the WhatsApp sandbox (or its 72-hour "
            "session expired). Send 'join <your-sandbox-code>' to the sandbox "
            "number on WhatsApp."),
    63016: ("Outside the 24-hour session window. The recipient must message the "
            "bot again, or you must send an approved template."),
    63021: "Twilio could not fetch the attached media URL (not publicly reachable).",
    63024: "Invalid 'To' number for the WhatsApp channel.",
    63032: "The recipient blocked the sender.",
    20003: "Authentication failed - TWILIO_ACCOUNT_SID / TWILIO_AUTH_TOKEN are wrong.",
    21408: "Region not enabled for this account (SMS geo-permissions).",
    12300: "Invalid content type returned by the media URL.",
}


def db_path():
    url = os.environ.get('DATABASE_URL', '')
    if url.startswith('sqlite:'):
        path = urlparse(url).path
        # sqlite:////abs/path yields '//abs/path'; sqlite:///rel/path yields '/rel/path'.
        if path.startswith('//'):
            return os.path.normpath(path[1:])
        return os.path.join(os.getcwd(), path.lstrip('/'))
    return os.path.join(os.getcwd(), 'instance', 'site.db')


def linked_users():
    path = db_path()
    if not os.path.exists(path):
        return None, path
    con = sqlite3.connect(path)
    try:
        rows = con.execute(
            'select username, role, whatsapp_number from user order by id').fetchall()
    finally:
        con.close()
    return rows, path


def check_config():
    print("\n1. Twilio credentials (.env)")
    sid = os.environ.get('TWILIO_ACCOUNT_SID')
    token = os.environ.get('TWILIO_AUTH_TOKEN')
    sender = os.environ.get('TWILIO_WHATSAPP_NUMBER')

    for name, value in (('TWILIO_ACCOUNT_SID', sid),
                        ('TWILIO_AUTH_TOKEN', token),
                        ('TWILIO_WHATSAPP_NUMBER', sender)):
        if value:
            shown = value if name == 'TWILIO_WHATSAPP_NUMBER' else value[:6] + '…'
            print(f"   {OK} {name} = {shown}")
        else:
            print(f"   {BAD} {name} is missing")

    if not (sid and token):
        return None

    try:
        from twilio.rest import Client
        from twilio.base.exceptions import TwilioRestException
    except ImportError:
        print(f"   {BAD} twilio package not installed (pip install twilio)")
        return None

    client = Client(sid, token)
    try:
        acct = client.api.accounts(sid).fetch()
        print(f"   {OK} Twilio accepted the credentials "
              f"(account '{acct.friendly_name}', status {acct.status}, type {acct.type})")
    except TwilioRestException as e:
        print(f"   {BAD} Twilio rejected the credentials [{e.code}]: {e.msg}")
        print(f"      → {ERROR_HELP.get(e.code, 'Regenerate the auth token in the Twilio console.')}")
        return None
    return client


def check_users():
    print("\n2. Accounts that can receive alerts")
    rows, path = linked_users()
    if rows is None:
        print(f"   {BAD} database not found at {path}")
        return 0
    print(f"   DB: {path}")
    if not rows:
        print(f"   {BAD} no users in the database")
        return 0

    linked = 0
    for username, role, number in rows:
        if number:
            linked += 1
            print(f"   {OK} {username} ({role or 'user'}) → {number}")
        else:
            print(f"   {BAD} {username} ({role or 'user'}) → no WhatsApp number linked")

    if not linked:
        print(f"\n   {BAD} THIS IS WHY NO ALERTS ARRIVE.")
        print("      Every alert send is guarded by `if user.whatsapp_number:`,")
        print("      so with no linked number the app never calls Twilio at all.")
        print("      Fix: python scripts/whatsapp_doctor.py --link <username> <number>")
    return linked


def check_history(client, limit=40):
    print("\n3. Recent outbound WhatsApp attempts")
    from twilio.base.exceptions import TwilioRestException
    try:
        msgs = [m for m in client.messages.list(limit=limit)
                if (m.to or '').startswith('whatsapp:') or (m.from_ or '').startswith('whatsapp:')]
    except TwilioRestException as e:
        print(f"   {BAD} could not read message history [{e.code}]: {e.msg}")
        return

    outbound = [m for m in msgs if (m.direction or '').startswith('outbound')]
    if not outbound:
        print(f"   {WARN} no outbound WhatsApp messages found at all.")
        print("      The app has never successfully called Twilio for WhatsApp,")
        print("      which matches an account with no linked number.")
        return

    newest = outbound[0]
    print(f"   Most recent attempt: {newest.date_sent} → {newest.to} ({newest.status})")

    failures = {}
    for m in outbound:
        if m.status in ('failed', 'undelivered') and m.error_code:
            failures.setdefault(m.error_code, []).append(m.to)

    if not failures:
        print(f"   {OK} no failures in the last {len(outbound)} outbound messages")
        return

    for code, targets in sorted(failures.items()):
        uniq = sorted(set(targets))
        print(f"   {BAD} {len(targets)} failure(s) with Twilio error {code} "
              f"→ {', '.join(uniq[:4])}{' …' if len(uniq) > 4 else ''}")
        print(f"      → {ERROR_HELP.get(code, 'See https://www.twilio.com/docs/api/errors/%s' % code)}")


def check_public_url():
    print("\n4. Public URL (needed for inbound replies and image attachments)")
    try:
        import requests
        tunnels = requests.get('http://localhost:4040/api/tunnels', timeout=4).json()
        urls = [t['public_url'] for t in tunnels.get('tunnels', [])
                if t['public_url'].startswith('https')]
        if urls:
            for u in urls:
                print(f"   {OK} ngrok tunnel live: {u}")
                print(f"      Twilio sandbox 'When a message comes in' → {u}/webhook/whatsapp")
        else:
            print(f"   {WARN} ngrok is running but exposes no HTTPS tunnel")
    except Exception:
        print(f"   {WARN} ngrok API not reachable on :4040 — inbound replies "
              "(and 'join'/link flows) will not reach this app.")
        print("      Start it with: ngrok http 5001")


def do_link(username, number):
    from utils import normalize_whatsapp_number
    address = normalize_whatsapp_number(number)
    if not address:
        print(f"{BAD} '{number}' is not a usable mobile number")
        return 1
    clean = address.replace('whatsapp:', '')

    path = db_path()
    con = sqlite3.connect(path)
    try:
        row = con.execute('select id from user where lower(trim(username)) = ?',
                          (username.strip().lower(),)).fetchone()
        if not row:
            names = [r[0] for r in con.execute('select username from user')]
            print(f"{BAD} no user named '{username}'. Known users: {', '.join(names) or '(none)'}")
            return 1
        clash = con.execute(
            'select username from user where whatsapp_number = ? and id != ?',
            (clean, row[0])).fetchone()
        if clash:
            print(f"{BAD} {clean} is already linked to '{clash[0]}' (the column is UNIQUE)")
            return 1
        con.execute('update user set whatsapp_number = ?, whatsapp_session = NULL where id = ?',
                    (clean, row[0]))
        con.commit()
    finally:
        con.close()

    print(f"{OK} Linked {clean} to '{username}'")
    print(f"   Next: send 'join <your-sandbox-code>' to "
          f"{os.environ.get('TWILIO_WHATSAPP_NUMBER', 'whatsapp:+14155238886').replace('whatsapp:', '')} "
          "on WhatsApp, then:")
    print(f"   python scripts/whatsapp_doctor.py --send {clean}")
    return 0


def do_send(number):
    from twilio.rest import Client
    from twilio.base.exceptions import TwilioRestException
    from utils import normalize_whatsapp_number

    address = normalize_whatsapp_number(number)
    if not address:
        print(f"{BAD} '{number}' is not a usable mobile number")
        return 1

    sender = os.environ.get('TWILIO_WHATSAPP_NUMBER', '')
    if sender and not sender.startswith('whatsapp:'):
        sender = f'whatsapp:{sender}'

    client = Client(os.environ['TWILIO_ACCOUNT_SID'], os.environ['TWILIO_AUTH_TOKEN'])
    try:
        m = client.messages.create(
            from_=sender,
            to=address,
            body=("🛡️ *Sentinel AI: TEST ALERT*\n\n"
                  "If you can read this, WhatsApp alerts are working.\n"
                  "Verified hazard alerts will arrive here."),
        )
    except TwilioRestException as e:
        print(f"{BAD} Twilio refused the message [{e.code}]: {e.msg}")
        print(f"   → {ERROR_HELP.get(e.code, 'See https://www.twilio.com/docs/api/errors/%s' % e.code)}")
        return 1

    print(f"{OK} Queued to {address}: SID {m.sid}, status {m.status}")
    if m.status in ('failed', 'undelivered'):
        print(f"{BAD} Twilio marked it {m.status} immediately "
              f"[{m.error_code}]: {m.error_message or ''}")
        print(f"   → {ERROR_HELP.get(m.error_code, '')}")
        return 1
    print("   Check the phone. If nothing arrives within a minute, re-run this "
          "script with no arguments to read the delivery status.")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--link', nargs=2, metavar=('USERNAME', 'NUMBER'),
                    help='link a WhatsApp number to a user account')
    ap.add_argument('--send', metavar='NUMBER', help='send a test alert to a number')
    args = ap.parse_args()

    if args.link:
        return do_link(*args.link)
    if args.send:
        return do_send(args.send)

    print("=" * 62)
    print("🛡️  Sentinel AI — WhatsApp alert diagnostics")
    print("=" * 62)
    client = check_config()
    linked = check_users()
    if client:
        check_history(client)
    check_public_url()

    print("\n" + "=" * 62)
    if client and linked:
        print("Chain looks complete. If alerts still do not arrive, the recipient's")
        print("sandbox session has likely expired — re-send the 'join' code.")
    else:
        print("Fix the ❌ items above, then re-run this script.")
    print("=" * 62)
    return 0


if __name__ == '__main__':
    sys.exit(main())
