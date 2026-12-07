"""A trailing line re-strikes K on the host (v54); the agent must know to
re-fetch after a close. The two flags ride on the mandate and survive the
local store, so a restart cannot forget that a lineage's K moves."""

from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "src"))

from prop_hedge.core.mandate import Mandate  # noqa: E402


def test_the_flags_round_trip_through_the_store():
    m = Mandate.from_dict({"lineage_id": "3", "version": 4, "k_per_percent": 72,
                           "dynamic_k": True, "restrike_due": True})
    assert m.dynamic_k and m.restrike_due
    back = Mandate.from_dict(json.loads(m.to_json()))
    assert back.dynamic_k and back.restrike_due


def test_an_older_host_means_static():
    m = Mandate.from_dict({"lineage_id": "3", "version": 4, "k_per_percent": 72})
    assert not m.dynamic_k and not m.restrike_due
