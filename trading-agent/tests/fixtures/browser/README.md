# Browser-layer test fixtures (SYNTHETIC)

Every file in this folder is **synthetic test data**, hand-written for the
unit tests of `olamyad_agent.browser.quote_adapter`. None of it was captured
from Olymptrade or any live platform, and it is not real market data.
Timestamps, symbols, prices and ids are made up, and the URLs used alongside
them point at `.invalid` hosts.

The payload shapes are placeholders too: they must be confirmed against the
real platform's network traffic (see `docs/BROWSER_WORKER.md`, "What must be
verified against the real platform before use") before the adapter can be
trusted on a live session.
