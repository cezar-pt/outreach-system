"""Gmail resource adapter. No authentication, discovery, token loading or logging."""
import base64
import json
import os
import re

from app.raster import MAX_MESSAGE_BYTES


class GmailAPIError(RuntimeError):
    def __init__(self, status=None, retry_after=None):
        self.status = status
        self.retry_after = retry_after  # provider-requested wait in seconds (Retry-After), when it sent one
        super().__init__('Gmail API operation failed; response details are not logged.')


def provider_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', value):
        raise ValueError('Invalid Gmail resource identifier.')
    return value


def history_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9]{1,80}', value):
        raise ValueError('Invalid Gmail history identifier.')
    return value


class GmailAPI:
    """Inject an authenticated Gmail v1 service only in a later authorized process.

    Tests inject mocked resources. A send executes ONCE, with num_retries=0.
    Real execution accepts only the fixed, single-request REST service.
    """
    def __init__(self, service=None, *, enabled=False, mocked=False):
        self.service, self.enabled, self.mocked = service, enabled, mocked

    @property
    def evidence_kind(self):
        from app.pilot_activation import PilotService
        if type(self.service) is PilotService:
            self.service.guard()
            return self.service.value['namespace']
        from app.mailbox_access import ReadService
        if type(self.service) is ReadService:
            self.service.guard()
            return self.service.manifest['scope']['namespace']
        from app.mailer import MailerService
        if type(self.service) is MailerService:
            self.service.guard()
            return 'gmail-controlled-test'
        return 'mocked-api' if self.mocked else 'gmail-controlled-test'

    def guard(self):
        from app.pilot_activation import PilotService
        if type(self.service) is PilotService:
            if self.mocked or not self.enabled: raise ValueError('Invalid pilot adapter.')
            self.service.guard()
            return
        from app.mailbox_access import ReadService
        if type(self.service) is ReadService:
            if self.mocked or not self.enabled: raise ValueError('Invalid scoped read adapter.')
            self.service.guard()
            return
        from app.mailer import MailerService
        if type(self.service) is MailerService:
            if self.mocked or not self.enabled: raise ValueError('Invalid mailer adapter.')
            self.service.guard()
            return
        if self.service is None or not self.enabled:
            raise ValueError('Gmail adapter is disabled or has no explicitly supplied service.')
        required = 'dry-run' if self.mocked else 'gmail-controlled-test'
        if os.getenv('SEND_MODE', 'dry-run') != required:
            raise ValueError('Gmail adapter is blocked by the current SEND_MODE.')
        from app.gmail_transport import GmailRESTService
        if self.mocked and isinstance(self.service,GmailRESTService):
            raise ValueError('Real Gmail REST transport cannot be labelled mocked evidence.')
        if not self.mocked and not isinstance(self.service,GmailRESTService):
            raise ValueError('Real Gmail execution requires the constrained one-request REST transport.')

    def _execute(self, collection, method, **kwargs):
        self.guard()
        try:
            users = self.service.users()
            resource = getattr(users, collection)() if collection else users
            result = getattr(resource, method)(userId='me', **kwargs).execute(num_retries=0)
            if not isinstance(result, dict) or len(json.dumps(result).encode()) > MAX_MESSAGE_BYTES * 2:
                raise ValueError('Invalid or oversized Gmail response.')
            return result
        except Exception as exc:
            status = getattr(getattr(exc, 'resp', None), 'status', None)
            retry_after = getattr(exc, 'retry_after', None)
            raise GmailAPIError(status if type(status) is int else None,
                                retry_after if type(retry_after) is int else None) from None

    def submit(self, data):
        if not isinstance(data, bytes) or not data or len(data) > MAX_MESSAGE_BYTES:
            raise ValueError('Invalid bounded Gmail MIME snapshot.')
        result = self._execute('messages', 'send', body={'raw':base64.urlsafe_b64encode(data).decode('ascii')})
        return {'id':provider_id(result.get('id')), 'threadId':provider_id(result.get('threadId'))}

    def profile(self):
        return self._execute(None, 'getProfile')

    def messages(self, page=None, query=None):
        args = {'maxResults':50, 'includeSpamTrash':True}
        if page: args['pageToken'] = page
        if query: args['q'] = query
        return self._execute('messages', 'list', **args)

    def history(self, start, page=None):
        args = {'startHistoryId':history_id(start), 'maxResults':50}
        if page: args['pageToken'] = page
        return self._execute('history', 'list', **args)

    def message(self, identity):
        return self._execute('messages', 'get', id=provider_id(identity), format='raw')
