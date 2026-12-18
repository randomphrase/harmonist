"""`bulk_apply_app`'s Inbox, its tag updates paged one at a time, so the
Enrichment group's several fill a page each and a page size can be chosen
(#1217)."""

from fastapi import FastAPI
from test.e2e import bulk_apply_app

from harmonist import inbox_pages

inbox_pages.SIZES = (1, 2, 3)
inbox_pages.DEFAULT = 1

app: FastAPI = bulk_apply_app.app
