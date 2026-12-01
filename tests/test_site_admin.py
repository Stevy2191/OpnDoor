import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def login(c, email, pw="password123"):
    c.post("/logout")
    return c.post("/login", data={"email": email, "password": pw})


def add(c, name, email, **data):
    data.setdefault("signin", "password")
    data.setdefault("password", "password123")
    return c.post("/users", data={"name": name, "email": email, **data})


@pytest.fixture
def world(client):
    """Admin, two sites, a site admin for North, an operator at each site."""
    c = client
    c.post("/setup", data={"name": "Ada Admin", "email": "ada@example.com", "password": "password123"})
    c.post("/sites", data={"name": "North Campus", "host": "demo", "timezone": "America/New_York"})
    add(c, "Sid Siteadmin", "sid@example.com", role="site_admin", site_ids=["2"])
    add(c, "Nora North", "nora@example.com", role="operator", site_ids=["2"])
    add(c, "Dan Demo", "dan@example.com", role="operator", door_ids=["1:demo-front"])
    add(c, "Bo Both", "bo@example.com", role="operator", door_ids=["1:demo-side", "2:demo-side"])
    login(c, "sid@example.com")
    return c


def test_site_admin_sees_only_their_site(world):
    c = world
    assert "2:demo-front" in c.get("/doors").text and "1:demo-front" not in c.get("/doors").text
    for path in ["/calendars", "/holidays", "/alerts", "/reports", "/screens", "/history", "/devices"]:
        assert c.get(path).status_code == 200, path
    nav = c.get("/").text
    assert "Site admin" in nav
    for link in ['href="/alerts"', 'href="/reports"', 'href="/screens"', 'href="/holidays"', 'href="/calendars"',
                 'href="/history"', 'href="/devices"']:
        assert link in nav, link
    for link in ['href="/users"', 'href="/sites"', 'href="/settings"']:
        assert link not in nav, link


def test_site_admin_cannot_manage_people_sites_devices_or_history(world):
    c = world
    for path in ["/users", "/users/new", "/users/3", "/unifi-people", "/sites", "/settings", "/devices/raw?site=2"]:
        assert c.get(path, follow_redirects=False).status_code == 403, path
    assert add(c, "Sneaky", "sneaky@example.com", role="operator", site_ids=["2"]).status_code == 403
    assert c.post("/users/3/delete").status_code == 403
    # their own site's page is only buildings and floor plans; no console settings, no other sites
    page = c.get("/sites/2").text
    assert "Buildings" in page and "Console connection" not in page
    assert c.post("/sites/2", data={"name": "x", "host": "demo", "timezone": "UTC"}).status_code == 403
    assert "isn" in c.get("/sites/1", follow_redirects=True).text
    # the Emergency button for their site still works
    r = c.post("/emergency", data={"mode": "lockdown", "site_ids": ["2"], "confirm": "lockdown"}, follow_redirects=True)
    assert r.status_code == 200
    # reports: their sites' history and devices, but not the list of everyone in OpnDoor
    kinds = c.get("/reports/new").text
    assert "Change history" in kinds and "Devices" in kinds and "People and roles" not in kinds
    assert c.get("/reports/download/people", follow_redirects=False).status_code in (302, 303)
    # history: only their site, read-only
    hist = c.get("/history").text
    assert "Nora North" in hist or "North" in hist
    assert "Dan Demo" not in hist  # added for the other site only


def test_site_admin_alerts_are_their_own(world):
    from sqlmodel import select
    from app.db import session_scope
    from app.models import AlertRule, User
    c = world
    with session_scope() as s:
        sid = s.exec(select(User).where(User.email == "sid@example.com")).one().id
        nora = s.exec(select(User).where(User.email == "nora@example.com")).one().id
        s.add(AlertRule(name="Admin's alert", kind="held_open", site_id=2, created_by=1, user_ids="1"))
        s.commit()
    form = c.get("/alerts/new").text
    assert "Sid Siteadmin" in form and "Nora North" not in form  # only themselves to send to
    c.post("/alerts/save", data={"kind": "held_open", "name": "My alert", "site_id": "2",
                                 "users": [str(sid), str(nora)], "minutes": "10"})
    page = c.get("/alerts").text
    assert "My alert" in page and "Admin's alert" not in page  # an admin's alert at their site isn't theirs
    with session_scope() as s:
        assert s.exec(select(AlertRule).where(AlertRule.name == "My alert")).one().user_ids == str(sid)


def test_admin_deletes_a_person(world):
    from sqlmodel import select
    from app.db import session_scope
    from app.models import AuditLog, Schedule, User, UserSite
    c = world
    login(c, "nora@example.com")
    c.post("/schedules", data={"mode": "unlock", "label": "Nora's event", "door_ids": ["2:demo-front"],
                               "day": "2030-01-02", "start": "09:00", "end": "10:00"})
    login(c, "ada@example.com")
    with session_scope() as s:
        nora = s.exec(select(User).where(User.email == "nora@example.com")).one().id
    assert "Delete Nora North" in c.get(f"/users/{nora}").text
    r = c.post(f"/users/{nora}/delete", follow_redirects=True)
    assert "Deleted Nora North" in r.text and "Nora North" not in c.get("/users").text
    with session_scope() as s:
        assert s.get(User, nora) is None
        assert not s.exec(select(UserSite).where(UserSite.user_id == nora)).all()
        ev = s.exec(select(Schedule).where(Schedule.label == "Nora's event")).one()
        assert ev.created_by is None  # what they made stays
        assert s.exec(select(AuditLog).where(AuditLog.action == "user.delete")).one()
    assert login(c, "nora@example.com").url.path == "/login"  # can't sign in any more
    # not yourself, not the main admin
    login(c, "ada@example.com")
    assert "Delete Ada" not in c.get("/users/1").text
    assert "delete yourself or the main admin" in c.post("/users/1/delete", follow_redirects=True).text


def test_site_admin_calendars_limited_to_their_doors(world):
    c = world
    login(c, "ada@example.com")
    c.post("/calendars", data={"name": "Demo bookings", "url": "http://127.0.0.1:9/x.ics", "enabled": "on",
                               "default_doors": ["1:demo-front"]})
    login(c, "sid@example.com")
    assert "Demo bookings" not in c.get("/calendars").text
    assert c.get("/calendars/1", follow_redirects=True).url.path == "/calendars"
    # a calendar using another site's door has that door dropped
    r = c.post("/calendars", data={"name": "North bookings", "url": "http://127.0.0.1:9/n.ics", "enabled": "on",
                                   "default_doors": ["2:demo-front", "1:demo-side"]}, follow_redirects=True)
    assert "North bookings" in c.get("/calendars").text
    from app.db import session_scope
    from app.models import CalendarFeed
    from sqlmodel import select
    with session_scope() as s:
        feed = s.exec(select(CalendarFeed).where(CalendarFeed.name == "North bookings")).one()
        assert feed.default_door_ids == "2:demo-front"


def test_site_admin_needs_a_site(client):
    client.post("/setup", data={"name": "Ada", "email": "ada@example.com", "password": "password123"})
    r = add(client, "Sid", "sid@example.com", role="site_admin")
    assert "Pick at least one site" in r.text


def test_operator_cannot_reach_manager_pages(world):
    c = world
    login(c, "nora@example.com")
    for path in ["/users", "/calendars", "/history", "/sites"]:
        assert c.get(path).status_code == 403, path


def test_main_admin_is_protected(client):
    c = client
    c.post("/setup", data={"name": "Ada", "email": "ada@example.com", "password": "password123"})
    assert "Main admin" in c.get("/users").text
    add(c, "Ben", "ben@example.com", role="admin")
    login(c, "ben@example.com")
    assert "Only an admin" in c.get("/users/1", follow_redirects=True).text
    c.post("/users/1", data={"name": "x", "email": "ada@example.com", "role": "operator", "signin": "password"})
    login(c, "ada@example.com")
    r = c.get("/users").text
    assert "★ Main admin" in r and ">x<" not in r


def test_setup_code_required(client, monkeypatch):
    from app import config
    monkeypatch.setattr(config, "SETUP_CODE", "ABCD-1234")
    r = client.post("/setup", data={"name": "Mal", "email": "mal@example.com", "password": "password123",
                                    "setup_code": "nope"})
    assert "setup code isn" in r.text
    r = client.post("/setup", data={"name": "Ada", "email": "ada@example.com", "password": "password123",
                                    "setup_code": "abcd-1234"})
    assert "Hi, Ada" in r.text


def test_real_install_without_console_has_no_demo_site(client, monkeypatch):
    from app import config
    monkeypatch.setattr(config, "DRY_RUN", False)
    r = client.post("/setup", data={"name": "Ada", "email": "ada@example.com", "password": "password123"})
    assert r.url.path == "/sites/new" and "Connect your UniFi Access console" in r.text
    assert "Demo mode" not in r.text
    home = client.get("/").text
    assert "Connect a console" in home and "Fellowship Hall" not in home


def test_door_operator_holidays_and_keep_unlocked(world):
    from sqlmodel import select
    from app.db import session_scope
    from app.models import Holiday
    c = world
    login(c, "ada@example.com")
    c.post("/holidays", data={"name": "Admin's closure", "start": "2030-07-03", "mode": "allday", "site": "2"})
    # Nora has all doors at North (site 2)
    login(c, "nora@example.com")
    nav = c.get("/").text
    assert 'href="/holidays"' in nav and 'href="/history"' not in nav and 'href="/devices"' not in nav
    r = c.post("/holidays", data={"name": "North closed", "start": "2030-07-04", "mode": "allday", "site": "2"},
               follow_redirects=True)
    assert "Added North closed" in r.text
    page = c.get("/holidays").text
    assert "Holidays from UniFi Access" not in page
    with session_scope() as s:
        mine = s.exec(select(Holiday).where(Holiday.name == "North closed")).one().id
        admins = s.exec(select(Holiday).where(Holiday.name == "Admin's closure")).one().id
    assert f"/holidays/{mine}/edit" in page and f"/holidays/{admins}/edit" not in page  # only their own
    assert "isn" in c.get(f"/holidays/{admins}/edit", follow_redirects=True).text
    # not at other sites
    r = c.post("/holidays", data={"name": "Elsewhere", "start": "2030-07-05", "mode": "allday", "site": "1"},
               follow_redirects=True)
    assert "sites you look after" in r.text
    # Keep unlocked until set back: site admins and up only
    door = c.get("/doors/2:demo-front").text
    assert 'value="hold"' not in door
    r = c.post("/quick-unlock", data={"door_ids": ["2:demo-front"], "mode": "hold"}, follow_redirects=True)
    assert "Only site admins and admins can keep a door unlocked" in r.text
    # Bo has one door at each site: holidays only for that door, not the whole site
    login(c, "bo@example.com")
    r = c.post("/holidays", data={"name": "Whole site", "start": "2030-07-06", "mode": "allday", "site": "2"},
               follow_redirects=True)
    assert "You only have some doors at North Campus" in r.text
    r = c.post("/holidays", data={"name": "Just my door", "start": "2030-07-06", "mode": "allday", "sites": ["2"],
                                  "where": "1", "scope_2": "some", "doors": ["2:demo-side"]}, follow_redirects=True)
    assert "Added Just my door" in r.text
    with session_scope() as s:
        assert s.exec(select(Holiday).where(Holiday.name == "Just my door")).one().door_ids == "2:demo-side"


def test_site_admin_keeps_doors_unlocked(world):
    c = world  # signed in as Sid, site admin for North
    assert 'value="hold"' in c.get("/doors/2:demo-front").text
    r = c.post("/quick-unlock", data={"door_ids": ["2:demo-front"], "mode": "hold"}, follow_redirects=True)
    assert "Only site admins" not in r.text
