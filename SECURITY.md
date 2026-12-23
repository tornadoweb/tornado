# Security Policy

## Supported Versions

In general, due to limited maintainer bandwidth, only the latest version of
Tornado is supported with patch releases. Exceptions may be made depending
on the severity of the bug and the feasibility of backporting a fix to
older releases. 

## Reporting a Vulnerability

Tornado uses GitHub's security advisory functionality for private vulnerability
reports. To make a private report, use the "Report a vulnerability" button on
https://github.com/tornadoweb/tornado/security/advisories

Vulnerability reports are also accepted via email to python.tornado.security@gmail.com.
The GitHub security advisory feature is the preferred method when possible.

## Credit

The first person to report any vulnerability will be credited in the release
notes and security advisory. Duplicate reports will not receive credit unless
they add significant new information. Note that LLMs are likely to duplicate
an existing report; a large fraction of LLM-initiated security reports are
submitted by multiple people.

## Denial of service

Any server spends CPU time processing the requests it receives, so the fact
that a client can make Tornado consume CPU is not in itself a vulnerability.
We evaluate denial-of-service reports by two measures, CPU per byte and event
loop stalls, in Tornado's default configuration. Numeric settings (such as
`max_body_size`, `websocket_max_message_size` and timeouts) must be left at
their default values, but boolean and string settings may be changed, so
opt-in features such as `decompress_request` or websocket compression are in
scope.

**CPU per byte.** As a baseline, processing a stream of tiny pipelined
HTTP/1.1 requests (to a trivial handler) costs about 9µs of CPU per byte
received. Other inputs should cost less than this:

- An input that costs up to 2 times the baseline is expected behavior.
- An input that costs between 2 and 5 times the baseline is a bug. Please
  report it as a public issue.
- An input that costs more than 5 times the baseline is a vulnerability.

If the cost per byte grows with the size of the input (for example, quadratic
behavior), measure it at the largest input the default limits allow.

**Event loop stalls.** Tornado yields to the event loop periodically while
processing input, so that one connection cannot keep the others waiting. Some
units of work, such as decompressing a single message, cannot be divided.
Measured as the longest time that a single connection keeps the event loop
from running anything else:

- A stall of up to 100ms is expected behavior.
- A stall of between 100ms and 1s is a bug. Please report it as a public
  issue.
- A stall of more than 1s is a vulnerability.

Report vulnerabilities privately, as described above.

The baseline numbers come from `maint/benchmark/dos_benchmark.py`, run with
CPython 3.13 on a typical cloud VM. Results vary with hardware and Python
version. A report doesn't need to reproduce this exact setup, but it should
compare against the baseline measured on the same machine.

## Tests for security fixes

A security fix should have the unit tests appropriate to the code it
changes, and also a test in `tornado/test/security_corpus_test.py`. That
file sends the trigger input of each past vulnerability to a real server
(or explains where the tests are for fixes that can't be reached that
way), and checks only what a client can see, so that its tests keep
working when the code they cover is rewritten.

Security changes should generally have both positive and negative test 
cases. The tests should show both that the change blocks or mitigates the
vulnerability, and also that it does not negatively impact harmless traffic.
