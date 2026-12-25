"""The visitor's real IP address, used for sign-in lockouts, code limits and the audit log.

Behind a proxy REMOTE_ADDR is the proxy, which makes every visitor look like the same person: one
stranger's wrong passwords would lock everyone out. CLIENT_IP_HEADER names the header the proxy sets
itself. Never point it at one a visitor can fill in (X-Forwarded-For is appended to, not replaced)."""
import ipaddress
from django.conf import settings

def _valid(value):
    try:
        return str(ipaddress.ip_address((value or '').strip()))
    except ValueError:
        return None

def client_ip(request):
    header = settings.CLIENT_IP_HEADER
    return (_valid(request.headers.get(header)) if header else None) or _valid(request.META.get('REMOTE_ADDR'))

def is_public(address):
    """False for a proxy or local address, which says nothing about who the visitor is."""
    return bool(address) and ipaddress.ip_address(address).is_global
