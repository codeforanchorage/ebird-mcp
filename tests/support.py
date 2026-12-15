"""Shared test helpers.

``server.http_handler`` keeps its PluginManager and MCPServer as module
globals so a warm Lambda container can reuse them across invocations.
That is right for production and hostile to tests: anything a test
assigns to those names outlives the test and is visible to every test
that runs afterwards, in any file. Worse, the Lambda adapter's cleanup
path does ``await _plugin_manager.shutdown()``, so a non-awaitable stub
left behind by one file makes an unrelated file fail — and whether it
does depends on alphabetical file order, which is a miserable thing to
debug.

``HTTPHandlerIsolation`` snapshots and restores both globals around every
test that touches them. ``tests/conftest.py`` applies the same protection
to every test when the suite is run under pytest.
"""

import server.http_handler as http_handler
from core import logging_utils
from server.adapters import aws_lambda

_GLOBALS = ("_plugin_manager", "_mcp_server", "_config")

# Since opencontext-core 1.5.0 the Lambda adapter also keeps one event
# loop for the life of the process, and the log-value cap is module state
# set from the config. Both leak between tests the same way.
_EXTRA_GLOBALS = (
    (aws_lambda, "_handler"),
    (aws_lambda, "_loop"),
    (logging_utils, "_log_value_max_bytes"),
)


def snapshot_http_handler_globals():
    snapshot = {name: getattr(http_handler, name) for name in _GLOBALS}
    snapshot["_extra"] = [
        (module, name, getattr(module, name))
        for module, name in _EXTRA_GLOBALS
    ]
    return snapshot


def restore_http_handler_globals(snapshot):
    for name, value in snapshot.items():
        if name == "_extra":
            for module, attr, saved in value:
                setattr(module, attr, saved)
        else:
            setattr(http_handler, name, value)


def reset_http_handler_globals():
    """Force the next request to re-initialize from scratch."""
    for name in _GLOBALS:
        setattr(http_handler, name, None)


class HTTPHandlerIsolation:
    """Mixin: leave server.http_handler exactly as it was found."""

    def setUp(self):
        super().setUp()
        self._http_handler_snapshot = snapshot_http_handler_globals()
        self.addCleanup(
            restore_http_handler_globals, self._http_handler_snapshot
        )
        reset_http_handler_globals()
