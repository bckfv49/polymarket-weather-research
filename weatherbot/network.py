from .body_codec import pack_body
import json
import math
from http.client import HTTPException
import time
import urllib.request
import urllib.error
from datetime import timedelta
from email.utils import parsedate_to_datetime
from .core import stamp, now, dt


class HTTP:
    def __init__(self, db, cfg):
        self.db, self.cfg = db, cfg

    def get(self, source, url):
        cooldown = self.db.execute('SELECT value FROM meta WHERE key=?',('cooldown:'+source,)).fetchone()
        if cooldown and now() < dt(cooldown[0]):
            raise RuntimeError(f'{source}: Retry-After, следующий запрос не раньше {cooldown[0]}')
        last = None
        for attempt in range(self.cfg['request_retries']+1):
            status, body, error, source_time, retry_after = None, None, None, None, None
            try:
                req = urllib.request.Request(url, headers={'User-Agent': self.cfg['user_agent'], 'Accept': 'application/json'})
                with urllib.request.urlopen(req, timeout=self.cfg['request_timeout_seconds']) as r:
                    status = r.status
                    source_time = r.headers.get('Date')
                    body = r.read().decode('utf-8')
                data = json.loads(body)
            except (urllib.error.URLError, TimeoutError, OSError, ValueError, HTTPException) as exc:
                last = exc
                error = str(exc)
                status = getattr(exc, 'code', None)
                if isinstance(exc, urllib.error.HTTPError):
                    retry_after = (exc.headers or {}).get('Retry-After')
                    exc.close()
            received = stamp()
            with self.db:
                rid = self.db.execute('INSERT INTO requests(source,url,received,source_time,status,error,body) VALUES(?,?,?,?,?,?,?)',
                                      (source,url,received,source_time,status,error,pack_body(body))).lastrowid
            if error is None:
                return data, received, rid
            if status in (400,401,403,404):
                break
            delay = 2**attempt
            if retry_after:
                try:
                    delay = float(retry_after)
                except ValueError:
                    try:
                        delay = (parsedate_to_datetime(retry_after)-now()).total_seconds()
                    except (ValueError,TypeError,OverflowError):
                        pass
                if not math.isfinite(delay) or delay > 31536000:
                    delay = 2**attempt
            # Long Retry-After: don't hammer the source; defer to next collection.
            if delay > 30:
                with self.db:
                    self.db.execute('INSERT OR REPLACE INTO meta VALUES(?,?)',('cooldown:'+source,stamp(now()+timedelta(seconds=delay))))
                break
            if attempt == self.cfg['request_retries']:
                break
            time.sleep(max(1,delay))
        raise RuntimeError(f'{source}: {last}')
