"""Attachment (supdoc) ids of bills, checked on the whole target with a fake Intacct behind it."""

import io
import json

import pytest

from target_intacct_v3.client import IntacctSink
from target_intacct_v3.target import TargetIntacctV3

NUMBER = "AB12-CD34-EF56"


class FakeIntacct:
    """supdocid is unique in the company, but a supdoc is visible only in its own entity."""

    def __init__(self):
        self.bills = {}
        self.supdocs = {}
        self.fail_bills = False

    def request_api(self, sink, http_method, endpoint=None, params=None, request_data=None, headers=None):
        entity = sink.entity_id
        (action, body), = request_data.items()

        if action == "query":
            rows = self.query(body)
            return {"data": {"@totalcount": len(rows), body["object"]: rows}}

        if action == "get" and body["@object"] == "supdoc":
            supdoc = self.supdocs.get(body["@key"])
            if not supdoc or supdoc["entity"] != entity:
                return {}
            return {"data": {"supdoc": {"attachments": {"attachment": list(supdoc["files"])}}}}

        if action == "create_supdoc":
            if body["supdocid"] in self.supdocs:
                raise Exception(f"Another record with the value '{body['supdocid']}' already exists")
            self.supdocs[body["supdocid"]] = {"entity": entity, "files": body["attachments"]["attachment"]}
        elif action == "update_supdoc":
            self.supdocs[body["supdocid"]]["files"] += body["attachments"]["attachment"]
        elif action == "delete_supdoc":
            del self.supdocs[body["@key"]]
        elif action in ("create", "update"):
            bill = body["APBILL"]
            if self.fail_bills:
                raise Exception("bill is rejected")
            record_no = bill.get("RECORDNO") or str(len(self.bills) + 1)
            self.bills.setdefault(record_no, {"RECORDNO": record_no, "STATE": "Posted"}).update(bill)
            return {"data": {"apbill": {"RECORDNO": record_no}}}
        return {"data": {}}

    def query(self, body):
        if body["object"] == "GLACCOUNT":
            return [{"RECORDNO": "1", "ACCOUNTNO": "100", "TITLE": "Goods"}]
        if body["object"] != "APBILL":
            return []
        condition = body["filter"].get("and", body["filter"])["equalto"]
        conditions = condition if isinstance(condition, list) else [condition]
        return [
            {field: bill.get(field) for field in body["select"]["field"]}
            for bill in self.bills.values()
            if all(str(bill.get(c["field"])) == str(c["value"]) for c in conditions)
        ]

    def files(self, supdoc_id):
        return [file["attachmentname"] for file in self.supdocs[supdoc_id]["files"]]


@pytest.fixture
def intacct(monkeypatch):
    fake = FakeIntacct()
    monkeypatch.setattr(IntacctSink, "request_api", lambda sink, *args, **kwargs: fake.request_api(sink, *args, **kwargs))
    monkeypatch.setattr(IntacctSink, "accounts", None)
    return fake


@pytest.fixture
def send(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    def _send(external_id, number=NUMBER, entity="VA", files=("1",), **fields):
        for file_id in files:
            (tmp_path / f"{file_id}_bill.pdf").write_bytes(f"content {file_id}".encode())
        record = {
            "externalId": external_id,
            "number": number,
            "invoiceNumber": f"{number}-P",
            "supplierCode": "V-000001",
            "createdAt": "2026-12-29",
            "entityId": entity,
            "attachments": json.dumps([{"id": int(file_id), "name": "bill.pdf"} for file_id in files]),
            "lineItems": json.dumps([{"accountNumber": "100", "totalPrice": 5}]),
            **fields,
        }
        if external_id is None:
            del record["externalId"]
        schema = {"type": "object", "properties": {key: {} for key in record}}
        messages = [
            {"type": "SCHEMA", "stream": "PurchaseInvoices", "schema": schema, "key_properties": []},
            {"type": "RECORD", "stream": "PurchaseInvoices", "record": record},
        ]
        target = TargetIntacctV3(config={"input_path": str(tmp_path)})
        target.listen(io.StringIO("\n".join(json.dumps(message) for message in messages)))
        return target._latest_state["bookmarks"]["PurchaseInvoices"][-1]

    return _send


def test_recreated_invoice_in_another_entity_gets_its_own_supdoc(intacct, send):
    assert send(1000001, entity="VA")["success"]
    # the old bill was deleted in Intacct, its supdoc was left there
    intacct.bills.clear()

    state = send(1000002, entity="FL", files=("2",))

    assert state["success"], state
    assert state["externalId"] == 1000002
    assert intacct.files("B12CD34EF56P-1000001") == ["1_bill.pdf"]
    assert intacct.files("B12CD34EF56P-1000002") == ["2_bill.pdf"]
    assert intacct.bills["1"]["SUPDOCID"] == "B12CD34EF56P-1000002"


def test_long_similar_numbers_do_not_share_a_supdoc(intacct, send):
    send(1000003, number="INV0001ABCD-000111", files=("1",))
    send(1000004, number="INV-0002ABCD-000111", files=("2",))

    assert sorted(bill["SUPDOCID"] for bill in intacct.bills.values()) == ["1ABCD000111P-1000003", "2ABCD000111P-1000004"]
    assert intacct.files("1ABCD000111P-1000003") == ["1_bill.pdf"]
    assert intacct.files("2ABCD000111P-1000004") == ["2_bill.pdf"]
    assert all(len(supdoc_id) <= 20 for supdoc_id in intacct.supdocs)


@pytest.mark.parametrize("fields", [{}, {"id": "7"}])
def test_existing_bill_keeps_its_supdoc(intacct, send, fields):
    old_id = "12CD34EF56P-V-000001"
    intacct.bills["7"] = {
        "RECORDNO": "7", "STATE": "Posted", "RECORDID": f"{NUMBER}-P", "VENDORID": "V-000001", "SUPDOCID": old_id,
    }
    intacct.supdocs[old_id] = {"entity": "VA", "files": [{"attachmentname": "added in Sage.pdf", "attachmentdata": "x"}]}

    assert send(1000001, **fields)["success"]

    assert intacct.bills["7"]["SUPDOCID"] == old_id
    assert intacct.files(old_id) == ["added in Sage.pdf", "1_bill.pdf"]
    assert list(intacct.supdocs) == [old_id]


def test_resending_an_invoice_adds_only_new_files(intacct, send):
    send(1000001, files=("1",))
    send(1000001, files=("1", "2"))

    assert list(intacct.supdocs) == ["B12CD34EF56P-1000001"]
    assert intacct.files("B12CD34EF56P-1000001") == ["1_bill.pdf", "2_bill.pdf"]
    assert len(intacct.bills) == 1


def test_failed_bill_removes_only_its_own_supdoc(intacct, send):
    send(1000003, number="INV0001ABCD-000111")
    intacct.fail_bills = True

    state = send(1000004, number="INV-0002ABCD-000111", files=("2",))

    assert not state["success"]
    assert list(intacct.supdocs) == ["1ABCD000111P-1000003"]


def test_without_external_id_the_vendor_is_used_as_before(intacct, send):
    assert send(None)["success"]
    assert list(intacct.supdocs) == ["12CD34EF56P-V-000001"]
