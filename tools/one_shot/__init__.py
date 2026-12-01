"""One-shot ops tooling: single-run detection/cleanup scripts, not registered agent tools.

Modules here are CLI scripts run by hand (or by an ops automation) against a
live box. They deliberately do NOT call ``registry.register()`` -- they are not
model-facing tools -- so tool discovery never imports them.
"""
