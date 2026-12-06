Checkers can now attach messages to a file analyzed earlier in the run by
calling ``PyLinter.add_message(msgid, line=N, args=ARGS, path=FILE)`` from
their ``close()`` hook (serial mode) or ``reduce_map_data()`` hook (parallel
mode). The late message is judged with the target file's configuration and
source inline directives, without reading the file again or re-running source
access callbacks, and is reported with the target's path, module and line.
Passing an invalid ``path``, or passing ``path`` outside the two aggregation
callbacks, raises ``ValueError``.

Refs #10106
