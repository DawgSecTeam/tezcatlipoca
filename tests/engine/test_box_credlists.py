"""Per-box PCR credential lists: one list per box, one account set per OS."""

import json
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))

from engine.engine_event_ops import box_credlist_accounts  # noqa: E402
from quotient.setup import box_credlist_name, build_event_conf  # noqa: E402


def test_linux_and_windows_boxes_get_their_own_account_sets(tmp_path):
    (tmp_path / "box_vulns.json").write_text(json.dumps({"win01": [
        {"name": "local-user-win", "vars": {"USERNAME": "webadmin",
                                           "PASSWORD": "Summ3rNights!77"}},
        {"name": "local-user-win", "vars": {"USERNAME": "decoy", "PASSWORD": "x",
                                           "DESCRIPTION": "out of scope, do not touch"}},
    ]}))
    boxes = [{"name": "web01", "template": "base-ubuntu24.04"},
             {"name": "win01", "template": "base-windows-server"}]
    accounts = box_credlist_accounts(
        tmp_path, boxes, {"admin": "pw1", "user1": "pw2"}, box_password="boxpw")
    assert accounts == {
        "web01": {"admin": "pw1", "user1": "pw2"},
        "win01": {"Administrator": "boxpw", "webadmin": "Summ3rNights!77"},
    }


def test_every_box_references_its_own_list_and_every_list_is_declared():
    ctx = {"teams": {"team1": "101"}, "boxes_per_team": [
        {"name": "web01", "last_octet": 4, "template": "base-ubuntu24.04"},
        {"name": "win01", "last_octet": 3, "template": "base-windows-server"}],
        "team_passwords": {"team1": "pw"}, "event_name": "demo",
        "quotient_admin_password": "adminpw"}
    conf = build_event_conf(ctx, {
        "web01": ["ssh"],
        "win01": [{"name": "IIS FTP"}]})
    by_box = {b["name"]: b for b in conf["box"]}
    assert by_box["web01"]["Ssh"][0]["CredLists"] == ["web01.credlist"]
    assert by_box["win01"]["Ftp"][0]["CredLists"] == ["win01.credlist"]
    declared = {c["CredlistName"] for c in conf["CredlistSettings"]["Credlist"]}
    assert declared == {box_credlist_name("web01"), box_credlist_name("win01")}
