"""Render production source links with the demo's isolated files and mock LRCLIB."""

from harmonist.web import main

app = main.app
assert app.state.cfg.demo_mode
app.state.templates.env.globals["demo_mode"] = False
