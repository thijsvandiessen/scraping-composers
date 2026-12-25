"""Offline tooling behind the person model; the dedupe pass never imports it.

``evaluation`` builds an automatically labelled holdout and measures any scorer
against it, ``training`` fits the model from those labels. Only ``person-train``
and ``person-eval`` use them: what production needs from here is the committed
``model.json`` they produce, which :mod:`composer_warehouse.persons.match` loads.
"""
