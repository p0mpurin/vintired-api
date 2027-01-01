# RAE-generated read-only reference client

This directory is the sanitized output of Reverse API Engineer 0.20.0's
`engineer` mode for the captured 21-call Vinted Italia read session. The
generated code originally verified the current-user endpoint live and checked
the other 16 routes offline against the capture. Its captured `.env` was
removed; `.env.example` shows the environment variables it expects.

The running Vintired API does not import this file. It uses the extended
adapter in `vintired_api/vinted.py`, which adds writes, automatic refresh,
normalized resources, and the contract layer. This copy is retained as the
original RAE deliverable and as a small standalone read client.
