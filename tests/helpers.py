import re
def csrf_from(client, url):
    """Load a form page and return its CSRF token (the anonymous-browser cookie is kept by the client)."""
    html = client.get(url).get_data(as_text=True)
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match, f"no CSRF token on {url}"
    return match.group(1)


def register_form(client, email="new@example.com", password="Correct-Horse-9-Battery", **overrides):
    token = csrf_from(client, "/register")
    data = {"csrf_token": token, "full_name": "New Person", "email": email, "password": password, "confirm_password": password}
    data.update(overrides)
    return client.post("/register", data=data)


def login_form(client, email, password, **extra):
    token = csrf_from(client, "/login")
    return client.post("/login", data={"csrf_token": token, "email": email, "password": password, **extra})


def cookie_header(response, name):
    for header in response.headers.getlist("Set-Cookie"):
        if header.startswith(name + "="):
            return header
    return None


def upload(client, url, content, filename="data.csv", **form):
    """POST a multipart CSV upload (``content`` is bytes, str or a DataFrame)."""
    import io
    if hasattr(content, "to_csv"):
        content = content.to_csv(index=False)
    if isinstance(content, str):
        content = content.encode("utf-8")
    return client.post(url, data={"file": (io.BytesIO(content), filename), **form}, content_type="multipart/form-data")
