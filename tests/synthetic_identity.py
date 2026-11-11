"""Synthetic business identities for tests. Real identities never appear in this repository."""
import json

NORTHWIND = {'version': 1, 'business_name': 'Northwind Synthetic Studio', 'website': 'https://northwind.example.org',
             'sender_name': 'Robin Fixture', 'sender_email': 'hello@northwind.example.org', 'phone': '+1 555 0100',
             'sign_off': 'Kind regards,'}
HARBOR = {'version': 1, 'business_name': 'Harbor Fictional Works', 'website': 'https://harbor.example.net',
          'sender_name': 'Sam Placeholder', 'sender_email': 'team@harbor.example.net', 'phone': '',
          'sign_off': 'Best wishes,'}
SENDER = NORTHWIND['sender_email']
DOMAIN = SENDER.rsplit('@', 1)[1]
CLOSING = f"\n\n{NORTHWIND['sign_off']}\n{NORTHWIND['sender_name']}\n"
CONTACT_TEXT = f"{NORTHWIND['business_name']}\n{NORTHWIND['phone']}\n{SENDER}"
ENDING = CLOSING + CONTACT_TEXT + '\n'


def write_identity(path, values=NORTHWIND):
    path.write_text(json.dumps(values), encoding='utf-8')
    return path
