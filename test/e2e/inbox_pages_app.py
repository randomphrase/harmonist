"""The public demo with the Inbox's large groups paged two at a time (#1186,
#1201), so its six artists without an NFO fill three pages: a browser has to
show the pager's wiring, which doesn't depend on how many a page holds."""

from fastapi import FastAPI

from harmonist import inbox_pages
from harmonist.web import main

inbox_pages.SIZES = (2, 4, 6)
inbox_pages.DEFAULT = 2
inbox_pages.LINES = (2,)

app: FastAPI = main.app
