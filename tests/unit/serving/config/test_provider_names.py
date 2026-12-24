"""An adapter kind given to a provider is read as that provider wherever it is stored."""

from __future__ import annotations

import pytest

from serving.config import provider_names


@pytest.fixture(autouse=True)
def no_assignments(monkeypatch):
    monkeypatch.setattr(provider_names, "_PROVIDER_BY_KIND", {})


def test_a_name_stands_for_itself_until_its_kind_is_assigned():
    assert provider_names.current_provider_name("acme_plan") == "acme_plan"
    assert provider_names.stored_provider_names("acme") == ["acme"]

    provider_names.assign_kind_to_provider("acme_plan", "acme")

    assert provider_names.current_provider_name("acme_plan") == "acme"
    assert provider_names.current_provider_name("acme") == "acme"
    assert provider_names.assigned_kinds() == {"acme_plan"}
    # Asked under either name, both rows are found, the current name first.
    assert provider_names.stored_provider_names("acme") == ["acme", "acme_plan"]
    assert provider_names.stored_provider_names("acme_plan") == ["acme", "acme_plan"]


def test_a_setting_for_the_kind_applies_to_the_provider_unless_it_has_its_own():
    provider_names.assign_kind_to_provider("acme_plan", "acme")

    assert provider_names.by_current_provider({"acme_plan": 1, "other": 2}) == {
        "acme": 1,
        "other": 2,
    }
    assert provider_names.by_current_provider({"acme": 1, "acme_plan": 2}) == {"acme": 1}
    assert provider_names.by_current_provider({"acme_plan": 2, "acme": 1}) == {"acme": 1}


def test_a_kind_that_is_its_own_provider_is_not_recorded():
    provider_names.assign_kind_to_provider("acme", "acme")

    assert provider_names.assigned_kinds() == frozenset()


@pytest.mark.parametrize(
    ("kind", "provider"),
    [
        ("acme_plan", "other"),  # one kind, two providers
        ("other", "acme_plan"),  # a provider that is itself a kind of another
        ("acme", "other"),  # a kind that other kinds belong to
    ],
)
def test_chains_and_second_owners_are_refused(kind, provider):
    provider_names.assign_kind_to_provider("acme_plan", "acme")

    with pytest.raises(ValueError):
        provider_names.assign_kind_to_provider(kind, provider)

    assert provider_names.assigned_kinds() == {"acme_plan"}
