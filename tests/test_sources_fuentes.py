"""Tests for the remote job-board sources and the remote-es seed.

Fixtures are trimmed real payloads recorded 2026-12-10 from:
- We Work Remotely RSS (remote-devops-sysadmin-jobs)
- Working Nomads API (exposed_jobs)
- Remote OK API
- Remotive API (category=devops)
- remote-es/remotes README (lines linking ATS boards)
"""
import json
from pathlib import Path

from radar.sources import (merge_remote_es_boards, parse_remote_es_boards,
                           parse_remoteok, parse_remotive, parse_workingnomads,
                           parse_wwr)

FIX = Path(__file__).parent / "fixtures"


def _json(name):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def test_parse_wwr_region_and_fields():
    jobs = parse_wwr((FIX / "wwr.xml").read_text(encoding="utf-8"))
    assert jobs, "el feed de prueba debe traer ofertas"
    for j in jobs:
        assert j.source == "weworkremotely"
        assert j.title and j.url.startswith("https://weworkremotely.com/")
        assert j.location.startswith("Remote")  # la región del feed va en location
    assert any(":" not in j.title for j in jobs)  # empresa separada del título


def test_parse_workingnomads():
    jobs = parse_workingnomads(_json("workingnomads.json"))
    assert jobs
    for j in jobs:
        assert j.source == "workingnomads"
        assert j.title and j.company
        assert j.url.startswith("https://www.workingnomads.com/job/go/")
        assert j.external_id.isdigit()
        assert j.location.startswith("Remote")


def test_parse_remoteok_skips_legal_notice():
    jobs = parse_remoteok(_json("remoteok.json"))
    assert jobs
    for j in jobs:
        assert j.source == "remoteok"
        assert j.title and j.company
        # la URL enlaza de vuelta a Remote OK (condición de su API)
        assert "remoteok.com" in j.url.lower()


def test_parse_remotive():
    jobs = parse_remotive(_json("remotive.json"))
    assert jobs
    for j in jobs:
        assert j.source == "remotive"
        assert j.title and j.company
        assert j.url.startswith("https://remotive.com/")


def test_parse_remote_es_boards():
    boards = parse_remote_es_boards((FIX / "remote_es_readme.md").read_text(encoding="utf-8"))
    assert "affirm" in boards["greenhouse"]
    assert "remotecom" in boards["greenhouse"]
    assert "contentsquare" in boards["lever"]
    assert "ankorstore" in boards["ashby"]
    assert "booksy-1" in boards["workable"]
    assert "ecovadis" in boards["smartrecruiters"]
    assert "holidaypirates" in boards["personio"]
    assert "producthackers.teamtailor.com" in boards["teamtailor"]


def test_merge_remote_es_boards_dedups_and_adds():
    companies = {"greenhouse": ["affirm", "fastly"],
                 "teamtailor": ["producthackers.teamtailor.com|Product Hackers"]}
    boards = {"greenhouse": ["affirm", "chartboost"], "lever": ["qonto"],
              "teamtailor": ["producthackers.teamtailor.com", "clovrlabs.teamtailor.com"]}
    merged = merge_remote_es_boards(companies, boards)
    assert merged["greenhouse"] == ["affirm", "fastly", "chartboost"]
    assert merged["lever"] == ["qonto"]
    assert merged["teamtailor"] == ["producthackers.teamtailor.com|Product Hackers",
                                     "clovrlabs.teamtailor.com|Clovrlabs"]
    # el dict original no se muta
    assert companies["greenhouse"] == ["affirm", "fastly"]
