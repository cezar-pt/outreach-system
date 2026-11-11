"""Disabled, single-request Gmail REST transport. No OAuth/login/refresh or replay."""
import http.client
import ipaddress
import json
import math
import os
import hashlib
from pathlib import Path
import socket
import ssl
import time
from types import SimpleNamespace
from urllib.parse import urlencode

from app.paths import ROOT
from app.raster import MAX_MESSAGE_BYTES

HOST = 'gmail.googleapis.com'


class RESTError(RuntimeError):
    def __init__(self,status=None,retry_after=None):
        self.resp=SimpleNamespace(status=status)
        self.retry_after=retry_after  # seconds the provider asked us to wait (Retry-After), or None
        super().__init__('Gmail REST request failed; response content is withheld.')


def retry_after_seconds(value, now=None):
    """Bounded seconds from a Retry-After header (delta-seconds or an HTTP date); None when absent or unusable."""
    if not value or len(value) > 64:
        return None
    value = value.strip()
    if value.isdigit():
        return min(int(value), 86400)
    try:
        from email.utils import parsedate_to_datetime
        when = parsedate_to_datetime(value).timestamp()
    except (TypeError, ValueError, OverflowError):
        return None
    return max(0, min(86400, round(when - (now or time.time()))))


class PinnedGoogleConnection(http.client.HTTPSConnection):
    def __init__(self):
        super().__init__(HOST,443,timeout=30,context=ssl.create_default_context())

    def connect(self):
        # Validate the complete DNS answer set and pin one public address. No fallback/retry.
        answers=socket.getaddrinfo(HOST,443,type=socket.SOCK_STREAM)
        addresses={item[4][0] for item in answers}
        if not addresses or any(not ipaddress.ip_address(value).is_global for value in addresses):
            raise RESTError()
        target=sorted(addresses)[0]
        connection=socket.create_connection((target,443),timeout=30)
        try:
            if ipaddress.ip_address(connection.getpeername()[0])!=ipaddress.ip_address(target): raise RESTError()
            self.sock=self._context.wrap_socket(connection,server_hostname=HOST)
        except BaseException:
            connection.close(); raise


class GmailRESTService:
    """Discovery-shaped fixed REST surface. Construction never reads a token or connects.

    Only an already-authorized short-lived token file is read on explicit operation.
    Responses, authorization headers and MIME are never logged. No send retry exists.
    """
    def __init__(self,token_file,*,enabled=False,connection_factory=PinnedGoogleConnection):
        self.token_file=Path(token_file).resolve()
        self.enabled=enabled
        self._connection_factory=connection_factory

    def users(self): return _Resource(self,None)

    def _execute(self,collection,method,params):
        if not self.enabled or os.getenv('SEND_MODE','dry-run')!='gmail-controlled-test': raise RESTError()
        return self._perform(collection, method, params)

    def _perform(self,collection,method,params):
        """One constrained request; callers must establish their execution gate first."""
        if self.token_file.is_relative_to(ROOT) and not self.token_file.is_relative_to(ROOT/'output'):
            raise RESTError()
        if self.token_file.stat().st_size>16384: raise RESTError()
        self.used_credential_sha256 = None
        credential_bytes = self.token_file.read_bytes()
        credential_sha256 = hashlib.sha256(credential_bytes).hexdigest()
        expected = getattr(self, 'expected_credential_sha256', None)
        if expected is not None and expected != credential_sha256: raise RESTError()
        token=json.loads(credential_bytes)
        access=token.get('access_token'); expires=token.get('expires_at')
        if (not isinstance(access,str) or not 10<=len(access)<=8192 or any(c.isspace() or ord(c)<33 or ord(c)>126 for c in access)
                or type(expires) not in {int,float} or not math.isfinite(expires) or expires<=time.time()+30):
            raise RESTError()
        self.used_credential_sha256 = credential_sha256
        params=dict(params)
        if params.pop('userId',None)!='me': raise RESTError()
        route={
            (None,'getProfile'):('GET','profile'),
            ('messages','list'):('GET','messages'),
            ('history','list'):('GET','history'),
            ('messages','get'):('GET','messages/'+str(params.pop('id',''))),
            ('messages','send'):('POST','messages/send'),
        }.get((collection,method))
        if route is None: raise RESTError()
        verb,path=route
        if collection=='messages' and method=='get':
            import re
            if not re.fullmatch(r'messages/[A-Za-z0-9_-]{1,128}',path): raise RESTError()
        data=None
        if verb=='POST':
            body=params.pop('body',None)
            if params or not isinstance(body,dict) or set(body)!={'raw'}: raise RESTError()
            data=json.dumps(body,separators=(',',':')).encode()
            if len(data)>MAX_MESSAGE_BYTES*2: raise RESTError()
        query=urlencode({k:str(v).lower() if type(v) is bool else v for k,v in params.items()})
        url='/gmail/v1/users/me/'+path+('?' + query if query else '')
        connection=self._connection_factory()
        try:
            # Exactly one request/getresponse pair. Never follow redirects or replay 401/429/5xx.
            connection.request(verb,url,body=data,headers={'Authorization':'Bearer '+access,'Content-Type':'application/json'})
            response=connection.getresponse()
            payload=response.read(MAX_MESSAGE_BYTES*2+1)
            if not 200<=response.status<300 or len(payload)>MAX_MESSAGE_BYTES*2:
                header = getattr(response, 'getheader', None)
                raise RESTError(response.status, retry_after_seconds(header('Retry-After') if header else None))
            value=json.loads(payload)
            if not isinstance(value,dict): raise RESTError()
            return value
        finally:
            connection.close()


class _Resource:
    def __init__(self,service,collection): self.service,self.collection=service,collection
    def messages(self): return _Resource(self.service,'messages')
    def history(self): return _Resource(self.service,'history')
    def _request(self,method,params):
        def execute(*,num_retries=0):
            if num_retries!=0: raise RESTError()
            return self.service._execute(self.collection,method,params)
        return SimpleNamespace(execute=execute)
    def getProfile(self,**params): return self._request('getProfile',params)
    def list(self,**params): return self._request('list',params)
    def get(self,**params): return self._request('get',params)
    def send(self,**params): return self._request('send',params)
