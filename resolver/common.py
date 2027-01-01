"""Helpers shared by the site modules in sites/."""

import http.cookiejar
import json
import os
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

CFSOLVE = os.environ.get("CFSOLVE_BIN", "/opt/cfsolve/challenge")
PROFILE = os.environ.get("CFSOLVE_PROFILE", "/opt/cfsolve/profiles/safari-26-ios.json")

# Which Turnstile solver to use: "2captcha" (paid service) or "cfsolve" (local, unmaintained
# since Dec 2026). Defaults to 2captcha when a key is set.
TWOCAPTCHA_KEY = os.environ.get("TWOCAPTCHA_API_KEY", "").strip()
SOLVER = os.environ.get("TURNSTILE_SOLVER", "").strip().lower() or ("2captcha" if TWOCAPTCHA_KEY else "cfsolve")
TWOCAPTCHA_API = "https://api.2captcha.com"
# The self-test fails below this balance (USD) so the solver alert warns before credit runs out
TWOCAPTCHA_MIN_BALANCE = float(os.environ.get("TWOCAPTCHA_MIN_BALANCE", "0.5"))

HTTP_TIMEOUT = 60
SOLVE_TIMEOUT = 180
# The profile cfsolve impersonates; requests here use the same browser identity
UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_6 like Mac OS X) AppleWebKit/605.1.15 "
      "(KHTML, like Gecko) Version/26.0 Mobile/15E148 Safari/604.1")


class ResolveError(Exception):
    """A site's normal failure: not_found, cooldown (with waitSeconds) or error."""

    def __init__(self, status, message, **extra):
        super().__init__(message)
        self.result = {"status": status, "message": message, **extra}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Session:
    """Cookies and browser identity for one run through a site's download flow."""

    def __init__(self):
        jar = http.cookiejar.CookieJar()
        self.follow = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        self.no_follow = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar), NoRedirect)

    def request(self, target, data=None, referer=None, method=None, redirects=True):
        headers = {"User-Agent": UA}
        if referer:
            headers["Referer"] = referer
        body = urllib.parse.urlencode(data).encode() if data is not None else None
        opener = self.follow if redirects else self.no_follow
        try:
            return opener.open(urllib.request.Request(target, body, headers, method=method),
                               timeout=HTTP_TIMEOUT)
        except urllib.error.HTTPError as e:
            return e


def form_fields(html, op):
    """Input fields of the form whose op value is `op`, or None."""
    for form in re.findall(r"<form.*?</form>", html, re.S):
        if f'value="{op}"' in form:
            fields = {}
            for tag in re.findall(r"<input[^>]*>", form):
                name = re.search(r'name="([^"]+)"', tag)
                value = re.search(r'value="([^"]*)"', tag)
                if name:
                    fields[name.group(1)] = value.group(1) if value else ""
            return fields
    return None


def page_text(html):
    html = re.sub(r"<(script|style).*?</\1>", "", html, flags=re.S)
    return " ".join(re.sub(r"<[^>]+>", " ", html).split())


def solve_turnstile(page_url, sitekey):
    """Return a Cloudflare Turnstile token for the page, or raise ResolveError."""
    if SOLVER == "2captcha":
        return solve_turnstile_2captcha(page_url, sitekey)
    return solve_turnstile_cfsolve(page_url, sitekey)


def solver_self_test(page_url, sitekey):
    """Check the solver works; return a short status message or raise.

    2Captcha is checked by its balance rather than a paid solve."""
    if SOLVER == "2captcha":
        balance = twocaptcha_call("getBalance", {})["balance"]
        if balance < TWOCAPTCHA_MIN_BALANCE:
            raise ResolveError("error", f"2Captcha balance low: ${balance:.2f} "
                                        f"(alert below ${TWOCAPTCHA_MIN_BALANCE:.2f})")
        return f"2Captcha ready, balance ${balance:.2f}"
    solve_turnstile_cfsolve(page_url, sitekey)
    return "Turnstile solved"


def twocaptcha_call(endpoint, body):
    if not TWOCAPTCHA_KEY:
        raise ResolveError("error", "2Captcha selected but TWOCAPTCHA_API_KEY is not set")
    req = urllib.request.Request(f"{TWOCAPTCHA_API}/{endpoint}",
                                 json.dumps({"clientKey": TWOCAPTCHA_KEY, **body}).encode(),
                                 {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            reply = json.load(resp)
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise ResolveError("error", f"2Captcha unreachable: {e}") from None
    if reply.get("errorId"):
        raise ResolveError("error", f"2Captcha {endpoint}: {reply.get('errorCode')} "
                                    f"{reply.get('errorDescription', '')}".strip())
    return reply


def solve_turnstile_2captcha(page_url, sitekey):
    task = twocaptcha_call("createTask", {"task": {
        "type": "TurnstileTaskProxyless", "websiteURL": page_url, "websiteKey": sitekey}})
    deadline = time.time() + SOLVE_TIMEOUT
    while time.time() < deadline:
        time.sleep(5)
        reply = twocaptcha_call("getTaskResult", {"taskId": task["taskId"]})
        if reply.get("status") == "ready":
            token = (reply.get("solution") or {}).get("token", "")
            if len(token) < 100:
                raise ResolveError("error", "2Captcha returned no token")
            return token
    raise ResolveError("error", f"2Captcha did not solve within {SOLVE_TIMEOUT}s")


def solve_turnstile_cfsolve(page_url, sitekey):
    with tempfile.TemporaryDirectory() as tmp:
        workdir = os.path.join(tmp, "solve")  # cfsolve wants a new or empty directory
        proc = subprocess.run(
            [CFSOLVE, "--page", page_url, workdir, "--solve", "--fingerprint", PROFILE,
             "--sitekey", sitekey, "--blank-page"],
            capture_output=True, text=True, timeout=SOLVE_TIMEOUT)
    lines = proc.stdout.strip().splitlines()
    token = lines[-1].strip() if lines else ""
    if proc.returncode != 0 or len(token) < 100:
        tail = " ".join(proc.stderr.strip().splitlines()[-3:])[:300]
        raise ResolveError("error", f"Turnstile solve failed (exit {proc.returncode}): {tail}")
    return token
