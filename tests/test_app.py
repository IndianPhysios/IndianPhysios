import importlib
import io
import os
import sys
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


@pytest.fixture()
def appmod(tmp_path, monkeypatch):
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("ADMIN_EMAIL", "owner@example.com")
    for var in ("DATABASE_URL", "RENDER", "FLASK_ENV", "BREVO_API_KEY", "BREVO_FROM_EMAIL", "SMTP_HOST", "TRUST_PROXY_HEADERS"):
        monkeypatch.delenv(var, raising=False)
    if "app" in sys.modules:
        mod = importlib.reload(sys.modules["app"])
    else:
        mod = importlib.import_module("app")
    mod.app.config["TESTING"] = True
    mod._rate.clear()
    sent = []
    monkeypatch.setattr(mod, "send_email", lambda to, subject, body, **kw: sent.append((to, subject, body)) or True)
    mod.sent_emails = sent
    return mod


@pytest.fixture()
def client(appmod):
    return appmod.app.test_client()


NEW = "2026-12-16T00:00:00"


def add_user(mod, email, name="Test Physio", verified_email=1, verified_physio=0, disabled=0, role="user",
             state="Gujarat", city="Anand", photo=True, website="", qualification="", specialization="",
             graduation_year=None, experience="", feature_on_home=0, created_at=NEW, mpt_year=None, birth_year=None):
    c = mod.db()
    cur = c.execute(
        "INSERT INTO users(name,email,password_hash,state,city,pincode,verified_email,verified_physio,disabled,role,photo,photo_data,photo_mime,website,"
        "qualification,specialization,graduation_year,experience,feature_on_home,created_at,mpt_year,birth_year) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (name, email, mod.generate_password_hash("correct horse battery"), state, city, "388001", verified_email,
         verified_physio, disabled, role, "user_x.jpeg" if photo else "", b"\xff\xd8\xff-jpeg" if photo else None,
         "image/jpeg" if photo else "", website, qualification, specialization, graduation_year, experience,
         feature_on_home, created_at, mpt_year, birth_year),
    )
    c.commit()
    uid = cur.lastrowid
    c.close()
    return uid


def csrf(client):
    client.get("/login")
    with client.session_transaction() as s:
        return s["csrf"]


def login_as(client, uid):
    with client.session_transaction() as s:
        s["user_id"] = uid
        s["csrf"] = "t"
    return "t"


# --- Profile photos -------------------------------------------------------

def test_find_physio_uses_photo_route_and_photo_is_public(appmod, client):
    uid = add_user(appmod, "a@example.com")
    html = client.get("/find-physio?state=Gujarat").get_data(as_text=True)
    assert f"/media/profile/{uid}" in html
    assert 'src="user_x.jpeg"' not in html
    r = client.get(f"/media/profile/{uid}?size=card")
    assert r.status_code == 200 and r.mimetype == "image/jpeg"


def test_public_profile_uses_photo_route(appmod, client):
    uid = add_user(appmod, "a@example.com")
    html = client.get(f"/public-physio/{uid}").get_data(as_text=True)
    assert f"/media/profile/{uid}" in html


def test_photo_hidden_for_disabled_or_unverified(appmod, client):
    disabled = add_user(appmod, "d@example.com", disabled=1)
    unverified = add_user(appmod, "u@example.com", verified_email=0)
    assert client.get(f"/media/profile/{disabled}").status_code == 404
    assert client.get(f"/media/profile/{unverified}").status_code == 404
    login_as(client, unverified)
    assert client.get(f"/media/profile/{unverified}").status_code == 200  # owner can still see own photo


# --- Admin / roles ---------------------------------------------------------

def test_admin_email_owner_is_super_admin(appmod, client):
    uid = add_user(appmod, "Owner@Example.com", role="user")
    login_as(client, uid)
    assert client.get("/admin").status_code == 200
    assert client.get("/staff/admin").status_code == 200
    assert client.get("/staff/moderation").status_code == 200


def test_regular_user_cannot_reach_admin(appmod, client):
    uid = add_user(appmod, "someone@example.com")
    login_as(client, uid)
    assert client.get("/admin").status_code == 403
    assert client.get("/staff/admin").status_code == 403


def test_role_admin_can_reach_admin(appmod, client):
    uid = add_user(appmod, "staff@example.com", role="admin")
    login_as(client, uid)
    assert client.get("/admin").status_code == 200


def test_verify_is_audited(appmod, client):
    owner = add_user(appmod, "owner@example.com")
    target = add_user(appmod, "t@example.com")
    token = login_as(client, owner)
    client.post(f"/admin/verify/{target}", data={"csrf_token": token})
    c = appmod.db()
    assert c.execute("SELECT verified_physio FROM users WHERE id=?", (target,)).fetchone()["verified_physio"] == 1
    assert c.execute("SELECT COUNT(*) AS n FROM admin_audit_log WHERE action='verified_physio'").fetchone()["n"] == 1
    c.close()


# --- Website field --------------------------------------------------------

@pytest.mark.parametrize("value,expected", [
    ("https://clinic.example", "https://clinic.example"),
    ("clinic.example/about", "https://clinic.example/about"),
    ("javascript:alert(1)", ""),
    ("JaVaScRiPt:alert(1)", ""),
    ("data:text/html,hi", ""),
    ("http://x\" onmouseover=1", ""),
    ("", ""),
])
def test_safe_website(appmod, value, expected):
    assert appmod.safe_website(value) == expected


def test_existing_javascript_website_not_rendered(appmod, client):
    uid = add_user(appmod, "a@example.com", website="javascript:alert(1)")
    html = client.get(f"/public-physio/{uid}").get_data(as_text=True)
    assert "javascript:alert" not in html


def test_edit_profile_rejects_javascript_website(appmod, client):
    uid = add_user(appmod, "a@example.com")
    token = login_as(client, uid)
    client.post("/profile/edit", data={"csrf_token": token, "name": "A", "pincode": "388001", "website": "javascript:alert(1)"})
    c = appmod.db()
    assert c.execute("SELECT website FROM users WHERE id=?", (uid,)).fetchone()["website"] == ""
    c.close()


def test_edit_profile_normalizes_location(appmod, client):
    uid = add_user(appmod, "a@example.com")
    token = login_as(client, uid)
    client.post("/profile/edit", data={"csrf_token": token, "name": " A ", "pincode": "388001", "state": " gujrat ", "city": "Anand  "})
    c = appmod.db()
    row = c.execute("SELECT state, city, name FROM users WHERE id=?", (uid,)).fetchone()
    c.close()
    assert (row["state"], row["city"], row["name"]) == ("Gujarat", "Anand", "A")


# --- Rate limit IP -----------------------------------------------------------

def test_client_ip_uses_cloudflare_header_in_production(appmod, monkeypatch):
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "1")
    with appmod.app.test_request_context("/", headers={"CF-Connecting-IP": "203.0.113.9", "X-Forwarded-For": "1.2.3.4, 10.0.0.1"}, environ_base={"REMOTE_ADDR": "127.0.0.1"}):
        assert appmod.client_ip() == "203.0.113.9"


def test_client_ip_ignores_headers_locally(appmod):
    with appmod.app.test_request_context("/", headers={"CF-Connecting-IP": "203.0.113.9"}, environ_base={"REMOTE_ADDR": "127.0.0.1"}):
        assert appmod.client_ip() == "127.0.0.1"


# --- Patient messages ---------------------------------------------------------

def _send(client, uid, token, **extra):
    data = {"csrf_token": token, "patient_name": "Pat", "patient_email": "pat@example.com", "body": "My knee hurts"}
    data.update(extra)
    return client.post(f"/patient-message/{uid}", data=data)


def inquiry_count(mod):
    c = mod.db()
    n = c.execute("SELECT COUNT(*) AS n FROM patient_inquiries").fetchone()["n"]
    c.close()
    return n


def test_patient_message_saved_and_physio_emailed_without_health_details(appmod, client):
    uid = add_user(appmod, "physio@example.com")
    token = csrf(client)
    assert _send(client, uid, token).status_code == 302
    assert inquiry_count(appmod) == 1
    assert len(appmod.sent_emails) == 1
    to, subject, body = appmod.sent_emails[0]
    assert to == "physio@example.com"
    assert "knee" not in body


def test_patient_message_duplicate_is_ignored(appmod, client):
    uid = add_user(appmod, "physio@example.com")
    token = csrf(client)
    _send(client, uid, token)
    _send(client, uid, token)
    assert inquiry_count(appmod) == 1


def test_patient_message_honeypot(appmod, client):
    uid = add_user(appmod, "physio@example.com")
    token = csrf(client)
    _send(client, uid, token, website_url="http://spam.example")
    assert inquiry_count(appmod) == 0
    assert appmod.sent_emails == []


# --- Search, verification, pages ------------------------------------------------

def test_verified_physio_badge_and_ordering(appmod, client):
    add_user(appmod, "a@example.com", name="Aaron", verified_physio=0)
    add_user(appmod, "z@example.com", name="Zara", verified_physio=1)
    html = client.get("/find-physio?state=Gujarat").get_data(as_text=True)
    assert html.count('class="ux-verified ') == 1
    assert html.index("Zara") < html.index("Aaron")


def test_register_normalizes_state(appmod, client):
    token = csrf(client)
    client.post("/register", data={"csrf_token": token, "name": "N", "email": "n@example.com", "password": "longenough1",
                                   "pincode": "388001", "state": "Gujrat", "city": " Himatnagar ", "graduation_year": "2018", "birth_year": "1994",
                                   "photo": (io.BytesIO(b"\xff\xd8\xff-jpeg"), "me.jpg")},
                content_type="multipart/form-data")
    c = appmod.db()
    row = c.execute("SELECT state, city FROM users WHERE email='n@example.com'").fetchone()
    c.close()
    assert (row["state"], row["city"]) == ("Gujarat", "Himatnagar")


def test_resend_verification_sends_new_link(appmod, client):
    add_user(appmod, "new@example.com", verified_email=0)
    token = csrf(client)
    client.post("/resend-verification", data={"csrf_token": token, "email": "new@example.com"})
    assert len(appmod.sent_emails) == 1 and "/verify/" in appmod.sent_emails[0][2]


def test_resend_verification_skips_verified_and_unknown(appmod, client):
    add_user(appmod, "done@example.com", verified_email=1)
    token = csrf(client)
    client.post("/resend-verification", data={"csrf_token": token, "email": "done@example.com"})
    client.post("/resend-verification", data={"csrf_token": token, "email": "nobody@example.com"})
    assert appmod.sent_emails == []


@pytest.mark.parametrize("path", ["/privacy", "/terms", "/robots.txt", "/sitemap.xml", "/resend-verification", "/static/favicon.svg"])
def test_new_pages_exist(client, path):
    assert client.get(path).status_code == 200


def test_styled_404(client):
    r = client.get("/definitely-missing")
    assert r.status_code == 404
    assert "Page not found" in r.get_data(as_text=True)


def test_security_headers(client):
    r = client.get("/")
    assert "frame-ancestors" in r.headers["Content-Security-Policy"]
    assert r.headers["X-Content-Type-Options"] == "nosniff"


def test_reset_password_requires_ten_characters(appmod, client):
    uid = add_user(appmod, "r@example.com")
    c = appmod.db()
    c.execute("INSERT INTO password_reset_tokens(user_id,token,expires_at) VALUES(?,?,?)", (uid, "tok", "2999-01-01T00:00:00"))
    c.commit(); c.close()
    token = csrf(client)
    client.post("/reset-password/tok", data={"csrf_token": token, "password": "short123", "confirm_password": "short123"})
    c = appmod.db()
    assert c.execute("SELECT COUNT(*) AS n FROM password_reset_tokens").fetchone()["n"] == 1  # not used
    c.close()


# --- Staff accounts are not listed to patients -----------------------------------

def test_owner_and_staff_hidden_from_patient_search(appmod, client):
    owner = add_user(appmod, "owner@example.com", name="Owner Admin")
    mod_id = add_user(appmod, "mod@example.com", name="Mod Person", role="moderator")
    physio = add_user(appmod, "p@example.com", name="Real Physio")
    html = client.get("/find-physio?state=Gujarat").get_data(as_text=True)
    assert "Real Physio" in html
    assert "Owner Admin" not in html and "Mod Person" not in html
    assert client.get(f"/public-physio/{owner}").status_code == 404
    assert client.get(f"/public-physio/{mod_id}").status_code == 404
    assert client.get(f"/patient-message/{owner}").status_code == 404
    assert client.get(f"/public-physio/{physio}").status_code == 200


def test_google_search_console_verification(client):
    r = client.get("/google1df5e6ed6658f443.html")
    assert r.status_code == 200
    assert r.get_data(as_text=True) == "google-site-verification: google1df5e6ed6658f443.html"
def test_header_flag_and_footer_founder_contact(client):
    html = client.get("/").get_data(as_text=True)
    assert "images/flag-india.svg" in html
    assert "Founder Name: Dr. Nij Patel (PT)" in html
    assert "mailto:patelnij24@gmail.com" in html
    assert "https://wa.me/916353157094" in html
    r = client.get("/static/images/flag-india.svg")
    assert r.status_code == 200
    r.close()


def test_homepage_idea_a_search_and_featured_physios(client, appmod):
    add_user(appmod, "physio1@example.com", name="Asha Physio", city="Surat", specialization="Sports",
             graduation_year=2015, feature_on_home=1)
    add_user(appmod, "owner@example.com", name="Owner Account", specialization="Sports",
             graduation_year=2015, feature_on_home=1)
    html = client.get("/").get_data(as_text=True)
    assert "Find a trusted physiotherapist near you" in html
    assert 'name="location"' in html
    assert "Asha Physio" in html
    assert "Owner Account" not in html
    assert "Join as a Physio" in html


def test_find_physio_location_box_accepts_city_or_pincode(client, appmod):
    add_user(appmod, "p1@example.com", name="Surat Physio", city="Surat")
    by_city = client.get("/find-physio?location=Surat").get_data(as_text=True)
    assert "Surat Physio" in by_city
    by_pin = client.get("/find-physio?location=388001").get_data(as_text=True)
    assert "Surat Physio" in by_pin
    none = client.get("/find-physio?location=Mumbai").get_data(as_text=True)
    assert "Surat Physio" not in none


def _register(client, token, **extra):
    data = {"csrf_token": token, "name": "New Physio", "email": "new@example.com", "password": "longenough1",
            "pincode": "388001", "city": "Surat", "graduation_year": "2019", "birth_year": "1996"}
    data.update(extra)
    return client.post("/register", data=data, content_type="multipart/form-data")


def _user_by_email(appmod, email):
    c = appmod.db()
    row = c.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    c.close()
    return row


def test_register_requires_photo(appmod, client):
    _register(client, csrf(client))
    assert _user_by_email(appmod, "new@example.com") is None


def test_register_saves_photo_year_and_consent(appmod, client):
    _register(client, csrf(client), feature_on_home="1", photo=(io.BytesIO(b"\x89PNG-data"), "me.png"))
    row = _user_by_email(appmod, "new@example.com")
    assert row["graduation_year"] == 2019 and row["feature_on_home"] == 1
    assert bytes(row["photo_data"]) == b"\x89PNG-data" and row["photo_mime"] == "image/png"


def test_register_consent_defaults_off(appmod, client):
    _register(client, csrf(client), photo=(io.BytesIO(b"\x89PNG-data"), "me.png"))
    assert _user_by_email(appmod, "new@example.com")["feature_on_home"] == 0


def test_top_physios_only_consenting_complete_profiles(client, appmod):
    full = dict(specialization="Ortho", graduation_year=2016, feature_on_home=1)
    add_user(appmod, "a@example.com", name="Complete Optin", **full)
    add_user(appmod, "b@example.com", name="No Consent", **{**full, "feature_on_home": 0})
    add_user(appmod, "c@example.com", name="No Photo", photo=False, **full)
    add_user(appmod, "d@example.com", name="No Specialty", **{**full, "specialization": ""})
    add_user(appmod, "e@example.com", name="No City", city="", **full)
    add_user(appmod, "f@example.com", name="No Experience", **{**full, "graduation_year": None})
    html = client.get("/").get_data(as_text=True)
    assert "Complete Optin" in html
    for name in ("No Consent", "No Photo", "No Specialty", "No City", "No Experience"):
        assert name not in html


def test_photo_cards_fallback_when_nobody_opted_in(client, appmod):
    add_user(appmod, "a@example.com", name="Quiet Physio", specialization="Ortho", graduation_year=2016)
    add_user(appmod, "b@example.com", name="No Photo Physio", photo=False)
    html = client.get("/").get_data(as_text=True)
    assert "Top Physios" not in html and "Physiotherapists on Indian Physios" in html
    assert "Quiet Physio" in html and "No Photo Physio" not in html


def test_fallback_replaced_once_someone_opts_in(client, appmod):
    add_user(appmod, "a@example.com", name="Quiet Physio", specialization="Ortho", graduation_year=2016)
    add_user(appmod, "b@example.com", name="Optin Physio", specialization="Ortho", graduation_year=2016, feature_on_home=1)
    html = client.get("/").get_data(as_text=True)
    assert "Top Physios" in html and "Optin Physio" in html and "Quiet Physio" not in html


def test_top_physios_rank_mpt_then_bpt_then_experience(client, appmod):
    add_user(appmod, "1@example.com", name="BPT Senior", qualification="BPT", specialization="Ortho", graduation_year=2005, feature_on_home=1)
    add_user(appmod, "2@example.com", name="MPT Junior", qualification="M.P.T", specialization="Neuro", graduation_year=2021, feature_on_home=1)
    add_user(appmod, "3@example.com", name="MPT Senior", qualification="MPT (Ortho)", specialization="Ortho", graduation_year=2010, feature_on_home=1)
    add_user(appmod, "4@example.com", name="BPT Junior", qualification="BPT", specialization="Sports", experience="3 years", feature_on_home=1)
    html = client.get("/").get_data(as_text=True)
    order = [html.index(n) for n in ("MPT Senior", "MPT Junior", "BPT Senior", "BPT Junior")]
    assert order == sorted(order)


def test_top_physios_rotate_when_more_than_limit(client, appmod, monkeypatch):
    monkeypatch.setattr(appmod, "TOP_PHYSIOS_LIMIT", 2)
    for i in range(6):
        add_user(appmod, f"p{i}@example.com", name=f"Rotating Physio {i}", specialization="Ortho", graduation_year=2015, feature_on_home=1)
    seen = set()
    for _ in range(15):
        html = client.get("/").get_data(as_text=True)
        shown = {i for i in range(6) if f"Rotating Physio {i}" in html}
        assert len(shown) == 2
        seen |= shown
    assert len(seen) > 2


def test_edit_profile_consent_and_graduation_year(client, appmod):
    uid = add_user(appmod, "me@example.com", name="Me")
    login_as(client, uid)
    page = client.get("/profile/edit").get_data(as_text=True)
    assert "Feature my profile on the homepage" in page and "your specialization" in page
    client.post("/profile/edit", data={"csrf_token": "t", "name": "Me", "pincode": "388001", "city": "Anand",
                                       "specialization": "Ortho", "graduation_year": "2017", "feature_on_home": "1"},
                content_type="multipart/form-data")
    row = _user_by_email(appmod, "me@example.com")
    assert row["feature_on_home"] == 1 and row["graduation_year"] == 2017
    client.post("/profile/edit", data={"csrf_token": "t", "name": "Me", "pincode": "388001", "city": "Anand",
                                       "specialization": "Ortho", "graduation_year": "2017"},
                content_type="multipart/form-data")
    assert _user_by_email(appmod, "me@example.com")["feature_on_home"] == 0


def test_legacy_profiles_featured_with_only_a_photo(client, appmod):
    old = "2026-09-11T05:00:00"
    add_user(appmod, "old@example.com", name="Old Photo Physio", qualification="BPT", feature_on_home=1, created_at=old)
    add_user(appmod, "oldoff@example.com", name="Old Optout Physio", feature_on_home=0, created_at=old)
    add_user(appmod, "new@example.com", name="New Incomplete Physio", feature_on_home=1)
    html = client.get("/").get_data(as_text=True)
    assert "Top Physios" in html and "Old Photo Physio" in html
    assert "Old Optout Physio" not in html and "New Incomplete Physio" not in html


def test_register_requires_birth_year(appmod, client):
    token = csrf(client)
    client.post("/register", data={"csrf_token": token, "name": "N", "email": "nb@example.com", "password": "longenough1",
                                   "pincode": "388001", "city": "Surat", "graduation_year": "2018",
                                   "photo": (io.BytesIO(b"\xff\xd8\xff-jpeg"), "me.jpg")},
                content_type="multipart/form-data")
    assert _user_by_email(appmod, "nb@example.com") is None


def test_register_saves_mpt_and_birth_year(appmod, client):
    _register(client, csrf(client), mpt_year="2022", photo=(io.BytesIO(b"\x89PNG-data"), "me.png"))
    row = _user_by_email(appmod, "new@example.com")
    assert row["mpt_year"] == 2022 and row["birth_year"] == 1996


def test_register_rejects_mpt_before_bpt(appmod, client):
    _register(client, csrf(client), mpt_year="2015", photo=(io.BytesIO(b"\x89PNG-data"), "me.png"))
    assert _user_by_email(appmod, "new@example.com") is None


def test_cards_show_years_since_passing_and_age(client, appmod):
    y = appmod.datetime.utcnow().year
    add_user(appmod, "m@example.com", name="Mpt Person", qualification="MPT", specialization="Ortho", graduation_year=y - 8,
             mpt_year=y - 5, birth_year=y - 31, feature_on_home=1)
    add_user(appmod, "b@example.com", name="Bpt Person", qualification="BPT", specialization="Ortho", graduation_year=y - 4,
             feature_on_home=1)
    html = client.get("/").get_data(as_text=True)
    assert "5 yrs since MPT" in html and "Age 31" in html and "4 yrs since BPT" in html
    assert "experience</span>" not in html and "ranked by years" not in html


def test_find_physio_has_photo_hero_and_indian_examples(client):
    html = client.get("/find-physio").get_data(as_text=True)
    assert "images/find-hero.jpg" in html
    assert "e.g. Gujarat" in html and "e.g. Ahmedabad" in html and "e.g. 380001" in html
    assert "Iowa" not in html and "Cedar Rapids" not in html and "52402" not in html
# --- UI refresh: shared header, filters and pages -------------------------

def test_display_filters(appmod):
    assert appmod.initials("Dr. Nij Patel") == "NP"
    assert appmod.initials("riya") == "R"
    assert appmod.initials("") == "?"
    assert appmod.nice_date("2026-12-05T09:07:00") == "5 Dec 2026"
    assert appmod.nice_date("2026-12-05T09:07:00", True) == "5 Dec 2026, 09:07"
    assert appmod.nice_date("2027-01-18") == "18 Jan 2027"
    assert appmod.nice_date("not a date") == "not a date"
    assert appmod.time_ago(appmod.now()) == "just now"
    assert appmod.time_ago("2020-01-02T00:00:00") == "2 Jan 2020"


def _seed_content(mod, a, b):
    c = mod.db()
    c.execute("INSERT INTO connections(requester_id,receiver_id,status,created_at) VALUES(?,?,'accepted',?)", (a, b, NEW))
    c.execute("INSERT INTO messages(sender_id,receiver_id,body,created_at) VALUES(?,?,?,?)", (b, a, "Hello from B", NEW))
    c.execute("INSERT INTO posts(user_id,title,body,created_at) VALUES(?,?,?,?)", (b, "Post title", "Post body", NEW))
    c.execute("INSERT INTO jobs(user_id,title,organization,city,description,created_at) VALUES(?,?,?,?,?,?)", (b, "Senior Physio", "Move Well", "Surat", "Details", NEW))
    c.execute("INSERT INTO home_visits(user_id,location,diagnosis,physio_need,details,pincode,created_at) VALUES(?,?,?,?,?,?,?)", (b, "Adajan", "Stroke", "Neuro rehab", "Evenings", "395009", NEW))
    c.execute("INSERT INTO events(user_id,title,location,event_date,description,created_at) VALUES(?,?,?,?,?,?)", (b, "Future Workshop", "Pune", "2999-01-18", "x", NEW))
    c.execute("INSERT INTO events(user_id,title,location,event_date,description,created_at) VALUES(?,?,?,?,?,?)", (b, "Old Meetup", "Pune", "2001-01-18", "x", NEW))
    c.commit(); c.close()


def test_signed_in_pages_render_with_new_header(appmod, client):
    a = add_user(appmod, "a@example.com", name="Dr. Asha Rao")
    b = add_user(appmod, "b@example.com", name="Dr. Bina Shah", photo=False)
    _seed_content(appmod, a, b)
    login_as(client, a)
    for path in ["/dashboard", "/directory", "/community", "/jobs", "/home-visits", "/events", "/connections",
                 "/messages", f"/messages/{b}", "/notifications", f"/profile/{b}", "/about"]:
        r = client.get(path)
        assert r.status_code == 200, path
        html = r.get_data(as_text=True)
        assert 'class="ux-nav"' in html and 'class="ux-tabbar"' in html, path
    html = client.get("/community").get_data(as_text=True)
    assert "Post title" in html and 'class="ux-report"' in html  # report form is tucked into a menu
    assert ">BS<" in html  # initials avatar for a member without a photo
    thread = client.get(f"/messages/{b}").get_data(as_text=True)
    assert "Hello from B" in thread and "ux-bubble" in thread


def test_events_split_upcoming_and_past(appmod, client):
    a = add_user(appmod, "a@example.com")
    b = add_user(appmod, "b@example.com")
    _seed_content(appmod, a, b)
    login_as(client, a)
    html = client.get("/events").get_data(as_text=True)
    assert html.index("Upcoming") < html.index("Future Workshop") < html.index("Past events") < html.index("Old Meetup")


def test_directory_city_and_state_filters(appmod, client):
    add_user(appmod, "a@example.com", name="Anand Physio", city="Anand", state="Gujarat")
    add_user(appmod, "p@example.com", name="Pune Physio", city="Pune", state="Maharashtra")
    viewer = add_user(appmod, "v@example.com", name="Viewer", city="Delhi", state="Delhi")
    login_as(client, viewer)
    html = client.get("/directory?city=pune").get_data(as_text=True)
    assert "Pune Physio" in html and "Anand Physio" not in html
    html = client.get("/directory?state=Gujarat").get_data(as_text=True)
    assert "Anand Physio" in html and "Pune Physio" not in html


def test_logged_out_header_unchanged(client):
    html = client.get("/").get_data(as_text=True)
    assert "Join as a Physio" in html and 'class="ux-nav"' not in html and "ux-tabbar" not in html

# --- Speed ----------------------------------------------------------------

def test_static_urls_are_versioned_and_cached_long(appmod, client):
    html = client.get("/about").get_data(as_text=True)
    assert "/static/style.css?v=" in html
    href = html.split('href="/static/style.css?v=')[1].split('"')[0]
    r = client.get(f"/static/style.css?v={href}")
    assert r.status_code == 200
    assert "max-age=31536000" in r.headers["Cache-Control"]
    # Images named inside style.css have no version and are cached for a day.
    r = client.get("/static/images/physio-bg.webp")
    assert r.status_code == 200 and "max-age=86400" in r.headers["Cache-Control"]


def test_signed_in_pages_do_not_load_photo_bytes(appmod, client):
    uid = add_user(appmod, "a@example.com")
    login_as(client, uid)
    with appmod.app.test_request_context():
        from flask import session
        session["user_id"] = uid
        u = appmod.current_user()
        assert "photo_data" not in u and u["photo"]


def test_edit_profile_without_new_photo_keeps_photo(appmod, client):
    uid = add_user(appmod, "a@example.com")
    tok = login_as(client, uid)
    r = client.post("/profile/edit", data={"csrf_token": tok, "name": "Renamed", "pincode": "380001"})
    assert r.status_code == 302
    c = appmod.db(); row = c.execute("SELECT name,photo_data FROM users WHERE id=?", (uid,)).fetchone(); c.close()
    assert row["name"] == "Renamed" and bytes(row["photo_data"]) == b"\xff\xd8\xff-jpeg"
    assert client.get(f"/media/profile/{uid}").status_code == 200


# --- Phone notifications (web push) -------------------------------------------

SUB = {"endpoint": "https://fcm.googleapis.com/fcm/send/abc123", "keys": {"p256dh": "BPkey", "auth": "authkey"}}


@pytest.fixture()
def push(appmod, monkeypatch):
    monkeypatch.setenv("VAPID_PUBLIC_KEY", "BPublicKeyForTests")
    monkeypatch.setenv("VAPID_PRIVATE_KEY", "private-key-for-tests")
    calls = []

    def fake_webpush(subscription_info, data, **kwargs):
        calls.append({"endpoint": subscription_info["endpoint"], "payload": __import__("json").loads(data), **kwargs})

    monkeypatch.setattr(appmod, "webpush", fake_webpush)
    monkeypatch.setattr(appmod, "run_in_background", lambda fn, *args: fn(*args))
    return calls


def _subscribe(client, uid, sub=SUB):
    token = login_as(client, uid)
    return client.post("/push/subscribe", json=sub, headers={"X-CSRF-Token": token})


def _subs(mod):
    c = mod.db()
    rows = [dict(r) for r in c.execute("SELECT user_id, endpoint FROM push_subscriptions").fetchall()]
    c.close()
    return rows


def test_push_card_hidden_without_keys(appmod, client, monkeypatch):
    monkeypatch.delenv("VAPID_PUBLIC_KEY", raising=False)
    uid = add_user(appmod, "a@example.com")
    login_as(client, uid)
    assert "data-push-card" not in client.get("/messages").get_data(as_text=True)
    assert client.post("/push/subscribe", json=SUB, headers={"X-CSRF-Token": "t"}).status_code == 503


def test_push_card_shown_with_keys(appmod, client, push):
    uid = add_user(appmod, "a@example.com")
    login_as(client, uid)
    for path in ("/messages", "/dashboard"):
        html = client.get(path).get_data(as_text=True)
        assert "data-push-card" in html and 'data-key="BPublicKeyForTests"' in html and 'data-csrf="t"' in html
        assert "Add to Home Screen" in html


def test_service_worker_and_manifest(appmod, client):
    r = client.get("/sw.js")
    assert r.status_code == 200 and r.mimetype == "application/javascript"
    assert "showNotification" in r.get_data(as_text=True)
    m = client.get("/manifest.webmanifest")
    assert m.status_code == 200 and m.get_json()["display"] == "standalone"


def test_subscribe_needs_login_and_csrf(appmod, client, push):
    assert client.post("/push/subscribe", json=SUB).status_code == 400  # no CSRF token
    client.get("/login")
    with client.session_transaction() as s:
        s["csrf"] = "t"
    assert client.post("/push/subscribe", json=SUB, headers={"X-CSRF-Token": "t"}).status_code == 401


def test_subscribe_validates_and_moves_device_between_accounts(appmod, client, push):
    a = add_user(appmod, "a@example.com")
    b = add_user(appmod, "b@example.com")
    assert _subscribe(client, a, {"endpoint": "http://evil.example/x", "keys": {"p256dh": "x", "auth": "y"}}).status_code == 400
    assert _subscribe(client, a).status_code == 200
    assert _subscribe(client, a).status_code == 200  # same device twice: one row
    assert _subs(appmod) == [{"user_id": a, "endpoint": SUB["endpoint"]}]
    assert _subscribe(client, b).status_code == 200  # someone else signs in on that phone
    assert _subs(appmod) == [{"user_id": b, "endpoint": SUB["endpoint"]}]
    token = login_as(client, b)
    assert client.post("/push/unsubscribe", json={"endpoint": SUB["endpoint"]}, headers={"X-CSRF-Token": token}).status_code == 200
    assert _subs(appmod) == []


def test_physio_message_sends_push_without_message_text(appmod, client, push):
    a = add_user(appmod, "a@example.com", name="Dr. Asha Rao")
    b = add_user(appmod, "b@example.com", name="Dr. Bina Shah")
    c = appmod.db()
    c.execute("INSERT INTO connections(requester_id,receiver_id,status,created_at) VALUES(?,?,'accepted',?)", (a, b, NEW))
    c.commit(); c.close()
    _subscribe(client, b)
    token = login_as(client, a)
    client.post(f"/messages/{b}", data={"csrf_token": token, "body": "Private case details"})
    assert len(push) == 1
    payload = push[0]["payload"]
    assert payload["title"] == "New message from Dr. Asha Rao"
    assert payload["url"] == f"/messages/{a}"
    assert "Private case details" not in str(payload)
    assert push[0]["vapid_claims"]["sub"].startswith("https://")


def test_patient_message_sends_push_without_patient_details(appmod, client, push):
    physio = add_user(appmod, "p@example.com")
    _subscribe(client, physio)
    with client.session_transaction() as s:
        s.clear(); s["csrf"] = "t"
    _send(client, physio, "t")
    assert len(push) == 1
    payload = push[0]["payload"]
    assert payload["title"] == "New patient message"
    assert payload["url"].startswith("/patient-inquiry/")
    assert "Pat" not in payload["body"] and "knee" not in str(payload)


def test_no_push_for_users_without_devices(appmod, client, push):
    physio = add_user(appmod, "p@example.com")
    with client.session_transaction() as s:
        s["csrf"] = "t"
    _send(client, physio, "t")
    assert push == []


def test_expired_device_is_forgotten(appmod, client, push, monkeypatch):
    uid = add_user(appmod, "a@example.com")
    _subscribe(client, uid)

    class Gone(appmod.WebPushException):
        def __init__(self):
            Exception.__init__(self, "gone")
            self.response = type("R", (), {"status_code": 410})()

    def gone(**kwargs):
        raise Gone()

    monkeypatch.setattr(appmod, "webpush", gone)
    appmod.send_push(uid, "t", "b", "/messages", "x")
    assert _subs(appmod) == []


def test_find_physio_results_come_before_search_form(client, appmod):
    add_user(appmod, "anand@example.com", name="Anand Physio", city="Anand", state="Gujarat")
    html = client.get("/find-physio?location=anand").get_data(as_text=True)
    assert "Anand Physio" in html
    assert html.index("<h2>Physiotherapists</h2>") < html.index('class="card search-box"')
    assert "find-hero.jpg" not in html
    plain = client.get("/find-physio").get_data(as_text=True)
    assert "find-hero.jpg" in plain and "<h2>Physiotherapists</h2>" not in plain


# --- Verified badge (email verified + complete profile) --------------------

FULL_PROFILE = {"name": "Riya Shah", "pincode": "380001", "phone": "9876543210", "qualification": "BPT",
                "specialization": "Orthopedic", "experience": "6 years", "clinic": "Shah Physio Clinic", "graduation_year": "2018",
                "birth_year": "1995", "state": "Gujarat", "city": "Ahmedabad", "bio": "Sports and knee rehab."}


def badge_value(mod, uid):
    c = mod.db()
    v = c.execute("SELECT verified_physio FROM users WHERE id=?", (uid,)).fetchone()["verified_physio"]
    c.close()
    return v


def test_complete_profile_earns_verified_badge(appmod, client):
    uid = add_user(appmod, "riya@example.com", name="Riya Shah")
    token = login_as(client, uid)
    html = client.get("/dashboard").get_data(as_text=True)
    assert "Reach 100% to get the" in html
    assert "/profile/edit#field-phone" in html
    resp = client.post("/profile/edit", data={"csrf_token": token, **FULL_PROFILE}, follow_redirects=True)
    assert "you now have the Verified badge" in resp.get_data(as_text=True)
    assert badge_value(appmod, uid) == appmod.VERIFIED_AUTO
    dash = client.get("/dashboard").get_data(as_text=True)
    assert "100% complete" in dash and 'class="ux-verified ' in dash
    found = client.get("/find-physio?city=Ahmedabad").get_data(as_text=True)
    assert 'class="ux-verified ' in found and "Riya Shah" in found
    assert 'class="ux-verified ' in client.get(f"/public-physio/{uid}").get_data(as_text=True)


def test_missing_detail_or_cleared_detail_means_no_badge(appmod, client):
    uid = add_user(appmod, "riya@example.com")
    token = login_as(client, uid)
    client.post("/profile/edit", data={"csrf_token": token, **dict(FULL_PROFILE, bio="")})
    assert badge_value(appmod, uid) == 0
    client.post("/profile/edit", data={"csrf_token": token, **FULL_PROFILE})
    assert badge_value(appmod, uid) == appmod.VERIFIED_AUTO
    client.post("/profile/edit", data={"csrf_token": token, **dict(FULL_PROFILE, clinic="")})
    assert badge_value(appmod, uid) == 0


def test_no_photo_means_no_badge(appmod, client):
    uid = add_user(appmod, "riya@example.com", photo=False)
    token = login_as(client, uid)
    client.post("/profile/edit", data={"csrf_token": token, **FULL_PROFILE})
    assert badge_value(appmod, uid) == 0
    assert "/profile/edit#field-photo" in client.get("/dashboard").get_data(as_text=True)


def test_email_verification_grants_badge_for_complete_profile(appmod, client):
    uid = add_user(appmod, "riya@example.com", verified_email=0)
    c = appmod.db()
    c.execute("UPDATE users SET phone=?,qualification=?,specialization=?,experience=?,clinic=?,graduation_year=?,birth_year=?,bio=? WHERE id=?",
              ("9876543210", "BPT", "Neuro", "3 years", "Clinic", 2018, 1995, "Bio", uid))
    c.execute("INSERT INTO verification_tokens(user_id,token,expires_at) VALUES(?,?,?)", (uid, "tok123", "2999-01-01T00:00:00"))
    c.commit(); c.close()
    assert appmod.sync_verified_badge(uid) == 0  # email not verified yet
    client.get("/verify/tok123")
    assert badge_value(appmod, uid) == appmod.VERIFIED_AUTO


def test_admin_verified_badge_is_never_removed_automatically(appmod, client):
    uid = add_user(appmod, "riya@example.com", verified_physio=1)
    token = login_as(client, uid)
    client.post("/profile/edit", data={"csrf_token": token, "name": "Riya", "pincode": "380001"})
    assert badge_value(appmod, uid) == appmod.VERIFIED_BY_ADMIN
    appmod.sync_all_verified_badges()
    assert badge_value(appmod, uid) == appmod.VERIFIED_BY_ADMIN


def test_startup_sync_backfills_existing_accounts(appmod):
    complete = add_user(appmod, "full@example.com", qualification="BPT", specialization="Ortho", experience="4 years", graduation_year=2018, birth_year=1995)
    partial = add_user(appmod, "part@example.com", verified_physio=2)  # stale auto badge, details missing
    c = appmod.db()
    c.execute("UPDATE users SET phone='9876543210',clinic='Clinic',bio='Bio' WHERE id=?", (complete,))
    c.commit(); c.close()
    appmod.sync_all_verified_badges()
    assert badge_value(appmod, complete) == appmod.VERIFIED_AUTO
    assert badge_value(appmod, partial) == 0



# --- WhatsApp share and invite --------------------------------------------

from urllib.parse import unquote


def test_public_profile_has_whatsapp_share_and_link_preview(appmod, client):
    uid = add_user(appmod, "wa@example.com", name="Asha Shah", city="Ahmedabad")
    html = client.get(f"/public-physio/{uid}").get_data(as_text=True)
    assert "https://wa.me/?text=" in html
    text = unquote(html.split("https://wa.me/?text=")[1].split('"')[0])
    assert "Asha Shah" in text and "Ahmedabad" in text and f"/public-physio/{uid}" in text
    assert 'property="og:title" content="Asha Shah, physiotherapist in Ahmedabad"' in html
    assert f"/media/profile/{uid}" in html.split('property="og:image"')[1].split(">")[0]


def test_own_public_profile_share_uses_first_person(appmod, client):
    uid = add_user(appmod, "me@example.com")
    login_as(client, uid)
    html = client.get(f"/public-physio/{uid}").get_data(as_text=True)
    assert "Share my profile on WhatsApp" in html
    assert "Check out my physiotherapy profile" in unquote(html)


def test_dashboard_shows_share_and_invite(appmod, client):
    uid = add_user(appmod, "dash@example.com")
    login_as(client, uid)
    html = unquote(client.get("/dashboard").get_data(as_text=True))
    assert "Share my profile on WhatsApp" in html
    assert "Invite on WhatsApp" in html
    assert f"/register?ref={uid}" in html
    assert f"/public-physio/{uid}" in html
    assert 'data-copy="http' in html


def test_dashboard_hides_profile_share_when_profile_not_public(appmod, client):
    uid = add_user(appmod, "staff@example.com", role="moderator")
    login_as(client, uid)
    html = client.get("/dashboard").get_data(as_text=True)
    assert "Share my profile on WhatsApp" not in html
    assert "Invite on WhatsApp" in html


def test_share_links_use_app_base_url(appmod, client, monkeypatch):
    monkeypatch.setattr(appmod, "APP_BASE_URL", "https://indianphysios.example")
    uid = add_user(appmod, "base@example.com")
    login_as(client, uid)
    html = unquote(client.get("/dashboard").get_data(as_text=True))
    assert f"https://indianphysios.example/register?ref={uid}" in html


def test_register_shows_inviter_only_for_public_profiles(appmod, client):
    uid = add_user(appmod, "inv@example.com", name="Ravi Patel")
    hidden = add_user(appmod, "gone@example.com", name="Hidden Person", disabled=1)
    assert "Ravi Patel</strong> invited you" in client.get(f"/register?ref={uid}").get_data(as_text=True)
    assert "invited you" not in client.get(f"/register?ref={hidden}").get_data(as_text=True)
    assert "invited you" not in client.get("/register?ref=abc").get_data(as_text=True)


def test_account_menu_has_invite(appmod, client):
    uid = add_user(appmod, "menu@example.com")
    login_as(client, uid)
    html = client.get("/connections").get_data(as_text=True)
    assert "Invite a colleague" in html



# --- Dashboard profile completion -----------------------------------------

def test_profile_completion_counts_missing_items(appmod):
    uid = add_user(appmod, "half@example.com", photo=True, specialization="Sports", qualification="BPT", city="Ahmedabad")
    c = appmod.db(); u = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone(); c.close()
    result = appmod.profile_completion(u)
    missing = [m["field"] for m in result["missing"]]
    assert missing == ["experience", "graduation_year", "birth_year", "clinic", "bio", "phone"]
    assert result["done"] == 5 and result["total"] == 11 and result["percent"] == 45


def test_dashboard_shows_progress_bar_and_links_missing_fields(appmod, client):
    uid = add_user(appmod, "new@example.com", photo=False, city="", state="")
    login_as(client, uid)
    html = client.get("/dashboard").get_data(as_text=True)
    assert "Profile 0% complete" in html
    assert 'aria-valuenow="0"' in html
    assert "/profile/edit#field-photo" in html and "/profile/edit#field-birth_year" in html
    edit = client.get("/profile/edit").get_data(as_text=True)
    for field in ("photo", "birth_year", "bio", "graduation_year"):
        assert f'id="field-{field}"' in edit


def test_dashboard_complete_profile(appmod, client):
    uid = add_user(appmod, "full@example.com", photo=True, qualification="MPT", specialization="Neuro",
                   experience="6 years", graduation_year=2016, birth_year=1994, city="Ahmedabad")
    c = appmod.db(); c.execute("UPDATE users SET clinic=?, bio=?, phone=? WHERE id=?", ("Sanjivani Physio", "Neuro rehab.", "9876543210", uid)); c.commit(); c.close()
    login_as(client, uid)
    html = client.get("/dashboard").get_data(as_text=True)
    assert "100% complete" in html
    assert "#field-" not in html


def test_stylesheet_braces_balanced():
    """An unclosed @media block once hid every later rule on desktop."""
    import re
    css = open(os.path.join(ROOT, "static", "style.css")).read()
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    depth = 0
    for ch in css:
        depth += (ch == "{") - (ch == "}")
        assert depth >= 0
    assert depth == 0


# --- Instagram share ------------------------------------------------------

def test_instagram_share_next_to_whatsapp(appmod, client):
    uid = add_user(appmod, "ig@example.com", name="Asha Shah", city="Ahmedabad")
    public = client.get(f"/public-physio/{uid}").get_data(as_text=True)
    assert "Share on Instagram" in public
    caption = public.split('data-ig-share="')[1].split('"')[0]
    assert "Asha Shah" in caption and f"/public-physio/{uid}" in caption
    login_as(client, uid)
    dash = client.get("/dashboard").get_data(as_text=True)
    assert dash.count("data-ig-share=") == 2
    assert "Invite on Instagram" in dash and f"/register?ref={uid}" in dash.split("Invite on Instagram")[0].rsplit("data-ig-share=", 1)[1]
    own = client.get(f"/profile/{uid}").get_data(as_text=True)
    assert "data-ig-share=" in own


def test_db_falls_back_to_direct_connection_when_pool_is_exhausted(appmod, monkeypatch):
    # A drained pool must not take the whole site down (Dec 16 outage).
    if appmod.ConnectionPool is None or appmod.psycopg is None:
        pytest.skip("psycopg_pool not installed")

    class DrainedPool:
        def getconn(self):
            raise appmod.PoolTimeout("couldn't get a connection after 10.00 sec")
        def get_stats(self):
            return {"pool_size": 10, "pool_available": 0}

    class FakeConn:
        closed = False
        def close(self):
            self.closed = True

    conn = FakeConn()
    monkeypatch.setattr(appmod, "DATABASE_URL", "postgresql://example/db")
    monkeypatch.setattr(appmod, "_postgres_pool", lambda: DrainedPool())
    monkeypatch.setattr(appmod, "_direct_connection", lambda: conn)
    with appmod.app.test_request_context("/"):
        c = appmod.db()
        assert c.conn is conn and c.pool is None
    assert conn.closed  # returned (closed) when the request ends


def test_postgres_connections_have_network_timeouts(appmod):
    kw = appmod._PG_CONNECT_KWARGS
    assert kw["connect_timeout"] > 0 and kw["keepalives"] == 1 and kw["tcp_user_timeout"] > 0


# ---------- SEO city landing pages ----------

def test_city_page_lists_only_public_physios_in_that_city(client, appmod):
    add_user(appmod, "a@example.com", name="Asha Shah", city=" ahmedabad ", specialization="Orthopaedic")
    add_user(appmod, "b@example.com", name="Bhavin Amdavad", city="Amdavad")
    add_user(appmod, "c@example.com", name="Chirag Surat", city="Surat")
    add_user(appmod, "d@example.com", name="Dev Unverified", city="Ahmedabad", verified_email=0)
    add_user(appmod, "e@example.com", name="Esha Disabled", city="Ahmedabad", disabled=1)
    add_user(appmod, "f@example.com", name="Farah Moderator", city="Ahmedabad", role="moderator")
    add_user(appmod, "owner@example.com", name="Owner Account", city="Ahmedabad")
    r = client.get("/physiotherapist-in-ahmedabad")
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    assert "<h1>Find a Physiotherapist in Ahmedabad</h1>" in html
    assert "Asha Shah" in html and "Bhavin Amdavad" in html
    for hidden in ("Chirag Surat", "Dev Unverified", "Esha Disabled", "Farah Moderator", "Owner Account"):
        assert hidden not in html
    assert '<link rel="canonical" href="http://localhost/physiotherapist-in-ahmedabad">' in html
    assert "<title>Physiotherapists in Ahmedabad, Gujarat | Indian Physios</title>" in html
    assert 'name="robots"' not in html
    assert "Join as a Physio" in html


def test_city_page_structured_data_is_valid_json(client, appmod):
    import json, re
    add_user(appmod, "a@example.com", name="Asha </script> Shah", city="Ahmedabad", specialization="Neuro")
    html = client.get("/physiotherapist-in-ahmedabad").get_data(as_text=True)
    block = re.search(r'<script type="application/ld\+json">(.*?)</script>', html, re.S).group(1)
    data = json.loads(block)
    page, crumbs = data
    assert page["@type"] == "CollectionPage"
    item = page["mainEntity"]["itemListElement"][0]["item"]
    assert item["@type"] == "Physiotherapy" and item["name"] == "Asha </script> Shah"
    assert item["address"]["addressLocality"] == "Ahmedabad" and item["address"]["addressCountry"] == "IN"
    assert crumbs["@type"] == "BreadcrumbList"


def test_city_page_filters_and_noindex(client, appmod):
    add_user(appmod, "a@example.com", name="Asha Shah", city="Ahmedabad", specialization="Orthopaedic")
    add_user(appmod, "b@example.com", name="Bina Joshi", city="Ahmedabad", specialization="Neuro")
    html = client.get("/physiotherapist-in-ahmedabad?specialization=neuro").get_data(as_text=True)
    assert "Bina Joshi" in html and "Asha Shah" not in html
    assert '<meta name="robots" content="noindex,follow">' in html
    assert '<link rel="canonical" href="http://localhost/physiotherapist-in-ahmedabad">' in html


def test_city_page_empty_unknown_and_uppercase(client, appmod):
    r = client.get("/physiotherapist-in-lucknow")
    assert r.status_code == 200 and "are joining now" in r.get_data(as_text=True)
    assert client.get("/physiotherapist-in-atlantis").status_code == 404
    r = client.get("/physiotherapist-in-Ahmedabad")
    assert r.status_code == 301 and r.headers["Location"].endswith("/physiotherapist-in-ahmedabad")


def test_browse_cities_sitemap_and_footer_links(client, appmod):
    from seo_cities import CITIES
    add_user(appmod, "a@example.com", name="Asha Shah", city="Baroda")
    html = client.get("/physiotherapists").get_data(as_text=True)
    assert "1 physio listed" in html
    sitemap = client.get("/sitemap.xml").get_data(as_text=True)
    for c in CITIES:
        assert f"/physiotherapist-in-{c['slug']}</loc>" in sitemap
        assert f'href="/physiotherapist-in-{c["slug"]}"' in html  # footer
    assert "/physiotherapists</loc>" in sitemap
    assert "/find-physio</loc>" in sitemap


def test_public_urls_use_https_in_production(client, appmod, monkeypatch):
    monkeypatch.setattr(appmod, "IS_PRODUCTION", True)
    html = client.get("/physiotherapist-in-surat").get_data(as_text=True)
    assert '<link rel="canonical" href="https://localhost/physiotherapist-in-surat">' in html
    assert "<loc>https://localhost/physiotherapist-in-surat</loc>" in client.get("/sitemap.xml").get_data(as_text=True)
# --- Weekly email digest ---------------------------------------------------

def capture_html_emails(appmod, monkeypatch):
    sent = []
    monkeypatch.setattr(appmod, "send_email", lambda to, subject, body, html=None, headers=None: sent.append(
        {"to": to, "subject": subject, "body": body, "html": html, "headers": headers}) or True)
    monkeypatch.setattr(appmod.time, "sleep", lambda s: None)
    return sent


def add_job(mod, uid, title="Sports Physio", created_at=NEW):
    c = mod.db()
    c.execute("INSERT INTO jobs(user_id,title,organization,city,description,created_at) VALUES(?,?,?,?,?,?)",
              (uid, title, "Demo Rehab Clinic", "Ahmedabad", "Full time", created_at))
    c.commit(); c.close()


def test_digest_goes_to_verified_subscribed_members_once_a_week(appmod, monkeypatch):
    sent = capture_html_emails(appmod, monkeypatch)
    a = add_user(appmod, "a@example.com", name="Asha Shah", city="Ahmedabad")
    add_user(appmod, "unverified@example.com", verified_email=0)
    add_user(appmod, "disabled@example.com", disabled=1)
    off = add_user(appmod, "off@example.com")
    c = appmod.db(); c.execute("UPDATE users SET email_digest=0 WHERE id=?", (off,)); c.commit(); c.close()
    add_job(appmod, a)
    add_job(appmod, a, title="Old job", created_at="2026-01-01T00:00:00")

    result = appmod.send_weekly_digest()
    assert result["sent"] == 1 and [m["to"] for m in sent] == ["a@example.com"]
    mail = sent[0]
    assert "1 new job" in mail["subject"]
    assert "Sports Physio" in mail["html"] and "Old job" not in mail["html"]
    assert "Hi Asha" in mail["html"] and "/email/unsubscribe/" in mail["html"]
    assert "List-Unsubscribe" in mail["headers"]
    # New members are counted and grouped by city, never named.
    assert "Ahmedabad" in mail["html"] and "Asha Shah" not in mail["html"]

    # A second run in the same week sends nothing.
    assert appmod.send_weekly_digest()["sent"] == 0
    assert len(sent) == 1


def test_digest_dry_run_and_test_send_do_not_mark_members(appmod, monkeypatch):
    sent = capture_html_emails(appmod, monkeypatch)
    add_user(appmod, "a@example.com")
    assert appmod.send_weekly_digest(dry_run=True)["recipients"] == 1 and sent == []
    appmod.send_weekly_digest(only_email="A@example.com")
    assert len(sent) == 1
    appmod.send_weekly_digest()
    assert len(sent) == 2


def test_unsubscribe_link_turns_digest_off_and_back_on(appmod, client, monkeypatch):
    uid = add_user(appmod, "a@example.com")
    token = appmod.digest_unsubscribe_token(uid)
    page = client.get(f"/email/unsubscribe/{token}")
    assert page.status_code == 200 and "Unsubscribe from the weekly digest" in page.get_data(as_text=True)
    assert "a@example.com" not in page.get_data(as_text=True)
    t = csrf(client)
    client.post(f"/email/unsubscribe/{token}", data={"csrf_token": t, "action": "off"})
    c = appmod.db(); assert c.execute("SELECT email_digest FROM users WHERE id=?", (uid,)).fetchone()[0] == 0; c.close()
    client.post(f"/email/unsubscribe/{token}", data={"csrf_token": t, "action": "on"})
    c = appmod.db(); assert c.execute("SELECT email_digest FROM users WHERE id=?", (uid,)).fetchone()[0] == 1; c.close()
    # Mail apps' one-click unsubscribe has no browser session.
    fresh = appmod.app.test_client()
    assert fresh.post(f"/email/unsubscribe/{token}", data={"List-Unsubscribe": "One-Click"}).status_code == 200
    c = appmod.db(); assert c.execute("SELECT email_digest FROM users WHERE id=?", (uid,)).fetchone()[0] == 0; c.close()
    assert client.get("/email/unsubscribe/not-a-real-token").status_code == 404


def test_edit_profile_can_turn_digest_off(appmod, client):
    uid = add_user(appmod, "a@example.com")
    t = login_as(client, uid)
    client.post("/profile/edit", data={"csrf_token": t, "name": "A", "pincode": "380001"})
    c = appmod.db(); assert c.execute("SELECT email_digest FROM users WHERE id=?", (uid,)).fetchone()[0] == 0; c.close()
    client.post("/profile/edit", data={"csrf_token": t, "name": "A", "pincode": "380001", "email_digest": "1"})
    c = appmod.db(); assert c.execute("SELECT email_digest FROM users WHERE id=?", (uid,)).fetchone()[0] == 1; c.close()


def test_cron_endpoint_needs_the_secret(appmod, client, monkeypatch):
    sent = capture_html_emails(appmod, monkeypatch)
    add_user(appmod, "a@example.com")
    assert client.post("/cron/weekly-digest").status_code == 404  # off until CRON_SECRET is set
    monkeypatch.setenv("CRON_SECRET", "s3cret-value")
    assert client.post("/cron/weekly-digest").status_code == 403
    assert client.post("/cron/weekly-digest", headers={"Authorization": "Bearer wrong"}).status_code == 403
    r = client.post("/cron/weekly-digest?dry_run=1", headers={"Authorization": "Bearer s3cret-value"})
    assert r.status_code == 200 and r.get_json()["recipients"] == 1 and sent == []
    r = client.post("/cron/weekly-digest?wait=1", headers={"Authorization": "Bearer s3cret-value"})
    assert r.get_json()["sent"] == 1 and len(sent) == 1


def test_cli_command_dry_run(appmod):
    add_user(appmod, "a@example.com")
    out = appmod.app.test_cli_runner().invoke(args=["send-weekly-digest", "--dry-run"])
    assert out.exit_code == 0 and '"recipients": 1' in out.output


def test_admin_digest_preview_is_staff_only(appmod, client):
    uid = add_user(appmod, "a@example.com")
    login_as(client, uid)
    assert client.get("/admin/digest-preview").status_code == 403
    owner = add_user(appmod, "owner@example.com", name="Nij Patel")
    login_as(client, owner)
    r = client.get("/admin/digest-preview")
    assert r.status_code == 200 and "Hi Nij" in r.get_data(as_text=True)
# --- Job board --------------------------------------------------------------

def _post_job(client, **overrides):
    data = {"csrf_token": csrf(client), "title": "Sports Physiotherapist", "organization": "Move Well Clinic",
            "city": "Ahmedabad", "state": "Gujarat", "description": "Full time, 2 years experience.",
            "salary": "₹25,000 – ₹35,000 per month", "contact_phone": "98765 43210", "contact_email": "hr@movewell.in"}
    data.update(overrides)
    return client.post("/jobs", data=data, follow_redirects=True)


def test_post_job_with_salary_and_contact(appmod, client):
    a = add_user(appmod, "a@example.com", name="Dr. Asha Rao")
    b = add_user(appmod, "b@example.com", name="Dr. Bina Shah")
    login_as(client, a)
    html = _post_job(client).get_data(as_text=True)
    assert "Job posted" in html
    row = appmod.db().execute("SELECT * FROM jobs").fetchone()
    assert (row["state"], row["salary"], row["contact_phone"], row["contact_email"]) == \
        ("Gujarat", "₹25,000 – ₹35,000 per month", "98765 43210", "hr@movewell.in")
    assert "Remove job" in html and "Apply / Contact" not in html  # the poster sees their own controls
    client.get("/logout")
    login_as(client, b)
    html = client.get("/jobs").get_data(as_text=True)
    assert "Sports Physiotherapist" in html and "Ahmedabad, Gujarat" in html and "₹25,000 – ₹35,000 per month" in html
    assert "Posted 16 Dec 2026" in html or "Posted " in html
    assert "Apply / Contact" in html and "https://wa.me/919876543210?text=" in html
    assert "mailto:hr@movewell.in" in html and "tel:9876543210" in html
    assert "Remove job" not in html
    assert "Sports Physiotherapist" in client.get("/jobs?q=Gujarat").get_data(as_text=True)


def test_post_job_needs_contact_and_state(appmod, client):
    a = add_user(appmod, "a@example.com")
    login_as(client, a)
    assert "phone number or email" in _post_job(client, contact_phone="", contact_email="").get_data(as_text=True)
    assert "choose the state" in _post_job(client, state="Nowhere").get_data(as_text=True)
    assert "valid phone number" in _post_job(client, contact_phone="12").get_data(as_text=True)
    assert appmod.db().execute("SELECT COUNT(*) AS n FROM jobs").fetchone()["n"] == 0
    _post_job(client, contact_email="", salary="")  # phone only, no salary: fine
    assert appmod.db().execute("SELECT COUNT(*) AS n FROM jobs").fetchone()["n"] == 1


def test_old_jobs_without_contact_still_render(appmod, client):
    a = add_user(appmod, "a@example.com")
    b = add_user(appmod, "b@example.com")
    _seed_content(appmod, a, b)  # inserts a job with only the original columns
    login_as(client, a)
    html = client.get("/jobs").get_data(as_text=True)
    assert "Senior Physio" in html and "Contact poster" in html and "Apply / Contact" not in html


def test_only_poster_can_remove_job(appmod, client):
    a = add_user(appmod, "a@example.com")
    b = add_user(appmod, "b@example.com")
    login_as(client, a)
    _post_job(client)
    job_id = appmod.db().execute("SELECT id FROM jobs").fetchone()["id"]
    client.get("/logout")
    login_as(client, b)
    html = client.post(f"/jobs/{job_id}/delete", data={"csrf_token": csrf(client)}, follow_redirects=True).get_data(as_text=True)
    assert "only remove jobs you posted" in html
    client.get("/logout")
    login_as(client, a)
    client.post(f"/jobs/{job_id}/delete", data={"csrf_token": csrf(client)}, follow_redirects=True)
    assert appmod.db().execute("SELECT COUNT(*) AS n FROM jobs").fetchone()["n"] == 0


# --- Small profile photos (broken Top Physios photos on phones, Dec 16 2026) ---

def _big_jpeg():
    from io import BytesIO
    from PIL import Image
    img = Image.effect_noise((2400, 3000), 80).convert("RGB")
    out = BytesIO(); img.save(out, "JPEG", quality=95); return out.getvalue()


def test_card_photo_is_resized_and_cacheable(appmod, client):
    from io import BytesIO
    uid = add_user(appmod, "big@example.com")
    big = _big_jpeg()
    c = appmod.db(); c.execute("UPDATE users SET photo_data=?, photo_mime='image/jpeg' WHERE id=?", (big, uid)); c.commit(); c.close()
    login_as(client, add_user(appmod, "viewer@example.com"))
    full = client.get(f"/media/profile/{uid}")
    assert full.status_code == 200 and len(full.data) == len(big)
    card = client.get(f"/media/profile/{uid}?size=card")
    assert card.status_code == 200 and card.mimetype == "image/jpeg"
    assert len(card.data) < len(big) / 5
    from PIL import Image
    assert max(Image.open(BytesIO(card.data)).size) <= 640
    assert "public" in card.headers["Cache-Control"] and card.headers.get("ETag")
    again = client.get(f"/media/profile/{uid}?size=card", headers={"If-None-Match": card.headers["ETag"]})
    assert again.status_code == 304


def test_unreadable_photo_still_served_at_card_size(appmod, client):
    uid = add_user(appmod, "odd@example.com")  # demo photo bytes are not a real image
    r = client.get(f"/media/profile/{uid}?size=card")
    assert r.status_code == 200


def test_small_photo_respects_privacy(appmod, client):
    unverified = add_user(appmod, "u2@example.com", verified_email=0)
    assert client.get(f"/media/profile/{unverified}?size=card").status_code == 404
    login_as(client, unverified)
    r = client.get(f"/media/profile/{unverified}?size=sm")
    assert r.status_code == 200 and r.headers["Cache-Control"].startswith("private")


def test_home_top_physios_use_card_photos_with_fallback(appmod, client):
    uid = add_user(appmod, "top@example.com")
    c = appmod.db(); c.execute("UPDATE users SET feature_on_home=1, created_at='2026-09-01T00:00:00' WHERE id=?", (uid,)); c.commit(); c.close()
    html = client.get("/").get_data(as_text=True)
    assert f"/media/profile/{uid}?size=card" in html
    assert 'data-initials=' in html and "photo-fallback" in html


def test_query_watchdog_frees_a_connection_stuck_waiting(appmod, monkeypatch):
    # A query whose answer never comes must not hold its connection (and the page) for ever.
    import socket, time
    monkeypatch.setattr(appmod, "DB_QUERY_TIMEOUT", 0.3)
    ours, theirs = socket.socketpair()

    class StuckConn:
        def fileno(self): return ours.fileno()

    started = time.monotonic()
    data = appmod._QueryWatchdog().run(StuckConn(), ours.recv, 10)  # blocks: nothing is ever sent
    assert data == b""  # the watchdog shut the socket, so the wait ended
    assert time.monotonic() - started < 5
    ours.close(); theirs.close()


def test_read_on_a_dead_pooled_connection_is_retried_on_a_fresh_one(appmod):
    psycopg = appmod.psycopg
    if psycopg is None:
        pytest.skip("psycopg not installed")
    IDLE = psycopg.pq.TransactionStatus.IDLE

    class Result:
        def fetchone(self): return {"n": 1}

    class Conn:
        def __init__(self, dead):
            self.dead, self.broken = dead, dead
            self.info = type("Info", (), {"transaction_status": IDLE})()
            self.pgconn = type("PG", (), {"status": psycopg.pq.ConnStatus.BAD if dead else psycopg.pq.ConnStatus.OK})()
        def execute(self, sql, params=()):
            if self.dead: raise psycopg.OperationalError("server closed the connection unexpectedly")
            return Result()

    class Pool:
        def __init__(self): self.returned = []
        def putconn(self, conn): self.returned.append(conn)
        def getconn(self): return Conn(dead=False)

    pool, dead = Pool(), Conn(dead=True)
    adapter = appmod.DBAdapter(dead, True, pool)
    assert adapter.execute("SELECT 1 AS n").fetchone() == {"n": 1}
    assert pool.returned == [dead]  # the dead connection went back for the pool to replace

    # Writes are never repeated: the caller sees the error.
    adapter = appmod.DBAdapter(Conn(dead=True), True, Pool())
    with pytest.raises(psycopg.OperationalError):
        adapter.execute("UPDATE users SET name='x' WHERE id=1")


# --- Mobile speed (Dec 16): stuck pool, photo route, static versions, iPhone icons -------------

def test_stuck_pool_is_replaced_after_repeated_timeouts(appmod, monkeypatch):
    if appmod.ConnectionPool is None or appmod.psycopg is None:
        pytest.skip("psycopg_pool not installed")

    class StuckPool:
        closed = False
        def getconn(self):
            raise appmod.PoolTimeout("couldn't get a connection after 3.00 sec")
        def get_stats(self):
            return {"pool_size": 6, "pool_available": 0}
        def close(self, timeout=None):
            self.closed = True

    class FakeConn:
        def close(self): pass

    stuck = StuckPool()
    monkeypatch.setattr(appmod, "DATABASE_URL", "postgresql://example/db")
    monkeypatch.setattr(appmod, "_pg_pool", stuck)
    monkeypatch.setattr(appmod, "_pool_timeouts", 0)
    monkeypatch.setattr(appmod, "_postgres_pool", lambda: appmod._pg_pool or StuckPool())
    monkeypatch.setattr(appmod, "_direct_connection", lambda: FakeConn())
    with appmod.app.test_request_context("/"):
        for _ in range(appmod.POOL_RESET_AFTER - 1):
            appmod.db()
        assert appmod._pg_pool is stuck  # a couple of busy moments don't throw the pool away
        appmod.db()
    assert appmod._pg_pool is None  # the next db() call builds a fresh pool
    for _ in range(50):
        if stuck.closed: break
        time.sleep(0.02)
    assert stuck.closed


def test_public_photo_served_again_without_database_calls(appmod, client, monkeypatch):
    uid = add_user(appmod, "a@example.com")
    first = client.get(f"/media/profile/{uid}?size=card")
    assert first.status_code == 200
    def no_db():
        raise AssertionError("photo request should not touch the database")
    monkeypatch.setattr(appmod, "db", no_db)
    again = client.get(f"/media/profile/{uid}?size=card")
    assert again.status_code == 200 and again.data == first.data
    etag = again.headers["ETag"].strip('"')
    assert client.get(f"/media/profile/{uid}?size=card", headers={"If-None-Match": f'"{etag}"'}).status_code == 304


def test_hidden_profile_photo_stops_at_once_despite_cache(appmod, client):
    uid = add_user(appmod, "a@example.com")
    assert client.get(f"/media/profile/{uid}?size=card").status_code == 200
    c = appmod.db()
    c.execute("INSERT INTO content_moderation(content_type,content_id,status,reason,action_by,updated_at) VALUES(?,?,?,?,?,?)",
              ("profile", uid, "hidden", "test", 1, NEW))
    c.commit(); c.close()
    assert client.get(f"/media/profile/{uid}?size=card").status_code == 404


def test_static_version_is_content_hash_not_file_time(appmod):
    with appmod.app.test_request_context("/"):
        url = appmod.url_for("static", filename="style.css")
    v = url.split("v=")[1]
    assert len(v) == 10 and not v.isdigit()


def test_iphone_touch_icon_requests_are_served(client):
    for path in ("/apple-touch-icon.png", "/apple-touch-icon-precomposed.png", "/apple-touch-icon-240x240-precomposed.png"):
        r = client.get(path)
        assert r.status_code == 200 and r.mimetype == "image/png"


# --- Phone usability -------------------------------------------------------

def _phone_css():
    css = open(os.path.join(ROOT, "static", "style.css")).read()
    return css.split("PHONE POLISH", 1)[1]


def test_verified_badge_hidden_text_cannot_widen_the_page():
    # The screen-reader "Verified" text is position:absolute; its badge must contain it,
    # or the Top Physios carousel pushes the homepage wider than a phone screen.
    css = _phone_css()
    assert ".ux-verified { position: relative; }" in css


def test_phone_fields_are_16px_so_iphone_does_not_zoom():
    css = _phone_css()
    block = css.split("@media (max-width: 760px)", 1)[1]
    assert "font-size: 16px" in block.split("}", 1)[0]


def test_login_and_register_fields_help_phone_keyboards(client):
    login = client.get("/login").get_data(as_text=True)
    assert 'autocomplete="email"' in login and 'autocomplete="current-password"' in login
    reg = client.get("/register").get_data(as_text=True)
    assert 'type="tel"' in reg and 'autocomplete="new-password"' in reg
    assert 'name="pincode" inputmode="numeric"' in reg


def test_public_profile_has_sticky_message_button_for_patients_only(appmod, client):
    uid = add_user(appmod, "sticky@example.com", name="Dr. Sticky (PT)")
    html = client.get(f"/public-physio/{uid}").get_data(as_text=True)
    assert 'class="ux-sticky-cta"' in html and f"/patient-message/{uid}" in html
    other = add_user(appmod, "viewer@example.com")
    login_as(client, other)
    html = client.get(f"/public-physio/{uid}").get_data(as_text=True)
    assert 'class="ux-sticky-cta"' not in html


def test_password_fields_get_show_password_eye(client):
    for path in ("/login", "/register"):
        html = client.get(path).get_data(as_text=True)
        assert 'type="password"' in html
        assert "ux-pw-toggle" in html and "Show password" in html


# --- Pool stalls (Dec 16-17): Render runs gunicorn with --preload ----------------------------
# Render's default GUNICORN_CMD_ARGS is "--preload ...", so app.py is imported in gunicorn's
# master and the web worker is forked from it. A pool opened in the master has no background
# threads in the worker, so it could never replace a lost or expired connection, and froze.

def _fake_pool_class(created):
    class FakePool:
        def __init__(self, *args, **kwargs):
            self.kwargs = kwargs
            created.append(self)
    return FakePool


def test_pool_inherited_from_another_process_is_not_reused(appmod, monkeypatch):
    if appmod.ConnectionPool is None or appmod.psycopg is None:
        pytest.skip("psycopg_pool not installed")
    created = []
    monkeypatch.setattr(appmod, "ConnectionPool", _fake_pool_class(created))
    monkeypatch.setattr(appmod, "DATABASE_URL", "postgresql://example/db")
    monkeypatch.setattr(appmod, "_pg_pool", None)
    monkeypatch.setattr(appmod, "_pg_pool_pid", None)

    monkeypatch.setattr(appmod.os, "getpid", lambda: 100)  # gunicorn master
    master_pool = appmod._postgres_pool()
    assert appmod._postgres_pool() is master_pool  # same process: one pool

    monkeypatch.setattr(appmod.os, "getpid", lambda: 200)  # the forked web worker
    worker_pool = appmod._postgres_pool()
    assert worker_pool is not master_pool  # its own pool, with live threads
    assert appmod._postgres_pool() is worker_pool
    assert len(created) == 2


def test_start_up_work_does_not_open_the_pool(appmod, monkeypatch):
    # init_db() runs while app.py is imported (gunicorn's master on Render): no pool there.
    if appmod.ConnectionPool is None or appmod.psycopg is None:
        pytest.skip("psycopg_pool not installed")
    assert appmod._starting_up is False  # import finished, so requests use the pool

    class FakeConn:
        def close(self): pass

    opened = []
    monkeypatch.setattr(appmod, "DATABASE_URL", "postgresql://example/db")
    monkeypatch.setattr(appmod, "_postgres_pool", lambda: opened.append(1))
    monkeypatch.setattr(appmod, "_direct_connection", lambda: FakeConn())
    monkeypatch.setattr(appmod, "_starting_up", True)
    c = appmod.db()
    assert c.pool is None and opened == []


def test_db_uses_a_direct_connection_when_the_pool_was_just_replaced(appmod, monkeypatch):
    # Waiting on a pool that another request replaced raised PoolClosed and showed a 500 page.
    if appmod.ConnectionPool is None or appmod.psycopg is None:
        pytest.skip("psycopg_pool not installed")

    class ClosedPool:
        def getconn(self):
            raise appmod.PoolClosed("the pool 'pool-1' is closed")

    class FakeConn:
        def close(self): pass

    conn = FakeConn()
    monkeypatch.setattr(appmod, "DATABASE_URL", "postgresql://example/db")
    monkeypatch.setattr(appmod, "_postgres_pool", lambda: ClosedPool())
    monkeypatch.setattr(appmod, "_direct_connection", lambda: conn)
    with appmod.app.test_request_context("/"):
        c = appmod.db()
        assert c.conn is conn and c.pool is None


def test_dead_connection_retry_survives_a_replaced_pool(appmod, monkeypatch):
    psycopg = appmod.psycopg
    if psycopg is None or appmod.ConnectionPool is None:
        pytest.skip("psycopg_pool not installed")
    IDLE = psycopg.pq.TransactionStatus.IDLE

    class Result:
        def fetchone(self): return {"n": 1}

    class Conn:
        def __init__(self, dead):
            self.dead = self.broken = dead
            self.info = type("Info", (), {"transaction_status": IDLE})()
            self.pgconn = type("PG", (), {"status": psycopg.pq.ConnStatus.BAD if dead else psycopg.pq.ConnStatus.OK})()
        def execute(self, sql, params=()):
            if self.dead: raise psycopg.OperationalError("server closed the connection unexpectedly")
            return Result()

    class ClosedPool:
        def putconn(self, conn): pass
        def getconn(self): raise appmod.PoolClosed("the pool 'pool-1' is closed")

    monkeypatch.setattr(appmod, "_direct_connection", lambda: Conn(dead=False))
    adapter = appmod.DBAdapter(Conn(dead=True), True, ClosedPool())
    assert adapter.execute("SELECT 1 AS n").fetchone() == {"n": 1}
    assert adapter.pool is None


# --- Stop casual saving of other physios' photos (Dec 20 2026) ---

def test_full_size_photo_only_for_signed_in_members(appmod, client):
    uid = add_user(appmod, "orig@example.com")
    r = client.get(f"/media/profile/{uid}")
    assert r.status_code == 302 and r.headers["Location"].endswith(f"/media/profile/{uid}?size=card")
    login_as(client, add_user(appmod, "member@example.com"))
    full = client.get(f"/media/profile/{uid}")
    assert full.status_code == 200
    assert full.headers["Cache-Control"].startswith("private")


def test_public_pages_and_previews_use_card_size(appmod, client):
    uid = add_user(appmod, "prev@example.com", name="Asha Shah", city="Ahmedabad")
    html = client.get(f"/public-physio/{uid}").get_data(as_text=True)
    og = html.split('property="og:image"')[1].split(">")[0]
    assert f"/media/profile/{uid}?size=card" in og


def test_photos_block_right_click_and_drag(appmod, client):
    html = client.get("/").get_data(as_text=True)
    assert '"contextmenu"' in html and '"dragstart"' in html
    css = client.get("/static/style.css").get_data(as_text=True)
    assert "-webkit-touch-callout: none" in css and "-webkit-user-drag: none" in css

# --- Phone numbers between physios (visible once an admin verifies the profile) ---

def _set_phone(mod, uid, phone, verified_physio):
    c = mod.db()
    c.execute("UPDATE users SET phone=?, verified_physio=? WHERE id=?", (phone, verified_physio, uid))
    c.commit(); c.close()


def test_phone_hidden_until_admin_verifies(appmod, client):
    owner = add_user(appmod, "owner1@example.com", name="Riya Shah")
    viewer = add_user(appmod, "viewer@example.com")
    login_as(client, viewer)
    for level in (0, appmod.VERIFIED_AUTO):  # not verified, or only the automatic badge
        _set_phone(appmod, owner, "98765 43210", level)
        assert "98765 43210" not in client.get(f"/profile/{owner}").get_data(as_text=True)
        assert "98765 43210" not in client.get("/directory").get_data(as_text=True)


def test_admin_verified_phone_visible_to_signed_in_physio(appmod, client):
    owner = add_user(appmod, "owner1@example.com", name="Riya Shah")
    viewer = add_user(appmod, "viewer@example.com")
    _set_phone(appmod, owner, "98765 43210", appmod.VERIFIED_BY_ADMIN)
    login_as(client, viewer)
    html = client.get(f"/profile/{owner}").get_data(as_text=True)
    assert "98765 43210" in html and 'href="tel:9876543210"' in html and "wa.me/919876543210" in html
    assert "98765 43210" in client.get("/directory").get_data(as_text=True)


def test_admin_verify_button_shows_phone(appmod, client):
    owner = add_user(appmod, "owner1@example.com", name="Riya Shah")
    _set_phone(appmod, owner, "98765 43210", appmod.VERIFIED_AUTO)
    admin = add_user(appmod, "owner@example.com", name="Owner")
    token = login_as(client, admin)
    assert f"/admin/verify/{owner}" in client.get("/admin").get_data(as_text=True)  # button still offered over the auto badge
    client.post(f"/admin/verify/{owner}", data={"csrf_token": token})
    viewer = add_user(appmod, "viewer@example.com")
    login_as(client, viewer)
    assert "98765 43210" in client.get(f"/profile/{owner}").get_data(as_text=True)


def test_phone_never_on_public_pages(appmod, client):
    owner = add_user(appmod, "owner1@example.com", name="Riya Shah")
    _set_phone(appmod, owner, "98765 43210", appmod.VERIFIED_BY_ADMIN)
    for path in (f"/public-physio/{owner}", "/find-physio?state=Gujarat", "/"):
        assert "98765 43210" not in client.get(path).get_data(as_text=True), path
    assert client.get(f"/profile/{owner}").status_code == 302


def test_disabled_owner_phone_hidden(appmod):
    with appmod.app.test_request_context():
        owner = {"id": 1, "phone": "98765 43210", "verified_physio": appmod.VERIFIED_BY_ADMIN, "disabled": 1}
        viewer = {"id": 2, "verified_email": 1, "disabled": 0}
        assert not appmod.phone_visible(owner, viewer)
        owner["disabled"] = 0
        assert appmod.phone_visible(owner, viewer)
        assert not appmod.phone_visible(owner, {"id": 3, "verified_email": 0, "disabled": 0})


def test_no_phone_tickbox_on_forms(appmod, client):
    uid = add_user(appmod, "a@example.com")
    assert 'name="show_phone"' not in client.get("/register").get_data(as_text=True)
    login_as(client, uid)
    assert 'name="show_phone"' not in client.get("/profile/edit").get_data(as_text=True)


def test_own_profile_explains_phone_waits_for_verification(appmod, client):
    uid = add_user(appmod, "a@example.com")
    _set_phone(appmod, uid, "98765 43210", 0)
    login_as(client, uid)
    html = client.get(f"/profile/{uid}").get_data(as_text=True)
    assert "98765 43210" in html and "once Indian Physios verifies your profile" in html


def test_push_subscribe_fills_required_columns(appmod, client, push):
    # Production's push_subscriptions has updated_at NOT NULL and enabled; a sign-up must fill both.
    uid = add_user(appmod, "notnull@example.com")
    assert _subscribe(client, uid).status_code == 200
    c = appmod.db()
    row = dict(c.execute("SELECT created_at, updated_at, enabled FROM push_subscriptions WHERE user_id=?", (uid,)).fetchone())
    c.close()
    assert row["updated_at"] and row["updated_at"] == row["created_at"]
    assert row["enabled"] == 1


# --- Profile Connect button and admin member buttons layout ---------------

def test_profile_actions_sit_inside_hero_and_report_is_collapsed(appmod, client):
    viewer = add_user(appmod, "viewer@example.com", name="Viewer Physio")
    target = add_user(appmod, "target@example.com", name="Dhwani Demo")
    login_as(client, viewer)
    html = client.get(f"/profile/{target}").get_data(as_text=True)
    main = html.index('class="profile-hero-main"')
    actions = html.index('class="profile-hero-actions"')
    stats = html.index('class="profile-stats"')
    assert main < actions < stats
    assert "🤝 Connect" in html[actions:stats]
    assert 'class="ux-report"' in html[actions:stats]
    assert "Report profile" in html[actions:stats]


def test_admin_member_buttons_share_one_action_group(appmod, client):
    owner = add_user(appmod, "owner@example.com", name="Owner")
    add_user(appmod, "member@example.com", name="Member Demo")
    login_as(client, owner)
    html = client.get("/admin").get_data(as_text=True)
    assert 'class="ux-admin-actions"' in html
    group = html[html.index('class="ux-admin-actions"'):]
    group = group[:group.index("</div>")]
    for label in ("View Profile", "Disable", "Delete"):
        assert label in group
    assert 'style="margin-bottom:8px;"' not in html


# --- Admin bulk actions and super admin access -------------------------------

def _bulk(client, token, action, ids, **extra):
    data = {"csrf_token": token, "action": action, "user_ids": [str(i) for i in ids]}
    data.update(extra)
    return client.post("/admin/bulk", data=data)


def _col(appmod, uid, col):
    c = appmod.db(); row = c.execute(f"SELECT {col} FROM users WHERE id=?", (uid,)).fetchone(); c.close()
    return row[col] if row else None


def test_admin_page_has_bulk_checkboxes(appmod, client):
    owner = add_user(appmod, "owner@example.com")
    a = add_user(appmod, "a@example.com")
    login_as(client, owner)
    html = client.get("/admin").get_data(as_text=True)
    assert 'id="bulk-form"' in html and f'name="user_ids" value="{a}"' in html
    assert f'name="user_ids" value="{owner}"' not in html  # own account can't be ticked


def test_bulk_verify_disable_restore(appmod, client):
    owner = add_user(appmod, "owner@example.com")
    a = add_user(appmod, "a@example.com"); b = add_user(appmod, "b@example.com")
    token = login_as(client, owner)
    _bulk(client, token, "verify", [a, b])
    assert _col(appmod, a, "verified_physio") == 1 and _col(appmod, b, "verified_physio") == 1
    _bulk(client, token, "disable", [a, b, owner])
    assert _col(appmod, a, "disabled") == 1 and _col(appmod, b, "disabled") == 1
    assert _col(appmod, owner, "disabled") == 0  # own account skipped
    _bulk(client, token, "restore", [a])
    assert _col(appmod, a, "disabled") == 0 and _col(appmod, b, "disabled") == 1
    c = appmod.db()
    assert c.execute("SELECT COUNT(*) AS n FROM admin_audit_log WHERE action='bulk_verify'").fetchone()["n"] == 2
    c.close()


def test_bulk_delete_needs_confirmation_and_skips_staff(appmod, client):
    owner = add_user(appmod, "owner@example.com")
    mod_user = add_user(appmod, "mod@example.com", role="moderator")
    a = add_user(appmod, "a@example.com"); b = add_user(appmod, "b@example.com")
    token = login_as(client, owner)
    _bulk(client, token, "delete", [a, b])
    assert _col(appmod, a, "id") == a  # not confirmed, nothing deleted
    _bulk(client, token, "delete", [a, b, mod_user, owner], confirm_delete="yes")
    assert _col(appmod, a, "id") is None and _col(appmod, b, "id") is None
    assert _col(appmod, mod_user, "id") == mod_user and _col(appmod, owner, "id") == owner


def test_bulk_requires_admin(appmod, client):
    user = add_user(appmod, "u@example.com"); a = add_user(appmod, "a@example.com")
    token = login_as(client, user)
    assert _bulk(client, token, "verify", [a]).status_code == 403
    assert _col(appmod, a, "verified_physio") == 0


def test_super_admin_can_message_anyone_and_physio_can_reply(appmod, client):
    owner = add_user(appmod, "owner@example.com", name="Site Owner")
    a = add_user(appmod, "a@example.com", name="Asha Patel")
    token = login_as(client, owner)
    assert "💬 Message" in client.get(f"/profile/{a}").get_data(as_text=True)
    client.post(f"/messages/{a}", data={"csrf_token": token, "body": "Hello from admin"})
    token = login_as(client, a)
    assert "Hello from admin" in client.get(f"/messages/{owner}").get_data(as_text=True)
    client.post(f"/messages/{owner}", data={"csrf_token": token, "body": "Thanks!"})
    c = appmod.db()
    assert c.execute("SELECT COUNT(*) AS n FROM messages").fetchone()["n"] == 2
    c.close()


def test_regular_physio_still_needs_connection_to_message(appmod, client):
    a = add_user(appmod, "a@example.com"); b = add_user(appmod, "b@example.com")
    token = login_as(client, a)
    assert "💬 Message" not in client.get(f"/profile/{b}").get_data(as_text=True)
    client.post(f"/messages/{b}", data={"csrf_token": token, "body": "hi"})
    c = appmod.db()
    assert c.execute("SELECT COUNT(*) AS n FROM messages").fetchone()["n"] == 0
    c.close()


def test_super_admin_hidden_from_directory_and_sees_hidden_profiles(appmod, client):
    owner = add_user(appmod, "owner@example.com", name="Owner Account")
    a = add_user(appmod, "a@example.com", name="Asha Patel")
    login_as(client, a)
    html = client.get("/directory").get_data(as_text=True)
    assert "Asha Patel" in html and "Owner Account" not in html
    html = client.get("/directory?q=Owner").get_data(as_text=True)
    assert "Owner Account" not in html
    c = appmod.db()
    c.execute("INSERT INTO content_moderation(content_type,content_id,status,updated_at) VALUES('profile',?,'hidden','2026-12-21')", (a,))
    c.commit(); c.close()
    login_as(client, owner)
    assert client.get(f"/profile/{a}").status_code == 200
