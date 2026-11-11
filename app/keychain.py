"""Refresh credentials in the operating system's credential storage (Windows Credential Manager), never in a file.

Standard library only (ctypes), so the separate OAuth helper (scripts/gmail_readonly_oauth.py) can store the refresh
token it receives and the application can read it, without another dependency. The secret is a generic credential of
the current Windows user (persisted for this computer, not roamed); its target name says what it is but contains no
secret. Values are never logged or returned by the dashboard. Other systems: unavailable (persistent Gmail access is
then not offered; the short-lived sign-in still works).
"""
import ctypes
import os
import sys

PREFIX = 'outreach-system Gmail refresh token'
MAX_SECRET = 2048


class CredentialStoreError(Exception):
    """Internal code only (never the secret or the OS message)."""


def target(account, client_id):
    """The credential's name: the Gmail account and the OAuth client it belongs to (both non-secret)."""
    for value in (account, client_id):
        if not isinstance(value, str) or not 3 <= len(value) <= 254 or any(ord(c) < 33 or ord(c) > 126 for c in value):
            raise CredentialStoreError('credential_target_invalid')
    return f'{PREFIX}/{account.lower()}/{client_id}'


class WindowsStore:
    """CredWriteW / CredReadW / CredDeleteW for generic credentials of the current user."""
    available = sys.platform == 'win32'
    kind = 'Windows Credential Manager'

    def __init__(self):
        if not self.available:
            raise CredentialStoreError('keychain_unavailable')
        from ctypes import wintypes

        class FILETIME(ctypes.Structure):
            _fields_ = [('dwLowDateTime', wintypes.DWORD), ('dwHighDateTime', wintypes.DWORD)]

        class CREDENTIAL(ctypes.Structure):
            _fields_ = [('Flags', wintypes.DWORD), ('Type', wintypes.DWORD), ('TargetName', wintypes.LPWSTR),
                        ('Comment', wintypes.LPWSTR), ('LastWritten', FILETIME),
                        ('CredentialBlobSize', wintypes.DWORD), ('CredentialBlob', ctypes.POINTER(ctypes.c_ubyte)),
                        ('Persist', wintypes.DWORD), ('AttributeCount', wintypes.DWORD),
                        ('Attributes', ctypes.c_void_p), ('TargetAlias', wintypes.LPWSTR),
                        ('UserName', wintypes.LPWSTR)]

        self._CREDENTIAL = CREDENTIAL
        advapi = ctypes.WinDLL('advapi32', use_last_error=True)
        self._write = advapi.CredWriteW
        self._write.argtypes, self._write.restype = [ctypes.POINTER(CREDENTIAL), wintypes.DWORD], wintypes.BOOL
        self._read = advapi.CredReadW
        self._read.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.POINTER(CREDENTIAL))]
        self._read.restype = wintypes.BOOL
        self._delete = advapi.CredDeleteW
        self._delete.argtypes, self._delete.restype = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD], wintypes.BOOL
        self._free = advapi.CredFree
        self._free.argtypes, self._free.restype = [ctypes.c_void_p], None

    GENERIC, LOCAL_MACHINE, NOT_FOUND = 1, 2, 1168

    def set(self, name, secret):
        data = secret.encode('utf-8') if isinstance(secret, str) else b''
        if not 10 <= len(data) <= MAX_SECRET:
            raise CredentialStoreError('credential_value_invalid')
        blob = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
        credential = self._CREDENTIAL()
        credential.Type, credential.Persist = self.GENERIC, self.LOCAL_MACHINE
        credential.TargetName, credential.UserName = name, 'oauth-refresh-token'
        credential.Comment = 'Gmail offline access for the outreach dashboard; remove it to disconnect.'
        credential.CredentialBlobSize, credential.CredentialBlob = len(data), blob
        if not self._write(ctypes.byref(credential), 0):
            raise CredentialStoreError('credential_write_failed')

    def get(self, name):
        pointer = ctypes.POINTER(self._CREDENTIAL)()
        if not self._read(name, self.GENERIC, 0, ctypes.byref(pointer)):
            if ctypes.get_last_error() == self.NOT_FOUND:
                return None
            raise CredentialStoreError('credential_read_failed')
        try:
            size = pointer.contents.CredentialBlobSize
            return bytes(pointer.contents.CredentialBlob[:size]).decode('utf-8')
        finally:
            self._free(pointer)

    def delete(self, name):
        if not self._delete(name, self.GENERIC, 0) and ctypes.get_last_error() != self.NOT_FOUND:
            raise CredentialStoreError('credential_delete_failed')


class MemoryStore:
    """Tests and the synthetic demo only."""
    available = True
    kind = 'in-memory stand-in (tests and demo only)'

    def __init__(self):
        self.values = {}

    def set(self, name, secret):
        if not isinstance(secret, str) or not 10 <= len(secret) <= MAX_SECRET:
            raise CredentialStoreError('credential_value_invalid')
        self.values[name] = secret

    def get(self, name):
        return self.values.get(name)

    def delete(self, name):
        self.values.pop(name, None)


def default_store():
    """The OS store, or None where none is supported."""
    if os.environ.get('OUTREACH_CREDENTIAL_STORE') == 'none':
        return None
    try:
        return WindowsStore()
    except (CredentialStoreError, OSError, AttributeError):
        return None
