"""Reuse HTTP connections without sharing mutable sessions between workers."""

from threading import local

import requests


class WorkerSession:
    def __init__(self):
        self._state = local()

    def __getattr__(self, name):
        session = getattr(self._state, "session", None)
        if session is None:
            session = requests.Session()
            session.trust_env = False
            self._state.session = session
        return getattr(session, name)
