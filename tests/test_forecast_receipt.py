from base64 import b64encode
from datetime import timedelta
from io import BytesIO
import json
from urllib.parse import parse_qs, urlparse

import pandas as pd
import pytest
import requests
import xlwt

from research.prospective import receipt as workflow


@pytest.fixture
def synthetic(monkeypatch, tmp_path):
    stamp = workflow.OPEN + timedelta(minutes=15)
    monkeypatch.setattr(workflow, "now", lambda: stamp)
    sessions = pd.read_csv(BytesIO(workflow.frozen("sessions.csv"))).session_date
    dates = sessions[sessions.str.startswith("2026-11")]
    payloads = {
        "VIXCLS": list(zip(dates, [18.] * len(dates))),
        "DCOILBRENTEU": [("2026-10-01", 60), ("2026-10-02", 66)],
        "FEDFUNDS": [("2026-10-01", 4)],
        "CPIAUCSL": [("2025-10-01", 100), ("2026-10-01", 103)],
    }
    sha = "a" * 40
    def fetch(url):
        if "api.github.com" in url:
            assert "until=2026-11-30T23:59:59Z" in url
            return json.dumps([{"sha": sha, "commit": {"committer": {
                "date": "2026-11-01T14:00:00Z"}}}]).encode()
        if url == workflow.gpr_url(sha):
            workbook = BytesIO()
            book = xlwt.Workbook()
            sheet = book.add_sheet("GPR")
            for i, key in enumerate(["month", "GPRC_USA", "GPRC_CHN", "GPRC_RUS"]):
                sheet.write(0, i, key)
            for i, value in enumerate(["2026-10-01", 2, 3, 4]):
                sheet.write(1, i, value)
            book.save(workbook)
            return workbook.getvalue()
        query = parse_qs(urlparse(url).query)
        assert query["vintage_date"] == [workflow.DAY]
        name = query["id"][0]
        return pd.DataFrame(payloads[name], columns=["observation_date", name + "_20261130"]).to_csv(
            index=False).encode()
    monkeypatch.setattr(workflow, "download", fetch)
    # Any undeclared network read or GitHub operation fails the test.
    monkeypatch.setattr(requests, "get", lambda *a, **k: pytest.fail("network access"))
    monkeypatch.setattr(workflow, "api", lambda *a, **k: pytest.fail("GitHub access"))
    return tmp_path / "evidence", stamp, payloads


def test_prepare_three_models(synthetic):
    vault, stamp, _ = synthetic
    workflow.capture(vault)
    r = workflow.build(vault, stamp)
    assert r["protocol_sha"] == workflow.FREEZE and r["amendment_sha"] == workflow.AMENDMENT
    expected = dict(vix=18., brent=63., fed=4., inflation=3., covid=0., war=0.,
                    gpr_usa=2., gpr_china=3., gpr_russia=4.)
    assert r["features"] == pytest.approx(expected)
    assert r["feature_periods"]["cpi"] == "2026-10"
    for name, weights in json.loads(workflow.frozen("models.json"))["models"].items():
        assert r["predictions"][name] == pytest.approx(
            weights["const"] + sum(expected[k] * w for k, w in weights.items() if k != "const"))
    for name, record in r["sources"].items():
        assert record["sha256"] == workflow.sha256((vault / name).read_bytes()).hexdigest()


@pytest.mark.parametrize("problem", ["missing session", "missing rate", "unavailable"])
def test_exclusion_shared(synthetic, problem, monkeypatch):
    vault, stamp, inputs = synthetic
    if problem == "missing session":
        inputs["VIXCLS"].pop()
    elif problem == "missing rate":
        inputs["FEDFUNDS"].clear()
    elif problem == "unavailable":
        def unavailable(url):
            raise requests.ConnectionError("synthetic outage")
        monkeypatch.setattr(workflow, "download", unavailable)
    workflow.capture(vault)
    r = workflow.build(vault, stamp)
    assert r["exclusion"] and "predictions" not in r


def test_outside_window_and_future_retrieval(synthetic, monkeypatch):
    vault, stamp, _ = synthetic
    monkeypatch.setattr(workflow, "now", lambda: workflow.OPEN - timedelta(seconds=1))
    with pytest.raises(ValueError, match="Outside"):
        workflow.capture(vault)
    assert not vault.exists()
    monkeypatch.setattr(workflow, "now", lambda: stamp)
    workflow.capture(vault)
    assert "provenance" in workflow.build(vault, stamp - timedelta(seconds=1))["exclusion"]
    with pytest.raises(ValueError, match="Outside"):
        workflow.build(vault, workflow.CLOSE + timedelta(seconds=1))


def test_first_owner_status_across_pages(monkeypatch):
    records = [[dict(context=workflow.CONTEXT, creator={"login": "other"}, id=1, created_at="00")],
               [dict(context=workflow.CONTEXT, creator={"login": workflow.OWNER}, id=i, created_at="01")
                for i in [3, 2]]]
    def api(path, paginate=False):
        assert paginate and workflow.FREEZE in path
        return records
    monkeypatch.setattr(workflow, "api", api)
    assert workflow.governing()["id"] == 2


@pytest.mark.parametrize("exclude", [False, True])
@pytest.mark.parametrize("lose_response", [False, True])
def test_mock_registration_and_repeat(synthetic, monkeypatch, exclude, lose_response):
    vault, stamp, inputs = synthetic
    if exclude:
        inputs["VIXCLS"].pop()
    workflow.capture(vault)
    r = workflow.build(vault, stamp)
    (vault / "receipt.json").write_text(json.dumps(r))
    sha = "b" * 40
    statuses = []
    contents = {}

    def api(path, payload=None, paginate=False):
        if path == "user":
            return {"login": workflow.OWNER}
        if paginate:
            return [statuses]
        if path.endswith("/git/commits/" + workflow.AMENDMENT):
            return {"tree": {"sha": "anchor-tree"}}
        if path.endswith("/git/trees"):
            entry, = payload["tree"]
            assert entry["path"] == workflow.RECEIPT
            contents["value"] = entry["content"]
            return {"sha": "tree"}
        if path.endswith("/git/commits"):
            assert payload["parents"] == [workflow.AMENDMENT]
            return {"sha": sha}
        if "/git/matching-refs/" in path:
            return []
        if path.endswith("/git/refs"):
            assert payload["sha"] == sha
            return {}
        if "/contents/" in path:
            assert path.endswith(workflow.RECEIPT + "?ref=" + sha)
            return {"content": b64encode(contents["value"].encode()).decode()}
        assert path.endswith("/statuses/" + workflow.FREEZE)
        assert payload["context"] == workflow.CONTEXT and payload["target_url"].endswith(sha)
        status = dict(payload, id=7, created_at=stamp.isoformat(), creator={"login": workflow.OWNER})
        statuses.append(status)
        if lose_response:
            raise ConnectionError("Simulated lost response after acceptance")
        return status

    monkeypatch.setattr(workflow, "api", api)
    if lose_response:
        with pytest.raises(ConnectionError):
            workflow.publish(vault, r)
        assert not (vault / "registration.json").exists()
        monkeypatch.setattr(workflow, "now", lambda: workflow.CLOSE + timedelta(days=1))
        def read_only(path, payload=None, paginate=False):
            assert payload is None and (paginate or "/contents/" in path)
            return api(path, paginate=paginate)
        monkeypatch.setattr(workflow, "api", read_only)
        audit = workflow.recover(vault)
        assert audit == json.loads((vault / "registration.json").read_text())
        assert audit["first"] == statuses[0]
        assert audit["disposition"] == ("FORECAST_EXCLUDED" if exclude else "VERIFIED_FORECAST")
        assert len(statuses) == 1
        return
    assert workflow.publish(vault, r) == 7
    assert json.loads(contents["value"]) == r
    assert ("exclusion" in r) == exclude
    with pytest.raises(ValueError, match="already governs"):
        workflow.publish(vault, r)
    assert len(statuses) == 1

def test_non_owner_cannot_write(synthetic, monkeypatch):
    vault, stamp, _ = synthetic
    workflow.capture(vault)
    r = workflow.build(vault, stamp)
    def api(path, *args, **kwargs):
        assert path == "user"
        return {"login": "github-actions[bot]"}
    monkeypatch.setattr(workflow, "api", api)
    with pytest.raises(ValueError, match="owner"):
        workflow.publish(vault, r)

@pytest.mark.parametrize("filename", ["GPR", "CPIAUCSL", "gpr_lookup.json"])
@pytest.mark.parametrize("damage", ["delete", "alter"])
def test_earlier_exclusion_cannot_hide_damaged_evidence(synthetic, monkeypatch, filename, damage):
    vault, stamp, _ = synthetic
    fetch = workflow.download
    def outage(url):
        if "id=VIXCLS" in url:
            raise requests.ConnectionError("synthetic VIX outage")
        return fetch(url)
    monkeypatch.setattr(workflow, "download", outage)
    workflow.capture(vault)
    receipt = workflow.build(vault, stamp)
    assert "VIXCLS acquisition failed" in receipt["exclusion"]
    path = vault / filename
    if damage == "delete":
        path.unlink()
    else:
        path.write_bytes(b"altered")
    def read_only(endpoint, paginate=False):
        if endpoint == "user":
            return {"login": workflow.OWNER}
        assert paginate and "/statuses" in endpoint
        return [[]]
    monkeypatch.setattr(workflow, "api", read_only)
    with pytest.raises((FileNotFoundError, ValueError)):
        workflow.publish(vault, receipt)


@pytest.mark.parametrize("series", workflow.SERIES)
def test_malformed_source_date_is_one_shared_exclusion(synthetic, series):
    vault, stamp, inputs = synthetic
    inputs[series].append(("not-a-date", 2))
    workflow.capture(vault)
    receipt = workflow.build(vault, stamp)
    assert receipt["exclusion"] == f"Malformed observation date in {series}"
    assert "predictions" not in receipt
    assert receipt["sources"][series]["sha256"] == workflow.sha256((vault / series).read_bytes()).hexdigest()


@pytest.mark.parametrize("fault", ["late", "different bytes", "wrong URL", "absent"])
def test_recovery_never_substitutes_another_receipt(synthetic, monkeypatch, fault):
    vault, stamp, _ = synthetic
    workflow.capture(vault)
    receipt = workflow.build(vault, stamp)
    (vault / "receipt.json").write_text(json.dumps(receipt))
    first = dict(context=workflow.CONTEXT, creator={"login": workflow.OWNER}, id=2,
                 created_at=(workflow.CLOSE + timedelta(seconds=1) if fault == "late" else stamp).isoformat(),
                 target_url=f"https://github.com/{workflow.REPO}/commit/" + "b"*40)
    if fault == "wrong URL":
        first["target_url"] = "https://example.org/wrong"
    def read_only(endpoint, paginate=False):
        if paginate:
            return [[]] if fault == "absent" else [[dict(first, id=3)], [first]]
        assert fault == "different bytes" and endpoint.endswith("b"*40)
        return {"content": b64encode(b"another receipt").decode()}
    monkeypatch.setattr(workflow, "api", read_only)
    monkeypatch.setattr(workflow, "now", lambda: workflow.CLOSE + timedelta(days=1))
    monkeypatch.setattr("sys.argv", ["receipt", "recover", "--vault", str(vault)])
    workflow.main()
    audit = json.loads((vault / "registration.json").read_text())
    if fault == "absent":
        assert audit["disposition"] == "MISSED_RECEIPT" and audit["first"] is None
    else:
        assert audit["disposition"] == "FORECAST_EXCLUDED" and audit["first"] == first


def test_lookup_is_verified_when_gpr_workbook_download_fails(synthetic, monkeypatch):
    vault, stamp, _ = synthetic
    fetch = workflow.download
    def unavailable(url):
        if url.startswith("https://raw.githubusercontent.com/"):
            raise requests.ConnectionError("synthetic GPR outage")
        return fetch(url)
    monkeypatch.setattr(workflow, "download", unavailable)
    workflow.capture(vault)
    receipt = workflow.build(vault, stamp)
    assert "GPR acquisition failed" in receipt["exclusion"]
    (vault / "gpr_lookup.json").write_bytes(b"changed")
    with pytest.raises(ValueError, match="lookup.*hash mismatch"):
        workflow.build(vault, stamp)


def test_malformed_gpr_date_is_a_shared_exclusion(synthetic, monkeypatch):
    vault, stamp, _ = synthetic
    fetch = workflow.download
    def malformed(url):
        if not url.startswith("https://raw.githubusercontent.com/"):
            return fetch(url)
        stream = BytesIO()
        book = xlwt.Workbook()
        sheet = book.add_sheet("GPR")
        for i, (key, value) in enumerate(zip(["month", *workflow.COUNTRIES], ["bad-date", 2, 3, 4])):
            sheet.write(0, i, key)
            sheet.write(1, i, value)
        book.save(stream)
        return stream.getvalue()
    monkeypatch.setattr(workflow, "download", malformed)
    workflow.capture(vault)
    receipt = workflow.build(vault, stamp)
    assert receipt["exclusion"] == "Malformed observation date in GPR" and "predictions" not in receipt

def test_january_manual_prepare_and_status_namespace(tmp_path, monkeypatch):
    schedule = workflow.SCHEDULES["2027-01"]
    assert schedule.opens.isoformat() == "2026-12-31T16:30:00-05:00"
    assert schedule.closes.isoformat() == "2026-12-31T23:59:59-05:00"
    stamp = schedule.opens + timedelta(minutes=1)
    monkeypatch.setattr(workflow, "now", lambda: stamp)
    sessions = pd.read_csv(BytesIO(workflow.frozen("sessions.csv"))).session_date
    inputs = {
        "VIXCLS": [(d, 20) for d in sessions if d.startswith("2026-12")],
        "DCOILBRENTEU": [("2026-11-30", 60)],
        "FEDFUNDS": [("2026-11-01", 4)],
        "CPIAUCSL": [("2025-11-01", 100), ("2026-11-01", 103)],
    }
    # A future-dated archive row must not enter the predictor.
    inputs["VIXCLS"].append(("2027-01-04", 999))
    def download(url):
        if "api.github.com" in url:
            assert "until=2026-12-31T23:59:59Z" in url
            return json.dumps([{"sha": "c"*40, "commit": {"committer": {
                "date": "2026-12-01T14:00:00Z"}}}]).encode()
        if url == workflow.gpr_url("c"*40):
            book = xlwt.Workbook()
            sheet = book.add_sheet("GPR")
            for i, (key, value) in enumerate(zip(["month", *workflow.COUNTRIES], ["2026-11-01", 2, 3, 4])):
                sheet.write(0, i, key)
                sheet.write(1, i, value)
            output = BytesIO()
            book.save(output)
            return output.getvalue()
        query = parse_qs(urlparse(url).query)
        assert query["vintage_date"] == ["2026-12-31"]
        name = query["id"][0]
        return pd.DataFrame(inputs[name], columns=["observation_date", name+"_20261231"]).to_csv(index=False).encode()

    monkeypatch.setattr(workflow, "download", download)
    vault = tmp_path / "january"
    monkeypatch.setattr("sys.argv", ["receipt", "prepare", "--target", "2027-01", "--vault", str(vault)])
    monkeypatch.setattr(workflow, "api", lambda *a, **k: pytest.fail("GitHub write or read during prepare"))
    workflow.main()
    receipt = json.loads((vault / "receipt.json").read_text())
    assert receipt["target"] == "2027-01"
    assert receipt["feature_periods"] == dict(vix="2026-12", brent="2026-11", fed="2026-11",
                                               gpr="2026-11", cpi="2026-11")
    assert receipt["features"]["vix"] == 20 and len(receipt["predictions"]) == 3
    assert schedule.receipt.endswith("/2027-01.json") and schedule.branch == "receipts/2027-01"
    def statuses(path, paginate=False):
        assert paginate and workflow.FREEZE in path
        first = dict(creator={"login": workflow.OWNER}, created_at=stamp.isoformat())
        return [[dict(first, id=1, context=workflow.CONTEXT),
                 dict(first, id=2, context="prospective-vix/v1/receipt/2027-01")]]
    monkeypatch.setattr(workflow, "api", statuses)
    assert workflow.governing(schedule)["id"] == 2
    with pytest.raises(ValueError, match="Outside"):
        workflow.window(schedule.closes + timedelta(seconds=1), schedule)

    from datetime import timezone
    import subprocess
    sha = "d"*40
    entries = []
    files = {}
    writes = []
    clock = [stamp]
    monkeypatch.setattr(workflow, "now", lambda: clock[0])
    def fake(path, payload=None, paginate=False):
        if payload is not None: writes.append(path)
        if paginate: return [[dict(context=workflow.CONTEXT, id=1, creator={"login": workflow.OWNER}, created_at=stamp.isoformat())], entries]
        if path=="user": return {"login":workflow.OWNER}
        if path.endswith(workflow.AMENDMENT): return {"tree":{"sha":"anchor"}}
        if path.endswith("/git/trees"):
            item,=payload["tree"]; assert item["path"].endswith("/2027-01.json")
            files["receipt"]=item["content"];return {"sha":"tree"}
        if path.endswith("/git/commits"): return {"sha":sha}
        if "/matching-refs/" in path: assert path.endswith("/receipts/2027-01");return []
        if path.endswith("/git/refs"): assert payload["ref"]=="refs/heads/receipts/2027-01";return {}
        if "/contents/" in path:
            assert path.endswith("/2027-01.json?ref="+sha)
            return {"content":b64encode(files["receipt"].encode()).decode()}
        assert path.endswith("/statuses/"+workflow.FREEZE)
        assert payload["context"]=="prospective-vix/v1/receipt/2027-01"
        entries.append(dict(payload,id=2,created_at=schedule.closes.astimezone(timezone.utc).isoformat(),creator={"login":workflow.OWNER}))
        raise subprocess.CalledProcessError(1,"mock lost response")
    monkeypatch.setattr(workflow,"api",fake)
    clock[0]=schedule.closes
    with pytest.raises(subprocess.CalledProcessError):
        workflow.publish(vault,receipt,schedule)
    with pytest.raises(ValueError,match="already governs"):
        workflow.publish(vault,receipt,schedule)
    clock[0]=schedule.closes+timedelta(seconds=1)
    count=len(writes)
    assert workflow.recover(vault,schedule)["disposition"]=="VERIFIED_FORECAST"
    entries[0]["created_at"]=clock[0].isoformat()
    assert workflow.recover(vault,schedule)["disposition"]=="FORECAST_EXCLUDED"
    assert len(writes)==count
    (vault/"VIXCLS").write_bytes(b"altered")
    with pytest.raises(ValueError,match="hash mismatch"):
        workflow.build(vault,stamp,schedule)
