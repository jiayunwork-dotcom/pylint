"""Sample target for the pinned-plugins example.

This module intentionally contains a couple of ordinary Pylint findings
(an unused import and a missing function docstring) so that the example
json2 report shows built-in diagnostics together with the plugin's
``pinned-demo-message``.
"""

import sys  # unused on purpose: triggers W0611


def greet(name):
    message = f"hello {name}"
    return message


VALUE = 1
