"""An archived supplier met at publish (the owner, 2026-12-02 - replaces the decisions doc's C4
question): the publish restores it and goes on. Archived in Minty: the row is active again. Archived
in Xero: Minty sets it ACTIVE in Xero (``POST /Contacts/{id}`` with ``ContactStatus``); one Xero
merged into another still follows it. The answer lists what was restored (``restored_contacts``).
A name another active supplier now has, or Xero refusing, stops the publish (409) with nothing sent;
Xero not answering is 503. The C4 map-now endpoints are gone."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
import requests
from minty_db.models import Entity, XeroContact, XeroContactSync

from bills.models import Bill

ORG = "org-1"


@pytest.fixture
def live(test_entity):
    Entity.objects.filter(id=test_entity.id).update(xero_org_id=ORG, status="connected", setup_mode="xero")
    return test_entity


def _supplier(entity, name="Acme Ltd", guid="cid-acme", **extra):
    return XeroContactSync.objects.create(entity_id=entity.id, name=name, xero_contact_id=guid, xero_org_id=ORG,
                                          **extra)


def _xero_says(contact, status=200):
    answer = MagicMock(status_code=status)
    answer.json.return_value = {"Contacts": [contact]}
    return answer


def _publish(api_client, auth_headers, bill):
    return api_client.post(f"/api/v1/bills/{bill.id}/publish/", **auth_headers)


def _sent(draft_bill):
    return patch("bills.api.publish_bill_to_xero",
                 side_effect=lambda **k: {"bill": Bill.objects.get(id=draft_bill.id), "sync_id": None})


@pytest.mark.django_db
def test_a_supplier_archived_in_xero_is_restored_there_and_the_publish_goes_on(
    api_client, auth_headers, test_user_entity, draft_bill, live
):
    acme = _supplier(live)
    copy = XeroContact.objects.create(entity_id=live.id, xero_org_id=ORG, xero_guid="cid-acme", name="Acme Ltd",
                                      status="ARCHIVED")
    Bill.objects.filter(id=draft_bill.id).update(contact_id=acme.id)
    archived = _xero_says({"ContactID": "cid-acme", "ContactStatus": "ARCHIVED"})
    restored = _xero_says({"ContactID": "cid-acme", "ContactStatus": "ACTIVE"})
    with (
        patch("bills.api.resolve_xero_access_token_for_entity", return_value="tok"),
        patch("bills.services.contact_service.requests.get", return_value=archived),
        patch("bills.services.contact_service.requests.post", return_value=restored) as post,
        _sent(draft_bill) as sent,
    ):
        resp = _publish(api_client, auth_headers, draft_bill)

    assert resp.status_code == 200, resp.content
    assert resp.json()["restored_contacts"] == [{"id": str(acme.id), "name": "Acme Ltd"}]
    url, kwargs = post.call_args.args[0], post.call_args.kwargs
    assert url.endswith("/Contacts/cid-acme")
    assert kwargs["json"] == {"Contacts": [{"ContactID": "cid-acme", "ContactStatus": "ACTIVE"}]}
    sent.assert_called_once()
    copy.refresh_from_db()
    assert copy.status == "ACTIVE"


@pytest.mark.django_db
def test_a_supplier_xero_merged_follows_it_with_no_restore(api_client, auth_headers, test_user_entity, draft_bill,
                                                           live):
    acme = _supplier(live)
    Bill.objects.filter(id=draft_bill.id).update(contact_id=acme.id)
    merged = _xero_says({"ContactID": "cid-acme", "ContactStatus": "ARCHIVED", "MergedToContactID": "cid-kept"})
    relinked = []
    with (
        patch("bills.api.resolve_xero_access_token_for_entity", return_value="tok"),
        patch("bills.services.contact_service.requests.get", return_value=merged),
        patch("bills.services.contact_service.requests.post", side_effect=AssertionError("restored")),
        patch("bills.services.contact_service.relink", side_effect=lambda *a, **k: relinked.append(a) or {}),
        _sent(draft_bill) as sent,
    ):
        resp = _publish(api_client, auth_headers, draft_bill)

    assert resp.status_code == 200, resp.content
    assert relinked == [(str(live.id), acme.id, "cid-kept", "merged_in_xero")]
    assert resp.json()["restored_contacts"] == []
    sent.assert_called_once()


@pytest.mark.django_db
def test_a_supplier_archived_in_minty_is_active_again_and_the_publish_goes_on(
    api_client, auth_headers, test_user_entity, draft_bill, live
):
    acme = _supplier(live, record_status="archived")
    Bill.objects.filter(id=draft_bill.id).update(contact_id=acme.id)
    active = _xero_says({"ContactID": "cid-acme", "ContactStatus": "ACTIVE"})
    with (
        patch("bills.api.resolve_xero_access_token_for_entity", return_value="tok"),
        patch("bills.services.contact_service.requests.get", return_value=active),
        patch("bills.services.contact_service.requests.post", side_effect=AssertionError("Xero has it active")),
        _sent(draft_bill) as sent,
    ):
        resp = _publish(api_client, auth_headers, draft_bill)

    assert resp.status_code == 200, resp.content
    assert resp.json()["restored_contacts"] == [{"id": str(acme.id), "name": "Acme Ltd"}]
    acme.refresh_from_db()
    assert acme.record_status == "active"
    sent.assert_called_once()


@pytest.mark.django_db
def test_an_archived_supplier_whose_name_another_has_stops_the_publish(
    api_client, auth_headers, test_user_entity, draft_bill, live
):
    acme = _supplier(live, record_status="archived")
    _supplier(live, name="ACME ltd.", guid="cid-other")
    Bill.objects.filter(id=draft_bill.id).update(contact_id=acme.id)
    with (
        patch("bills.api.resolve_xero_access_token_for_entity", return_value="tok"),
        patch("bills.services.contact_service.requests.get", side_effect=AssertionError("asked Xero")),
        patch("bills.api.publish_bill_to_xero", side_effect=AssertionError("sent")),
    ):
        resp = _publish(api_client, auth_headers, draft_bill)

    assert resp.status_code == 409, resp.content
    assert resp.json() == {"detail": "Acme Ltd is archived and another contact has its name. "
                                     "Merge them in Settings, then publish."}
    acme.refresh_from_db()
    assert acme.record_status == "archived"


@pytest.mark.django_db
def test_xero_refusing_the_restore_stops_the_publish_with_its_reason(
    api_client, auth_headers, test_user_entity, draft_bill, live
):
    acme = _supplier(live, record_status="archived")
    Bill.objects.filter(id=draft_bill.id).update(contact_id=acme.id)
    archived = _xero_says({"ContactID": "cid-acme", "ContactStatus": "ARCHIVED"})
    refused = MagicMock(status_code=400)
    refused.json.return_value = {"Elements": [{"ValidationErrors": [{"Message": "Contact can't be restored."}]}]}
    with (
        patch("bills.api.resolve_xero_access_token_for_entity", return_value="tok"),
        patch("bills.services.contact_service.requests.get", return_value=archived),
        patch("bills.services.contact_service.requests.post", return_value=refused),
        patch("bills.api.publish_bill_to_xero", side_effect=AssertionError("sent")),
    ):
        resp = _publish(api_client, auth_headers, draft_bill)

    assert resp.status_code == 409, resp.content
    assert resp.json()["detail"] == "Acme Ltd is archived in Xero, and Xero didn't restore it: Contact can't be restored."
    acme.refresh_from_db()
    assert acme.record_status == "archived", "nothing changes in Minty when Xero refuses"


@pytest.mark.django_db
def test_xero_not_answering_the_check_is_503(api_client, auth_headers, test_user_entity, draft_bill, live):
    acme = _supplier(live)
    Bill.objects.filter(id=draft_bill.id).update(contact_id=acme.id)
    with (
        patch("bills.api.resolve_xero_access_token_for_entity", return_value="tok"),
        patch("bills.services.contact_service.requests.get", side_effect=requests.ConnectionError("down")),
        patch("bills.api.publish_bill_to_xero", side_effect=AssertionError("sent")),
    ):
        resp = _publish(api_client, auth_headers, draft_bill)

    assert resp.status_code == 503, resp.content
    assert resp.json()["detail"] == "Xero didn't answer just now. Mind trying again in a moment?"


@pytest.mark.django_db
def test_the_c4_map_now_endpoints_are_gone(api_client, auth_headers, test_user_entity, live):
    acme = _supplier(live)
    assert api_client.get("/api/v1/entity-bill-contacts/xero/", **auth_headers).status_code in (404, 405)
    linked = api_client.post(f"/api/v1/entity-bill-contacts/{acme.id}/xero-link/",
                             data={"xero_contact_id": "cid-x"}, content_type="application/json", **auth_headers)
    assert linked.status_code in (404, 405)
