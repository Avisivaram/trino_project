import os
import sys

from django.apps import AppConfig
from django.conf import settings


class CoreConfig(AppConfig):
    name = 'core'

    def ready(self):
        if self._should_start_scheduler():
            from . import scheduling

            scheduling.start()

    @staticmethod
    def _should_start_scheduler():
        mode = settings.SCHEDULER_MODE
        if mode == 'false':
            return False
        argv = sys.argv
        if len(argv) > 1 and os.path.basename(argv[0]).startswith('manage'):
            # Only `manage.py runserver`, and only in the process that serves requests
            # (the auto-reloader's child, or the single process under --noreload).
            if argv[1] != 'runserver':
                return False
            return '--noreload' in argv or os.environ.get('RUN_MAIN') == 'true'
        # gunicorn / uvicorn etc.: opt in with SCHEDULER_MODE=true
        return mode == 'true'
