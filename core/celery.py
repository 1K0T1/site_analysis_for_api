import asyncio
import os
import sys
import warnings

from celery import Celery
from celery.signals import worker_init, worker_process_init, worker_ready

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'core.settings')

app = Celery('core')
app.config_from_object('django.conf:settings', namespace='CELERY')
app.autodiscover_tasks()


def ensure_windows_proactor_policy(**kwargs) -> None:
    # Restore ProactorEventLoop on Windows so Playwright subprocesses work in Celery
    if sys.platform != 'win32':
        return
    proactor_cls = getattr(asyncio, 'WindowsProactorEventLoopPolicy', None)
    if proactor_cls is None:
        return
    with warnings.catch_warnings():
        warnings.simplefilter('ignore', DeprecationWarning)
        if not isinstance(asyncio.get_event_loop_policy(), proactor_cls):
            asyncio.set_event_loop_policy(proactor_cls())


worker_init.connect(ensure_windows_proactor_policy)
worker_process_init.connect(ensure_windows_proactor_policy)
worker_ready.connect(ensure_windows_proactor_policy)
