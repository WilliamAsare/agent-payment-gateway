# Shortcuts for manage.py, which is the real entry point.
PYTHON ?= python

.PHONY: up seed test evidence
up seed evidence:
	$(PYTHON) manage.py $@

test:
	$(PYTHON) -m pytest
