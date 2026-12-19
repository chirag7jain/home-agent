"""Which task's approver handles a desktop action (each task sets its own; tasks take turns on the desktop)."""

import contextvars

desktop_approver: contextvars.ContextVar = contextvars.ContextVar("desktop_approver", default=None)
