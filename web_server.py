#!/usr/bin/env python3
"""
web_server.py — the same tool, served as a website
================================================================================
    python3 web_server.py                    # http://127.0.0.1:8080, just you
    python3 web_server.py --host 0.0.0.0     # reachable from your network
    python3 web_server.py --port 80          # if you're putting it behind a domain

Standard library only. No Flask, no npm, no build step — it starts instantly and
runs unchanged on a Mac, a Linux VPS, or Termux on a phone.

WHAT IT SHARES WITH THE DESKTOP APP
    Everything that matters. It calls the same signal_engine, the same
    explain.py, and it draws the chart with the same draw_chart() the Tk window
    uses — rendered to SVG instead of pixels. There is no second implementation
    of the strategy to drift out of sync with the first.

THINGS TO KNOW BEFORE PUTTING THIS ON THE PUBLIC INTERNET
    * There is no login and no rate limiting. Anyone who can reach the address
      sees everything on it. Do not expose it with real credentials on the box
      unless you understand that.
    * http.server is not a hardened production server. Behind nginx or Caddy on
      a small VPS is fine. Directly on port 80 facing the world is not advisable.
    * Your .env — API key, secret, access token — lives on whatever machine runs
      this. Nothing here ever sends it to a browser, but the machine itself
      becomes worth protecting.
    * India regulates investment advice. Publishing buy/sell calls to the public
      can fall under SEBI's Research Analyst / Investment Adviser rules,
      especially once money changes hands anywhere in the picture. The page
      carries a disclaimer, but a disclaimer is not a licence. See README.

*** NO ORDERS ARE PLACED UNLESS AN ACCOUNT SWITCHES LIVE ORDERS ON FOR AN ***
*** INDIAN INDEX - then live_orders.py follows that index's tickets.      ***
*** NOT SEBI-REGISTERED INVESTMENT ADVICE. ***
"""

import argparse
import datetime as dt
import gzip
import hashlib
import http.server
import json
import os
import socket
import socketserver
import threading
import time
import traceback

import hmac
import secrets
import urllib.parse

import accounts
import config
import feeds
import kite_auth
import market_ticker
import market_calendar
import btc_seller
import real_entry
import nbs_site
import trade_log
import user_kite
from chart_panel import chart_svg
from main import (
    fetch_recommendation, get_provider, is_market_open, now_ist,
    MissingKiteCredentials,
)

# ---------------------------------------------------------------------------
# SHARED STATE
# ---------------------------------------------------------------------------
# The analysis loops live in feeds.py now — one per user who is actually
# watching, each running under that person's own Zerodha token. What is left
# here belongs to the server as a whole rather than to anybody's session.
_lock = threading.Lock()
_state = {
    "started": None,
    "mode": "kite",
}
_stop_ticker = threading.Event()

# One-time nonces for Zerodha logins, each remembering WHOSE login it is.
#
# A login that comes back without a nonce this server issued is somebody
# else's and is refused. Without the email alongside it, a stranger could
# complete Zerodha's flow with their own account and have the token filed
# against another user here — so the nonce is not just proof that we started
# a login, it is the record of who we started it for.
_nonces = {}                  # nonce -> (issued_at, email; None = the operator)
NONCE_TTL = 600


def _new_nonce(email=None):
    n = secrets.token_urlsafe(24)
    now = time.time()
    for k, (t, _owner) in list(_nonces.items()):      # sweep expired ones
        if now - t > NONCE_TTL:
            _nonces.pop(k, None)
    _nonces[n] = (now, email)
    return n


def _burn_nonce(n):
    """Valid at most once. Returns (ok, email)."""
    entry = _nonces.pop(n, None)
    if not entry:
        return False, None
    issued, email = entry
    return (time.time() - issued) <= NONCE_TTL, email


def lan_address():
    """This machine's address on the local network, for opening the site on a
    phone. Found by asking the OS which interface it would use to reach the
    outside world — no packet is actually sent, and it needs no internet.
    Beats making you run ipconfig and read off the right line."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        return ip if ip and not ip.startswith("127.") else None
    except OSError:
        return None
    finally:
        s.close()


def _admin_ok(qs):
    """Constant-time comparison, and disabled outright when no key is set."""
    key = config.WEB_ADMIN_KEY
    if not key:
        return False
    given = (qs.get("key") or [""])[0]
    return hmac.compare_digest(given, key)


def _available_markets():
    """Markets this server actually has instruments for, in display order."""
    return [m for m in config.MARKETS if config.instruments_in(m)]


def track_record(user=None, market=None):
    """One account's closed trades, summarised without flattering.

    Per user, because the trades are. This read the shared desktop log while
    tickets were being written to per-account files, so the card showed a
    stale history belonging to nobody on the site — one trade from the
    desktop app while the account it was displayed to had thirty-eight.

    `user` of None means no record rather than everybody's. The public pages
    call it that way on purpose: aggregating strangers' trades into a public
    "track record" would mix different people's lot sizes and discipline into
    a number that describes none of them, and would publish their activity
    besides. The public pages state the fixed backtest instead, which is a
    measurement rather than a scoreboard.
    """
    if not user:
        return {"n": 0}
    try:
        path = trade_log.user_log_path(user, market)
        rows = [r for r in trade_log._read_rows(path) if r.get("event") == "CLOSE"]
    except Exception:
        rows = []

    # Tickets the tool never saw the end of — it was restarted or stopped while
    # they were open — are counted but kept OUT of the hit rates. They have no
    # outcome, and folding them in would report "T1 reached 8.8%" for a set
    # that is mostly trades nobody watched. A hit rate has to be over trades
    # that actually finished, or it is not a hit rate.
    abandoned = [r for r in rows if "the tool stopped" in (r.get("status") or "")]
    rows = [r for r in rows if r not in abandoned]
    if not rows:
        return {"n": 0, "abandoned": len(abandoned)}
    def f(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None
    pnls = [f(r.get("pnl")) for r in rows]
    priced = [p for p in pnls if p is not None]
    hit = lambda k: sum(1 for r in rows if str(r.get(k, "")).lower() == "true")
    # A stop that closed in profit (the trailing stop, 22 Sep 2026) is not a
    # stop-out: sl_hit is true for both, so "stopped out" is counted off the
    # money, not the flag - see trade_log.is_stop_out.
    stopped = sum(1 for r in rows if trade_log.is_stop_out(r.get("status"), f(r.get("pnl"))))
    trailed = sum(1 for r in rows if "stop-loss" in (r.get("status") or "").lower()
                  and not trade_log.is_stop_out(r.get("status"), f(r.get("pnl"))))
    return {
        "n": len(rows),
        "abandoned": len(abandoned),
        "t1": round(100 * hit("t1_hit") / len(rows), 1),
        "t2": round(100 * hit("t2_hit") / len(rows), 1),
        "t3": round(100 * hit("t3_hit") / len(rows), 1),
        "sl": round(100 * stopped / len(rows), 1),
        "trailed": round(100 * trailed / len(rows), 1),
        "net": round(sum(priced), 0) if priced else None,
        "wins": sum(1 for p in priced if p > 0),
        "losses": sum(1 for p in priced if p < 0),
        "first": min(r.get("date", "") for r in rows),
        "last": max(r.get("date", "") for r in rows),
    }


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Compression. Since the server moved to Mumbai (20 Sep 2026) every request from
# the user's side travels through Tailscale's Funnel relays: measured 24 Sep 2026
# at 1.3-1.6 s before the first byte and only 40-100 KB/s after it, while the tool
# itself answered in milliseconds. The tool's page is 425 KB and went out
# uncompressed, so opening it cost several seconds of pure transfer. Text
# compresses about five-fold, so anything text-like is sent gzipped to a browser
# that says it accepts it (all of them do).
# ---------------------------------------------------------------------------
GZIP_MIN_BYTES = 1400                     # smaller than about one packet: not worth it
GZIP_TYPES = ("text/", "application/json", "application/javascript", "image/svg+xml")
_GZ_CACHE_FROM = 50_000                   # big bodies (the page) are compressed once per content
_gz_cache = {}
_gz_lock = threading.Lock()


def accepts_gzip(header):
    """Whether an Accept-Encoding header allows gzip (a q of 0 forbids it)."""
    for part in (header or "").split(","):
        name, _, params = part.strip().partition(";")
        if name.strip().lower() in ("gzip", "x-gzip"):
            q = 1.0
            for prm in params.split(";"):
                k, _, v = prm.strip().partition("=")
                if k.strip().lower() == "q":
                    try:
                        q = float(v)
                    except ValueError:
                        q = 0.0
            return q > 0
    return False


def gzip_body(body):
    if len(body) < _GZ_CACHE_FROM:
        return gzip.compress(body, 5, mtime=0)
    key = hashlib.sha1(body).digest()
    with _gz_lock:
        hit = _gz_cache.get(key)
    if hit is not None:
        return hit
    out = gzip.compress(body, 6, mtime=0)
    with _gz_lock:
        if len(_gz_cache) >= 6:
            _gz_cache.pop(next(iter(_gz_cache)))
        _gz_cache[key] = out
    return out


def kite_chart_url(segment, tradingsymbol, token):
    """Zerodha's own chart page for one instrument - Kite's chart route, /chart/ext/tvc/<segment>/<symbol>/<token>
    (INDICES/NIFTY 50/256265 for the index; NFO-OPT/<contract>/<token> for an option). A link, opened in a new tab:
    the user asked for Zerodha's chart inside the tool (8 Oct 2026), but kite.zerodha.com answers every page with
    X-Frame-Options: SAMEORIGIN, so no other site can show it in a frame."""
    return ("https://kite.zerodha.com/chart/ext/tvc/" + urllib.parse.quote(str(segment), safe="") + "/"
            + urllib.parse.quote(str(tradingsymbol), safe="") + "/" + str(int(token)))



class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "TradePicker"

    def log_message(self, *a):
        pass

    def _send(self, body, ctype="text/html; charset=utf-8", code=200):
        if isinstance(body, str):
            body = body.encode("utf-8")
        compressible = ctype.lower().startswith(GZIP_TYPES)
        squeezed = (compressible and len(body) >= GZIP_MIN_BYTES
                    and accepts_gzip((getattr(self, "headers", None) or {}).get("Accept-Encoding")))
        if squeezed:
            body = gzip_body(body)
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        if compressible:
            self.send_header("Vary", "Accept-Encoding")
        if squeezed:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        # Nothing here loads anything external, so lock that down - with one
        # exception the user opens by hand: the TradingView tab frames
        # TradingView's own chart page. A frame, never their script.
        self.send_header("Content-Security-Policy",
                         "default-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                         "frame-src https://*.tradingview.com https://*.tradingview-widget.com")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in getattr(self, "_extra_headers", []):
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    # ------------------------------------------------------------- accounts
    SESSION_COOKIE = "sd_session"

    # Paths that need somebody logged in. Everything else is public on purpose:
    # the marketing pages are the reason the site is reachable at all, and
    # gating them would leave a visitor staring at a login form with nothing
    # anywhere telling them what they would be logging in to.
    # Everything under /api/ is gated, with the public exceptions named. This
    # used to list API routes one by one, and every endpoint added after the
    # list was written - analytics, greeks, oiclock, screen, spikes, chain,
    # news, candles - answered anyone on the internet without a login, some of
    # them spending the owner's Zerodha session to do it. A new route is now
    # private unless someone deliberately makes it public.
    GATED = ("/app", "/api/", "/chart/", "/connect")
    # World index levels from a free feed: no user data, no broker call.
    PUBLIC_API = ("/api/markets",)

    def _cookie(self, name):
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            k, _, v = part.strip().partition("=")
            if k == name:
                return v
        return None

    def _is_https(self):
        """Behind Caddy/nginx the connection to us is plain http, so trust the
        proxy's header for whether the USER's connection was encrypted."""
        return (self.headers.get("X-Forwarded-Proto", "").lower() == "https"
                or (config.WEB_PUBLIC_URL or "").startswith("https://"))

    def _set_session(self, token, clear=False):
        bits = [f"{self.SESSION_COOKIE}={'' if clear else token}",
                "Path=/", "HttpOnly", "SameSite=Lax"]
        # HttpOnly: JavaScript can't read it, so an injected script can't steal
        # the session. SameSite=Lax blocks it being sent from another site.
        bits.append("Max-Age=0" if clear else f"Max-Age={accounts.SESSION_TTL}")
        if self._is_https():
            bits.append("Secure")
        self._extra_headers.append(("Set-Cookie", "; ".join(bits)))

    def _current_user(self):
        return accounts.session_user(self._cookie(self.SESSION_COOKIE))

    def _current_market(self):
        """The market this login chose at the door, or None if it has not.

        None is not a default to paper over: the tool cannot show a sensible
        screen without knowing which market it is in, so callers send the user
        to the chooser instead of guessing.
        """
        return accounts.session_market(self._cookie(self.SESSION_COOKIE))

    def _client_ip(self):
        fwd = self.headers.get("X-Forwarded-For", "")
        return (fwd.split(",")[0].strip() if fwd else self.client_address[0])

    def _redirect(self, to):
        self.send_response(303)
        self.send_header("Location", to)
        for k, v in self._extra_headers:
            self.send_header(k, v)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _read_form(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return {}
        if n <= 0 or n > 64_000:          # a login form is never this big
            return {}
        body = self.rfile.read(n).decode("utf-8", "replace")
        return {k: v[0] for k, v in urllib.parse.parse_qs(body).items()}

    def do_POST(self):
        self._extra_headers = []
        path = self.path.split("?")[0].rstrip("/") or "/"
        form = self._read_form()
        try:
            if path == "/login":
                return self._do_login(form)
            if path == "/signup":
                return self._do_signup(form)
            if path == "/admin":
                return self._do_admin_action(form)
            if path == "/connect":
                return self._do_connect(form)
            if path == "/connect-delta":
                return self._do_connect_delta(form)
            if path == "/connect-exness":
                return self._do_connect_exness(form)
            if path == "/api/ticket":
                return self._do_ticket(form)
            if path == "/api/admin":
                return self._do_admin_api(form)
            if path == "/api/journal":
                return self._do_journal(form)
            if path == "/api/watchlist":
                return self._do_watchlist(form)
            if path == "/api/marketbot":
                return self._do_marketbot(form)
            if path == "/api/live":
                return self._do_live(form)
            if path == "/api/ai":
                return self._do_ai(form)
            if path == "/api/customscreen":
                return self._do_customscreen(form)
            if path == "/market":
                return self._do_market(form)
            return self._send(nbs_site.result_page(
                "Not found", "There is no page at that address.", ok=False,
                back="/", back_label="Go to the home page"), code=404)
        except Exception:
            return self._send(f"<pre>{traceback.format_exc(limit=3)}</pre>", code=500)

    def _do_login(self, form):
        token, err = accounts.authenticate(form.get("email"), form.get("password"),
                                           ip=self._client_ip())
        if err:
            return self._send(nbs_site.login_page(error=err,
                                                  email=form.get("email", "")))
        self._set_session(token)
        # To the chooser rather than the tool. The two markets are separate all
        # the way down - separate feed, ticket book, totals and trade log - so
        # which one you are in has to be settled before there is a screen to
        # show. With crypto switched off there is only one answer and the
        # chooser records it and moves on without asking.
        markets = _available_markets()
        if len(markets) == 1:
            accounts.set_session_market(token, markets[0])
            return self._redirect("/app")
        return self._redirect("/market")

    def _do_signup(self, form):
        if not config.WEB_ALLOW_SIGNUP:
            return self._send("<h1>404</h1>", code=404)
        if not form.get("understood"):
            return self._send(nbs_site.signup_page(
                email=form.get("email", ""),
                error="Please tick the box confirming you've read what this is."))
        ok, msg = accounts.create_user(form.get("email"), form.get("password"))
        if not ok:
            return self._send(nbs_site.signup_page(error=msg, email=form.get("email", "")))
        token, err = accounts.authenticate(form.get("email"), form.get("password"),
                                          ip=self._client_ip())
        if err:
            return self._send(nbs_site.login_page(
                notice="Account created — please log in."))
        self._set_session(token)
        return self._redirect("/app")

    def _do_admin_action(self, form):
        if not _admin_ok({"key": [form.get("key", "")]}):
            return self._send("<h1>404</h1>", code=404)
        action, email = form.get("action"), form.get("email")
        note = ""
        if action == "create":
            # The missing half of this page until now: accounts could be
            # disabled, deleted and reset here but only ever created by the
            # signup form — so closing signup, which is the sensible default,
            # left no way to make one at all.
            ok, note = accounts.create_user(email, form.get("password", ""))
            if ok:
                note = f"Created {email}. Give them that password directly."
        elif action == "disable":
            _, note = accounts.set_disabled(email, True)
        elif action == "enable":
            _, note = accounts.set_disabled(email, False)
        elif action == "delete":
            _, note = accounts.delete_user(email)
        elif action == "password":
            _, note = accounts.set_password(email, form.get("password", ""))
        elif action == "unlink":
            # Kills the stored broker token without touching the account, for
            # when a user asks you to cut it and cannot reach the site.
            _, note = user_kite.disconnect(email)
            note = f"Disconnected {email} from Zerodha."
        key = urllib.parse.quote(form.get("key", ""))
        return self._redirect(f"/admin?key={key}&note={urllib.parse.quote(note or '')}")

    def do_GET(self):
        self._extra_headers = []
        path, _, query = self.path.partition("?")
        path = path.rstrip("/") or "/"
        try:
            qs = urllib.parse.parse_qs(query)
        except Exception:
            qs = {}
        user = self._current_user()

        # One gate, checked once, instead of a condition repeated per route.
        if (not user and path not in self.PUBLIC_API
                and any(path == g or path.startswith(g) for g in self.GATED)):
            # The chart is data too. Gating the page but not the image it pulls
            # would leak the signals through the picture.
            if path.startswith("/chart/"):
                return self._send("", "image/svg+xml", code=403)
            return self._redirect("/login")

        try:
            # ---- the public site -----------------------------------------
            if path == "/":
                # Zerodha allows an app exactly ONE redirect URL. Rather than
                # forcing a choice between the desktop button and this site,
                # the home page also answers to a login coming back — so an
                # existing "http://127.0.0.1:5055/" setting keeps working for
                # both, as long as the web server runs on that port.
                if qs.get("request_token") or qs.get("status"):
                    return self._callback(qs)
            page = nbs_site.PAGES.get(path)
            if page:
                # No record on the public pages — see track_record().
                return self._send(page(user=user, record=None))

            if path.startswith("/shot/") and path.endswith(".png"):
                return self._shot(path[len("/shot/"):-len(".png")])
            if path in ("/favicon.svg", "/favicon.ico"):
                return self._send(nbs_site.FAVICON, "image/svg+xml")
            if path == "/vendor/lightweight-charts.js":
                return self._vendor("lightweight-charts.standalone.production.js")
            if path.startswith("/vendor/fonts/"):
                return self._font(path[len("/vendor/fonts/"):])
            if path == "/robots.txt":
                return self._send(nbs_site.robots_txt(self._base()), "text/plain")
            if path == "/sitemap.xml":
                return self._send(nbs_site.sitemap_xml(self._base()),
                                  "application/xml")

            # ---- accounts -------------------------------------------------
            if path == "/login":
                if user:
                    return self._redirect("/app")
                return self._send(nbs_site.login_page())
            if path == "/signup":
                if not config.WEB_ALLOW_SIGNUP:
                    return self._not_found()
                if user:
                    return self._redirect("/app")
                return self._send(nbs_site.signup_page())
            if path == "/logout":
                accounts.logout(self._cookie(self.SESSION_COOKIE))
                self._set_session(None, clear=True)
                return self._redirect("/")
            if path == "/connect":
                return self._connect(user)
            if path == "/connect-delta":
                return self._connect_delta(user)
            if path == "/connect-exness":
                return self._connect_exness(user)

            # ---- the tool itself ------------------------------------------
            if path == "/app":
                # A market has to be settled before there is a screen to draw:
                # it decides the instruments, the feed, the ticket book and the
                # currency everything is quoted in. A session that predates the
                # chooser has none, so it is asked once and carries on.
                market = self._current_market()
                if not market:
                    markets = _available_markets()
                    if len(markets) == 1:
                        market = markets[0]
                        accounts.set_session_market(
                            self._cookie(self.SESSION_COOKIE), market)
                    else:
                        return self._redirect("/market")
                return self._send(PAGE if market == "nse_index" else OTHER_MARKET_PAGE)
            if path == "/market":
                return self._market_page()
            if path == "/review":
                # The journal replaced this page: the same comparison with the
                # backtest lives inside it, beside your own trades.
                return self._redirect("/app#journal")
            if path == "/api/state":
                return self._api_state(user)
            if path == "/api/tick":
                return self._api_tick(user, qs)
            if path == "/api/chain":
                return self._api_chain(user, qs)
            if path == "/api/news":
                return self._api_news(user)
            if path == "/api/screen":
                return self._api_screen(user, qs)
            if path == "/api/stock-views":
                if self._current_market() != "nse_index":
                    return self._send("{}", "application/json", 404)
                import stock_views
                import screener
                feed = feeds.for_user(user, "nse_index", start=False)
                data = stock_views.snapshot(feed, sorted(screener.members()),
                                            dt.datetime.now(stock_views.IST))
                return self._send(json.dumps(data, allow_nan=False), "application/json")
            if path == "/api/spikes":
                return self._api_spikes(user, qs)
            if path == "/api/analytics":
                return self._api_analytics(user, qs)
            if path == "/api/gann":
                return self._api_gann(user, qs)
            if path == "/api/journal":
                return self._api_journal(user, qs)
            if path == "/api/watchlist":
                return self._api_watchlist(user)
            if path == "/api/marketbot":
                return self._api_marketbot(user)
            if path == "/api/ai":
                return self._api_ai(user)
            if path == "/api/customscreen":
                return self._api_customscreen(user)
            if path == "/api/greeks":
                return self._api_greeks(user, qs)
            if path == "/api/admin/users":
                return self._api_admin_users(user)
            if path == "/api/oiclock":
                return self._api_oiclock(user, qs)
            if path == "/api/btcseller":
                return self._api_btcseller(user)
            if path == "/api/markets":
                # Public on purpose: it is world index levels off a free feed,
                # not anybody's data, and the strip is drawn before login on
                # the marketing pages too.
                # The strip is Indian indices and sectors. On the crypto
                # screen that is not context, it is a different market's
                # numbers, so that screen asks for the world block instead -
                # Nikkei through BTC/USD, which is real context for a coin.
                # `group` may name several, comma-separated ("crypto,world"); with none the answer is
                # everything but the coins, which only the crypto screen's strip asks for.
                grp = (qs.get("group") or [""])[0]
                _rows = market_ticker.rows()
                if grp:
                    # in the order asked for: the crypto screen's strip is the coins first, then the world
                    _want = list(dict.fromkeys(g for g in grp.split(",") if g))
                    _rows = [r for g in _want for r in _rows if r.get("group") == g]
                else:
                    _rows = [r for r in _rows if r.get("group") != "crypto"]
                return self._send(json.dumps({"rows": _rows}),
                                  "application/json")
            if path.startswith("/chart/") and path.endswith(".svg"):
                return self._chart(user, path[len("/chart/"):-len(".svg")], qs)
            if path.startswith("/api/candles/"):
                return self._candles(user, path[len("/api/candles/"):], qs)
            if path.startswith("/api/option_candles/"):
                return self._option_candles(user, path[len("/api/option_candles/"):], qs)
            if path.startswith("/api/option_tick/"):
                return self._option_tick(user, path[len("/api/option_tick/"):], qs)
            if path.startswith("/api/map/"):
                return self._heat_map(user, path[len("/api/map/"):], qs)

            # ---- plumbing --------------------------------------------------
            if path == "/healthz":
                return self._send("ok", "text/plain")
            if path == "/admin":
                return self._admin(qs)
            if path == "/kite/callback":
                return self._callback(qs)
            return self._not_found()
        except Exception:
            return self._send(f"<pre>{traceback.format_exc(limit=3)}</pre>", code=500)

    def _base(self):
        """This server's public address, for the absolute URLs a sitemap needs.

        WEB_PUBLIC_URL when it is set, because behind a proxy the Host header
        is the only other thing we have and it is supplied by the client.
        """
        if config.WEB_PUBLIC_URL:
            return config.WEB_PUBLIC_URL
        host = self.headers.get("Host", "")
        return f"{'https' if self._is_https() else 'http'}://{host}" if host else ""

    def _not_found(self):
        return self._send(nbs_site.result_page(
            "Not found", "There is no page at that address.", ok=False,
            back="/", back_label="Go to the home page"), code=404)

    # --------------------------------------------------------------- images
    def _shot(self, slug):
        """Serve one of the app screenshots.

        From a whitelist in nbs_site rather than by joining the slug onto a
        directory: "serve any png from the app folder" and "serve any file from
        the app folder" are one path-traversal bug apart, and the app folder is
        where .env used to live.
        """
        path = nbs_site.shot_path(slug)
        if not path:
            return self._send("", "image/png", code=404)
        try:
            with open(path, "rb") as f:
                body = f.read()
        except OSError:
            return self._send("", "image/png", code=404)
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(body)))
        # A hashed name addresses one exact set of bytes, so it can be held
        # forever. A bare slug is a moving target and gets a short life -
        # promising immutable for a URL whose content can change is what left
        # replaced screenshots invisible in browsers that had seen the old ones.
        hashed = "." in slug
        self.send_header("Cache-Control",
                         "public, max-age=31536000, immutable" if hashed
                         else "public, max-age=300")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    # ---------------------------------------------------------------- state
    def _api_state(self, user):
        """This user's own feed, started by the act of asking for it."""
        market = self._current_market()
        feed = feeds.for_user(user, market)
        snap = feed.snapshot()
        self._attach_strike_day_range(user, market, snap.get("tickets") or {})
        mprov = (config.MARKETS.get(market) or {}).get("market_provider")
        kite = user_kite.summary(user) if _state["mode"] != "free" else {
            "state": "ok", "detail": "", "connected": True, "user_id": "", "since": ""}
        payload = {
            "market_open": snap["market_open"],
            # A holiday, a special session or a weekend, named, with NSE's own words and the
            # next open - for the Dashboard and the header (market_calendar.session_note).
            "session_note": market_calendar.session_note(market),
            "posgreeks": self._position_greeks(user, market,
                                               snap.get("tickets") or {}),
            "closing_auction": snap.get("closing_auction", False),
            "market": market,
            "market_label": (config.MARKETS.get(market) or {}).get("label", ""),
            # The page must not guess this. Rendering a dollar premium behind a
            # rupee sign is a wrong number that looks like a right one.
            "currency": "USD" if market == "crypto" else "INR",
            "markets": _available_markets(),
            # Every available market's own label, keyed by its id - so the switch-market
            # dropdown in the header can be built without hard-coding what the two markets
            # are called (asked for by the user, 28 Sep 2026: a dropdown in the header
            # instead of a click-through to a separate chooser page).
            "market_options": {m: (config.MARKETS.get(m) or {}).get("label", m)
                               for m in _available_markets()},
            "updated": snap["updated"],
            "mode": _state["mode"],
            "user": user,
            # Who this is and until when - the renewal date a user needs to see,
            # and whether the admin tab should exist at all on their screen.
            "account": accounts.account_summary(user) if user else None,
            "feed": snap["feed"],
            "stale": snap["feed"] in ("missing", "stale", "expired"),
            "error": snap["error"],
            # Why prices are not streaming, when they are not. The analysis
            # keeps refreshing over REST regardless, so without this a dead
            # tick socket looks like a working page.
            "stream_error": snap.get("stream_error"),
            "kite": kite,
            # Only a Zerodha market needs Zerodha. The crypto market's prices
            # need no key at all, so this used to put "Connect Zerodha" over a
            # Bitcoin page that had nothing to connect (the user's complaint,
            # 20 Sep 2026). Each market names its own venue in "broker".
            "needs_connect": (not kite["connected"]) and mprov == "kite",
            "broker": self._broker(user, market),
            # Where this market's prices come from ("kite" / "delta" / "exness"), and whether
            # its instruments are CFDs - Exness has no options, so the page drops the
            # option-only tabs and labels a ticket BUY / SELL instead of a strike.
            "venue": mprov,
            "cfd": any(config.is_cfd(k) for k in config.instruments_in(market)),
            "indices": snap["indices"],
            "why": snap["why"],
            "tickets": snap.get("tickets") or {},
            "session": snap.get("session") or {},
            # What the live orders have made today - the real money, from the fills - apart from the tool's tickets as a whole
            "live_pnl": snap.get("live_pnl"),
            # ...and the paper trades as their own figure, never added to it (7 Oct 2026)
            "paper_pnl": snap.get("paper_pnl"),
            # today's closed trades and the AI desk's open ones, for the Dashboard's Positions table
            "positions_today": snap.get("positions_today"),
            # the big candle (big_candle.py) - its switches, readings, open big-candle tickets and their record
            "big_candle": snap.get("big_candle"),
            # the Nifty ORB on paper (orb_paper.py) - today's reading, its open paper ticket and its record
            "orb": snap.get("orb"),
            "events": snap.get("events") or [],
            # Only whether it is on and a counter - the page fetches the updates
            # themselves from /api/marketbot when the counter moves.
            "bot_watch": feed.watch.public() if getattr(feed, "watch", None) else None,
            # Real Zerodha orders: which indices are switched on, today's
            # positions and the latest steps. None on a market that has none.
            "live": feed.live.public() if getattr(feed, "live", None) else None,
            # The index futures, the heavyweights and the traded contracts'
            # order flow, as the bot sees them (Zerodha only; {} elsewhere).
            "flow": snap.get("flow") or {},
            "record": track_record(user, market),
            # Only this market's instruments. Returning all of them put NIFTY
            # cards on a crypto screen with no data behind them, because the
            # feed - correctly - was not analysing them.
            "order": config.instruments_in(market) if market
                     else config.active_instruments(),
        }
        return self._send(json.dumps(payload), "application/json")

    def _api_news(self, user):
        """Headlines for this market, fetched and de-duplicated by the server.

        Nothing about the user goes out with the request, and the browser
        never touches the publishers - see news.py.
        """
        import news
        try:
            items, note = news.headlines(self._current_market() or "nse_index")
        except Exception:
            items, note = [], "Headlines are unavailable right now."
        return self._send(json.dumps({"items": items, "note": note}),
                          "application/json")

    def _api_screen(self, user, qs):
        """The constituent screeners: breakouts, volume and the day's move.

        Covers the index constituents this tool knows - 56 symbols across
        Nifty, Bank Nifty and Sensex, not the whole exchange - and says so in
        the payload, because a screener that implies a wider net than it casts
        is worse than no screener. Daily candles are cached for fifteen
        minutes: a break of a fifty-session high does not change by the minute.
        """
        market = self._current_market()
        feed = feeds.for_user(user, market)
        # A market with one instrument has no constituents to screen. It does
        # have a live option chain, and where open interest sits across that
        # chain is the honest answer to "what is the market doing" here.
        if market != "nse_index":
            return self._send(json.dumps(dict(feed.crypto_pulse(
                (config.instruments_in(market) or ["BTC"])[0]),
                scope="the live option chain", kind="crypto")),
                "application/json")
        try:
            hist = feed.constituent_history("day", days=120)
        except Exception as exc:
            return self._send(json.dumps({"rows": [], "covered": 0,
                                          "error": str(exc)[:200]}),
                              "application/json")
        if not hist:
            return self._send(json.dumps({"rows": [], "covered": 0,
                                          "note": "Constituent history is not "
                                                  "loaded yet."}),
                              "application/json")
        rows, short = [], 0
        for sym, df in hist.items():
            d = df.sort_values("ts")
            if len(d) < 51:
                short += 1
                continue
            close = float(d["close"].iloc[-1])
            prev = float(d["close"].iloc[-2])
            vol = float(d["volume"].iloc[-1])
            av20 = float(d["volume"].iloc[-21:-1].mean() or 0)
            hi10 = float(d["high"].iloc[-11:-1].max())
            lo10 = float(d["low"].iloc[-11:-1].min())
            hi50 = float(d["high"].iloc[-51:-1].max())
            lo50 = float(d["low"].iloc[-51:-1].min())
            rows.append({
                "sym": sym, "close": round(close, 2),
                "pct": round((close / prev - 1) * 100, 2) if prev else None,
                "bo10": "high" if close > hi10 else ("low" if close < lo10 else ""),
                "bo50": "high" if close > hi50 else ("low" if close < lo50 else ""),
                "vx": round(vol / av20, 2) if av20 else None,
                "hi10": round(hi10, 2), "lo10": round(lo10, 2),
                "hi50": round(hi50, 2), "lo50": round(lo50, 2)})
        rows.sort(key=lambda r: -(r["pct"] or 0))
        return self._send(json.dumps({
            "rows": rows, "covered": len(rows), "universe": len(hist),
            "short_history": short,
            "scope": "index constituents (Nifty, Bank Nifty, Sensex)",
            "missing": getattr(feed, "_hist_missing", 0)}), "application/json")

    def _position_greeks(self, user, market, tickets):
        """What an open position is actually exposed to, in rupees.

        A ticket shows entry, price and P&L. It does not show that the position
        bleeds a known amount every day it is held, or what a hundred-point
        move is worth - and those are the two numbers that decide whether
        holding overnight is sensible. Priced with the same model as the chain,
        scaled by the real lot size, so the answer is money rather than a
        textbook sensitivity.
        """
        if market != "nse_index":
            return {}
        import datetime as _dt
        import greeks as gk
        ist = _dt.timezone(_dt.timedelta(hours=5, minutes=30))
        now = _dt.datetime.now(ist)
        feed = feeds.for_user(user, market)
        import btst
        study = _btst_study()
        out = {}
        for name, blob in (tickets or {}).items():
            t = (blob or {}).get("ticket") if isinstance(blob, dict) else None
            if not t or not t.get("open"):
                continue
            strike, kind = t.get("strike"), t.get("option_type")
            prem, expiry = t.get("now"), str(t.get("expiry") or "")
            lot = t.get("lot_size") or 0
            lots = t.get("lots") or 1
            rec = ((feed.snapshot().get("indices") or {}).get(name) or {})
            spot = rec.get("spot") or rec.get("ltp_spot")
            if not (strike and kind and prem and spot and expiry):
                continue
            try:
                y, mo, dd = (int(x) for x in expiry.split("-")[:3])
            except Exception:
                continue
            close = _dt.datetime(y, mo, dd, 15, 30, tzinfo=ist)
            t_yr = gk.years_to_expiry((close - now).total_seconds() / 60.0)
            iv = gk.implied_vol(prem, spot, strike, t_yr, kind)
            if not iv:
                out[name] = {"note": "No volatility fits this price, so the "
                                     "sensitivities are not shown.",
                             "overnight": btst.overnight(now, name, kind, expiry, None, study)}
                continue
            g_ = gk.greeks(spot, strike, t_yr, iv, kind)
            qty = (lot or 0) * lots
            out[name] = {
                "iv": round(iv * 100, 2),
                "delta": round(g_["delta"], 4),
                "gamma": round(g_["gamma"], 7),
                "theta_day": round(g_["theta"] * qty, 2) if qty else None,
                "per_100": round(g_["delta"] * 100 * qty, 2) if qty else None,
                "vega_pt": round(g_["vega"] * qty, 2) if qty else None,
                "whatif": gk.scenarios(spot, strike, t_yr, iv, kind, prem, qty),
                "days": round((close - now).total_seconds() / 86400.0, 2),
                "qty": qty,
                # What carrying it past the close would cost - shown on the
                # ticket in the last hour of the session.
                "overnight": btst.overnight(now, name, kind, expiry,
                                            g_["theta"] * qty if qty else None, study)}
        return out

    def _attach_strike_day_range(self, user, market, tickets):
        """Sets strike_day_high/strike_day_low, live, on every open ticket that
        tracks a premium - the Signal card's "Today's range" cell.

        The user, 29 Sep 2026: "the tool does not show me the given strike
        high and low ltp of the day when the signal fires" - journal.
        strike_day_range() only has this after today's close (see its own
        docstring), so this calls the live equivalent instead. Mutates each
        ticket dict in place, the same way real_entry.apply() already does a
        few lines above this in _tickets_with_odds() - the ticket is the one
        object the page renders from.
        """
        for name, blob in (tickets or {}).items():
            t = (blob or {}).get("ticket") if isinstance(blob, dict) else None
            if not t or not t.get("open") or t.get("tracked_on") != "premium":
                continue
            strike, side = t.get("strike"), t.get("option_type")
            if not (strike and side):
                continue
            high, low = self._strike_day_range_live(user, market, name, strike, side, t.get("expiry"))
            t["strike_day_high"], t["strike_day_low"] = high, low

    def _same_origin(self):
        """True when a state-changing request came from this site.

        The session cookie is SameSite=Lax, which already stops another site's
        form posting here with it. This is a second lock on the same door. A
        request with no Origin at all is a non-browser client presenting a
        real admin cookie, which is the credential, so it is let through.
        """
        origin = self.headers.get("Origin") or self.headers.get("Referer") or ""
        if not origin:
            return True
        net = urllib.parse.urlparse(origin).netloc.lower()
        allowed = {(self.headers.get("Host") or "").lower(),
                   (self.headers.get("X-Forwarded-Host") or "").lower()}
        public = urllib.parse.urlparse(config.WEB_PUBLIC_URL or "").netloc.lower()
        if public:
            allowed.add(public)
        allowed.discard("")
        return net in allowed

    def _api_admin_users(self, user):
        """Every account, for the admin tab. Admin only - checked HERE, not just
        by hiding the tab: a hidden button is not a permission."""
        if not accounts.is_admin(user):
            return self._send(json.dumps({"error": "admin only"}),
                              "application/json", code=403)
        rows = accounts.admin_view()
        try:
            import subprocess as _sp
            commit = _sp.run(["git", "rev-parse", "--short", "HEAD"],
                             cwd=os.path.dirname(os.path.abspath(__file__)),
                             capture_output=True, text=True, timeout=5).stdout.strip()
        except Exception:
            commit = ""
        server = {"commit": commit, "started": _state.get("started"),
                  "mode": _state.get("mode"), "feeds": len(feeds.active()),
                  "accounts": len(rows),
                  "sessions": sum(r["sessions"] for r in rows),
                  "signup": bool(config.WEB_ALLOW_SIGNUP),
                  # The tick engine, and every feed whose socket is not live.
                  # Neither shows anywhere else, and a dead engine is fixed
                  # only by a restart - which is the operator's call to make.
                  "tick_engine": feeds.tick_engine_problem(),
                  "streams": feeds.stream_problems(),
                  # Years the NSE holiday calendar covers - NSE's own list read
                  # live (market_calendar) and main's fallback. A year missing
                  # from both makes every holiday look like a trading day.
                  "holiday_years": sorted(set(__import__("main").NSE_HOLIDAYS_BY_YEAR)
                                          | market_calendar.years()),
                  "holiday_live_years": sorted(market_calendar.years()),
                  "nse_status": (lambda s: s and s["text"])(market_calendar.status())}
        return self._send(json.dumps({"users": rows, "server": server, "me": user,
                                      "today": accounts.today_ist().isoformat()}),
                          "application/json")

    def _do_admin_api(self, form):
        """Account management from inside the tool, for the admin only.

        Three checks, and none of them is the tab being hidden: a signed-in
        session, that session belonging to an admin, and the request coming
        from this site. Admin accounts - including the one making the request -
        cannot be expired, disabled, deleted, signed out or have their password
        reset from here, so the admin cannot lock themselves out by mistake.
        The key-based /admin page remains as the way back in regardless.
        """
        def reply(ok, message, code=200):
            return self._send(json.dumps({"ok": bool(ok), "message": message}),
                              "application/json", code=code)
        user = self._current_user()
        if not user:
            return reply(False, "Sign in first.", 401)
        if not accounts.is_admin(user):
            return reply(False, "Admin only.", 403)
        if not self._same_origin():
            return reply(False, "Refused: that request did not come from this site.", 403)
        action = (form.get("action") or "").strip()
        email = (form.get("email") or "").strip().lower()
        if action == "create":
            ok, msg = accounts.create_user(email, form.get("password") or "",
                                           expires=(form.get("expires") or "").strip() or None)
            return reply(ok, msg)
        target = accounts.get_user(email)
        if not target:
            return reply(False, "No such account.")
        if (email == user or target.get("role") == "admin") and action in (
                "expiry", "disable", "delete", "password", "signout", "unlink"):
            return reply(False, "That is an admin account. It cannot be changed from "
                                "here, so an admin cannot be locked out by accident.")
        if action == "expiry":
            ok, msg = accounts.set_expiry(email, (form.get("expires") or "").strip() or None)
        elif action == "disable":
            ok, msg = accounts.set_disabled(email, True)
        elif action == "enable":
            ok, msg = accounts.set_disabled(email, False)
        elif action == "password":
            ok, msg = accounts.set_password(email, form.get("password") or "")
        elif action == "signout":
            ok, msg = accounts.revoke_sessions(email)
        elif action == "unlink":
            user_kite.disconnect(email)
            ok, msg = True, f"Disconnected {email} from Zerodha."
        elif action == "delete":
            ok, msg = accounts.delete_user(email)
        else:
            return reply(False, "Unknown action.", 400)
        return reply(ok, msg)

    def _api_greeks_venue(self, user, market, qs):
        """The Greeks tab for a market whose venue publishes its own greeks and
        implied volatility - Bitcoin on Delta Exchange India. Nothing is
        solved here: the venue's figures are shown in the same shape the
        Indian branch builds, so the page and the bot read one thing."""
        import datetime as _dt
        names = config.instruments_in(market)
        name = (qs.get("index") or [""])[0].upper()
        if name in config.INSTRUMENTS and not config.INSTRUMENTS[name].get("enabled", True):
            return self._send(json.dumps({"index": name, "rows": [], "note": "This index is disabled.", "error": "This index is disabled."}), "application/json")
        if name not in names:
            name = names[0] if names else ""
        feed = feeds.for_user(user, market)
        try:
            provider, _state, _detail = feed._provider()
        except Exception:
            provider = None
        if provider is None or not hasattr(provider, "_chain_rows") or getattr(provider, "QUOTES_IN_COIN", True):
            return self._send(json.dumps({"index": name, "rows": [],
                                          "note": "This venue does not publish greeks; nothing is pretended."}),
                              "application/json")
        try:
            rows_all = provider._chain_rows(name)
            expiry = provider.pick_expiry(name)
        except Exception:
            rows_all, expiry = [], None
        if not rows_all or not expiry:
            return self._send(json.dumps({"index": name, "rows": [], "note": "No chain from the venue right now."}),
                              "application/json")
        spot = next((r["spot"] for r in rows_all if r.get("spot")), None)
        by = {}
        for r in rows_all:
            if r["expiry"] != expiry:
                continue
            by.setdefault(r["strike"], {})[r["kind"]] = r
        strikes = sorted(by)
        atm = min(strikes, key=lambda k: abs(k - (spot or 0))) if (strikes and spot) else None
        step = (config.INSTRUMENTS.get(name) or {}).get("strike_step") or 400
        if atm is not None:
            strikes = [k for k in strikes if abs(k - atm) <= 12 * step]
        rows, solved, quotes = [], 0, 0
        for k in strikes:
            row = {"strike": k, "atm": (k == atm)}
            for kind, tag in (("C", "ce"), ("P", "pe")):
                r = by[k].get(kind) or {}
                quotes += 1
                if r.get("iv") is not None and r.get("delta") is not None:
                    solved += 1
                    oi = r.get("oi")
                    row[tag] = {"ltp": r.get("mark"), "oi": oi, "iv": r["iv"],
                                "delta": round(r["delta"], 4),
                                "gamma": round(r["gamma"], 7) if r.get("gamma") is not None else None,
                                "theta": round(r["theta"], 2) if r.get("theta") is not None else None,
                                "vega": round(r["vega"], 2) if r.get("vega") is not None else None,
                                "gxoi": round((r.get("gamma") or 0) * (oi or 0), 4)}
                else:
                    row[tag] = {"ltp": r.get("mark"), "oi": r.get("oi"), "iv": None}
            rows.append(row)

        def _avg(vals):
            vals = [v for v in vals if v is not None]
            return round(sum(vals) / len(vals), 2) if vals else None

        atm_iv = _avg([(r.get("ce") or {}).get("iv") for r in rows if r["atm"]]
                      + [(r.get("pe") or {}).get("iv") for r in rows if r["atm"]])
        put_wing = _avg([(r.get("pe") or {}).get("iv") for r in rows if spot and r["strike"] < spot * 0.99])
        call_wing = _avg([(r.get("ce") or {}).get("iv") for r in rows if spot and r["strike"] > spot * 1.01])
        conc = []
        for r in rows:
            v = ((r.get("ce") or {}).get("gxoi") or 0) - ((r.get("pe") or {}).get("gxoi") or 0)
            if v:
                conc.append({"strike": r["strike"], "v": round(v, 4)})
        conc.sort(key=lambda c: -abs(c["v"]))
        imeta = config.INSTRUMENTS.get(name) or {}
        hour = int(imeta.get("settle_hour_utc", 12))          # Bitcoin 12:00 UTC, gold 16:00 UTC
        asset = imeta.get("delta_asset") or "BTC"
        try:
            y, mo, dd = (int(x) for x in str(expiry).split("-"))
            settle = _dt.datetime(y, mo, dd, hour, 0, tzinfo=_dt.timezone.utc)
            minutes = (settle - _dt.datetime.now(_dt.timezone.utc)).total_seconds() / 60.0
        except Exception:
            minutes = 0.0
        return self._send(json.dumps({
            "index": name, "spot": spot, "expiry": expiry, "atm": atm,
            "minutes": round(minutes), "days": round(minutes / 1440, 2),
            "t": round(max(minutes, 0) / (365.0 * 1440), 6), "rate": None,
            "atm_iv": atm_iv, "put_wing": put_wing, "call_wing": call_wing,
            "skew": (round(put_wing - call_wing, 2) if (put_wing is not None and call_wing is not None) else None),
            "solved": solved, "quotes": quotes, "concentration": conc[:8], "rows": rows,
            "source": "Delta Exchange India",
            "note": "Delta Exchange India's own greeks and mark implied volatility, straight from the venue - "
                    f"nothing is solved here. Theta is per day in dollars per 1 {asset} of underlying; one contract "
                    f"is 0.001 {asset}. Expiry is at {hour:02d}:00 UTC ({config.crypto_settle_time(name):%H:%M} IST)."}),
            "application/json")

    def _api_greeks(self, user, qs):
        """The chain restated as volatility and sensitivities.

        A premium on its own says little: 120 rupees two days from expiry and
        120 a fortnight out are not the same bet. Implied volatility is that
        price expressed as the movement it implies, which compares across
        strikes and days; the greeks say how it will change.

        Validated against the live chain before it was wired here: ATM implied
        volatility solved to 13.9 / 13.7 / 14.5% against India VIX at 12.3,
        with the downside puts bid over the upside calls on Nifty and Sensex -
        the put skew an equity index always carries.

        Crypto is refused rather than guessed at: Delta Exchange India's
        options carry their own greeks and implied volatility from the venue,
        not yet wired into this tab, and a rupee-style Black-Scholes on them
        would produce confident nonsense.
        """
        import datetime as _dt
        import greeks as gk

        market = self._current_market()
        if market != "nse_index":
            return self._api_greeks_venue(user, market, qs)

        names = config.instruments_in(market)
        name = (qs.get("index") or [""])[0].upper()
        if name in config.INSTRUMENTS and not config.INSTRUMENTS[name].get("enabled", True):
            return self._send(json.dumps({"index": name, "rows": [], "note": "This index is disabled.", "error": "This index is disabled."}), "application/json")
        if name not in names:
            name = (self._current_index(user) if hasattr(self, "_current_index")
                    else None) or (names[0] if names else "")
        feed = feeds.for_user(user, market)
        chain = feed.chain(name) if name else None
        if not chain or not chain.get("strikes"):
            return self._send(json.dumps({"index": name, "rows": [],
                                          "note": "No chain from the broker "
                                                  "right now."}),
                              "application/json")

        spot = chain.get("spot")
        expiry = str(chain.get("expiry") or "")
        try:
            y, mo, dd = (int(x) for x in expiry.split("-"))
        except Exception:
            return self._send(json.dumps({"index": name, "rows": [],
                                          "note": "No expiry on this chain."}),
                              "application/json")
        ist = _dt.timezone(_dt.timedelta(hours=5, minutes=30))
        # To the close on expiry day, not to midnight: on the day itself that
        # difference is most of what is left of the option's life.
        close = _dt.datetime(y, mo, dd, 15, 30, tzinfo=ist)
        minutes = (close - _dt.datetime.now(ist)).total_seconds() / 60.0
        t = gk.years_to_expiry(minutes)

        strikes = sorted(chain["strikes"], key=lambda s_: s_["strike"])
        atm = min((s_["strike"] for s_ in strikes),
                  key=lambda k: abs(k - (spot or 0))) if spot else None
        meta = config.INSTRUMENTS.get(name) or {}
        step = meta.get("strike_step") or 50
        if atm is not None:
            strikes = [s_ for s_ in strikes if abs(s_["strike"] - atm) <= 12 * step]

        rows, solved, quotes = [], 0, 0
        for s_ in strikes:
            k = s_["strike"]
            row = {"strike": k, "atm": (k == atm)}
            for side, tag in (("call", "ce"), ("put", "pe")):
                px = s_.get(f"{side}_ltp")
                oi = s_.get(f"{side}_oi")
                kind = "CE" if side == "call" else "PE"
                quotes += 1
                iv = gk.implied_vol(px, spot, k, t, kind)
                if iv:
                    solved += 1
                    g_ = gk.greeks(spot, k, t, iv, kind)
                    row[tag] = {"ltp": px, "oi": oi,
                                "iv": round(iv * 100, 2),
                                "delta": round(g_["delta"], 4),
                                "gamma": round(g_["gamma"], 7),
                                "theta": round(g_["theta"], 2),
                                "vega": round(g_["vega"], 2),
                                "gxoi": round(g_["gamma"] * (oi or 0), 1)}
                else:
                    row[tag] = {"ltp": px, "oi": oi, "iv": None}
            rows.append(row)

        def _avg(vals):
            vals = [v for v in vals if v is not None]
            return round(sum(vals) / len(vals), 2) if vals else None

        atm_iv = _avg([ (r.get("ce") or {}).get("iv") for r in rows if r["atm"] ]
                    + [ (r.get("pe") or {}).get("iv") for r in rows if r["atm"] ])
        put_wing = _avg([(r.get("pe") or {}).get("iv") for r in rows
                         if spot and r["strike"] < spot * 0.99])
        call_wing = _avg([(r.get("ce") or {}).get("iv") for r in rows
                          if spot and r["strike"] > spot * 1.01])
        # OI-weighted gamma by strike. Called a concentration, not dealer
        # positioning: who is short which side is not knowable from here.
        conc = []
        for r in rows:
            v = ((r.get("ce") or {}).get("gxoi") or 0) - ((r.get("pe") or {}).get("gxoi") or 0)
            if v:
                conc.append({"strike": r["strike"], "v": round(v, 1)})
        conc.sort(key=lambda c: -abs(c["v"]))

        return self._send(json.dumps({
            "index": name, "spot": spot, "expiry": expiry, "atm": atm,
            "minutes": round(minutes), "days": round(minutes / 1440, 2),
            "t": round(t, 6), "rate": gk.RATE * 100,
            "atm_iv": atm_iv, "put_wing": put_wing, "call_wing": call_wing,
            "skew": (round(put_wing - call_wing, 2)
                     if (put_wing is not None and call_wing is not None) else None),
            "solved": solved, "quotes": quotes,
            "concentration": conc[:8], "rows": rows,
            "note": "Implied volatility is solved from the last traded price: "
                    "this feed carries no bid or ask, so an illiquid strike can "
                    "hold a stale reading. Time runs to the 15:30 close on "
                    "expiry day."}), "application/json")

    def _api_customscreen(self, user):
        """What the screen builder can use: presets, your saved screens, and the
        indicators, timeframes and comparisons it accepts."""
        import screener
        if self._current_market() != "nse_index":
            return self._send(json.dumps({
                "note": "The screener runs on the Indian index member stocks - Nifty, Bank "
                        "Nifty and Sensex. A market of one instrument has nothing to screen."}),
                "application/json")
        try:
            saved = screener.saved(user)
        except Exception:
            saved = []
        return self._send(json.dumps({
            "presets": screener.PRESETS, "saved": saved,
            "indicators": [{"name": k, "label": v[0],
                            "params": [{"key": p[0], "default": p[1], "lo": p[2], "hi": p[3]} for p in v[1]]}
                           for k, v in screener.INDICATORS.items()],
            "timeframes": list(screener.TIMEFRAMES), "operators": list(screener.OPERATORS),
            "max_conditions": screener.MAX_CONDITIONS, "max_offset": screener.MAX_OFFSET}),
            "application/json")

    def _do_customscreen(self, form):
        """Run a screen over the index member stocks, or save or delete one of
        your own. The screen is data checked against fixed lists - never code."""
        def reply(ok, message, code=200, **extra):
            return self._send(json.dumps(dict({"ok": bool(ok), "message": message}, **extra)),
                              "application/json", code=code)
        user = self._current_user()
        if not user:
            return reply(False, "Sign in first.", 401)
        if not self._same_origin():
            return reply(False, "Refused: that request did not come from this site.", 403)
        if self._current_market() != "nse_index":
            return reply(False, "The screener runs on the Indian index member stocks.", 400)
        import screener
        action = (form.get("action") or "").strip()
        strategy = None
        if action in ("run", "save"):
            try:
                strategy = json.loads(form.get("strategy") or "")
            except ValueError:
                return reply(False, "That screen could not be read.", 400)
        try:
            if action == "run":
                hist = feeds.for_user(user, "nse_index").constituent_history("day", days=400)
                out = screener.run(hist, strategy, screener.members())
                return reply(True, f"{len(out['matches'])} of {out['checked']} stocks match.",
                             result=out, at=now_ist().strftime("%H:%M"))
            if action == "save":
                s = screener.save(user, strategy)
                return reply(True, f"Saved \u201c{s['name']}\u201d.", saved=screener.saved(user), name=s["name"])
            if action == "delete":
                screener.delete(user, form.get("name") or "")
                return reply(True, "Deleted.", saved=screener.saved(user))
        except ValueError as exc:
            return reply(False, str(exc), 400)
        except RuntimeError as exc:
            text = str(exc)
            # Zerodha clears every token early each morning. Its own wording for
            # that ("TokenException: Incorrect api_key or access_token") reads
            # like a fault in the tool; the fix is a reconnect, so say that.
            if ("TokenException" in text or "access_token" in text
                    or "no Zerodha token" in text):
                return reply(False, "Your Zerodha connection has expired for the day - Zerodha "
                                    "clears it every morning. Reconnect on the Zerodha page, then "
                                    "run the screen again.", 503, reconnect=True)
            return reply(False, f"The stock data could not be read: {text[:160]}", 503)
        except Exception:
            return reply(False, "The screen could not be run just now.", 500)
        return reply(False, "Unknown action.", 400)

    def _api_journal(self, user, qs):
        """The trading journal: your own trades and the tool's tickets by day,
        the statistics, the day notes, and the comparison with the backtest
        that the Review page used to make."""
        import journal
        import review_page
        market = self._current_market()
        if not market:
            return self._send(json.dumps({"error": "Pick a market first."}),
                              "application/json", code=400)
        source = (qs.get("source") or ["all"])[0]
        if source not in ("all", "mine", "tool", "ai", "live"):
            source = "all"
        try:
            lines = journal.entries(user, market, source)
            summary = journal.summarize(lines)
            notes = journal.load(user, market)["notes"]
        except Exception:
            return self._send(json.dumps({"error": "The journal could not be read just now."}),
                              "application/json", code=500)
        review = None
        try:
            data = review_page.build(user, market)
            bench = None if config.MARKETS[market]["always_open"] else review_page.BENCHMARK
            kind, text = review_page._verdict(data["all"], (bench or {}).get("all"))
            review = {"all": data["all"], "bench": bench, "min_sample": review_page.MIN_SAMPLE,
                      "verdict": {"kind": kind, "text": text},
                      "groups": {title: [[str(k), v] for k, v in rows]
                                 for title, rows in data["groups"].items()}}
        except Exception:
            review = None
        insts = journal.instruments(market)
        return self._send(json.dumps({
            "market": market, "currency": config.MARKETS[market].get("currency", "INR"),
            "source": source, "entries": lines, "days": summary["days"],
            "stats": summary["stats"], "risk": summary.get("risk"), "notes": notes, "instruments": insts,
            "lot_sizes": {k: (config.INSTRUMENTS.get(k) or {}).get("lot_size") for k in insts},
            "today": journal.today_ist().isoformat(), "review": review}, default=str),
            "application/json")

    # ------------------------------------------------------------ watchlist
    _WATCH_CACHE = {}

    def _api_watchlist(self, user):
        """Your watchlist with a live price on each contract. Cached three seconds
        per account and market: the page polls every five, and the prices are one
        broker call however many contracts are on the list."""
        import watchlist
        market = self._current_market()
        if not market:
            return self._send(json.dumps({"items": [], "error": "Pick a market first."}),
                              "application/json")
        items = watchlist.load(user, market)
        ids = [x["id"] for x in items]
        key = (user, market)
        hit = self._WATCH_CACHE.get(key)
        if hit and time.time() - hit[0] < 3 and hit[1] == ids:
            q = hit[2]
        else:
            q = {}
            if items:
                provider, state, detail = feeds.for_user(user, market)._provider()
                if provider is None:
                    q = {i: {"error": detail or "Not connected to the broker."} for i in ids}
                else:
                    try:
                        q = watchlist.quotes(provider, items, market)
                    except Exception as exc:
                        q = {i: {"error": f"Prices could not be read: {type(exc).__name__}"} for i in ids}
            self._WATCH_CACHE[key] = (time.time(), ids, q)
        cur = config.MARKETS.get(market, {}).get("currency", "INR")
        return self._send(json.dumps({"items": [dict(x, quote=q.get(x["id"]) or {}) for x in items],
                                      "market": market, "currency": cur,
                                      "max": watchlist.MAX_ITEMS}), "application/json")

    def _do_watchlist(self, form):
        """Add a contract to your watchlist or take one off. Your own list only:
        the account comes from the session, never from the request."""
        def reply(ok, message, code=200, **extra):
            return self._send(json.dumps(dict({"ok": bool(ok), "message": message}, **extra)),
                              "application/json", code=code)
        user = self._current_user()
        if not user:
            return reply(False, "Sign in first.", 401)
        if not self._same_origin():
            return reply(False, "Refused: that request did not come from this site.", 403)
        market = self._current_market()
        if not market:
            return reply(False, "Pick a market first.", 400)
        import watchlist
        action = (form.get("action") or "").strip()
        try:
            if action == "add":
                iid, added = watchlist.add(user, market, form.get("index"), form.get("expiry"),
                                           form.get("strike"), form.get("side"), form.get("price"))
                self._WATCH_CACHE.pop((user, market), None)
                return reply(True, "Added to your watchlist." if added else "Already on your watchlist.",
                             id=iid)
            if action == "remove":
                ok = watchlist.remove(user, market, (form.get("id") or "").strip())
                self._WATCH_CACHE.pop((user, market), None)
                return reply(ok, "Removed." if ok else "That contract was not on your watchlist.")
        except ValueError as exc:
            return reply(False, str(exc), 400)
        return reply(False, "Unknown action.", 400)

    # ------------------------------------------------------------ market bot
    def _api_marketbot(self, user):
        """Whether the Market Bot can answer right now."""
        import market_bot
        if not user:
            return self._send(json.dumps({"available": False, "reason": "Sign in first."}),
                              "application/json")
        has_key = market_bot.key_present()
        reason = None
        if not has_key:
            reason = ("No Anthropic API key found. Add ANTHROPIC_API_KEY to "
                      + os.path.join(config.home_config_dir(), ".env")
                      + " on this machine, then reload this page - the tool notices "
                      "without a restart.")
        market = self._current_market()
        feed = feeds.for_user(user, market) if market else None
        w = getattr(feed, "watch", None)
        watch = w.public(full=True) if w is not None else None
        return self._send(json.dumps({"available": has_key, "reason": reason, "watch": watch}),
                          "application/json")

    def _do_marketbot(self, form):
        """Ask the Market Bot about the selected market, the signal, or an open
        ticket. Never places, changes or cancels anything."""
        def reply(ok, message="", code=200, **extra):
            return self._send(json.dumps(dict({"ok": bool(ok), "message": message}, **extra)),
                              "application/json", code=code)
        user = self._current_user()
        if not user:
            return reply(False, "Sign in first.", 401)
        if not self._same_origin():
            return reply(False, "Refused: that request did not come from this site.", 403)
        market = self._current_market()
        if not market:
            return reply(False, "Pick a market first.", 400)
        import market_bot
        if (form.get("action") or "") == "watch":
            w = getattr(feeds.for_user(user, market), "watch", None)
            if w is None:
                return reply(False, "Automatic updates need a signed-in account.", 400)
            on = (form.get("on") or "") in ("1", "true", "on")
            if on and not market_bot.key_present():
                return reply(False, "No Anthropic API key is configured for this tool.", 503)
            try:
                w.set_on(on)
            except OSError:
                return reply(False, "Could not save that setting on this machine.", 500)
            return reply(True, "Automatic updates are on." if on else "Automatic updates are off.",
                         watch=w.public(full=True))
        if not market_bot.key_present():
            return reply(False, "No Anthropic API key is configured for this tool.", 503)
        ok, msg = market_bot.allow(user)
        if not ok:
            return reply(False, msg, 429)
        index = (form.get("index") or "").strip().upper()
        if index not in config.instruments_in(market):
            return reply(False, "Pick an index in this market first.", 400)
        feed = feeds.for_user(user, market)
        snap = feed.snapshot()
        try:
            context = market_bot.build_context(snap, market, index, user=user)
        except Exception as exc:
            return reply(False, f"Could not build the market snapshot: {type(exc).__name__}", 500)
        history = market_bot.clean_history(form.get("history"))
        import bot_data
        try:
            answer, meta = market_bot.ask(form.get("question"), history, context,
                                          tools_ctx=bot_data.Ctx(user, market, index))
        except market_bot.BotError as exc:
            return reply(False, str(exc), exc.code)
        except Exception as exc:
            return reply(False, f"Unexpected error: {type(exc).__name__}", 500)
        return reply(True, answer=answer, meta=meta)

    def _api_ai(self, user):
        """The AI desk in this market: its switch, open paper tickets, decisions,
        record and limits."""
        market = self._current_market()
        if not user or not market:
            return self._send(json.dumps({"error": "Sign in and pick a market first."}), "application/json")
        feed = feeds.for_user(user, market)
        ai = getattr(feed, "ai", None)
        if ai is None:
            return self._send(json.dumps({"error": "The AI desk needs a signed-in account."}), "application/json")
        payload = ai.public()
        live = getattr(feed, "live", None)
        if live is not None:
            # The second switch per index: whether AI tickets here also place
            # real orders - at Zerodha on the indices, on Delta Exchange for Bitcoin.
            pub = live.public()
            payload["live_ai"] = pub["enabled_ai"]
            payload["live_positions"] = [p for p in pub["positions"] if p.get("source") == "ai"]
            payload["live_notes"] = pub["notes"]
            # Which venue the live positions are at: the page words their state by it
            # (Delta's stop can be missing per position - see liveStateText).
            payload["live_venue"] = pub.get("venue", "Zerodha")
        return self._send(json.dumps(payload, default=str), "application/json")

    def _do_ai(self, form):
        """Switch the AI desk on or off for this market. Paper only either way."""
        def reply(ok, message="", code=200, **extra):
            return self._send(json.dumps(dict({"ok": bool(ok), "message": message}, **extra), default=str),
                              "application/json", code=code)
        user = self._current_user()
        if not user:
            return reply(False, "Sign in first.", 401)
        if not self._same_origin():
            return reply(False, "Refused: that request did not come from this site.", 403)
        market = self._current_market()
        if not market:
            return reply(False, "Pick a market first.", 400)
        ai = getattr(feeds.for_user(user, market), "ai", None)
        if ai is None:
            return reply(False, "The AI desk needs a signed-in account.", 400)
        if "lots" in form and "on" not in form:
            # The desk's own lots for this market - or blank to follow the
            # rule tickets' setting again. Open AI tickets keep their lots.
            try:
                lots = ai.set_lots(form.get("lots"))
            except (TypeError, ValueError):
                return reply(False, "That is not a number of lots.", 400)
            except OSError:
                return reply(False, "Could not save that setting on this machine.", 500)
            return reply(True, f"AI tickets in this market are now for {lots:g} lot{'s' if lots != 1 else ''}.",
                         ai=ai.public())
        import market_bot
        on = (form.get("on") or "") in ("1", "true", "on")
        index = (form.get("index") or "").strip().upper()
        if index not in config.instruments_in(market):
            return reply(False, "Pick an index in this market first.", 400)
        if on and not market_bot.key_present():
            return reply(False, "No Anthropic API key is configured for this tool.", 503)
        try:
            ai.set_on(on, index)
        except OSError:
            return reply(False, "Could not save that setting on this machine.", 500)
        msg = (f"The AI desk for {index} is on - paper only." if on
               else f"The AI desk for {index} is off. An open AI ticket there still runs to its target, its "
                    f"stop or the close.")
        return reply(True, msg, ai=ai.public())

    def _do_live(self, form):
        """Switch real Zerodha orders on or off for one Indian index, for this
        account only - or, with index=ALL, every index and every kind of
        ticket on this market at once (the Dashboard's single "turn on live
        trades" button). Switching off never touches a position already open."""
        def reply(ok, message="", code=200, **extra):
            return self._send(json.dumps(dict({"ok": bool(ok), "message": message}, **extra)),
                              "application/json", code=code)
        user = self._current_user()
        if not user:
            return reply(False, "Sign in first.", 401)
        if not self._same_origin():
            return reply(False, "Refused: that request did not come from this site.", 403)
        market = self._current_market()
        if market not in ("nse_index", "crypto"):
            return reply(False, "Live orders are only for Nifty, Bank Nifty, Sensex, Midcap Select and Bitcoin.", 400)
        if market == "nse_index" and _state["mode"] == "free":
            return reply(False, "Live orders need Zerodha mode, not the free data mode.", 400)
        index = (form.get("index") or "").strip().upper()
        exness = (config.MARKETS.get(market) or {}).get("market_provider") == "exness"
        if market == "nse_index":
            import live_orders
            allowed = live_orders.INDICES
        elif exness:
            import exness_orders
            allowed = exness_orders.INDICES
        else:
            import delta_orders
            allowed = delta_orders.INDICES
        if index != "ALL" and index not in allowed:
            return reply(False, ("Live orders on Exness are for Bitcoin and gold." if exness else
                                 "Live orders are only for Nifty, Bank Nifty, Sensex and Midcap Select on Zerodha, and Bitcoin "
                                 "on Delta Exchange India."), 400)
        ex = getattr(feeds.for_user(user, market), "live", None)
        if ex is None:
            return reply(False, "Live orders are not available for this account.", 400)
        on = (form.get("on") or "") in ("1", "true", "on")
        if market == "nse_index" and on:
            active = set(config.instruments_in(market))
            allowed = [i for i in allowed if i in active]
            if not allowed or (index != "ALL" and index not in allowed):
                return reply(False, "This index is disabled.", 400)
        source = (form.get("source") or "rule").strip().lower()
        if source not in ("rule", "ai"):
            return reply(False, "Unknown kind of ticket.", 400)
        account_id = None
        if on and exness:
            # Which of the user's own Exness accounts takes the orders - asked every time it is
            # switched on. A REAL account needs its own explicit confirmation.
            import user_exness
            account_id = (form.get("account") or "").strip()
            acct = user_exness.account(user, account_id) if account_id else None
            if not user_exness.stored(user):
                return reply(False, "Connect your Exness account first (the Exness page) - orders go through "
                                    "your own account.", 400, connect_url="/connect-exness")
            if acct is None:
                return reply(False, "Choose which of your Exness accounts takes the orders - demo or real.", 400)
            if acct.get("kind") != "demo" and (form.get("confirm_real") or "") != "1":
                return reply(False, "Confirm that real money is used on your REAL Exness account.", 400)
        if on and not exness:
            if market == "nse_index" and not user_kite.token_for(user):
                return reply(False, "Connect Zerodha for today first - orders go through your own login.", 400)
            if market == "crypto":
                import user_delta
                if not user_delta.keys_for(user):
                    return reply(False, "Add your Delta Exchange keys first (the Delta Exchange page) - orders go "
                                        "through your own account.", 400)
        if index == "ALL":
            # Every index in this market, rule tickets and the AI desk alike, in
            # one call. Defensive per (index, source) pair - one failure must not
            # stop the rest of the market from being switched, the same reason
            # TicketBook.clear_all() is defensive per ticket.
            failed = []
            for idx in allowed:
                for src in ("rule", "ai"):
                    try:
                        if exness:
                            ex.set_enabled(idx, on, src, account_id=account_id)
                        else:
                            ex.set_enabled(idx, on, src)
                    except (ValueError, OSError) as exc:
                        failed.append(f"{idx} ({src}): {exc or 'could not save'}")
            if failed:
                return reply(False, "Some could not be changed: " + "; ".join(failed), 500, live=ex.public())
            return reply(True, f"Live orders for every index and every kind of ticket on this market "
                              f"are {'ON' if on else 'OFF'}.", live=ex.public())
        try:
            if exness:
                ex.set_enabled(index, on, source, account_id=account_id)
            else:
                ex.set_enabled(index, on, source)
        except (ValueError, OSError) as exc:
            return reply(False, str(exc) or "Could not save that setting.", 500)
        what = f"AI trades on {index}" if source == "ai" else index
        return reply(True, f"Live orders for {what} are {'ON' if on else 'OFF'}.", live=ex.public())

    def _do_journal(self, form):
        """Add, change or delete one of your own journal trades, or save a day's
        note. Only ever your own journal: the account comes from the session."""
        def reply(ok, message, code=200, **extra):
            return self._send(json.dumps(dict({"ok": bool(ok), "message": message}, **extra)),
                              "application/json", code=code)
        user = self._current_user()
        if not user:
            return reply(False, "Sign in first.", 401)
        if not self._same_origin():
            return reply(False, "Refused: that request did not come from this site.", 403)
        market = self._current_market()
        if not market:
            return reply(False, "Pick a market first.", 400)
        import journal
        action = (form.get("action") or "").strip()
        try:
            if action == "add":
                return reply(True, "Added to your journal.", id=journal.add_trade(user, market, form))
            if action == "update":
                journal.update_trade(user, market, (form.get("id") or "").strip(), form)
                return reply(True, "Trade updated.")
            if action == "delete":
                journal.delete_trade(user, market, (form.get("id") or "").strip())
                return reply(True, "Trade deleted.")
            if action == "note":
                journal.set_note(user, market, (form.get("date") or "").strip(), form.get("text") or "")
                return reply(True, "Note saved.")
        except ValueError as exc:
            return reply(False, str(exc), 400)
        except Exception:
            return reply(False, "The journal could not be saved just now.", 500)
        return reply(False, "Unknown action.", 400)

    def _api_gann(self, user, qs):
        """Gann Square of Nine levels around the live spot and the volume
        oscillator, for one index of this market - both markets, since the
        maths needs only a price. A calculator the user asked for; the study
        that tested it as a filter is quoted in the payload."""
        import gann
        market = self._current_market()
        names = config.instruments_in(market) if market else []
        k = ((qs.get("index") or [""])[0] or "").strip().upper() or (names[0] if names else "")
        if k not in names:
            return self._send(json.dumps({"error": "Pick an index in this market first."}),
                              "application/json", code=400)
        feed = feeds.for_user(user, market)
        snap = feed.snapshot()
        spot = ((snap.get("indices") or {}).get(k) or {}).get("spot")
        if spot is None:
            spot = (getattr(feed, "spots", None) or {}).get(k)
        try:
            df, _rec = feed.candles(k)
        except Exception:
            df = None
        out = gann.report(k, spot, df)
        try:
            tf = feed.taker_flow(k)
        except Exception:
            tf = None
        if tf:
            out["taker_flow"] = tf              # Bitcoin's taker flow rides with its volume oscillator
        return self._send(json.dumps(out, default=str), "application/json")

    def _api_analytics(self, user, qs):
        """The analyst's numbers: volatility, levels, internals, strength,
        seasonality.

        Every block carries the sample it was computed from. A statistic
        without its n is a claim, not a measurement, and this file has already
        shipped one verdict drawn from an empty dataset.

        All of it is NSE-sourced - India VIX, index candles, the constituent
        list - so the crypto session gets an honest refusal rather than
        another market's numbers.
        """
        import math
        market = self._current_market()
        if market != "nse_index":
            return self._send(json.dumps({
                "market": market,
                "note": "These are Indian-market analytics - India VIX, the "
                        "index candles and the constituent list. None of it "
                        "exists for this market, so none of it is shown."}),
                "application/json")

        feed = feeds.for_user(user, market)
        out = {"market": market}
        try:
            provider, state, _ = feed._provider()
        except Exception:
            provider = None
        if provider is None:
            return self._send(json.dumps({"error": "no data provider right now"}),
                              "application/json")

        def series(key, interval, days):
            try:
                return provider.get_ohlc(key, interval=interval, lookback_days=days)
            except Exception:
                return None

        # ---------------------------------------------------------- volatility
        try:
            px = series("NIFTY", "1d", 400)
            vix = provider.candles_for_token(264969, "day", days=400)
            closes = [float(x) for x in px["Close"].tolist()]
            rets = [math.log(closes[i] / closes[i-1]) for i in range(1, len(closes))]
            def rvol(n):
                w = rets[-n:]
                if len(w) < 5: return None
                m = sum(w) / len(w)
                sd = (sum((x - m) ** 2 for x in w) / (len(w) - 1)) ** .5
                return round(sd * (252 ** .5) * 100, 2)
            ivnow = round(float(vix["close"].iloc[-1]), 2)
            year = [float(x) for x in vix["close"].tolist()][-252:]
            pctile = round(sum(1 for v in year if v < ivnow) / len(year) * 100, 1)
            spot = closes[-1]
            moves = {}
            for label, d in (("day", 1), ("week", 5), ("month", 21)):
                em = spot * (ivnow / 100) * ((d / 252) ** .5)
                moves[label] = {"pts": round(em), "lo": round(spot - em, 2),
                                "hi": round(spot + em, 2)}
            # How often the day's move stayed inside what implied vol priced.
            # Both sides aligned on plain dates: a half-normalised join gave
            # NaN and read as 0%, which is impossible and was my error.
            import pandas as _pd
            pxd = px.copy()
            pxd.index = _pd.to_datetime(px.index).tz_localize(None).normalize()
            vx = vix.copy()
            vx["d"] = _pd.to_datetime(vx["ts"]).dt.tz_localize(None).dt.normalize()
            vs = vx.set_index("d")["close"].reindex(pxd.index).ffill().shift(1)
            exp1 = pxd["Close"].shift(1) * (vs / 100) * (1 / 252) ** .5
            act = (pxd["Close"] - pxd["Close"].shift(1)).abs()
            both = _pd.concat([act, exp1], axis=1).dropna()
            both.columns = ["a", "e"]
            inside = (both["a"] <= both["e"])
            rv20 = rvol(20)
            out["vol"] = {
                "vix": ivnow, "pctile": pctile,
                "rv10": rvol(10), "rv20": rv20, "rv60": rvol(60), "rv250": rvol(250),
                "premium": round(ivnow - rv20, 2) if rv20 else None,
                "spot": round(spot, 2), "moves": moves,
                "inside": round(float(inside.mean()) * 100),
                "inside_n": int(len(inside)),
                "inside_60": round(float(inside.tail(60).mean()) * 100),
                "vix_lo": round(min(year), 2), "vix_hi": round(max(year), 2)}
        except Exception as exc:
            out["vol"] = {"error": str(exc)[:140]}

        # --------------------------------------------------------------- cone
        # Realised volatility at several horizons against its OWN year, so
        # "quiet" and "wild" are judged against this index's history rather
        # than a number someone remembers. Short windows swing; long ones
        # anchor, which is why every horizon is shown instead of one.
        try:
            import statistics as _st
            cl = [float(x) for x in px["Close"].tolist()]
            lr = [math.log(cl[i] / cl[i-1]) for i in range(1, len(cl))]
            cone = []
            for w in (5, 10, 20, 30, 60, 90):
                if len(lr) < w + 5:
                    continue
                vals = []
                for i in range(w, len(lr) + 1):
                    win = lr[i-w:i]
                    m = sum(win) / w
                    sd = (sum((x - m) ** 2 for x in win) / (w - 1)) ** .5
                    vals.append(sd * (252 ** .5) * 100)
                now = vals[-1]
                srt = sorted(vals)
                def pc(q):
                    return srt[min(len(srt) - 1, int(q * (len(srt) - 1)))]
                cone.append({
                    "window": w, "now": round(now, 2),
                    "min": round(srt[0], 2), "p25": round(pc(.25), 2),
                    "median": round(pc(.5), 2), "p75": round(pc(.75), 2),
                    "max": round(srt[-1], 2),
                    "rank": round(sum(1 for v in vals if v < now) / len(vals) * 100),
                    "n": len(vals)})
            out["cone"] = {"rows": cone, "iv": out.get("vol", {}).get("vix"),
                           "sessions": len(cl)}
        except Exception as exc:
            out["cone"] = {"error": str(exc)[:140]}

        # -------------------------------------------------------------- levels
        levels = []
        from indicators import fib_retracements
        for key in config.instruments_in(market):
            try:
                d = series(key, "1d", 60)
                if d is None or len(d) < 15: continue
                # During the session the broker's daily candles end with TODAY's, still forming: pivots built on it
                # would move all day and are not "the previous session's". Use the last finished one.
                ist_now = dt.datetime.now(dt.timezone(dt.timedelta(hours=5, minutes=30)))
                live_px = float(d["Close"].iloc[-1])
                if (d.index[-1].date() == ist_now.date()
                        and (ist_now.hour, ist_now.minute) < (15, 30)):
                    d = d.iloc[:-1]
                H, L, C = (float(d["High"].iloc[-1]), float(d["Low"].iloc[-1]),
                           float(d["Close"].iloc[-1]))
                pivot = (H + L + C) / 3
                trs = []
                for i in range(1, len(d)):
                    hi, lo = float(d["High"].iloc[i]), float(d["Low"].iloc[i])
                    pc = float(d["Close"].iloc[i-1])
                    trs.append(max(hi - lo, abs(hi - pc), abs(lo - pc)))
                atr = sum(trs[-14:]) / 14
                row = {"index": key, "close": round(C, 2),
                       "prev_high": round(H, 2), "prev_low": round(L, 2),
                       "range": round(H - L, 2),
                       "pivot": round(pivot, 2),
                       "r1": round(2*pivot - L, 2), "s1": round(2*pivot - H, 2),
                       "r2": round(pivot + (H - L), 2), "s2": round(pivot - (H - L), 2),
                       "atr": round(atr), "atr_lo": round(C - atr, 2),
                       "atr_hi": round(C + atr, 2), "session": str(d.index[-1].date()),
                       **{f"fib{k}": v for k, v in fib_retracements(H, L).items()}}
                m = series(key, "5m", 5)
                # the price now, for the table's "Now" column: the latest 5-minute close, else the daily one
                row["now"] = round(float(m["Close"].iloc[-1]) if m is not None and len(m) else live_px, 2)
                # the Central Pivot Range from the same finished sessions (cpr.py - the user, 21 Oct 2026)
                try:
                    import cpr as _cpr
                    c_ = _cpr.levels([(ix.date(), h_, l_, c__) for ix, h_, l_, c__ in
                                      zip(d.index, d["High"], d["Low"], d["Close"])], now=row["now"])
                    if c_:
                        row.update({"cpr_bc": c_["bc"], "cpr_tc": c_["tc"], "cpr_width": c_["width"],
                                    "cpr_kind": c_["kind"], "cpr_where": c_["where"]})
                except Exception:
                    pass
                if m is not None and len(m) > 3:
                    day = m.index[-1].date()
                    sess = m[[ix.date() == day for ix in m.index]]
                    if len(sess) >= 3:
                        orb = sess.iloc[:3]
                        oh, ol = float(orb["High"].max()), float(orb["Low"].min())
                        cl = float(sess["Close"].iloc[-1])
                        row.update({"or_hi": round(oh, 2), "or_lo": round(ol, 2),
                                    "or_close": "above" if cl > oh else
                                                "below" if cl < ol else "inside"})
                levels.append(row)
            except Exception:
                continue
        out["levels"] = levels

        # ------------------------------------- internals + relative strength
        try:
            hist = feed.constituent_history("day", days=400)
            closes = {s_: [float(x) for x in d["close"].tolist()]
                      for s_, d in hist.items() if len(d) > 60}
            n = min(len(v) for v in closes.values())
            trimmed = {k: v[-n:] for k, v in closes.items()}
            def ma(v, w): return sum(v[-w:]) / w
            a20 = sum(1 for v in trimmed.values() if v[-1] > ma(v, 20))
            a50 = sum(1 for v in trimmed.values() if v[-1] > ma(v, 50))
            adv = sum(1 for v in trimmed.values() if v[-1] > v[-2])
            dec = sum(1 for v in trimmed.values() if v[-1] < v[-2])
            hi = sum(1 for v in trimmed.values() if v[-1] >= max(v))
            lo = sum(1 for v in trimmed.values() if v[-1] <= min(v))
            adline = []
            run = 0
            for i in range(max(1, n - 20), n):
                up = sum(1 for v in trimmed.values() if v[i] > v[i-1])
                dn = sum(1 for v in trimmed.values() if v[i] < v[i-1])
                run += up - dn
                adline.append(run)
            total = len(trimmed)
            out["internals"] = {
                "n": total, "lookback": n,
                "above20": round(a20 / total * 100, 1),
                "above50": round(a50 / total * 100, 1),
                "adv": adv, "dec": dec, "at_high": hi, "at_low": lo,
                "adline": adline}
            rs = sorted(((k, (v[-1] / v[-21] - 1) * 100) for k, v in trimmed.items()
                         if len(v) > 21), key=lambda kv: -kv[1])
            out["strength"] = {
                "window": 20,
                "leaders": [{"sym": k, "pct": round(v, 2)} for k, v in rs[:8]],
                "laggards": [{"sym": k, "pct": round(v, 2)} for k, v in rs[-8:]]}
        except Exception as exc:
            out["internals"] = {"error": str(exc)[:140]}

        # --------------------------------------------------------- seasonality
        try:
            d = series("NIFTY", "1d", 400)
            rows, gaps = {}, []
            prev_close = None
            for ix, r in zip(d.index, d.itertuples()):
                if prev_close:
                    rows.setdefault(ix.weekday(), []).append(
                        (float(r.Close) / prev_close - 1) * 100)
                    gaps.append((float(r.Open) / prev_close - 1) * 100)
                prev_close = float(r.Close)
            names = {0: "Monday", 1: "Tuesday", 2: "Wednesday", 3: "Thursday", 4: "Friday"}
            dow = []
            for k in sorted(rows):
                if k not in names: continue
                v = rows[k]
                m = sum(v) / len(v)
                sd = (sum((x - m) ** 2 for x in v) / max(1, len(v) - 1)) ** .5
                dow.append({"day": names[k], "avg": round(m, 3), "sd": round(sd, 2),
                            "n": len(v), "up": round(sum(1 for x in v if x > 0) / len(v) * 100)})
            out["season"] = {
                "dow": dow, "n": len(gaps),
                "gap_up": sum(1 for g in gaps if g > 0.1),
                "gap_flat": sum(1 for g in gaps if abs(g) <= 0.1),
                "gap_down": sum(1 for g in gaps if g < -0.1),
                "gap_avg": round(sum(abs(g) for g in gaps) / len(gaps), 2)}
        except Exception as exc:
            out["season"] = {"error": str(exc)[:140]}

        return self._send(json.dumps(out), "application/json")

    def _api_spikes(self, user, qs):
        """What moved hardest in the last five and ten minutes of the session.

        Volume is compared with that symbol's OWN typical five-minute volume
        that session, never with other symbols: a bank trading ten times a
        smallcap's shares is not a spike, it is a bank.

        TradeFinder calls this screen "Insider Strategy". It is nothing of the
        kind - it is short-window momentum - and naming it that here would
        imply information this tool does not have. It is called what it
        measures.

        When the market is shut this is the LAST session that traded, and the
        payload names the day rather than letting a stale screen pass for a
        live one.
        """
        market = self._current_market()
        feed = feeds.for_user(user, market)
        if market != "nse_index":
            return self._send(json.dumps(dict(feed.crypto_moves(
                (config.instruments_in(market) or ["BTC"])[0]),
                scope="the instrument itself", kind="crypto", live=True)),
                "application/json")
        try:
            hist = feed.constituent_history("5minute", days=5, background=True)
        except Exception as exc:
            return self._send(json.dumps({"rows": [], "covered": 0,
                                          "error": str(exc)[:200]}),
                              "application/json")
        import stock_views
        status = stock_views.momentum_status(feed, hist, dt.datetime.now(stock_views.IST))
        if not hist:
            return self._send(json.dumps({"rows": [], "covered": 0,
                                          "pending": True, "status": status,
                                          "note": "Five-minute history unavailable."}),
                              "application/json")
        rows, session = [], ""
        for sym, df in hist.items():
            d = df.sort_values("ts")
            if not len(d):
                continue
            day = str(d["ts"].iloc[-1])[:10]
            session = max(session, day)
            d = d[d["ts"].astype(str).str[:10] == day]
            if len(d) < 25:
                continue
            c, v = d["close"], d["volume"]
            av = float(v.iloc[:-2].tail(20).mean() or 0)
            if not av:
                continue
            last = float(c.iloc[-1])
            rows.append({
                "bar_start": str(d["ts"].iloc[-1])[:16],
                "sym": sym, "close": round(last, 2),
                "m5": round((last / float(c.iloc[-2]) - 1) * 100, 2),
                "m10": round((last / float(c.iloc[-3]) - 1) * 100, 2),
                "v5": round(float(v.iloc[-1]) / av, 2),
                "v10": round(float(v.iloc[-2:].sum()) / (2 * av), 2)})
        return self._send(json.dumps({
            "rows": rows, "covered": len(rows), "session": session, "live": False,
            "status": status, "pending": feed.stock_refresh.running,
            "scope": "index constituents (Nifty, Bank Nifty, Sensex)",
            "note": "Volume is against each symbol's own average five-minute "
                    "volume this session."}), "application/json")

    def _api_btcseller(self, user):
        """The paper BTC option seller's state - read-only, the same for every
        account (btc_seller.py). Empty-but-valid when it is not running."""
        book = btc_seller.BOOK
        body = book.public() if book is not None else {"enabled": False, "paper": True}
        return self._send(json.dumps(body, default=str), "application/json")

    def _api_oiclock(self, user, qs):
        """Open interest added or closed across a window of the session.

        Read from the recorder's own files, so it can look at any minute of
        any day it has kept - which is what the live chain endpoint cannot do,
        since that one only knows what it has seen since it started.

        The figure is the change WITHIN the window asked for. It is not "OI
        added today": OI is a level that falls as well as rises, so a morning
        build and an afternoon unwind are both real and do not cancel into
        the day's net.
        """
        # The recorder keeps Nifty, Bank Nifty and Sensex. Asked from any
        # other market this defaulted to NIFTY and served Indian open interest
        # to a crypto session - the same leak fixed elsewhere on 12 Sep.
        if self._current_market() != "nse_index":
            return self._send(json.dumps({
                "rows": [], "days": [], "unsupported": True,
                "note": "The option recorder keeps Nifty, Bank Nifty and "
                        "Sensex. There is no recorded open interest for this "
                        "market, so there is nothing to show."}),
                "application/json")
        import glob as _glob, csv as _csv, gzip as _gzip, os as _os
        d = _os.path.join(_os.path.expanduser("~"), "trading-tool-logs",
                          "option_history")
        files = sorted(_glob.glob(_os.path.join(d, "*.csv.gz")))
        if not files:
            return self._send(json.dumps({"rows": [], "days": [],
                                          "note": "The option recorder has not "
                                                  "written a day yet."}),
                              "application/json")
        days = [_os.path.basename(f)[:10] for f in files]
        day = (qs.get("day") or [days[-1]])[0]
        if day not in days:
            day = days[-1]
        index = (qs.get("index") or ["NIFTY"])[0].upper()
        frm = (qs.get("from") or ["09:15"])[0]
        to = (qs.get("to") or ["15:39"])[0]
        path = _os.path.join(d, f"{day}.csv.gz")

        want_exp = (qs.get("expiry") or [""])[0]
        # Which expiries this day holds, before anything is summed. Two
        # expiries share every strike, so a ladder that does not pin one
        # counts both contracts under the same key and the total is nonsense.
        expiries = set()
        try:
            with _gzip.open(path, "rt", newline="") as fh:
                for r in _csv.DictReader(fh):
                    if r.get("index") == index and r.get("kind") == "OPT" and r.get("expiry"):
                        expiries.add(r["expiry"])
        except OSError as exc:
            return self._send(json.dumps({"rows": [], "days": days,
                                          "error": str(exc)[:160]}),
                              "application/json")
        exp_sorted = sorted(expiries)
        use_exp = want_exp if want_exp in expiries else (exp_sorted[0] if exp_sorted else "")

        first, last, spot = {}, {}, None
        try:
            with _gzip.open(path, "rt", newline="") as fh:
                for r in _csv.DictReader(fh):
                    if r.get("index") != index:
                        continue
                    hm = (r.get("ts") or "")[11:16]
                    if r.get("kind") == "IDX" and frm <= hm <= to:
                        try: spot = float(r["close"])
                        except (TypeError, ValueError): pass
                        continue
                    if r.get("kind") != "OPT" or (r.get("expiry") or "") != use_exp:
                        continue
                    if not (frm <= hm <= to):
                        continue
                    try:
                        oi = float(r["oi"]); strike = float(r["strike"])
                    except (TypeError, ValueError):
                        continue
                    k = (strike, r.get("opt"))
                    if k not in first:
                        first[k] = oi
                    last[k] = oi
        except OSError as exc:
            return self._send(json.dumps({"rows": [], "days": days,
                                          "error": str(exc)[:160]}),
                              "application/json")

        exp_list = exp_sorted
        by = {}
        for (strike, opt), f0 in first.items():
            by.setdefault(strike, {})[opt] = round(last[(strike, opt)] - f0)
        rows = [{"strike": k, "ce": v.get("CE"), "pe": v.get("PE")}
                for k, v in sorted(by.items())]
        if not rows:
            return self._send(json.dumps({
                "rows": [], "day": day, "days": days, "index": index,
                "expiry": use_exp, "expiries": exp_list, "from": frm, "to": to,
                "note": f"The option recorder has nothing for {index} on {day}. "
                        f"It keeps Nifty, Bank Nifty and Sensex; this screen "
                        f"has no history for any other market."}),
                "application/json")
        ce = sum(r["ce"] or 0 for r in rows)
        pe = sum(r["pe"] or 0 for r in rows)
        top_ce = max(rows, key=lambda r: r["ce"] or 0, default=None)
        top_pe = max(rows, key=lambda r: r["pe"] or 0, default=None)
        return self._send(json.dumps({
            "rows": rows, "day": day, "days": days, "index": index,
            "expiry": use_exp, "expiries": exp_list,
            "from": frm, "to": to, "spot": spot,
            "net_ce": ce, "net_pe": pe,
            "resistance": top_ce["strike"] if top_ce and (top_ce["ce"] or 0) > 0 else None,
            "support": top_pe["strike"] if top_pe and (top_pe["pe"] or 0) > 0 else None,
            "reading": ("puts written, support building" if pe > ce
                        else "calls written, resistance building"),
            "window_note": "Change within this window, not OI added today."},
            default=float), "application/json")

    def _api_chain(self, user, qs):
        """The option chain the signal was computed from, for one instrument.

        Strikes around the money with both sides' price, bid, ask and open
        interest - the same table a terminal puts on screen, built from data
        the tool already has rather than from a second source.
        """
        market = self._current_market()
        names = config.instruments_in(market)
        name = (qs.get("index") or [""])[0].upper()
        if name in config.INSTRUMENTS and not config.INSTRUMENTS[name].get("enabled", True):
            return self._send(json.dumps({"index": name, "rows": [], "note": "This index is disabled.", "error": "This index is disabled."}), "application/json")
        if name not in names:
            name = names[0] if names else ""
        feed = feeds.for_user(user, market)
        chain = feed.chain(name) if name else None
        if not chain or not chain.get("strikes"):
            return self._send(json.dumps({"index": name, "rows": [],
                                          "error": "no chain right now"}),
                              "application/json")
        meta = config.INSTRUMENTS.get(name) or {}
        step = meta.get("strike_step") or 50
        spot = chain.get("spot")
        strikes = sorted(chain["strikes"], key=lambda s: s["strike"])
        atm = min((s["strike"] for s in strikes),
                  key=lambda k: abs(k - (spot or 0))) if spot else None
        # A window either side of the money: the whole chain is hundreds of
        # rows, and nobody reads the 20% out-of-the-money wing on a screen.
        span = 12
        if atm is not None:
            strikes = [s for s in strikes if abs(s["strike"] - atm) <= span * step]

        # Where open interest stood when the tool first saw this chain today.
        # OI is a LEVEL - contracts outstanding right now - and it falls as
        # positions are closed as readily as it rises: measured on the
        # recorder's files, 176 of 384 minutes moved down. So the total on its
        # own says little intraday; what has been added or closed since the
        # session started is the number that means something. Kept in memory:
        # it is a fact about today, and a restart honestly loses it rather
        # than inventing a baseline.
        import datetime as _dt
        day = _dt.datetime.now().strftime("%Y-%m-%d")
        bkey = (market, name, str(chain.get("expiry")), day)
        base = _OI_BASE.get(bkey)
        if base is None:
            base = _OI_BASE[bkey] = {s["strike"]: (s.get("call_oi"), s.get("put_oi"))
                                     for s in chain["strikes"]}
            _OI_BASE_AT[bkey] = time.time()
            for k in [k for k in _OI_BASE if k[3] != day]:
                _OI_BASE.pop(k, None); _OI_BASE_AT.pop(k, None)

        # Strikes on the live feed with a recent tick: their price, book and
        # open interest replace the snapshot's, which is only as fresh as the
        # last analysis pass. PCR, max pain and the walls stay the snapshot's.
        live = feed.chain_live(name) if hasattr(feed, "chain_live") else {}

        def side(s, kind):
            ltp, bid, ask = s.get(f"{kind}_ltp"), s.get(f"{kind}_bid"), s.get(f"{kind}_ask")
            now = s.get(f"{kind}_oi")
            b = live.get((float(s["strike"]), "CE" if kind == "call" else "PE"))
            if b:
                if b.get("ltp") is not None:
                    ltp = b["ltp"]
                if b.get("bid") is not None or b.get("ask") is not None:
                    bid, ask = b.get("bid"), b.get("ask")
                if b.get("oi") is not None:
                    now = b["oi"]
            pct = None
            if bid and ask and ask >= bid:
                pct = round((ask - bid) / ((ask + bid) / 2) * 100, 2)
            was = (base.get(s["strike"]) or (None, None))[0 if kind == "call" else 1]
            chg = (now - was) if (was is not None and now is not None) else None
            return {"ltp": ltp, "bid": bid, "ask": ask,
                    "oi": now, "oi_chg": chg, "spread": pct, "live": bool(b)}

        rows = [{"strike": s["strike"], "ce": side(s, "call"), "pe": side(s, "put")}
                for s in strikes]
        rec = ((feed.snapshot().get("indices") or {}).get(name) or {})
        return self._send(json.dumps({
            "index": name, "expiry": chain.get("expiry"), "spot": spot, "atm": atm,
            "pcr": chain.get("pcr"), "pcr_live": chain.get("pcr_live") or 0,
            "max_pain": chain.get("max_pain"),
            "call_wall": chain.get("top_call_oi_strike"),
            "put_wall": chain.get("top_put_oi_strike"),
            "suggested": {"strike": rec.get("strike"), "type": rec.get("option_type")},
            "since": time.strftime("%H:%M", time.localtime(_OI_BASE_AT.get(bkey, time.time()))),
            "currency": "USD" if market == "crypto" else "INR",
            "live": sum(1 for r in rows for k in ("ce", "pe") if r[k].get("live")),
            "live_at": (_dt.datetime.fromtimestamp(
                            max(b.get("at", 0) for b in live.values()),
                            _dt.timezone(_dt.timedelta(hours=5, minutes=30))).strftime("%H:%M:%S")
                        if live else None),
            "rows": rows}), "application/json")

    def _api_tick(self, user, qs=None):
        """Prices, read straight out of the tick socket's memory - and the
        selected index's indicator reading, when it has changed.

        Separate from /api/state on purpose. State is a heavy object — three
        recommendations, their reasoning, the ticket book, the day's totals —
        polled every three seconds. Prices change several times a second, so
        they get their own endpoint that touches no network.

        The indicators are recomputed on the forming candle about once a second,
        but rode only on the three-second state poll, so RSI, MACD, VWAP, ADX,
        the gate and the trend reached the screen up to three seconds after the
        server had them (measured 17 Sep 2026). `k` names the index on screen and
        `at` the recompute the page already has; the reading comes back only
        when there is a newer one.
        """
        market = self._current_market()
        feed = feeds.for_user(user, market)
        payload = feed.ticks()
        qs = qs or {}
        k = (qs.get("k") or [""])[0].upper()
        if k in (config.instruments_in(market) if market else ()):
            payload["reading"] = feed.reading(k, (qs.get("at") or [None])[0])
            if market == "nse_index":
                stream = getattr(feed, "streamer", None)
                if hasattr(stream, "chart_snapshot"):
                    sample = stream.chart_snapshot(feed.tokens.get(k))
                    if sample:
                        payload["chart"] = dict(sample, index=k, asof=time.time())
        ai = getattr(feed, "ai", None)
        if ai is not None:
            # Each open AI ticket's live premium and P&L, so the AI trades tab
            # moves with the market instead of on its own five-second poll.
            live_ai = {}
            for name in (config.instruments_in(market) if market else ()):
                t = ai.book.public(name).get("ticket")
                if t and t.get("open"):
                    real_entry.apply(getattr(feed, "live", None), t)      # P&L from the price the broker filled at
                    live_ai[name] = {"now": t.get("now"), "pnl": t.get("pnl"), "hit": t.get("hit"),
                                     "sl_hit": t.get("sl_hit")}
            payload["ai"] = live_ai
        payload["tickets"] = {
            k: (feed.tickets.public(k) or {}).get("ticket")
            for k in (config.instruments_in(market) if market
                      else config.active_instruments())
        }
        # The page takes each open ticket's price and P&L from THIS answer four times a second, over what the state poll
        # gave it: worked from the tool's own entry here, the P&L snapped back to it whatever the Entry cell said (25 Sep
        # 2026: Entry 1,294.10 filled, Now 1,233.41, and a profit of +$6).
        for _t in payload["tickets"].values():
            if _t:
                real_entry.apply(getattr(feed, "live", None), _t)
        return self._send(json.dumps(payload), "application/json")

    def _heat_map(self, user, key, qs):
        """The index's constituents as a treemap, laid out at the size the
        page asked for.

        Streamed prices, so it moves with everything else. It answers the one
        question the signal engine cannot: is the whole index moving, or is
        one heavyweight dragging it while the rest goes the other way?
        """
        def num(name, default, lo, hi):
            try:
                v = int(float((qs.get(name) or [str(default)])[0]))
            except (TypeError, ValueError):
                v = default
            return max(lo, min(hi, v))

        feed = feeds.for_user(user, self._current_market())
        payload = feed.heat_map(key, width=num("w", 900, 240, 2000),
                                     height=num("h", 460, 160, 1200))
        payload["index"] = key
        return self._send(json.dumps(payload), "application/json")

    def _chart(self, user, key, qs):
        feed = feeds.for_user(user, self._current_market())
        df, rec = feed.candles(key)
        # The browser reports how wide the chart will actually be, so it can be
        # drawn at that size instead of scaled — and squashed — to fit
        # afterwards. Clamped, because the width arrives from a client and
        # nothing from a client is trusted.
        try:
            w = int(float((qs.get("w") or ["900"])[0]))
        except (TypeError, ValueError):
            w = 900
        w = max(320, min(1600, w))
        if df is None or len(df) < 2:
            return self._send(
                f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} 300" '
                f'width="{w}" height="300" style="width:100%;height:auto">'
                f'<rect width="{w}" height="300" fill="#0f0f12"/>'
                f'<text x="{w//2}" y="150" fill="#6f6f7b" font-size="14" '
                f'text-anchor="middle" font-family="sans-serif">waiting for candles…'
                f'</text></svg>', "image/svg+xml")
        return self._send(chart_svg(df, rec, None, width=w), "image/svg+xml")

    def _do_ticket(self, form):
        """The settings that used to be checkboxes on the desktop window, and
        the one manual action: clearing a ticket.

        POST rather than GET because each of these changes something. Nothing
        here places or cancels an order — there is no order to cancel. Clearing
        marks a ticket closed and logs it, which is a statement about the
        record, not about a position.
        """
        user = self._current_user()
        if not user:
            return self._redirect("/login")
        feed = feeds.for_user(user, self._current_market())
        book = feed.tickets

        def as_bool(name):
            v = form.get(name)
            return None if v is None else v not in ("0", "false", "False", "")

        action = form.get("action")
        if action == "clear":
            book.clear(form.get("index") or "")
        elif action == "clear_all":
            # The bulk "clear all positions" button on the Dashboard - every open
            # ticket on this market, rule AND AI desk alike, since both share this
            # one _check_price()/close() machinery (ai_desk.py's own book is a
            # separate TicketBook, not this one).
            cleared = book.clear_all()
            if feed.ai is not None:
                cleared += feed.ai.book.clear_all()
            return self._send(json.dumps({"ok": True, "cleared": len(cleared),
                                          "session": book.session()}),
                              "application/json")
        elif action == "skip_cooldown":
            # Lifts only the clock on one index, once. The ticket itself is
            # still issued by the rules on the next reading, or not at all.
            ok, msg = book.skip_cooldown(form.get("index") or "")
            return self._send(json.dumps({"ok": ok, "message": msg,
                                          "session": book.session()}),
                              "application/json")
        else:
            try:
                lots = float(form["lots"]) if "lots" in form else None
            except (TypeError, ValueError):
                lots = None

            def as_num(name):
                if name not in form:
                    return None
                try:
                    v = float(str(form[name]).replace(",", "").strip() or 0)
                except (TypeError, ValueError):
                    return None
                return v if v == v and 0 <= v < 1e12 else None

            book.configure(lots=lots, reentry=as_bool("reentry"),
                           auto_rearm=as_bool("auto_rearm"),
                           limits=as_bool("limits"),
                           capital=as_num("capital"), risk_pct=as_num("risk_pct"),
                           lots_index=(form.get("lots_index") or "").upper() or None,
                           system=(form.get("system") or None), system_index=(form.get("system_index") or "").upper() or None,
                           votes=(form.get("votes") or None), votes_index=(form.get("votes_index") or "").upper() or None,
                           bigc=(form.get("bigc") or None), bigc_index=(form.get("bigc_index") or "").upper() or None,
                           expiry=(form.get("expiry") or None),
                           expiry_index=(form.get("expiry_index") or "").upper() or None,
                           levels=(form.get("levels") or None),
                           levels_index=(form.get("levels_index") or "").upper() or None,
                           day_trades=(form.get("day_trades") or None),
                           day_trades_index=(form.get("day_trades_index") or "").upper() or None)
        return self._send(json.dumps({"ok": True, "session": book.session()}),
                          "application/json")

    def _market_page(self, error=None):
        user = self._current_user()
        if not user:
            return self._redirect("/login")
        return self._send(nbs_site.market_page(
            user=user, markets=_available_markets(), error=error))

    def _do_market(self, form):
        user = self._current_user()
        if not user:
            return self._redirect("/login")
        want = (form.get("market") or "").strip()
        if want not in _available_markets():
            return self._market_page(error="That is not a market this server runs.")
        accounts.set_session_market(self._cookie(self.SESSION_COOKIE), want)
        return self._redirect("/app")

    _TIMEFRAMES = ("5m", "15m", "1d")

    # One contract's candles are asked for repeatedly while a popup is open and
    # Kite allows three historical calls a second across the whole server, so a
    # short cache keeps a chart that refreshes every 20s from ever being the
    # reason a signal's own data fetch is throttled.
    _OPT_CACHE = {}
    _OPT_CACHE_S = 15
    _OPT_INTERVAL = {"1m": ("minute", 2), "5m": ("5minute", 5),
                     "15m": ("15minute", 12), "1d": ("day", 120)}

    _VENDOR = {}
    # Exactly the files this may serve - a name is looked up here, never joined
    # onto a path, so nothing outside vendor/ can be reached whoever calls it.
    _VENDOR_FILES = frozenset({"lightweight-charts.standalone.production.js"})

    # The redesign's three typefaces (16 Oct 2026), latin subsets as Google Fonts serves them, under the SIL Open Font
    # License (vendor/fonts/OFL-*.txt). Served from here because the page loads nothing from anywhere else.
    _FONT_FILES = frozenset({"geist.woff2", "geist-mono.woff2", "bricolage.woff2"})
    _FONTS = {}

    def _font(self, name):
        if name not in self._FONT_FILES:
            return self._send("not found", "text/plain", 404)
        body = self._FONTS.get(name)
        if body is None:
            try:
                with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor", "fonts", name), "rb") as fh:
                    body = self._FONTS[name] = fh.read()
            except OSError:
                return self._send("not found", "text/plain", 404)
        return self._send(body, "font/woff2")

    def _vendor(self, name):
        """A vendored library, served as it was downloaded (see vendor/README.md)."""
        if name not in self._VENDOR_FILES:
            return self._send("not found", "text/plain", 404)
        body = self._VENDOR.get(name)
        if body is None:
            try:
                with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor", name),
                          encoding="utf-8") as fh:
                    body = self._VENDOR[name] = fh.read()
            except OSError:
                return self._send("not found", "text/plain", 404)
        return self._send(body, "application/javascript; charset=utf-8")

    def _contract_live(self, user, market, key, strike, side, expiry):
        """One contract's live quote from the running feed, shaped for the page
        and the bot - {ltp, bid, ask, oi, age, live, t, source} - or None. Never
        starts a feed, never subscribes anything."""
        try:
            feed = feeds.for_user(user, market, start=False)
            if feed is None or not hasattr(feed, "contract_quote"):
                return None
            q = feed.contract_quote(key, strike, side, expiry)
        except Exception:
            return None
        if not q or q.get("ltp") is None:
            return None
        now = time.time()
        age = (now - q["at"]) if q.get("at") else None
        return {**({"received": q.get("at")} if market == "nse_index" else {}),
                "ltp": q["ltp"], "bid": q.get("bid"), "ask": q.get("ask"), "oi": q.get("oi"),
                "age": round(age, 1) if age is not None else None,
                "live": bool(age is not None and age < 15.0), "t": int(now), "source": q.get("source")}

    def _option_tick(self, user, rest, qs=None):
        """The contract's live price, for the strike chart's forming candle.
        Read off the feed's own socket; a contract that is not streamed answers
        {live: false} rather than a guess."""
        parts = [p for p in (rest or "").split("/") if p]
        if len(parts) < 3:
            return self._send(json.dumps({"live": False, "error": "bad request"}), "application/json", 400)
        key, side = parts[0].upper(), parts[2].upper()
        try:
            strike = float(parts[1])
        except ValueError:
            return self._send(json.dumps({"live": False, "error": "bad strike"}), "application/json", 400)
        if side not in ("CE", "PE"):
            return self._send(json.dumps({"live": False, "error": "bad option type"}), "application/json", 400)
        market = self._current_market()
        expiry = ((qs or {}).get("expiry") or [None])[0]
        q = self._contract_live(user, market, key, strike, side, expiry)
        return self._send(json.dumps(q or {"live": False, "t": int(time.time())}), "application/json")

    def _option_candles(self, user, rest, qs=None):
        """Candles for ONE option contract - the strike a signal or ticket names.

        The chart on the page is the index's. This is the thing you would
        actually buy, and its premium moves for reasons the index chart cannot
        show you - time decay, and a spread that widens when it matters. Read
        only: it asks Kite for history and places nothing.
        """
        parts = [p for p in (rest or "").split("/") if p]
        if len(parts) < 3:
            return self._send(json.dumps({"candles": [], "error": "bad request"}),
                              "application/json", 400)
        key, side = parts[0].upper(), parts[2].upper()
        expiry = ((qs or {}).get("expiry") or [None])[0]
        try:
            strike = float(parts[1])
        except ValueError:
            return self._send(json.dumps({"candles": [], "error": "bad strike"}),
                              "application/json", 400)
        if side not in ("CE", "PE"):
            return self._send(json.dumps({"candles": [], "error": "bad option type"}),
                              "application/json", 400)
        tf = ((qs or {}).get("tf") or ["5m"])[0]
        interval, days = self._OPT_INTERVAL.get(tf, self._OPT_INTERVAL["5m"])

        market = self._current_market()
        if config.MARKETS.get(market, {}).get("market_provider") not in ("kite", "delta"):
            return self._send(json.dumps({
                "candles": [], "index": key, "strike": strike, "option_type": side,
                "error": "Contract charts are not available for this market."}),
                "application/json")

        ck = (key, strike, side, str(expiry), tf)
        hit = self._OPT_CACHE.get(ck)
        if hit and time.time() - hit[0] < self._OPT_CACHE_S:
            return self._send(json.dumps(dict(hit[1], live=self._contract_live(user, market, key, strike, side, expiry))),
                              "application/json")

        feed = feeds.for_user(user, market)
        provider, state, detail = feed._provider()
        if provider is None or not hasattr(provider, "candles_for_token"):
            return self._send(json.dumps({
                "candles": [], "index": key, "strike": strike, "option_type": side,
                "error": detail or "The data provider is not connected."}), "application/json")
        try:
            token = provider.option_token(key, strike, side, expiry)
        except Exception as exc:
            token = None
            detail = str(exc)
        if not token:
            return self._send(json.dumps({
                "candles": [], "index": key, "strike": strike, "option_type": side,
                "error": "No contract found for that strike and expiry."}),
                "application/json")
        try:
            # Kite keys a contract on a numeric token, Delta on its symbol.
            df = provider.candles_for_token(int(token) if str(token).isdigit() else token,
                                            interval=interval, days=days)
        except Exception as exc:
            return self._send(json.dumps({
                "candles": [], "index": key, "strike": strike, "option_type": side,
                "error": f"The venue did not return this contract's history: {exc}"}),
                "application/json")

        import math
        bars = []
        for row in (df.itertuples(index=False) if df is not None and len(df) else []):
            try:
                o, h, l, c = float(row.open), float(row.high), float(row.low), float(row.close)
            except (TypeError, ValueError):
                continue
            if market != "nse_index":
                if any(v != v for v in (o, h, l, c)):
                    continue
                ts = row.ts
                bars.append([ts.isoformat() if hasattr(ts, "isoformat") else str(ts),
                             o, h, l, c, (float(row.volume) if getattr(row, "volume", None) is not None else None)])
                continue
            if not all(math.isfinite(v) for v in (o, h, l, c)):
                continue
            ts = row.ts
            try:
                volume = float(row.volume)
            except (TypeError, ValueError, AttributeError):
                volume = None
            if volume is not None and (not math.isfinite(volume) or volume <= 0):
                volume = None
            bars.append([ts.isoformat() if hasattr(ts, "isoformat") else str(ts),
                         o, h, l, c, volume])

        payload = {"index": key, "strike": strike, "option_type": side,
                   "expiry": expiry, "interval": tf, "candles": bars,
                   "token": int(token) if str(token).isdigit() else str(token)}
        if market == "nse_index":
            payload["market"] = market
        # If the open ticket IS this contract, its frozen premium levels belong
        # on the chart - that is what the trade is actually being judged against.
        try:
            t = (feed.tickets.public(key) or {}).get("ticket") or {}
            real_entry.apply(getattr(feed, "live", None), t)     # the Entry line is where the broker filled, if it did
            if (t.get("open") and str(t.get("strike")) == str(parts[1])
                    and (t.get("option_type") or "").upper() == side
                    and t.get("tracked_on") == "premium"):
                tg = t.get("targets") or []
                payload["levels"] = {"t1": tg[0] if len(tg) > 0 else None,
                                     "t2": tg[1] if len(tg) > 1 else None,
                                     "t3": tg[2] if len(tg) > 2 else None,
                                     "stop": t.get("stop"), "entry": t.get("entry")}
        except Exception:
            pass
        self._OPT_CACHE[ck] = (time.time(), payload)
        if len(self._OPT_CACHE) > 64:
            for k, _v in sorted(self._OPT_CACHE.items(), key=lambda kv: kv[1][0])[:32]:
                self._OPT_CACHE.pop(k, None)
        # The live quote is never cached: it is what moves between fetches.
        return self._send(json.dumps(dict(payload, live=self._contract_live(user, market, key, strike, side, expiry))),
                          "application/json")

    _STRIKE_LIVE_CACHE = {}
    _STRIKE_LIVE_CACHE_S = 60      # a day-so-far range does not need to be fresher than this
    # ONE fetch per contract at a time (16 Oct 2026). The cache was only filled once a fetch FINISHED, so every
    # /api/state poll that landed while one was running (every open tab, every 3 s) started its own Kite call and
    # minute-candle parse; under that load each parse slowed (dateutil's timezone factory is a shared lock), more
    # polls piled in behind it, and 221 of 222 request threads ended up here - pages stopped loading. Now a poll that
    # finds this contract already being fetched answers at once with what is known, and never waits for it.
    _STRIKE_LIVE_LOCK = threading.Lock()
    _STRIKE_LIVE_BUSY = set()

    def _strike_day_range_live(self, user, market, key, strike, side, expiry):
        """(day_high, day_low) of ONE option contract's own premium so far TODAY - live, unlike
        journal.strike_day_range() which reads record_options.py's after-the-close file and is
        always empty for today (see that function's own docstring). The user, 29 Sep 2026: "the
        tool does not show me the given strike high and low ltp of the day when the signal
        fires."

        Reuses the exact candle fetch _option_candles() already makes for the premium chart - the
        SAME Kite call, not a second one - with its own cache, because this runs on every /api/
        state poll for an open ticket rather than once when a chart popup is opened: Kite allows
        3 historical calls a second across the WHOLE server (record_options.py's own comment), so
        this must never call it uncached. Never raises - a Kite hiccup here must not take the
        ticket panel down with it, the same discipline news.py applies to headlines."""
        today = now_ist().date()
        ck = (key, strike, side, str(expiry), today)        # today's own entry: yesterday's range is never served
        hit = self._STRIKE_LIVE_CACHE.get(ck)
        if hit and time.time() - hit[0] < self._STRIKE_LIVE_CACHE_S:
            return hit[1]
        with self._STRIKE_LIVE_LOCK:
            if ck in self._STRIKE_LIVE_BUSY:
                return hit[1] if hit else (None, None)        # being fetched right now: answer, don't queue
            self._STRIKE_LIVE_BUSY.add(ck)
        try:
            result = (None, None)
            try:
                if config.MARKETS.get(market, {}).get("market_provider") in ("kite", "delta"):
                    feed = feeds.for_user(user, market)
                    provider, _state, _detail = feed._provider()
                    if provider is not None and hasattr(provider, "candles_for_token"):
                        token = provider.option_token(key, strike, side, expiry)
                        if token:
                            df = provider.candles_for_token(
                                int(token) if str(token).isdigit() else token, interval="minute", days=1)
                            if df is not None and len(df):
                                todays = df[[getattr(ts, "date", lambda: None)() == today for ts in df["ts"]]]
                                if len(todays):
                                    result = (float(todays["high"].max()), float(todays["low"].min()))
            except Exception:
                pass
            if result == (None, None) and hit:
                result = hit[1]               # a refresh that failed keeps today's last range rather than blanking it
            self._STRIKE_LIVE_CACHE[ck] = (time.time(), result)
            if len(self._STRIKE_LIVE_CACHE) > 64:
                for k, _v in sorted(self._STRIKE_LIVE_CACHE.items(), key=lambda kv: kv[1][0])[:32]:
                    self._STRIKE_LIVE_CACHE.pop(k, None)
            return result
        finally:
            with self._STRIKE_LIVE_LOCK:
                self._STRIKE_LIVE_BUSY.discard(ck)

    @staticmethod
    def _indian_history(feed, key):
        """Fetched bars only. The analysis frame may end in a partial socket bar."""
        import pandas as pd
        with feed.lock:
            deep = feed.hist.get(key)
            recent = feed.base_df.get(key)
        if recent is None or recent.empty:
            return deep
        if deep is None or deep.empty:
            return recent
        # Preserve the scroll-back window and prefer the shorter REST refresh
        # on overlap. Neither cache nor the signal frame is modified.
        combined = pd.concat([deep, recent])
        return combined[~combined.index.duplicated(keep="last")].sort_index()

    def _candles(self, user, key, qs=None):
        """The bars themselves, as JSON, for the interactive chart.

        The SVG endpoint stays: it is what a browser with no JavaScript, and
        the desktop app's own renderer, both use. This one exists because a
        picture cannot be hovered — a crosshair that reads out the bar under
        the pointer has to have the bars in the browser.
        """
        import indicators as ind

        feed = feeds.for_user(user, self._current_market())
        df, rec = feed.candles(key)
        # The levels and the reasoning always come from the 15-minute series
        # the signal is computed on; only the bars change with the timeframe,
        # and a timeframe that will not load falls back rather than emptying
        # the chart.
        tf = ((qs or {}).get("tf") or ["15m"])[0]
        if tf not in self._TIMEFRAMES:
            tf = "15m"
        if tf != "15m":
            try:
                alt = feed.ohlc(key, tf)
            except Exception:
                alt = None
            if alt is not None and len(alt) > 2:
                df = alt
            else:
                tf = "15m"
        if (tf == "15m" and getattr(feed, "market", None) == "nse_index"
                and (qs or {}).get("history") == ["fetched"]):
            df = self._indian_history(feed, key)
        if df is None or len(df) < 2:
            return self._send(json.dumps({"candles": [], "index": key}),
                              "application/json")

        def col(name):
            try:
                return df[name]
            except KeyError:
                return None

        def clean(series):
            """NaN is not JSON. Indicator series begin with a warm-up window of
            them, so they are sent as nulls and the chart simply starts the
            line where the data does."""
            if series is None:
                return None
            out = []
            for v in series:
                try:
                    f = float(v)
                except (TypeError, ValueError):
                    out.append(None)
                    continue
                out.append(None if (f != f or f in (float("inf"), float("-inf")))
                           else round(f, 2))
            return out

        try:
            ema_fast = clean(ind.ema(df["Close"], config.EMA_FAST))
            ema_slow = clean(ind.ema(df["Close"], config.EMA_SLOW))
        except Exception:
            ema_fast = ema_slow = None
        try:
            vwap = clean(ind.vwap(df))
        except Exception:
            vwap = None
        try:
            rsi = clean(ind.rsi(df["Close"], config.RSI_LENGTH))
        except Exception:
            rsi = None
        try:
            macd_line, macd_signal, macd_hist = ind.macd(
                df["Close"], config.MACD_FAST, config.MACD_SLOW, config.MACD_SIGNAL)
            macd_line, macd_signal, macd_hist = clean(macd_line), clean(macd_signal), clean(macd_hist)
        except Exception:
            macd_line = macd_signal = macd_hist = None
        # Same call the live signal itself makes (signal_engine.py) - but not
        # necessarily the same DATA: feed.candles() can hand back the "deep"
        # scroll-back window (feeds.py's self.hist), refreshed on its own
        # slower timer (feeds.HISTORY_TTL, 4 minutes) via a separate REST
        # pull, while the live signal was judged against the continuously-
        # updated series. Recomputed on a few-minutes-stale window, the
        # line's own last point can end a little off the number that
        # actually decided PASS/WEAK - the user, 30 Sep 2026: "adx gate in
        # signal card and on chart doesnt match which is correct." The
        # signal card is: it is what the gate actually used. On the native
        # 15-minute view (the only one the gate itself ever runs on - a 5m
        # or 1h chart is legitimately a different reading, same as RSI/MACD/
        # EMA already are on those), pin the line's last point to the
        # recommendation's own value so the reading against the gate always
        # agrees with the card; the shape further back stays the deep
        # window's, only the one point actually compared to the gate line
        # is guaranteed correct.
        try:
            adx = clean(ind.adx(df, config.ADX_LENGTH, config.adx_dx_smoothing(self._current_market())))
            if adx and tf == "15m" and rec is not None and rec.get("adx") is not None:
                adx[-1] = round(float(rec["adx"]), 2)
        except Exception:
            adx = None

        # Not an entry input - config.TRAIL_AFTER_T1_SUPERTREND's live trail
        # (tickets.py's _check_price()) reads the real index KEY's own params
        # (key, not self._current_market() like adx above - Bank Nifty's own
        # multiplier override would otherwise be silently missed, since
        # INSTRUMENTS has no "nse_index" entry to look it up under). Same pin-
        # to-the-card fix as ADX's own: the native 15m view's last point
        # matches whatever actually drove the most recent live trail check.
        st_len, st_mult = config.supertrend_params(key)
        try:
            st_line, _ = ind.supertrend(df, st_len, st_mult)
            supertrend = clean(st_line)
            if supertrend and tf == "15m" and rec is not None and rec.get("supertrend") is not None:
                supertrend[-1] = round(float(rec["supertrend"]), 2)
        except Exception:
            supertrend = None

        # Epoch seconds, so the browser can format them in the viewer's own
        # locale instead of us shipping pre-formatted strings we would then
        # have to keep consistent with the axis.
        times = []
        for ts in df.index:
            try:
                times.append(int(ts.timestamp()))
            except Exception:
                times.append(None)

        o, h, l, c = (clean(col("Open")), clean(col("High")),
                      clean(col("Low")), clean(col("Close")))
        v = clean(col("Volume"))
        bars = [[times[i], o[i], h[i], l[i], c[i], (v[i] if v else None)]
                for i in range(len(df))
                if None not in (times[i], o[i], h[i], l[i], c[i])]

        pub = feeds._public(rec, key) or {}
        tg = pub.get("targets") or []
        payload = {
            "index": key,
            "interval": tf,
            **({"market": "nse_index"} if getattr(feed, "market", None) == "nse_index" else {}),
            "candles": bars,
            "ema_fast": ema_fast, "ema_slow": ema_slow, "vwap": vwap,
            "ema_fast_len": config.EMA_FAST, "ema_slow_len": config.EMA_SLOW,
            "rsi": rsi, "rsi_len": config.RSI_LENGTH,
            "macd_line": macd_line, "macd_signal": macd_signal, "macd_hist": macd_hist,
            "macd_fast": config.MACD_FAST, "macd_slow": config.MACD_SLOW, "macd_sig_len": config.MACD_SIGNAL,
            "adx": adx, "adx_len": config.ADX_LENGTH,
            "supertrend": supertrend, "supertrend_len": st_len, "supertrend_mult": st_mult,
            # The threshold the live gate actually holds ADX to - drawn as a
            # reference line so the pane says WHERE weak turns into tradeable,
            # not just what ADX currently is. config.strictness()["adx"], not
            # the bare ADX_TREND_THRESHOLD: SIGNAL_STRICTNESS can move it.
            "adx_gate": config.strictness()["adx"],
            "levels": {
                "t1": tg[0] if len(tg) > 0 else None,
                "t2": tg[1] if len(tg) > 1 else None,
                "t3": tg[2] if len(tg) > 2 else None,
                "stop": pub.get("stop"),
                "spot": pub.get("spot"),
            },
            # Both directions' reachable price today (feeds._room()) - "how far
            # CAN the market plausibly go", independent of whether a signal
            # actually fired. The user, 30 Sep 2026: "draw the room to run on
            # the chart."
            "room": pub.get("room"),
            "action": pub.get("action"),
            "bias": pub.get("bias"),
            "strike": pub.get("strike"),
            "option_type": pub.get("option_type"),
            # Zerodha's own chart of this index, and of the open ticket's contract, as links (the chart's
            # "Open in Kite" buttons): None when this market is not on Zerodha.
            "kite": self._kite_links(feed, key),
        }
        return self._send(json.dumps(payload), "application/json")

    def _kite_links(self, feed, key):
        """{"index": url, "contract": url, "contract_name": symbol} for Zerodha's own chart (kite_chart_url()), or None
        off Zerodha - a crypto market, or no Kite session. The index's token is the one the feed already streams; the
        contract is the OPEN ticket's own strike, side and expiry, looked up in the instrument list the tool caches."""
        meta = config.INSTRUMENTS.get(key) or {}
        if meta.get("market") != "nse_index" or not meta.get("kite_tradingsymbol"):
            return None
        try:
            provider = feed._provider()[0]
        except Exception:
            provider = None
        if provider is None or not hasattr(provider, "option_instrument"):
            return None
        out = {}
        try:
            tok = provider.index_token(key)
        except Exception:
            tok = None
        if tok:
            out["index"] = kite_chart_url("INDICES", meta["kite_tradingsymbol"], tok)
        try:
            t = (feed.tickets.public(key) or {}).get("ticket") or {}
        except Exception:
            t = {}
        if t.get("open") and not t.get("cfd") and t.get("strike") is not None and t.get("option_type") in ("CE", "PE"):
            inst = provider.option_instrument(key, t["strike"], t["option_type"], t.get("expiry"))
            if inst:
                out["contract"] = kite_chart_url(inst["segment"], inst["tradingsymbol"], inst["token"])
                out["contract_name"] = inst["tradingsymbol"]
        return out or None

    # -------------------------------------------------------- kite, per user
    def _connect(self, user, error=None, notice=None):
        app_ok, app_why = user_kite.app_ready(user)
        info = user_kite.summary(user)
        return self._send(nbs_site.connect_page(
            user, info["state"], info["detail"], user_id=info["user_id"],
            since=info["since"], app_ok=app_ok, app_why=app_why,
            error=error, notice=notice, own_app=info.get("own_app"),
            app_key_tail=info.get("app_key_tail"), callback_url=config.web_callback_url(),
            order_ip=info.get("order_ip")))

    def _live_indian_open(self, user):
        """Is a live Zerodha position still working for this account? Its exits need today's login."""
        try:
            ex = getattr(feeds.for_user(user, "nse_index", start=False), "live", None)
            import live_orders
            return ex is not None and any(p.get("state") in live_orders.ACTIVE
                                          for p in (getattr(ex, "positions", None) or {}).values())
        except Exception:
            return False

    def _do_connect(self, form):
        user = self._current_user()
        if not user:
            return self._redirect("/login")
        action = form.get("action")
        if action == "disconnect":
            user_kite.disconnect(user)
            feeds.wake(user)
            return self._connect(user, notice="Disconnected from Zerodha.")
        if action in ("save_app", "remove_app"):
            # The account's OWN Kite Connect app (user_kite.app_for) - typed into this page, so only from this site.
            if not self._same_origin():
                return self._connect(user, error="Refused: that request did not come from this site.")
            if self._live_indian_open(user):
                return self._connect(user, error="A live Zerodha position is still open - its exits need today's "
                                                 "login. Change the app after it has closed.")
            if action == "remove_app":
                user_kite.remove_app(user)
                feeds.wake(user)
                return self._connect(user, notice="Your own app is removed; this account logs in through the "
                                                  "server's app again. Connect to Zerodha to log in.")
            ok, msg = user_kite.save_app(user, form.get("kite_api_key"), form.get("kite_api_secret"))
            if ok:
                feeds.wake(user)
            return self._connect(user, notice=msg if ok else None, error=None if ok else msg)
        if action != "start":
            return self._connect(user)

        app_ok, app_why = user_kite.app_ready(user)
        if not app_ok:
            return self._connect(user, error=app_why)
        try:
            url = user_kite.login_url(_new_nonce(user), user)
        except Exception as exc:
            return self._connect(user, error=str(exc))
        return self._redirect(url)

    # ------------------------------------------------------------- delta exchange
    # ------------------------------------------------------------- exness (the user's own MetaApi)
    def _connect_exness(self, user, error=None, notice=None):
        import user_exness
        info = user_exness.summary(user)
        shared = user_exness.server_account() if accounts.is_admin(user) else None
        return self._send(nbs_site.exness_connect_page(user, info, error=error, notice=notice, shared=shared))

    def _do_connect_exness(self, form):
        """Keep or drop this account's MetaApi token and Exness account IDs. Checked against
        MetaApi before they are kept; the token never appears in a page or a log after that."""
        import user_exness
        user = self._current_user()
        if not user:
            return self._redirect("/login")
        if not self._same_origin():
            return self._connect_exness(user, error="Refused: that request did not come from this site.")
        action = form.get("action")
        if action == "disconnect":
            ex = getattr(feeds.for_user(user, "crypto", start=False), "live", None)
            if ex is not None and any(p.get("state") == "open" for p in (ex.public().get("positions") or [])):
                return self._connect_exness(user, error="A live Exness position is still open - close it first.")
            if ex is not None and hasattr(ex, "set_enabled"):
                for k in ("BTC", "GOLD"):
                    for src in ("rule", "ai"):
                        try:
                            ex.set_enabled(k, False, src)
                        except Exception:
                            pass
            user_exness.disconnect(user)
            return self._connect_exness(user, notice="Exness removed from this account; live orders are off.")
        if action != "save":
            return self._connect_exness(user)
        ok, msg = user_exness.connect(user, form.get("metaapi_token"), form.get("account_ids"))
        return self._connect_exness(user, notice=msg if ok else None, error=None if ok else msg)

    def _connect_delta(self, user, error=None, notice=None):
        import user_delta
        info = user_delta.summary(user)
        return self._send(nbs_site.delta_connect_page(
            user, info["state"], info["detail"], user_id=info["user_id"], since=info["since"],
            error=error, notice=notice, wallet=info.get("wallet")))

    def _do_connect_delta(self, form):
        """Keep or drop this account's Delta Exchange India keys. The user types
        them into this page; they are checked against Delta before they are
        kept, and never appear in a page or a log after that."""
        import user_delta
        user = self._current_user()
        if not user:
            return self._redirect("/login")
        if not self._same_origin():
            return self._connect_delta(user, error="Refused: that request did not come from this site.")
        action = form.get("action")
        if action == "disconnect":
            user_delta.disconnect(user)
            return self._connect_delta(user, notice="Delta Exchange keys removed from this account.")
        if action != "save":
            return self._connect_delta(user)
        ok, msg = user_delta.connect(user, form.get("api_key"), form.get("api_secret"))
        return self._connect_delta(user, notice=msg if ok else None, error=None if ok else msg)

    def _broker(self, user, market):
        """Which venue this market's live orders go through and whether this
        account is connected to it - for the header chip and the notices.
        Zerodha on the Indian indices; Delta Exchange India on Bitcoin, where
        prices need no key and the keys are only for live orders."""
        if (config.MARKETS.get(market) or {}).get("market_provider") == "exness":
            # Prices come from the server's own shared demo (METAAPI_* in .env) for everyone. Each
            # user connects THEIR OWN Exness accounts (user_exness.py) for balances and live orders;
            # the shared demo's balance is shown to the admin only (the user's choice, 3 Oct 2026).
            import user_exness
            accts = user_exness.balances(user) if user else []
            if user and accounts.is_admin(user):
                shared = user_exness.server_account()
                if shared and not any(a.get("id") == shared.get("id") for a in accts):
                    accts = accts + [shared]
            first = next((a for a in accts if a.get("ok") and a.get("kind") == "real"), None) or \
                next((a for a in accts if a.get("ok")), None)
            funds = None
            if first is not None:
                funds = {"asset": first.get("currency") or "USD", "available": first.get("freeMargin"),
                         "balance": first.get("balance"), "kind": first.get("kind")}
            return {"name": "Exness", "connect_url": "/connect-exness", "connected": bool(accts),
                    "state": "ok" if accts else "missing",
                    "detail": "" if accts else "Connect your Exness account to see its balance and trade it live.",
                    "needed_for": "balances and live orders - prices need nothing", "funds": funds,
                    "accounts": [{k: a.get(k) for k in ("id", "kind", "server", "currency", "balance", "equity",
                                                        "freeMargin", "margin", "leverage", "investor", "ok",
                                                        "detail", "shared")} for a in accts]}
        if (config.MARKETS.get(market) or {}).get("market_provider") == "kite":
            info = (user_kite.summary(user) if (user and _state["mode"] != "free")
                    else {"state": "ok", "detail": "", "connected": True})
            funds = user_kite.funds(user) if (user and info.get("connected") and _state["mode"] != "free") else None
            return {"name": "Zerodha", "connect_url": "/connect", "connected": bool(info.get("connected")),
                    "state": info.get("state"), "detail": info.get("detail") or "",
                    "needed_for": "prices and live orders", "funds": funds,
                    "user_id": info.get("user_id") or "", "since": info.get("since") or "",
                    "order_ip": info.get("order_ip") or ""}
        import user_delta
        info = user_delta.summary(user) if user else {"state": "missing", "detail": "", "connected": False}
        wallet = info.get("wallet") or []
        usd = next((w for w in wallet if (w.get("asset") or "").upper() in ("USD", "USDT")), None)
        # Delta India keeps the account in rupees; its API and contracts speak dollars.
        # Its own rupee row when the API sends one, else the dollars at its fixed rate -
        # so the figure here is the one on Delta's own wallet screen.
        inr_row = next((w for w in wallet if (w.get("asset") or "").upper() == "INR" and w.get("available") is not None), None)
        funds = None
        if usd:
            funds = {"asset": usd["asset"], "available": usd["available"], "balance": usd["balance"],
                     "inr": inr_row["available"] if inr_row else round(config.usd_to_inr(usd["available"])),
                     "inr_rate": config.DELTA_USD_INR}
        return {"name": "Delta Exchange", "connect_url": "/connect-delta", "connected": bool(info.get("connected")),
                "state": info.get("state"), "detail": info.get("detail") or "", "needed_for": "live orders only",
                "funds": funds}

    # ------------------------------------------------------------- operator
    def _admin(self, qs):
        """The operator's page: feed health, and a link that starts a login.

        Deliberately ugly and unlinked from anywhere. It is not a feature for
        visitors; it exists so the person running the server can refresh the
        Zerodha token each morning without SSH-ing in.
        """
        if not _admin_ok(qs):
            # Same response whether the key is wrong or unset — no hints.
            return self._send("<h1>404</h1>", code=404)

        cb = config.web_callback_url()
        note = (qs.get("note") or [""])[0]
        key_q = self._esc((qs.get("key") or [""])[0])

        rows = [
            ("Mode", _state["mode"]),
            ("Started", _state["started"] or "just now"),
            ("Live feeds", str(len(feeds.active())) + " (one per user watching)"),
            ("Callback URL", cb or "WEB_PUBLIC_URL is not set in .env"),
            ("Kite app", "configured" if (config.KITE_API_KEY and config.KITE_API_SECRET)
                         else "KITE_API_KEY / KITE_API_SECRET MISSING"),
            ("Accounts", f"{accounts.user_count()} · signup "
                         + ("OPEN to anyone" if config.WEB_ALLOW_SIGNUP else "closed")),
        ]
        body = "".join(f"<tr><td><b>{k}</b></td><td>{self._esc(str(v))}</td></tr>"
                       for k, v in rows)
        body += "</table>"

        # Create an account. This is the only way one is made when signup is
        # closed, which is the default and the point.
        body += (f"<h3>Create an account</h3>"
                 f"<form method=post action=/admin class=row>"
                 f"<input type=hidden name=key value='{key_q}'>"
                 f"<input name=email type=email placeholder='email' required>"
                 f"<input name=password type=text placeholder='password "
                 f"({accounts.MIN_PASSWORD}+ characters)' required "
                 f"minlength={accounts.MIN_PASSWORD} size=34>"
                 f"<button name=action value=create>Create</button></form>"
                 f"<p class=mut>The password box is plain text on purpose — you "
                 f"have to read it back to them, and there is no email to send "
                 f"it in. Pick a passphrase, hand it over, and tell them to "
                 f"treat it as temporary.</p>")

        users = accounts.list_users()
        if users:
            urows = ""
            for u in users:
                info = accounts.get_user(u["email"]) or {}
                kite = ("connected " + self._esc(info.get("kite_user_id") or "")
                        if info.get("kite_token") else "—")
                urows += (
                    f"<tr><td>{self._esc(u['email'])}</td>"
                    f"<td class=mut>{self._esc(u['created'] or '')}</td>"
                    f"<td class=mut>{self._esc(u['last_login'] or 'never')}</td>"
                    f"<td class=mut>{kite}</td>"
                    f"<td>{'DISABLED' if u['disabled'] else 'active'}</td>"
                    f"<td><form method=post action=/admin class=row>"
                    f"<input type=hidden name=key value='{key_q}'>"
                    f"<input type=hidden name=email value='{self._esc(u['email'])}'>"
                    f"<button name=action value='{'enable' if u['disabled'] else 'disable'}'>"
                    f"{'Enable' if u['disabled'] else 'Disable'}</button>"
                    f"<button name=action value=unlink>Unlink Kite</button>"
                    f"<button name=action value=delete>Delete</button></form></td></tr>")
            body += ("<h3>Accounts</h3><table><tr><th>Email</th><th>Created</th>"
                     "<th>Last login</th><th>Zerodha</th><th>State</th><th></th></tr>"
                     + urows + "</table>")
        else:
            body += "<h3>Accounts</h3><p class=mut>No accounts yet.</p>"

        body += (f"<h3>Reset a password</h3>"
                 f"<form method=post action=/admin class=row>"
                 f"<input type=hidden name=key value='{key_q}'>"
                 f"<input name=email type=email placeholder='email' required>"
                 f"<input name=password type=text placeholder='new password' required "
                 f"minlength={accounts.MIN_PASSWORD} size=28>"
                 f"<button name=action value=password>Set password</button></form>"
                 f"<p class=mut>There is no email-based reset, so this is how a "
                 f"locked-out user gets back in. It signs out all their sessions.</p>")

        warn = ""
        if not cb:
            warn = ("<p class=warn>Set <code>WEB_PUBLIC_URL</code> in .env to this "
                    "server's public address, and set the same value + "
                    "<code>/kite/callback</code> as the Redirect URL on your Kite "
                    "Connect app. Until then nobody can connect Zerodha.</p>")
        elif not config.KITE_API_KEY or not config.KITE_API_SECRET:
            warn = ("<p class=warn>KITE_API_KEY / KITE_API_SECRET are missing from "
                    "this server's .env. Nobody can connect Zerodha without "
                    "them.</p>")

        return self._send(f"""<!doctype html><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<meta name=robots content=noindex><title>operator</title>
<style>body{{background:#0b0d12;color:#eef1f6;font:14px/1.6 -apple-system,sans-serif;
padding:28px;max-width:900px;margin:0 auto}}table{{border-collapse:collapse;width:100%}}
td,th{{padding:7px 10px;border-bottom:1px solid #2a3141;vertical-align:middle;text-align:left}}
th{{font-size:12px;color:#657189;text-transform:uppercase;letter-spacing:.5px}}
button,input{{background:#1c2330;color:#eef1f6;border:1px solid #2a3141;border-radius:6px;
padding:6px 10px;font-size:12px;cursor:pointer;font-family:inherit}}
input{{cursor:text}} button:hover{{border-color:#387ed1}}
.row{{display:flex;gap:6px;flex-wrap:wrap;align-items:center}}
h2{{margin:0 0 4px}} h3{{font-size:14px;margin:26px 0 8px}}
.mut{{color:#6b7280;font-size:12px;margin:8px 0 0}}
.warn{{color:#fab219;background:#1a1610;border:1px solid #3d3218;border-radius:8px;
padding:10px 13px}}
.note{{color:#4ecf9c;background:#0f2119;border:1px solid #1d4a37;border-radius:8px;
padding:10px 13px;margin:0 0 16px}}
code{{background:#1c2330;padding:1px 5px;border-radius:4px}}
a{{color:#387ed1}}
</style>
<h2>Operator</h2>
<p class=mut style="margin:0 0 18px">{self._esc(nbs_site.BRAND)} · users connect
their own Zerodha accounts from <a href=/connect>/connect</a>, so there is no
daily login for you to do here.</p>
{f'<p class=note>{self._esc(note)}</p>' if note else ''}
{warn}
<table>{body}""")

    def _callback(self, qs):
        """Zerodha redirects a browser here after a login.

        The nonce says whose login it was. That is the whole security of this
        route: without it, anyone who arrived holding a request token would
        have it exchanged and filed against whichever account happened to be
        asking, including somebody else's.
        """
        nonce = (qs.get("n") or [""])[0]
        token = (qs.get("request_token") or [""])[0]
        user = self._current_user()

        def done(title, message, ok=True):
            return self._send(nbs_site.result_page(
                title, message, ok=ok, user=user,
                back="/connect" if user else "/",
                back_label="Back to the connect page" if user
                           else "Go to the home page"), code=200 if ok else 400)

        if not token:
            return done("Login failed", (qs.get("message") or
                        ["Zerodha didn't return a request token."])[0], ok=False)

        ok, owner = _burn_nonce(nonce)
        if not ok:
            return done("Refused",
                        "This login wasn't started from this server, or it has "
                        "already been used. Start again from the connect page.",
                        ok=False)

        if owner:
            # A user connecting their own account. Their session has to still
            # be the one that started it — a token exchanged into an account
            # nobody is signed in to would be a token nobody asked for.
            if owner != user:
                return done("Refused",
                            "That login was started by a different account on "
                            "this server. Log in as that account and try again.",
                            ok=False)
            good, msg = user_kite.connect(owner, token)
            if not good:
                return done("Connection failed", msg, ok=False)
            feeds.wake(owner)      # pick the token up now, not after the back-off
            return done("Connected", msg + " The feed is live for the rest of "
                        "today's session — Zerodha clears it again tomorrow "
                        "morning.")

        # No owner on the nonce means the operator's own server-level login,
        # kept for the desktop app and for running the site in shared mode.
        try:
            access = kite_auth.exchange(config.KITE_API_KEY, config.KITE_API_SECRET,
                                        token)
            kite_auth.save_env({"KITE_API_KEY": config.KITE_API_KEY,
                                "KITE_API_SECRET": config.KITE_API_SECRET,
                                "KITE_ACCESS_TOKEN": access})
            config.apply_credentials(access_token=access)
            return done("Logged in", "The server-level token has been saved. "
                        "Website users still connect their own accounts.")
        except Exception as exc:
            return done("Exchange failed", str(exc), ok=False)

    @staticmethod
    def _esc(s):
        return (str(s).replace("&", "&amp;").replace("<", "&lt;")
                .replace(">", "&gt;").replace('"', "&quot;"))


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


# ---------------------------------------------------------------------------
# THE PAGE
# ---------------------------------------------------------------------------
# Open interest as the tool first saw it today, per market/index/expiry, so the
# chain can show what has been added since rather than only the running total.
_OI_BASE = {}
_OI_BASE_AT = {}

_PAGE_TEMPLATE = r"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex">
<meta name="color-scheme" content="light">
<link rel="icon" href="/favicon.svg" type="image/svg+xml">
<title>TradePicker — Nifty · Bank Nifty · Sensex · Bitcoin</title>
<style>
/* Kite's palette, so this screen and kite.zerodha.com can sit in adjacent
   tabs without the eye having to re-calibrate between them. The up/down pair
   is #4caf50 / #ff5722, which is what Kite uses and what the chart hues were
   re-checked against for colour-blind separation — the notes in
   chart_panel.py record what the previous pair failed on. */
:root{
  /* Deep slate rather than flat black: a faint blue in the base lets the
     accent, the green and the orange all sit on it without any one of
     them looking pasted on. Ink and signal colours are unchanged. */
  --bg:#0a0d14; --surface:#10141d; --raised:#161b26; --sunken:#0c1018;
  --bd:#222938; --bd-soft:#1a2030;
  --ink:#e8e8ec; --ink-2:#a2a2ac; --ink-3:#82828e;
  --up:#4caf50; --down:#ff5722; --warn:#f6a500; --accent:#4d94e8;
  --ema-fast:#4d94e8; --ema-slow:#f6a500; --vwap:#b07ad4;
  --rsi:#2dd4bf; --macd-line:#f06595; --macd-signal:#9fb0c9; --adx:#e6c229;
  --supertrend:#3ddc84;
  --r:3px; --r-sm:3px;
}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
/* No pull-to-refresh: the page updates itself, and on a phone a swipe down at the top reloaded it - easily set off
   when a block shrank under a scrolling finger (the user, 30 Oct 2026: on the Signal tab "as soon as i go down it just
   start to reload so i coundt do anything"). */
html,body{overscroll-behavior-y:none}
body{margin:0;background:var(--bg);color:var(--ink);
  font:15px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"Helvetica Neue",sans-serif;
  -webkit-font-smoothing:antialiased}
/* Wider than the reading pages on purpose. This is a dashboard: the chart,
   the ladder and the map all want room, and a 1120px column on a 27in monitor
   wastes half of it. */
.wrap{max-width:1320px;margin:0 auto;padding:0 20px 64px}

/* ---------- background ----------
   Three soft glows fixed to the viewport - blue from the top left, green from
   the top right, a little violet from below - over a faint chart grid that
   fades out down the page. Cards stay solid on top of it, so it is felt in the
   gutters and never behind a number you have to read. */
body{background-color:var(--bg);
  background-image:
    radial-gradient(1100px 620px at 12% -8%, rgba(77,148,232,.14), transparent 62%),
    radial-gradient(900px 520px at 100% 0%, rgba(76,175,80,.08), transparent 58%),
    radial-gradient(1000px 700px at 50% 115%, rgba(176,122,212,.07), transparent 60%);
  background-attachment:fixed}
body::before{content:"";position:fixed;inset:0;z-index:-1;pointer-events:none;
  background-image:
    linear-gradient(rgba(255,255,255,.03) 1px, transparent 1px),
    linear-gradient(90deg, rgba(255,255,255,.03) 1px, transparent 1px);
  background-size:40px 40px;
  -webkit-mask-image:radial-gradient(ellipse 120% 90% at 50% 0%, #000 35%, transparent 80%);
          mask-image:radial-gradient(ellipse 120% 90% at 50% 0%, #000 35%, transparent 80%)}

/* ---------- header ---------- */
header{position:sticky;top:0;z-index:20;background:rgba(10,13,20,.80);
  backdrop-filter:saturate(160%) blur(12px);border-bottom:1px solid var(--bd-soft)}
.hd{max-width:none;margin:0;padding:11px 18px;display:flex;
  align-items:center;gap:10px;justify-content:space-between;flex-wrap:wrap;
  overflow:hidden}
@media(max-width:1100px){.status .st-clock{display:none}}
@media(max-width:820px){.status .feedtag{display:none}}
.hd .row{flex:0 0 auto;justify-content:flex-end}
.hd .status{flex:0 0 auto}
.brand{display:flex;align-items:center;gap:10px;font-weight:700;letter-spacing:-.2px}
.brand svg{display:block}
.brand small{display:block;font-weight:500;font-size:12px;color:var(--ink-3);
  letter-spacing:.3px;text-transform:uppercase}
.pill{display:inline-flex;align-items:center;gap:7px;background:var(--raised);
  border:1px solid var(--bd);border-radius:999px;padding:5px 12px;
  font-size:12px;font-weight:600;color:var(--ink-2);white-space:nowrap}
.beat{width:7px;height:7px;border-radius:50%;background:var(--ink-3);flex:none}
/* The feed's own state, kept apart from the market's. They answer different
   questions - the market can be open while the feed is dead - and sharing one
   pill meant two timers overwriting each other four times a second, which read
   as a flicker between the clock and the word "live". */
.lbtn.ao{font-size:12px;padding:2px 9px;border-radius:999px;font-weight:600}
.lbtn.ao.on{color:var(--up);border-color:rgba(76,175,80,.4);
  background:rgba(76,175,80,.12)}
.room{margin-top:14px;border-top:1px solid var(--bd-soft);padding-top:12px}
.rr-h{font-size:12px;font-weight:700;letter-spacing:.9px;color:var(--ink-3);
  text-transform:uppercase;margin:0 0 6px}
.rr{display:grid;grid-template-columns:78px 86px 118px 1fr auto;gap:10px;
  align-items:center;padding:7px 10px;border-radius:6px;font-size:13px;
  border:1px solid transparent}
.rr.mine{background:var(--raised);border-color:var(--bd)}
.rr-d{font-weight:700}
.rr-p{font-weight:650;color:var(--ink)}
.rr-to{color:var(--ink-2)}
.rr-to b{color:var(--ink);font-weight:650}
.rr-c{color:var(--ink-3);font-size:12px}
.rr-tag{font-size:12px;font-weight:700;letter-spacing:.5px;text-transform:uppercase;
  color:var(--accent);border:1px solid rgba(77,148,232,.4);border-radius:999px;
  padding:1px 8px;justify-self:end;white-space:nowrap}
.rr-c:empty{display:none}
@media(max-width:640px){.rr{grid-template-columns:72px 1fr 1fr}
  .rr-c,.rr-tag{grid-column:1/-1}}
.feedtag{font-size:12px;font-weight:700;letter-spacing:.05em;text-transform:uppercase;
  color:var(--ink-3);background:var(--sunken);border:1px solid var(--bd-soft);
  border-radius:3px;padding:1px 5px;flex:none}
.feedtag.on{color:var(--up);background:rgba(76,175,80,.12);
  border-color:rgba(76,175,80,.35)}
.feedtag.off{color:var(--warn);background:rgba(246,165,0,.12);
  border-color:rgba(246,165,0,.35)}
.beat.live{background:var(--up);box-shadow:0 0 0 0 rgba(76,175,80,.55);
  animation:beat 2.4s infinite}
@keyframes beat{0%{box-shadow:0 0 0 0 rgba(76,175,80,.45)}
  70%{box-shadow:0 0 0 7px rgba(76,175,80,0)}100%{box-shadow:0 0 0 0 rgba(76,175,80,0)}}

/* ---------- notices ---------- */
.notice{border-radius:var(--r);padding:14px 16px;margin:16px 0 0;font-size:13px;
  line-height:1.65;display:flex;gap:11px;align-items:flex-start}
.notice svg{flex:none;margin-top:2px}
.notice.risk{background:#2a1610;border:1px solid #5c2a18;color:#e0b0a0;
  display:block;padding:11px 15px}
.notice.risk summary{cursor:pointer;list-style:none;font-size:13px;
  line-height:1.6}
.notice.risk summary::-webkit-details-marker{display:none}
@media(max-width:720px){
  /* One line on a phone, the rest a tap away. Wrapped, it was three lines (~170px)
     that pushed the signal below the fold on every page. */
  #riskbox:not([open]) > summary{display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
}
.notice.risk .more{color:#ff8a65;font-weight:650;white-space:nowrap}
.notice.risk[open] .more{display:none}
.notice.risk #honest{font-size:13px;line-height:1.65;margin-top:9px;
  padding-top:9px;border-top:1px solid #5c2a18}
.notice.risk b{color:#ff8a65}
.notice.stale{background:#1c1710;border:1px solid #3a2f18;color:#d8c9a8}
.notice.stale b{color:#f0bf55}

/* ---------- index switcher ---------- */
.markets{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin:16px 0 0}
.mkt{background:var(--surface);border:1px solid var(--bd);border-radius:var(--r);
  padding:13px 15px;cursor:pointer;text-align:left;color:inherit;font:inherit;
  transition:border-color .15s,background .15s;position:relative;overflow:hidden}
.mkt:hover{background:var(--raised)}
.mkt[aria-selected="true"]{border-color:var(--accent);background:var(--raised)}
.mkt[aria-selected="true"]::before{content:"";position:absolute;left:0;top:0;bottom:0;
  width:3px;background:var(--accent)}
.mkt .nm{font-size:12px;font-weight:700;letter-spacing:.8px;color:var(--ink-3);
  text-transform:uppercase}
.mkt .px{font-size:20px;font-weight:650;letter-spacing:-.4px;margin-top:3px}
.mkt .ex{font-size:12px;color:var(--ink-3);margin-top:3px;white-space:nowrap}
.mkt .ex.today{color:var(--warn);font-weight:650}
.mkt .st{display:inline-flex;align-items:center;gap:5px;font-size:12px;
  font-weight:650;margin-top:3px}
.swatch{display:inline-block;width:7px;height:7px;border-radius:2px;flex:none}

/* ---------- layout ---------- */
.grid{display:grid;grid-template-columns:1.5fr 1fr;gap:14px;margin-top:14px;
  align-items:start}
/* The reasoning is far taller than anything beside it, so it gets its own
   full-width band and splits into two columns of self-contained rows rather
   than leaving half the page empty next to a short chart. */
/* one column, but a capped measure — see .wrow .t */
.card{background:var(--surface);border:1px solid var(--bd);border-radius:var(--r);
  padding:18px 20px}
.card + .card{margin-top:14px}
.eyebrow{font-size:12px;font-weight:700;letter-spacing:.9px;color:var(--ink-3);
  text-transform:uppercase;margin:0 0 10px}

/* ---------- hero ---------- */
.hero{display:flex;align-items:baseline;gap:12px;flex-wrap:wrap}
.hero .v{font-size:46px;font-weight:700;letter-spacing:-1.6px;line-height:1.05}
.hero .sub{color:var(--ink-2);font-size:13.5px;margin-top:9px;line-height:1.6}
.tag{display:inline-flex;align-items:center;gap:6px;border-radius:999px;
  padding:4px 11px;font-size:12px;font-weight:700;letter-spacing:.3px;
  border:1px solid transparent}
.tag.up{background:rgba(76,175,80,.12);color:#3d8b40;border-color:rgba(76,175,80,.35)}
.tag.down{background:rgba(255,87,34,.11);color:#d84315;border-color:rgba(255,87,34,.3)}
.tag.flat{background:var(--raised);color:var(--ink-2);border-color:var(--bd)}
.tag.warn{background:rgba(246,165,0,.12);color:#b07d15;border-color:rgba(246,165,0,.3)}

/* ---------- stat tiles ---------- */
.tiles{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin-top:16px}
.tile{background:var(--sunken);border:1px solid var(--bd-soft);border-radius:var(--r-sm);
  padding:11px 13px}
.tile .l{font-size:12px;color:var(--ink-3);font-weight:600;letter-spacing:.3px}
.tile .v{font-size:18px;font-weight:650;letter-spacing:-.4px;margin-top:2px}
.tile .d{font-size:12px;color:var(--ink-3);margin-top:1px}
/* the Signal card's four figures as one strip, as the open ticket's panel (the user, 7 Oct 2026: "work on the signal tab
   layout") - no boxes, a hairline between them */
/* (the Zerodha look, where Day move and Trend strength are not drawn: the four left are Index price, Reward : risk,
   Ticket gate and Supertrend - children 1, 4, 5, 6) */
:root[data-look="kite"] #sigcard #tiles{gap:0;grid-template-columns:repeat(4,minmax(0,1fr));padding:12px 0;
  border-top:1px solid var(--bd-soft);border-bottom:1px solid var(--bd-soft)}
:root[data-look="kite"] #sigcard #tiles .tile{background:transparent;border:0;border-radius:0;padding:0 16px;min-width:0}
:root[data-look="kite"] #sigcard #tiles .tile:first-child{padding-left:0}
:root[data-look="kite"] #sigcard #tiles .tile + .tile{border-left:1px solid var(--bd-soft)}
@media (max-width:760px){
  :root[data-look="kite"] #sigcard #tiles{grid-template-columns:repeat(2,minmax(0,1fr));row-gap:14px}
  :root[data-look="kite"] #sigcard #tiles .tile:nth-child(odd){border-left:0;padding-left:0}
}
/* the Chart tab's Today's range the same way: the range, where the price sits in it (drawn), and the gap to VWAP */
:root[data-look="kite"] #trendtiles{gap:0;grid-template-columns:repeat(3,minmax(0,1fr)) !important;margin-top:8px}
:root[data-look="kite"] #trendtiles .tile{background:transparent;border:0;border-radius:0;padding:0 16px;min-width:0}
:root[data-look="kite"] #trendtiles .tile:first-child{padding-left:0}
:root[data-look="kite"] #trendtiles .tile + .tile{border-left:1px solid var(--bd-soft)}
@media (max-width:760px){
  :root[data-look="kite"] #trendtiles{grid-template-columns:minmax(0,1fr) !important;row-gap:10px}
  :root[data-look="kite"] #trendtiles .tile + .tile{border-left:0;padding-left:0;border-top:1px solid var(--bd-soft);padding-top:10px}
  :root[data-look="kite"] #trendtiles .tile .v{font-size:20px}
  :root[data-look="kite"] #trendtiles .rngbar{margin:9px 0 7px}
}

/* ---------- levels ---------- */
/* The index/premium switch above the ladder. Two buttons rather than a
   select, because the whole point is that both readings exist and one of them
   is the number you actually pay — a collapsed dropdown hides that. */
.lswitch{display:flex;gap:6px;margin-top:16px}
.lbtn{background:var(--raised);border:1px solid var(--bd);color:var(--ink-2);
  border-radius:999px;padding:5px 13px;font-size:12px;font-weight:650;
  cursor:pointer;font-family:inherit}
.lbtn.on{background:var(--accent);border-color:var(--accent);color:#fff}
.lbtn:disabled{opacity:.45;cursor:not-allowed}
.lnote{color:var(--ink-3);font-size:12px;margin-top:10px;line-height:1.6}
.lnote b{color:var(--ink-2)}

/* Account risk. The question a professional asks before any other - what
   does this trade put at stake, as a share of the account - answered on the
   card rather than left to mental arithmetic. */
.risk{margin-top:12px;border:1px solid var(--bd);border-radius:12px;
  background:var(--sunken);padding:10px 12px}
.riskctl{display:flex;flex-wrap:wrap;align-items:center;gap:8px;font-size:12px;color:var(--ink-3)}
.riskctl input,.riskctl select{background:var(--raised);color:var(--ink);
  border:1px solid var(--bd);border-radius:8px;padding:4px 8px;font:inherit;font-size:12px}
.riskctl input{width:130px}
/* Not .rr - that name already styles the rows of another table as a
   five-column grid, and sharing it turned this panel into one. */
.overnight{margin-top:12px;border:1px solid rgba(242,163,61,.42);background:rgba(242,163,61,.08);
  border-radius:12px;padding:10px 13px;font-size:12.5px;line-height:1.6;color:var(--ink-2)}
.overnight b{color:var(--ink)}
.scbar{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-bottom:6px}
.scbar select,.scbar input,.sccond select,.sccond input{background:var(--raised);border:1px solid var(--bd);
  color:var(--ink);border-radius:8px;padding:6px 8px;font:inherit;font-size:12.5px;color-scheme:dark;min-width:0}
.scbar input{flex:1 1 200px}
.scbar select{max-width:100%}
.sccond{display:flex;flex-wrap:wrap;align-items:center;gap:6px;padding:9px 0;border-top:1px solid var(--bd-soft)}
.sccond input.num{width:66px}
.sccond .sep{font-size:12px;color:var(--ink-3)}
.sccond select.op{font-weight:700}
.sccond .scx{margin-left:auto}
#scres td:nth-child(-n+3),#scres th:nth-child(-n+3){text-align:left}
#scres td.scv{font-size:12px;color:var(--ink-2)}
#scres td.scv b{color:var(--up)}
.jbar{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;margin:0 0 12px}
.jsrc,.jscope{display:flex;flex-wrap:wrap;gap:6px}
.jscope{margin:2px 0 10px}
.jform select{background:var(--raised);border:1px solid var(--bd);color:var(--ink);border-radius:8px;
  padding:7px 8px;font:inherit;font-size:13px;color-scheme:dark}
.jform input[type=time]{color-scheme:dark}
.jheatwrap{overflow-x:auto;-webkit-overflow-scrolling:touch;padding:2px 0 6px}
.jheat{display:inline-flex;flex-direction:column;gap:4px;min-width:max-content}
.jhmonths{display:flex;gap:3px;margin-left:34px;height:14px;font-size:12px;color:var(--ink-3)}
.jhmonths span{flex:none;white-space:nowrap;overflow:hidden}
.jhgrid{display:flex;gap:3px}
.jhdays{display:flex;flex-direction:column;gap:3px;width:31px;flex:none;font-size:12px;color:var(--ink-3)}
.jhdays span{height:13px;line-height:13px}
.jhcol{display:flex;flex-direction:column;gap:3px}
.jhcol i{display:block;width:13px;height:13px;border-radius:3px;cursor:pointer}
.jhcol i.fut{background:transparent!important;cursor:default}
.jhcol i.sel{outline:2px solid var(--accent);outline-offset:1px}
.jlegend{display:flex;align-items:center;justify-content:flex-end;gap:4px;flex-wrap:wrap;font-size:12px;color:var(--ink-3);margin-top:8px}
.jlegend i{display:inline-block;width:12px;height:12px;border-radius:3px}
.jcalhead{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:10px}
.jmonth{margin:0;font-size:15px;font-weight:700;color:var(--ink)}
.jcal{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:5px}
.jcal .wd{font-size:12px;color:var(--ink-3);text-align:center;padding:2px 0}
.jcal .jd{min-height:62px;min-width:0;border-radius:9px;border:1px solid var(--bd-soft);padding:5px 6px;
  display:flex;flex-direction:column;justify-content:space-between;cursor:pointer;background:rgba(255,255,255,.02)}
.jcal .jd.empty{border:0;background:transparent;cursor:default}
.jcal .jd .n{font-size:12px;color:var(--ink-3)}
.jcal .jd .v{font-size:12px;font-weight:700;color:var(--ink);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.jcal .jd .c{font-size:12px;color:var(--ink-2);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.jcal .jd.today .n{color:var(--accent);font-weight:700}
.jcal .jd.sel{outline:2px solid var(--accent);outline-offset:1px}
.jcal .jd.tint :is(.n,.v,.c){color:var(--jink)}      /* a tinted day: the type that reads best on its tint (jink) */
@media(max-width:600px){.jcal{gap:3px}.jcal .jd{min-height:46px;padding:3px 4px}.jcal .jd .c{display:none}.jcal .jd .v{font-size:12px}}
.jnotes{display:flex;flex-direction:column;gap:5px;font-size:12px;color:var(--ink-3);margin-top:12px}
.jnotes textarea{background:var(--raised);border:1px solid var(--bd);border-radius:10px;color:var(--ink);
  padding:8px 10px;font:inherit;font-size:13px;resize:vertical;min-height:44px}
.jactions{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-top:10px}
.jmsg{font-size:12.5px}
.jmuted{color:var(--ink-3);font-size:13px;margin:0}
.jbadge{display:inline-block;font-size:12px;font-weight:700;letter-spacing:.4px;text-transform:uppercase;
  border:1px solid var(--bd);border-radius:999px;padding:1px 7px;color:var(--ink-3)}
.jbadge.mine{color:var(--accent);border-color:rgba(77,148,232,.45)}
.jbadge.ai{color:#b07d15;border-color:rgba(176,125,21,.45)}
.jbadge.live{color:var(--up);border-color:rgba(76,175,80,.45)}
.tvframe{width:100%;height:calc(100vh - 230px);min-height:520px;border:0;border-radius:12px;background:#0b0e14}
#jdaytbl td:nth-child(-n+5),#jdaytbl th:nth-child(-n+5){text-align:left}
#jdaytbl td,#jdaytbl th{padding-left:6px;padding-right:6px}
#jdaytbl small{display:block;font-size:12px;color:var(--ink-3);font-weight:400;white-space:normal;max-width:280px}
#jdaytbl tfoot td{border-top:1px solid var(--bd);font-weight:700;color:var(--ink-2)}
#jdaytbl .jacts{display:flex;gap:4px;margin-top:4px}
#jdaytbl .jacts .lbtn{padding:3px 8px;font-size:12px}
/* The Journal (the user, 7 Oct 2026: "work on journal the numbers over there all too messy make it look good you use
   tables charts design like different kind for the data"): the period at a glance - headline figures and the running
   total drawn as a chart - then the statistics as bars and rows, where the result came from as tables and bars, the
   calendar full width, risk as figures and a range. */
.jhead{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px}
.jhead .eyebrow{margin:0}
.psum.jkpi{grid-template-columns:repeat(5,minmax(0,1fr));margin-top:14px}
.jkpi small{display:block;font-size:12px;color:var(--ink-3);margin-top:4px}
.jmini{display:block;height:4px;border-radius:2px;background:var(--bd-soft);margin-top:8px;overflow:hidden}
.jmini i{display:block;height:100%;background:var(--up)}
.psum.jkpi3{grid-template-columns:repeat(3,minmax(0,1fr));margin-top:4px}
.jeq{margin-top:4px;padding-top:12px;border-top:1px solid var(--bd-soft)}
.jeqtop{display:flex;justify-content:space-between;align-items:baseline;gap:10px;font-size:12px;color:var(--ink-3);margin-bottom:8px}
.jeqtop b{font-size:15px;font-variant-numeric:tabular-nums}
.jplot{position:relative;height:150px}
.jbars{position:relative;height:56px;margin-top:6px}
.jplot svg,.jbars svg{position:absolute;inset:0;width:100%;height:100%;overflow:visible}
.jbars rect{cursor:pointer}
.jx{display:flex;justify-content:space-between;gap:8px;font-size:12px;color:var(--ink-3);margin-top:6px;font-variant-numeric:tabular-nums}
.jsplitbar{display:flex;height:10px;border-radius:5px;overflow:hidden;background:var(--bd-soft);margin-top:4px}
.jsplitbar i{display:block;height:100%}
:is(.jsplitbar,.jtrack,.jhb) .up{background:var(--up)}
:is(.jsplitbar,.jtrack,.jhb) .dn{background:var(--down)}
.jsplitlbl{display:flex;justify-content:space-between;gap:8px;font-size:12px;color:var(--ink-3);margin-top:6px}
.jsplitlbl b{font-weight:700}
.jpair{display:grid;gap:8px;margin:16px 0 10px}
.jpr{display:grid;grid-template-columns:100px minmax(0,1fr) auto;align-items:center;gap:10px;font-size:12px;color:var(--ink-3)}
.jtrack{height:8px;border-radius:4px;background:var(--bd-soft);overflow:hidden}
.jtrack i{display:block;height:100%;border-radius:4px}
.jpr b{font-size:13px;font-variant-numeric:tabular-nums;min-width:76px;text-align:right}
.ntab.jkv td{padding:7px 0}
.ntab.jkv td:first-child{color:var(--ink-2)}
.ntab.jkv th{padding-left:0;padding-right:0}
.jhb{display:inline-block;width:56px;height:6px;border-radius:3px;background:var(--bd-soft);margin-right:8px;vertical-align:middle;
  overflow:hidden}
.jhb i{display:block;height:100%}
.jsub{font-size:12px;letter-spacing:.6px;text-transform:uppercase;color:var(--ink-3);font-weight:700;margin:16px 0 6px}
.jsub:first-child{margin-top:4px}
.jhours{display:flex;gap:6px}
.jhours > div{flex:1;min-width:0;display:flex;flex-direction:column;align-items:center}
.jhours .pos,.jhours .neg{height:48px;width:100%;display:flex;justify-content:center}
.jhours .pos{align-items:flex-end;border-bottom:1px solid var(--bd)}
.jhours .neg{align-items:flex-start}
.jhours i{display:block;width:70%;max-width:26px;border-radius:3px 3px 0 0}
.jhours .neg i{border-radius:0 0 3px 3px}
.jhours span{font-size:12px;color:var(--ink-3);margin-top:4px;font-variant-numeric:tabular-nums;white-space:nowrap}
.jrange{margin:14px 0 6px}
.jrtrack{position:relative;height:12px;border-radius:6px;background:var(--bd-soft);margin:10px 0 8px}
.jrtrack .band{position:absolute;top:0;bottom:0;opacity:.5}
.jrtrack .band.dn{background:var(--down);border-radius:6px 0 0 6px}
.jrtrack .band.up{background:var(--up);border-radius:0 6px 6px 0}
.jrtrack .zero{position:absolute;top:-4px;bottom:-4px;width:2px;margin-left:-1px;background:var(--ink-3)}
.jrtrack .mid{position:absolute;top:-3px;width:4px;height:18px;margin-left:-2px;border-radius:2px;background:var(--ink)}
.jrlbl{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px;font-size:12px;color:var(--ink-3)}
.jrlbl b{display:block;font-size:14px;font-variant-numeric:tabular-nums;margin-top:2px}
.jrlbl span:nth-child(2){text-align:center}
.jrlbl span:last-child{text-align:right}
@media (max-width:760px){
  .psum.jkpi{grid-template-columns:repeat(3,minmax(0,1fr));row-gap:14px}
  .psum.jkpi > div:nth-child(4){border-left:0;padding-left:0}
}
.rrcard{margin-top:12px;border:1px solid var(--bd);border-radius:12px;padding:12px 14px}
.rrcard:empty{display:none}
.rrsum{font-size:12.5px;color:var(--ink-2);line-height:1.65;margin:4px 0 10px}
.rrsum b{color:var(--ink)}
.rrtbl td,.rrtbl th{white-space:nowrap}
.rrtbl tr.exit td{background:rgba(255,255,255,.035)}
.wiftbl td:first-child{white-space:normal;min-width:150px}
@media (max-width:560px){
  /* Premium and rupees are what matter on a phone; the per-unit change is the
     difference of the two and would push the rupee column off the card. */
  .wiftbl td:first-child{min-width:0}
  .wiftbl th:nth-child(3),.wiftbl td:nth-child(3){display:none}
}
.riskline{font-size:12px;color:var(--ink-3);line-height:1.6;margin-top:8px}
.riskline:empty{display:none}
.riskline b{color:var(--ink-2)}
.riskline .ok{color:var(--up)} .riskline .warn{color:var(--warn)} .riskline .bad{color:var(--down)}
.xday{display:inline-block;margin-top:8px;font-size:12px;font-weight:650;color:var(--warn);
  border:1px solid color-mix(in srgb,var(--warn) 45%,transparent);border-radius:999px;padding:3px 10px}

/* The lots selector. Nothing here places an order, so this only scales the
   rupee column — it is a "what would that be worth to me" dial, not a size. */
.lots{display:flex;align-items:center;gap:7px;font-size:12px;color:var(--ink-3)}
.kdlots{display:flex;flex-wrap:wrap;align-items:center;gap:10px 22px;margin:4px 0 18px;font-size:13px;color:var(--ink-2)}
/* Figures as tables, not sentences (the user, 7 Oct 2026: "they dont look good numbers everythere ... using tables").
   Numbers right-aligned in tabular digits so a column of rupees lines up. */
.ntab{width:100%;border-collapse:collapse;font-size:13px;font-variant-numeric:tabular-nums}
.ntab th{font-size:12px;font-weight:600;letter-spacing:.4px;text-transform:uppercase;color:var(--ink-3);text-align:left;
  padding:4px 6px;border-bottom:1px solid var(--bd-soft, var(--bd))}
.ntab td{padding:5px 6px;border-bottom:1px solid var(--bd-soft, var(--bd));vertical-align:baseline}
.ntab tr:last-child td{border-bottom:0}
.ntab .r{text-align:right;white-space:nowrap}
.ntab small{display:block;font-size:12px;color:var(--ink-3);font-weight:400}
.ntab .big{font-size:20px;font-weight:500}
.kgrid3{display:grid;grid-template-columns:repeat(3,1fr);gap:6px;margin-top:8px;font-size:12px;color:var(--ink-3)}
.kgrid3 div{display:flex;flex-direction:column;align-items:flex-start}
.kgrid3 b{font-size:15px;color:var(--ink);font-variant-numeric:tabular-nums}
.rtab{margin:2px 0 6px}
.rtab td:first-child{color:var(--ink-2)}
.kdlots .kdl-h{font-weight:600;color:var(--ink-1, var(--ink));margin-right:4px}
.kdlots label{display:flex;align-items:center;gap:7px}
.kdlots select{background:var(--sunken);color:var(--ink);border:1px solid var(--bd);border-radius:6px;padding:3px 6px;font:inherit}
.kdlots .kdl-u{font-size:12px;color:var(--ink-3)}
.kdlots .kdl-msg{font-size:12px;color:var(--ink-3);flex-basis:100%}
.kdlots .kdl-row{display:flex;flex-wrap:wrap;align-items:center;gap:10px 22px;flex-basis:100%}
/* the trade settings: a row per index (7 Oct 2026) */
.kdlots{display:block;margin:6px 0 10px;position:relative}   /* holds the hidden .kdl-sr labels inside its scroll box */
.kdlots .kdl-head{display:flex;flex-wrap:wrap;align-items:baseline;gap:4px 12px;margin-bottom:6px}
.kdlots .kdl-sub{font-size:12px;color:var(--ink-3)}
.kdlots .kdl-tab{max-width:760px}
.kdlots .kdl-live small{display:inline;margin-left:4px;font-size:12px;color:var(--ink-3)}
.kdlots .kdl-tab select.kdl-on{color:var(--up);border-color:var(--up);font-weight:700}   /* live orders on: real money (beats every look's plain select) */
.kdlots .kdl-tab td{vertical-align:middle;padding:6px 10px 6px 0}
.kdlots .kdl-tab label{display:inline-flex}
.kdlots .kdl-sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}
.kdlots .kdl-q{display:inline;margin-left:8px;font-size:12px;color:var(--ink-3)}
.kdlots .kdl-u{margin-left:8px}
.kdlots .kdl-msg{display:block;margin-top:6px}
/* sellers above / support below (21 Oct 2026) - the Signal room box and the Dashboard */
.se-rows{margin-top:6px;display:flex;flex-direction:column;gap:6px}
#sigcpr:empty{display:none}
.se-r{display:flex;flex-wrap:wrap;align-items:baseline;gap:4px 8px;font-size:13px}
.se-l{flex-basis:100%;font-size:12px;color:var(--ink-3)}
.se-oi{color:var(--ink-2)}
.se-lv{white-space:nowrap;display:inline-block;margin-right:12px}
.kd-se .se-lv{display:block;margin:0 0 2px}
.se-u{font-size:12px;color:var(--ink-3)}
.se-say{margin:6px 0 0;font-size:13.5px;line-height:1.55;color:var(--ink-2)}
.kd-se tr.se-sayrow td{padding-top:0}
.kd-se tr:has(+ tr.se-sayrow) td{border-bottom:0}
.kd-se th small{display:block;font-size:12px;font-weight:400;letter-spacing:0;text-transform:none;color:var(--ink-3)}
.se-chg{font-size:12px}
.se-none{color:var(--ink-3)}
.se-tag{display:inline-block;font-size:12px;font-weight:700;padding:1px 7px;border-radius:999px;border:1px solid currentColor;margin-top:2px}
.se-tag.se-call{color:var(--down)}
.se-tag.se-put{color:var(--up)}
.kdsellers .kd-sub{font-size:12.5px;color:var(--ink-3);margin:2px 0 8px;line-height:1.5;max-width:760px}
/* the Market X-Ray (27 Oct 2026), a page of its own: the canvas fills its box, and the box is as tall as the index's
   stocks need (a row each, set by xrFit) - across a wide screen, down a phone's two columns */
.xr-box{position:relative;width:100%;height:460px}
.xr-box canvas.xr{display:block;width:100%;height:100%}
.xr-say{margin:8px 0 0;font-size:13px;line-height:1.5;color:var(--ink-2)}
.xr-idx{display:flex;flex-wrap:wrap;gap:8px;margin:8px 0 12px}
.xr-chip{font:inherit;font-size:13px;min-height:40px;padding:0 16px;border-radius:999px;border:1px solid var(--bd);
  background:transparent;color:var(--ink-2);cursor:pointer}
.xr-chip:hover{color:var(--ink);border-color:var(--ink-3)}
.xr-chip[aria-pressed="true"]{color:var(--ink);border-color:var(--accent);background:color-mix(in srgb,var(--accent) 14%,transparent)}
/* the big candle on the home pane (26 Oct 2026) - its own slot, every width */
.bcdash:empty{display:none}
.bcdash{margin:10px 0 14px;padding:12px 14px;border:1px solid var(--bd);border-radius:10px;background:var(--surface)}
.bcdash .bc-h{font-size:15px;font-weight:600;color:var(--ink)}
.bcdash .bc-sub{font-size:12.5px;color:var(--ink-3);line-height:1.5;margin:2px 0 6px;max-width:760px}
.bcdash .bc-row{display:grid;grid-template-columns:1fr auto;gap:2px 12px;padding:8px 0;border-top:1px solid var(--bd-soft);
  font-size:13.5px;align-items:baseline}
.bcdash .bc-res{text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums;font-weight:600}
.bcdash .bc-say,.bcdash .bc-trade{grid-column:1 / -1;color:var(--ink-2);line-height:1.45}
.bcdash .bc-trade{font-variant-numeric:tabular-nums}
/* seven columns since the big candle's (26 Oct 2026): the table scrolls inside its card, never the page */
#kdlots{overflow-x:auto}
.kdsellers .kd-se td{vertical-align:baseline}
/* the option chain's sellers / support ladder (21 Oct 2026) */
.ocse{margin:10px 0 14px;padding:12px 14px;border:1px solid var(--bd);border-radius:10px;background:var(--surface)}
.ocse-h{font-size:15px;font-weight:600;color:var(--ink);margin-bottom:6px}
.ocse svg.ocl{display:block;max-width:100%;height:auto}
.ocl .ocl-h{font-size:12px;fill:var(--ink-3)}
.ocl .ocl-k{font-size:12px;fill:var(--ink-2);font-variant-numeric:tabular-nums}
.ocl .ocl-k.on{fill:var(--ink);font-weight:700}
.ocl .ocl-call{fill:var(--down);opacity:.28}
.ocl .ocl-put{fill:var(--up);opacity:.28}
.ocl .ocl-call.on,.ocl .ocl-put.on{opacity:.9}
.ocl .ocl-lab{font-size:12px;font-weight:700}
.ocl .ocl-lab.call{fill:var(--down)}
.ocl .ocl-lab.put{fill:var(--up)}
.ocl .ocl-spot{stroke:var(--accent);stroke-width:1.5;stroke-dasharray:5 4}
.ocl .ocl-spotl{font-size:12px;fill:var(--accent);font-weight:700}
.ocse-n{margin:6px 0 0;font-size:12.5px;line-height:1.5;color:var(--ink-3)}
/* an open trade on the drawing (22 Oct 2026): its strike ringed, its target and stop as lines; every label on a small
   background of its own so a line under it is hidden */
.ocl .ocl-mine{fill:none;stroke:var(--accent);stroke-width:2}
.ocl .ocl-k.mine{fill:var(--accent);font-weight:700}
.ocl .ocl-bg{fill:var(--surface)}
.ocl .ocl-tl{stroke-width:1.5}
.ocl .ocl-tl.tgt{stroke:var(--up)}
.ocl .ocl-tl.stp{stroke:var(--down)}
.ocl .ocl-tl.off{stroke-dasharray:2 3}
.ocl .ocl-tlab{font-size:12px;font-weight:700}
.ocl .ocl-tlab.tgt{fill:var(--up)}
.ocl .ocl-tlab.stp{fill:var(--down)}
.ocse-tr{color:var(--accent);font-weight:600}
/* who moved at a strike (22 Oct 2026): buyers in the accent colour, sellers in their side's; filled = came in, outlined = left */
.ocl .ocl-who{fill:var(--accent);fill-opacity:.16;stroke:var(--accent);stroke-width:1}
.ocl .ocl-who.call{fill:var(--down);stroke:var(--down)}
.ocl .ocl-who.put{fill:var(--up);stroke:var(--up)}
.ocl .ocl-who.out{fill:var(--surface);fill-opacity:1;stroke-dasharray:3 2}
.ocl .ocl-whot{fill:var(--accent);font-size:12px;font-weight:700}
.ocl .ocl-whot.call{fill:var(--down)}
.ocl .ocl-whot.put{fill:var(--up)}
.ocl .ocl-whot.out{font-weight:500}
.bu-lean{display:flex;flex-wrap:wrap;align-items:center;gap:6px 10px;margin:4px 0 8px;font-size:13px}
.bu-l{color:var(--ink-2);font-weight:600}
.bu-bar{display:flex;flex:1 1 140px;min-width:120px;max-width:320px;height:8px;border-radius:4px;overflow:hidden;background:var(--sunken)}
.bu-bar i{display:block;height:100%}
.bu-bar i.up{background:var(--up)}
.bu-bar i.dn{background:var(--down)}
.bu-v{display:flex;gap:10px;font-variant-numeric:tabular-nums}
.bu-v .up{color:var(--up)}
.bu-v .dn{color:var(--down)}
.bu-n{color:var(--ink-3)}
/* the key to the pills (22 Oct 2026) - small, the same pills as the drawing */
.bu-key{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:3px 14px;margin:0 0 8px;padding:7px 10px;
  border:1px solid var(--bd-soft);border-radius:8px;font-size:12px;line-height:1.45;color:var(--ink-2)}
.bu-key .bu-ki{display:flex;align-items:baseline;gap:6px;min-width:0}
.bu-key .bu-kp{flex:0 0 auto;font-style:normal;font-weight:700;font-size:12px;line-height:1;padding:2px 7px;border-radius:8px;
  border:1px solid var(--accent);color:var(--accent);background:color-mix(in srgb,var(--accent) 14%,transparent)}
.bu-key .bu-kp.s{border-color:var(--ink-3);color:var(--ink-2);background:color-mix(in srgb,var(--ink-3) 14%,transparent)}
.bu-key .bu-kp.out{border-style:dashed;background:transparent;font-weight:500}
.bu-key .bu-kc{grid-column:1 / -1;color:var(--ink-3)}
.se-say.se-trade{color:var(--ink)}
table.chain td.k .kmark{display:block;font-size:12px;font-weight:700;line-height:1.1}
table.chain td.k .kmark.sell{color:var(--down)}
table.chain td.k .kmark.supp{color:var(--up)}
@media(max-width:640px){
  .kdsellers .kd-se thead{display:none}
  .kdsellers .kd-se,.kdsellers .kd-se tbody{display:block;width:100%}
  .kdsellers .kd-se tr{display:grid;grid-template-columns:1fr auto;gap:6px 12px;padding:10px 0;border-bottom:1px solid var(--bd-soft)}
  .kdsellers .kd-se td{padding:0;border:0;text-align:left}
  .kdsellers .kd-se td[data-th^="Sellers"],.kdsellers .kd-se td[data-th^="Support"]{grid-column:1 / -1}
  .kdsellers .kd-se tr.se-sayrow{display:block;padding-top:0}
  .kdsellers .kd-se tr:has(+ tr.se-sayrow){border-bottom:0;padding-bottom:4px}
  .kdsellers .kd-se td[data-th]::before{content:attr(data-th);display:block;font-size:12px;font-weight:700;letter-spacing:.5px;
    text-transform:uppercase;color:var(--ink-3);margin-bottom:3px}
}
.kdlots .kdl-vn{display:block;margin-top:3px;font-size:12px;color:var(--ink-3)}
/* on a phone each index is a small card - its name, then lots / system / live orders labelled - rather than a table
   wider than the screen (20 Oct 2026: the live-orders dropdown was cut off at the edge) */
@media(max-width:640px){
  .kdlots .kdl-tab thead{display:none}
  .kdlots .kdl-tab,.kdlots .kdl-tab tbody{display:block;width:100%}
  .kdlots .kdl-tab tr{display:grid;grid-template-columns:auto 1fr;gap:8px 14px;padding:10px 0;border-bottom:1px solid var(--bd-soft)}
  .kdlots .kdl-tab td{padding:0;border:0}
  .kdlots .kdl-tab td:first-child{grid-column:1 / -1}
  .kdlots .kdl-tab td[data-th]::before{content:attr(data-th);display:block;font-size:12px;font-weight:700;letter-spacing:.5px;
    text-transform:uppercase;color:var(--ink-3);margin-bottom:4px}
  .kdlots .kdl-tab td.kdl-live{grid-column:1 / -1}
}
/* the Positions page */
.kposcard .kposn{font-size:12px;color:var(--ink-3);text-transform:none;letter-spacing:0;font-weight:400;margin-left:8px}
.kposcard .dashbulk{display:flex;flex-wrap:wrap;gap:8px;margin:0}
.scrwrap.kposwrap{max-height:none}      /* a page of its own: every position shows, no inner scroll */
.psum.kpossum{grid-template-columns:repeat(4,minmax(0,1fr));margin:14px 0 6px}
.psum.kpossum small{display:block;font-size:12px;color:var(--ink-3);margin-top:4px}
.kposwrap table.kd-pos{width:100%;border-collapse:collapse;font-size:14px;font-variant-numeric:tabular-nums;margin-top:8px}
.kposwrap .kd-pos th{text-align:left;font-size:12px;font-weight:600;letter-spacing:.5px;text-transform:uppercase;color:var(--ink-3);
  padding:8px 10px;border-bottom:1px solid var(--bd);background:var(--raised)}
.kposwrap .kd-pos td{padding:11px 10px;border-bottom:1px solid var(--bd-soft)}
.kposwrap .kd-pos .r{text-align:right;white-space:nowrap}
.kposwrap .kd-pos .kd-closed td{color:var(--ink-2)}
.kposwrap .kd-pos .kd-when{font-size:12px;color:var(--ink-3);margin-top:2px;font-weight:400}
.kposwrap .kd-pos tfoot td{padding:8px 10px;font-weight:600;border-bottom:0}
.kposwrap .kd-pos .jbadge{margin-left:6px;vertical-align:1px}
.kposwrap .kd-posnone{margin-top:8px;font-size:13px;color:var(--ink-3)}
.kposwrap .kpos-bars{display:flex;flex-wrap:wrap;gap:8px 18px;align-items:center;margin:6px 0 4px}
.kposwrap .kpos-tabs{margin:0}
.kposwrap .kpos-tab{min-height:40px}
.kposwrap .kpos-tab .kd-posn2{margin-left:4px}
.kposwrap .kpos-tab.on .kd-posn2{background:var(--surface)}
.kposwrap .kd-posn2{display:inline-block;min-width:22px;margin-left:6px;padding:0 7px;border-radius:999px;font-size:12px;text-align:center;background:var(--raised);color:var(--ink-2)}
.kposwrap .kd-pos .kd-strk{display:none}
/* a phone: the strike under the index rather than a column of its own, so the result stays on screen */
@media (max-width:560px){
  .kposwrap table.kd-pos{font-size:13px}
  .kposwrap .kd-pos th,.kposwrap .kd-pos td{padding:9px 5px}
  .kposwrap .kd-pos th:nth-child(2),.kposwrap .kd-pos tbody td:nth-child(2),.kposwrap .kd-pos .kd-tfs{display:none}
  .kposwrap .kd-pos .kd-strk{display:block;margin-top:3px}
  .kposwrap .kd-pos .jbadge{margin-left:4px}
}
@media (max-width:760px){
  .psum.kpossum{grid-template-columns:repeat(2,minmax(0,1fr));row-gap:14px}
  .psum.kpossum > div:nth-child(3){border-left:0;padding-left:0}
}
.jbadge.tr{color:#7a5af8;border-color:rgba(122,90,248,.45)}
.jbadge.tv{color:#4078f2;border-color:rgba(64,120,242,.45)}
.jbadge.cm{color:#c2410c;border-color:rgba(194,65,12,.45)}
.jbadge.bc{color:#7c3aed;border-color:rgba(124,58,237,.45)}
.lotqty{font-size:12px;color:var(--ink-2);font-weight:600;font-variant-numeric:tabular-nums;white-space:nowrap}
.lots select{background:var(--sunken);color:var(--ink);border:1px solid var(--bd);
  border-radius:var(--r-sm);padding:4px 7px;font-size:12px;font-family:inherit}

/* The indicator panel — the same readings the desktop app shows down its
   right-hand side, as a bar each side of centre so agreement and dissent are
   the same shape in both directions. */
.gauges{margin-top:16px;border-top:1px solid var(--bd-soft);padding-top:6px}
.gauges .gh{margin:8px 0 4px}
.gauge{display:grid;grid-template-columns:88px 1fr 96px;gap:12px;
  align-items:center;padding:8px 0;border-bottom:1px solid var(--bd-soft)}
.gauge:last-child{border-bottom:0}
.gauge .gn{font-size:12.5px;color:var(--ink-2);font-weight:600}
.gauge .gt{height:5px;border-radius:3px;background:var(--bd-soft);
  position:relative;overflow:hidden}
.gauge .gt i{position:absolute;top:0;height:100%;border-radius:3px;
  transition:left .35s ease,width .35s ease,background .25s ease}
.gauge .gt u{position:absolute;top:-2px;bottom:-2px;left:50%;width:1px;
  background:var(--bd);transform:translateX(-.5px)}
.gauge .gv{text-align:right;font-size:12.5px;font-weight:650;
  font-variant-numeric:tabular-nums}
.gnote{color:var(--ink-3);font-size:12px;margin-top:9px}
/* the forward test's scorecard (ftBox): the demo's own record vs the 3-year test, and the guard's state */
.ftbox{border:1px solid var(--bd);border-radius:8px;padding:10px 12px;margin:10px 0}
.ftbox .ft-h{font-size:12px;font-weight:650;letter-spacing:.6px;text-transform:uppercase;color:var(--ink-2);margin-bottom:8px}
.ftbox .ft-h span{font-weight:400;letter-spacing:0;text-transform:none;color:var(--ink-3);margin-left:6px}
.ftbox .ft-r{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px}
.ftbox .l{font-size:12px;color:var(--ink-3);text-transform:uppercase;letter-spacing:.4px}
.ftbox .v{font-size:17px;font-weight:600;font-variant-numeric:tabular-nums;margin-top:2px}
.ftbox .ft-s{font-size:12px;color:var(--ink-3);margin-top:8px}
@media (max-width:560px){.ftbox .ft-r{grid-template-columns:repeat(2,minmax(0,1fr))}}

/* The three boxes across the top: where the market is, what it has done
   today, and how much of the rule set agrees. */
/* ---------- the market map ---------- */
/* A treemap: each constituent's box sized by its index weight and coloured by
   its move today. Absolutely-positioned divs rather than a canvas, because
   these need to be hoverable, selectable and readable by a screen reader —
   a canvas would be a picture of a table. */
.mapwrap{position:relative;background:var(--sunken);border:1px solid var(--bd);
  border-radius:var(--r-sm);overflow:hidden;height:460px;margin-top:4px}
@media(max-width:640px){.mapwrap{height:340px}}
.mtile{position:absolute;overflow:hidden;border:1px solid rgba(0,0,0,.35);
  display:flex;flex-direction:column;justify-content:center;align-items:center;
  padding:2px;transition:background-color .4s ease}
.mtile b{font-size:12px;font-weight:700;line-height:1.15;letter-spacing:-.2px;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:100%}
.mtile i{font-size:12px;font-style:normal;font-variant-numeric:tabular-nums;
  line-height:1.2;opacity:.92}
.mtile.tiny b{font-size:12px} .mtile.tiny i{display:none}
.mtile.mini b{display:none} .mtile.mini i{display:none}
.mapbar{display:flex;align-items:center;gap:14px;flex-wrap:wrap;
  font-size:12px;color:var(--ink-3);margin-top:10px}
.mapbar b{color:var(--ink-2);font-weight:650}
.mapbar .w{font-variant-numeric:tabular-nums;font-weight:700}
.maplegend{display:flex;align-items:center;gap:6px;margin-left:auto}
.maplegend span{font-size:12px}
.maplegend .sw{width:52px;height:8px;border-radius:2px;
  background:linear-gradient(90deg,#ef5570,#242429,#2be08a)}

/* ---------- the world markets strip ---------- */
/* Two identical copies of the row slide left together; when the first has
   fully passed, the animation restarts and the second is exactly where the
   first began, so the seam never shows. CSS rather than a scroll timer,
   which keeps it on the compositor and off the main thread — this must not
   compete with the tick loop for frames. */
.ticker{position:relative;overflow:hidden;border-bottom:1px solid var(--bd);
  background:var(--surface);height:38px}
.ticker:hover .tk-track{animation-play-state:paused}
.tk-track{display:flex;width:max-content;align-items:center;height:38px;
  /* Duration scales with how much is in the strip — a fixed time would make
     a long list sprint and a short one crawl. Set from JS as --tkdur. */
  animation:tkslide var(--tkdur,150s) linear infinite}
@keyframes tkslide{from{transform:translateX(0)}to{transform:translateX(-50%)}}
@media(prefers-reduced-motion:reduce){
  /* Motion someone did not ask for, in their peripheral vision, all day. */
  .tk-track{animation:none}
  .ticker{overflow-x:auto}
}
.tk{display:inline-flex;align-items:baseline;gap:7px;padding:0 18px;
  font-size:12.5px;white-space:nowrap;border-right:1px solid var(--bd-soft)}
.tk .n{color:var(--ink-2);font-weight:650;letter-spacing:.2px}
.tk .p{color:var(--ink);font-variant-numeric:tabular-nums;font-weight:600}
.tk .c{font-size:12px;font-variant-numeric:tabular-nums;font-weight:600}
.tk .dot{width:5px;height:5px;border-radius:50%;flex:none;align-self:center}
/* Marks where the Indian block ends and the world block begins, so the strip
   reads as two lists rather than one long undifferentiated one. */
.tk-sep{display:inline-flex;align-items:center;padding:0 16px;font-size:12px;
  font-weight:800;letter-spacing:1.2px;color:var(--ink-3);white-space:nowrap;
  border-right:1px solid var(--bd-soft)}

/* ---------- the welcome bar ---------- */
.welcome{display:flex;align-items:flex-end;justify-content:space-between;
  gap:18px;flex-wrap:wrap;margin-top:16px;margin-bottom:2px}
.welcome .eyebrow{margin:0 0 6px}
.welcome h1{font-size:clamp(21px,2.6vw,28px);line-height:1.15;margin:0;
  letter-spacing:-.5px;font-weight:700}
.welcome .who{color:var(--accent)}
.welcome .said{color:var(--ink-2);font-size:13.5px;margin:5px 0 0}
.welcome .acts{display:flex;gap:8px;flex-wrap:wrap;flex:none}

.top3{display:grid;grid-template-columns:1.15fr 1.35fr .8fr;gap:14px;
  margin-top:14px}
.top3 .card{padding:16px 18px 18px}
@media(max-width:900px){.top3{grid-template-columns:1fr}}
.spark{width:100%;height:64px;display:block;margin-top:8px}
.sparkrange{display:flex;justify-content:space-between;font-size:12px;
  color:var(--ink-3);font-variant-numeric:tabular-nums;margin-top:2px}
.daymove{display:flex;align-items:baseline;gap:9px;flex-wrap:wrap}
.daymove .big{font-size:25px;font-weight:700;letter-spacing:-.6px;
  font-variant-numeric:tabular-nums}
.daymove .pct{font-size:14px;font-weight:600}
.ring{display:flex;flex-direction:column;align-items:center;gap:4px;padding-top:4px}
.ring svg{display:block}
.ring .lab{font-size:12px;color:var(--ink-3)}
.ring .sub2{font-size:12px;color:var(--ink-3);text-align:center}
.ringtxt{font-size:22px;font-weight:700;fill:var(--ink);
  font-variant-numeric:tabular-nums}
/* The arc grows into place rather than snapping, so a change of confidence
   between polls reads as a movement instead of a different number. */
.ringarc{transition:stroke-dashoffset .5s ease, stroke .3s ease}

/* ---------- the ticket ---------- */
.thead{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:2px}
.thead .eyebrow{margin:0}
.badge{font-size:12px;font-weight:800;letter-spacing:.7px;padding:4px 10px;
  border-radius:999px;border:1px solid transparent;white-space:nowrap}
.badge.open{background:#122017;border-color:#1f4a2c;color:#7ed492}
.badge.hold{background:#1c1710;border-color:#3a2f18;color:#e0a93a}
.badge.prev{background:var(--raised);border-color:var(--bd);color:var(--ink-3)}
.tclear{margin-left:auto}
.tskip{color:var(--warn);border-color:rgba(242,163,61,.45)}
.tlive{margin-left:8px}
.xpick{position:fixed;inset:0;background:rgba(0,0,0,.45);display:flex;align-items:center;justify-content:center;z-index:9999;padding:16px}
.xpick-box{background:var(--surface);color:var(--ink);border:1px solid var(--bd);padding:18px;border-radius:12px;
  max-width:460px;width:100%;display:flex;flex-direction:column;gap:8px;box-sizing:border-box}
.xpick-box h3{margin:0;font-size:16px}.xpick-box p{margin:0 0 4px;font-size:14px;color:var(--ink-2)}
.xpick-a{text-align:left;padding:10px 12px;white-space:normal}
#tlive.on,#ailive.on{background:#7a1f2e;border-color:#b83a4f;color:#fff}
#ailive{margin-left:8px}
.ailivestat{font-size:12px;color:var(--ink-2);margin-top:8px;padding:6px 10px;border-radius:8px;
  background:var(--raised);border:1px solid var(--bd);line-height:1.5}
.ailivestat.err{color:var(--down);border-color:rgba(239,85,112,.45)}
.livestat{font-size:12px;color:var(--ink-2);margin-top:6px;padding:6px 10px;border-radius:8px;
  background:var(--raised);border:1px solid var(--bd);line-height:1.5}
.livestat.err{color:var(--down);border-color:rgba(239,85,112,.45)}
.livestat .lnote,.ailivestat .lnote{margin-top:4px;color:var(--ink-3)}
.livestat .ntab,.ailivestat .ntab{font-size:12px}
.contract{font-size:13px;color:var(--ink-2);margin-top:4px}
.contract b{color:var(--ink)}
.issued{font-size:12px;color:var(--ink-3);margin-top:3px}
/* An open ticket's figures as a position panel, not a wall of boxes (the user, 7 Oct 2026: "reward risk entry ...
   they are all boxes it should look good"): entry, now and the result large and unboxed on one line, the rest as
   label / value rows - two columns wide, one on a phone. */
.tstats{margin-top:14px;padding-top:12px;border-top:1px solid var(--bd-soft)}
.psum{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));column-gap:16px;padding-bottom:12px}
/* why the market is shut today (session_note) - first thing on the Dashboard */
.kd-note{display:flex;flex-direction:column;gap:4px;margin:0 0 14px;padding:12px 14px;border:1px solid var(--bd);border-left:4px solid var(--warn);border-radius:10px;background:var(--raised)}
.kd-note b{font-size:15px;color:var(--ink)}
.kd-note span{font-size:13.5px;line-height:1.5;color:var(--ink-2)}
.kd-note small{font-size:12.5px;color:var(--ink-3)}
.kd-note-special{border-left-color:var(--up)}
.kd-note-weekend{border-left-color:var(--bd)}
/* GATE TRACKS + TODAY'S MOVERS on the Dashboard (16 Oct 2026) - one track per index: each check before a ticket as a
   dot on a line, passed ones filled, the first unmet one the HOLD, the rest not reached yet */
.trendnote{margin-top:6px;font-size:12px;color:var(--ink-3);line-height:1.45}
.gt-h,.mv-h{margin:22px 0 2px;font-size:15px;color:var(--ink-2)}
.gt-h small,.mv-h small{font-size:12px;color:var(--ink-3);margin-left:8px}
.gt-row{display:grid;grid-template-columns:minmax(0,1fr) auto;grid-template-areas:"name stage" "track track";
  gap:12px 14px;align-items:start;padding:14px 4px;border-bottom:1px solid var(--bd-soft);cursor:pointer}
.gt-name{grid-area:name} .gt-stage{grid-area:stage} .gt-track{grid-area:track}
.gt-row:hover{background:var(--raised)}
.gt-name b{font-size:14px;margin-right:8px}
.gt-name small{font-size:12px;color:var(--ink-3)}
.gt-track{list-style:none;margin:0;padding:0;display:grid;grid-auto-flow:column;grid-auto-columns:minmax(0,1fr);position:relative}
.gt-track li{position:relative;text-align:center;padding-top:20px;font-size:12px;color:var(--ink-3);line-height:1.3;min-width:0}
.gt-track li::before{content:"";position:absolute;top:6px;left:0;right:0;height:2px;background:var(--bd)}
.gt-track li:first-child::before{left:50%}
.gt-track li:last-child::before{right:50%}
.gt-track li.gt-done::before{background:var(--up)}
.gt-track li i{position:absolute;top:0;left:50%;width:14px;height:14px;margin-left:-7px;border-radius:50%;
  border:2px solid var(--bd);background:var(--bg,transparent);box-sizing:border-box}
.gt-track li.gt-done i{background:var(--up);border-color:var(--up)}
.gt-track li.gt-hold i{border-color:var(--warn);background:var(--warn);box-shadow:0 0 0 4px color-mix(in srgb,var(--warn) 25%,transparent)}
.gt-track li.gt-hold{color:var(--ink)}
.gt-track li.gt-met i{border-color:var(--up)}
.gt-track li span{display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;padding:0 3px}
.gt-stage{text-align:right}
.gt-stage b{display:inline-block;font-size:12px;font-weight:600;letter-spacing:.4px;text-transform:uppercase;padding:3px 8px;
  border-radius:4px;border:1px solid currentColor}
.gt-stage small{display:block;font-size:12px;color:var(--ink-3);margin-top:5px;line-height:1.4;max-width:300px;margin-left:auto}
.gt-up{color:var(--up)} .gt-warn{color:var(--warn)} .gt-mute{color:var(--ink-3)}
.mv-bar{display:flex;gap:6px;margin:8px 0 4px;flex-wrap:wrap}
.mv-cols{display:grid;grid-template-columns:1fr 1fr;gap:24px}
.mv-cols h3{font-size:12px;font-weight:600;letter-spacing:.5px;text-transform:uppercase;color:var(--ink-3);margin:8px 0 4px}
.mv-r{display:grid;grid-template-columns:110px minmax(0,1fr) 64px;gap:10px;align-items:center;padding:6px 0;
  border-bottom:1px solid var(--bd-soft);font-size:13px}
.mv-r small{display:block;font-size:12px;color:var(--ink-3);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.mv-r .mv-b{height:6px;border-radius:3px}
.mv-r .r{text-align:right;font-variant-numeric:tabular-nums}
.mv-note{font-size:12px;color:var(--ink-3);margin-top:8px}
#kdgates .gt-row:last-child{border-bottom:0}
.kdmov .mv-h{margin-top:0}
@media (max-width:700px){
  .gt-stage small{max-width:190px}
  .mv-cols{grid-template-columns:1fr;gap:4px}
}
.psum > div + div{border-left:1px solid var(--bd-soft);padding-left:16px}
.psum span,.pdet span{font-size:12px;color:var(--ink-3)}
.psum span{display:block;letter-spacing:.6px;text-transform:uppercase;font-weight:700}
.psum b{display:block;font-size:22px;font-weight:700;letter-spacing:-.4px;margin-top:4px;font-variant-numeric:tabular-nums;
  white-space:nowrap}
/* the details under the headline, as small figures in one aligned grid - label above, value below (16 Oct 2026: the user,
   "they are lot of text ... it doesnt look its aligned"); they wrap to whole cells, never a half-empty row of pairs */
.pdet{display:grid;grid-template-columns:repeat(auto-fill,minmax(132px,1fr));gap:2px 20px;border-top:1px solid var(--bd-soft);
  padding-top:10px}
.pdet > div{display:block;padding:4px 0 6px;min-width:0}
.pdet span{display:block;text-transform:uppercase;letter-spacing:.5px;font-weight:600}
.pdet b{display:block;font-size:14px;font-weight:600;font-variant-numeric:tabular-nums;margin-top:3px;white-space:nowrap;
  overflow:hidden;text-overflow:ellipsis}
@media (max-width:560px){
  .pdet{grid-template-columns:repeat(2,minmax(0,1fr))}
  .psum{column-gap:10px}
  .psum > div + div{padding-left:10px}
  .psum b{font-size:18px}
}
.tstat .l{font-size:12px;letter-spacing:.6px;text-transform:uppercase;
  color:var(--ink-3);font-weight:700}
.tstat .v{font-size:19px;font-weight:700;letter-spacing:-.4px;margin-top:3px;
  font-variant-numeric:tabular-nums}
.conf{margin-top:12px;font-size:13px;color:var(--ink-2);display:flex;flex-wrap:wrap;align-items:baseline;gap:8px}
.conf b{font-size:19px;color:var(--ink);font-variant-numeric:tabular-nums}
.conf span{font-size:12px;color:var(--ink-3)}
/* The bull case / bear case the desk wrote before an entry - asked for on 22 Sep
   2026 so a one-sided argument is visible, not just the reason it settled on. */
.cases{margin-top:10px;display:flex;flex-direction:column;gap:6px}
.cases .c{font-size:12.5px;line-height:1.5;color:var(--ink-2);padding-left:10px;border-left:3px solid var(--bd)}
.cases .c b{color:var(--ink);font-weight:700;margin-right:5px}
.cases .c.bull{border-color:var(--up)}
.cases .c.bull b{color:var(--up)}
.cases .c.bear{border-color:var(--down)}
.cases .c.bear b{color:var(--down)}
.whyhold{font-size:13px;color:var(--ink-2);margin-top:12px;line-height:1.65;
  background:var(--surface);border:1px solid var(--bd-soft);
  border-radius:var(--r-sm);padding:11px 13px}
/* a hold that is a clock: the reason, and the time left ticking beside it */
.whyhold.clock{display:flex;align-items:baseline;justify-content:space-between;gap:6px 18px;flex-wrap:wrap}
.whyhold .holdclock{font-size:20px;font-weight:600;font-variant-numeric:tabular-nums;color:var(--warn);white-space:nowrap}
.whyhold .holdclock small{font-size:12px;font-weight:400;color:var(--ink-3)}
.rung .k .tick{display:block;color:var(--up);font-weight:600;letter-spacing:0;margin-top:1px}
.rung.done .k{color:var(--up)}

/* ---------- the session strip ---------- */
.session{display:flex;align-items:center;gap:12px;flex-wrap:wrap;
  margin-top:14px;padding:14px 16px;background:var(--surface);
  border:1px solid var(--bd);border-radius:var(--r)}
.session .lbl{font-size:12px;letter-spacing:.7px;text-transform:uppercase;
  color:var(--ink-3);font-weight:700;flex:none}
.chips{display:flex;gap:7px;flex-wrap:wrap;flex:1}
.chip2{font-size:12px;font-weight:650;padding:4px 11px;border-radius:999px;
  border:1px solid var(--bd);background:var(--raised);
  font-variant-numeric:tabular-nums;
  /* The chips change as prices move; a hard cut between colours reads as a
     flicker, so the change is eased instead. */
  transition:color .3s ease,border-color .3s ease}
.today{text-align:right;flex:none}
.today .n{font-size:22px;font-weight:700;letter-spacing:-.5px;
  font-variant-numeric:tabular-nums}
.today .d{font-size:12px;color:var(--ink-3);margin-top:1px}
.feedline{font-size:12px;color:var(--ink-3);margin-top:9px;
  display:flex;flex-wrap:wrap;gap:0 14px}
.feedline span{white-space:nowrap}
@media(max-width:640px){.session{flex-direction:column;align-items:stretch}
  .today{text-align:left}}

.ladder{margin-top:12px;border-top:1px solid var(--bd-soft);padding-top:14px}
.rung{display:flex;align-items:center;gap:12px;padding:7px 0;
  border-bottom:1px solid var(--bd-soft)}
.rung:last-child{border-bottom:0}
.rung .k{width:88px;font-size:12px;font-weight:700;letter-spacing:.5px;color:var(--ink-3)}
.rung .bar{flex:1;height:4px;border-radius:2px;background:var(--bd-soft);overflow:hidden}
.rung .bar i{display:block;height:100%;border-radius:2px;
  transition:width .45s ease-out}
.rung .n{width:92px;text-align:right;font-size:14.5px;font-weight:650;
  font-variant-numeric:tabular-nums}
.rung .rs{width:104px;text-align:right;font-size:12px;color:var(--ink-3);
  font-variant-numeric:tabular-nums}
.rung .od{width:52px;text-align:right;font-size:12px;opacity:.9;
  font-variant-numeric:tabular-nums}
/* On a phone the money is what matters (the user, 4 Oct 2026: "i dont see how much i get for targets and
   how much i loose for stop loss") - it used to be the column dropped here. The progress bar goes instead,
   and the label takes what room is left: level, chance and money all fit a 375px screen. */
@media(max-width:560px){
  .rung{gap:8px}
  .rung .bar{display:none}
  .rung .k{flex:1;width:auto;min-width:0}
  .rung .n{width:auto;min-width:74px;font-size:14px}
  .rung .od{width:36px}
  .rung .rs{width:auto;min-width:70px;font-weight:650}
}

/* ---------- chart ---------- */
.chartwrap{background:var(--bg);border:1px solid var(--bd);
  border-radius:var(--r-sm);margin-top:4px;overflow:hidden}
.chartbar{display:flex;justify-content:space-between;align-items:center;gap:10px;
  padding:7px 10px;border-bottom:1px solid var(--bd-soft);flex-wrap:wrap}
.chartlegend{display:flex;gap:13px;font-size:12px;color:var(--ink-3);
  flex-wrap:wrap;font-variant-numeric:tabular-nums;align-items:center}
.chartlegend b{color:var(--ink);font-weight:650}
.chartlegend .o{color:var(--ink-2)}
.chartctl{display:flex;gap:5px;flex:none}
.chartkeys{display:flex;flex-wrap:wrap;gap:4px 14px;padding:5px 10px;font-size:12px;color:var(--ink-3);
  border-bottom:1px solid var(--bd-soft)}
.chartkeys:empty{display:none}
.chartkeys span{display:inline-flex;align-items:center}
.rngbar{display:block;position:relative;height:6px;border-radius:3px;background:var(--bd);margin:12px 0 9px}
.rngbar i{position:absolute;top:-4px;width:4px;height:14px;margin-left:-2px;border-radius:2px;background:var(--ink)}
.chartctl .lbtn{padding:3px 10px;font-size:12px;line-height:1.5}
#cv{display:block;width:100%;height:430px}
/* the chart's box: the library draws inside #cv; the open ticket's P&L and the empty state sit over it (8 Oct 2026) */
.cvbox{position:relative}
.cvcpr{margin:8px 2px 0;font-size:13px;line-height:1.55;color:var(--ink-2)}
.cvcpr:empty{display:none}
.cvcpr b{color:var(--ink)}
.cvcpr .cvcpr-k{display:inline-block;margin:0 4px;padding:0 7px;border-radius:999px;font-size:12px;font-weight:700;background:var(--raised);color:var(--ink-2)}
.cvbadge{position:absolute;left:8px;top:6px;z-index:3;padding:4px 9px;border-radius:7px;font-size:12px;font-weight:600;
  pointer-events:none;white-space:nowrap;max-width:calc(100% - 90px);overflow:hidden;text-overflow:ellipsis}
.cvbadge[hidden],.cvwait[hidden]{display:none}
.cvwait{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;color:var(--ink-3);
  font-size:13px;pointer-events:none}
/* Zerodha's own chart, as a link: a pill like the buttons beside it */
a.lbtn.kitebtn{display:inline-flex;align-items:center;text-decoration:none}
a.lbtn.kitebtn[hidden]{display:none}
a.lbtn.kitebtn::after{content:"\2197";margin-left:5px;font-weight:400}
/* a desktop: the price pane has room, with RSI, MACD and ADX under it (7 Oct 2026: "check the chart tab layout") */
@media (min-width:901px){#cv{height:clamp(430px,66vh,720px)}}
@media(max-width:640px){#cv{height:330px}}
.legend{display:flex;gap:16px;flex-wrap:wrap;margin-top:11px;font-size:12px;
  color:var(--ink-2)}
.legend span{display:inline-flex;align-items:center;gap:6px}
.key{width:15px;height:2.5px;border-radius:2px;flex:none}
.key.dash{background:repeating-linear-gradient(90deg,var(--vwap) 0 4px,transparent 4px 7px)}
.key.dash2{background:repeating-linear-gradient(90deg,var(--macd-signal) 0 4px,transparent 4px 7px)}

/* ---------- why ---------- */
.why{display:flex;flex-direction:column;gap:0}
.wrow{display:grid;grid-template-columns:22px 62px 1fr;gap:10px;
  padding:11px 0;border-bottom:1px solid var(--bd-soft);font-size:13.5px;
  line-height:1.6;align-items:start}
.wrow:last-child{border-bottom:0}
.wrow .g{font-weight:800;font-size:13px;text-align:center;line-height:1.5}
.wrow .n{font-weight:700;color:var(--ink-2);font-size:12px;letter-spacing:.2px;
  padding-top:1px}
.wrow .t{color:var(--ink-2);max-width:78ch}
.wrow.verdict .t{color:var(--ink)}

/* ---------- record ---------- */
.rec{display:grid;grid-template-columns:repeat(auto-fit,minmax(92px,1fr));gap:9px}
.rec .tile .v{font-size:16px}

footer{color:var(--ink-3);font-size:12px;line-height:1.75;margin-top:22px;
  border-top:1px solid var(--bd-soft);padding-top:16px}

@media(max-width:900px){
  .grid{grid-template-columns:1fr}
  .markets{grid-template-columns:1fr}
  .mkt{display:flex;align-items:center;justify-content:space-between;gap:12px}
  .mkt .px{margin:0}
  .tiles{grid-template-columns:repeat(2,1fr)}
  .hero .v{font-size:36px;letter-spacing:-1.1px}
  .wrap{padding:0 14px 48px}
  .hd{padding:11px 14px;gap:10px}
  /* The strapline wrapped onto two lines and shoved the logo off-centre. */
  .brand small{display:none}
  .pill{padding:5px 10px;font-size:12px}
}

/* ---------- screener, sectors, recap ---------- */
.scrctl{display:flex;gap:8px;align-items:center;margin-bottom:8px;font-size:12px;color:var(--ink-3)}
.scrctl input,.scrctl select{background:var(--raised);color:var(--ink);border:1px solid var(--bd);
  border-radius:8px;padding:4px 8px;font:inherit;font-size:12px}
.scrctl input{width:110px}
.scrwrap{max-height:360px;overflow:auto;-webkit-overflow-scrolling:touch;
  border:1px solid var(--bd);border-radius:12px;
  background:rgba(6,8,12,.55)}
table.scr{width:100%;border-collapse:collapse;font-size:12.5px;
  font-variant-numeric:tabular-nums}
table.scr th{position:sticky;top:0;background:rgba(10,12,18,.97);font-size:12px;
  letter-spacing:.5px;text-transform:uppercase;color:var(--ink-3);font-weight:700;
  padding:7px 8px;text-align:right;cursor:pointer;white-space:nowrap}
table.scr th:first-child,table.scr td:first-child{text-align:left}
table.scr th.on{color:var(--ink-2)}
table.scr td{padding:6px 8px;text-align:right;border-top:1px solid var(--bd-soft);
  color:var(--ink-2);white-space:nowrap}
table.scr td.sym{color:var(--ink);font-weight:650}
table.scr td.sec{color:var(--ink-3);font-size:12px}
/* range bars in a table (8 Oct 2026): the volatility cone's windows on one scale, seasonality's averages either side
   of zero, today's weekday marked */
table.scr td.rbar{min-width:150px;width:30%}
table.scr th.rbar{text-align:left}
table.scr .rb{position:relative;display:block;height:14px}
table.scr .rb i{position:absolute;top:50%;transform:translateY(-50%)}
table.scr .rb .rb-rng{height:2px;background:var(--bd)}
table.scr .rb .rb-iqr{height:8px;border-radius:2px;background:color-mix(in srgb,var(--ink-3) 35%,transparent)}
table.scr .rb .rb-med{width:2px;height:12px;margin-left:-1px;background:var(--ink-2)}
table.scr .rb .rb-now{width:10px;height:10px;margin-left:-5px;border-radius:50%;box-shadow:0 0 0 2px var(--surface)}
table.scr td.zone{white-space:nowrap}
table.scr td.dbar{min-width:110px;width:22%}
table.scr .db{position:relative;display:block;height:10px}
table.scr .db::before{content:"";position:absolute;left:50%;top:0;bottom:0;width:1px;background:var(--bd)}
table.scr .db i{position:absolute;top:1px;bottom:1px;border-radius:2px}
table.scr .db i.up{left:50%;background:var(--up)}
table.scr .db i.dn{right:50%;background:var(--down)}
table.scr tr.today td{background:color-mix(in srgb,var(--accent) 7%,transparent)}
table.scr .todaytag{font-size:12px;font-weight:500;color:var(--accent);margin-left:6px}
.sect{display:grid;gap:7px}
.sectrow{display:grid;grid-template-columns:104px 1fr 62px;gap:10px;align-items:center;
  font-size:12.5px;color:var(--ink-2)}
.sectbar{height:8px;border-radius:5px;background:linear-gradient(180deg,#0a0b0f,#16181f);
  box-shadow:inset 0 2px 3px rgba(0,0,0,.55);position:relative;overflow:hidden}
.sectbar i{position:absolute;top:0;height:100%;border-radius:5px}
.sectbar u{position:absolute;top:-2px;bottom:-2px;left:50%;width:1px;background:var(--bd)}
.sectval{text-align:right;font-variant-numeric:tabular-nums;font-weight:650}
/* the session recap: figures (the design system, 8 Oct 2026) - unboxed, a hairline between */
.recap{display:grid;grid-template-columns:repeat(auto-fit,minmax(120px,1fr));gap:0;padding:12px 0;
  border-top:1px solid var(--bd-soft);border-bottom:1px solid var(--bd-soft)}
.recap .r{padding:0 16px;min-width:0}
.recap .r:first-child{padding-left:0}
.recap .r + .r{border-left:1px solid var(--bd-soft)}
@media (max-width:760px){
  .recap{grid-template-columns:repeat(3,minmax(0,1fr));row-gap:14px}
  .recap .r:nth-child(3n+1){border-left:0;padding-left:0}
}
/* the position calculator's answer as figures, its working in a line under them */
.calcout .aistats{margin-top:12px}
.calcout .cw{font-size:12px;color:var(--ink-3);margin-top:6px;line-height:1.5}
.recap .r .l{font-size:12px;color:var(--ink-3);text-transform:uppercase;letter-spacing:.4px}
.recap .r .v{font-size:19px;font-weight:700;margin-top:2px;font-variant-numeric:tabular-nums}
.recaplist{margin-top:10px;font-size:12.5px;color:var(--ink-3)}
.recaplist div{padding:5px 0;border-top:1px solid var(--bd-soft)}

/* ---------- headlines ---------- */
.news{display:grid;gap:0}
.news a{display:block;padding:9px 2px;border-bottom:1px solid var(--bd-soft);
  color:var(--ink-2);font-size:13.5px;line-height:1.45;text-decoration:none}
.news a:last-child{border-bottom:0}
.news a:hover{color:var(--ink)}
.news .m{display:flex;gap:8px;align-items:center;margin-top:3px;
  font-size:12px;color:var(--ink-3)}
.news .src{border:1px solid var(--bd);border-radius:999px;padding:1px 7px}
.newsnote{color:var(--ink-3);font-size:12px;margin-top:9px}
.newsnote:empty{display:none}

/* ---------- sections ----------
   The signal stays above these; everything else lives in a pane and only one
   pane is on screen at a time. Panes are hidden, never torn down, so the
   chart keeps its scroll and the chain keeps its place in the strikes. */
/* The menu moved into the sidebar, so the sections area is just the panes. */
.sections{display:block;margin-top:16px}
@@INDIA@@
@@OTHER@@
.tabs-legacy{display:none}
@@END@@

/* ---------- home ---------- */
.hsec{margin:0 0 26px}
.htitle{font-size:clamp(26px,3.4vw,38px);line-height:1.1;margin:0 0 8px;letter-spacing:-.8px;
  font-weight:800}
.hsub{color:var(--ink-2);font-size:14.5px;max-width:680px;margin:0 0 16px}
.gmk{display:grid;grid-template-columns:repeat(auto-fit,minmax(168px,1fr));gap:10px}
.gmk .q{background:linear-gradient(180deg,rgba(255,255,255,.05),rgba(255,255,255,.015)),
  rgba(9,11,17,.72);border:1px solid var(--bd);border-radius:14px;padding:12px 14px}
.gmk .q .n{font-size:12px;letter-spacing:.5px;text-transform:uppercase;color:var(--ink-3);
  font-weight:700;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.gmk .q .p{font-size:19px;font-weight:700;margin-top:3px;font-variant-numeric:tabular-nums}
.gmk .q .c{font-size:12px;font-weight:650;margin-top:2px;font-variant-numeric:tabular-nums}
.dgrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:12px}
/* nine desk cards: three rows of three on a wide screen, never a card left alone on a row (7 Oct 2026) */
@media (min-width:901px){.dgrid{grid-template-columns:repeat(3,minmax(0,1fr))}}
.dcard{display:block;text-align:left;background:linear-gradient(180deg,rgba(255,255,255,.05),
  rgba(255,255,255,.015)),rgba(9,11,17,.72);border:1px solid var(--bd);border-radius:16px;
  padding:16px 18px;cursor:pointer;font:inherit;color:inherit;text-decoration:none;
  transition:transform .2s,border-color .2s,box-shadow .2s}
.dcard:hover{transform:translateY(-2px);border-color:rgba(43,224,138,.35);
  box-shadow:0 20px 50px -25px var(--glow-up);text-decoration:none}
.dcard .i{font-size:20px;line-height:1}
.dcard b{display:block;margin:9px 0 4px;font-size:15px;color:var(--ink)}
.dcard span{font-size:12.5px;color:var(--ink-3);line-height:1.5;display:block}

/* ---------- index mover, pulse, option clock, calculator ---------- */
.mover,.pulse,.clock2{display:grid;gap:7px}
.mvrow{display:grid;grid-template-columns:96px 1fr 74px;gap:10px;align-items:center;font-size:12.5px}
.mvrow .s{color:var(--ink-2);font-weight:650;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.mvbar{height:8px;border-radius:5px;background:linear-gradient(180deg,#0a0b0f,#16181f);
  position:relative;overflow:hidden;box-shadow:inset 0 2px 3px rgba(0,0,0,.55)}
.mvbar i{position:absolute;top:0;height:100%;border-radius:5px}
.mvbar u{position:absolute;top:-2px;bottom:-2px;left:50%;width:1px;background:var(--bd)}
.mvval{text-align:right;font-variant-numeric:tabular-nums;font-weight:700}
.pulse .ph{font-size:12px;letter-spacing:.6px;text-transform:uppercase;color:var(--ink-3);
  font-weight:700;margin-top:6px}
.pulse .pr{display:flex;justify-content:space-between;gap:10px;font-size:12.5px;
  color:var(--ink-2);padding:3px 0;font-variant-numeric:tabular-nums}
/* THE DESIGN SYSTEM'S THREE DATA FORMS (the user, 8 Oct 2026: "if you are a senior UI/UX designer for this tool ... go
   through all the tab ... i need a final good system design"). A number is one of:
     1. a FIGURE  - .psum / .aistats: label above, the value large, a line under it; unboxed, a hairline between
     2. a ROW     - .pulse > .pr: label and value side by side, flowing in columns so a value never sits a screen's
                    width from its label; a hairline under each
     3. a TABLE   - .ntab / .scr / .kd-tab: right-aligned tabular figures
   and an explanation longer than a line or two folds into "How this works" (details.about), closed by default. */
.pulse{grid-template-columns:repeat(auto-fill,minmax(260px,1fr));column-gap:32px;row-gap:0;align-items:start}
.pulse > :not(.pr){grid-column:1 / -1}
.pulse .pr{padding:7px 0;border-bottom:1px solid var(--bd-soft);align-items:baseline}
.pulse .pr b{text-align:right}
.pulse .ph{margin-top:12px;padding-bottom:2px}
.pulse .ph:first-child{margin-top:0}
/* 1. figures: the older boxed .aistats tiles (AI trades, Gann) drawn as the rest - label on top, no box */
.aistats{gap:0;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));margin:10px 0 6px;padding:12px 0;
  border-top:1px solid var(--bd-soft);border-bottom:1px solid var(--bd-soft)}
.aistats .st{background:transparent;border:0;border-radius:0;padding:0 16px;display:flex;flex-direction:column-reverse;
  justify-content:flex-end;gap:5px;min-width:0}
.aistats .st:first-child{padding-left:0}
.aistats .st + .st{border-left:1px solid var(--bd-soft)}
.aistats .st span{font-size:12px;letter-spacing:.5px;text-transform:uppercase;color:var(--ink-3);font-weight:700}
.aistats .st b{font-size:20px;font-weight:600}
@media (max-width:760px){
  .aistats{grid-template-columns:repeat(2,minmax(0,1fr));row-gap:14px}
  .aistats .st:nth-child(odd){border-left:0;padding-left:0}
}
/* the fold for an explanation: closed, one line saying what is inside */
details.about{margin-top:12px;border-top:1px solid var(--bd-soft);padding-top:8px}
details.about > summary{cursor:pointer;list-style:none;font-size:12px;font-weight:700;letter-spacing:.5px;
  text-transform:uppercase;color:var(--ink-3);display:inline-flex;align-items:center;gap:6px;min-height:28px}
details.about > summary::-webkit-details-marker{display:none}
details.about > summary::before{content:"+";display:inline-block;width:14px;text-align:center;font-size:14px}
details.about[open] > summary::before{content:"\2212"}
details.about > summary:hover{color:var(--ink-2)}
details.about > :not(summary){font-size:13px;line-height:1.6;color:var(--ink-2);margin:8px 0 0}
/* nothing to say about the ladder (no signal): no fold at all */
#ladabout:not(:has(#laddernote:not(:empty))):not(:has(#lnote:not(:empty))){display:none}
/* the risk box's key figures, in place of its paragraph */
.rrfig{display:grid;grid-template-columns:repeat(auto-fill,minmax(132px,1fr));gap:2px 20px;margin:4px 0 12px}
.rrfig > div{padding:4px 0}
.rrfig span{display:block;font-size:12px;color:var(--ink-3);text-transform:uppercase;letter-spacing:.5px;font-weight:600}
.rrfig b{display:block;font-size:16px;font-weight:600;margin-top:3px;font-variant-numeric:tabular-nums;white-space:nowrap}
.rrwarn{font-size:13px;color:var(--down);margin:4px 0 10px;line-height:1.5}
/* the Trend Rider / TradingView / Exness rules' votes: a wider reading column (put back 16 Oct 2026) */
.gauge.wide{grid-template-columns:110px 1fr minmax(130px,250px)}
.gauge.wide .gv{white-space:normal}
@media (max-width:560px){.gauge.wide{grid-template-columns:96px 1fr}.gauge.wide .gv{grid-column:1/-1;text-align:left}}
/* room to run: its limit said once under the heading when both sides share it; the open-trade mark a small tag */
.rr-cap{font-size:12px;color:var(--ink-3);margin:-2px 0 6px}
.calcgrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:10px}
.calcgrid label{display:flex;flex-direction:column;gap:5px;font-size:12px;color:var(--ink-3)}
.calcgrid input{background:var(--raised);border:1px solid var(--bd);border-radius:9px;
  padding:8px 10px;color:var(--ink);font:inherit;font-size:13.5px}
.calcout{margin-top:12px;font-size:13px;color:var(--ink-2);line-height:1.7}
.calcout b{color:var(--ink)}

/* ---------- the status strip ---------- */
.status{display:inline-flex;align-items:center;gap:9px;background:rgba(255,255,255,.05);
  border:1px solid var(--bd);border-radius:999px;padding:6px 14px;font-size:12.5px;
  font-weight:650;color:var(--ink-2);white-space:nowrap}
.status .st-sep{width:1px;height:14px;background:var(--bd)}
.status .st-mkt{color:var(--ink)}
.status .st-clock{font-variant-numeric:tabular-nums;color:var(--ink-3);font-weight:600}
.chip{display:inline-flex;align-items:center;gap:6px;background:rgba(255,255,255,.04);
  border:1px solid var(--bd);border-radius:999px;padding:6px 13px;font-size:12.5px;
  font-weight:650;color:var(--ink-2);text-decoration:none;white-space:nowrap}
.chip:hover{color:var(--ink);background:rgba(255,255,255,.08);text-decoration:none}
.acct{display:inline-flex;align-items:center;gap:8px;background:rgba(77,148,232,.12);
  border:1px solid rgba(77,148,232,.35);border-radius:999px;padding:4px 12px 4px 4px;
  font-size:12.5px;font-weight:650;color:var(--ink)}
.acct span{max-width:150px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.acct i{width:24px;height:24px;border-radius:50%;background:linear-gradient(180deg,#5aa2ee,#3a7fd0);
  color:#fff;display:flex;align-items:center;justify-content:center;font-style:normal;
  font-size:12px;text-transform:uppercase}
@media(max-width:900px){.acct span{display:none}}

.admmsg{font-size:12.5px;min-height:18px;margin:2px 0 8px}
.admbadge{display:inline-block;font-size:12px;font-weight:700;letter-spacing:.4px;
  text-transform:uppercase;border:1px solid;border-radius:999px;padding:1px 8px}
.admyou{font-size:12px;color:var(--ink-3);margin-left:7px}
.admbox{display:flex;flex-direction:column;gap:9px;padding:8px 2px;text-align:left}
.admline{display:flex;flex-wrap:wrap;align-items:center;gap:6px}
.admline span{font-size:12px;color:var(--ink-3);min-width:98px}
.admline input{background:var(--raised);border:1px solid var(--bd);border-radius:9px;
  color:var(--ink);padding:5px 9px;font:inherit;font-size:12.5px;color-scheme:dark}
.admquick{display:flex;flex-wrap:wrap;gap:6px;margin-top:10px}
.calcgrid input[type=date]{color-scheme:dark}
.lbtn.admdanger{color:var(--down);border-color:rgba(239,85,112,.45)}
.admtbl td{white-space:nowrap}
.admtbl tr.admdetail td{white-space:normal}
/* The manage panel sits inside a table that scrolls sideways on a phone. Pin it
   to the visible width so its buttons wrap in view instead of running off under
   the scroll, where Delete could not be seen at all. */
@media (max-width:760px){
  .admbox{position:sticky;left:0;width:calc(100vw - 92px);max-width:calc(100vw - 92px)}
  .admline span{min-width:0;width:100%}
}
.adm [hidden],.menu .tab[hidden]{display:none!important}
.sidefoot .su small{font-size:12px;color:var(--ink-3);margin-top:2px;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:150px}
.adwrap{margin-top:4px}
.adwrap canvas{display:block;width:100%;max-width:100%}
.grid2{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));
  gap:14px;margin-top:14px;align-items:start}
.spkbar{font-size:12.5px;color:var(--ink-2);margin-bottom:8px}
.spkbar .lv{display:inline-block;font-size:12px;font-weight:700;letter-spacing:.5px;
  text-transform:uppercase;border:1px solid var(--bd);border-radius:999px;
  padding:2px 8px;margin-right:6px;color:var(--ink-3)}
.spkbar .lv.on{color:var(--up);border-color:rgba(43,224,138,.45)}
.clockbar{display:flex;flex-wrap:wrap;align-items:center;gap:6px;margin:2px 0 8px}
.clockbar select{background:var(--sunken);color:var(--ink-2);border:1px solid var(--bd);
  border-radius:8px;padding:4px 8px;font:inherit;font-size:12px;font-weight:650;
  max-width:100%}
.clockbar .to{color:var(--ink-3);font-size:12px}
.clockhead{font-size:12.5px;color:var(--ink-2);margin-bottom:8px;line-height:1.5}

/* ---------- the sidebar ---------- */
.side{position:fixed;left:0;top:0;bottom:0;width:236px;z-index:40;display:flex;
  flex-direction:column;gap:2px;padding:16px 12px 12px;overflow-y:auto;
  background:rgba(8,10,16,.82);backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px);
  border-right:1px solid var(--bd)}
.main{margin-left:236px;min-width:0}
.sbrand{display:flex;align-items:center;gap:10px;font-weight:700;letter-spacing:-.2px;
  padding:6px 8px 16px}
.sbrand small{display:block;font-weight:500;font-size:12px;color:var(--ink-3);
  letter-spacing:.3px;text-transform:uppercase;margin-top:2px}
.menu{display:flex;flex-direction:column;gap:2px}
.mgroup{font-size:12px;font-weight:700;letter-spacing:.9px;text-transform:uppercase;
  color:var(--ink-3);margin:14px 0 6px;padding-left:10px}
.menu .tab{display:flex;align-items:center;gap:10px;background:transparent;
  border:1px solid transparent;color:var(--ink-2);border-radius:10px;padding:9px 11px;
  font-size:13.5px;font-weight:600;cursor:pointer;font-family:inherit;text-align:left;
  text-decoration:none;transition:background .15s,color .15s,border-color .15s}
.menu .tab i{font-style:normal;font-size:14px;width:18px;text-align:center;flex:none;opacity:.9}
.menu .tab:hover{color:var(--ink);background:rgba(255,255,255,.05);text-decoration:none}
.menu .tab.on{background:linear-gradient(90deg,rgba(77,148,232,.22),rgba(77,148,232,.05));
  border-color:rgba(77,148,232,.45);color:var(--ink)}
.sidefoot{margin-top:auto;display:flex;align-items:center;gap:8px;padding:10px 10px 4px;
  border-top:1px solid var(--bd-soft);font-size:12px;color:var(--ink-3)}
.sidefoot .su{display:flex;flex-direction:column;line-height:1.25;min-width:0}
.sidefoot b{color:var(--ink-2);font-size:12.5px;overflow:hidden;text-overflow:ellipsis;
  white-space:nowrap;max-width:150px}
.sout{margin-left:auto;color:var(--ink-3);font-size:15px;text-decoration:none;
  border:1px solid var(--bd);border-radius:8px;padding:2px 8px}
.sout:hover{color:var(--down);border-color:rgba(239,85,112,.5);text-decoration:none}
/* On a phone the sidebar used to become every section as a wrapped pill
   across the top - twenty of them, a full screen of menu before any content.
   It is a drawer instead, opened from the header, with the four sections used
   most in a bar along the bottom within reach of a thumb. */
.navbtn,.botnav,.navscrim{display:none}
@media(max-width:900px){
  .side{width:min(300px,86vw);transform:translateX(-104%);visibility:hidden;z-index:70;
    transition:transform .25s cubic-bezier(.2,.8,.2,1),visibility .25s;
    background:rgba(8,10,16,.97);padding:14px 12px calc(12px + env(safe-area-inset-bottom))}
  body.navopen .side{transform:none;visibility:visible;box-shadow:18px 0 48px rgba(0,0,0,.55)}
  .navscrim{display:block;position:fixed;inset:0;z-index:65;background:rgba(0,0,0,.5);
    opacity:0;pointer-events:none;transition:opacity .2s}
  body.navopen .navscrim{opacity:1;pointer-events:auto}
  body.navopen{overflow:hidden}
  .main{margin-left:0;width:100%;max-width:100%}
  body{overflow-x:hidden;padding-bottom:calc(66px + env(safe-area-inset-bottom))}
  .wrap{padding-left:14px;padding-right:14px}
  .navbtn{display:inline-flex;align-items:center;gap:7px;flex:0 1 auto;min-width:0;
    background:rgba(255,255,255,.05);border:1px solid var(--bd);color:var(--ink);
    border-radius:999px;padding:6px 12px 6px 10px;font:inherit;font-size:13px;font-weight:650;cursor:pointer}
  .navbtn i{font-style:normal;font-size:15px;line-height:1}
  .navbtn span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:34vw}
  /* under the .pal overlay (60), over the page */
  .botnav{display:flex;position:fixed;left:0;right:0;bottom:0;z-index:55;gap:2px;
    padding:6px 6px calc(6px + env(safe-area-inset-bottom));
    background:rgba(8,10,16,.94);backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px);
    border-top:1px solid var(--bd)}
  .botnav button{flex:1 1 0;min-width:0;display:flex;flex-direction:column;align-items:center;gap:3px;
    background:transparent;border:0;color:var(--ink-3);font:inherit;font-size:12px;font-weight:650;
    padding:6px 2px;border-radius:10px;cursor:pointer}
  .botnav button i{font-style:normal;font-size:18px;line-height:1}
  .botnav button span{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:100%}
  .botnav button.on{color:var(--ink);background:rgba(77,148,232,.16)}
}
/* A small phone: the menu button, the market state and Switch market have to
   share one line - at 360px "Switch market" dropped onto a second. The divider
   goes and the market state gives way with an ellipsis before anything wraps. */
@media(max-width:420px){
  .hd{flex-wrap:nowrap;gap:6px;padding:10px}
  .hd .status{flex:0 1 auto;min-width:0;padding:6px 10px;gap:7px}
  .status .st-sep{display:none}
  .status .st-mkt{min-width:0;overflow:hidden;text-overflow:ellipsis}
  .hd .row{gap:6px!important;flex-wrap:nowrap!important}
  .hd .chip{padding:6px 10px}
  .navbtn{padding:6px 10px 6px 9px}
  .navbtn span{max-width:24vw}
}
.panes{min-width:0}
.pane{display:none}
.pane.on{display:block}
/* Under a laptop width the rail costs more than it gives, so it becomes a
   strip across the top that you can push with a thumb. */


/* ---------- a workspace you can arrange ----------
   The drag handle appears on hover, top-right of a movable panel. Only the
   two side-by-side stacks take part: the signal, the trend row and the
   reasoning are full-width and their order on the page is the argument the
   screen is making, so they stay where they are. */
[data-panel]{position:relative}
.grip{position:absolute;top:9px;right:9px;z-index:4;width:24px;height:22px;
  border-radius:7px;border:1px solid var(--bd);background:rgba(255,255,255,.06);
  color:var(--ink-3);font-size:12px;line-height:1;display:flex;align-items:center;
  justify-content:center;cursor:grab;opacity:0;transition:opacity .15s}
[data-panel]:hover > .grip,.grip:focus{opacity:1}
.grip:active{cursor:grabbing}
[data-panel].dragging{opacity:.45}
[data-panel].over{outline:2px dashed rgba(77,148,232,.65);outline-offset:3px}

/* A hidden panel stays hidden: several of these are grid or flex containers
   whose own display would otherwise win against the hidden attribute. */
[hidden]{display:none !important}

/* ---------- option chain ----------
   Calls on the left, puts on the right, strikes down the middle - the way a
   chain is read everywhere. Built from the same snapshot the signal was
   computed from, so the two can never disagree. */
.chainwrap{max-height:420px;overflow:auto;-webkit-overflow-scrolling:touch;
  border:1px solid var(--bd);
  border-radius:12px;background:rgba(6,8,12,.55)}
/* Ten columns of tabular figures do not fit a phone, so .chainwrap scrolls
   them. No min-width here: the wrapper clips and scrolls on its own, and the
   min-width added earlier was answering a broken check, not a broken page. */
table.chain{width:100%;border-collapse:collapse;font-size:12px;
  font-variant-numeric:tabular-nums;font-family:"SF Mono",Consolas,monospace}
table.chain th{position:sticky;top:0;z-index:1;background:rgba(10,12,18,.97);
  font-size:12px;letter-spacing:.5px;text-transform:uppercase;color:var(--ink-3);
  font-weight:700;padding:7px 6px;text-align:right}
table.chain th.k,table.chain td.k{text-align:center;color:var(--ink-2);font-weight:700}
table.chain th.ce{color:var(--up)} table.chain th.pe{color:var(--down)}
/* Both header rows stick, stacked: Calls / Strike / Puts on top, the column names
   under it. Both used to stick at top:0 and printed over each other. Making the top
   row static (16 Sep) fixed the overlap but lost the row: the chain opens scrolled
   to the money, which left "Calls" and "Puts" ~230px above view, so nothing said
   which side was which. The second row now sits at the first row's measured height
   (--chead, set when the table is drawn). */
table.chain thead tr:first-child th{top:0;z-index:3}
table.chain thead tr:nth-child(2) th{top:var(--chead,33px);z-index:3}
/* The strike headers sit above everything: on a phone the strike column is sticky
   too, and at an equal layer its price cells painted over "Strike" as it scrolled. */
table.chain thead tr:first-child th.k,table.chain thead tr:nth-child(2) th.k{z-index:4}
@media(max-width:720px){
  /* Each side label is centred in a five-column cell that is mostly off-screen once
     the chain centres on the strike; pin it to the visible edge of its own half. */
  table.chain th.ce .grp{position:sticky;left:10px;display:inline-block}
  table.chain th.pe .grp{position:sticky;right:10px;display:inline-block}
}
table.chain thead th.ce{box-shadow:inset 0 -2px 0 var(--up)}
table.chain thead th.pe{box-shadow:inset 0 -2px 0 var(--down)}
@media(max-width:720px){
  /* The strike is what the whole row is about, and on a phone it sat at the far
     right edge, clipped. Sticky on both sides keeps it on screen whichever way the
     ten columns are scrolled. */
  table.chain th.k,table.chain td.k{position:sticky;left:0;right:0;z-index:2;background:#0b0d13}
  table.chain thead th.k{z-index:3}
  table.chain tr.atm td.k{background:#1b1e26}
  table.chain td{font-size:13px}
  .gmk .q .c{font-size:13px}
}
table.chain td{padding:5px 6px;text-align:right;color:var(--ink-3);
  border-top:1px solid var(--bd-soft);white-space:nowrap}
table.chain td.px{color:var(--ink-2)}
table.chain tr.atm{background:rgba(255,255,255,.06)}
table.chain tr.atm td{color:var(--ink-2)} table.chain tr.atm td.k{color:var(--ink)}
table.chain td.mine{outline:1px solid rgba(77,148,232,.55);border-radius:4px;color:var(--ink)}
table.chain .wall{color:var(--warn);font-weight:700}
table.chain .wide{color:var(--down)}
/* ---------- Market Bot ---------- */
.botwrap{display:flex;flex-direction:column;height:min(62vh,560px);min-height:280px}
.botlog{flex:1 1 auto;overflow-y:auto;display:flex;flex-direction:column;gap:10px;
  padding:4px 2px 8px}
.bmsg{max-width:88%;padding:9px 12px;border-radius:14px;font-size:13.5px;line-height:1.5;
  white-space:pre-wrap;word-wrap:break-word}
.bmsg.user{align-self:flex-end;background:var(--accent);color:#fff;border-radius:14px 14px 4px 14px}
.bmsg.bot{align-self:flex-start;background:var(--raised);border:1px solid var(--bd);
  color:var(--ink);border-radius:14px 14px 14px 4px}
.bmsg.err{align-self:flex-start;background:rgba(239,85,112,.12);border:1px solid rgba(239,85,112,.35);
  color:var(--down);border-radius:14px}
.bmsg.sys{align-self:center;background:transparent;color:var(--ink-3);font-size:12px;padding:2px 8px}
.botrow{display:flex;gap:8px;align-items:flex-end;border-top:1px solid var(--bd-soft);
  padding-top:10px;margin-top:2px}
.botrow textarea{flex:1 1 auto;resize:none;min-height:38px;max-height:120px;
  background:var(--sunken);color:var(--ink);border:1px solid var(--bd);border-radius:10px;
  padding:9px 11px;font:inherit;font-size:13.5px;line-height:1.4}
.botrow textarea:focus{outline:none;border-color:var(--accent)}
.botrow .lbtn{flex:none}
.botstart{display:flex;flex-wrap:wrap;gap:8px;padding:10px 0}
.botstart[hidden]{display:none}
.botstart .lbtn{font-size:13px;min-height:36px}
.botnote{color:var(--ink-3);font-size:12px;margin-top:8px;line-height:1.5}
.botnote.warn{color:var(--warn)}
.botcap{font-size:12px;color:var(--ink-3);margin-top:4px}
.aipicker{display:flex;flex-wrap:wrap;gap:8px;margin:0 0 12px}
.aipicker .lbtn{display:inline-flex;align-items:center;gap:8px}
.aipicker .lbtn .dot{width:8px;height:8px;border-radius:50%;background:var(--ink-3);flex:none}
.aipicker .lbtn .dot.on{background:var(--up)}
.aipicker .lbtn .pl{font-variant-numeric:tabular-nums;font-weight:700}
.aipicker .lbtn .pl.up{color:var(--up)}.aipicker .lbtn .pl.down{color:var(--down)}
.aipicker .lbtn.on .pl{color:#fff}
.aitog{margin-left:auto}
.ailots{display:inline-flex;align-items:center;gap:6px;font-size:12px;color:var(--ink-2);font-weight:600}
.ailots select{font:inherit;font-weight:700;color:var(--ink);background:var(--bg-2, transparent);border:1px solid var(--line);border-radius:8px;padding:4px 8px}
.aispot{margin-top:4px}
.aispot .v{font-variant-numeric:tabular-nums}
.aispotlbl{font-size:12px;color:var(--ink-3);letter-spacing:.5px;text-transform:uppercase}
.aistats{display:grid}
.aistats .st b{display:block;color:var(--ink);font-variant-numeric:tabular-nums}
/* The decision log: newest day first, each day's decisions numbered from its
   first. Asked for by the user on 21 Sep 2026 - the old flat list ran the time,
   the action and the reason into one paragraph with nothing to refer to. */
.aidec{display:flex;flex-direction:column;gap:6px;margin-top:8px}
.decbar{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-top:10px}
.decbar .lbtn{padding:3px 10px;font-size:12px;line-height:1.6}
.decbar .cnt{font-size:12px;color:var(--ink-3);margin-left:auto}
.aidec .day{display:flex;flex-wrap:wrap;align-items:baseline;gap:8px;
  margin:12px 0 2px;padding-bottom:5px;border-bottom:1px solid var(--bd-soft)}
.aidec .day:first-child{margin-top:2px}
.aidec .day b{font-size:13px;color:var(--ink);letter-spacing:.3px}
.aidec .day span{font-size:12px;color:var(--ink-3)}
.aidec .d{display:grid;grid-template-columns:44px 1fr;gap:10px;align-items:start;
  background:var(--raised);border:1px solid var(--bd);border-left:3px solid var(--bd);
  border-radius:10px;padding:9px 12px;font-size:13px;color:var(--ink-2);line-height:1.5}
.aidec .d .dn{font-size:12px;font-weight:700;color:var(--ink-3);font-variant-numeric:tabular-nums;
  text-align:right;padding-top:2px}
.aidec .d .dhd{display:flex;flex-wrap:wrap;align-items:center;gap:7px;margin-bottom:3px}
.aidec .d .dhd .tm{font-size:12px;color:var(--ink-3);font-variant-numeric:tabular-nums}
.aidec .d .pill{font-size:12px;font-weight:700;letter-spacing:.4px;text-transform:uppercase;
  padding:2px 8px;border-radius:999px;border:1px solid var(--bd);color:var(--ink-2);background:var(--sunken)}
.aidec .d .ct{font-size:12px;color:var(--ink);font-weight:600;font-variant-numeric:tabular-nums}
.aidec .d .why{color:var(--ink-2)}
.aidec .d .plan{display:flex;flex-wrap:wrap;gap:6px;margin:5px 0 2px}
.aidec .d .plan i{font-style:normal;font-size:12px;color:var(--ink-2);background:var(--sunken);
  border:1px solid var(--bd-soft);border-radius:6px;padding:2px 7px;font-variant-numeric:tabular-nums}
.aidec .d .plan i b{color:var(--ink);font-weight:700}
.aidec .d .saw{font-size:12px;color:var(--ink-3);margin-top:5px}
.aidec .d .rej{color:var(--down);margin-top:4px;font-size:12px}
.aidec .d.enter{border-left-color:var(--up)}
.aidec .d.enter .pill{color:var(--up);border-color:rgba(76,175,80,.45)}
.aidec .d.exit{border-left-color:var(--warn)}
.aidec .d.exit .pill{color:var(--warn);border-color:rgba(246,165,0,.45)}
.aidec .d.rejected,.aidec .d.error{border-left-color:var(--down)}
.aidec .d.rejected .pill,.aidec .d.error .pill{color:var(--down);border-color:rgba(255,87,34,.45)}
.aidec .d.hold .pill{color:var(--accent);border-color:rgba(77,148,232,.4)}
@media (max-width:560px){
  .aidec .d{grid-template-columns:34px 1fr;gap:8px;padding:8px 10px}
}
.botwatch{display:flex;flex-wrap:wrap;gap:8px 12px;align-items:center;margin:0 0 10px}
.botwatch .lbtn{flex:none}
.botwatchnote{flex:1 1 260px;min-width:0;font-size:12px;color:var(--ink-3);line-height:1.5}
.bmsg.auto{align-self:flex-start;background:var(--raised);border:1px solid rgba(77,148,232,.55);
  color:var(--ink);border-radius:14px 14px 14px 4px}
.bmsg .bhead{display:block;font-size:12px;font-weight:700;color:var(--accent);margin-bottom:4px;
  white-space:normal}
.menu .tab .botdot{width:8px;height:8px;border-radius:50%;background:var(--accent);
  margin-left:auto;flex:none}

/* The watchlist star in each chain price cell. Deliberately not held to the 44px
   phone floor: a 44px button in every price cell would double the height of the
   chain, and the star is a convenience next to a number, not the way to trade. */
table.chain .wstar{background:none;border:0;padding:2px 5px 2px 0;margin:0;color:var(--ink-3);
  cursor:pointer;vertical-align:-2px;min-height:0;line-height:0}
table.chain .wstar .ico{width:13px;height:13px;display:inline-block}
table.chain .wstar:hover,table.chain .wstar.on{color:var(--warn)}
table.chain .wstar.on .ico{fill:currentColor}
/* the watchlist page */
.watchwrap{overflow:auto;-webkit-overflow-scrolling:touch;border-radius:12px;background:rgba(6,8,12,.55)}
table.watch{width:100%;border-collapse:collapse;font-size:13px;font-variant-numeric:tabular-nums}
table.watch th{font-size:12px;letter-spacing:.5px;text-transform:uppercase;color:var(--ink-3);
  font-weight:700;padding:8px 10px;text-align:right;white-space:nowrap}
table.watch th:first-child,table.watch td:first-child{text-align:left}
table.watch td{padding:9px 10px;text-align:right;color:var(--ink-2);border-top:1px solid var(--bd-soft);
  white-space:nowrap;vertical-align:middle}
table.watch td.c b{color:var(--ink)}
table.watch td.c small{display:block;color:var(--ink-3);font-size:12px;margin-top:2px}
table.watch td b{color:var(--ink)}
table.watch .acts{display:flex;gap:6px;justify-content:flex-end}
table.watch .werr{color:var(--warn);text-align:left;white-space:normal}
.chainbar{display:flex;gap:14px;flex-wrap:wrap;font-size:12px;color:var(--ink-3);margin-top:10px}
/* the chain's key figures over the table, in the money tinted, open interest as a bar (7 Oct 2026) */
.psum.chainkpi{grid-template-columns:repeat(5,minmax(0,1fr));margin:10px 0 12px}
.psum.chainkpi small{display:block;font-size:12px;color:var(--ink-3);margin-top:4px}
.psum.chainkpi:empty{display:none}
table.chain td.itm{background:color-mix(in srgb,var(--warn) 7%,transparent)}
table.chain td.oi{position:relative}
table.chain td.oi .oib{position:absolute;right:2px;top:4px;bottom:4px;border-radius:2px;opacity:.22;pointer-events:none}
table.chain td.oi .oib.ce{background:var(--down)}
table.chain td.oi .oib.pe{background:var(--up)}
table.chain td.oi .oiv{position:relative}
@media (min-width:901px){.chainwrap{max-height:max(420px,calc(100vh - 340px))}}
@media (max-width:760px){
  .psum.chainkpi{grid-template-columns:repeat(3,minmax(0,1fr));row-gap:12px}
  .psum.chainkpi > div:nth-child(4){border-left:0;padding-left:0}
}
.chainbar b{color:var(--ink-2)}

/* ---------- the command palette ---------- */
/* One contract's own chart, over the page. It lives at the same depth as the
   command palette and OUTSIDE .wrap on purpose: the 3D layer gives the cards a
   transform, and a fixed box inside a transformed card is positioned against
   the card instead of the window. */
.oc{position:fixed;inset:0;z-index:61;background:rgba(3,4,7,.66);
  backdrop-filter:blur(4px);-webkit-backdrop-filter:blur(4px);
  display:flex;align-items:center;justify-content:center;padding:16px}
.ocbox{width:min(880px,96vw);background:rgba(12,15,22,.98);border:1px solid var(--bd);
  border-radius:16px;box-shadow:0 40px 90px -30px rgba(0,0,0,.9);overflow:hidden}
.ochd{display:flex;align-items:center;gap:10px;padding:12px 14px;border-bottom:1px solid var(--bd)}
.ochd .t{font-weight:700;font-size:14px;color:var(--ink)}
.ochd .s{font-size:12px;color:var(--ink-3);margin-top:2px}
.ochd .sp{margin-left:auto;display:flex;gap:6px;align-items:center;flex:none}
.ochd .oclive{color:var(--ink-2);font-variant-numeric:tabular-nums}
.ocpnl{font-weight:650;font-size:12px;padding:3px 10px;border-radius:7px;white-space:nowrap}
@@INDIA@@
.chartcontext{display:flex;flex-wrap:wrap;align-items:baseline;gap:4px 14px;padding:9px 12px;
  font-size:12px;line-height:1.55;font-variant-numeric:tabular-nums;color:var(--ink-2);
  background:var(--raised);border-block:1px solid var(--bd-soft)}
.chartcontext strong{color:var(--ink);font-weight:600}
.oc .ocbox{max-height:94dvh;overflow:auto}
.ochd,.ochd .sp{flex-wrap:wrap}
.ochd .sp{max-width:100%}
@@OTHER@@
@@END@@
.occv{display:block;width:100%;height:330px;background:var(--bg);cursor:crosshair}
@@INDIA@@
.ocnote:empty{display:none}
.chartctl{flex-wrap:wrap;max-width:100%}
@@OTHER@@
@@END@@
.ocnote{padding:9px 14px;font-size:12px;color:var(--ink-3);border-top:1px solid var(--bd)}
.lbtn.ocbtn{font-size:12px;padding:3px 10px;border-radius:999px;font-weight:650}
@media(max-width:720px){.occv{height:250px}.ochd{padding:10px}}

.pal{position:fixed;inset:0;z-index:60;background:rgba(3,4,7,.6);
  backdrop-filter:blur(4px);-webkit-backdrop-filter:blur(4px);
  display:flex;align-items:flex-start;justify-content:center;padding-top:12vh}
.palbox{width:min(620px,92vw);background:rgba(12,15,22,.97);border:1px solid var(--bd);
  border-radius:16px;box-shadow:0 40px 90px -30px rgba(0,0,0,.9);overflow:hidden}
.palbox input{width:100%;background:transparent;border:0;border-bottom:1px solid var(--bd);
  color:var(--ink);font:inherit;font-size:16px;padding:15px 18px;outline:none}
.pallist{max-height:52vh;overflow:auto;padding:6px}
.palrow{display:flex;align-items:center;gap:10px;padding:9px 12px;border-radius:10px;
  cursor:pointer;font-size:14px;color:var(--ink-2)}
.palrow .t{font-size:12px;letter-spacing:.5px;text-transform:uppercase;color:var(--ink-3);
  border:1px solid var(--bd);border-radius:999px;padding:1px 8px;flex:none}
.palrow .s{color:var(--ink-3);font-size:12px;margin-left:auto;white-space:nowrap}
.palrow.on{background:rgba(77,148,232,.18);color:var(--ink)}
.palhint{border-top:1px solid var(--bd);padding:8px 14px;font-size:12px;color:var(--ink-3);
  display:flex;gap:14px}
.palhint kbd{font:inherit;font-size:12px;background:rgba(255,255,255,.07);
  border:1px solid var(--bd);border-radius:5px;padding:1px 5px}

/* =====================================================================
   THE BASE SCREEN. This was once a glass look (a particle field and a turning
   3D chart behind the page, cards that tilted under the cursor, a signal card
   that swayed and glowed). Those, the dark "terminal" look and their switch were
   removed on 25 Sep 2026: the app is Zerodha's look only, in white and dark.
   What is left here is the layout the Zerodha look builds on - its rules
   (below) override every colour, border, glow and depth in this block.
   ===================================================================== */
:root{
  --bg:#05060a; --surface:rgba(255,255,255,.035); --raised:rgba(255,255,255,.065);
  --sunken:rgba(6,8,12,.62); --bd:rgba(255,255,255,.09); --bd-soft:rgba(255,255,255,.06);
  --ink:#f0f2f6; --ink-2:#a3aabb; --ink-3:#7c8494;
  --up:#2be08a; --down:#ef5570; --warn:#f2a33d;
  --glow-up:rgba(43,224,138,.45); --glow-down:rgba(239,85,112,.40); --glow-warn:rgba(242,163,61,.35);
  --r:16px; --r-sm:12px;
}
body{background:#05060a;
  background-image:radial-gradient(900px 600px at 80% 10%, rgba(43,224,138,.08), transparent 60%),
                   radial-gradient(800px 600px at 10% 90%, rgba(242,163,61,.06), transparent 60%);
  background-attachment:fixed}
body::before{display:none}
.wrap,footer{position:relative;z-index:1}
.wrap{perspective:1400px}
header{background:rgba(5,6,10,.62);border-bottom:1px solid var(--bd-soft)}
.ticker{background:rgba(10,12,18,.55);backdrop-filter:blur(6px);-webkit-backdrop-filter:blur(6px);
  border-bottom:1px solid var(--bd-soft)}

/* glass */
.card,.mkt,.session,.notice.stale{
  /* Glass over a dark base: the scene shows through as colour and movement,
     never as shapes behind a number you have to read. */
  background:linear-gradient(180deg,rgba(255,255,255,.05),rgba(255,255,255,.015)),rgba(9,11,17,.72);
  border:1px solid var(--bd);border-radius:16px;
  backdrop-filter:blur(10px);-webkit-backdrop-filter:blur(10px);
  box-shadow:0 20px 40px -25px rgba(0,0,0,.7)}
.notice.risk{background:rgba(240,84,106,.08);border:1px solid rgba(240,84,106,.25);color:#f3a9b3;
  border-radius:12px;backdrop-filter:blur(6px);-webkit-backdrop-filter:blur(6px)}
.notice.risk b,.notice.risk .more{color:#fff}
.notice.risk #honest{border-top-color:rgba(240,84,106,.25)}
.tile,.risk,.tstat{background:rgba(255,255,255,.03);border:1px solid var(--bd);border-radius:12px}
.mapwrap{border-radius:12px}
.lbtn.on{background:linear-gradient(180deg,#5aa2ee,#3a7fd0);border-color:#5aa2ee}

/* index cards: tilt, and a glow in the colour of the signal they carry */
.mkt{transform-style:preserve-3d;transition:transform .15s ease-out,box-shadow .3s ease,border-color .3s}
.mkt:hover{background:linear-gradient(180deg,rgba(255,255,255,.07),rgba(255,255,255,.02)),rgba(9,11,17,.72)}
.mkt.bull{border-color:rgba(43,224,138,.5);
  box-shadow:0 0 0 1px rgba(43,224,138,.2),0 25px 60px -20px var(--glow-up)}
.mkt.bear{border-color:rgba(239,85,112,.5);
  box-shadow:0 0 0 1px rgba(239,85,112,.2),0 25px 60px -20px var(--glow-down)}
.mkt[aria-selected="true"]{background:linear-gradient(180deg,rgba(77,148,232,.12),rgba(255,255,255,.02)),rgba(9,11,17,.72)}
.mkt[aria-selected="true"]::before{background:linear-gradient(180deg,#5aa2ee,#2be08a);width:3px}
.mkt .px{font-size:24px;font-weight:600}
/* On a phone the index cards were one full-width row each - a third of the
   first screen spent on three numbers. One row of equal columns instead,
   however many indices the market has (three here, one for Bitcoin). */
@media(max-width:900px){
  .markets{grid-template-columns:none;grid-auto-flow:column;grid-auto-columns:minmax(0,1fr);gap:8px}
  .mkt{display:block;min-width:0}
}
@media(max-width:600px){
  .mkt{padding:10px 10px 9px}
  .mkt .nm{font-size:12px;letter-spacing:.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .mkt .px{font-size:17px;letter-spacing:-.3px;margin-top:2px}
  .mkt .ex{font-size:12px;overflow:hidden;text-overflow:ellipsis}
  .mkt .st{display:flex;align-items:flex-start;font-size:12px;line-height:1.25;margin-top:4px}
  .mkt .st .swatch{margin-top:3px}
}

/* the signal card */
.herocard{border-radius:20px;padding:26px 28px 28px}
.herocard .hero .v{font-size:46px;letter-spacing:-.02em}

.tag.up{background:rgba(43,224,138,.12);color:var(--up);border-color:rgba(43,224,138,.35)}
.tag.down{background:rgba(239,85,112,.12);color:var(--down);border-color:rgba(239,85,112,.35)}
.tag.warn{background:rgba(242,163,61,.14);color:#facc7a;border-color:rgba(242,163,61,.35)}
.tag.flat{background:rgba(255,255,255,.05);color:var(--ink-2);border-color:var(--bd)}
.badge.hold{background:rgba(242,163,61,.14);border-color:rgba(242,163,61,.35);color:#facc7a}
.badge.open{background:rgba(43,224,138,.12);border-color:rgba(43,224,138,.4);color:var(--up)}
.badge.prev{background:rgba(255,255,255,.05);border-color:var(--bd);color:var(--ink-2)}

/* target bars with depth */
.rung{padding:9px 0}
.rung .bar{height:14px;border-radius:8px;background:linear-gradient(180deg,#0a0b0f,#16181f);
  box-shadow:inset 0 2px 4px rgba(0,0,0,.6),inset 0 -1px 0 rgba(255,255,255,.03)}
.rung .bar i{border-radius:8px 0 0 8px;transition:width 1.2s cubic-bezier(.2,.8,.2,1);
  background-image:linear-gradient(180deg,rgba(255,255,255,.38),rgba(255,255,255,0) 45%,rgba(0,0,0,.35)) !important;
  box-shadow:inset 0 2px 3px rgba(255,255,255,.35),inset 0 -3px 5px rgba(0,0,0,.35),0 0 16px -2px var(--c,transparent)}
.rung .n{font-family:"SF Mono",Consolas,monospace;font-size:14px}
.gauge .gt{height:8px;border-radius:5px;background:linear-gradient(180deg,#0a0b0f,#16181f);
  box-shadow:inset 0 2px 3px rgba(0,0,0,.55)}
.gauge .gt i{border-radius:5px;
  background-image:linear-gradient(180deg,rgba(255,255,255,.3),rgba(0,0,0,.25)) !important}
.ringarc{filter:drop-shadow(0 0 10px rgba(242,163,61,.55))}
.ring svg{filter:drop-shadow(0 6px 14px rgba(0,0,0,.5))}

@media (max-width:720px){
  .herocard{padding:20px}
  .herocard .hero .v{font-size:34px}
}


/* ---------- screen audit 5-11, 16 Sep 2026 - both looks ---------- */
/* 5. line icons in place of emoji: they take the text colour and the active state */
.ico{display:block;width:18px;height:18px;flex:none}
.menu .tab i{display:flex;align-items:center;justify-content:center;width:20px;opacity:.85}
.menu .tab.on i{opacity:1;color:var(--accent)}
.botnav button i{display:flex;justify-content:center}
.botnav button .ico{width:20px;height:20px}
.navbtn .ico{width:16px;height:16px}
.dcard .i{display:block;color:var(--accent)}
.dcard .i .ico{width:22px;height:22px}
.sout{display:inline-flex;align-items:center}
.sout .ico{width:15px;height:15px}
/* 6. sidebar groups that fold away */
.mgrp,.mgrp-items{display:flex;flex-direction:column;gap:2px}
button.mgroup{display:flex;align-items:center;justify-content:space-between;width:100%;
  background:none;border:0;border-radius:8px;cursor:pointer;font-family:inherit;text-align:left;
  padding:6px 10px;margin:10px 0 2px}
button.mgroup:hover{color:var(--ink-2)}
.mgroup .chev .ico{width:14px;height:14px;transition:transform .15s ease}
.mgrp[data-open="false"] .mgrp-items{display:none}
.mgrp[data-open="false"] .chev .ico{transform:rotate(-90deg)}
/* 7. a thumb needs 44px; drag handles do nothing on touch, so they go */
@media(hover:none){.grip{display:none}}
@media(max-width:900px){
  :is(button,.lbtn,select,.menu .tab,.navbtn,.hd .chip,input:not([type=checkbox]):not([type=radio])){min-height:44px}
  .lbtn{padding-top:10px;padding-bottom:10px}
  .honestlink{display:inline-block;padding:14px 4px;margin:-14px 0}
}
/* 8. the chart gets the width and most of the height; today's range is a strip above */
.pane[data-pane="chart"] .grid{grid-template-columns:1fr}
.pane[data-pane="chart"] #colR{order:-1}
.pane[data-pane="chart"] #trendtiles{grid-template-columns:repeat(auto-fit,minmax(220px,1fr)) !important}
.pane[data-pane="chart"] #cv{height:clamp(520px,68vh,900px)}
@media(max-width:640px){.pane[data-pane="chart"] #cv{height:460px}}
/* 9. no signal: one sentence instead of four empty rows */
.ladempty{margin:10px 0 2px;padding:0;border:0;border-radius:0;
  color:var(--ink-2);font-size:13px;line-height:1.5}
/* 11. keyboard: a way past the menu, and a focus ring in either look */
.skip{position:fixed;left:12px;top:-64px;z-index:200;background:var(--accent);color:#fff;
  padding:10px 16px;border-radius:10px;font-weight:700;text-decoration:none;transition:top .15s ease}
.skip:focus{top:12px}
#main:focus{outline:none}
:is(button,a,select,input,summary,[tabindex]):focus-visible{outline:2px solid var(--accent);outline-offset:2px}

/* =====================================================================
   THE ZERODHA LOOK (data-look="kite") - asked for on 24 Sep 2026: "a Zerodha kind
   of theme ... I don't want animation effects, pure kind of Zerodha".
   Kite's own screen, as the user knows it: a white page, thin grey rules, a
   white header with an orange mark, blue for the actions you take, green and
   red for profit and loss, small grey capitals over dense figures, 3px corners.
   Nothing moves and nothing glows: no scene, no tilt, no blur, no shadows, no
   transitions, no marquee. Colours are Kite's, with the green, the amber and
   the greys nudged just far enough that every one still clears the contrast
   the other looks are held to (kite_look_test.py checks the arithmetic).
   ===================================================================== */
:root[data-look="kite"]{
  color-scheme:light;
  --bg:#ffffff; --surface:#ffffff; --raised:#f9f9f9; --sunken:#f4f4f4;
  --bd:#e0e0e0; --bd-soft:#eeeeee;
  --ink:#444444; --ink-2:#666666; --ink-3:#6e6e6e;
  --up:#388e3c; --down:#df514c; --warn:#b26a00; --accent:#387ed1;
  --brand:#ff5722; --accent-strong:#2f6fc0; --accent-text:#2f6fc0;
  --glow-up:transparent; --glow-down:transparent; --glow-warn:transparent;
  --ema-fast:#387ed1; --ema-slow:#b26a00; --vwap:#8e44ad;
  --rsi:#0f8a7e; --macd-line:#b0305c; --macd-signal:#5c6f8a; --adx:#a1840a;
  --supertrend:#1f8f5a;
  /* pale notices and badges, the current row of the chain, the switch's track and knob, the veil behind a dialog */
  --note-bg:#fff8e1; --note-bd:#f1dca0; --note-ink:#5f4b00; --note-strong:#8a5a00;
  --warn-bg:#fff4ef; --warn-bd:#ffd0bd; --warn-strong:#c2410c;
  --ok-bg:#eaf5ea; --ok-bd:#b7dcb9; --hold-bg:#fff4dc;
  --atm:#eaf1fb; --track:#c8c8c8; --knob:#ffffff; --scrim:rgba(0,0,0,.35);
  --r:3px; --r-sm:3px;
}
/* Kite's dark: the same screen on a near-black page, the same blue, orange, green and red */
:root[data-look="kite"][data-scheme="dark"]{
  color-scheme:dark;
  --bg:#1a1a1a; --surface:#1a1a1a; --raised:#232323; --sunken:#141414;
  --bd:#363636; --bd-soft:#2a2a2a;
  --ink:#e0e0e0; --ink-2:#b5b5b5; --ink-3:#9a9a9a;
  --up:#4caf50; --down:#e8615c; --warn:#e8a33d; --accent:#4184f3;
  --brand:#ff5722; --accent-strong:#2f6fc0; --accent-text:#5a92f5;
  --ema-fast:#4184f3; --ema-slow:#e8a33d; --vwap:#c08adf;
  --rsi:#2dd4bf; --macd-line:#f06595; --macd-signal:#9fb0c9; --adx:#e6c229;
  --supertrend:#3ddc84;
  --note-bg:#2a2410; --note-bd:#4d4318; --note-ink:#e8dca8; --note-strong:#f0c65a;
  --warn-bg:#2f1d17; --warn-bd:#5a3324; --warn-strong:#ff8a65;
  --ok-bg:#1c2e1f; --ok-bd:#2f5233; --hold-bg:#2f2814;
  --atm:#1c2a3f; --track:#555555; --knob:#ededed; --scrim:rgba(0,0,0,.6);
}
/* nothing moves, blurs, glows or casts a shadow - whatever the rule below it says */
:root[data-look="kite"] *,:root[data-look="kite"] *::before,:root[data-look="kite"] *::after{
  animation:none !important;transition:none !important;text-shadow:none !important;
  box-shadow:none !important;backdrop-filter:none !important;-webkit-backdrop-filter:none !important;
  scroll-behavior:auto !important}
:root[data-look="kite"] body{background:var(--bg);background-image:none;color:var(--ink);
  font-size:14px;line-height:1.5}
:root[data-look="kite"] .wrap{perspective:none}
:root[data-look="kite"] .wrap > *,:root[data-look="kite"] .herocard{transform:none !important}
:root[data-look="kite"] header{background:var(--surface);border-bottom:1px solid var(--bd)}
:root[data-look="kite"] .ticker{background:var(--raised);border-bottom:1px solid var(--bd);overflow-x:auto}
:root[data-look="kite"] :is(.card,.mkt,.session,.tile,.risk,.tstat){
  background:var(--surface);border:1px solid var(--bd);border-radius:var(--r)}
:root[data-look="kite"] :is(.tile,.risk,.tstat){background:var(--raised)}
:root[data-look="kite"] .notice.risk{border-radius:var(--r-sm)}
/* the coloured edge that says which way a signal points: a border, since shadows are gone */
:root[data-look="kite"] .mkt:hover{background:var(--raised)}
:root[data-look="kite"] .mkt[aria-selected="true"]{background:var(--raised);border-color:var(--accent)}
:root[data-look="kite"] :is(.rung .bar,.gauge .gt){background:var(--sunken)}
:root[data-look="kite"] :is(.rung .bar i,.gauge .gt i){background-image:none !important}
:root[data-look="kite"] :is(.ringarc,.ring svg){filter:none}
:root[data-look="kite"] :is(.mkt .px,.gmk .q .p,.gmk .q .c,.tile,.tstat,.session .n,.rung .n,.ticker){
  font-variant-numeric:tabular-nums}
:root[data-look="kite"] :is(button,a,select,input,summary):focus-visible{outline:2px solid var(--accent);outline-offset:2px}
/* -- surfaces that the base and glass CSS paint dark, made white -- */
:root[data-look="kite"] :is(.scrwrap,.chainwrap,.watchwrap,.tvframe){background:var(--surface)}
:root[data-look="kite"] :is(table.scr th,table.chain th,table.chain th.k,th){background:var(--raised)}
:root[data-look="kite"] :is(table.chain th.k,table.chain td.k){background:var(--surface)}
:root[data-look="kite"] table.chain tr.atm td.k{background:var(--atm)}
:root[data-look="kite"] :is(.sectbar,.mvbar,.rung .bar,.gauge .gt){background:var(--sunken)}
:root[data-look="kite"] :is(.gmk .q,.dcard){background:var(--surface);border:1px solid var(--bd);border-radius:var(--r)}
:root[data-look="kite"] .dcard:hover{background:var(--raised)}
:root[data-look="kite"] .mkt[aria-selected="true"]::before{background:var(--accent)}
:root[data-look="kite"] .maplegend .sw{background:linear-gradient(90deg,var(--down),var(--bd-soft),var(--up))}
:root[data-look="kite"] .side{background:var(--surface);border-right:1px solid var(--bd)}
:root[data-look="kite"] .menu .tab{border-radius:var(--r)}
:root[data-look="kite"] .menu .tab:hover{background:var(--raised);color:var(--ink)}
:root[data-look="kite"] .menu .tab.on{background:var(--raised);border-color:var(--bd);color:var(--brand)}
:root[data-look="kite"] .menu .tab.on i{color:var(--brand)}
:root[data-look="kite"] .navscrim{background:var(--scrim)}
:root[data-look="kite"] .botnav{background:var(--surface);border-top:1px solid var(--bd)}
:root[data-look="kite"] .botnav button{border-radius:var(--r)}
:root[data-look="kite"] .botnav button.on{background:transparent;color:var(--brand)}
:root[data-look="kite"] .oc,:root[data-look="kite"] .pal{background:var(--scrim)}
:root[data-look="kite"] :is(.ocbox,.palbox){background:var(--surface);border:1px solid var(--bd)}
/* -- Kite's corners: 3px, not pills -- */
:root[data-look="kite"] :is(.lbtn,.chip,.chip2,.pill,.status,.navbtn,.tag,.badge,.lbtn.ao,.acct i,.honestlink,.src,.looksw button){
  border-radius:var(--r)}
:root[data-look="kite"] :is(button,select,input:not([type=checkbox]):not([type=radio]),textarea){border-radius:var(--r)}
:root[data-look="kite"] :is(.lbtn,.chip,.pill,.navbtn,.status){background:var(--surface);border:1px solid var(--bd);color:var(--ink-2)}
:root[data-look="kite"] :is(.lbtn,.chip):hover{background:var(--raised);color:var(--ink)}
:root[data-look="kite"] :is(input,select,textarea){background:var(--surface);color:var(--ink);border:1px solid var(--bd)}
:root[data-look="kite"] :is(input,select,textarea):focus{border-color:var(--accent);outline:none}
/* the buttons you press to act: Kite blue, white type */
:root[data-look="kite"] :is(.lbtn.on,.lbtn.tf.on,.aipicker .lbtn.on,.acct i,.bmsg.user,.skip,.looksw button.on){
  background:var(--accent-strong);border-color:var(--accent-strong);color:#fff;background-image:none}
:root[data-look="kite"] :is(#tlive.on,#ailive.on,#dashlive.on){background:#c62828;border-color:#c62828;color:#fff}
:root[data-look="kite"] .xpick{background:rgba(0,0,0,.4)}       /* the Exness account chooser's scrim: dark in both schemes */
:root[data-look="kite"] .lbtn.ao.on{background:var(--ok-bg);color:var(--up);border-color:var(--ok-bd)}
:root[data-look="kite"] .lbtn.dashclearall{border-color:var(--down);color:var(--down)}
/* warnings and notices: Kite's pale tints with dark type, not the dark theme's glowing ones */
:root[data-look="kite"] .notice.risk{background:var(--warn-bg);border:1px solid var(--warn-bd);color:var(--ink-2)}
:root[data-look="kite"] .notice.risk :is(b,.more,summary b){color:var(--warn-strong)}
:root[data-look="kite"] .notice.stale{background:var(--note-bg);border:1px solid var(--note-bd);color:var(--note-ink)}
:root[data-look="kite"] .notice.stale b{color:var(--note-strong)}
:root[data-look="kite"] .rr-tag{color:var(--accent-text)}   /* the blue as TYPE on a raised surface: the dark scheme's needs to be lighter */
:root[data-look="kite"] .badge.open{background:var(--ok-bg);color:var(--up);border-color:var(--ok-bd)}
:root[data-look="kite"] :is(.badge.hold,.tag.warn){background:var(--hold-bg);color:var(--note-strong);border-color:var(--note-bd)}
:root[data-look="kite"] .honestlink,:root[data-look="kite"] #honest{color:var(--ink-2)}
/* the index strip: a still row you can scroll sideways, in place of the marquee */
:root[data-look="kite"] .tk-track{transform:none;width:max-content}
/* The strip scrolls (the user, 25 Sep 2026: "ticker of market is not scrolling") - the one thing in this look that
   moves, so it beats the rule that switches motion off, and only for someone whose system has not asked for
   less motion (they keep a still row they can scroll sideways). Paused under the pointer, as before. */
@media (prefers-reduced-motion:no-preference){
  :root[data-look="kite"] .ticker{overflow:hidden}
  :root[data-look="kite"] .ticker .tk-track{animation:tkslide var(--tkdur,150s) linear infinite !important}
  :root[data-look="kite"] .ticker:hover .tk-track{animation-play-state:paused !important}
}
/* small grey capitals over dense figures, as Kite sets its tables */
:root[data-look="kite"] :is(table th,.tile .l,.session .l,.mkt .nm){letter-spacing:.4px;text-transform:uppercase;font-weight:600;color:var(--ink-3)}

/* -- The layout of Kite itself (the user sent its dashboard as the model, 25 Sep 2026: "it should
   be like this ... boxes for everything I need like continuous pages") --
   Sections are not boxes: a page is a run of sections separated by thin rules, with the figures set
   large and the labels small and grey. On a wide screen the menu is a bar across the top with the
   page names right-aligned and the active one in orange, and the indices are a watchlist down the
   left, as Kite's marketwatch is. On a phone the same flat sections, under the phone's own bars. */
:root[data-look="kite"] :is(.card,.session){background:transparent;border:0;border-bottom:1px solid var(--bd-soft);
  border-radius:0;padding-left:0;padding-right:0}
:root[data-look="kite"] :is(.tile,.tstat,.risk){background:var(--surface);border:1px solid var(--bd-soft);border-radius:var(--r)}
:root[data-look="kite"] .herocard{background:transparent;border:0;border-bottom:1px solid var(--bd-soft);border-radius:0;padding-left:0}
:root[data-look="kite"] .top3 .card{padding-left:0}
/* Kite sets its type light: regular weights, large figures, small grey labels */
:root[data-look="kite"] :is(h1,h2,h3,.htitle,.welcome h1,.hero .v,.herocard #bias,.mkt .px,.tile .v){font-weight:400;letter-spacing:0}
:root[data-look="kite"] .welcome .who{font-weight:500}
/* the strip under the bar carries plain text, not boxed chips */
:root[data-look="kite"] .hd .status{background:transparent;border:0;padding:0}
:root[data-look="kite"] .hd .chip{background:transparent;border:0;padding:0 0 0 18px;min-height:0}
:root[data-look="kite"] .mkt.bull .nm{color:var(--up)}
:root[data-look="kite"] .mkt.bear .nm{color:var(--down)}
@media (min-width:901px){
  :root[data-look="kite"] .hd{padding:6px 24px;min-height:40px}
  /* -- the indices: a watchlist down the left, the page beside it -- */
  :root[data-look="kite"] .wrap{max-width:none;padding:0 24px 64px;display:grid;
    grid-template-columns:360px minmax(0,1fr);column-gap:36px;align-items:start}
  :root[data-look="kite"] .wrap > *{grid-column:2}
  :root[data-look="kite"] .wrap > footer{grid-column:1 / -1}
  :root[data-look="kite"] #markets::before{content:"Watchlist";display:block;padding:12px 16px;font-size:12px;
    font-weight:600;letter-spacing:.5px;text-transform:uppercase;color:var(--ink-3);border-bottom:1px solid var(--bd-soft)}
  :root[data-look="kite"] #markets .mkt{display:grid;grid-template-columns:1fr auto;grid-template-areas:"nm px" "ex st";
    align-items:center;column-gap:12px;row-gap:2px;padding:12px 16px;border:0;border-bottom:1px solid var(--bd-soft);
    border-radius:0;background:var(--surface);overflow:visible}
  :root[data-look="kite"] #markets .mkt:last-child{border-bottom:0}
  :root[data-look="kite"] #markets .mkt > div:first-child{display:contents}
  :root[data-look="kite"] #markets .mkt .nm{grid-area:nm;font-size:14px;font-weight:500;letter-spacing:0;color:var(--ink);
    text-transform:none}
  :root[data-look="kite"] #markets .mkt .px{grid-area:px;margin:0;text-align:right;font-size:16px;font-weight:500}
  :root[data-look="kite"] #markets .mkt .ex{grid-area:ex;margin:0}
  :root[data-look="kite"] #markets .mkt .st{grid-area:st;margin:0;justify-self:end}
  :root[data-look="kite"] #markets .mkt[aria-selected="true"]{background:var(--raised)}
  :root[data-look="kite"] #markets .mkt[aria-selected="true"]::before{width:3px}
}

/* -- The twelve upgrades to the Signal page and the left column (25 Sep 2026, "do all") --
   Everything here is the Zerodha look only; the other looks keep the page as it was. */
/* the left column wraps the watchlist and the panels under it; in every other look it is not there */
.kcol,.kstick{display:contents}
.kside,.kdash{display:none}
/* 5. said once: the day's move and the trend's strength are already a card of their own beside the signal */
:root[data-look="kite"] #sigcard .tile[data-k="day-move"],:root[data-look="kite"] #sigcard .tile[data-k="trend-strength"]{display:none}
:root[data-look="kite"] #sigcard .tiles{grid-template-columns:repeat(auto-fit,minmax(200px,1fr))}
/* 6. the figures that matter are large and light, their labels small and grey */
:root[data-look="kite"] .tile .v{font-size:26px;font-weight:400;letter-spacing:0}
:root[data-look="kite"] .daymove .big{font-size:28px;font-weight:400}
/* 7. the standing risk notice is Kite's pale yellow and one slim line; orange stays for navigation and for real warnings */
:root[data-look="kite"] .notice.risk{background:var(--note-bg);border:1px solid var(--note-bd);color:var(--note-ink);padding:7px 14px;font-size:13px}
:root[data-look="kite"] .notice.risk :is(b,.more,summary b){color:var(--note-strong)}
:root[data-look="kite"] .notice.stale{background:var(--warn-bg);border:1px solid var(--warn-bd);color:var(--ink-2)}
:root[data-look="kite"] .notice.stale b{color:var(--warn-strong)}
/* 10. no data yet: one quiet line, not a headline over empty rows */
:root[data-look="kite"] #sigcard[data-state="blank"] #bias{font-size:18px;font-weight:500}
:root[data-look="kite"] #sigcard[data-state="blank"] :is(#gauges,#room,#sigcpr,#sigmovers,#risk,#gnote,#tiles,#lswitch,#ftbox){display:none}
/* 4. the live-orders control is a switch, with its state in colour */
:root[data-look="kite"] #tlive,:root[data-look="kite"] #ailive{position:relative;padding-left:50px;font-weight:600}
:root[data-look="kite"] #tlive::before,:root[data-look="kite"] #ailive::before{content:"";position:absolute;left:12px;top:50%;
  width:28px;height:14px;margin-top:-7px;border-radius:7px;background:var(--track)}
:root[data-look="kite"] #tlive::after,:root[data-look="kite"] #ailive::after{content:"";position:absolute;left:14px;top:50%;
  width:10px;height:10px;margin-top:-5px;border-radius:50%;background:var(--knob)}
:root[data-look="kite"] :is(#tlive,#ailive).on::before{background:var(--knob)}
:root[data-look="kite"] :is(#tlive,#ailive).on::after{left:30px;background:#c62828}
/* 9. the session's counts are a row of figures with their labels beneath, as Kite sets "Margins used / Opening balance" */
@media (min-width:901px){
  /* 1 and 8. the left column: the watchlist and, under it, the state of the day (the strip that sat under the bar is here) */
  /* The column is the whole height of the page's rows and the sticky part lives INSIDE it: Chrome lets a sticky
     grid item slide over every row of the grid, the footer's included, but not out of its own parent. */
  :root[data-look="kite"] .wrap > .kcol{display:block;grid-column:1;grid-row:1 / span 6;align-self:stretch;margin-top:16px}
  :root[data-look="kite"] .kcol > .kstick{display:flex;flex-direction:column;gap:16px;
    position:sticky;top:64px;max-height:calc(100vh - 80px);overflow-y:auto}
  :root[data-look="kite"] .kstick > #markets{margin:0;display:flex;flex-direction:column;gap:0;border:1px solid var(--bd);
    border-radius:var(--r);background:var(--surface)}
  :root[data-look="kite"] .kside{display:flex;flex-direction:column;gap:16px}
  :root[data-look="kite"] .kbox{border:1px solid var(--bd);border-radius:var(--r);background:var(--surface)}
  :root[data-look="kite"] .kh{padding:11px 16px;font-size:12px;font-weight:600;letter-spacing:.5px;text-transform:uppercase;
    color:var(--ink-3);border-bottom:1px solid var(--bd-soft)}
  :root[data-look="kite"] .kb{padding:12px 16px}
  :root[data-look="kite"] .kliveb .kb{display:flex;align-items:center;justify-content:space-between;font-size:14px}
  :root[data-look="kite"] .klive{position:relative;min-width:82px;padding:6px 12px 6px 34px;font:inherit;font-size:13px;font-weight:600;
    color:var(--ink-2);background:var(--surface);border:1px solid var(--bd);border-radius:var(--r);cursor:pointer;text-align:left}
  :root[data-look="kite"] .klive::before{content:"";position:absolute;left:8px;top:50%;width:20px;height:10px;margin-top:-5px;
    border-radius:5px;background:var(--track)}
  :root[data-look="kite"] .klive::after{content:"";position:absolute;left:10px;top:50%;width:6px;height:6px;margin-top:-3px;
    border-radius:50%;background:var(--knob)}
  :root[data-look="kite"] .klive.on{color:#fff;background:#c62828;border-color:#c62828}
  :root[data-look="kite"] .klive.on::before{background:var(--knob)}
  :root[data-look="kite"] .klive.on::after{left:20px;background:#c62828}
  :root[data-look="kite"] .knum{font-size:28px;font-weight:400;line-height:1.2;margin-bottom:6px}
  :root[data-look="kite"] .kr{display:flex;justify-content:space-between;padding:3px 0;font-size:13px;color:var(--ink-3)}
  :root[data-look="kite"] .kr b{font-weight:500;color:var(--ink)}
  :root[data-look="kite"] .kmuted{font-size:13px;color:var(--ink-3);margin-top:6px}
  :root[data-look="kite"] .ktg{display:flex;flex-wrap:wrap;gap:6px 14px;margin:8px 0 4px;font-size:13px;color:var(--ink-3)}
  :root[data-look="kite"] .ktg .hit{color:var(--up);font-weight:500}
  :root[data-look="kite"] .kclear{margin-top:10px;width:100%;justify-content:center}
  :root[data-look="kite"] .klink{display:inline-block;margin-top:8px;font-size:13px;color:var(--accent);
    background:none;border:0;padding:0;font-family:inherit;cursor:pointer}
  :root[data-look="kite"] .klink:hover{text-decoration:underline}
  /* 2 and 3. the signal card: the trade first, the working after; the indicators beside the room to run */
  :root[data-look="kite"] .pane[data-pane="signal"].on{display:flex;flex-direction:column}
  :root[data-look="kite"] #sigcard{order:1}
  :root[data-look="kite"] #posgkcard{order:2}
  /* the market trend, the day's move and the confidence: a band across the top of the page (the user, 25 Sep 2026) */
  :root[data-look="kite"] .pane[data-pane="signal"] .top3{order:0;gap:36px;margin:2px 0 10px;padding:0 0 12px;
    border-bottom:1px solid var(--bd-soft);grid-template-columns:1fr 1.3fr .8fr}
  :root[data-look="kite"] .pane[data-pane="signal"] .top3 .card{margin:0;border-bottom:0;padding-top:8px;padding-bottom:0}
  :root[data-look="kite"] .pane[data-pane="signal"] .top3 .ring{display:grid;grid-template-columns:auto 1fr;grid-template-rows:auto auto;
    align-content:center;align-items:center;justify-items:start;column-gap:16px;row-gap:2px;padding-top:6px}
  :root[data-look="kite"] .pane[data-pane="signal"] .top3 .ring svg{grid-row:1 / span 2}
  :root[data-look="kite"] .pane[data-pane="signal"] .top3 .ring .sub2{text-align:left}
  :root[data-look="kite"] #sigcard{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);column-gap:44px}
  :root[data-look="kite"] #sigcard > *{grid-column:1 / -1;min-width:0}
  :root[data-look="kite"] #sigcard > .thead{order:1}
  :root[data-look="kite"] #sigcard > .hero{order:2}
  /* why a ticket is being held (with its clock), then Spot and Reward : risk, come straight under the verdict (the user, 25 Sep 2026) */
  :root[data-look="kite"] #twhy{order:3}
  :root[data-look="kite"] #tstats{order:4}
  :root[data-look="kite"] #tiles{order:5}
  :root[data-look="kite"] #tcontract{order:6}
  :root[data-look="kite"] #tissued{order:7}
  :root[data-look="kite"] #tlivestat{order:8}
  :root[data-look="kite"] #ftbox{order:8}
  :root[data-look="kite"] #lswitch{order:9}
  :root[data-look="kite"] #sigtrade{order:10}
  :root[data-look="kite"] #reason{order:14}
  :root[data-look="kite"] #tovernight{order:15}
  :root[data-look="kite"] #gauges{order:16;grid-column:1;grid-row:span 2}
  :root[data-look="kite"] #room{order:17;grid-column:2}
  :root[data-look="kite"] #sigcpr{order:17;grid-column:2}
  :root[data-look="kite"] #sigmovers{order:18;grid-column:2}
  :root[data-look="kite"] #risk{order:19}
  :root[data-look="kite"] #gnote{order:20}
  /* 12. the Dashboard: Kite's two big figures, then every index at a glance, the wider markets after */
  :root[data-look="kite"] .pane[data-pane="home"].on{display:flex;flex-direction:column}
  :root[data-look="kite"] .pane[data-pane="home"] .welcome{order:1}
  :root[data-look="kite"] .sessnote{order:2}
  :root[data-look="kite"] .kdash{display:block;order:2;margin:10px 0 6px}
  :root[data-look="kite"] .bcdash{order:2}
  :root[data-look="kite"] .kdsellers{order:2;margin:0 0 14px}
  :root[data-look="kite"] .dashbulk{order:3;display:flex;gap:10px;margin:0 0 18px;flex-wrap:wrap}
  :root[data-look="kite"] .kdlots{order:2;margin-top:10px}
  :root[data-look="kite"] .psum.kd-kpi{grid-template-columns:repeat(5,minmax(0,1fr));margin:10px 0 6px;padding:16px 0 18px;
    border-bottom:1px solid var(--bd-soft)}
  :root[data-look="kite"] .psum.kd-kpi b{font-size:26px;font-weight:400}
  :root[data-look="kite"] .psum.kd-kpi small{display:block;font-size:12px;color:var(--ink-3);margin-top:6px;line-height:1.5}
  :root[data-look="kite"] .psum.kd-kpi .kd-mkt b{font-size:17px;white-space:normal;line-height:1.3}
  :root[data-look="kite"] .psum.kd-kpi .kd-sw{margin-top:8px;font-size:12px;padding:5px 10px}
  :root[data-look="kite"] .psum.kd-kpi .kd-poslink{margin-left:6px;padding:2px 8px;font-size:12px;color:var(--accent);border-color:var(--accent)}
  :root[data-look="kite"] .kd-tabh{margin-top:22px}
  :root[data-look="kite"] .kd-tabh + table.kd-tab{margin-top:6px}
  :root[data-look="kite"] .pane[data-pane="home"] .hsec:has(#htoday){display:none}
  :root[data-look="kite"]:has(.pane[data-pane="home"].on) .kside :is(.kb-today,.kb-funds){display:none}
  :root[data-look="kite"] .pane[data-pane="home"] .hsec:has(#dgrid){order:4}
  :root[data-look="kite"] .pane[data-pane="home"] .hsec:has(#gmk){order:5}
  :root[data-look="kite"] .kd-top{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:36px;padding:8px 0 22px;border-bottom:1px solid var(--bd-soft)}
  :root[data-look="kite"] .kd-sumw{grid-column:1 / -1;min-width:0}
  :root[data-look="kite"] .kd-sum td:first-child b{white-space:nowrap}
  :root[data-look="kite"] .kd-sum td:first-child small{display:inline;margin-left:8px}
  :root[data-look="kite"] .kd-tab td,:root[data-look="kite"] .kd-tab th{font-variant-numeric:tabular-nums}
  :root[data-look="kite"] .kd-m{font-size:22px;font-weight:400;line-height:1.3;margin-top:8px}
  /* a real button, not link text - as a 13px link beside the 44px figures it was easy to miss (4 Oct 2026) */
  :root[data-look="kite"] .kd-sw{margin-top:12px;font-size:13px;padding:7px 14px;color:var(--accent);border-color:var(--accent);cursor:pointer}
  :root[data-look="kite"] .kd-l{font-size:15px;color:var(--ink-2);margin-bottom:6px}
  :root[data-look="kite"] .kd-n{font-size:44px;font-weight:300;line-height:1.1;letter-spacing:0}
  :root[data-look="kite"] .kd-s{font-size:13px;color:var(--ink-3);margin-top:6px}
  :root[data-look="kite"] table.kd-tab{width:100%;border-collapse:collapse;margin-top:18px;font-size:14px}
  :root[data-look="kite"] .kd-tab th{text-align:left;font-size:12px;font-weight:600;letter-spacing:.5px;text-transform:uppercase;
    color:var(--ink-3);padding:8px 10px;border-bottom:1px solid var(--bd);background:var(--raised)}
  :root[data-look="kite"] .kd-tab td{padding:12px 10px;border-bottom:1px solid var(--bd-soft)}
  :root[data-look="kite"] .kd-tab .r,:root[data-look="kite"] .kd-tab th.r{text-align:right}
  :root[data-look="kite"] .kd-tab tbody tr{cursor:pointer}
  :root[data-look="kite"] .kd-tab tbody tr:hover{background:var(--raised)}
  :root[data-look="kite"] .kd-tab small{color:var(--ink-3)}
  :root[data-look="kite"] .kd-posh{margin-top:26px}
  :root[data-look="kite"] table.kd-pos{margin-top:8px}
  :root[data-look="kite"] .kd-pos tbody tr{cursor:default}
  :root[data-look="kite"] .kd-pos .kd-closed td{color:var(--ink-2)}
  :root[data-look="kite"] .kd-pos .kd-when{font-size:12px;color:var(--ink-3);margin-top:2px;font-weight:400}
  :root[data-look="kite"] .kd-pos tfoot td{padding:8px 10px;font-weight:600;border-bottom:0}
  :root[data-look="kite"] .kd-pos .jbadge{margin-left:6px;vertical-align:1px}
  :root[data-look="kite"] .kd-posnone{margin-top:8px}
}
/* in the half-width column the room-to-run rows take the phone's form: name, points and level, the note under them */
@media (min-width:901px) and (max-width:1499px){
  :root[data-look="kite"] #room .rr{grid-template-columns:64px 1fr 1fr auto}
  :root[data-look="kite"] #room .rr-c{grid-column:1 / -1}
  :root[data-look="kite"] #room .rr-c:empty{display:none}
}
/* 11. (removed 16 Oct 2026 - the user: "remove the chart from the signal section so everything can have more room".
   On a very wide screen the chart used to sit beside the signal; the Signal page now keeps the whole width at every
   size, and the chart lives on its own Chart tab.) */

/* the theme switch, in the sidebar footer (the drawer's, on a phone) - every look */
.looksw{display:flex;align-items:center;gap:4px;margin:auto 0 8px;padding:10px 10px 0;font-size:12px;color:var(--ink-3)}
.looksw + .sidefoot{margin-top:0}
.looksw > span{margin-right:auto;font-weight:650;letter-spacing:.3px;text-transform:uppercase;font-size:12px}
.looksw button{font:inherit;font-size:12px;font-weight:650;color:var(--ink-2);background:var(--raised);
  border:1px solid var(--bd);border-radius:6px;padding:5px 9px;cursor:pointer;min-height:30px}
.looksw button.on{background:var(--accent);border-color:var(--accent);color:#fff}

/* =====================================================================
   THE PHONE PASS (24 Sep 2026) - "the phone layout is not easy to use and doesn't look good".
   Measured at 390px in every look: the top bar was two rows of chips that ran off the
   right edge (funds cut mid-word) with the page's name squeezed to an icon, Home was
   16px wider than the screen, and the AI desk's switches were pills of three different
   widths. Now: one slim top bar (menu + where you are + the market's state), the market
   and broker chips live at the top of the menu, cards and buttons are sized to be pressed
   with a thumb, and nothing is wider than the screen.
   ===================================================================== */
.sidechips{display:none}
@media (max-width:720px){
  /* -- the top bar -- */
  header .hd{flex-wrap:nowrap;gap:8px;padding:8px 12px;min-height:52px;align-items:center}
  .hd .navbtn{flex:1 1 auto;justify-content:flex-start;min-width:0;padding:6px 12px 6px 10px;min-height:40px}
  .hd .navbtn span{max-width:none;font-size:15px;font-weight:700}
  .hd .status{flex:0 0 auto;padding:6px 10px;gap:6px;min-height:36px}
  .hd .status .st-mkt{overflow:visible;text-overflow:clip;max-width:none;font-size:12.5px;white-space:nowrap}
  /* Keep the menu copies available while the drawer is open. */
  .sidechips{display:flex;flex-direction:column;gap:8px;margin:0 0 14px;padding:0 4px}
  .sidechips .chip{display:flex;justify-content:flex-start;min-height:40px;white-space:normal;line-height:1.3}
  .sidechips .chip[hidden],.sidechips .chip[style*="display: none"]{display:none}
  /* -- nothing wider than the screen -- */
  .welcome{gap:12px;align-items:stretch}
  .welcome .acts{display:grid;grid-template-columns:1fr 1fr;gap:8px;width:100%}
  .welcome .acts .lbtn{display:flex;align-items:center;justify-content:center;text-align:center;min-width:0}
  /* -- cards, sized for a thumb -- */
  .wrap{padding-left:12px;padding-right:12px}
  .card{padding:14px}
  .markets{gap:8px;margin-top:12px}
  .mkt{padding:10px 12px}
  .htitle{font-size:26px}
  /* -- rows of switches: full width, one under another, all the same size -- */
  .thead{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
  .thead > .eyebrow{flex:1 0 100%;margin:0}
  .thead > .lbtn,.thead > .ailots{flex:1 1 100%;justify-content:center;text-align:center}
  .thead > .ailots{display:flex;justify-content:space-between;align-items:center}
  .thead > .ailots select{flex:0 1 55%}
  /* ...but the Signal ticket's own head stays one row - its name, the OPEN tag and Clear ticket on the right, a thumb's
     height - and only the live-orders switch takes a row of its own (16 Oct 2026: "rearrange ... alignments") */
  #sigcard > .thead > .eyebrow{flex:0 1 auto}
  #sigcard > .thead > .lbtn.tclear{flex:0 0 auto;margin-left:auto;min-height:44px;padding:0 16px}
  /* -- the bottom bar: labels always visible, the current section clear -- */
  .botnav{padding:4px 4px calc(4px + env(safe-area-inset-bottom))}
  .botnav button{min-height:52px;font-size:12px;gap:2px}
  /* a column may shrink below its content, or one wide child makes the whole page wider than the screen */
  .grid > *,.top3 > *,.tiles > *,.panes,.pane,.card,#colL,#colR{min-width:0}
  .grid2{grid-template-columns:minmax(0,1fr)}     /* auto-fit at 320px minimum is wider than a 320px phone's column */
  .scrctl{flex-wrap:wrap}
  #scrnote{white-space:normal;overflow-wrap:anywhere}
}
@media (max-width:340px){
  .botnav{gap:0;padding-left:2px;padding-right:2px}
  .botnav button{padding-left:0;padding-right:0}
}
/* =====================================================================
   THE REDESIGN (16 Oct 2026) - the user, after the clickable preview: "yes i like this ... work the same theme
   design on website also", "dont remove any of the tab section keep the data as like it is".
   One layer over the Zerodha look: every page, panel and figure stays where it was, with the same data; what changes
   is the type (Geist for text, Geist Mono for figures, Bricolage Grotesque for headlines - all three served from
   vendor/fonts, OFL), the colours (deep layered panels in dark, a cool off-white in light; one blue for actions,
   green and red only ever for profit and loss) and the shapes (rounded panels with a soft shadow, a floating menu
   bar). Still nothing moves and nothing glows. redesign_test.py checks the contrast of both schemes.
   ===================================================================== */
@font-face{font-family:"Geist";src:url("/vendor/fonts/geist.woff2") format("woff2");font-weight:100 900;font-style:normal;font-display:swap}
@font-face{font-family:"Geist Mono";src:url("/vendor/fonts/geist-mono.woff2") format("woff2");font-weight:100 900;font-style:normal;font-display:swap}
@font-face{font-family:"Bricolage Grotesque";src:url("/vendor/fonts/bricolage.woff2") format("woff2");font-weight:200 800;font-style:normal;font-display:swap}
:root[data-look="kite"]{
  --f-ui:"Geist",-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Arial,sans-serif;
  --f-mono:"Geist Mono",ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
  --f-disp:"Bricolage Grotesque","Geist",-apple-system,BlinkMacSystemFont,sans-serif;
  --bg:#f4f5f9; --surface:#ffffff; --raised:#f6f7fb; --sunken:#eceef4;
  --bd:#e2e5ec; --bd-soft:#eceef3;
  --ink:#0d1220; --ink-2:#4a5468; --ink-3:#5f687c;
  --up:#0a7d53; --down:#c93535; --warn:#9a5900; --accent:#4b5ce6;
  --brand:#4b5ce6; --accent-strong:#3a4bd6; --accent-text:#3a4bd6;
  --ema-fast:#4b5ce6; --ema-slow:#9a5900; --vwap:#8e44ad;
  --rsi:#0f8a7e; --macd-line:#b0305c; --macd-signal:#5c6f8a; --adx:#a1840a; --supertrend:#0a7d53;
  --note-bg:#fff7e0; --note-bd:#efd9a0; --note-ink:#5f4b00; --note-strong:#8a5a00;
  --warn-bg:#fff1ec; --warn-bd:#ffd0bd; --warn-strong:#c2410c;
  --ok-bg:#e6f4ee; --ok-bd:#b5dcc8; --hold-bg:#fff3d6;
  --atm:#eef0fd; --track:#c9cdd6; --knob:#ffffff; --scrim:rgba(13,18,32,.35);
  --wash-a:rgba(10,125,83,.07); --wash-b:rgba(75,92,230,.07);
  --shadow:0 1px 2px rgba(15,20,40,.05),0 18px 36px -26px rgba(15,20,40,.28);
  --r:14px; --r-sm:10px; --r-lg:18px;
}
:root[data-look="kite"][data-scheme="dark"]{
  --bg:#07090d; --surface:#0f131a; --raised:#141922; --sunken:#0b0e14;
  --bd:#1f2530; --bd-soft:#181d26;
  --ink:#eef1f6; --ink-2:#aab3c2; --ink-3:#8a93a4;
  --up:#2fd39a; --down:#ff6b6b; --warn:#f5b84a; --accent:#8b9bff;
  --brand:#8b9bff; --accent-strong:#5263e4; --accent-text:#9aa8ff;
  --ema-fast:#8b9bff; --ema-slow:#f5b84a; --vwap:#c08adf;
  --rsi:#2dd4bf; --macd-line:#f06595; --macd-signal:#9fb0c9; --adx:#e6c229; --supertrend:#2fd39a;
  --note-bg:#1d1a10; --note-bd:#3a3218; --note-ink:#e8dca8; --note-strong:#f5b84a;
  --warn-bg:#2a1a16; --warn-bd:#4d2c22; --warn-strong:#ff8a65;
  --ok-bg:#0f2a21; --ok-bd:#1f4d3b; --hold-bg:#2a2312;
  --atm:#18203a; --track:#3a404c; --knob:#eef1f6; --scrim:rgba(0,0,0,.6);
  --wash-a:rgba(47,211,154,.08); --wash-b:rgba(93,111,240,.09);
  --shadow:0 1px 0 rgba(255,255,255,.035) inset,0 20px 40px -26px rgba(0,0,0,.85);
}
/* -- type -- */
:root[data-look="kite"] body{font-family:var(--f-ui);font-size:14px;line-height:1.5;
  background:radial-gradient(1100px 520px at 12% -8%,var(--wash-b),transparent 62%),
             radial-gradient(900px 480px at 100% 0%,var(--wash-a),transparent 60%),var(--bg);background-attachment:fixed}
:root[data-look="kite"] :is(h1,h2,.htitle,.welcome h1){font-family:var(--f-disp);font-weight:700;letter-spacing:-.6px}
:root[data-look="kite"] :is(h3){font-weight:600;letter-spacing:-.1px}
:root[data-look="kite"] .herocard #bias{font-family:var(--f-disp);font-weight:800;letter-spacing:-1.6px;line-height:1}
:root[data-look="kite"] :is(.tile .v,.daymove .big,.mkt .px,.rung .n,.ticker .tk-p,.psum b,.pdet b,.rrfig b,.rr-p,.rr-to,.gv){
  font-family:var(--f-mono);letter-spacing:-.4px}
:root[data-look="kite"] :is(td,.knum,.kr b,.tile .v,.mkt .px){font-variant-numeric:tabular-nums}
:root[data-look="kite"] :is(.tile .v,.knum){font-weight:500}
:root[data-look="kite"] .psum .kd-mkt b{font-family:var(--f-ui);letter-spacing:-.2px}
:root[data-look="kite"] :is(.psum span,.pdet span,.rrfig span){text-transform:none;letter-spacing:0;font-weight:500}
/* the strip of index prices under the menu: on the page's own ground, not a grey band */
:root[data-look="kite"] .ticker{background:transparent;border-bottom:0}
/* labels: small, grey, sentence case - the capitals of the old look shouted over the figures they name */
:root[data-look="kite"] :is(table th,.tile .l,.session .l,.mkt .nm,.kh,.eyebrow,.rr-h){text-transform:none;letter-spacing:0;font-weight:500}
:root[data-look="kite"] :is(.kh,.eyebrow,.rr-h){font-size:13px;color:var(--ink-2);font-weight:600}
:root[data-look="kite"] #markets::before{text-transform:none;letter-spacing:0;font-size:13px;color:var(--ink-2)}
/* -- panels: the sections become rounded panels again, each a step above the page -- */
:root[data-look="kite"] .pane > :is(.card,.top3 > .card,.grid > .card,.grid2 > .card),
:root[data-look="kite"] .pane > :is(.grid,.grid2) > .card,
:root[data-look="kite"] :is(.kbox,.kstick > #markets,.tile,.tstat,.risk,.gmk .q,.dcard,.session){
  background:var(--surface);border:1px solid var(--bd);border-radius:var(--r-lg);box-shadow:var(--shadow) !important}
:root[data-look="kite"] .pane > .card,:root[data-look="kite"] .pane > :is(.grid,.grid2) > .card{padding:18px 20px;margin-bottom:16px}
:root[data-look="kite"] .pane[data-pane="signal"] .top3{gap:16px;border-bottom:0;padding-bottom:0}
:root[data-look="kite"] .pane[data-pane="signal"] .top3 .card{background:var(--surface);border:1px solid var(--bd);
  border-radius:var(--r-lg);box-shadow:var(--shadow) !important;padding:16px 18px !important}
:root[data-look="kite"] .herocard#sigcard{background:radial-gradient(900px 360px at 0% 0%,var(--wash-a),transparent 60%),var(--surface);
  border:1px solid var(--bd);border-radius:20px;box-shadow:var(--shadow) !important;padding:22px 24px !important}
:root[data-look="kite"] :is(.tile,.tstat,.risk){background:var(--raised);box-shadow:none !important;border-radius:var(--r)}
:root[data-look="kite"] .kh{border-bottom:1px solid var(--bd-soft)}
:root[data-look="kite"] :is(.scrwrap,.chainwrap,.watchwrap,.tvframe){border-radius:var(--r);overflow:hidden}
:root[data-look="kite"] :is(table.scr th,table.chain th,th){background:var(--raised)}
:root[data-look="kite"] :is(.rung .bar,.gauge .gt,.sectbar,.mvbar){border-radius:999px}
:root[data-look="kite"] :is(.rung .bar i,.gauge .gt i){border-radius:999px}
/* -- controls -- */
:root[data-look="kite"] :is(.lbtn,.chip,.pill,.navbtn,.status,button,select,input:not([type=checkbox]):not([type=radio]),textarea){border-radius:var(--r-sm)}
:root[data-look="kite"] :is(.lbtn,.navbtn){font-weight:500}
:root[data-look="kite"] :is(.tag,.badge){border-radius:999px;font-weight:600}
:root[data-look="kite"] :is(.lbtn.on,.lbtn.tf.on,.aipicker .lbtn.on,.acct i,.bmsg.user,.skip,.looksw button.on){background:var(--accent-strong);
  border-color:var(--accent-strong);color:#fff}
:root[data-look="kite"] .notice.risk{border-radius:var(--r)}
@media (min-width:901px){
  :root[data-look="kite"] .wrap > .kcol{margin-top:4px}
  :root[data-look="kite"] .kcol > .kstick{top:84px;max-height:calc(100vh - 96px)}
  :root[data-look="kite"] #markets .mkt{background:transparent}
  :root[data-look="kite"] #markets .mkt[aria-selected="true"]{background:var(--raised)}
  :root[data-look="kite"] .kstick > #markets{overflow:hidden}
}
/* -- the Signal page (stage 4): the ladder as a trade slip, highest target at the top down to the stop, each level a step
   on one line; the votes summed up as a ring over their rows -- */
:root[data-look="kite"] #ladder{display:flex;flex-direction:column;gap:0;background:var(--raised);border:1px solid var(--bd);
  border-radius:var(--r);padding:6px 16px;margin-top:6px}
:root[data-look="kite"] #ladder:has(> .rung:nth-child(4):last-child) > .rung:nth-child(1){order:3}
:root[data-look="kite"] #ladder:has(> .rung:nth-child(4):last-child) > .rung:nth-child(2){order:2}
:root[data-look="kite"] #ladder:has(> .rung:nth-child(4):last-child) > .rung:nth-child(3){order:1}
:root[data-look="kite"] #ladder:has(> .rung:nth-child(4):last-child) > .rung:nth-child(4){order:4}
:root[data-look="kite"] #ladder > .rung{display:grid;grid-template-columns:22px minmax(0,1fr) auto 52px minmax(70px,auto);
  grid-template-areas:"d k n od rs" ". bar bar bar bar";align-items:center;column-gap:12px;row-gap:7px;padding:11px 0;
  position:relative;border:0;margin:0;background:transparent}
:root[data-look="kite"] #ladder > .rung + .rung{border-top:1px dashed var(--bd)}
:root[data-look="kite"] #ladder > .rung::before{content:"";grid-area:d;justify-self:center;width:12px;height:12px;border-radius:50%;
  border:2px solid var(--ink-3);background:var(--surface)}
:root[data-look="kite"] #ladder > .rung.done::before{background:var(--up);border-color:var(--up)}
:root[data-look="kite"] #ladder > .rung:nth-child(4):last-child::before{border-color:var(--down)}
:root[data-look="kite"] #ladder > .rung > .k{grid-area:k;font-weight:600;font-size:13.5px;min-width:0}
:root[data-look="kite"] #ladder > .rung > .bar{grid-area:bar;height:5px;margin:0}
:root[data-look="kite"] #ladder > .rung > .n{grid-area:n;font-size:15px;text-align:right}
:root[data-look="kite"] #ladder > .rung > .od{grid-area:od;text-align:right;font-family:var(--f-mono);font-size:12.5px}
:root[data-look="kite"] #ladder > .rung > .rs{grid-area:rs;text-align:right;font-family:var(--f-mono);font-size:13px;font-variant-numeric:tabular-nums}
@media (max-width:560px){:root[data-look="kite"] #ladder > .rung{grid-template-columns:18px minmax(0,1fr) auto auto;
  grid-template-areas:"d k n rs" ". bar bar bar"}
  :root[data-look="kite"] #ladder > .rung > .od{display:none}}
:root[data-look="kite"] details.about > summary{text-transform:none;letter-spacing:0;font-size:13px;font-weight:500}
:root[data-look="kite"] .vring{display:flex;align-items:center;gap:14px;padding:6px 0 10px;margin-bottom:4px;border-bottom:1px solid var(--bd-soft)}
:root[data-look="kite"] .vring svg{width:76px;height:76px;flex:0 0 76px}
:root[data-look="kite"] .vring-n{font-family:var(--f-disp);font-weight:800;font-size:19px;fill:var(--ink)}
:root[data-look="kite"] .vring b{display:block;font-size:15px;font-weight:600}
:root[data-look="kite"] .vring span{display:block;font-size:12.5px;color:var(--ink-3);margin-top:2px}
:root[data-look="kite"] .rrbars{display:flex;flex-direction:column;gap:8px;margin:2px 0 14px;max-width:560px}
:root[data-look="kite"] .rrb{display:grid;grid-template-columns:110px minmax(0,1fr) auto;gap:12px;align-items:center;font-size:12.5px;color:var(--ink-3)}
:root[data-look="kite"] .rrb i{display:block;height:9px;border-radius:999px;background:var(--sunken);overflow:hidden}
:root[data-look="kite"] .rrb u{display:block;height:100%;border-radius:999px}
:root[data-look="kite"] .rrb b{font-family:var(--f-mono);font-weight:500;color:var(--ink);font-variant-numeric:tabular-nums}
/* -- the Dashboard's broker cards (stage 3) -- */
:root[data-look="kite"] .bkrow{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,380px),1fr));gap:16px;margin:4px 0 22px}
:root[data-look="kite"] .bk{background:var(--surface);border:1px solid var(--bd);border-radius:var(--r-lg);box-shadow:var(--shadow) !important;
  display:flex;flex-direction:column;min-width:0;overflow:hidden}
:root[data-look="kite"] .bk-h{display:flex;align-items:center;gap:12px;padding:16px 18px 0}
:root[data-look="kite"] .bk-logo{width:40px;height:40px;flex:0 0 40px;border-radius:11px;display:grid;place-items:center;color:#fff;
  font-family:var(--f-disp);font-weight:800;font-size:15px}
:root[data-look="kite"] .bk-h > div{min-width:0}
:root[data-look="kite"] .bk-h b{display:block;font-size:15px;font-weight:600}
:root[data-look="kite"] .bk-h > div span{display:block;font-size:12.5px;color:var(--ink-3);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
:root[data-look="kite"] .bk-h .tag{margin-left:auto;flex:none;font-size:12px;padding:3px 9px;border:1px solid var(--bd)}
:root[data-look="kite"] .bk-h .tag.open{background:var(--ok-bg);color:var(--up);border-color:var(--ok-bd)}
:root[data-look="kite"] .bk-h .tag.hold{background:var(--hold-bg);color:var(--note-strong);border-color:var(--note-bd)}
:root[data-look="kite"] .bk-h .tag.warn{background:var(--warn-bg);color:var(--warn-strong);border-color:var(--warn-bd)}
:root[data-look="kite"] .bk-bal{padding:14px 18px 0}
:root[data-look="kite"] .bk-bal span{font-size:12.5px;color:var(--ink-3)}
:root[data-look="kite"] .bk-bal b{display:block;font-family:var(--f-disp);font-weight:800;font-size:36px;letter-spacing:-1.3px;line-height:1.1}
:root[data-look="kite"] .bk-bar{height:8px;border-radius:999px;background:var(--sunken);margin:12px 18px 0;overflow:hidden}
:root[data-look="kite"] .bk-bar i{display:block;height:100%;background:var(--accent);border-radius:999px}
:root[data-look="kite"] .bk-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;padding:14px 18px 16px}
:root[data-look="kite"] .bk-grid span{display:block;font-size:12px;color:var(--ink-3)}
:root[data-look="kite"] .bk-grid b{display:block;font-family:var(--f-mono);font-weight:500;font-size:14.5px;margin-top:2px;white-space:nowrap;
  letter-spacing:-.3px;font-variant-numeric:tabular-nums}
:root[data-look="kite"] .bk-f{margin-top:auto;border-top:1px solid var(--bd-soft);padding:11px 18px;display:flex;align-items:center;gap:6px 16px;
  flex-wrap:wrap;font-size:12.5px;color:var(--ink-3)}
:root[data-look="kite"] .bk-f b{color:var(--ink-2);font-weight:500}
:root[data-look="kite"] .bk-f .lbtn{text-decoration:none;padding:7px 12px}
@media (max-width:520px){:root[data-look="kite"] .bk-grid{grid-template-columns:repeat(2,minmax(0,1fr))}}
/* -- the market switch in the bar, and the watchlist as a row of tiles across the top (stage 2) -- */
.mseg{display:none}
@media (min-width:901px){
  :root[data-look="kite"] .mseg:not([hidden]){display:flex;gap:2px;background:var(--raised);border:1px solid var(--bd);border-radius:11px;
    padding:3px;margin-left:4px;flex:none}
  :root[data-look="kite"] .mseg button{display:flex;align-items:center;gap:6px;border:0;background:transparent;border-radius:8px;
    padding:6px 11px;font:inherit;font-size:12.5px;font-weight:600;color:var(--ink-3);cursor:pointer;white-space:nowrap}
  :root[data-look="kite"] .mseg button:hover{color:var(--ink)}
  :root[data-look="kite"] .mseg button[aria-pressed="true"]{background:var(--accent-strong);color:#fff}
  :root[data-look="kite"] .mseg small{font-family:var(--f-mono);font-weight:500;opacity:.8}
  :root[data-look="kite"] .wrap > .mrail{grid-column:1 / -1;grid-row:1;margin-top:16px}
  :root[data-look="kite"] .wrap > .kcol{grid-row:2 / span 6;margin-top:14px}
  :root[data-look="kite"] .mrail > #markets{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:10px;margin:0;
    border:0;background:none;box-shadow:none !important;overflow:visible}
  :root[data-look="kite"] .mrail > #markets::before{display:none}
  :root[data-look="kite"] .mrail #markets .mkt{border:1px solid var(--bd);border-radius:var(--r);background:var(--surface);
    padding:12px 14px;box-shadow:var(--shadow) !important;position:relative;overflow:hidden}
  :root[data-look="kite"] .mrail #markets .mkt:last-child{border-bottom:1px solid var(--bd)}
  :root[data-look="kite"] .mrail #markets .mkt:hover{border-color:var(--ink-3)}
  :root[data-look="kite"] .mrail #markets .mkt[aria-selected="true"]{border-color:var(--accent);
    background:linear-gradient(180deg,var(--atm),var(--surface) 75%)}
  :root[data-look="kite"] .mrail #markets .mkt[aria-selected="true"]::before{display:none}
  :root[data-look="kite"] .mrail #markets .mkt .px{font-size:18px}
}
@media (max-width:900px){
  :root[data-look="kite"] .botnav{border-top:1px solid var(--bd);box-shadow:0 -12px 30px -20px rgba(0,0,0,.5) !important}
  :root[data-look="kite"] .botnav button.on{color:var(--accent)}
}
/* =====================================================================
   THE TERMINAL SCHEME (27 Oct 2026) - the user, after looking at order-block.com: "yes build the terminal theme".
   The dark scheme - every dark rule still applies - with a trading-terminal palette of its own: a near-black page under
   a faint grid, deep blue-black panels, neon green and pink-red for profit and loss, one violet for actions, headlines
   in a green-teal-blue gradient, figures in Geist Mono. Our own colours and type, nobody's name or logo. A third button
   in the menu's theme switch: data-skin="terminal" over data-scheme="dark" (the head script). redesign_test.py checks
   its contrast like the other two.
   ===================================================================== */
:root[data-look="kite"][data-scheme="dark"][data-skin="terminal"]{
  --bg:#07090d; --surface:#0d1118; --raised:#11161f; --sunken:#0a0d13;
  --bd:#1a212d; --bd-soft:#151b25;
  --ink:#edf2f9; --ink-2:#a2aec1; --ink-3:#7d889c;
  --up:#19e58c; --down:#ff4d67; --warn:#ffb020; --accent:#7b7bff;
  --brand:#7b7bff; --accent-strong:#5856f2; --accent-text:#9d9dff;
  --teal:#2dd4bf; --sky:#45b8ff;
  --ema-fast:#7b7bff; --ema-slow:#ffb020; --vwap:#f472b6;
  --rsi:#2dd4bf; --macd-line:#f472b6; --macd-signal:#a2aec1; --adx:#ffb020; --supertrend:#19e58c;
  --atm:#161c33;
  --grid:rgba(255,255,255,.03); --wash-a:rgba(25,229,140,.07); --wash-b:rgba(123,123,255,.09);
  --shadow:0 1px 0 rgba(255,255,255,.03) inset,0 18px 40px -16px rgba(0,0,0,.7);
}
/* the page: a terminal's faint grid under the two soft washes */
:root[data-look="kite"][data-skin="terminal"] body{
  background:linear-gradient(var(--grid) 1px,transparent 1px) 0 0/34px 34px,
             linear-gradient(90deg,var(--grid) 1px,transparent 1px) 0 0/34px 34px,
             radial-gradient(1100px 520px at 12% -8%,var(--wash-b),transparent 62%),
             radial-gradient(900px 480px at 100% 0%,var(--wash-a),transparent 60%),var(--bg);background-attachment:fixed}
/* headlines: tight, heavy, in the green-teal-blue gradient */
:root[data-look="kite"][data-skin="terminal"] :is(h1,.htitle,.welcome h1){font-family:var(--f-ui);font-weight:800;letter-spacing:-1px;
  background:linear-gradient(92deg,var(--up) 5%,var(--teal) 55%,var(--sky));-webkit-background-clip:text;background-clip:text;
  color:transparent}
:root[data-look="kite"][data-skin="terminal"] :is(h2,h3){font-family:var(--f-ui);font-weight:750;letter-spacing:-.5px}
:root[data-look="kite"][data-skin="terminal"] .herocard #bias{font-family:var(--f-ui);font-weight:800;letter-spacing:-1.6px}
/* figures: the numbers in the terminal's mono */
:root[data-look="kite"][data-skin="terminal"] :is(td.r,th.r,.knum,.kr b,.psum b,.ticker .tk-p,.mkt .px,.tile .v){font-family:var(--f-mono)}
:root[data-look="kite"][data-skin="terminal"] .psum .kd-mkt b{font-family:var(--f-ui)}      /* a market's name, not a figure */
/* the brand mark in the menu bar picks up the gradient too */
:root[data-look="kite"][data-skin="terminal"] :is(.sbrand b,.sbrand strong){
  background:linear-gradient(92deg,var(--up) 5%,var(--teal) 55%,var(--sky));-webkit-background-clip:text;background-clip:text;color:transparent}
@@INDIA@@
[id^="stocks-"]{line-height:1.5;font-size:14px;overflow-wrap:anywhere}
[id^="stocks-"] p{margin:8px 0}
[id^="stocks-"] summary{font-weight:650;padding:4px}
[id^="stocks-"] select{padding:6px 12px;color:var(--ink);background:var(--surface);border:1px solid var(--bd);border-radius:6px}
.pane [id^="stocks-"] .scrwrap{margin-top:16px;overflow:auto}
.pane [id^="stocks-"] th{cursor:default}
.pane [id^="stocks-"] .stale-stock{display:block;font-size:11px;color:var(--ink-2)}
.stock-older{padding:8px 12px;background:var(--raised);border-left:3px solid var(--ink-2)}
@@OTHER@@
@@END@@

/* Workspace surfaces. Keep direction, fills and order warnings on their own semantic colours. */
:root[data-look="kite"]{
  --f-ui:system-ui,-apple-system,sans-serif;--f-disp:var(--f-ui);
  --f-mono:ui-monospace,Menlo,monospace;
  --r-sm:7px;--r:10px;--r-lg:14px;
  --shadow:0 2px 4px rgb(17 43 62 / 5%);
  --space:clamp(14px,1.6vw,28px);
  --tint:color-mix(in srgb,var(--accent) 9%,var(--surface));
}
:root[data-look="kite"][data-scheme="light"]{
  --bg:#eff3f7;--surface:#fff;--raised:#f4f7fa;--sunken:#e7eef4;
  --ink:#12263c;--ink-2:#40556a;--ink-3:#57697d;--bd:#d5dfe8;--bd-soft:#e3eaf0;
  --brand:#1258ac;--accent:#1258ac;--accent-strong:#104f9a;--accent-text:#104f9a;--atm:#e5f1ff;
}
:root[data-look="kite"][data-scheme="dark"]:not([data-skin]){
  --bg:#091320;--surface:#111f30;--raised:#192b40;--sunken:#0b1929;
  --ink:#f0f6ff;--ink-2:#c3d2e3;--ink-3:#9cb1c8;--bd:#314359;--bd-soft:#25374c;
  --brand:#85bdff;--accent:#85bdff;--accent-strong:#195daa;--accent-text:#a0caff;--atm:#173457;
}
:root[data-look] :focus-visible{outline:3px solid var(--accent);outline-offset:3px;scroll-margin-block:100px}
:root[data-look] #side{background:#102338;color:#f5faff;border:0;overscroll-behavior:contain;
  --ink:#fff;--ink-2:#d4e1ef;--ink-3:#a8bbd1;--accent:#90c9ff;--accent-strong:#245ca3;
  --raised:#203851;--surface:#152c44;--bd:#395068;--bd-soft:#2b435c}
#side > *{flex-shrink:0}
#side .sbrand{font-size:19px;letter-spacing:-.6px;padding:6px 8px 18px}
#side .sbrand small{font-size:11px;line-height:1.5;text-transform:none;letter-spacing:0}
#side .mseg{margin:0 0 8px;flex-wrap:wrap}
#side .mseg button{flex:auto;justify-content:space-between}
#side .mgroup{font:700 11px/1.4 var(--f-ui);letter-spacing:1.4px;color:var(--ink-3)}
#side .mtoggle:hover,#side .tab:hover{background:#203951;color:white}
#side .tab{font-size:14px;line-height:1.35;font-weight:500;padding:9px 10px;border-radius:8px}
#side .tab.on i{color:#a6d7ff}
#side .tab.on{color:white;background:#25476c;border-color:#365d85;box-shadow:inset 3px 0 #89c8ff!important}
#side .looksw{padding:14px 0 0;flex-wrap:wrap}
#side .looksw span{width:100%}
#side .sidefoot{padding-inline:4px}
#navclose{display:none}
:root[data-look] header{display:block;top:0}
:root[data-look] header .hd{flex-wrap:wrap;overflow:visible}
:root[data-look] .hd .status{display:flex;flex-wrap:wrap;max-width:100%;height:auto;white-space:normal}
:root[data-look] .status :is(.feedtag,.st-clock){display:inline-flex}
:root[data-look] #riskbox{background:var(--note-bg);color:var(--note-ink);border:1px solid var(--note-bd);padding:10px 14px}
:root[data-look] #riskbox > summary{white-space:normal;overflow:visible;font-size:13px;line-height:1.55}
:root[data-look] :is(.sections,.mrail,.kcol,.kstick,.pane,.grid > *,.grid2 > *){min-width:0}
@media(min-width:901px){
  :root[data-look] .hd #kite{font-weight:650;padding:6px 12px;background:var(--tint);color:var(--accent-text)}
  :root[data-look] .hd{min-height:50px;padding:8px var(--space)}
  :root[data-look] .wrap{grid-template-columns:minmax(0,1fr) clamp(260px,20vw,344px);
    gap:0 var(--space);padding-inline:var(--space);max-width:1920px}
  :root[data-look] .wrap > *{grid-column:1 / -1}
  :root[data-look] .wrap > .mrail{grid-row:auto;margin-top:12px}
  :root[data-look] .wrap > .sections{grid-column:1;grid-row:work;margin-top:16px}
  :root[data-look] .wrap{grid-template-rows:repeat(5,auto) [work] auto [disclosures] auto}
  :root[data-look] .wrap > footer{grid-row:disclosures}
  :root[data-look] .wrap > #kcol{grid-column:2;grid-row:work;margin-top:16px}
  :root[data-look] #kcol .kstick{top:70px;max-height:calc(100dvh - 88px)}
  :root[data-look] #kside{gap:12px}
  :root[data-look] .mrail #markets .mkt{padding:10px 14px;box-shadow:none!important;min-width:0;
    grid-template-columns:minmax(0,1fr) minmax(0,1fr);overflow-wrap:anywhere}
  :root[data-look] .mrail #markets .mkt .ex{white-space:normal}
  :root[data-look] .mrail #markets .mkt .st{min-width:0;max-width:100%}
  :root[data-look] .mrail #markets .mkt[aria-selected=true]{background:var(--tint);box-shadow:inset 0 -3px var(--accent)!important}
}
@media(min-width:901px) and (max-width:1379px){
  :root[data-look] .wrap{display:block}
  :root[data-look] #kcol .kstick{position:static;max-height:none}
  :root[data-look] #kside{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));padding:4px}
  :root[data-look] #kside .kbox{min-width:0;overflow:auto}
}
@media(max-width:900px){
  #navclose{display:block;position:absolute;right:8px;top:10px;width:44px;height:44px;
    background:var(--raised);border:1px solid var(--bd);color:white;font-size:24px}
  #side .tab,#side button{min-height:44px}
  #side select{background:#19334d;color:white}
  :root[data-look] .hd .status{flex:1 1 auto;gap:7px}
  :root[data-look] .hd .row{flex:1 1 100%;min-width:0;flex-wrap:wrap!important;justify-content:space-between}
  :root[data-look] .hd .row .chip{max-width:100%;white-space:normal;overflow-wrap:anywhere;padding:4px;min-height:40px}
  :root[data-look] #mktsw:disabled{opacity:1;color:var(--ink)}
  :root[data-look] #navbtn{flex:0 1 auto}
  :root[data-look] .mrail #markets{grid-auto-columns:minmax(148px,1fr);overflow-x:auto;padding:4px}
  :root[data-look] .mrail .mkt :is(.nm,.ex,.st){white-space:normal;overflow-wrap:anywhere}
  :root[data-look] #side .sbrand{padding-right:44px}
  :root[data-look] .botnav button.on{background:var(--tint);border-radius:8px}
  :root[data-look] .botnav button{min-width:0;font-size:clamp(10px,3vw,12px)}
  :root[data-look] .pane > .card{padding:14px}
}

/* Panel titles, tables and tools */
:root[data-look] .pane .eyebrow{font:650 16px/1.4 var(--f-ui);letter-spacing:-.25px;text-transform:none;color:var(--ink)}
:root[data-look] .pane :is(.sub,.gnote,.hsub,.botwatchnote){line-height:1.6;font-size:13px}
:root[data-look] .pane :is(.scrwrap,.chainwrap,.watchwrap,.kd-sumw){overflow:auto;max-width:100%;border:1px solid var(--bd);border-radius:var(--r)}
:root[data-look] .pane th{font-size:12px;letter-spacing:.2px;color:var(--ink-2)}
:root[data-look] .pane td{font-variant-numeric:tabular-nums}
:root[data-look] .pane tbody tr:hover td{box-shadow:inset 0 -1px var(--accent)!important}
:root[data-look] .pane :is(.scrctl,.botwatch,.jhead,.lswitch){flex-wrap:wrap;gap:10px}
:root[data-look] .pane :is(.scrctl,.botwatch,#tsetcard > .gnote){background:var(--raised);padding:14px;border-radius:var(--r)}
:root[data-look] :is(.botlog,.tvframe,#cv){border:1px solid var(--bd);border-radius:var(--r)}
:root[data-look] .pane[data-pane=chart] :is(#colL,#colR) > .card{padding:16px;background:var(--surface);border:1px solid var(--bd);border-radius:var(--r-lg)}
:root[data-look] .pane :is(.jhead,.thead){padding-bottom:12px;border-bottom:1px solid var(--bd-soft)}
:root[data-look] .pane .grid2{grid-template-columns:repeat(auto-fit,minmax(min(100%,340px),1fr))}
:root[data-look] .pane .jbadge.live{font-weight:750;border:1px solid currentColor}

/* Data-heavy panes share a summary row, with controls kept separate from figures. */
:root[data-look] .pane :is(.chainkpi,.jkpi,.jkpi3):not(:empty){
  grid-template-columns:repeat(auto-fit,minmax(min(145px,100%),1fr));gap:16px;
  background:var(--raised);border-radius:var(--r);padding:14px}
:root[data-look] .pane .psum b{white-space:normal;overflow-wrap:anywhere}
:root[data-look] .pane :is(.clockbar,.mapbar,.jscope,.spkbar,.aipicker,.decbar,.dashbulk){
  flex-wrap:wrap;gap:8px;max-width:100%}
:root[data-look] .pane :is(.jcalhead,.jactions,.kdl-head){padding-block:10px}
:root[data-look] #kdlots{overflow-x:auto;padding:4px}
:root[data-look] #kdlots .kdl-tab{width:100%;max-width:none}
:root[data-look] #kdlots .kdl-tab td{padding:12px 12px 12px 4px}
:root[data-look] #tsetcard > .gnote{border-left:3px solid var(--warn);color:var(--ink-2)}
:root[data-look] .pane :is(.jnotes,.botstart,.admquick){margin-block:16px}
:root[data-look] #news{grid-template-columns:repeat(auto-fit,minmax(min(350px,100%),1fr));gap:12px;margin-top:16px}
:root[data-look] #news a{background:var(--raised);border:1px solid var(--bd);border-radius:var(--r);
  padding:16px;line-height:1.5;overflow-wrap:anywhere}
:root[data-look] #news a:hover{border-color:var(--accent)}
:root[data-look] #news .m{flex-wrap:wrap;margin-top:10px}
:root[data-look] .pane:is([data-pane=levels],[data-pane=greeks],[data-pane=spikes]).on{
  display:grid;grid-template-columns:repeat(auto-fit,minmax(min(420px,100%),1fr));column-gap:16px;align-items:start}
:root[data-look] :is(#lvlcard,#gkheadcard,#gkchaincard){grid-column:1/-1}
:root[data-look] .pane .grid2 > .card{min-width:0}
:root[data-look] .pane details.about{border-top:1px solid var(--bd-soft);padding-top:8px}
:root[data-look] .pane details.about > summary{color:var(--accent-text);font-weight:600;padding-block:6px}
:root[data-look] #feed::before{content:"Feed · ";white-space:pre}
:root[data-look] #mkt{white-space:normal;overflow-wrap:anywhere}
:root[data-look] #feed.off{color:var(--note-ink);background:var(--note-bg);border-color:var(--note-bd)}
:root[data-look] #tlivestat.err{background:var(--warn-bg);color:var(--warn-strong)}

/* Session overview */
:root[data-look] .welcome{background:linear-gradient(110deg,var(--tint),var(--surface) 80%);
  border:1px solid var(--bd);border-radius:var(--r-lg);padding:var(--space);gap:16px;flex-wrap:wrap}
:root[data-look] .welcome h1{font-size:clamp(23px,2vw,34px);letter-spacing:-.8px;overflow-wrap:anywhere}
:root[data-look] .welcome .eyebrow{color:var(--accent-text);font-size:12px;letter-spacing:1.4px;text-transform:uppercase}
:root[data-look] :is(.kd-kpi,.kpossum):not(:empty){display:grid;grid-template-columns:repeat(auto-fit,minmax(min(155px,100%),1fr));
  background:var(--surface);border:1px solid var(--bd);padding:16px;border-radius:var(--r-lg);gap:18px;overflow-wrap:anywhere}
:root[data-look] .psum.kd-kpi b{font-size:22px;font-weight:650}
:root[data-look] .kd-top{gap:16px}
:root[data-look] .dcard{padding:16px}
:root[data-look] .dcard:hover{border-color:var(--accent)}

/* Signal ticket, then context. Keep the actual ticket controls in DOM order. */
:root[data-look] .pane[data-pane=signal] .top3{order:3;gap:12px;grid-template-columns:repeat(auto-fit,minmax(min(225px,100%),1fr))}
:root[data-look] .herocard#sigcard{margin-top:0!important;padding:var(--space)!important;border-radius:var(--r-lg);
  background:linear-gradient(var(--tint),transparent 160px),var(--surface);column-gap:20px}
#sigcard > .thead{display:flex;align-items:center;flex-wrap:wrap;gap:10px}
#sigcard #teyebrow{color:var(--accent-text);font-size:14px;letter-spacing:1px;text-transform:uppercase}
#sigcard > .hero{margin:14px 0;flex-wrap:wrap}
#sigcard #bias{font-size:clamp(24px,2.6vw,38px);line-height:1.2;letter-spacing:-.8px;overflow-wrap:anywhere}
#sigcard #tlivestat,#sigcard #twhy,#sigcard #tovernight{padding:12px;border:1px solid currentColor;border-radius:var(--r);overflow-wrap:anywhere}
#sigcard #lswitch{background:var(--raised);border:1px solid var(--bd);padding:8px;border-radius:var(--r);margin-block:16px 8px}
#sigcard #lotswrap{flex-wrap:wrap;max-width:100%}
#sigcard #riskline:not(:empty){font-size:14px;padding:10px;margin:0}
#sigcard #ladder{background:var(--surface)}
#sigcard :is(#gauges,#room,#sigcpr,#sigmovers):not(:empty){border-top:1px solid var(--bd);padding-top:16px;margin-top:16px}
#sigcard :is(#ladder,#risk,#rr,#tiles):empty,#sigcard #risk:has(#riskline:empty){display:none}
@media(max-width:1100px){
  :root[data-look] #sigcard > :is(#gauges,#room,#sigcpr,#sigmovers){grid-column:1/-1;grid-row:auto}
  :root[data-look] #sigcard #tiles{grid-template-columns:repeat(2,minmax(0,1fr));row-gap:12px}
}
@media(max-width:560px){
  :root[data-look] #ladder{padding:4px 10px}
  :root[data-look] #ladder > .rung{grid-template-columns:14px minmax(0,1fr) auto;
    grid-template-areas:"d k n" ". od rs" ". bar bar";column-gap:8px}
  :root[data-look] #ladder > .rung > .od{display:block;text-align:left}
  :root[data-look] #ladder > .rung > .k{white-space:normal}
}

/* Desk shortcuts: align each title and description beside its icon. */
#dgrid .dcard{display:grid;grid-template-columns:36px minmax(0,1fr);
  gap:4px 12px;align-content:start;overflow-wrap:anywhere}
#dgrid .dcard .i{grid-row:1 / 3;display:grid;place-items:center;height:36px;
  background:var(--raised);border-radius:10px;color:var(--accent-text)}
#dgrid .dcard b{margin:0}
@media(max-width:540px){
  #dgrid{grid-template-columns:minmax(0,1fr)}
}

/* Let a long reading move below its label on narrow screens. */
:is(#pulse,#volstats,#gkstats,#intstats,#sgap){
  grid-template-columns:repeat(auto-fill,minmax(min(100%,250px),1fr));gap:6px 12px}
:is(#pulse,#volstats,#gkstats,#intstats,#sgap) > .pr{
  flex-wrap:wrap;row-gap:3px;overflow-wrap:anywhere;padding:8px 10px;
  background:var(--raised);border-bottom:0;border-radius:8px}
:is(#pulse,#volstats,#gkstats,#intstats,#sgap) > .pr > b{margin-inline-start:auto}

/* Subtle row guides, leaving highlighted days and hover states alone. */
:where(table.scr,table.watch) tbody tr:where(:nth-child(even):not(.today):not(:hover)){
  background-color:color-mix(in srgb,var(--ink) 3%,transparent)}
</style>
<script>
// There is one look, Zerodha's, in three schemes: white (the default), dark, and terminal (27 Oct 2026) - the dark
// scheme with a palette of its own, data-skin="terminal". Set before anything paints, so the page never flashes another
// one. `theme` is what the TradingView tab reads. The old three-look switch stored "terminal" in nbs.look.v1 for the
// dark screen; that becomes the dark scheme, anything else the white one.
(function(){
  const de = document.documentElement;
  let scheme = "light", skin = "";
  try{
    const v = localStorage.getItem("nbs.scheme.v1");
    scheme = (v === "dark" || v === "light") ? v : v === "terminal" ? "dark"
      : (localStorage.getItem("nbs.look.v1") === "terminal" ? "dark" : "light");
    if(v === "terminal") skin = "terminal";
  }catch(e){}
  de.dataset.look = "kite"; de.dataset.scheme = scheme; de.dataset.theme = scheme;
  if(skin) de.dataset.skin = skin;
  const m = document.querySelector('meta[name="color-scheme"]');
  if(m) m.setAttribute("content", scheme);
})();
</script></head><body>
<a class="skip" href="#main">Skip to content</a>
<div class="pal" id="pal" hidden>
 <div class="palbox" role="dialog" aria-label="Command palette">
  <input id="palq" placeholder="Jump to an index, a panel or a page&hellip;"
         autocomplete="off" spellcheck="false">
  <div class="pallist" id="pallist"></div>
  <div class="palhint"><span><kbd>&uarr;</kbd><kbd>&darr;</kbd> move</span>
   <span><kbd>&crarr;</kbd> run</span><span><kbd>esc</kbd> close</span></div>
 </div>
</div>

<div class="oc" id="oc" hidden>
 <div class="ocbox" role="dialog" aria-modal="true" aria-label="Contract chart">
  <div class="ochd">
   <div style="min-width:0">
    <div class="t" id="octitle">&mdash;</div>
    <div class="s" id="ocsub"></div>
    <div class="s oclive" id="oclive"></div>
   </div>
   <div class="sp">
    <span class="ocpnl" id="ocpnl" hidden></span>
    <button class="lbtn ocbtn otf" data-otf="1m" type="button">1m</button>
    <button class="lbtn ocbtn otf" data-otf="5m" type="button">5m</button>
    <button class="lbtn ocbtn otf" data-otf="15m" type="button">15m</button>
    <button class="lbtn ocbtn" id="occlose" type="button">Close</button>
   </div>
  </div>
@@INDIA@@
  <div class="chartcontext"><strong id="ocstatus"></strong><span id="occontext"></span></div>
@@OTHER@@
@@END@@
  <div class="occv" id="occv" role="img" aria-label="Candlestick chart of this contract's premium, moving with its live price"></div>
  <div class="ocnote" id="ocnote"></div>
 </div>
</div>

<aside class="side" id="side" aria-label="Workspace">
 <button id="navclose" type="button" aria-label="Close menu">×</button>
 <a class="sbrand" href="/" style="color:inherit;text-decoration:none">
  <svg width="26" height="26" viewBox="0 0 24 24" fill="none" aria-hidden="true"><rect x="1" y="1" width="22" height="22" rx="6" fill="#1b1b20" stroke="#2a2a31"/><rect x="4.6" y="11.5" width="2.2" height="6" rx="1" fill="#3a4050"/><rect x="8.3" y="9.5" width="2.2" height="8" rx="1" fill="#3a4050"/><rect x="12" y="6.5" width="2.6" height="11" rx="1.1" fill="#4d94e8"/><rect x="16.4" y="12.5" width="2.2" height="5" rx="1" fill="#3a4050"/><circle cx="13.3" cy="4.4" r="2.1" fill="#4caf50"/><path d="M12.4 4.4l.7.7 1.3-1.4" stroke="#0d1117" stroke-width="1" fill="none" stroke-linecap="round" stroke-linejoin="round"/></svg>
  <div>TradePicker<small id="sidesub">Nifty · Bank Nifty · Sensex · Bitcoin</small></div>
 </a>
 <div class="mseg" id="mseg" role="group" aria-label="Market" hidden></div>
 <div class="sidechips" id="sidechips">
  <select class="chip" id="sidemkt" hidden aria-label="Switch market"></select>
  <a class="chip" id="sidekite" href="/connect" hidden>Connect Zerodha</a>
 </div>
 <nav class="menu" id="tabs" role="tablist" aria-orientation="vertical" aria-label="Sections">
  <button class="tab on" data-tab="home" role="tab" type="button"><i><svg class="ico" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 11l9-7 9 7"/><path d="M5 10v10h14V10"/><path d="M10 20v-6h4v6"/></svg></i>Home</button>
  <button class="tab" data-tab="positions" role="tab" type="button"><i><svg class="ico" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="7" width="18" height="13" rx="2"/><path d="M8 7V5a2 2 0 012-2h4a2 2 0 012 2v2"/><path d="M3 13h18"/></svg></i>Positions</button>
  <button class="tab" data-tab="tradeset" role="tab" type="button"><i><svg class="ico" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 6h10M18 6h2M4 12h4M12 12h8M4 18h12M20 18h0"/><circle cx="16" cy="6" r="2"/><circle cx="10" cy="12" r="2"/><circle cx="18" cy="18" r="2"/></svg></i>Trade settings</button>
  <p class="mgroup">Desk</p>
  <button class="tab" data-tab="signal" role="tab" type="button"><i><svg class="ico" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="8"/><circle cx="12" cy="12" r="4"/><circle cx="12" cy="12" r="1"/></svg></i>Signal</button>
  <button class="tab" data-tab="chart" role="tab" type="button"><i><svg class="ico" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 19h16"/><path d="M5 15l4-4 3 3 6-7"/></svg></i>Chart</button>
  <button class="tab" data-tab="tradingview" role="tab" type="button"><i><svg class="ico" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="5" width="18" height="14" rx="2"/><path d="M7 14l3-4 3 3 4-6"/></svg></i>TradingView</button>
  <button class="tab" data-tab="chain" role="tab" type="button"><i><svg class="ico" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="4" y="4" width="16" height="16" rx="2"/><path d="M12 4v16M4 10h16M4 15h16"/></svg></i>Option chain</button>
@@INDIA@@
  <div class="mgrp" data-grp="tools">
   <button class="mgroup mtoggle" type="button" aria-expanded="true">Tools<span class="chev"><svg class="ico" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 9l6 6 6-6"/></svg></span></button>
   <div class="mgrp-items">
@@OTHER@@
@@END@@
  <button class="tab" data-tab="watchlist" role="tab" type="button"><i><svg class="ico" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3l2.6 5.6 6.1.7-4.5 4.2 1.2 6L12 16.6l-5.4 2.9 1.2-6-4.5-4.2 6.1-.7z"/></svg></i>Watchlist</button>
  <button class="tab" data-tab="journal" role="tab" type="button"><i><svg class="ico" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M5 4h11a3 3 0 013 3v13H8a3 3 0 01-3-3z"/><path d="M5 17a3 3 0 013-3h11"/></svg></i>Journal</button>
  <button class="tab" data-tab="marketbot" role="tab" type="button"><i><svg class="ico" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 11.5a8.38 8.38 0 01-.9 3.8 8.5 8.5 0 01-7.6 4.7 8.38 8.38 0 01-3.8-.9L3 20l1.9-5.7a8.38 8.38 0 01-.9-3.8 8.5 8.5 0 014.7-7.6 8.38 8.38 0 013.8-.9h.5a8.48 8.48 0 018 8v.5z"/></svg></i>Ask TradePicker<b class="botdot" id="botdot" hidden></b></button>
  <button class="tab" data-tab="aidesk" role="tab" type="button"><i><svg class="ico" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="5" y="7" width="14" height="12" rx="2"/><path d="M12 3v4M9 12h.01M15 12h.01M9 16h6"/></svg></i>AI trades</button>
@@INDIA@@
   </div>
  </div>
@@OTHER@@
@@END@@
  <div class="mgrp" data-grp="market">
   <button class="mgroup mtoggle" type="button" aria-expanded="true">Market<span class="chev"><svg class="ico" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 9l6 6 6-6"/></svg></span></button>
   <div class="mgrp-items">
    <button class="tab" data-tab="xray" role="tab" type="button"><i><svg class="ico" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="4" cy="12" r="2"/><circle cx="20" cy="12" r="2"/><path d="M6 12c4 0 5-6 9-6M6 12h12M6 12c4 0 5 6 9 6"/></svg></i>Market X-Ray</button>
    <button class="tab" data-tab="gates" role="tab" type="button"><i><svg class="ico" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="5" cy="12" r="2"/><circle cx="12" cy="12" r="2"/><circle cx="19" cy="12" r="2"/><path d="M7 12h3M14 12h3"/></svg></i>Gate tracks</button>
    <button class="tab" data-tab="market" role="tab" type="button"><i><svg class="ico" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="4" y="4" width="7" height="7" rx="1"/><rect x="13" y="4" width="7" height="7" rx="1"/><rect x="4" y="13" width="7" height="7" rx="1"/><rect x="13" y="13" width="7" height="7" rx="1"/></svg></i>Market</button>
    <button class="tab" data-tab="pulse" role="tab" type="button"><i><svg class="ico" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 12h4l2-6 4 12 2-6h6"/></svg></i>Market pulse</button>
@@INDIA@@
    <button class="tab" data-tab="breakouts" role="tab" type="button"><i aria-hidden="true">↗</i>Breakout Circle</button>
    <button class="tab" data-tab="trendflip" role="tab" type="button"><i aria-hidden="true">⇅</i>Trend Flip</button>
    <button class="tab" data-tab="pricezones" role="tab" type="button"><i aria-hidden="true">▤</i>Order block-style zones</button>
@@OTHER@@
@@END@@
    <button class="tab" data-tab="screener" role="tab" type="button"><i><svg class="ico" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="11" cy="11" r="6"/><path d="M20 20l-4.5-4.5"/></svg></i>Screener</button>
    <button class="tab" data-tab="sector" role="tab" type="button"><i><svg class="ico" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3v9h9"/><path d="M20.5 15A9 9 0 1112 3"/></svg></i>Sector scope</button>
    <button class="tab" data-tab="spikes" role="tab" type="button"><i><svg class="ico" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M13 3L5 13h6l-1 8 8-10h-6z"/></svg></i>Momentum spikes</button>
   </div>
  </div>
  <div class="mgrp" data-grp="analysis">
   <button class="mgroup mtoggle" type="button" aria-expanded="true">Analysis<span class="chev"><svg class="ico" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 9l6 6 6-6"/></svg></span></button>
   <div class="mgrp-items">
    <button class="tab" data-tab="vol" role="tab" type="button"><i><svg class="ico" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 9c2-2 4-2 6 0s4 2 6 0 4-2 6 0"/><path d="M3 15c2-2 4-2 6 0s4 2 6 0 4-2 6 0"/></svg></i>Volatility</button>
    <button class="tab" data-tab="greeks" role="tab" type="button"><i><svg class="ico" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 4L4 20h16z"/></svg></i>Greeks &amp; IV</button>
    <button class="tab" data-tab="levels" role="tab" type="button"><i><svg class="ico" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 7h16M4 12h10M4 17h16"/></svg></i>Levels</button>
    <button class="tab" data-tab="gann" role="tab" type="button"><i><svg class="ico" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="4" y="4" width="16" height="16" rx="2"/><path d="M4 12h16M12 4v16M8 8h8v8H8z"/></svg></i>Gann levels</button>
    <button class="tab" data-tab="internals" role="tab" type="button"><i><svg class="ico" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M5 20V10M10 20V5M15 20v-7M20 20v-4"/></svg></i>Internals</button>
    <button class="tab" data-tab="strength" role="tab" type="button"><i><svg class="ico" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 17l6-6 4 4 6-7"/><path d="M15 8h5v5"/></svg></i>Relative strength</button>
    <button class="tab" data-tab="season" role="tab" type="button"><i><svg class="ico" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="4" y="5" width="16" height="15" rx="2"/><path d="M4 10h16M9 3v4M15 3v4"/></svg></i>Seasonality</button>
   </div>
  </div>
  <div class="mgrp" data-grp="research">
   <button class="mgroup mtoggle" type="button" aria-expanded="true">Research<span class="chev"><svg class="ico" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 9l6 6 6-6"/></svg></span></button>
   <div class="mgrp-items">
    <button class="tab" data-tab="news" role="tab" type="button"><i><svg class="ico" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="4" y="5" width="16" height="14" rx="2"/><path d="M8 9h8M8 13h8M8 16h5"/></svg></i>News</button>
    <button class="tab" data-tab="record" role="tab" type="button"><i><svg class="ico" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="6" y="4" width="12" height="17" rx="2"/><path d="M9 4h6v3H9z"/><path d="M9 14l2 2 4-4"/></svg></i>Record</button>
   </div>
  </div>
  <p class="mgroup">Account</p>
  <a class="tab" href="/connect"><i><svg class="ico" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M10 14a4 4 0 005.7 0l3-3a4 4 0 00-5.7-5.7l-1 1"/><path d="M14 10a4 4 0 00-5.7 0l-3 3a4 4 0 005.7 5.7l1-1"/></svg></i>Zerodha</a>
  <a class="tab" href="/how-it-works"><i><svg class="ico" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M9.5 9.5a2.5 2.5 0 015 .5c0 2-2.5 2-2.5 4"/><path d="M12 17h.01"/></svg></i>How it works</a>
  <button class="tab" data-tab="admin" role="tab" type="button" hidden><i><svg class="ico" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3l8 3v6c0 5-3.5 8-8 9-4.5-1-8-4-8-9V6z"/></svg></i>Admin</button>
</nav>
 <div class="looksw" id="looksw" role="group" aria-label="Theme"><span>Theme</span>
  <button type="button" data-scheme="light">White</button><button type="button" data-scheme="dark">Dark</button><button type="button" data-scheme="terminal">Terminal</button></div>
 <div class="sidefoot">
  <div class="su">Signed in<b id="sideuser">&mdash;</b><small id="siderenew"></small></div>
  <a class="sout" href="/logout" title="Sign out" aria-label="Sign out"><svg class="ico" viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3v9"/><path d="M6.3 7.3a8 8 0 1011.4 0"/></svg></a>
 </div>
</aside>
<div class="navscrim" id="navscrim"></div>
<nav class="botnav" id="botnav" aria-label="Main sections">
 <button class="tab" data-tab="home" type="button"><i><svg class="ico" viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 11l9-7 9 7"/><path d="M5 10v10h14V10"/><path d="M10 20v-6h4v6"/></svg></i><span>Home</span></button>
 <button class="tab" data-tab="positions" type="button"><i><svg class="ico" viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="7" width="18" height="13" rx="2"/><path d="M8 7V5a2 2 0 012-2h4a2 2 0 012 2v2"/><path d="M3 13h18"/></svg></i><span>Positions</span></button>
 <button class="tab" data-tab="signal" type="button"><i><svg class="ico" viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="8"/><circle cx="12" cy="12" r="4"/><circle cx="12" cy="12" r="1"/></svg></i><span>Signal</span></button>
 <button class="tab" data-tab="chart" type="button"><i><svg class="ico" viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 19h16"/><path d="M5 15l4-4 3 3 6-7"/></svg></i><span>Chart</span></button>
 <button class="tab" data-tab="chain" type="button"><i><svg class="ico" viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="4" y="4" width="16" height="16" rx="2"/><path d="M12 4v16M4 10h16M4 15h16"/></svg></i><span>Chain</span></button>
 <button id="bnmore" type="button" aria-controls="side" aria-expanded="false"><i><svg class="ico" viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 7h16M4 12h16M4 17h16"/></svg></i><span>More</span></button>
</nav>

<div class="main" id="main" tabindex="-1">
<header><div class="hd">
  <button class="navbtn" id="navbtn" type="button" aria-controls="side"
    aria-expanded="false" aria-label="Open the menu"><i><svg class="ico" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 7h16M4 12h16M4 17h16"/></svg></i><span id="navtitle">Home</span></button>
  <!-- The brand sits in the sidebar now; printing it again here was the same
       words twice across the top of the screen. -->
  <!-- One status strip rather than three pills that each said a different
       thing in a different shape: whether the market is trading, whether the
       feed is alive, and the clock it was last true at. -->
  <div class="status">
   <span class="beat" id="beat"></span><span class="st-mkt" id="mkt" role="status">connecting</span>
   <span class="st-sep"></span>
   <span class="feedtag" id="feed" role="status">&mdash;</span>
   <span class="st-clock" id="upd">&mdash;</span>
  </div>
  <div class="row" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
    <select class="chip" id="mktsw" style="display:none" title="Switch market"
       aria-label="Switch market"></select>
    <!-- Who you are signed in as, and signing out, are in the sidebar footer.
         They were printed here as well, and the duplicate is what collided
         with the market chip in the top corner. Zerodha stays: it changes to
         "Connect Zerodha" when the broker session needs attention, which is
         worth a place at the top of the screen. -->
    <a class="chip" id="kite" href="/connect" style="display:none">Connect Zerodha</a>
  </div>
</div></header>

<div class="ticker" aria-label="World market levels"><div class="tk-track" id="tkt"></div></div>

<div class="wrap">

 <!-- One line by default, the whole thing on demand. It is not dismissible
      and there is no "don't show again": the point of it is that it is always
      there. But six lines of it above the fold on every single load taught
      people to scroll past the top of the page, which is worse for the
      warning than making it compact. -->
 <details class="notice risk" id="riskbox">
  <summary><b>Not advice.</b> A mechanical rule set, not a SEBI-registered
   analyst. No orders are placed unless you switch live orders on. <span class="more">What was
   measured &rsaquo;</span></summary>
  <div id="honest"></div>
 </details>

 <div class="notice stale" id="renewnote" style="display:none">
  <div><b>Renewal due.</b> <span id="renewmsg"></span> Ask the administrator to
   renew it before then.</div>
 </div>

 <div class="notice stale" id="connect" style="display:none">
  <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
   <path d="M6.4 9.6L2.8 13.2M9.6 6.4l3.6-3.6" stroke="#f0bf55" stroke-width="1.6"
         stroke-linecap="round"/>
   <path d="M4.6 6.2a2.6 2.6 0 013.7 0l1.5 1.5a2.6 2.6 0 010 3.7"
         stroke="#f0bf55" stroke-width="1.6" stroke-linecap="round"/>
  </svg>
  <div><b>Your Zerodha account is not connected.</b> <span id="connectmsg"></span>
   The signals below are computed under your own broker session, so there is
   nothing to show until you connect it.
   <a href="/connect" style="color:#f0bf55;font-weight:700">Connect now &rarr;</a></div>
 </div>

 <div class="notice stale" id="stale" style="display:none">
  <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
   <path d="M8 1.8l6.4 11.4H1.6L8 1.8z" stroke="#f0bf55" stroke-width="1.5" stroke-linejoin="round"/>
   <path d="M8 6.4v3M8 11.4v.6" stroke="#f0bf55" stroke-width="1.6" stroke-linecap="round"/>
  </svg>
  <div><b>Live data feed is down.</b> <span id="stalemsg"></span>
   Everything below is the last reading before it stopped — not the current market.</div>
 </div>

 <div class="kcol" id="kcol">
  <div class="kstick">
   <div class="markets" id="markets" role="tablist"></div>
   <div class="kside" id="kside"></div>
  </div>
 </div>

 <div class="sections">
@@INDIA@@
@@OTHER@@
 <nav class="tabs-legacy" hidden aria-hidden="true">
  <button class="tab on" data-tab="chart" role="tab" type="button">Chart</button>
  <button class="tab" data-tab="chain" role="tab" type="button">Option chain</button>
  <button class="tab" data-tab="market" role="tab" type="button">Market</button>
  <button class="tab" data-tab="news" role="tab" type="button">News</button>
  <button class="tab" data-tab="record" role="tab" type="button">Record</button>
 </nav>
@@END@@
 <div class="panes">

 <section class="pane on" data-pane="home">
  <div class="sessnote" id="sessnote"></div>
  <div class="kdash" id="kdash"></div>
  <div class="bcdash" id="bcdash"></div>
  <div class="bcdash" id="orbdash"></div>
  <div class="hsec">
   <h2 class="htitle">Global markets</h2>
@@INDIA@@
@@OTHER@@
   <p class="hsub">Where the wider market is sitting, before you look at a single
    strike. These are the same levels that scroll across the top.</p>
@@END@@
   <div class="gmk" id="gmk"></div>
  </div>
  <div class="welcome">
  <div>
  <p class="eyebrow" role="heading" aria-level="2">Overview</p>
  <h1>Welcome, <span class="who" id="who">—</span></h1>
  <p class="said" id="said">Nifty, Bank Nifty and Sensex — one screen for the session.</p>
  <p class="said" id="renewline"></p>
  </div>
  <div class="acts">
  <a class="lbtn" href="/how-it-works">How it works</a>
  <a class="lbtn" href="/connect">Zerodha</a>
  <a class="lbtn" href="/results">Results</a>
  <button class="lbtn" type="button" id="lookbtn">Theme: Dark</button>
  </div>
  </div>
  <div class="hsec">
   <p class="eyebrow" role="heading" aria-level="2">Today</p>
   <div class="recap" id="htoday"></div>
  </div>
  <div class="hsec">
   <p class="eyebrow" role="heading" aria-level="2">Your desk</p>
   <div class="dgrid" id="dgrid"></div>
  </div>
 </section>

 <section class="pane" data-pane="signal">
  <div class="card" data-panel="posgk" id="posgkcard" hidden style="margin-top:14px">
   <p class="eyebrow" role="heading" aria-level="2">This position &middot; what it is exposed to</p>
   <div class="pulse" id="posgk"></div>
   <div class="gnote" id="posgknote"></div>
  </div>
  <div class="card herocard" id="sigcard" data-panel="signal" style="margin-top:14px">
  <div class="thead">
  <p class="eyebrow" role="heading" aria-level="2" id="teyebrow">Signal</p>
  <span class="badge prev" id="tbadge" style="display:none"></span>
  <button class="lbtn tclear" id="tclear" type="button"
  style="display:none">Clear ticket</button>
  <button class="lbtn tclear tskip" id="tskip" type="button"
  style="display:none">Skip cooldown</button>
  <button class="lbtn tlive" id="tlive" type="button" aria-pressed="false"
  style="display:none">Live orders: off</button>
  </div>
  <div class="hero">
  <div class="v" id="bias">—</div>
  <span class="tag flat" id="conftag" style="display:none"></span>
  <span class="tag flat" id="exptag" style="display:none"></span>
  <button class="lbtn ocbtn" id="ocopen" type="button" style="display:none">View chart</button>
  <a class="lbtn ocbtn kitebtn" id="tkite" target="_blank" rel="noopener noreferrer" hidden
     title="Zerodha's own chart of this strike, in a new tab">Open in Kite</a>
  </div>
  <div class="whyhold" id="twhy" style="display:none"></div>
  <div class="tstats" id="tstats" style="display:none"></div>
  <div class="tiles" id="tiles"></div>
  <div class="contract" id="tcontract" style="display:none"></div>
  <div class="issued" id="tissued" style="display:none"></div>
  <div class="livestat" id="tlivestat" role="status" style="display:none"></div>
  <div class="ftbox" id="ftbox" style="display:none"></div>
  <div class="overnight" id="tovernight" style="display:none"></div>
  <div class="sub" id="reason"></div>
  <div class="lswitch" id="lswitch">
  <button class="lbtn on" id="lb-index" type="button">Index points</button>
  <button class="lbtn" id="lb-premium" type="button">Option premium (LTP)</button>
  <div class="lots" id="lotswrap" style="margin-left:auto">
  <label for="lots" id="lotslabel">Lots</label>
  <select id="lots"></select>
  <span class="lotqty" id="lotqty"></span>
  </div>
  </div>
  <div class="sigtrade" id="sigtrade">
  <div class="sigtrade-l">
  <div class="ladder" id="ladder"></div>
  <details class="about ladabout" id="ladabout"><summary>How the ladder works</summary>
  <div class="gnote" id="laddernote"></div>
  <div class="lnote" id="lnote"></div>
  </details>
  <div class="rrcard" id="rr"></div>
  </div>
  </div>
  <div class="risk" id="risk">
  <div class="riskline" id="riskline"></div>
  </div>
  <div class="gauges" id="gauges"></div>
  <div class="room" id="room"></div>
  <div class="room" id="sigcpr"></div>
  <div class="room" id="sigmovers"></div>
  <div class="gnote" id="gnote"></div>
  </div>
  <div class="top3" data-panel="trend">
  <div class="card">
  <p class="eyebrow" role="heading" aria-level="2">Market trend</p>
  <div class="hero"><div class="v" id="trend"
  style="font-size:23px;letter-spacing:-.5px">—</div></div>
  <div class="sub" id="trendsub" style="margin-top:5px"></div>
  <div class="sub trendnote">A description, not one of the tool's checks - it never stops or starts a trade.</div>
  </div>
  <div class="card">
  <p class="eyebrow" role="heading" aria-level="2">Day move</p>
  <div class="daymove">
  <span class="big" id="dmv">—</span><span class="pct" id="dmp"></span>
  </div>
  <canvas class="spark" id="spark"></canvas>
  <div class="sparkrange"><span id="dmlo"></span><span id="dmhi"></span></div>
  </div>
  <div class="card">
  <p class="eyebrow" role="heading" aria-level="2">Confidence</p>
  <div class="ring" id="ring"></div>
  </div>
  </div>

  <!-- The sections. One screen used to be one long scroll; the signal, the
  index cards and the session stay pinned above this, and everything else
  lives behind a tab. Panes are switched by hiding, never by rebuilding:
  the chart keeps its scroll position, the chain keeps its place in the
  strikes, and nothing is re-fetched just because you looked away. -->
 </section>

 <section class="pane" data-pane="chart">
  <div class="grid">
   <div id="colL">
    <div class="card" data-panel="chart">
    <p class="eyebrow" role="heading" aria-level="2">Price &middot; <span id="tflabel">15-minute candles</span></p>
    <div class="chartwrap">
    <div class="chartbar">
    <div class="chartlegend" id="cvlegend"></div>
    <div class="chartctl">
    <button class="lbtn tf" data-tf="5m" type="button">5m</button>
    <button class="lbtn tf on" data-tf="15m" type="button">15m</button>
    <button class="lbtn tf" data-tf="1d" type="button">1D</button>
    <button class="lbtn" id="cvout" type="button" title="Zoom out">&minus;</button>
    <button class="lbtn" id="cvin" type="button" title="Zoom in">+</button>
    <button class="lbtn" id="cvreset" type="button">Reset</button>
    <a class="lbtn kitebtn" id="cvkite" target="_blank" rel="noopener noreferrer" hidden
       title="Zerodha's own chart of this index, in a new tab">Open in Kite</a>
    <a class="lbtn kitebtn" id="cvkite2" target="_blank" rel="noopener noreferrer" hidden
       title="Zerodha's own chart of the open trade's strike, in a new tab">Strike in Kite</a>
    </div>
    </div>
    <div class="chartkeys" id="cvkeys"></div>
@@INDIA@@
  <div class="chartcontext"><strong id="cvstatus"></strong><span id="cvcontext"></span></div>
@@OTHER@@
@@END@@
    <div class="cvbox">
    <div id="cv" role="img" aria-label="Candlestick chart. Drag to scroll back through earlier candles, scroll or
    pinch to zoom, double-click to go back to the latest."></div>
    <div class="cvbadge" id="cvbadge" hidden></div>
    <div class="cvwait" id="cvwait">waiting for candles&hellip;</div>
    </div>
    <div class="cvcpr" id="cvcpr"></div>
    </div>
    </div>
   </div>
   <div id="colR">
    <div class="card" data-panel="range">
    <p class="eyebrow" role="heading" aria-level="2">Today's range</p>
    <div class="tiles" style="grid-template-columns:1fr" id="trendtiles"></div>
    </div>
    
   </div>
  </div>
 </section>

 <section class="pane" data-pane="tradingview">
  <div class="card" data-panel="tv" id="tvcard">
   <p class="eyebrow" role="heading" aria-level="2">TradingView &middot; <span id="tvsym">&mdash;</span></p>
   <div id="tvwrap"></div>
@@INDIA@@
   <div class="gnote"><b>External TradingView feed</b> · Indian quotes may be delayed 15 minutes or more.
    Check the frame for exchange permissions, venue and timing. Its prices can differ from TradePicker’s feed.
    Neither TradePicker nor Ask TradePicker reads this frame. Open a contract from Option chain for its premium chart.</div>
@@OTHER@@
   <div class="gnote">TradingView&rsquo;s own chart page, in a frame, with all of its indicators and drawing tools. It
    loads from tradingview.com only while this tab is open; nothing on it is read by this tool or by Ask TradePicker.
    <b>Live or delayed:</b> Bitcoin (Bitstamp) is live. Nifty, Bank Nifty and Sensex are <b>delayed 15 minutes</b> by
    TradingView&rsquo;s exchange licence unless you sign in inside the frame with an account that has real-time NSE/BSE
    data - the tool cannot change that. For prices live to the tick use this tool&rsquo;s own Chart tab; contract
    (strike) charts, from the option chain or a ticket&rsquo;s View chart, are drawn with TradingView&rsquo;s open-source
    Lightweight Charts on the tool&rsquo;s own streamed prices, because TradingView does not list these option
    contracts at all.</div>
@@END@@
  </div>
 </section>

 <section class="pane" data-pane="chain">
  <div class="card" data-panel="clock" id="clockcard">
   <p class="eyebrow" role="heading" aria-level="2">Option clock &middot; open interest change in the window</p>
   <div class="clockbar">
    <select id="oiday" aria-label="Day"></select>
    <select id="oiexp" aria-label="Expiry"></select>
    <select id="oifrom" aria-label="Window start"></select>
    <span class="to">to</span>
    <select id="oito" aria-label="Window end"></select>
   </div>
   <div class="clockhead" id="oihead"></div>
   <div class="clock2" id="clock2"></div>
   <div class="gnote" id="clocknote"></div>
  </div>
  <div class="card" data-panel="chain" id="chaincard">
  <p class="eyebrow" role="heading" aria-level="2">Option chain &middot; <span id="chainhead">&mdash;</span></p>
  <div class="psum chainkpi" id="chainkpi"></div>
  <div class="ocse" id="ocsellers"></div>
  <div class="chainwrap"><table class="chain" id="chain"></table></div>
  <div class="chainbar" id="chainbar"></div>
  </div>
 </section>

 <!-- Gate tracks and today's movers, a page of their own (the user, 16 Oct 2026: "can you add a separate tab for this") -->
 <section class="pane" data-pane="gates">
  <div class="card" data-panel="gates" id="gatescard">
   <p class="eyebrow" role="heading" aria-level="2">Gate tracks &middot; where each index stands before a trade</p>
   <div class="kdgates" id="kdgates"></div>
   <div class="gnote">Each dot is a check the tool makes before it issues a ticket, in its order. Filled: passed. The amber
    one is where it waits; the ones after it are not reached yet (a ring: already met). Display only - the same checks
    the Signal page shows; tap a row to open it.</div>
  </div>
  <div class="card" data-panel="movers" id="moverscard">
   <div class="kdmov" id="kdmov"></div>
  </div>
 </section>

 <!-- The Market X-Ray, a page of its own (the user, 27 Oct 2026: "give me separate tab so it can have lot of space") -->
 <section class="pane" data-pane="xray">
  <div class="card xraycard" id="xraycard" data-panel="xray">
   <p class="eyebrow" role="heading" aria-level="2">Market X-Ray &middot; <span id="xrsigidx">&mdash;</span></p>
   <div class="xr-idx" id="xridx" role="group" aria-label="Index"></div>
   <div class="xr-box" id="xrsigbox"></div>
   <p class="xr-say" id="xrsigsay" role="status"></p>
   <div class="gnote">Each thread is one of the index's own stocks: green up today, red down, brighter the bigger the move
    - shown, not a vote. They gather, then run through the tool's votes and checks: a green tick when it passes (a
    check met, or a vote with the market's lean), a red cross when it does not, grey with no reading; before the market
    leans, each vote shows its own way as an arrow. The signal fires when every check passes. Display only - the same
    checks the Signal page and the Gate tracks show.</div>
  </div>
 </section>

 <section class="pane" data-pane="watchlist">
  <div class="card" data-panel="watchlist" id="watchcard">
   <p class="eyebrow" role="heading" aria-level="2">Watchlist &middot; <span id="watchcount">&mdash;</span></p>
   <div class="watchwrap"><table class="watch" id="watchtbl"></table></div>
   <div class="gnote" id="watchnote">Loading your watchlist&hellip;</div>
  </div>
 </section>

 <section class="pane" data-pane="marketbot">
  <div class="card" data-panel="marketbot" id="marketbotcard">
   <p class="eyebrow" role="heading" aria-level="2">Ask TradePicker &middot; <span id="botidx">&mdash;</span></p>
   <div class="botwatch">
    <button class="lbtn" id="botwatch" type="button" aria-pressed="false">Auto updates: off</button>
    <span class="botwatchnote" id="botwatchnote">While a ticket is open in this market, the bot writes an
     update when T1 is hit, the price gives back half the move after T1, it is halfway to the stop,
     ADX drops below the trend gate, MACD turns against the trade, or 30 minutes pass with no progress.
     At most 6 per ticket, 5 minutes apart, 30 a day - each billed to your Anthropic key like a question.</span>
   </div>
   <div class="botwrap">
    <div class="botlog" id="botlog"></div>
    <div class="botstart" id="botstart" aria-label="Starter questions">
     <button class="lbtn" type="button">Why is there no ticket right now?</button>
     <button class="lbtn" type="button">Explain the signal in plain words</button>
     <button class="lbtn" type="button">How is my open ticket doing?</button>
     <button class="lbtn" type="button">Where are today's key levels?</button>
    </div>
    <div class="botrow">
     <textarea id="botq" placeholder="Ask about this market, the signal, or your open ticket&hellip;"
       rows="1" maxlength="800"></textarea>
     <button class="lbtn" id="botsend" type="button">Ask</button>
     <button class="lbtn" id="botclear" type="button" title="Start a new conversation">New chat</button>
    </div>
   </div>
   <div class="botnote" id="botnote"></div>
   <div class="botcap">Not advice - explains the tool's own mechanical rules and its own data.
    Never places, changes or cancels an order. Sends this market's signal and your open ticket
    to Anthropic, and when a question needs it any other section of the tool - including your
    watchlist and journal; never your name, email or broker ID.</div>
  </div>
 </section>

 <section class="pane" data-pane="aidesk">
  <div class="aipicker" id="aipicker" role="tablist" aria-label="AI desk by index"></div>
  <div class="card" data-panel="aidesk" id="aideskcard">
   <div class="thead">
    <p class="eyebrow" role="heading" aria-level="2">AI trades &middot; <span id="aiidx">&mdash;</span> &middot; paper only</p>
    <button class="lbtn aitog" id="aitog" type="button" aria-pressed="false">AI desk: off</button>
    <button class="lbtn ailive" id="ailive" type="button" aria-pressed="false" hidden>Live orders for AI: off</button>
    <label class="ailots" for="ailots">Lots <select id="ailots" aria-label="Lots per AI ticket"></select></label>
   </div>
   <div class="hero aispot">
    <div class="v" id="aispot">&mdash;</div>
    <span class="tag flat" id="aichg" style="display:none"></span>
    <span class="aispotlbl" id="aispotlbl">live spot</span>
   </div>
   <div class="aistats" id="aistats"></div>
   <div id="aiopen"></div>
   <p class="eyebrow" role="heading" aria-level="3" style="margin-top:18px">Decisions on <span id="aiidx2">&mdash;</span></p>
   <div class="decbar" id="decbar"></div>
   <div class="aidec" id="aidecisions"><div class="gnote">No decisions yet.</div></div>
   <p class="eyebrow" role="heading" aria-level="3" style="margin-top:18px">Closed AI trades on <span id="aiidx3">&mdash;</span></p>
   <div class="watchwrap"><table class="watch" id="aiclosed"></table></div>
   <div class="gnote" id="ainote"></div>
   <details class="about"><summary>How the AI desk works</summary>
   <div class="botwatchnote">Each index has its own switch. When it is on, Ask TradePicker
    picks its own entries, targets and stops for that index from every section of the tool - at each 15-minute
    close, and again the instant a real trigger fires between closes (an ADX crossing, momentum turning, a VWAP
    cross, an opening-range break) - on paper - nothing is ever sent to Zerodha. A free check runs before either
    kind of ask ever reaches the model: no view from the rules, a marginal reading, chasing a move that has
    mostly already run, or (on Bitcoin) order flow arguing the other way are reasons not to ask, never reasons
    to enter. It runs beside the rule tickets with a record of its own. The tool still enforces the session, the
    loss limit, at most 4 AI entries a day across the market (2 per index), a 30-minute wait after an exit, and
    no contract twice in a day. Once a trade is open its stop only ever moves up, in stages, as it nears its
    target, and the bot is asked to review as soon as it turns - halfway to its stop, ADX below the gate, MACD
    against it, or no progress for 30 minutes. Each decision is billed to your Anthropic key.</div>
   </details>
  </div>
  <!-- The BTC option SELLER - paper only (btc_seller.py). Bitcoin market only; filled by sellerFetch(). -->
  <div class="card" data-panel="btcseller" id="sellercard" hidden style="margin-top:14px">
   <div class="thead">
    <p class="eyebrow" role="heading" aria-level="2">BTC option seller &middot; paper only</p>
   </div>
   <div id="sellerbody"><div class="gnote">Loading&hellip;</div></div>
   <details class="about"><summary>How the option seller works</summary>
   <div class="botwatchnote">A separate strategy from the tickets above, recorded on paper -
    nothing is ever sent to Delta. At 17:30 IST each day, when Delta's daily options settle, it SELLS the next day's
    at-the-money call and put, but only when their implied volatility is above how much Bitcoin actually moved over
    the last 7 days - options are expensive that day. It holds to settlement the next day. Paper fills are at the bids
    (the spread is paid) with Delta's fees and GST. Backtested over 3 years at Delta's real spreads: profitable in both
    the test periods, with a worst day of about -$1,700 at 0.25 BTC. A sold option's loss is not capped at the premium
    - a crash bigger than any in the test could cost far more. Watch this record before any real money.</div>
   </details>
  </div>
 </section>

 <section class="pane" data-pane="market">
  <div id="colM2">
   <div class="card" data-panel="mover" id="movercard">
    <p class="eyebrow" role="heading" aria-level="2">Index mover &middot; who is pushing <span id="movidx">&mdash;</span></p>
    <div class="mover" id="mover"></div>
    <div class="gnote" id="movernote"></div>
   </div>
   <div class="card" data-panel="screen" id="screencard">
    <p class="eyebrow" role="heading" aria-level="2">Constituents &middot; <span id="scrcount">&mdash;</span></p>
    <div class="scrctl">
     <input id="scrq" placeholder="filter" autocomplete="off" spellcheck="false">
     <select id="scrsec"><option value="">all sectors</option></select>
     <span id="scrnote" style="margin-left:auto"></span>
    </div>
    <div class="scrwrap"><table class="scr" id="scr"></table></div>
   </div>
  </div>
 </section>

 <!-- Market pulse: breadth, then the screeners the daily candles support.
      The panels here are fed by /api/screen, which covers the index
      constituents this tool knows - not the whole exchange, and it says so. -->
 <section class="pane" data-pane="pulse">
  <div class="card" data-panel="pulse" id="pulsecard">
   <p class="eyebrow" role="heading" aria-level="2">Market pulse &middot; up against down</p>
   <div class="pulse" id="pulse"></div>
  </div>
  <div class="grid2">
   <div class="card" data-panel="bo10" id="bo10card">
    <p class="eyebrow" role="heading" aria-level="2">Breakout beacon &middot; 10-day high or low</p>
    <div class="scrwrap"><table class="scr" id="bo10"></table></div>
   </div>
   <div class="card" data-panel="bo50" id="bo50card">
    <p class="eyebrow" role="heading" aria-level="2">Swing spectrum &middot; 50-day high or low</p>
    <div class="scrwrap"><table class="scr" id="bo50"></table></div>
   </div>
   <div class="card" data-panel="boost" id="boostcard">
    <p class="eyebrow" role="heading" aria-level="2">Intraday boost &middot; volume against its 20-session average</p>
    <div class="scrwrap"><table class="scr" id="boost"></table></div>
   </div>
   <div class="card" data-panel="levels" id="levelscard">
    <p class="eyebrow" role="heading" aria-level="2">Top and low level &middot; nearest its 50-day extreme</p>
    <div class="scrwrap"><table class="scr" id="levels"></table></div>
   </div>
  </div>
  <div class="gnote" id="pulsenote"></div>
 </section>

 <!-- Sector scope: the treemap and the sector strengths, moved here from the
      Market tab rather than drawn a second time. -->
 <section class="pane" data-pane="sector">
  <div class="card" data-panel="map" id="mapcard">
   <p class="eyebrow" role="heading" aria-level="2">Market map &middot; <span id="mapidx">&mdash;</span> constituents</p>
   <div class="mapwrap" id="mapwrap"></div>
   <div class="mapbar">
    <span id="mapbreadth">loading&hellip;</span>
    <div class="maplegend"><span>&minus;2%</span><i class="sw"></i><span>+2%</span></div>
   </div>
  </div>
  <div class="card" data-panel="sectors" id="sectorcard">
   <p class="eyebrow" role="heading" aria-level="2">Sectors &middot; weighted move today</p>
   <div class="sect" id="sectors"></div>
  </div>
 </section>

 <!-- Short-window momentum. TradeFinder calls this "Insider Strategy"; it is
      not insider anything, and it is not called that here. -->
@@INDIA@@
 <section class="pane" data-pane="breakouts">
   <div class="card"><h2 class="eyebrow">Breakout Circle · Index members</h2>
    <div id="stocks-breakouts">Reading cached bars…</div>
   </div>
 </section>
 <section class="pane" data-pane="trendflip">
   <div class="card"><h2 class="eyebrow">Trend Flip · Index members</h2>
    <div id="stocks-trendflip">Reading cached bars…</div>
   </div>
 </section>
 <section class="pane" data-pane="pricezones">
   <div class="card"><h2 class="eyebrow">Order block-style zones · Index members</h2>
    <div id="stocks-pricezones">Reading cached bars…</div>
   </div>
 </section>
@@OTHER@@
@@END@@
 <section class="pane" data-pane="spikes">
  <div class="card" data-panel="spk5" id="spk5card">
   <p class="eyebrow" role="heading" aria-level="2">Momentum spikes &middot; <span id="spkhead">last five minutes</span></p>
   <div class="spkbar" id="spkbar"></div>
   <div class="scrwrap"><table class="scr" id="spk5"></table></div>
  </div>
  <div class="card" data-panel="spk10" id="spk10card">
   <p class="eyebrow" role="heading" aria-level="2">Over the last ten minutes</p>
   <div class="scrwrap"><table class="scr" id="spk10"></table></div>
  </div>
  <div class="gnote" id="spknote"></div>
 </section>

 <section class="pane" data-pane="vol">
  <div class="card" data-panel="volhead" id="volheadcard">
   <p class="eyebrow" role="heading" aria-level="2">Volatility &middot; what the market is paying for movement</p>
   <div class="pulse" id="volstats"></div>
   <div class="gnote" id="volnote"></div>
  </div>
  <div class="grid2">
   <div class="card" data-panel="volem" id="volemcard">
    <p class="eyebrow" role="heading" aria-level="2">Expected move &middot; from implied volatility</p>
    <div class="scrwrap"><table class="scr" id="volem"></table></div>
    <div class="gnote" id="volemnote"></div>
   </div>
   <div class="card" data-panel="volrv" id="volrvcard">
    <p class="eyebrow" role="heading" aria-level="2">Realised volatility &middot; what it actually did</p>
    <div class="scrwrap"><table class="scr" id="volrv"></table></div>
   </div>
  </div>
  <div class="card" data-panel="volcone" id="volconecard">
   <p class="eyebrow" role="heading" aria-level="2">Volatility cone &middot; today against its own year</p>
   <div class="scrwrap"><table class="scr" id="volcone"></table></div>
   <div class="gnote" id="volconenote"></div>
  </div>
 </section>

 <section class="pane" data-pane="greeks">
  <div class="card" data-panel="gkhead" id="gkheadcard">
   <p class="eyebrow" role="heading" aria-level="2">Implied volatility &middot; <span id="gkhead">&mdash;</span></p>
   <div class="pulse" id="gkstats"></div>
   <div class="gnote" id="gknote"></div>
  </div>
  <div class="card" data-panel="gkchain" id="gkchaincard">
   <p class="eyebrow" role="heading" aria-level="2">The chain, priced &middot; implied volatility and sensitivities</p>
   <div class="scrwrap"><table class="scr" id="gkchain"></table></div>
   <div class="gnote" id="gkchainnote"></div>
  </div>
  <div class="card" data-panel="gkconc" id="gkconccard">
   <p class="eyebrow" role="heading" aria-level="2">Gamma concentration &middot; open interest weighted</p>
   <div class="scrwrap"><table class="scr" id="gkconc"></table></div>
   <div class="gnote" id="gkconcnote"></div>
  </div>
 </section>

 <section class="pane" data-pane="levels">
  <div class="card" data-panel="lvl" id="lvlcard">
   <p class="eyebrow" role="heading" aria-level="2">Levels &middot; <span id="lvlsess">&mdash;</span></p>
   <div class="scrwrap"><table class="scr" id="lvl"></table></div>
   <div class="gnote" id="lvlnote"></div>
  </div>
  <div class="card" data-panel="lvlor" id="lvlorcard">
   <p class="eyebrow" role="heading" aria-level="2">Opening range &middot; first fifteen minutes</p>
   <div class="scrwrap"><table class="scr" id="lvlor"></table></div>
  </div>
  <div class="card" data-panel="lvlfib" id="lvlfibcard">
   <p class="eyebrow" role="heading" aria-level="2">Fibonacci &middot; the previous session&rsquo;s range</p>
   <div class="scrwrap"><table class="scr" id="lvlfib"></table></div>
   <div class="gnote" id="lvlfibnote"></div>
  </div>
 </section>

 <section class="pane" data-pane="gann">
  <div class="card" data-panel="gann" id="ganncard">
   <p class="eyebrow" role="heading" aria-level="2">Gann Square of Nine &middot; <span id="gannidx">&mdash;</span></p>
   <div class="aistats" id="gannstats"></div>
   <div class="scrwrap"><table class="scr" id="gannladder"></table></div>
   <div class="gnote" id="gannnote"></div>
  </div>
  <div class="card" data-panel="gannrungs" id="gannrungscard">
   <p class="eyebrow" role="heading" aria-level="2">The bigger rungs &middot; 45&deg;, 90&deg;, 180&deg; and a full turn</p>
   <div class="scrwrap"><table class="scr" id="gannrungs"></table></div>
  </div>
  <div class="card" data-panel="gannvo" id="gannvocard">
   <p class="eyebrow" role="heading" aria-level="2">Volume oscillator &middot; EMA5 against EMA20 of volume</p>
   <div class="aistats" id="gannvo"></div>
   <div class="gnote" id="gannvonote"></div>
  </div>
  <div class="card" data-panel="gannflow" id="gannflowcard" hidden>
   <p class="eyebrow" role="heading" aria-level="2">Taker flow &middot; who is hitting the book on the perpetual</p>
   <div class="aistats" id="gannflowstats"></div>
   <div class="scrwrap"><table class="scr" id="gannflowwin"></table></div>
   <div class="scrwrap"><table class="scr" id="gannflowsteps"></table></div>
   <div class="gnote" id="gannflownote"></div>
  </div>
  <div class="gnote" id="gannstudy"></div>
 </section>

 <section class="pane" data-pane="internals">
  <div class="card" data-panel="intn" id="intncard">
   <p class="eyebrow" role="heading" aria-level="2">Market internals &middot; what the members are doing</p>
   <div class="pulse" id="intstats"></div>
   <div class="gnote" id="intnote"></div>
  </div>
  <div class="card" data-panel="intad" id="intadcard">
   <p class="eyebrow" role="heading" aria-level="2">Advance/decline line &middot; last 20 sessions</p>
   <div class="adwrap"><canvas id="adline" height="150"></canvas></div>
   <div class="gnote" id="adnote"></div>
  </div>
 </section>

 <section class="pane" data-pane="strength">
  <div class="grid2">
   <div class="card" data-panel="rsl" id="rslcard">
    <p class="eyebrow" role="heading" aria-level="2">Leaders &middot; <span id="rswin">20</span>-day return</p>
    <div class="scrwrap"><table class="scr" id="rslead"></table></div>
   </div>
   <div class="card" data-panel="rsg" id="rsgcard">
    <p class="eyebrow" role="heading" aria-level="2">Laggards</p>
    <div class="scrwrap"><table class="scr" id="rslag"></table></div>
   </div>
  </div>
  <div class="gnote" id="rsnote"></div>
 </section>

 <section class="pane" data-pane="season">
  <div class="card" data-panel="sdow" id="sdowcard">
   <p class="eyebrow" role="heading" aria-level="2">By weekday &middot; <span id="seasn">&mdash;</span> sessions</p>
   <div class="scrwrap"><table class="scr" id="sdow"></table></div>
   <div class="gnote" id="sdownote"></div>
  </div>
  <div class="card" data-panel="sgap" id="sgapcard">
   <p class="eyebrow" role="heading" aria-level="2">Opening gaps</p>
   <div class="pulse" id="sgap"></div>
  </div>
 </section>

 <section class="pane" data-pane="screener">
  <div class="card" data-panel="scbuild" id="scbuildcard">
   <p class="eyebrow" role="heading" aria-level="2">Build a screen &middot; the Nifty, Bank Nifty and Sensex member stocks</p>
   <div class="scbar">
    <select id="scpick" aria-label="Presets and saved screens"></select>
    <button class="lbtn" type="button" id="scload">Load</button>
    <input id="scname" maxlength="60" autocomplete="off" aria-label="Screen name">
   </div>
   <div id="scconds"></div>
   <div class="jactions">
    <button class="lbtn" type="button" id="scadd">+ Add a condition</button>
    <button class="lbtn on" type="button" id="scrun">Run screen</button>
    <button class="lbtn" type="button" id="scsave">Save</button>
    <button class="lbtn" type="button" id="scdel" style="display:none">Delete this saved screen</button>
    <span class="jmsg" id="scmsg"></span>
   </div>
  </div>
  <div class="card" data-panel="scres" id="screscard">
   <p class="eyebrow" role="heading" aria-level="2" id="screshead">Results &middot; run a screen to see them</p>
   <div class="scrwrap"><table class="scr" id="scres"></table></div>
   <div class="gnote">Daily candles for about the last thirteen months; weekly and monthly are
    built from them. A screen shows what matches now &mdash; it does not say whether trading it
    makes money. A stock without enough history for a condition is left out rather than
    guessed. The condition format follows the open-source Indian-Stock-Market-Screener
    project, and its strategy files use the same fields.</div>
  </div>
 </section>

 <!-- Today's positions, a page of their own (the user, 7 Oct 2026: "and postions can you give a separate tab") -->
 <section class="pane" data-pane="positions">
  <div class="card kposcard" data-panel="kpos" id="kposcard">
   <div class="jhead">
    <p class="eyebrow" role="heading" aria-level="2">Positions &middot; today <span class="kposn" id="kposn"></span></p>
    <!-- the two bulk buttons live with the positions they act on (the user, 7 Oct 2026: "clear all positions and turn
         on all live trades should be in position section") -->
    <div class="dashbulk" id="dashbulk">
     <button class="lbtn dashlive" id="dashlive" type="button" aria-pressed="false"
     hidden>Turn on live trades</button>
     <button class="lbtn dashclearall" id="dashclearall" type="button"
     hidden>Clear all positions</button>
    </div>
   </div>
   <div class="psum kpossum" id="kpossum"></div>
   <div class="scrwrap kposwrap" id="kpos"></div>
  </div>
 </section>

 <!-- Each index's lots, system and live orders, a page of their own (the user, 7 Oct 2026: "give trade settings a
      different tab") -->
 <section class="pane" data-pane="tradeset">
  <div class="card tsetcard" data-panel="tset" id="tsetcard">
   <p class="eyebrow" role="heading" aria-level="2">Trade settings &middot; per index</p>
   <div class="kdlots" id="kdlots"></div>
   <div class="gnote">What you set here applies to the next ticket on that index; an open one keeps what it opened with.
    Live orders can be switched here, on the Signal page (one index) or on Positions (all at once) - each asks
    first, because it places real orders. Votes: "All must agree" needs Trend, MACD, RSI and VWAP all the trade's way,
    and PCR too when it votes (neutral or missing, it is shown, not required) - fewer trades; "3 of 5 (tested)" is the
    rule the 3-year results measure; it applies while the index runs Current rules.
    <span id="bigcnote">Big candle (off unless you turn it on): the day's first 15-minute candle with a body of at least 1.5 x the normal
    candle (ATR) that closes at a new day high (a call) or low (a put), 09:45-14:30, one a day; stop at the candle's
    other end, one target at twice the risk. It becomes one of the index's own tickets when nothing else is open - so
    REAL orders when that index's live orders are on - and while it is open the system's next entry waits. Over six years
    it added profit to the rules on Nifty, Bank Nifty and Sensex, with a deeper worst losing stretch lately.</span></div>
  </div>
 </section>

 <section class="pane" data-pane="journal">
  <div class="jbar">
   <div class="jsrc" id="jsrc" role="group" aria-label="Which trades">
    <button class="lbtn on" type="button" data-src="all">Everything</button>
    <button class="lbtn" type="button" data-src="mine">My trades</button>
    <button class="lbtn" type="button" data-src="tool">Tool tickets</button>
    <button class="lbtn" type="button" data-src="ai">AI trades</button>
    <button class="lbtn" type="button" data-src="live">Live orders</button>
   </div>
   <button class="lbtn on" type="button" id="jaddbtn">+ Add a trade</button>
  </div>
  <div class="card" data-panel="jadd" id="jaddcard" style="display:none">
   <p class="eyebrow" role="heading" aria-level="2" id="jaddtitle">Add a trade</p>
   <div class="calcgrid jform">
    <label>Date<input id="jf_date" type="date"></label>
    <label>Time<input id="jf_time" type="time"></label>
    <label>Instrument<select id="jf_inst"></select></label>
    <label>Side<select id="jf_side"><option>CE</option><option>PE</option><option>FUT</option></select></label>
    <label>Buy or sell<select id="jf_dir"><option value="buy">Buy</option><option value="sell">Sell</option></select></label>
    <label>Strike<input id="jf_strike" inputmode="decimal" autocomplete="off"></label>
    <label>Lots<input id="jf_lots" inputmode="decimal" autocomplete="off" value="1"></label>
    <label>Lot size<input id="jf_lot" inputmode="decimal" autocomplete="off"></label>
    <label>Entry price<input id="jf_entry" inputmode="decimal" autocomplete="off"></label>
    <label>Exit price<input id="jf_exit" inputmode="decimal" autocomplete="off"></label>
    <label>Charges<input id="jf_charges" inputmode="decimal" autocomplete="off" placeholder="blank = estimate"></label>
   </div>
   <label class="jnotes">Why you took it, and how it went
    <textarea id="jf_notes" rows="2" maxlength="2000"></textarea></label>
   <div class="jactions">
    <button class="lbtn on" type="button" id="jf_save">Save trade</button>
    <button class="lbtn" type="button" id="jf_cancel">Cancel</button>
    <span class="jmsg" id="jf_msg"></span>
   </div>
  </div>
  <div class="card" data-panel="jover" id="jovercard">
   <div class="jhead">
    <p class="eyebrow" role="heading" aria-level="2">Overview &middot; <span id="jstatscope">this month</span></p>
    <div class="jscope" id="jscope" role="group" aria-label="Period">
     <button class="lbtn on" type="button" data-scope="month">This month</button>
     <button class="lbtn" type="button" data-scope="all">All time</button>
    </div>
   </div>
   <div class="psum jkpi" id="jkpi"></div>
   <div class="jeq" id="jeq"></div>
  </div>
  <div class="grid2">
   <div class="card" data-panel="jstats" id="jstatscard">
    <p class="eyebrow" role="heading" aria-level="2">Statistics &middot; <span class="jscopelbl">this month</span></p>
    <div id="jstats"></div>
   </div>
   <div class="card" data-panel="jbreak" id="jbreakcard">
    <p class="eyebrow" role="heading" aria-level="2">Where it came from &middot; <span class="jscopelbl">this month</span></p>
    <div id="jbreak"></div>
   </div>
  </div>
  <div class="card" data-panel="jcal" id="jcalcard">
   <div class="jcalhead">
    <button class="lbtn" type="button" id="jprev" aria-label="Previous month">&lsaquo;</button>
    <p class="jmonth" id="jmonth">&mdash;</p>
    <button class="lbtn" type="button" id="jnext" aria-label="Next month">&rsaquo;</button>
   </div>
   <div class="jcal" id="jcal"></div>
  </div>
  <div class="card" data-panel="jday" id="jdaycard" style="display:none">
   <p class="eyebrow" role="heading" aria-level="2" id="jdaytitle">&mdash;</p>
   <div class="scrwrap"><table class="scr" id="jdaytbl"></table></div>
   <label class="jnotes">Note for the day
    <textarea id="jdaynote" rows="3" maxlength="2000"
     placeholder="What you saw, what you did, what you would do differently."></textarea></label>
   <div class="jactions">
    <button class="lbtn on" type="button" id="jnotesave">Save note</button>
    <span class="jmsg" id="jnotemsg"></span>
   </div>
  </div>
  <div class="card" data-panel="jbook" id="jbookcard">
   <p class="eyebrow" role="heading" aria-level="2">Tradebook &middot; <span id="jbookrange">the last twelve months</span></p>
   <div class="jheatwrap"><div class="jheat" id="jheat"></div></div>
   <div class="jlegend" id="jlegend"></div>
  </div>
  <div class="card" data-panel="jrisk" id="jriskcard">
   <p class="eyebrow" role="heading" aria-level="2">Risk &middot; from your own trades</p>
   <div id="jrisk"></div>
   <div class="gnote" id="jrisknote"></div>
  </div>
  <div class="card" data-panel="jreview" id="jreviewcard">
   <p class="eyebrow" role="heading" aria-level="2">Against the backtest &middot; the tool&rsquo;s tickets, per lot</p>
   <div id="jreview"></div>
  </div>
  <div class="gnote">Money is before costs unless a column says otherwise. Charges on
   index options are the figure you typed, or an estimate at Zerodha&rsquo;s published
   rates; slippage is not included. Tool tickets are the trades the rule set issued,
   which are not necessarily the ones you took.</div>
 </section>

 <section class="pane" data-pane="admin">
  <div class="card adm" data-panel="admusers" id="admuserscard">
   <p class="eyebrow" role="heading" aria-level="2">Accounts &middot; <span id="admcount">&mdash;</span></p>
   <div class="admmsg" id="admmsg"></div>
   <div class="scrwrap"><table class="scr admtbl" id="admusers"></table></div>
   <div class="gnote">Access runs through the end of the expiry date, India time.
    An expired account cannot sign in, and anyone already signed in is signed
    out. Admin accounts never expire and cannot be changed from here, so you
    cannot lock yourself out.</div>
  </div>
  <div class="grid2">
   <div class="card adm" data-panel="admcreate" id="admcreatecard">
    <p class="eyebrow" role="heading" aria-level="2">Create an account</p>
    <div class="calcgrid">
     <label>Email<input id="ac_email" type="email" autocomplete="off" spellcheck="false"></label>
     <label>Password<input id="ac_pass" type="text" autocomplete="off" spellcheck="false"></label>
     <label>Access until<input id="ac_exp" type="date"></label>
    </div>
    <div class="admquick">
     <button class="lbtn" type="button" data-cq="30">30 days</button>
     <button class="lbtn" type="button" data-cq="90">90 days</button>
     <button class="lbtn" type="button" data-cq="365">1 year</button>
     <button class="lbtn" type="button" data-cq="never">No expiry</button>
     <button class="lbtn on" type="button" id="ac_go">Create account</button>
    </div>
    <div class="gnote">The password shows as you type on purpose: there is no email
     to send it in, so you read it back to them. At least 10 characters - tell them
     to treat it as temporary.</div>
   </div>
   <div class="card adm" data-panel="admserver" id="admservercard">
    <p class="eyebrow" role="heading" aria-level="2">Server</p>
    <div class="pulse" id="admserver"></div>
   </div>
  </div>
 </section>

 <section class="pane" data-pane="news">
  <div class="card" data-panel="news" id="newscard">
  <p class="eyebrow" role="heading" aria-level="2">Headlines &middot; <span id="newshead">market news</span></p>
  <div class="news" id="news"></div>
  <div class="newsnote" id="newsnote"></div>
  </div>
 </section>

 <section class="pane" data-pane="record">
  <div class="card" data-panel="calc" id="calccard">
   <p class="eyebrow" role="heading" aria-level="2">Position calculator</p>
   <div class="calcgrid">
    <label>Capital<input id="c_cap" inputmode="decimal" autocomplete="off"></label>
    <label>Risk %<input id="c_risk" inputmode="decimal" autocomplete="off"></label>
    <label>Entry premium<input id="c_entry" inputmode="decimal" autocomplete="off"></label>
    <label>Stop premium<input id="c_stop" inputmode="decimal" autocomplete="off"></label>
    <label>Lot size<input id="c_lot" inputmode="decimal" autocomplete="off"></label>
   </div>
   <div class="calcout" id="calcout"></div>
  </div>
  <div class="card" data-panel="recap" id="recapcard">
  <p class="eyebrow" role="heading" aria-level="2">Session recap</p>
  <div class="recap" id="recap"></div>
  <div class="recaplist" id="recaplist"></div>
  </div>
  <div class="card" id="reccard" data-panel="record">
  <p class="eyebrow" role="heading" aria-level="2">Track record &middot; wins and losses</p>
  <div id="record"><p style="color:var(--ink-3);font-size:13px;margin:0">
  No completed trades recorded yet.</p></div>
  </div>
  <div class="card" data-panel="why" style="margin-top:14px">
  <p class="eyebrow" role="heading" aria-level="2">Why — every input, in full</p>
  <div class="why" id="why"></div>
  </div>
 </section>
 </div>
 </div>

 <footer>
  <!-- Said per kind of figure, because the tabs do not all count the same way:
       "all figures exclude costs" stopped being true once the Risk and reward
       panel took Zerodha's charges off and the overnight warning priced decay. -->
  Levels and signals are in index points unless shown as an option premium. Ticket
  P&amp;L, the session total and the Record are the premium move times the lot size,
  <b>before</b> brokerage, STT, exchange charges, GST and slippage, all of which come off
  what you actually keep. Figures marked &ldquo;after charges&rdquo; include Zerodha&rsquo;s
  charges but not slippage. Crypto and gold figures are in dollars, after the Exness spread paid at entry but before any overnight swap.
  For an order the tool placed live, the entry, the exit and the result are the prices your broker
  actually filled at; for a ticket that placed nothing, the tool&rsquo;s own premium. Past behaviour of a rule set does not predict its future behaviour. Options can lose
  their entire value. Verify every number with your own broker before risking money.
 </footer>
</div>
</div>

<script>
const INDIA_CHARTS = true;
let CUR=null, LAST=null;
let stateLost=false, liveRevision=0;
// One place that changes CUR, so anything that must react to the market you are
// LOOKING AT (not just re-rendering the same one) has a single hook to use.
function selectIndex(k){
  const changed = k !== CUR;
  CUR = k;
  render(LAST);
  if(TAB === "aidesk" && window.AIDESK && window.AIDESK.data) aiRender(window.AIDESK.data);
  if(changed && typeof botOnIndexChange === "function") botOnIndexChange();
}
// These are declared here, with the other page globals, because the code in
// this block runs BEFORE the blocks that define the sections, the map and the
// home screen - and a const or let reached before its own declaration throws
// rather than reading as undefined, which silently killed everything after it.
let MKT_ROWS = null;      // the strip's levels, reused by Home
let MAPDATA = null;       // the constituent payload the map fetched
let TAB = "home";         // the section on screen
let GATED_FOR = null;     // which market the tabs were last gated for
const DESK = [
  ["signal", "<svg class='ico' viewBox='0 0 24 24' width='22' height='22' fill='none' stroke='currentColor' stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round' aria-hidden='true'><circle cx='12' cy='12' r='8'/><circle cx='12' cy='12' r='4'/><circle cx='12' cy='12' r='1'/></svg>", "Signal", "The call, its strike, the ladder and what is holding it back."],
  ["xray", "<svg class='ico' viewBox='0 0 24 24' width='22' height='22' fill='none' stroke='currentColor' stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round' aria-hidden='true'><circle cx='4' cy='12' r='2'/><circle cx='20' cy='12' r='2'/><path d='M6 12c4 0 5-6 9-6M6 12h12M6 12c4 0 5 6 9 6'/></svg>", "Market X-Ray", "The index's own stocks as threads, then the votes and checks, then the signal."],
  ["positions", "<svg class='ico' viewBox='0 0 24 24' width='22' height='22' fill='none' stroke='currentColor' stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round' aria-hidden='true'><rect x='3' y='7' width='18' height='13' rx='2'/><path d='M8 7V5a2 2 0 012-2h4a2 2 0 012 2v2'/><path d='M3 13h18'/></svg>", "Positions", "Today's trades, open and closed, live and paper - and the bulk buttons."],
  ["tradeset", "<svg class='ico' viewBox='0 0 24 24' width='22' height='22' fill='none' stroke='currentColor' stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round' aria-hidden='true'><path d='M4 6h10M18 6h2M4 12h4M12 12h8M4 18h12M20 18h0'/><circle cx='16' cy='6' r='2'/><circle cx='10' cy='12' r='2'/><circle cx='18' cy='18' r='2'/></svg>", "Trade settings", "Each index's lots and system, and whether it places live orders."],
  ["journal", "<svg class='ico' viewBox='0 0 24 24' width='22' height='22' fill='none' stroke='currentColor' stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round' aria-hidden='true'><path d='M5 4h11a3 3 0 013 3v13H8a3 3 0 01-3-3z'/><path d='M5 17a3 3 0 013-3h11'/></svg>", "Journal", "Your record by day: the running total, the calendar and the risk."],
  ["chart", "<svg class='ico' viewBox='0 0 24 24' width='22' height='22' fill='none' stroke='currentColor' stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round' aria-hidden='true'><path d='M4 19h16'/><path d='M5 15l4-4 3 3 6-7'/></svg>", "Chart", "Candles with both EMAs and VWAP, at 5m, 15m or daily."],
  ["chain", "<svg class='ico' viewBox='0 0 24 24' width='22' height='22' fill='none' stroke='currentColor' stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round' aria-hidden='true'><rect x='4' y='4' width='16' height='16' rx='2'/><path d='M12 4v16M4 10h16M4 15h16'/></svg>", "Option chain", "Calls and puts around the money, with the spread you would pay."],
  ["market", "<svg class='ico' viewBox='0 0 24 24' width='22' height='22' fill='none' stroke='currentColor' stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round' aria-hidden='true'><rect x='4' y='4' width='7' height='7' rx='1'/><rect x='13' y='4' width='7' height='7' rx='1'/><rect x='4' y='13' width='7' height='7' rx='1'/><rect x='13' y='13' width='7' height='7' rx='1'/></svg>", "Market", "The map, sector strength, the constituents and who is moving the index."],
  ["news", "<svg class='ico' viewBox='0 0 24 24' width='22' height='22' fill='none' stroke='currentColor' stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round' aria-hidden='true'><rect x='4' y='5' width='16' height='14' rx='2'/><path d='M8 9h8M8 13h8M8 16h5'/></svg>", "News", "Headlines from several sources, de-duplicated."],
  ["record", "<svg class='ico' viewBox='0 0 24 24' width='22' height='22' fill='none' stroke='currentColor' stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round' aria-hidden='true'><rect x='6' y='4' width='12' height='17' rx='2'/><path d='M9 4h6v3H9z'/><path d='M9 14l2 2 4-4'/></svg>", "Record", "This session, your track record, and the full reasoning."],
];
const $=id=>document.getElementById(id);
const num=(v,d=2)=>v===null||v===undefined||isNaN(v)?"—":
  Number(v).toLocaleString("en-IN",{minimumFractionDigits:d,maximumFractionDigits:d});
const esc=s=>String(s==null?"":s).replace(/[&<>]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;"}[c]));

function markets(s){
  const w=$("markets"); const order=s.order||[];
  if(w.children.length!==order.length) w.innerHTML="";
  order.forEach((k,i)=>{
    const r=s.indices?.[k];
    let col="var(--ink-3)", label="waiting", px="—", cls="flat";
    if(r){
      px = r.spot!=null ? num(r.spot,0) : "—";
      if(r.bias==="BULLISH"){col="var(--up)";label=r.cfd?"Buy":"Buy CE";cls="up";}
      else if(r.bias==="BEARISH"){col="var(--down)";label=r.cfd?"Sell":"Buy PE";cls="down";}
      else if(r.not_worth_it){col="var(--warn)";label="No room";cls="warn";}
      else if(r.adx_blocked){col="var(--ink-3)";label="Trend too weak";}
      else if(r.macd_blocked){col="var(--ink-3)";label="Momentum against";}
      else {label="No trade";}
    }
    let el=w.children[i];
    if(!el){ el=document.createElement("button"); el.className="mkt"; el.type="button";
             el.setAttribute("role","tab"); w.appendChild(el);
             el.addEventListener("click",()=>{ selectIndex(el.dataset.instrument); }); }
    el.dataset.instrument = k;
    el.setAttribute("aria-selected", k===CUR?"true":"false");
    el.classList.toggle("bull", !!(r && r.bias==="BULLISH"));
    el.classList.toggle("bear", !!(r && r.bias==="BEARISH"));
    // The expiry on every card, all the time: the open ticket's own contract
    // when one is running on this index, otherwise the one being suggested.
    const tk = ((s.tickets||{})[k]||{}).ticket;
    const iso = (tk && tk.open && tk.expiry) ? tk.expiry : (r && r.expiry);
    const ex = expiryText(iso, true);
    el.innerHTML=`<div><div class="nm">${esc(k)}</div>
      <div class="px" id="px-${esc(k)}">${px}</div>
      ${ex ? `<div class="ex${ex.includes("today") ? " today" : ""}">Exp ${esc(ex)}</div>` : ""}</div>
      <div class="st" style="color:${col}"><i class="swatch" style="background:${col}"></i>${esc(label)}</div>`;
  });
}

function tile(l,v,d,cls){
  return `<div class="tile" data-k="${esc(String(l).toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, ""))}"><div class="l">${esc(l)}</div>
    <div class="v${cls?" "+cls:""}" ${cls?`style="color:${cls}"`:""}>${v}</div>
    <div class="d">${esc(d||"")}</div></div>`;
}

function clearSignalChart(){
  const ob = $("ocopen");
  if(!ob) return;
  ob.style.display = "none";
  for(const key of ["k","strike","side","expiry"]) delete ob.dataset[key];
}

function blank(msg,detail){
  clearSignalChart();
  $("tskip").style.display="none";
  delete $("tskip").dataset.instrument;
  { const sc = $("sigcard"); if(sc) sc.dataset.state = "blank"; }
  $("bias").textContent=msg; $("bias").style.color="var(--ink-3)";
  $("conftag").style.display="none"; $("exptag").style.display="none";
  $("reason").textContent=detail||"";
  $("tiles").innerHTML=""; $("ladder").innerHTML=""; $("rr").innerHTML="";
  $("lswitch").style.display="none"; $("lnote").innerHTML="";
  $("gauges").innerHTML=""; $("gnote").textContent="";
  $("ring").innerHTML=""; $("dmv").textContent="—"; $("dmp").textContent="";
  $("dmlo").textContent=""; $("dmhi").textContent="";
  $("tbadge").style.display="none"; $("tclear").style.display="none";
  $("tcontract").style.display="none"; $("tissued").style.display="none";
  $("tstats").style.display="none"; $("twhy").style.display="none";
  $("tlive").style.display="none"; $("tlivestat").style.display="none";
  $("trend").textContent="—"; $("trend").style.color="var(--ink-3)";
  $("trendsub").textContent=""; $("trendtiles").innerHTML="";
  $("why").innerHTML=""; CH.data=null; CH.key=null; chartDraw();
}

// ---------------------------------------------------------------- ladder
// Two readings of the same trade. The index ladder is where the INDEX has to
// travel; the premium ladder is what the OPTION is expected to be worth when
// it gets there, starting from the live LTP of the suggested strike. The
// second one is the money, so it is not hidden behind anything.
// "auto" until the reader picks a side. The desktop tracks a ticket on the
// live premium whenever there is one, and the premium is the number actually
// paid — so defaulting to index points meant the website quietly answered a
// different question than the app did, using the same word for it.
let LMODE = "auto";
let LOTS = 1;
let LOTS_SYNCED = false;
// Until when a lot size picked on this page is held against the figure the next
// poll brings back. A poll already on its way when the change was sent carries
// the OLD size and would flip the selector back for a moment; after this the
// server's own figure wins again - see the sync in ladder().
let LOTS_HOLD = 0;
// Each index's own lots (the user, 7 Oct 2026: "make lot selects separate for markets each market i should select
// different lots may you can add one in dashboard"): the session's lots_by, else the market's one figure (a server from
// before this).
const lotsOf = (sess, k) => !sess ? null : (sess.lots_by && sess.lots_by[k] != null ? sess.lots_by[k] : sess.lots);
// Saved on the server for ONE index - a ticket is issued with the lots it holds then. The session it answers with is
// merged into the page's; an answer without this index's figure is an error, never a silent "it worked".
async function saveLots(index, lots){
  const r = await fetch("/api/ticket", {method:"POST", cache:"no-store",
    headers:{"Content-Type":"application/x-www-form-urlencoded"},
    body:new URLSearchParams({lots: String(lots), lots_index: index})});
  const j = await r.json();
  if(!j || !j.ok || !j.session || lotsOf(j.session, index) == null) throw new Error("not taken");
  if(LAST) LAST.session = Object.assign(LAST.session || {}, j.session);
  return j.session;
}
// The Dashboard's lots, one selector per index. Its own box, built once per set of indices and choices and only
// re-valued when not in use: the summary above it is rewritten on every change, and a select rebuilt mid-click drops
// the click.
let KDLOTS_HOLD = 0;
// What each index's lots come to: "= 130 qty" for an option, "= 0.10 BTC" / "= 10 oz" for an Exness lot.
function kdlQty(el){
  if(!el || !el.querySelector || !el.querySelectorAll) return;
  el.querySelectorAll("small[data-q]").forEach(q => {
    if(!q.dataset || !q.dataset.q) return;
    const sel = el.querySelector(`select[data-k="${q.dataset.q}"]`), ls = parseFloat(q.dataset.ls), lots = sel ? parseFloat(sel.value) : NaN;
    const units = v => Number(v.toFixed(4)).toLocaleString("en-IN", {maximumFractionDigits: 3});   // 0.1, 10 - no trailing zeros
    q.textContent = isNaN(lots) ? "" : q.dataset.cfd
      ? `= ${units(lots * (ls || 1))} ${q.dataset.q === "GOLD" ? "oz" : q.dataset.q}`
      : ls && ls < 1 ? `= ${units(lots * ls)} ${q.dataset.q}` : ls ? `= ${num(lots * ls, 0)} qty` : "";
  });
}
function lotsDash(s){
  const el = $("kdlots");
  if(!el || !s) return;
  const sess = s.session || {}, order = s.order || Object.keys(s.indices || {});
  const choices = sess.lot_choices || [1, 2, 3, 4, 5];
  if(!order.length || !sess.lots_by && sess.lots == null){ el.innerHTML = ""; el.dataset.sig = ""; return; }
  const live = s.live && s.live.enabled ? Object.keys(s.live.enabled) : null;
  // Which system trades each index (the user, 7 Oct 2026: "so apply for which index best apply for that"):
  // the tool's own rules or the Trend Rider on the Indian indices; on crypto (since 14 Oct 2026) each coin's own list.
  const sys = sess.systems_by || {}, sysChoices = sess.system_choices || [];
  // crypto's choices name themselves (config.CRYPTO_SYSTEM_LABELS, sent with the session - 14 Oct 2026)
  const SYSNAME = Object.assign({rules: "Current rules", trend_rider: "Trend Rider", tv_rating: "TradingView rating",
                                 camarilla: "Camarilla breakout"},
                                sess.system_labels || {});
  // Each index's own choices (config.SYSTEM_INDICES): the TradingView rating on all four since 28 Oct 2026, Camarilla on Sensex.
  const sysBy = sess.system_choices_by || {}, sysFor = k => sysBy[k] || sysChoices;
  // How many votes a rules ticket needs, per index (the user, 21 Oct 2026: "i want all 7 votes for the trade") - the
  // Indian market only; it applies while the index runs the tool's own rules.
  const votesBy = sess.votes_by || {}, votesChoices = sess.votes_choices || [], votesOn = votesChoices.length > 0;
  const VOTESNAME = {all: "All must agree", tested: "3 of 5 (tested)"};
  // The big candle, per index (26 Oct 2026; big_candle.py) - one of the index's own tickets, off by default.
  const bigcBy = sess.bigc_by || {}, bigcChoices = sess.bigc_choices || [], bigcOn = bigcChoices.length > 0;
  { const bn = $("bigcnote"); if(bn) bn.hidden = !bigcOn; }
  const BIGCNAME = {off: "Off", on: "On"};
  // Which expiry a ticket buys, per index (28 Oct 2026; config.EXPIRY_CHOICES) - the nearest, or the first at least
  // far_expiry_days out (expiry_study.py), paper only.
  const expBy = sess.expiry_by || {}, expChoices = sess.expiry_choices || [], expOn = expChoices.length > 0;
  const EXPNAME = {nearest: "Nearest", far: `${sess.far_expiry_days || 14}+ days · paper`};
  // Yesterday's levels in the way, per index (28 Oct 2026; levels.py) - a ticket waits for room, off by default.
  const lvlBy = sess.levels_by || {}, lvlChoices = sess.levels_choices || [], lvlOn = lvlChoices.length > 0;
  const LVLNAME = {off: "Off", on: `On · ${sess.levels_room_r || 1.5}x room`};
  // Trades a day, per index (29 Oct 2026; oneperday_study.py) - once today's ticket is taken the next waits for tomorrow.
  const dtBy = sess.day_trades_by || {}, dtChoices = sess.day_trades_choices || [], dtOn = dtChoices.length > 0;
  const DTNAME = {any: "Any", one: "One a day"};
  const sig = order.join(",") + "|" + choices.join(",") + "|" + (live || []).join(",") + "|" + sysChoices.join(",")
    + "|" + votesChoices.join(",") + "|" + bigcChoices.join(",") + "|" + expChoices.join(",") + "|" + lvlChoices.join(",") + "|" + dtChoices.join(",")
    + "|" + order.map(k => sysFor(k).join("+")).join(",");
  if(el.dataset.sig !== sig){
    el.dataset.sig = sig;
    // A row per index, its lots and the system that trades it side by side, at the top of the Dashboard (the user,
    // 7 Oct 2026: "the lot selector and trend selector are in bottom bring it at top and arrange it in a good way").
    const lotSize = k => ((s.indices || {})[k] || {}).lot_size, isCfd = k => !!((s.indices || {})[k] || {}).cfd;
    el.innerHTML = `<table class="ntab kdl-tab"><thead><tr><th>${order.some(isCfd) ? "Market" : "Index"}</th><th>Lots</th>`
      + `${sysChoices.length ? "<th>System</th>" : ""}${votesOn ? "<th>Votes</th>" : ""}<th>Live orders</th>${bigcOn ? "<th>Big candle</th>" : ""}${expOn ? "<th>Expiry</th>" : ""}${lvlOn ? "<th>Levels</th>" : ""}${dtOn ? "<th>Trades a day</th>" : ""}</tr></thead><tbody>`
      + order.map(k => `<tr><td><b>${esc(k)}</b></td>`
          + `<td data-th="Lots"><label><span class="kdl-sr">${esc(k)} lots</span><select data-k="${esc(k)}">`
          + choices.map(v => `<option value="${v}">${v}</option>`).join("") + `</select></label>`
          + `<small class="kdl-q" data-q="${esc(k)}" data-ls="${esc(String(lotSize(k) || ""))}" data-cfd="${isCfd(k) ? 1 : ""}"></small>`
          + (live && !live.includes(k) ? `<span class="kdl-u">paper only</span>` : "") + `</td>`
          + (sysChoices.length ? `<td data-th="System"><label><span class="kdl-sr">${esc(k)} system</span><select data-sys="${esc(k)}">`
              + sysFor(k).map(v => `<option value="${v}">${esc(SYSNAME[v] || v)}</option>`).join("") + `</select></label></td>` : "")
          + (votesOn ? `<td data-th="Votes"><label><span class="kdl-sr">${esc(k)} votes</span><select data-votes="${esc(k)}">`
              + votesChoices.map(v => `<option value="${v}">${esc(VOTESNAME[v] || v)}</option>`).join("")
              + `</select></label><small class="kdl-vn" data-vn="${esc(k)}"></small></td>` : "")
          + `<td class="kdl-live" data-th="Live orders" data-live="${esc(k)}">` + (live && live.includes(k)
              ? `<label><span class="kdl-sr">${esc(k)} live orders</span><select data-livesel="${esc(k)}">`
                + `<option value="off">Off &middot; paper</option><option value="on">On &middot; real orders</option></select></label>`
              : `<span class="kdl-u">paper only</span>`) + `</td>`
          // last: the newest column - Live orders stays in view on a narrower screen
          + (bigcOn ? `<td data-th="Big candle"><label><span class="kdl-sr">${esc(k)} big candle</span><select data-bigc="${esc(k)}">`
              + bigcChoices.map(v => `<option value="${v}">${esc(BIGCNAME[v] || v)}</option>`).join("") + `</select></label></td>` : "")
          + (expOn ? `<td data-th="Expiry"><label><span class="kdl-sr">${esc(k)} expiry</span><select data-exp="${esc(k)}">`
              + expChoices.map(v => `<option value="${v}">${esc(EXPNAME[v] || v)}</option>`).join("") + `</select></label></td>` : "")
          + (lvlOn ? `<td data-th="Levels"><label><span class="kdl-sr">${esc(k)} levels</span><select data-lvl="${esc(k)}">`
              + lvlChoices.map(v => `<option value="${v}">${esc(LVLNAME[v] || v)}</option>`).join("") + `</select></label></td>` : "")
          + (dtOn ? `<td data-th="Trades a day"><label><span class="kdl-sr">${esc(k)} trades a day</span><select data-dt="${esc(k)}">`
              + dtChoices.map(v => `<option value="${v}">${esc(DTNAME[v] || v)}</option>`).join("") + `</select></label></td>` : "")
          + `</tr>`).join("")
      + `</tbody></table><span class="kdl-msg" id="kdlmsg"></span>`;
    el.onchange = async e => {
      // Live orders for one index, from here (the user, 20 Oct 2026: "in the trade setting tab only where it shows
      // live order can we add add drop down over there to turn on it will be easy") - setLive asks exactly what the
      // Signal card's button asks; a question answered Cancel puts the dropdown back.
      const ls = e.target.closest("select[data-livesel]");
      if(ls && ls.dataset && ls.dataset.livesel){
        const k = ls.dataset.livesel, want = ls.value === "on", msg = $("kdlmsg");
        await setLive(k, want, ls);
        const now = !!(LAST && LAST.live && (LAST.live.enabled || {})[k]);
        ls.value = now ? "on" : "off";
        ls.classList.toggle("kdl-on", now);
        if(msg && now === want) msg.textContent = want
          ? `${k}: live orders ON - every new ticket on ${k} is also placed at the broker with real money.`
          : `${k}: live orders off - new tickets on ${k} are paper only. A position already open is still managed to its exit.`;
        return;
      }
      const bs = e.target.closest("select[data-bigc]");
      if(bs && bs.dataset && bs.dataset.bigc){
        const k = bs.dataset.bigc, want = bs.value, msg = $("kdlmsg");
        KDLOTS_HOLD = Date.now() + 5000;
        bs.disabled = true;
        try{
          const r = await fetch("/api/ticket", {method: "POST", cache: "no-store",
            headers: {"Content-Type": "application/x-www-form-urlencoded"},
            body: new URLSearchParams({bigc: want, bigc_index: k})});
          const j = await r.json();
          const got = j && j.ok && j.session && (j.session.bigc_by || {})[k];
          if(!got) throw new Error("not taken");
          if(LAST) LAST.session = Object.assign(LAST.session || {}, j.session);
          bs.value = got;
          if(msg) msg.textContent = got === "on"
            ? `${k}: the big candle is on - the day's first big 15-minute candle becomes one of ${k}'s own tickets when nothing else is open, with REAL orders when ${k}'s live orders are on.`
            : `${k}: the big candle is off - no new big-candle tickets on ${k} (one already open runs to its exit).`;
          if(LAST) render(LAST);
        }catch(err){
          const was = LAST && ((LAST.session || {}).bigc_by || {})[k];
          if(was) bs.value = was;
          if(msg) msg.textContent = `${k}: the big candle could not be changed (are you still signed in?) - still ${BIGCNAME[was] || was}.`;
        }finally{ bs.disabled = false; }
        return;
      }
      const ds = e.target.closest("select[data-dt]");
      if(ds && ds.dataset && ds.dataset.dt){
        const k = ds.dataset.dt, want = ds.value, msg = $("kdlmsg");
        KDLOTS_HOLD = Date.now() + 5000;
        ds.disabled = true;
        try{
          const r = await fetch("/api/ticket", {method: "POST", cache: "no-store",
            headers: {"Content-Type": "application/x-www-form-urlencoded"},
            body: new URLSearchParams({day_trades: want, day_trades_index: k})});
          const j = await r.json();
          const got = j && j.ok && j.session && (j.session.day_trades_by || {})[k];
          if(!got) throw new Error("not taken");
          if(LAST) LAST.session = Object.assign(LAST.session || {}, j.session);
          ds.value = got;
          if(msg) msg.textContent = got === "one"
            ? `${k}: one ticket a day - once today's is taken the next waits for tomorrow.`
            : `${k}: no daily cap of its own.`;
          if(LAST) render(LAST);
        }catch(err){
          const was = LAST && ((LAST.session || {}).day_trades_by || {})[k];
          if(was) ds.value = was;
          if(msg) msg.textContent = `${k}: trades a day could not be changed (are you still signed in?) - still ${DTNAME[was] || was}.`;
        }finally{ ds.disabled = false; }
        return;
      }
      const ls2 = e.target.closest("select[data-lvl]");
      if(ls2 && ls2.dataset && ls2.dataset.lvl){
        const k = ls2.dataset.lvl, want = ls2.value, msg = $("kdlmsg");
        KDLOTS_HOLD = Date.now() + 5000;
        ls2.disabled = true;
        try{
          const r = await fetch("/api/ticket", {method: "POST", cache: "no-store",
            headers: {"Content-Type": "application/x-www-form-urlencoded"},
            body: new URLSearchParams({levels: want, levels_index: k})});
          const j = await r.json();
          const got = j && j.ok && j.session && (j.session.levels_by || {})[k];
          if(!got) throw new Error("not taken");
          if(LAST) LAST.session = Object.assign(LAST.session || {}, j.session);
          ls2.value = got;
          if(msg) msg.textContent = got === "on"
            ? `${k}: a ticket waits when yesterday's high, low or a pivot is closer than ${sess.levels_room_r || 1.5}x its risk in its way (not the big candle).`
            : `${k}: yesterday's levels no longer hold tickets.`;
          if(LAST) render(LAST);
        }catch(err){
          const was = LAST && ((LAST.session || {}).levels_by || {})[k];
          if(was) ls2.value = was;
          if(msg) msg.textContent = `${k}: the levels check could not be changed (are you still signed in?) - still ${LVLNAME[was] || was}.`;
        }finally{ ls2.disabled = false; }
        return;
      }
      const xs = e.target.closest("select[data-exp]");
      if(xs && xs.dataset && xs.dataset.exp){
        const k = xs.dataset.exp, want = xs.value, msg = $("kdlmsg");
        KDLOTS_HOLD = Date.now() + 5000;
        xs.disabled = true;
        try{
          const r = await fetch("/api/ticket", {method: "POST", cache: "no-store",
            headers: {"Content-Type": "application/x-www-form-urlencoded"},
            body: new URLSearchParams({expiry: want, expiry_index: k})});
          const j = await r.json();
          const got = j && j.ok && j.session && (j.session.expiry_by || {})[k];
          if(!got) throw new Error("not taken");
          if(LAST) LAST.session = Object.assign(LAST.session || {}, j.session);
          xs.value = got;
          if(msg) msg.textContent = got === "far"
            ? `${k}: new tickets buy the expiry at least ${sess.far_expiry_days || 14} days out - on paper only, never a real order (the signal is unchanged).`
            : `${k}: new tickets buy the nearest expiry, as before (one already open keeps its contract).`;
          if(LAST) render(LAST);
        }catch(err){
          const was = LAST && ((LAST.session || {}).expiry_by || {})[k];
          if(was) xs.value = was;
          if(msg) msg.textContent = `${k}: the expiry could not be changed (are you still signed in?) - still ${EXPNAME[was] || was}.`;
        }finally{ xs.disabled = false; }
        return;
      }
      const vs = e.target.closest("select[data-votes]");
      if(vs && vs.dataset && vs.dataset.votes){
        const k = vs.dataset.votes, want = vs.value, msg = $("kdlmsg");
        KDLOTS_HOLD = Date.now() + 5000;
        vs.disabled = true;
        try{
          const r = await fetch("/api/ticket", {method: "POST", cache: "no-store",
            headers: {"Content-Type": "application/x-www-form-urlencoded"},
            body: new URLSearchParams({votes: want, votes_index: k})});
          const j = await r.json();
          const got = j && j.ok && j.session && (j.session.votes_by || {})[k];
          if(!got) throw new Error("not taken");
          if(LAST) LAST.session = Object.assign(LAST.session || {}, j.session);
          vs.value = got;
          if(msg) msg.textContent = got === "all"
            ? `${k}: a rules ticket now needs Trend, MACD, RSI and VWAP all agreeing (and PCR too when it votes), plus the ADX and room checks.`
            : `${k}: back to the tested rule - 3 votes agreeing, at most 1 against.`;
          if(LAST) render(LAST);
        }catch(err){
          const was = LAST && ((LAST.session || {}).votes_by || {})[k];
          if(was) vs.value = was;
          if(msg) msg.textContent = `${k}: the vote rule could not be changed (are you still signed in?) - still ${VOTESNAME[was] || was}.`;
        }finally{ vs.disabled = false; }
        return;
      }
      const ss = e.target.closest("select[data-sys]");
      if(ss){
        const k = ss.dataset.sys, want = ss.value, msg = $("kdlmsg");
        KDLOTS_HOLD = Date.now() + 5000;
        ss.disabled = true;
        try{
          const r = await fetch("/api/ticket", {method: "POST", cache: "no-store",
            headers: {"Content-Type": "application/x-www-form-urlencoded"},
            body: new URLSearchParams({system: want, system_index: k})});
          const j = await r.json();
          const got = j && j.ok && j.session && (j.session.systems_by || {})[k];
          if(!got) throw new Error("not taken");
          if(LAST) LAST.session = Object.assign(LAST.session || {}, j.session);
          ss.value = got;
          kdlQty(el);
          if(msg) msg.textContent = `${k}: traded by ${SYSNAME[got] || got} from its next signal. An open ticket keeps `
            + `the exit it opened with.`;
          if(LAST) render(LAST);
        }catch(err){
          const was = LAST && ((LAST.session || {}).systems_by || {})[k];
          if(was) ss.value = was;
          if(msg) msg.textContent = `${k}: the system could not be changed (are you still signed in?) - still ${SYSNAME[was] || was}.`;
        }finally{ ss.disabled = false; }
        return;
      }
      const sel = e.target.closest("select[data-k]"); if(!sel) return;
      const k = sel.dataset.k, want = parseFloat(sel.value);
      KDLOTS_HOLD = Date.now() + 5000;
      sel.disabled = true;
      const msg = $("kdlmsg");
      try{
        const ses = await saveLots(k, want);
        sel.value = String(lotsOf(ses, k));
        kdlQty(el);
        if(k === CUR){ LOTS = lotsOf(ses, k); LOTS_HOLD = Date.now() + 5000; }
        if(msg) msg.textContent = `${k}: the next ticket is ${lotsOf(ses, k)} lot${lotsOf(ses, k) === 1 ? "" : "s"}. An open ticket keeps the lots it opened with.`;
        if(LAST) render(LAST);
      }catch(err){
        const was = LAST && lotsOf(LAST.session, k);
        if(was != null) sel.value = String(was);
        if(msg) msg.textContent = `${k}: the lots could not be saved (are you still signed in?) - still ${was}.`;
      }finally{ sel.disabled = false; }
    };
  }
  // each index's live orders as they stand, every poll - its dropdown, unless it is open or a change is running
  if(el.querySelectorAll) el.querySelectorAll("select[data-livesel]").forEach(sel => {
    const k = sel.dataset && sel.dataset.livesel;
    if(!k) return;
    const on = !!(s.live && s.live.enabled && s.live.enabled[k]);
    if(document.activeElement !== sel && !sel.disabled && sel.value !== (on ? "on" : "off")) sel.value = on ? "on" : "off";
    sel.classList.toggle("kdl-on", on);
  });
  if(Date.now() < KDLOTS_HOLD){ kdlQty(el); return; }
  el.querySelectorAll("select[data-k]").forEach(sel => {
    const v = lotsOf(sess, sel.dataset.k);
    if(v != null && document.activeElement !== sel && sel.value !== String(v)) sel.value = String(v);
  });
  kdlQty(el);
  el.querySelectorAll("select[data-sys]").forEach(sel => {
    const v = sys[sel.dataset.sys];
    if(v && document.activeElement !== sel && sel.value !== v) sel.value = v;
  });
  el.querySelectorAll("select[data-bigc]").forEach(sel => {
    const k = sel.dataset && sel.dataset.bigc;
    if(!k) return;
    const v = bigcBy[k];
    if(v && document.activeElement !== sel && !sel.disabled && sel.value !== v) sel.value = v;
  });
  el.querySelectorAll("select[data-exp]").forEach(sel => {
    const k = sel.dataset && sel.dataset.exp;
    if(!k) return;
    const v = expBy[k];
    if(v && document.activeElement !== sel && !sel.disabled && sel.value !== v) sel.value = v;
  });
  el.querySelectorAll("select[data-lvl]").forEach(sel => {
    const k = sel.dataset && sel.dataset.lvl;
    if(!k) return;
    const v = lvlBy[k];
    if(v && document.activeElement !== sel && !sel.disabled && sel.value !== v) sel.value = v;
  });
  el.querySelectorAll("select[data-dt]").forEach(sel => {
    const k = sel.dataset && sel.dataset.dt;
    if(!k) return;
    const v = dtBy[k];
    if(v && document.activeElement !== sel && !sel.disabled && sel.value !== v) sel.value = v;
  });
  el.querySelectorAll("select[data-votes]").forEach(sel => {
    const k = sel.dataset && sel.dataset.votes;
    if(!k) return;
    const v = votesBy[k];
    if(v && document.activeElement !== sel && !sel.disabled && sel.value !== v) sel.value = v;
    const own = sys[k] && sys[k] !== "rules";
    const n = el.querySelector && el.querySelector(`small[data-vn="${k}"]`);
    const t = own ? `${SYSNAME[sys[k]] || sys[k]} uses its own rule` : "";
    if(n && n.textContent !== t) n.textContent = t;
  });
}

// A Delta Exchange contract is 0.001 BTC and is counted in contracts, so "5 lots of 1" is a unit that does not
// exist; index options are genuinely sold in lots of 65 or 30. Set here rather
// than inside the no-ticket branch, because ladder() returns early once a
// ticket is open - which is exactly when you are most likely to be reading it.
function unitLabel(r){
  if(r && r.cfd){
    // Exness: a lot is 1 BTC, or 100 oz of gold; 0.01 the smallest.
    const ll = $("lotslabel"); if(ll) ll.textContent = "Lots";
    const w = $("lotswrap");
    if(w) w.title = r.index === "GOLD" ? "Exness lots: 1 lot = 100 oz of gold, 0.01 lot = 1 oz"
                                       : `Exness lots: 1 lot = 1 ${String(r.index || CUR || "")}, 0.01 the smallest`;
    return;
  }
  // Gold's lot is 100 contracts of 0.001 XAUT (contracts_per_lot), so it reads
  // "Lots" like the Indian indices, not "Contracts" like Bitcoin.
  const cpl = r.contracts_per_lot || 1;
  const perLot = (r.lot_size || 1) > 1 || cpl > 1;
  const ll = $("lotslabel");
  if(ll) ll.textContent = perLot ? "Lots" : "Contracts";
  const w = $("lotswrap");
  if(w) w.title = cpl > 1 ? (`one lot is ${cpl} contracts (${r.lot_size} of the underlying)`)
                : perLot ? (r.lot_size + " per lot")
                         : ("one contract is one " + String(CUR||"").toUpperCase());
}

// The lots selector's choices and value - filled on EVERY render, signal or not, ticket or
// not (on Exness the selector shows all the time, 4 Oct 2026: "i dont see lots").
function lotsSync(){
  // Lot choices come from the server's own MAX_LOTS rather than a hard-coded
  // list, so raising the cap in config raises it here too.
  // Choices come from the server: whole lots for index options; for BTC a
  // count of Delta Exchange contracts of 0.001 BTC each.
  const sess = (LAST && LAST.session) || {};
  const choices = sess.lot_choices || [1,2,3,4,5];
  const sel = $("lots");
  // The server's figure is the one a ticket is issued with, so it is the one
  // shown - on every reading, not just the first. This used to sync once per
  // page load, so a restart that reset the server to 1 lot left a page still
  // showing 3 (23 Sep 2026: every ticket and real order went out at 1 lot
  // under a selector that said otherwise). Only a change made here a moment
  // ago is held against it (LOTS_HOLD), so a poll already in flight cannot
  // flip the selector back.
  const mine = lotsOf(sess, CUR);       // the index on screen: each has its own lots (7 Oct 2026)
  if(mine != null && (!LOTS_SYNCED || Date.now() >= LOTS_HOLD)){ LOTS = mine; LOTS_SYNCED = true; }
  const sig = choices.join(",");
  if(sel.dataset.sig !== sig){
    sel.innerHTML = "";
    choices.forEach(v => sel.add(new Option(String(v), String(v))));
    sel.dataset.sig = sig;
  }
  if(!choices.includes(LOTS)){
    LOTS = choices.reduce((a,b) => Math.abs(b-LOTS) < Math.abs(a-LOTS) ? b : a, choices[0]);
  }
  sel.value = String(LOTS);
}

// The quantity the chosen lots come to, beside the selector (the user, 5 Oct 2026: "can we add the qty also beside the
// lots"): an Indian index's lots x its lot size (NIFTY 2 lots = 130 qty - what a live Zerodha order buys), or on
// Exness the BTC / ounces held (0.25 lot = 0.25 BTC; gold 0.25 lot = 25 oz).
function lotQty(r){
  const el = $("lotqty");
  if(!el) return;
  const ls = r && r.lot_size;
  if(!ls || LOTS == null){ el.textContent = ""; return; }
  const q = LOTS * ls;
  // a contract under one unit (Delta: 0.001 BTC) shows the BTC it comes to, never "= 0 qty"
  el.textContent = r.cfd || ls < 1 ? `= ${Number(q.toFixed(3)).toLocaleString("en-US")} ${r.index === "GOLD" ? "oz" : String(r.index || "")}`
                                   : `= ${Math.round(q).toLocaleString("en-IN")} qty`;
}

// Gold's TradingView rule (cfd_rules._apply_tv - since 14 Oct 2026): its exit is the trailing stop. T1 / T2 / T3 sit at
// 10 / 20 / 30 x ATR only because Exness never takes an order without a target, and were never reached in 3 years -
// shown as rungs they read as "targets way too far" (the user, 14 Oct 2026). Its ladder instead: where the trail starts,
// the safety target, and the stop. trail = [start distance, gap] in price; sgn +1 for a buy, -1 for a sell.
// Does the trail start before the target closes the trade? Not for gold at 1:1 (since 15 Oct 2026: target 3 x ATR,
// trail from 5 x ATR) - its ladder is the plain T1 / T2 / T3 and the stop.
function trailFirst(base, target, trail){
  return !!trail && base != null && target != null && Math.abs(target - base) > trail[0];
}
function trailRungs(base, sgn, trail, safety, stop, active){
  return [["Trail", "Trail starts" + (active ? " · trailing" : ""), base == null ? null : base + sgn * trail[0], "var(--up)"],
          ["T3", "Target", safety, "var(--up)"],
          ["Stop", "Stop" + (active ? ` · ${num(trail[1], 2)} behind the best` : ` · then trails ${num(trail[1], 2)} behind`),
           stop, "var(--down)"]];
}
function ladder(r, tk){
  unitLabel(r);
  lotsSync();
  lotQty(r);
  // A ticket outranks the live reading. Once one is issued its levels are
  // frozen, and showing the recalculated ones beside an open position would
  // be showing numbers that trade is not being measured against.
  if(tk && tk.open){
    const prem = tk.tracked_on === "premium";
    const cfd = !!tk.cfd;
    const base = tk.entry, tg = tk.targets || [null,null,null];
    const dp = (prem || cfd) ? 2 : 0;
    // Exness: what each level is worth in dollars at this ticket's lots - the move the
    // trade's way (a SELL gains as price falls) less the spread it paid.
    const per = ((prem || cfd) && tk.lot_size) ? tk.lot_size * (tk.lots||1) : 0;
    const sgn = (cfd && tk.option_type === "PE") ? -1 : 1;
    const cost = cfd ? (tk.entry_spread || 0) * per : 0;
    // On Exness the lots stay in reach with a ticket open (for the NEXT ticket - this one's
    // lots are frozen); the index / premium buttons mean nothing there.
    $("lswitch").style.display = cfd ? "flex" : "none";
    if(cfd){
      $("lb-index").style.display = "none"; $("lb-premium").style.display = "none";
      $("lotswrap").style.display = "flex";
    }
    // The stop shown is already wherever it has trailed to - tickets.py
    // updates tk.stop in place as each rung before the exit is crossed (22
    // Sep 2026) - so only a label naming which rung it last climbed through
    // is needed, same as the AI tab's ticket card.
    const exitIdx = {T1: 0, T2: 1, T3: 2}[tk.exit_at] ?? 2;
    const beforeExit = ["T1", "T2", "T3"].slice(0, exitIdx);
    // a rung's step waits for its candle to close (config.STEP_STOP_AT_CANDLE_CLOSE): "trailed" only once it took effect
    // (tk.stepped), and a waiting one said with the time it lands
    const trailedRung = beforeExit.slice().reverse().find(rung => tk.stepped ? tk.stepped.includes(rung) : (tk.hit || {})[rung]);
    const waitStep = (tk.stop_pending || []).slice(-1)[0];
    const trl = cfd && tk.atr_trail && trailFirst(base, tg[2], tk.atr_trail);
    const rungs = trl ? trailRungs(base, sgn, tk.atr_trail, tg[2], tk.stop, tk.trail_active)
               : [["T1","T1",tg[0],"var(--up)"],["T2","T2",tg[1],"var(--up)"],
                 ["T3","T3",tg[2],"var(--up)"],
                 ["Stop", "Stop" + (tk.fixed_stop ? " · fixed" : "")
                          + (trailedRung ? (tk.be_at_t1 ? (trailedRung === "T2" ? " · at T1 (T2 reached)" : " · at entry (T1 reached)")
                                                        : ` · trailed to ${trailedRung}`) : "")
                          + (waitStep ? (tk.be_at_t1 ? ` · to ${waitStep.rung === "T2" ? "T1" : "entry"} at ${waitStep.at}`
                                                     : ` · to ${waitStep.rung} at ${waitStep.at}`) : ""),
                  tk.stop, "var(--down)"]];
    // The chance of reaching each of THIS ticket's frozen levels from where the
    // index is now. The live ladder had it; this branch returned before it, so
    // the percentages vanished exactly when a position was open.
    const tod = tk.odds || {};
    $("ladder").innerHTML = rungs.map(([k,label,v,c])=>{
      const done = k==="Stop" ? tk.sl_hit : k === "Trail" ? !!tk.trail_active : (tk.hit||{})[k];
      const ch = tod[k === "Stop" ? "stop" : k.toLowerCase()];
      const when = k==="Stop" ? tk.sl_hit_time : (tk.hit_time||{})[k];
      // How far price has actually travelled from entry toward this level —
      // the desktop's "38% of the way". The old bar drew the level's distance
      // from entry instead, which is fixed the moment the ticket is issued and
      // therefore never moved at all.
      let pct = 0;
      if(v != null && base != null && tk.now != null && v !== base){
        pct = Math.max(0, Math.min(100, (tk.now - base) / (v - base) * 100));
      }
      let rs = "";
      if(per && v!=null && base!=null){
        const amt = sgn * (v - base) * per - cost;
        rs = cfd ? money2(amt) : money(amt);
      }
      return `<div class="rung${done?" done":""}"><div class="k">${esc(label)}${
          done?` <span class="tick">✓ ${esc(when||"")}</span>`:""}</div>
        <div class="bar" title="${done?"reached":Math.round(pct)+"% of the way"}"
          ><i style="width:${done?100:pct}%;background:${v==null?"transparent":c};--c:${c}"></i></div>
        <div class="n" style="color:${v==null?"var(--ink-3)":c}">${v==null?"—":num(v,dp)}</div>
        <div class="od" style="color:${ch==null?"var(--ink-3)":c}" title="chance of reaching this level">${ch==null?"":ch+"%"}</div>
        <div class="rs" style="color:${rs.startsWith("+")?"var(--up)":rs?"var(--down)":"var(--ink-3)"}">${rs}</div></div>`;
    }).join("");
    const tln = $("laddernote");
    if(tln){
      const crypto = tod.year_minutes === 525600;
      tln.textContent = tod.t1 == null
        ? (tod.minutes === 0
             ? "Chances appear while the market is open - with no time left to the bell there is nothing to compute."
             : tod.iv == null ? (tk.cfd ? "" : "No option chain right now, so the chances cannot be worked out.") : "")
        : `Chance of the index reaching each of this ticket's levels ${tod.horizon || "before the close"}, `
          + `from where it is now, with implied volatility at ${tod.iv}%. A level already reached reads 100%. `
          + `They do not add up to 100: a trade can touch a target, turn round and still hit the stop. `
          + (crypto ? "On BTC these are rough - the calibration was fitted on Nifty trades and has not been checked on Bitcoin."
                    : "Calibrated estimates - against 3,582 past trades the model lands within about four points.");
    }
    const trailNote = (tk.be_at_t1 && trailedRung === "T2")
      ? ` T2 was reached, so the stop has moved up to T1: a reversal from here closes the trade at T1, and nothing `
        + `else moves the stop before ${esc(tk.exit_at||"T3")}.`
      : tk.be_at_t1
      ? ` T1 was reached, so the stop has moved to the entry price: a reversal from here closes the trade at about `
        + `break-even` + (tk.t1_at_t2 ? `; at T2 it moves up to T1` : `, and nothing else moves the stop`)
        + ` before ${esc(tk.exit_at||"T3")}.`
      : ` The stop shown has already moved up to reflect ${trailedRung} - each rung before `
      + `${esc(tk.exit_at||"T3")} moves the stop there once the 15-minute candle that crossed it has closed, so a `
      + `reversal costs back only to the last rung reached, never all the way to the original stop.`;
    const waitNote = waitStep ? ` ${esc(waitStep.rung)} was crossed: the stop moves ${
        tk.be_at_t1 ? (waitStep.rung === "T2" ? "up to T1" : "to the entry") : "up to it"} `
      + `at ${esc(waitStep.at)}, when that 15-minute candle closes - a flicker back under it before then does not close the trade.` : "";
    $("lnote").innerHTML = trl
      ? `TradingView MA rule: once the trade is <b>${num(tk.atr_trail[0], 2)}</b> in profit the stop follows `
        + `<b>${num(tk.atr_trail[1], 2)}</b> behind the best price` + (tk.trail_active ? " - <b>trailing now</b>" : "")
        + `; an opposite Strong reading closes it; out after 24 hours. The ${num(tg[2], 2)} target is far `
        + `- most trades end on the trail or an opposite signal before it.`
      : (cfd && tk.atr_trail)
      ? `TradingView MA rule: one target, <b>${num(tg[2], 2)}</b> - as far as the stop (1:1) - and the stop; `
        + `an opposite Strong reading closes it sooner; out after 24 hours.`
      : (prem
      ? `Tracked on the live premium of <b>${esc(String(tk.strike))} ${esc(tk.option_type)}</b>, `
        + `frozen at entry. Closes on <b>${esc(tk.exit_at||"T3")}</b> or the stop.`
      : `No live chain for this strike at entry, so the ticket is tracked on the `
        + `index itself. Closes on <b>${esc(tk.exit_at||"T3")}</b> or the stop.`)
      + (trailedRung ? trailNote : "") + waitNote
      + (tk.strike_swap
          ? ` It is on <b>${esc(String(tk.strike))} ${esc(tk.option_type||"")}</b> because `
            + `${esc(String(tk.strike_swap.from))} had already been traded today - a second buy on the `
            + `same strike would average into the first in a real account.`
          : "");
    return;
  }

  const havePrem = r.ltp != null && (r.premium_targets||[]).some(v => v != null);
  const pb = $("lb-premium");
  pb.disabled = !havePrem;
  pb.title = havePrem ? "" : "No live option chain for this strike right now.";
  // Resolve "auto" every render rather than once, so a strike that only gets
  // a live price mid-session still lands on the premium view when it does.
  let mode = LMODE;
  if(mode === "auto") mode = havePrem ? "premium" : "index";
  if(!havePrem && mode === "premium") mode = "index";
  $("lb-index").classList.toggle("on", mode === "index");
  pb.classList.toggle("on", mode === "premium");
  // Exness: the lots always show (with or without a signal) and the index / premium switch
  // does not - there is no option premium to switch to.
  $("lswitch").style.display = ((r.targets||[]).some(v => v != null) || r.cfd) ? "flex" : "none";
  $("lb-index").style.display = r.cfd ? "none" : "";
  pb.style.display = r.cfd ? "none" : "";

  const prem = mode === "premium";
  const cfd = !!r.cfd;
  const tg   = (prem ? r.premium_targets : r.targets) || [null,null,null];
  const stop = prem ? r.premium_stop : r.stop;
  const base = prem ? r.ltp : r.spot;
  const dp   = (prem || cfd) ? 2 : 0;      // premiums are paise, Exness prices cents; index points are not

  const exitAt = (r.exit_at || "T2").toUpperCase();
  const lbl = k => k === exitAt ? k + " · exit"
                 : k === "T3"   ? "T3 · room check" : k;
  const trlR = cfd && r.rule_trail && r.option_type && trailFirst(base, tg[2], r.rule_trail)
    ? trailRungs(base, r.option_type === "PE" ? -1 : 1, r.rule_trail, tg[2], stop, false) : null;
  const rungs = trlR ? trlR.map(([k, , v, c]) => [k, v, c])
             : [["T1",tg[0],"var(--up)"],["T2",tg[1],"var(--up)"],
               ["T3",tg[2],"var(--up)"],["Stop",stop,"var(--down)"]];
  const trlLbl = trlR ? Object.fromEntries(trlR.map(([k, l]) => [k, l])) : null;
  const spread=Math.max(...rungs.map(x=>x[1]==null?0:Math.abs(x[1]-(base||0))))||1;

  // What each level is worth in rupees, at the lot size Zerodha uses for this
  // index and the number of lots chosen above. Shown only on the premium
  // ladder, because a rupee figure against an index point is meaningless.
  // On Exness the price IS the trade, so the dollars show there too: lot_size (1 BTC / 100 oz)
  // x the lots chosen, the move the trade's way (a SELL gains as price falls), less the spread.
  const per = ((prem || cfd) && r.lot_size) ? r.lot_size * LOTS : 0;
  const sgn = (cfd && r.option_type === "PE") ? -1 : 1;
  const cost = cfd ? (r.cfd_spread || 0) * per : 0;
  $("lotswrap").style.display = (per || cfd) ? "flex" : "none";

  $("ladder").innerHTML = rungs.map(([k,v,c])=>{
    const pct=v==null?0:Math.min(100,Math.abs(v-(base||0))/spread*100);
    let rs = "";
    if(per && v!=null && base!=null){
      const amt = sgn * (v - base) * per - cost;
      rs = cfd ? money2(amt) : money(amt);
    }
    // The chance of TOUCHING this level before the bell, from live implied
    // volatility and the minutes actually left. Not exclusive: a trade can
    // touch T1, turn round and still hit the stop, so these do not sum to 100.
    const od = r.odds || {};
    const ch = od[k === "Stop" ? "stop" : k.toLowerCase()];
    return `<div class="rung"><div class="k" title="${trlLbl ? (k === "T3"
        ? "a far target - most trades end on the trail or an opposite signal first" : "") : k === exitAt
        ? "the trade closes here" : k === "T3"
        ? "not an exit - the room-to-run check that decides whether a ticket is issued at all"
        : ""}">${trlLbl ? esc(trlLbl[k]) : lbl(k)}</div>
      <div class="bar"><i style="width:${pct}%;background:${v==null?"transparent":c};--c:${c}"></i></div>
      <div class="n" style="color:${v==null?"var(--ink-3)":c}">${v==null?"—":num(v,dp)}</div>
      <div class="od" style="color:${ch==null?"var(--ink-3)":c}" title="chance of touching this level before the close">${ch==null?"":ch+"%"}</div>
      <div class="rs" style="color:${rs.startsWith("+")?"var(--up)":rs?"var(--down)":"var(--ink-3)"}">${rs}</div></div>`;
  }).join("");

  // What these percentages are, and what they are not - said here rather than
  // leaving the reader to assume precision the number does not have.
  const ladderNote = $("laddernote");
  if(ladderNote){
    const o = r.odds || {};
    const noLevels = !(r.targets && r.targets[0] != null);
    ladderNote.textContent = (o.t1 == null)
      ? (o.minutes === 0
           ? "Chances appear while the market is open - with no time left to the bell there is nothing to compute."
           : o.iv == null
               ? (r.cfd ? "" : "No option chain right now, so the chances cannot be worked out.")
               : noLevels
                   ? "No active signal, so there are no levels to price. The chain is fine - implied volatility is reading "
                     + o.iv + "%."
                   : "The levels could not be priced just now.")
      : `Chance of touching each level ${o.horizon || "before the 15:30 close"}, with ${o.minutes} `
        + `minutes left and implied volatility at ${o.iv}%. They do not add up to `
        + `100: a trade can touch a target, turn round and still hit the stop. `
        + `These are calibrated estimates - against 3,582 past trades the model `
        + `lands within about four points on data it was not fitted to, and it `
        + `reads a few points high on T3 and the stop. The calibration was fitted `
        + `on a VIX-derived volatility and is fed the chain's implied volatility here.`
        + (o.year_minutes === 525600 ? " On BTC none of that validation applies - it was fitted on Nifty, so read these as rough." : "");
  }
  // No signal, no levels. Four rows of dashes and empty bars said nothing a
  // sentence could not, and pushed the gauges and the risk box a screen down.
  if(!rungs.some(x => x[1] != null)){
    const open = !!(LAST && LAST.market_open);
    $("ladder").innerHTML = `<div class="ladempty">No targets or stop while there is no signal. `
      + (open ? "It is re-checked with every reading while the market is open."
              : "Checking resumes when the market opens.") + `</div>`;
    if(ladderNote) ladderNote.textContent = "";
  }


  // The note carries the caveat rather than a tooltip, because the premium
  // numbers are a delta approximation and saying so quietly would be worse
  // than not showing them.
  let note = "";
  if(prem){
    note = `From a live premium of <b>${num(r.ltp,2)}</b> on `
         + `<b>${esc(String(r.strike||""))} ${esc(r.option_type||"")}</b>`
         + (r.expiry ? ` (expiry ${esc(String(r.expiry))})` : "") + ". ";
    note += r.premium_source === "live"
      ? "Each level is the index target converted at roughly 0.5 delta — an "
      + "approximation that ignores time decay, so treat it as a guide rather "
      + "than a quote."
      : "Estimated from the point move; no live chain price was available for "
      + "this strike.";
  } else if(havePrem){
    note = `The suggested strike is trading at <b>${num(r.ltp,2)}</b>. `
         + "Switch to option premium to see these levels as prices.";
  } else if(r.cfd && (r.targets||[]).some(v=>v!=null)){
    note = `On Exness ${esc(r.index || "")} is bought or sold itself - no options - so these are the `
         + "price levels a ticket is tracked on. Its cost is the spread"
         + (r.cfd_spread != null ? ` (${num(r.cfd_spread, 2)} now)` : "") + ", counted in the result.";
  } else if((r.targets||[]).some(v=>v!=null)){
    note = "No live option chain for this strike right now, so only the index "
         + "levels are available.";
  }
  const exitIdx0 = {T1: 0, T2: 1, T3: 2}[exitAt] ?? 2;
  if(r.be_at_t1 && exitIdx0 > 0 && rungs.some(x => x[1] != null)){
    note += ` Once a ticket is issued and T1 is reached, the stop moves to the entry price, so a reversal after `
          + `that closes at about break-even; ` + (r.t1_at_t2 ? `at T2 it moves up to T1; out at ${esc(exitAt)}.`
                                                              : `nothing else moves it before ${esc(exitAt)}.`);
  } else if(exitIdx0 > 0 && rungs.some(x => x[1] != null)){
    note += ` Once a ticket is issued, the stop moves up to whichever of `
          + `${["T1", "T2"].slice(0, exitIdx0).join(" or ")} is reached before `
          + `${esc(exitAt)}, so a reversal after that costs back only to that `
          + `level, never all the way to the stop shown here.`;
  }
  // The strike is chosen when the reading is built: one already traded today
  // (by the rules or the AI desk) is skipped for the next free one, because a
  // second buy on it would average into the first in a real account.
  if(r.strike_swap){
    note += ` <b>${esc(String(r.strike_swap.to))}</b> is suggested rather than `
          + `${esc(String(r.strike_swap.from))}, which was already traded today.`;
  } else if(r.strike_taken){
    note += " Every strike near the money has already been traded today, so no ticket is issued "
          + "until the money moves to one that has not been.";
  }
  $("lnote").innerHTML = note;
}

// -------------------------------------------------------------- risk
// Money between entry and stop, for the signal on screen or the ticket that
// is open, against the capital entered. The lots selector stays yours - this
// tool places nothing - but the share of the account each choice puts at
// stake is no longer something you have to work out in your head.
// What the trade costs and what it risks, in money, for the lots picked; the spread, and the expiry-day warning. The
// capital box, and the daily loss limit it fed, are gone from the screen (the user, 25 Sep 2026).
function riskBox(r, tk, sess){
  const box = $("risk"), line = $("riskline");
  if(!box) return;
  const unit = ((r.lot_size || 1) > 1 || (r.contracts_per_lot || 1) > 1) ? "lot" : "contract";
  const parts = [];
  let perLot = null, lots = LOTS, what = "this signal", chg = null;
  if(tk && tk.open){
    if(tk.tracked_on === "premium" && tk.entry != null && tk.stop != null && tk.lot_size){
      perLot = (tk.entry - tk.stop) * tk.lot_size;
    }
    lots = tk.lots || 1; what = "this ticket"; chg = tk.charges || null;
  } else if(r.ltp != null && r.premium_stop != null && r.lot_size
            && r.bias && r.bias !== "NEUTRAL"){
    perLot = (r.ltp - r.premium_stop) * r.lot_size;
    chg = r.charges || null;
  }
  // What a stop-out really costs: the premium lost plus the charges on both
  // orders - one flat part per trade, the rest per lot - the same figure the
  // Risk and reward panel shows.
  const flat = (chg && chg.flat != null) ? chg.flat : 0;
  const lotCost = (chg && chg.per_lot && chg.per_lot.stop != null) ? chg.per_lot.stop : 0;
  // The cost of the trade itself - the premium paid for the lots - shown
  // before the risk, for a signal and for an open ticket alike.
  const costPer = (tk && tk.open)
    ? ((tk.tracked_on === "premium" && tk.entry != null && tk.lot_size) ? tk.entry * tk.lot_size : null)
    : ((r.ltp != null && r.lot_size && r.bias && r.bias !== "NEUTRAL") ? r.ltp * r.lot_size : null);
  // Cost and risk as a table (7 Oct 2026): per lot, and for the lots this trade is sized at.
  const forN = `for ${lots} ${unit}${lots!==1?"s":""}`;
  const rrow = (label, sub, per, all) => `<tr><td>${label}<small>${sub}</small></td><td class="r">${money(per, false)}</td>`
    + `<td class="r"><b>${money(all, false)}</b></td></tr>`;
  const costRow = (costPer != null && costPer > 0) ? rrow(`Cost of ${what}`, "the premium paid", costPer, costPer * lots) : "";
  if(perLot != null && perLot > 0){
    const total = (perLot + lotCost) * lots + flat;
    parts.push(`<table class="ntab rtab"><thead><tr><th></th><th class="r">per ${unit}</th><th class="r">${forN}</th></tr></thead><tbody>`
      + costRow + rrow(`Risk on ${what}`, `entry to stop${chg ? ", plus charges" : ""}`, perLot, total) + `</tbody></table>`);
  } else if(!(tk && tk.open) && r.bias && r.bias !== "NEUTRAL"){
    // Only when there IS a trade to size; on "No trade" there is nothing to say.
    parts.push("No live premium stop for this signal, so its risk in money cannot be worked out yet.");
  }
  const sp = r.spread;
  if(sp && sp.pct != null && !(tk && tk.open) && r.bias && r.bias !== "NEUTRAL"){
    const lim = r.max_spread || 0;
    const cls = !lim ? "" : sp.pct <= lim / 3 ? "ok" : sp.pct <= lim ? "warn" : "bad";
    parts.push(`Spread <b class="${cls}">${sp.pct.toFixed(2)}%</b> of the price`
      + ` (${num(sp.bid,2)} bid / ${num(sp.ask,2)} ask)`
      + (lim && sp.pct > lim ? ` - over the ${lim}% limit, so no ticket; a market order`
           + ` would lose that much on entry and exit before the price moved.`
         : " - use a limit order near the middle."));
  }
  if(r.expiry_today){
    parts.push(`<span class="xday">Expires today</span> This contract settles at 15:30. `
      + "The premium moves several times faster than the ladder's 0.5-delta estimate, "
      + "both ways - and in the backtest, most of the profit came from days like this, "
      + "which is exactly where its option model is least trustworthy. Size for it.");
  }
  const shown = parts.filter(Boolean);
  line.innerHTML = shown.join("<br>");
  box.style.display = shown.length ? "" : "none";     // no empty box on "No trade"
}
// ============================================================== journal
// Your own trades beside the tool's tickets: a year as a heatmap, a month as a
// calendar, the statistics a journal is read for, a note a day, and the
// comparison with the backtest the Review page used to make.
let JN = null, JN_SRC = "all", JN_MONTH = null, JN_DAY = null, JN_SCOPE = "month", JN_EDIT = null;
const JN_M = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"];
const JN_MONTHS = ["January","February","March","April","May","June","July","August","September","October","November","December"];
const jdate = iso => { const d = new Date(iso + "T00:00:00Z"); return `${d.getUTCDate()} ${JN_M[d.getUTCMonth()]} ${d.getUTCFullYear()}`; };
const jiso = d => d.toISOString().slice(0, 10);
const jcol = v => v > 0 ? "var(--up)" : v < 0 ? "var(--down)" : "var(--ink-2)";
function jshort(v, bare){   // bare: no symbol - a phone calendar cell is ~45px
  const a = Math.abs(v), sg = v >= 0 ? "+" : "−";
  const body = a >= 1e5 && CCY !== "USD" ? (a / 1e5).toFixed(a >= 1e6 ? 0 : 1) + "L"
             : a >= 1e3 ? (a / 1e3).toFixed(a >= 1e4 ? 0 : 1) + "k" : String(Math.round(a));
  return sg + (bare ? "" : ccySym()) + body;
}
// The day's figures take whichever of dark and light type reads better on ITS tint over the page's
// surface (the tint runs from faint to solid bright green or red, and neither colour of type suits all of it).
function jink(v, maxAbs){
  if(!v) return "";
  const k = 0.28 + 0.72 * Math.min(1, Math.abs(v) / (maxAbs || 1));
  const m = /^#([0-9a-f]{6})$/i.exec(css("--surface")), base = m ? [0, 2, 4].map(i => parseInt(m[1].substr(i, 2), 16)) : [18, 23, 34];
  const tint = v > 0 ? [43, 224, 138] : [239, 85, 112];
  const bg = tint.map((c, i) => c * k + base[i] * (1 - k));
  const lum = c => { const f = x => { x /= 255; return x <= 0.03928 ? x / 12.92 : Math.pow((x + 0.055) / 1.055, 2.4); };
                     return 0.2126 * f(c[0]) + 0.7152 * f(c[1]) + 0.0722 * f(c[2]); };
  const cr = (a, b) => (Math.max(lum(a), lum(b)) + 0.05) / (Math.min(lum(a), lum(b)) + 0.05);
  const DARK = [11, 14, 20], LIGHT = [230, 234, 242];
  return cr(DARK, bg) >= cr(LIGHT, bg) ? "#0b0e14" : "#e6eaf2";
}
function jshade(v, maxAbs){
  if(!v) return "rgba(255,255,255,.06)";
  const k = 0.28 + 0.72 * Math.min(1, Math.abs(v) / (maxAbs || 1));
  return v > 0 ? `rgba(43,224,138,${k.toFixed(2)})` : `rgba(239,85,112,${k.toFixed(2)})`;
}
function jstats(lines){
  const sum = a => a.reduce((t, x) => t + x, 0);
  const n = lines.length, p = lines.map(e => e.gross);
  const wins = p.filter(x => x > 0), losses = p.filter(x => x < 0);
  let eq = 0, peak = 0, dd = 0, cw = 0, cl = 0, bw = 0, bl = 0;
  p.forEach(x => {
    eq += x; peak = Math.max(peak, eq); dd = Math.max(dd, peak - eq);
    if(x > 0){ cw++; cl = 0; } else if(x < 0){ cl++; cw = 0; } else { cw = cl = 0; }
    bw = Math.max(bw, cw); bl = Math.max(bl, cl);
  });
  const days = {};
  lines.forEach(e => { days[e.date] = (days[e.date] || 0) + e.gross; });
  const dv = Object.entries(days).sort();
  const nets = lines.filter(e => e.net != null);
  return {n, gross: sum(p), net: n && nets.length === n ? sum(nets.map(e => e.net)) : null,
    netKnown: nets.length, wins: wins.length, losses: losses.length,
    winRate: n ? 100 * wins.length / n : null,
    avgWin: wins.length ? sum(wins) / wins.length : null,
    avgLoss: losses.length ? sum(losses) / losses.length : null,
    exp: n ? sum(p) / n : null, pf: losses.length ? sum(wins) / -sum(losses) : null,
    dd, bw, bl, green: dv.filter(([, v]) => v > 0).length, red: dv.filter(([, v]) => v < 0).length,
    best: dv.length ? dv.reduce((a, b) => b[1] > a[1] ? b : a) : null,
    worst: dv.length ? dv.reduce((a, b) => b[1] < a[1] ? b : a) : null};
}
async function journalFetch(){
  try{
    const r = await fetch("/api/journal?source=" + encodeURIComponent(JN_SRC), {cache: "no-store"});
    JN = await r.json();
  }catch(e){ JN = {error: "The journal could not be read just now."}; }
  journalPaint();
}
async function jpost(fields){
  try{
    const r = await fetch("/api/journal", {method: "POST", cache: "no-store",
      headers: {"Content-Type": "application/x-www-form-urlencoded"}, body: new URLSearchParams(fields)});
    return await r.json();
  }catch(e){ return {ok: false, message: "That could not be sent."}; }
}
function journalPaint(){
  const d = JN || {};
  if(d.error){ $("jheat").innerHTML = `<p class="jmuted">${esc(d.error)}</p>`; return; }
  if(d.currency) CCY = d.currency;
  const today = d.today || jiso(new Date());
  if(!JN_MONTH) JN_MONTH = today.slice(0, 7);
  document.querySelectorAll("#jsrc [data-src]").forEach(b => b.classList.toggle("on", b.dataset.src === JN_SRC));
  document.querySelectorAll("#jscope [data-scope]").forEach(b => b.classList.toggle("on", b.dataset.scope === JN_SCOPE));
  jheatPaint(d, today); jcalPaint(d, today); jstatsPaint(d); jdayPaint(d); jriskPaint(d.risk); jreviewPaint(d.review);
}
function jheatPaint(d, today){
  const days = d.days || {}, crypto = d.market === "crypto";
  const maxAbs = Math.max(1, ...Object.values(days).map(x => Math.abs(x.gross)));
  const rows = crypto ? [0, 1, 2, 3, 4, 5, 6] : [0, 1, 2, 3, 4];
  const end = new Date(today + "T00:00:00Z"), endDow = (end.getUTCDay() + 6) % 7;
  const start = new Date(end); start.setUTCDate(end.getUTCDate() - endDow - 52 * 7);
  let cols = "";
  const spans = [];                       // [label, weeks] - a label spans its month's columns
  for(let w = 0; w < 53; w++){
    const monday = new Date(start); monday.setUTCDate(start.getUTCDate() + w * 7);
    const mo = monday.getUTCMonth();
    if(!spans.length || spans[spans.length - 1][2] !== mo) spans.push([JN_M[mo], 1, mo]);
    else spans[spans.length - 1][1]++;
    cols += `<div class="jhcol">` + rows.map(r => {
      const day = new Date(monday); day.setUTCDate(monday.getUTCDate() + r);
      const iso = jiso(day);
      if(iso > today) return `<i class="fut"></i>`;
      const v = days[iso];
      const tip = v ? `${jdate(iso)} · ${v.trades} trade${v.trades === 1 ? "" : "s"} · ${money(v.gross)}` : `${jdate(iso)} · no trades`;
      return `<i data-day="${iso}" title="${esc(tip)}" class="${iso === JN_DAY ? "sel" : ""}" style="background:${jshade(v && v.gross, maxAbs)}"></i>`;
    }).join("") + `</div>`;
  }
  const dayNames = crypto ? ["Mon", "", "Wed", "", "Fri", "", "Sun"] : ["Mon", "", "Wed", "", "Fri"];
  const months = spans.map(([label, weeks]) =>
    `<span style="width:${weeks * 16 - 3}px">${weeks >= 3 ? label : ""}</span>`).join("");
  $("jheat").innerHTML = `<div class="jhmonths">${months}</div><div class="jhgrid"><div class="jhdays">`
    + dayNames.map(n => `<span>${n}</span>`).join("") + `</div>${cols}</div>`;
  // On a narrow screen the year scrolls sideways; open it on the latest weeks.
  const wrap = document.querySelector("#jbookcard .jheatwrap");
  if(wrap) wrap.scrollLeft = wrap.scrollWidth;
  const vals = Object.values(days).map(x => x.gross);
  const lo = vals.length ? Math.min(0, ...vals) : 0, hi = vals.length ? Math.max(0, ...vals) : 0;
  const sw = v => `<i style="background:${jshade(v, maxAbs)}"></i>`;
  $("jlegend").innerHTML = `<span>${lo < 0 ? "Worst day " + money(lo) : "Loss"}</span>`
    + [-1, -0.66, -0.33].map(k => sw(k * maxAbs)).join("") + sw(0)
    + [0.33, 0.66, 1].map(k => sw(k * maxAbs)).join("")
    + `<span>${hi > 0 ? "Best day " + money(hi) : "Profit"}</span>`;
  $("jbookrange").textContent = Object.keys(days).length
    ? `${Object.keys(days).length} trading day${Object.keys(days).length === 1 ? "" : "s"} with trades` : "no trades yet";
}
function jcalPaint(d, today){
  const days = d.days || {};
  const [y, m] = JN_MONTH.split("-").map(Number);
  $("jmonth").textContent = `${JN_MONTHS[m - 1]} ${y}`;
  $("jnext").disabled = JN_MONTH >= today.slice(0, 7);
  const first = new Date(Date.UTC(y, m - 1, 1)), lead = (first.getUTCDay() + 6) % 7;
  const count = new Date(Date.UTC(y, m, 0)).getUTCDate();
  const inMonth = Object.entries(days).filter(([k]) => k.startsWith(JN_MONTH));
  const maxAbs = Math.max(1, ...inMonth.map(([, v]) => Math.abs(v.gross)));
  const wide = (($("jcalcard") || {}).clientWidth || 0) >= 640;     // a full-width month has room for the whole figure
  let html = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"].map(w => `<div class="wd">${w}</div>`).join("");
  for(let i = 0; i < lead; i++) html += `<div class="jd empty"></div>`;
  for(let dd = 1; dd <= count; dd++){
    const iso = `${JN_MONTH}-${String(dd).padStart(2, "0")}`, v = days[iso];
    const cls = ["jd", iso === today ? "today" : "", iso === JN_DAY ? "sel" : "", v ? "tint" : ""].join(" ");
    const note = d.notes && d.notes[iso] ? " ✎" : "";
    html += `<div class="${cls}" data-day="${iso}" style="${v ? `background:${jshade(v.gross, maxAbs)};--jink:${jink(v.gross, maxAbs)}` : ""}">`
      + `<span class="n">${dd}${note}</span>`
      + (v ? `<span class="v">${wide ? money(v.gross) : jshort(v.gross, innerWidth <= 600)}</span><span class="c">${v.trades} trade${v.trades === 1 ? "" : "s"}</span>` : "")
      + `</div>`;
  }
  $("jcal").innerHTML = html;
}
// A headline figure (label, value, colour, extra markup after the value) and a label / value row - every text escaped.
function jkc(l, v, c, extra){
  return `<div><span>${esc(l)}</span><b${c ? ` style="color:${c}"` : ""}>${esc(v)}</b>${extra || ""}</div>`;
}
function jkv(l, v, c, sub){
  return `<tr><td>${esc(l)}</td><td class="r"><b${c ? ` style="color:${c}"` : ""}>${esc(v)}</b>`
    + (sub ? `<small>${esc(sub)}</small>` : "") + `</td></tr>`;
}
// The period's trades - this month, or all time. The overview, the statistics and the breakdown all read these.
function jlines(d){
  const all = d.entries || [];
  return JN_SCOPE === "month" ? all.filter(e => e.date.startsWith(JN_MONTH)) : all;
}
function jstatsPaint(d){
  const lines = jlines(d);
  const [y, m] = JN_MONTH.split("-").map(Number);
  const label = JN_SCOPE === "month" ? `${JN_MONTHS[m - 1]} ${y}` : "all time";
  $("jstatscope").textContent = label;
  document.querySelectorAll(".jscopelbl").forEach(x => { x.textContent = label; });
  const s = jstats(lines), box = $("jstats");
  if(!s.n){
    const msg = `<p class="jmuted">No trades ${JN_SCOPE === "month" ? "this month" : "yet"}. Add one, or they appear here as the tool's tickets close.</p>`;
    box.innerHTML = msg; $("jbreak").innerHTML = msg; $("jkpi").innerHTML = ""; $("jeq").innerHTML = msg;
    return;
  }
  const pct = v => v == null ? "—" : v.toFixed(0) + "%";
  const res = s.net != null ? s.net : s.gross;
  $("jkpi").innerHTML =
      jkc(s.net != null ? "Net P&L" : "P&L before costs", money(res), jcol(res),
          s.net != null ? `<small>${esc(money(s.gross))} before costs</small>` : "")
    + jkc("Win rate", pct(s.winRate), "",
          s.winRate == null ? "" : `<i class="jmini"><i style="width:${Math.round(s.winRate)}%"></i></i>`)
    + jkc("Profit factor", s.pf == null ? (s.wins ? "no losses" : "—") : s.pf.toFixed(2),
          s.pf == null ? "" : s.pf >= 1 ? "var(--up)" : "var(--down)")
    + jkc("Trades", String(s.n), "", `<small>${s.wins} won · ${s.losses} lost</small>`)
    + jkc("Per trade", money(s.exp), jcol(s.exp));
  jeqPaint(lines);
  // won and lost as one split bar; the average win against the average loss on one scale; the rest as rows
  const wl = (s.wins + s.losses) || 1, flat = s.n - s.wins - s.losses;
  const big = Math.max(Math.abs(s.avgWin || 0), Math.abs(s.avgLoss || 0)) || 1;
  const pair = (l, v, cls) => `<div class="jpr"><span>${esc(l)}</span><div class="jtrack"><i class="${cls}" `
    + `style="width:${v == null ? 0 : Math.round(100 * Math.abs(v) / big)}%"></i></div>`
    + `<b style="color:${v == null ? "var(--ink-3)" : jcol(v)}">${esc(v == null ? "—" : money(v))}</b></div>`;
  box.innerHTML =
      `<div class="jsplitbar"><i class="up" style="width:${(100 * s.wins / wl).toFixed(1)}%"></i>`
    + `<i class="dn" style="width:${(100 * s.losses / wl).toFixed(1)}%"></i></div>`
    + `<div class="jsplitlbl"><span><b style="color:var(--up)">${s.wins} won</b></span>`
    + `<span>${pct(s.winRate)} of ${s.n} trade${s.n === 1 ? "" : "s"}${flat ? ` · ${flat} flat` : ""}</span>`
    + `<span><b style="color:var(--down)">${s.losses} lost</b></span></div>`
    + `<div class="jpair">${pair("Average win", s.avgWin, "up")}${pair("Average loss", s.avgLoss, "dn")}</div>`
    + `<table class="ntab jkv"><tbody>`
    + jkv("P&L before costs", money(s.gross), jcol(s.gross))
    + jkv("After charges", s.net != null ? money(s.net) : s.netKnown ? `known for ${s.netKnown} of ${s.n}` : "—",
          s.net != null ? jcol(s.net) : "")
    + jkv("Best day", s.best ? money(s.best[1]) : "—", s.best ? jcol(s.best[1]) : "", s.best ? jdate(s.best[0]) : "")
    + jkv("Worst day", s.worst ? money(s.worst[1]) : "—", s.worst ? jcol(s.worst[1]) : "", s.worst ? jdate(s.worst[0]) : "")
    + jkv("Green / red days", `${s.green} / ${s.red}`)
    + jkv("Deepest drawdown", s.dd ? money(-s.dd) : "none", s.dd ? "var(--down)" : "")
    + jkv("Longest streak", `${s.bw} won · ${s.bl} lost`)
    + `</tbody></table>`;
  jbreakPaint(lines, d.market);
}
// The running total before costs, day by day - green above zero, red below - with each day's own result as a bar
// under it (a click opens that day). Drawn to the width it is given; the labels are HTML, so they stay readable.
function jeqPaint(lines){
  const box = $("jeq"), byDay = {};
  lines.forEach(e => { byDay[e.date] = (byDay[e.date] || 0) + (e.gross || 0); });
  const days = Object.keys(byDay).sort(), n = days.length;
  if(n < 2){ box.innerHTML = n ? `<p class="jmuted">One trading day so far - the chart starts with the second.</p>` : ""; return; }
  let run = 0;
  const eq = days.map(k => (run += byDay[k])), dv = days.map(k => byDay[k]);
  const hi = Math.max(0, ...eq), lo = Math.min(0, ...eq), span = (hi - lo) || 1;
  const W = 1000, H = 100, x = i => ((i + 0.5) / n * W).toFixed(1), y = v => (H - (v - lo) / span * H).toFixed(2);
  const pts = eq.map((v, i) => `${x(i)},${y(v)}`).join("L"), y0 = y(0);
  const area = `M${x(0)},${y0}L${pts}L${x(n - 1)},${y0}Z`, line = `M${pts}`;
  const ns = 'vector-effect="non-scaling-stroke"';
  const plot = `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" aria-hidden="true">`
    + `<defs><clipPath id="jeqUp"><rect x="0" y="-5" width="${W}" height="${(+y0 + 5).toFixed(2)}"/></clipPath>`
    + `<clipPath id="jeqDn"><rect x="0" y="${y0}" width="${W}" height="${(H - y0 + 5).toFixed(2)}"/></clipPath></defs>`
    + `<path d="${area}" clip-path="url(#jeqUp)" style="fill:var(--up);opacity:.14"/>`
    + `<path d="${area}" clip-path="url(#jeqDn)" style="fill:var(--down);opacity:.14"/>`
    + `<line x1="0" x2="${W}" y1="${y0}" y2="${y0}" style="stroke:var(--ink-3);stroke-dasharray:4 4" ${ns}/>`
    + `<path d="${line}" clip-path="url(#jeqUp)" style="fill:none;stroke:var(--up);stroke-width:2" ${ns}/>`
    + `<path d="${line}" clip-path="url(#jeqDn)" style="fill:none;stroke:var(--down);stroke-width:2" ${ns}/></svg>`;
  const bHi = Math.max(0, ...dv), bLo = Math.min(0, ...dv), bSpan = (bHi - bLo) || 1, BH = 60;
  const by = v => (BH - (v - bLo) / bSpan * BH), bw = Math.max(1, W / n * 0.62);
  const bars = `<svg viewBox="0 0 ${W} ${BH}" preserveAspectRatio="none">`
    + dv.map((v, i) => {
        const top = Math.min(by(v), by(0)), h = Math.max(0.6, Math.abs(by(v) - by(0)));
        return `<rect data-day="${days[i]}" x="${(x(i) - bw / 2).toFixed(1)}" y="${top.toFixed(2)}" width="${bw.toFixed(1)}" height="${h.toFixed(2)}" `
          + `style="fill:${v >= 0 ? "var(--up)" : "var(--down)"};opacity:${days[i] === JN_DAY ? 1 : 0.75}">`
          + `<title>${esc(jdate(days[i]))} · ${esc(money(v))}</title></rect>`;
      }).join("") + `</svg>`;
  box.innerHTML = `<div class="jeqtop"><span>Running total before costs, day by day</span>`
    + `<b style="color:${jcol(run)}">${esc(money(run))}</b></div>`
    + `<div class="jplot">${plot}</div><div class="jbars" title="Each day's result - click a day to open it">${bars}</div>`
    + `<div class="jx"><span>${esc(jdate(days[0]))}</span><span>low ${esc(money(lo))} · high ${esc(money(hi))}</span>`
    + `<span>${esc(jdate(days[n - 1]))}</span></div>`;
}
// Where the result came from: by instrument, by side, and by the hour the trade was entered.
function jbreakPaint(lines, market){
  const crypto = market === "crypto";
  const group = key => {
    const g = {};
    lines.forEach(e => { const k = key(e); if(k != null && k !== "") (g[k] = g[k] || []).push(e.gross || 0); });
    return g;
  };
  const table = (title, g, name) => {
    const rows = Object.entries(g).map(([k, ps]) => ({k, n: ps.length, won: ps.filter(v => v > 0).length,
                                                      tot: ps.reduce((a, b) => a + b, 0)})).sort((a, b) => b.tot - a.tot);
    if(!rows.length) return "";
    const big = Math.max(1, ...rows.map(r => Math.abs(r.tot)));
    return `<p class="jsub">${esc(title)}</p><table class="ntab jkv"><thead><tr><th></th><th class="r">Trades</th>`
      + `<th class="r">Won</th><th class="r">P&amp;L</th></tr></thead><tbody>`
      + rows.map(r => `<tr><td>${esc(name ? name(r.k) : r.k)}</td><td class="r">${r.n}</td>`
          + `<td class="r">${Math.round(100 * r.won / r.n)}%</td><td class="r"><span class="jhb"><i class="${r.tot >= 0 ? "up" : "dn"}" `
          + `style="width:${Math.round(100 * Math.abs(r.tot) / big)}%"></i></span>`
          + `<b style="color:${jcol(r.tot)}">${esc(money(r.tot))}</b></td></tr>`).join("")
      + `</tbody></table>`;
  };
  const sides = crypto ? {CE: "Long (buy)", PE: "Short (sell)"} : {CE: "Calls (CE)", PE: "Puts (PE)", FUT: "Futures"};
  let html = table("By instrument", group(e => e.instrument || "Other"))
           + table(crypto ? "Long and short" : "Calls and puts", group(e => e.side), k => sides[k] || k);
  // by the hour of entry; a market open day and night is read in three-hour blocks
  const hrs = {};
  lines.forEach(e => {
    const h = parseInt(String(e.entry_time || e.time || "").slice(0, 2), 10);
    if(!isNaN(h)) (hrs[h] = hrs[h] || []).push(e.gross || 0);
  });
  const hk = Object.keys(hrs).map(Number).sort((a, b) => a - b);
  if(hk.length){
    const block = hk[hk.length - 1] - hk[0] >= 10 ? 3 : 1, first = Math.floor(hk[0] / block) * block;
    const cols = [];
    for(let b = first; b <= hk[hk.length - 1]; b += block){
      const ps = [];
      for(let h = b; h < b + block; h++) ps.push(...(hrs[h] || []));
      cols.push([b, ps, ps.reduce((a, v) => a + v, 0)]);
    }
    const big = Math.max(1, ...cols.map(c => Math.abs(c[2])));
    const hh = v => String(v).padStart(2, "0");
    html += `<p class="jsub">By hour of entry</p><div class="jhours">` + cols.map(([b, ps, t]) => {
      const lbl = hh(b) + (block > 1 ? "–" + hh(b + block - 1) : ""), px = Math.max(2, Math.round(48 * Math.abs(t) / big));
      const tip = `${lbl}:00 · ${ps.length} trade${ps.length === 1 ? "" : "s"}` + (ps.length ? ` · ${money(t)}` : "");
      return `<div title="${esc(tip)}"><div class="pos">${ps.length && t > 0 ? `<i style="height:${px}px;background:var(--up)"></i>` : ""}</div>`
        + `<div class="neg">${ps.length && t < 0 ? `<i style="height:${px}px;background:var(--down)"></i>` : ""}</div>`
        + `<span>${lbl}</span></div>`;
    }).join("") + `</div>`;
  }
  $("jbreak").innerHTML = html || `<p class="jmuted">Nothing to break down yet.</p>`;
}
function jdayPaint(d){
  const card = $("jdaycard");
  if(!JN_DAY){ card.style.display = "none"; return; }
  card.style.display = "";
  const lines = (d.entries || []).filter(e => e.date === JN_DAY);
  const tot = lines.reduce((t, e) => t + e.gross, 0);
  $("jdaytitle").textContent = `${jdate(JN_DAY)} · ` + (lines.length ? `${lines.length} trade${lines.length === 1 ? "" : "s"} · ${money(tot)}` : "no trades");
  const dp = v => v == null ? "—" : num(v, 2);
  // The strike's own day range (a ticket tracked on its live premium, or a manual CE/PE trade) - what
  // the entry and exit were actually measured against, not the index's. "—" where it is not known:
  // crypto, an index-tracked ticket, or a day record_options.py has not recorded (including today,
  // before its own job runs after the close).
  const srange = e => e.strike_day_high == null || e.strike_day_low == null ? "—"
    : `${num(e.strike_day_low, 2)} – ${num(e.strike_day_high, 2)}`;
  // Charges sit under the result after them, and why a trade closed (or your note) under its contract - fourteen
  // columns ran off the screen (the user, 7 Oct 2026: "the numbers over there all too messy").
  const nets = lines.filter(e => e.net != null), netTot = nets.reduce((t, e) => t + e.net, 0);
  $("jdaytbl").innerHTML = lines.length
    ? `<thead><tr><th>Source</th><th>Entered</th><th>Closed</th><th>Contract</th><th>Strike range</th><th>Lots</th><th>Cost</th><th>Entry &rarr; exit</th><th>P&amp;L</th><th title="after charges">Net</th></tr></thead><tbody>`
      + lines.map(e => {
          const why = e.source === "mine" ? (e.notes || "") : (e.status || "").replace(/^CLOSED\s*[—-]\s*/, "");
          return `<tr><td>${e.source === "mine" ? '<span class="jbadge mine">You</span>' : e.source === "ai" ? '<span class="jbadge ai">AI</span>' : '<span class="jbadge">Tool</span>'}${e.live ? ' <span class="jbadge live" title="A real order: the entry, exit and result are what ' + esc(e.live === "delta" ? "Delta" : "Zerodha") + ' filled at">Live</span>' : ""}</td>`
            + `<td>${esc(e.entry_time || "")}</td>`
            + `<td>${esc(e.time || "")}</td>`
            + `<td class="sym">${esc(e.instrument || "")} ${e.strike != null ? esc(String(e.strike)) : ""} ${esc(e.side || "")}${e.dir === "sell" ? " sold" : ""}`
            + (why ? `<small>${esc(why)}</small>` : "")
            + (e.source === "mine" ? `<span class="jacts"><button class="lbtn" type="button" data-jedit="${esc(e.id)}">Edit</button><button class="lbtn" type="button" data-jdel="${esc(e.id)}">Delete</button></span>` : "") + `</td>`
            + `<td>${srange(e)}</td>`
            + `<td>${num(e.lots, e.lots % 1 ? 2 : 0)}</td><td>${e.cost == null ? "—" : num(e.cost, 0)}</td><td>${dp(e.entry)} &rarr; ${dp(e.exit)}</td>`
            + `<td style="color:${jcol(e.gross)}"><b>${money(e.gross)}</b></td>`
            + `<td>${e.net == null ? "—" : `<span style="color:${jcol(e.net)}">${money(e.net)}</span>`}`
            + (e.charges == null ? "" : e.charges_estimated
                ? `<small title="charges estimated at Zerodha's published rates">${money(e.charges, false)} est.</small>`
                : `<small title="the charges you entered">${money(e.charges, false)} paid</small>`) + `</td></tr>`;
        }).join("")
      + `</tbody>`
      + (lines.length > 1 ? `<tfoot><tr><td colspan="8">Day total &middot; ${lines.length} trades</td>`
          + `<td style="color:${jcol(tot)}">${money(tot)}</td>`
          + `<td>${nets.length === lines.length ? `<span style="color:${jcol(netTot)}">${money(netTot)}</span>` : "—"}</td></tr></tfoot>` : "")
    : `<tbody><tr><td class="jmuted" style="text-align:left">Nothing traded this day.</td></tr></tbody>`;
  const note = $("jdaynote");
  if(document.activeElement !== note) note.value = (d.notes || {})[JN_DAY] || "";
}
// How rough ordinary bad luck gets on this record: the bad day, and the next
// hundred trades re-drawn from the ones already taken.
function jriskPaint(r){
  const box = $("jrisk"), note = $("jrisknote");
  if(!box) return;
  if(!r || !r.enough){
    box.innerHTML = `<p class="jmuted">Needs at least ${(r && r.min_trades) || 20} trades to estimate `
      + `anything - ${(r && r.trades) || 0} so far. A risk figure from a handful of trades is noise.</p>`;
    note.textContent = ""; return;
  }
  const mc = r.monte_carlo || {};
  const ratio = v => v == null ? "—" : v.toFixed(2);
  // the likely range of the next trades on one line, with zero and the middle outcome marked on it
  const lo = Math.min(0, mc.total_p5), hi = Math.max(0, mc.total_p95), pad = (hi - lo) * 0.06 || 1;
  const at = v => 100 * (v - (lo - pad)) / ((hi + pad) - (lo - pad));
  const end = (l, v) => `<span>${esc(l)}<b style="color:${jcol(v)}">${esc(money(v))}</b></span>`;
  box.innerHTML =
      `<div class="psum jkpi3">`
    + jkc("Sharpe ratio", ratio(r.sharpe), r.sharpe == null ? "" : jcol(r.sharpe))
    + jkc("Sortino ratio", ratio(r.sortino), r.sortino == null ? "" : jcol(r.sortino))
    + jkc("Chance of ending down", `${mc.chance_down}%`, mc.chance_down > 50 ? "var(--down)" : "")
    + `</div><div class="jrange"><p class="jsub">Next ${esc(mc.trades)} trades, likely range</p>`
    // the range in two parts: below zero in red, above it in green
    + `<div class="jrtrack">`
    + (mc.total_p5 < 0 ? `<i class="band dn" style="left:${at(mc.total_p5).toFixed(1)}%;width:${(at(Math.min(0, mc.total_p95)) - at(mc.total_p5)).toFixed(1)}%"></i>` : "")
    + (mc.total_p95 > 0 ? `<i class="band up" style="left:${at(Math.max(0, mc.total_p5)).toFixed(1)}%;width:${(at(mc.total_p95) - at(Math.max(0, mc.total_p5))).toFixed(1)}%"></i>` : "")
    + `<i class="zero" style="left:${at(0).toFixed(1)}%" title="zero"></i>`
    + `<i class="mid" style="left:${at(mc.total_median).toFixed(1)}%" title="the middle outcome"></i></div>`
    + `<div class="jrlbl">${end("Bad case", mc.total_p5)}${end("Middle", mc.total_median)}${end("Good case", mc.total_p95)}</div></div>`
    + `<table class="ntab jkv"><tbody>`
    + jkv("1 day in 20 loses at least", money(r.var95_day), jcol(r.var95_day))
    + jkv("Those worst days average", money(r.es95_day), jcol(r.es95_day))
    + jkv("Drawdown along the way, typical", money(-mc.drawdown_median), "var(--down)")
    + jkv("Drawdown along the way, bad case", money(-mc.drawdown_p95), "var(--down)")
    + `</tbody></table>`;
  note.textContent = `From ${r.trades} trades over ${r.days} trading days, before costs. Sharpe and Sortino are the `
    + `average day against its swings (Sortino counts only the losing swings), scaled to a year. The range re-draws `
    + `your next ${mc.trades} trades at random from the ${r.trades} you have taken, ${mc.runs} times; it assumes the `
    + `future looks like your past, which is the most it can assume. Size so that the bad-case drawdown is one you `
    + `would keep trading through.`;
}

function jreviewPaint(rv){
  const box = $("jreview");
  if(!box) return;
  if(!rv || !rv.all){
    box.innerHTML = `<p class="jmuted">No finished tool tickets with a money figure yet, so there is nothing to set against the backtest.</p>`;
    return;
  }
  const s = rv.all, b = rv.bench && rv.bench.all;
  const pf = v => v == null ? "—" : Number(v).toFixed(2);
  const vc = {ok: "var(--up)", warn: "var(--warn)", bad: "var(--down)"}[rv.verdict && rv.verdict.kind] || "var(--ink-2)";
  let html = `<div class="rrsum" style="color:${vc}">${esc((rv.verdict || {}).text || "")}</div>`
    + `<div class="scrwrap"><table class="scr"><thead><tr><th></th><th>Trades</th><th>Won</th><th>Per lot</th><th>Profit factor</th></tr></thead><tbody>`
    + `<tr><td class="sym">The tool&rsquo;s tickets</td><td>${s.n}</td><td>${Math.round(s.win)}%</td><td style="color:${jcol(s.avg)}">${money(s.avg)}</td><td>${pf(s.pf)}</td></tr>`
    + (b ? `<tr><td class="sym">Backtest, held-out year</td><td>${b.n}</td><td>${Math.round(b.win)}%</td><td>${money(b.avg)}</td><td>${pf(b.pf)}</td></tr>` : "")
    + `</tbody></table></div>`;
  if(s.lo != null && s.hi != null){
    html += `<div class="gnote">With ${s.n} trades the true average per lot could plausibly sit anywhere from ${money(s.lo)} to ${money(s.hi)}. Under ${rv.min_sample} trades any result is mostly luck.</div>`;
  }
  for(const [title, rows] of Object.entries(rv.groups || {})){
    const good = rows.filter(r => r[1]);
    if(!good.length) continue;
    html += `<p class="eyebrow" role="heading" aria-level="2" style="margin-top:14px">${esc(title)}</p><div class="scrwrap"><table class="scr"><thead><tr><th></th><th>Trades</th><th>Won</th><th>Per lot</th><th>Total</th></tr></thead><tbody>`
      + good.map(([k, v]) => `<tr><td class="sym">${esc(k)}</td><td>${v.n}</td><td>${Math.round(v.win)}%</td><td style="color:${jcol(v.avg)}">${money(v.avg)}</td><td style="color:${jcol(v.total)}">${money(v.total)}</td></tr>`).join("")
      + `</tbody></table></div>`;
  }
  box.innerHTML = html;
}
function jformOpen(trade){
  const d = JN || {}, card = $("jaddcard");
  JN_EDIT = trade ? trade.id : null;
  $("jaddtitle").textContent = trade ? "Edit a trade" : "Add a trade";
  const insts = (d.instruments || []).concat(["OTHER"]);
  $("jf_inst").innerHTML = insts.map(i => `<option value="${esc(i)}">${esc(i === "OTHER" ? "Other" : i)}</option>`).join("");
  const t = trade || {date: JN_DAY || d.today, time: "", instrument: insts[0], side: "CE", dir: "buy", lots: 1};
  const set = (id, v) => { $(id).value = v == null ? "" : v; };
  set("jf_date", t.date); set("jf_time", t.time); set("jf_inst", t.instrument); set("jf_side", t.side);
  set("jf_dir", t.dir || "buy"); set("jf_strike", t.strike); set("jf_lots", t.lots);
  set("jf_lot", trade ? t.lot_size : ""); set("jf_entry", t.entry); set("jf_exit", t.exit);
  set("jf_charges", trade && !t.charges_estimated ? t.charges : ""); set("jf_notes", t.notes);
  $("jf_lot").placeholder = String((d.lot_sizes || {})[$("jf_inst").value] || "");
  $("jf_date").max = d.today || "";
  $("jf_msg").textContent = "";
  card.style.display = "";
  card.scrollIntoView({block: "nearest", behavior: "smooth"});
}
document.addEventListener("change", e => {
  if(e.target.id === "jf_inst") $("jf_lot").placeholder = String(((JN || {}).lot_sizes || {})[e.target.value] || "");
});
document.addEventListener("click", async e => {
  if(!e.target.closest('[data-pane="journal"]')) return;
  const src = e.target.closest("#jsrc [data-src]");
  if(src){ JN_SRC = src.dataset.src; journalFetch(); return; }
  const sc = e.target.closest("#jscope [data-scope]");
  if(sc){ JN_SCOPE = sc.dataset.scope; journalPaint(); return; }
  const day = e.target.closest("[data-day]");
  if(day){ JN_DAY = day.dataset.day; JN_MONTH = JN_DAY.slice(0, 7); journalPaint();
           $("jdaycard").scrollIntoView({block: "nearest", behavior: "smooth"}); return; }
  if(e.target.closest("#jprev") || e.target.closest("#jnext")){
    const [y, m] = JN_MONTH.split("-").map(Number);
    const t = new Date(Date.UTC(y, m - 1 + (e.target.closest("#jnext") ? 1 : -1), 1));
    JN_MONTH = jiso(t).slice(0, 7); journalPaint(); return;
  }
  if(e.target.closest("#jaddbtn")){ jformOpen(null); return; }
  if(e.target.closest("#jf_cancel")){ $("jaddcard").style.display = "none"; JN_EDIT = null; return; }
  const ed = e.target.closest("[data-jedit]");
  if(ed){ jformOpen(((JN || {}).entries || []).find(x => x.source === "mine" && x.id === ed.dataset.jedit)); return; }
  const del = e.target.closest("[data-jdel]");
  if(del){
    if(!confirm("Delete this trade from your journal? This cannot be undone.")) return;
    const r = await jpost({action: "delete", id: del.dataset.jdel});
    $("jnotemsg").textContent = r.message || ""; $("jnotemsg").style.color = r.ok ? "var(--up)" : "var(--down)";
    if(r.ok) journalFetch();
    return;
  }
  if(e.target.closest("#jf_save")){
    const f = {action: JN_EDIT ? "update" : "add"};
    if(JN_EDIT) f.id = JN_EDIT;
    [["date","jf_date"],["time","jf_time"],["instrument","jf_inst"],["side","jf_side"],["dir","jf_dir"],["strike","jf_strike"],
     ["lots","jf_lots"],["lot_size","jf_lot"],["entry","jf_entry"],["exit","jf_exit"],["charges","jf_charges"],["notes","jf_notes"]]
      .forEach(([k, id]) => { f[k] = $(id).value; });
    const r = await jpost(f);
    $("jf_msg").textContent = r.message || ""; $("jf_msg").style.color = r.ok ? "var(--up)" : "var(--down)";
    if(r.ok){
      JN_DAY = f.date; JN_MONTH = f.date.slice(0, 7); JN_EDIT = null;
      setTimeout(() => { $("jaddcard").style.display = "none"; }, 900);
      journalFetch();
    }
    return;
  }
  if(e.target.closest("#jnotesave") && JN_DAY){
    const r = await jpost({action: "note", date: JN_DAY, text: $("jdaynote").value});
    $("jnotemsg").textContent = r.message || ""; $("jnotemsg").style.color = r.ok ? "var(--up)" : "var(--down)";
    if(r.ok){ if(JN){ JN.notes = JN.notes || {}; const v = $("jdaynote").value.trim(); if(v) JN.notes[JN_DAY] = v; else delete JN.notes[JN_DAY]; } jcalPaint(JN, JN.today); }
  }
});

// ============================================================= screener
// A screen is conditions over the index member stocks, built from fixed lists
// the server hands out; the server checks every field again before running it.
let SC = null, SC_ROWS = [];
const SC_TF = {daily: "Daily", weekly: "Weekly", monthly: "Monthly"};
const scInd = name => ((SC && SC.indicators) || []).find(x => x.name === name) || {label: name, params: []};
function scDefault(name, rhs){
  const params = {};
  scInd(name).params.forEach(p => { params[p.key] = p.default; });
  const o = {type: "indicator", name, tf: "daily", params, offset: 0};
  if(rhs){ o.mult = 1; o.add = 0; }
  return o;
}
async function scFetch(){
  if(SC && !SC.note) return;
  try{ SC = await (await fetch("/api/customscreen", {cache: "no-store"})).json(); }
  catch(e){ SC = {note: "The screener could not be loaded just now."}; }
  if(SC.note){ $("scconds").innerHTML = `<p class="jmuted">${esc(SC.note)}</p>`; return; }
  scPickPaint(); scLoad(SC.presets[0], false);
}
function scPickPaint(){
  $("scpick").innerHTML = `<optgroup label="Presets">` + SC.presets.map((s, i) => `<option value="p${i}">${esc(s.name)}</option>`).join("") + `</optgroup>`
    + (SC.saved.length ? `<optgroup label="Your saved screens">` + SC.saved.map((s, i) => `<option value="s${i}">${esc(s.name)}</option>`).join("") + `</optgroup>` : "");
}
function scLoad(s, isSaved){
  SC_ROWS = JSON.parse(JSON.stringify(s.conditions));
  $("scname").value = isSaved ? s.name : "";
  $("scname").placeholder = isSaved ? "Name this screen" : `${s.name} - name it to save your own`;
  $("scdel").style.display = isSaved ? "" : "none";
  $("scdel").dataset.name = isSaved ? s.name : "";
  scRowsPaint();
}
function scOperand(o, i, side){
  const tf = `<select data-f="${side}.tf" data-i="${i}" aria-label="Timeframe">` + SC.timeframes.map(t => `<option value="${t}"${o.tf === t ? " selected" : ""}>${SC_TF[t]}</option>`).join("") + `</select>`;
  const nm = `<select data-f="${side}.name" data-i="${i}" aria-label="Indicator">` + SC.indicators.map(x => `<option value="${x.name}"${o.name === x.name ? " selected" : ""}>${esc(x.label)}</option>`).join("") + `</select>`;
  const ps = scInd(o.name).params.map(p => `<input class="num" type="number" step="any" min="${p.lo}" max="${p.hi}" title="${esc(p.key)}" aria-label="${esc(p.key)}" data-f="${side}.params.${p.key}" data-i="${i}" value="${o.params[p.key] ?? p.default}">`).join("");
  const off = `<span class="sep">bars ago</span><input class="num" type="number" min="0" max="${SC.max_offset}" aria-label="Bars ago" data-f="${side}.offset" data-i="${i}" value="${o.offset || 0}">`;
  const extra = side === "rhs" ? `<span class="sep">&times;</span><input class="num" type="number" step="any" aria-label="Multiplier" data-f="rhs.mult" data-i="${i}" value="${o.mult ?? 1}"><span class="sep">+</span><input class="num" type="number" step="any" aria-label="Added amount" data-f="rhs.add" data-i="${i}" value="${o.add ?? 0}">` : "";
  return tf + nm + (ps ? `<span class="sep">(</span>${ps}<span class="sep">)</span>` : "") + off + extra;
}
function scRowsPaint(){
  $("scconds").innerHTML = SC_ROWS.length ? SC_ROWS.map((c, i) => {
    const isVal = c.rhs.type === "value";
    return `<div class="sccond">${scOperand(c.lhs, i, "lhs")}`
      + `<select class="op" data-f="op" data-i="${i}" aria-label="Comparison">` + SC.operators.map(o => `<option${c.op === o ? " selected" : ""}>${o}</option>`).join("") + `</select>`
      + `<select data-f="rhs.type" data-i="${i}" aria-label="Compare with"><option value="value"${isVal ? " selected" : ""}>a number</option><option value="indicator"${isVal ? "" : " selected"}>an indicator</option></select>`
      + (isVal ? `<input class="num" type="number" step="any" aria-label="Number" data-f="rhs.value" data-i="${i}" value="${c.rhs.value}">` : scOperand(c.rhs, i, "rhs"))
      + `<button class="lbtn scx" type="button" data-scx="${i}" aria-label="Remove this condition">&times;</button></div>`;
  }).join("") : `<p class="jmuted">No conditions yet - add one.</p>`;
  $("scadd").disabled = SC_ROWS.length >= SC.max_conditions;
}
function scText(o){
  if(o.type === "value") return num(o.value, 2);
  const m = scInd(o.name), ps = m.params.map(p => o.params[p.key]).join(",");
  let t = (o.tf !== "daily" ? SC_TF[o.tf].toLowerCase() + " " : "") + m.label + (ps ? `(${ps})` : "");
  if(o.offset) t += ` ${o.offset} bar${o.offset === 1 ? "" : "s"} ago`;
  if(o.mult != null && Number(o.mult) !== 1) t += ` × ${o.mult}`;
  if(o.add) t += ` ${o.add > 0 ? "+" : "−"} ${Math.abs(o.add)}`;
  return t;
}
async function scPost(fields){
  try{
    const r = await fetch("/api/customscreen", {method: "POST", cache: "no-store",
      headers: {"Content-Type": "application/x-www-form-urlencoded"}, body: new URLSearchParams(fields)});
    return await r.json();
  }catch(e){ return {ok: false, message: "That could not be sent."}; }
}
function scMsg(text, ok){ $("scmsg").textContent = text || ""; $("scmsg").style.color = ok ? "var(--up)" : "var(--down)"; }
function scStrategy(){
  const typed = $("scname").value.trim();
  return {name: typed || $("scname").placeholder.replace(/ - name it to save your own$/, ""), conditions: SC_ROWS};
}
// Volumes run to lakhs; two decimals on them are noise.
const scNum = v => v == null ? "\u2014" : num(v, Math.abs(v) >= 1000 ? 0 : 2);
function scResults(r, at){
  const st = r.strategy, rows = r.matches;
  $("screshead").textContent = `${st.name} · ${rows.length} of ${r.checked} stocks match · ${at} IST`;
  const heads = st.conditions.map(c => `<th title="${esc(scText(c.lhs) + " " + c.op + " " + scText(c.rhs))}">${esc(scText(c.lhs))} ${esc(c.op)} ${esc(scText(c.rhs))}</th>`).join("");
  $("scres").innerHTML = rows.length
    ? `<thead><tr><th>Stock</th><th>Index</th><th>Sector</th><th>Close</th><th>Day</th>${heads}</tr></thead><tbody>`
      + rows.map(m => `<tr><td class="sym">${esc(m.sym)}</td><td>${esc((m.indices || []).join(", "))}</td><td>${esc(m.sector || "")}</td>`
        + `<td>${num(m.close, 2)}</td><td style="color:${jcol(m.pct || 0)}">${m.pct == null ? "—" : (m.pct > 0 ? "+" : "") + m.pct.toFixed(2) + "%"}</td>`
        + m.values.map(v => `<td class="scv"><b>${scNum(v.lhs)}</b> vs ${scNum(v.rhs)}</td>`).join("") + `</tr>`).join("") + `</tbody>`
    : `<tbody><tr><td class="jmuted" style="text-align:left">No stock matches every condition right now.</td></tr></tbody>`;
  const nh = (r.not_enough_history || []).length;
  if(nh) $("scmsg").textContent += ` ${nh} had too little history for a condition and were left out.`;
}
document.addEventListener("change", e => {
  const el = e.target.closest("#scconds [data-f]");
  if(!el) return;
  const c = SC_ROWS[Number(el.dataset.i)], path = el.dataset.f.split(".");
  if(path[0] === "op"){ c.op = el.value; return; }
  if(path[0] === "rhs" && path[1] === "type"){ c.rhs = el.value === "value" ? {type: "value", value: 0} : scDefault("close", true); scRowsPaint(); return; }
  const side = c[path[0]];
  if(path[1] === "name"){
    const fresh = scDefault(el.value, path[0] === "rhs");
    fresh.tf = side.tf; fresh.offset = side.offset;
    if(path[0] === "rhs"){ fresh.mult = side.mult ?? 1; fresh.add = side.add ?? 0; }
    c[path[0]] = fresh; scRowsPaint(); return;
  }
  if(path[1] === "params"){ side.params[path[2]] = Number(el.value); return; }
  side[path[1]] = path[1] === "tf" ? el.value : Number(el.value);
});
document.addEventListener("click", async e => {
  if(!e.target.closest('[data-pane="screener"]') || !SC || SC.note) return;
  if(e.target.closest("#scload")){
    const v = $("scpick").value, list = v[0] === "p" ? SC.presets : SC.saved, s = list[Number(v.slice(1))];
    if(s){ scLoad(s, v[0] === "s"); scMsg(""); }
    return;
  }
  if(e.target.closest("#scadd")){
    SC_ROWS.push({lhs: scDefault("rsi", false), op: ">", rhs: {type: "value", value: 50}});
    scRowsPaint(); return;
  }
  const x = e.target.closest("[data-scx]");
  if(x){ SC_ROWS.splice(Number(x.dataset.scx), 1); scRowsPaint(); return; }
  if(e.target.closest("#scrun")){
    const b = $("scrun"); b.disabled = true; scMsg("Running over the member stocks…", true);
    const r = await scPost({action: "run", strategy: JSON.stringify(scStrategy())});
    b.disabled = false; scMsg(r.message, r.ok);
    if(r.ok) scResults(r.result, r.at);
    return;
  }
  if(e.target.closest("#scsave")){
    if(!$("scname").value.trim()){ scMsg("Give the screen a name first.", false); $("scname").focus(); return; }
    const r = await scPost({action: "save", strategy: JSON.stringify(scStrategy())});
    scMsg(r.message, r.ok);
    if(r.ok){ SC.saved = r.saved; scPickPaint(); const i = SC.saved.findIndex(s => s.name === r.name);
      if(i >= 0){ $("scpick").value = "s" + i; scLoad(SC.saved[i], true); scMsg(r.message, true); } }
    return;
  }
  if(e.target.closest("#scdel")){
    const name = $("scdel").dataset.name;
    if(!name || !confirm(`Delete the saved screen “${name}”?`)) return;
    const r = await scPost({action: "delete", name});
    scMsg(r.message, r.ok);
    if(r.ok){ SC.saved = r.saved; scPickPaint(); scLoad(SC.presets[0], false); scMsg(r.message, true); }
  }
});

// --------------------------------------------------------- risk & reward
// How the trade on screen actually pays: what the stop costs, what each target
// makes, how many times the risk that is, and the win rate it needs to break
// even - in rupees after Zerodha's charges when there is a live premium, in
// index points when there is not. The open ticket's frozen levels when one is
// running, the live signal's otherwise.
function rrBox(r, tk){
  const el = $("rr");
  if(!el) return;
  const open = !!(tk && tk.open);
  const live = !open && !!r && !!r.bias && r.bias !== "NEUTRAL";
  if(!open && !live){ el.innerHTML = ""; return; }
  let prem, entry, tg, stop, lotSize, lots, exitAt, odds, ch;
  if(open){
    prem = tk.tracked_on === "premium";
    entry = tk.entry; tg = tk.targets || []; stop = tk.stop;
    lotSize = tk.lot_size; lots = tk.lots || 1; exitAt = tk.exit_at;
    odds = tk.odds || {}; ch = tk.charges || null;
  } else {
    prem = r.ltp != null && r.premium_stop != null && (r.premium_targets || []).some(v => v != null);
    entry = prem ? r.ltp : r.spot;
    tg = (prem ? r.premium_targets : r.targets) || [];
    stop = prem ? r.premium_stop : r.stop;
    lotSize = r.lot_size; lots = LOTS; exitAt = r.exit_at;
    odds = r.odds || {}; ch = r.charges || null;
  }
  exitAt = String(exitAt || "T2").toUpperCase();
  const risk = (entry == null || stop == null) ? 0 : Math.abs(entry - stop);
  if(!(risk > 0)){ el.innerHTML = ""; return; }

  const dp = prem ? 2 : 0, pts = prem ? "" : " pts";
  const unit = (lotSize || 1) > 1 ? "lot" : "contract";
  const size = `${lots} ${unit}${lots !== 1 ? "s" : ""}`;
  const qty = (prem && lotSize) ? lotSize * lots : 0;          // money only on the premium
  const cost = key => (ch && ch.per_lot && ch.per_lot[key] != null) ? ch.flat + ch.per_lot[key] * lots : 0;
  const loss = qty ? risk * qty + cost("stop") : null;
  const rows = [["T1", tg[0]], ["T2", tg[1]], ["T3", tg[2]]].filter(([, v]) => v != null).map(([k, v]) => {
    const move = Math.abs(v - entry), R = move / risk;
    const gain = qty ? move * qty - cost(k.toLowerCase()) : null;
    const be = qty ? (gain > 0 ? loss / (loss + gain) * 100 : null) : 100 / (1 + R);
    return {k, v, move, R, gain, be, od: odds[k.toLowerCase()]};
  });
  const pc = v => v == null ? "" : `${v}%`;
  const lbl = k => k === exitAt ? `${k} · exit` : k === "T3" ? "T3 · room check" : k;
  // Which rungs the stop can trail up to on its way to the exit - the
  // staircase trailing stop (tickets.py's _check_price, 22 Sep 2026). None
  // for a T1 exit: there is no rung before it to trail through.
  const exitIdxRR = {T1: 0, T2: 1, T3: 2}[exitAt] ?? 1;
  const beforeExitRR = ["T1", "T2", "T3"].slice(0, exitIdxRR);
  const waypoints = rows.filter(rw => beforeExitRR.includes(rw.k));

  const head = `<thead><tr><th>Level</th><th>Price</th><th>From entry</th><th>× risk</th>`
    + (qty ? `<th>${esc(size)}${ch ? ", after charges" : ", before fees"}</th>` : "")
    + `<th>Break-even win rate</th><th>Chance</th></tr></thead>`;
  const body = rows.map(x => `<tr${x.k === exitAt ? ' class="exit"' : ""}><td class="sym">${lbl(x.k)}</td>`
      + `<td>${num(x.v, dp)}</td><td style="color:var(--up)">+${num(x.move, dp)}${pts}</td>`
      + `<td>${x.R.toFixed(2)}R</td>`
      + (qty ? `<td style="color:${x.gain > 0 ? "var(--up)" : "var(--down)"}">${money(x.gain)}</td>` : "")
      + `<td>${x.be == null ? "never - charges exceed it" : x.be.toFixed(0) + "%"}</td>`
      + `<td>${pc(x.od)}</td></tr>`).join("")
    + `<tr><td class="sym">Stop</td><td>${num(stop, dp)}</td>`
    + `<td style="color:var(--down)">&minus;${num(risk, dp)}${pts}</td><td>&minus;1.00R</td>`
    + (qty ? `<td style="color:var(--down)">${money(-loss)}</td>` : "")
    + `<td>&mdash;</td><td>${pc(odds.stop)}</td></tr>`;

  const x = rows.find(v => v.k === exitAt);
  const who = open ? "This ticket" : "This trade";
  let sum = "";
  if(x && qty && !(x.gain > 0)){
    sum = `${who} exits at <b>${x.k}</b>, but after charges the move from ${num(entry, dp)} to `
        + `${num(x.v, dp)} does not pay for itself at ${esc(size)}: it loses <b>${money(x.gain, false)}</b> even when it works.`;
  } else if(x){
    const ratio = qty ? x.gain / loss : x.R;
    const riskTxt = qty ? money(loss, false) : num(risk, dp) + pts;
    const gainTxt = qty ? money(x.gain, false) : num(x.move, dp) + pts;
    sum = `${who} exits at <b>${x.k}</b>. You risk <b>${riskTxt}</b> - from ${num(entry, dp)} down to the stop at `
        + `${num(stop, dp)}${ch ? ", charges included" : ""} - to make <b>${gainTxt}</b> at ${num(x.v, dp)}. `
        + `That is <b>${ratio.toFixed(2)} to 1</b>: each loss takes ${(1 / ratio).toFixed(2)} wins to earn back, `
        + `so it comes out ahead only if it wins more than <b>${x.be.toFixed(0)}%</b> of the time.`;
    if(waypoints.length && (open ? tk.be_at_t1 : r.be_at_t1)){
      sum += ` That risk is the worst case, though: reach <b>T1</b> first and the stop moves to the entry price, `
           + `so a reversal after that closes at about break-even - not all the way to ${num(stop, dp)}`
           + ((open ? tk.t1_at_t2 : r.t1_at_t2) ? `; reach <b>T2</b> and it moves up to T1.` : `.`);
    } else if(waypoints.length){
      sum += ` That risk is the worst case, though: reach <b>${esc(waypoints.map(rw => rw.k).join(" or "))}</b> `
           + `first and the stop moves up to it, so a reversal after that costs back only to there - `
           + `not all the way to ${num(stop, dp)}.`;
    }
    if(x.od != null && odds.stop != null){
      sum += ` The model gives ${x.k} a ${x.od}% chance of being reached ${esc(odds.horizon || "")} and the stop ${odds.stop}%. `
           + `Those overlap - a trade can touch both - so set them loosely against the ${x.be.toFixed(0)}% it needs; they are not a win rate.`;
    }
  }
  const notes = [];
  if(!prem) notes.push("In index points - there is no live option price for this strike, so no rupee figures.");
  else if(ch) notes.push(`After Zerodha's charges at ${esc(size)}: brokerage of ₹20 an order, STT on the sell side, `
                       + `exchange, SEBI and stamp charges, and GST. Slippage is not included - a wide spread costs more.`);
  else if(CCY === "USD") notes.push("Delta Exchange's trading fees are not included.");
  else notes.push("Charges could not be worked out, so these are before costs.");
  notes.push(`"× risk" is how far each level is from entry compared with the stop - not what the exit pays. Two `
           + `different checks decide whether a trade is issued at all: the Reward : risk tile is how far the `
           + `market has room to run against the stop; the Ticket gate tile is room to run all the way to T3 `
           + `against the stop, held to a higher bar.`);

  // The paragraph's numbers as figures (16 Oct 2026: "they are lot of text ... replace those with something that looks
  // good"); the sentences themselves fold under "What these numbers mean". A trade that cannot pay for itself is said
  // in the open, never folded away.
  let figs = "", warn = "";
  if(x && qty && !(x.gain > 0)) warn = `<div class="rrwarn">${sum}</div>`;
  else if(x){
    const ratio = qty ? x.gain / loss : x.R;
    const f = (l, v, c) => `<div><span>${l}</span><b${c ? ` style="color:${c}"` : ""}>${v}</b></div>`;
    figs = `<div class="rrfig">`
      + f("You risk", qty ? money(loss, false) : num(risk, dp) + pts, "var(--down)")
      + f(`To make at ${x.k}`, qty ? money(x.gain, false) : num(x.move, dp) + pts, "var(--up)")
      + f("Reward : risk", ratio.toFixed(2) + " : 1")
      + f("Wins needed", "over " + x.be.toFixed(0) + "%")
      + (x.od != null && odds.stop != null ? f(`Chance ${x.k} / stop`, `${x.od}% / ${odds.stop}%`) : "")
      + `</div>`;
    // the same two figures as bars on one scale (the redesign): how much bigger the reward is than the risk, at a glance
    const rk = qty ? loss : risk, gn = qty ? x.gain : x.move;
    if(rk > 0 && gn > 0){
      const mx = Math.max(rk, gn), bar = (l, v, c, t) => `<div class="rrb"><span>${l}</span><i><u style="width:${(v / mx * 100).toFixed(1)}%;`
        + `background:${c}"></u></i><b>${t}</b></div>`;
      figs += `<div class="rrbars">` + bar("Risk", rk, "var(--down)", qty ? money(loss, false) : num(risk, dp) + pts)
        + bar(`Reward at ${x.k}`, gn, "var(--up)", qty ? money(x.gain, false) : num(x.move, dp) + pts) + `</div>`;
    }
  }
  el.innerHTML = `<p class="eyebrow" role="heading" aria-level="2">Risk and reward on this ${open ? "ticket" : "trade"}</p>`
    + warn + figs
    + `<div class="scrwrap"><table class="scr rrtbl">${head}<tbody>${body}</tbody></table></div>`
    + `<details class="about"><summary>What these numbers mean</summary>`
    + (sum && !warn ? `<div class="rrsum">${sum}</div>` : "")
    + `<div class="gnote">${notes.join(" ")}</div></details>`;
}

$("lb-index").onclick   = () => { LMODE="index";   if(LAST) render(LAST); };
$("lb-premium").onclick = () => { LMODE="premium"; if(LAST) render(LAST); };
$("lots").onchange = async e => {
  // The lots a ticket is issued for are frozen with it, so the number has to
  // be known on the server before the next one fires, not only in this tab.
  // Shown at once, but the server has the last word: what it settles on (it
  // snaps to the market's own choices) is what stays, and a change it did not
  // take is put back and said out loud - it used to be swallowed, leaving a
  // selector that promised a size no order would use.
  const sel = e.target, before = LOTS;
  LOTS = parseFloat(sel.value) || 1;
  LOTS_HOLD = Date.now() + 5000;
  if(LAST) render(LAST);
  sel.disabled = true;
  try{
    const ses = await saveLots(CUR, LOTS);
    LOTS = lotsOf(ses, CUR);
    LOTS_SYNCED = true;
    if(LAST) render(LAST);
  }catch(err){
    const was = LAST && lotsOf(LAST.session, CUR);
    LOTS = was != null ? was : before;
    LOTS_HOLD = 0;
    if(LAST) render(LAST);
    alert(`The lot size could not be saved on the server (are you still signed in?). It is still ${LOTS}.`);
  }finally{ sel.disabled = false; }
};

$("tclear").onclick = () => {
  const held = liveHeld(LAST, CUR);
  if(!confirm(held
      ? `Clear this ticket AND SELL YOUR REAL POSITION?\n\n${held.filled_qty} ${held.tradingsymbol} is held at `
        + "Zerodha. Its stop-loss order is cancelled and the position is sold now with a limit order "
        + "a little below the market, repriced until it fills."
      : "Clear this ticket?\n\nIt is marked closed and written to your "
        + "trade log at the current price — nothing is cancelled with your "
        + "broker, because nothing was ever placed there.")) return;
  fetch("/api/ticket", {method:"POST",
    headers:{"Content-Type":"application/x-www-form-urlencoded"},
    body:new URLSearchParams({action:"clear", index:CUR})})
    .then(() => tick()).catch(()=>{});
};

// ----------------------------------------------------------- live orders
// Real Zerodha orders, per index. The button is the only way on; the server
// refuses it without today's Zerodha login (the tool runs all session by itself).
const LIVE_ACTIVE = ["placing", "entering", "open", "exiting", "attention"];

function liveHeld(s, k){
  const L = s && s.live;
  return L ? (L.positions || []).find(p => p.index === k && LIVE_ACTIVE.includes(p.state)) || null : null;
}

// One wording for both live-status lines (the Signal card and the AI tab). Both
// venues rest a stop-loss order at the exchange now: Zerodha's since 17 Sep 2026,
// Delta Exchange's since 24 Sep 2026. On Delta it can be missing - Delta may refuse it, or it
// was cancelled - and then the tool watches the mark itself, which only works while the
// server is running: the position says which (p.stop_at_venue), so the line never claims a
// protection that is not there (the Zerodha sentence was once shown for Bitcoin, 20 Sep 2026).
function liveStateText(p, onDelta){
  const sym = p.tradingsymbol || "the contract";
  const where = onDelta ? "Delta" : "Zerodha";
  return ({
    placing: `Live: checking whether the buy reached ${where}`,
    entering: `Live: buying ${p.qty || ""} ${sym}`,
    open: `Live: holding ${p.filled_qty} ${sym} bought at ${p.avg_price} · ` + (!onDelta
      ? `stop-loss order at Zerodha, trigger ${p.stop_trigger}`
      : p.stop_at_venue
        ? `stop-loss order at Delta, trigger ${p.stop_trigger} on Delta's mark`
        : `stop ${p.stop_trigger} is NOT at Delta - this tool watches the mark, so it only works while the server is running`),
    exiting: `Live: selling ${sym} - ${p.exit_reason || ""}`,
    attention: `Live: ${sym} MAY STILL BE HELD - check ${onDelta ? "Delta" : "Kite"} now`,
    closed: `Live: ${sym} closed` + (p.exit_price ? ` at ${p.exit_price}` : ""),
    failed: "Live: no position",
  })[p.state] || "";
}

// The Dashboard's two bulk buttons: turn live orders on for every index and
// every kind of ticket on this market at once, or clear every open position
// on it at once. Shown only when live orders exist for this account at all
// (the same test liveBox() uses) - the button label reflects the RULE-ticket
// state across every index (always fresh on every poll), even though a click
// switches the AI desk's tickets too; AI state lives in a separate fetch
// (aiFetch()) that is not always loaded, so it is not what decides the label.
function dashBulkBox(s){
  const L = s && s.live, lv = $("dashlive"), ca = $("dashclearall");
  if(!lv || !ca) return;
  const idxs = Object.keys((L && L.enabled) || {});
  if(!L || !idxs.length){
    lv.hidden = true; ca.hidden = true; return;
  }
  lv.hidden = false; ca.hidden = false;
  const allOn = idxs.every(k => L.enabled[k]);
  lv.classList.toggle("on", allOn);
  lv.setAttribute("aria-pressed", String(allOn));
  lv.textContent = "Live trades: " + (allOn ? "ALL ON" : "turn all on");
  lv.dataset.on = allOn ? "1" : "0";
}

// Exness (Bitcoin and gold since 3 Oct 2026): live orders go to ONE of the user's own Exness
// accounts, chosen every time they are switched on - DEMO or REAL (the user's ask, 3 Oct 2026).
// What the tick-by-tick test says, shown before anything is switched on (cfd_tick_study.py).
const EXNESS_EDGE_NOTE = "Tested on 3 years of Exness's real tick history, after the spread and the overnight "
  + "swap: GOLD made money in both test periods with these exits; BITCOIN did not - it lost money in the "
  + "first two years. A backtest is not a promise either way.";
function exnessAccounts(){
  return (((LAST && LAST.broker) || {}).accounts || []).filter(a => !a.shared);
}
function exnessPick(title){
  return new Promise(resolve => {
    const accts = exnessAccounts();
    if(!accts.length){
      if(confirm("Connect your Exness account first - live orders go through your own account.\n\n"
                 + "Open the Exness page now?")) location.href = "/connect-exness";
      return resolve(null);
    }
    const wrap = document.createElement("div");
    wrap.className = "xpick";
    wrap.setAttribute("role", "dialog");
    wrap.innerHTML = `<div class="xpick-box"><h3>${esc(title)}</h3><p>Which Exness account takes the orders?</p>`
      + accts.map((a, n) => `<button type="button" class="lbtn xpick-a" data-n="${n}"${a.investor || !a.ok ? " disabled" : ""}>`
          + `<b>${esc((a.kind || "?").toUpperCase())}</b> <span>${esc(a.server || "")}</span><br>`
          + (a.ok ? `<small>Balance <b>$${num(a.balance || 0, 2)}</b> &nbsp; Free margin <b>$${num(a.freeMargin || 0, 2)}</b></small>`
                  : `<small>${esc(a.detail || "not reachable")}</small>`)
          + (a.investor ? `<br><small>read-only password, cannot trade</small>` : "") + `</button>`).join("")
      + `<button type="button" class="lbtn xpick-c">Cancel</button></div>`;
    document.body.appendChild(wrap);
    const done = v => { wrap.remove(); resolve(v); };
    wrap.querySelector(".xpick-c").onclick = () => done(null);
    wrap.addEventListener("click", e => { if(e.target === wrap) done(null); });
    wrap.querySelectorAll(".xpick-a").forEach(b => b.onclick = () => done(accts[+b.dataset.n]));
  });
}
async function exnessLive(index, source, btn, enabledNow){
  const on = !enabledNow;
  const body = {index, on: on ? "1" : "0", source};
  const what = index === "ALL" ? "Bitcoin and gold, every kind of ticket"
             : source === "ai" ? `the AI desk's ${index} trades` : index;
  if(on){
    const a = await exnessPick(`Live orders on Exness - ${what}`);
    if(!a) return;
    const real = a.kind !== "demo";
    if(!confirm(`Place ${real ? "REAL-MONEY" : "DEMO"} orders on your Exness ${(a.kind || "").toUpperCase()} account `
        + `(${a.server || ""}) for ${what}?\n\n`
        + "Every ticket is bought or sold at Exness at its own lots (1 lot = 1 BTC, or 100 oz of gold), with the "
        + "ticket's stop-loss and target set AT EXNESS - they hold even if this server is down. The stop moves at "
        + "Exness as the ticket's stop trails, and the position closes when the ticket closes.\n\n"
        + EXNESS_EDGE_NOTE + "\n\n"
        + (real ? "This is real money. Past results do not predict future ones. This is your decision."
                : "A demo account trades virtual money."))) return;
    if(real && !confirm("Second check: REAL money on your Exness account. Continue?")) return;
    body.account = a.id;
    if(real) body.confirm_real = "1";
  } else if(!confirm(`Stop placing live Exness orders for ${what}?\n\nA position already open keeps its stop `
      + "and target at Exness and is still closed with its ticket.")) return;
  if(btn) btn.disabled = true;
  try{
    const r = await fetch("/api/live", {method: "POST", cache: "no-store",
      headers: {"Content-Type": "application/x-www-form-urlencoded"}, body: new URLSearchParams(body)});
    const j = await r.json();
    if(!j.ok){ alert(j.message || "That could not be changed."); if(j.connect_url) location.href = j.connect_url; }
    else if(LAST && j.live){ liveRevision++; LAST.live = j.live; render(LAST); }
    if(source === "ai" && typeof aiFetch === "function") aiFetch();
  }catch(e){ alert("Could not reach this tool's own server."); }
  finally{ if(btn) btn.disabled = false; }
}
// An open ticket's figures (the Signal card and the AI desk's tickets): the headline figures large on one line, the
// rest as label / value rows. Each is [label, text, colour?]; every label and text is escaped here.
function posPanel(head, rows){
  const cell = ([l, v, c]) => `<div><span>${esc(l)}</span><b${c ? ` style="color:${c}"` : ""}>${esc(v)}</b></div>`;
  return `<div class="psum">${head.map(cell).join("")}</div><div class="pdet">${rows.map(cell).join("")}</div>`;
}
// An OPEN live position as a few labelled rows, not a sentence (the user, 7 Oct 2026: "check the whole tool for
// messy numbers ... show it in a good way"); every other state stays the one sentence liveStateText /
// exnessStateText give, escaped. Used under the Signal card's live switch and on the AI tab.
function liveStatusHTML(p, venue, text){
  if(!p || p.state !== "open") return text ? `<div>${esc(text)}</div>` : "";
  const onDelta = (venue || "").indexOf("Delta") === 0, ex = venue === "Exness";
  const v = x => x == null || x === "" ? "—" : isNaN(Number(x)) ? String(x)
                : Number(x).toLocaleString("en-IN", {maximumFractionDigits: 3});
  const rows = ex
    ? [["Position", `${p.side || ""} ${p.qty || ""} ${p.symbol || ""} · ${(p.kind || "").toUpperCase()}`],
       ["Filled at", v(p.avg_price)], ["Stop at Exness", v(p.sl)], ["Target at Exness", v(p.tp)]]
      .concat(p.profit != null ? [["Exness P&L", money(p.profit)]] : [])
    : [["Holding", `${v(p.filled_qty)} ${p.tradingsymbol || ""}`], ["Bought at", v(p.avg_price)],
       [onDelta ? (p.stop_at_venue ? "Stop at Delta (mark)" : "Stop - NOT at Delta") : "Stop at Zerodha", `trigger ${v(p.stop_trigger)}`]];
  return `<table class="ntab kv"><tbody>`
    + rows.map(([l, x]) => `<tr><td>${esc(l)}</td><td class="r"><b>${esc(x)}</b></td></tr>`).join("") + `</tbody></table>`
    + (onDelta && !p.stop_at_venue ? `<div>This tool watches the mark itself, so the stop only works while the server is running.</div>` : "");
}
function exnessStateText(p){
  const k = (p.kind || "").toUpperCase(), what = `${p.side || ""} ${p.qty || ""} ${p.symbol || ""}`;
  return ({
    open: `Live (${k}): ${what} at ${p.avg_price != null ? p.avg_price : "?"} · stop ${p.sl != null ? p.sl : "—"} `
          + `and target ${p.tp != null ? p.tp : "—"} held at Exness` + (p.profit != null ? ` · Exness P&L ${money(p.profit)}` : ""),
    closed: `Live (${k}): ${what} closed` + (p.exit_price ? ` at ${p.exit_price}` : "")
            + (p.gross_pnl != null ? ` · ${money(p.gross_pnl)}` : ""),
    attention: `Live (${k}): ${p.symbol || "the position"} MAY STILL BE OPEN - check Exness now`,
    failed: `Live (${k}): not placed` + (p.error ? ` - ${p.error}` : ""),
  })[p.state] || "";
}

function liveBox(s){
  const L = s && s.live, b = $("tlive"), st = $("tlivestat");
  if(!b || !st) return;
  if(!L || !CUR || !(CUR in (L.enabled || {}))){
    b.style.display = "none"; st.style.display = "none"; return;
  }
  const on = !!L.enabled[CUR];
  b.style.display = "";
  b.classList.toggle("on", on);
  b.setAttribute("aria-pressed", String(on));
  b.textContent = "Live orders: " + (on ? "ON" : "off");
  b.style.marginLeft = ($("tclear").style.display === "none" && $("tskip").style.display === "none") ? "auto" : "";
  const p = (L.positions || []).find(x => x.index === CUR);
  const note = (L.notes || []).find(n => n.index === CUR);
  const txt = p ? (L.venue === "Exness" ? exnessStateText(p) : liveStateText(p, (L.venue || "").indexOf("Delta") === 0)) : "";
  const html = liveStatusHTML(p, L.venue, txt) + (note ? `<div class="lnote">${esc(note.at)} &middot; ${esc(note.text)}</div>` : "");
  st.innerHTML = html;
  st.style.display = html ? "" : "none";
  st.classList.toggle("err", !!((note && note.level === "error") || (p && p.state === "attention")));
}

// One index's live orders switched on or off, with the same questions wherever it is asked from - the Signal card's
// button and the Trade settings dropdown (the user, 20 Oct 2026: "in the trade setting tab only where it shows live
// order can we add add drop down over there to turn on it will be easy"). `ctl` is disabled while it runs.
async function setLive(index, on, ctl){
  const L = LAST && LAST.live;
  if(!L || !index) return;
  if(LAST.venue === "exness") return exnessLive(index, "rule", ctl, !on);
  const btc = index === "BTC";
  if(on && btc && !confirm(`Place REAL orders on Bitcoin at Delta Exchange India?\n\n`
      + "From now on every ticket on Bitcoin is also bought on Delta with your money: the ticket's own "
      + "contract and number of contracts, as a limit order a little above the mark.\n\n"
      + "THE STOP ORDER GOES TO DELTA. The moment the buy fills, a reduce-only stop order is sent to Delta at "
      + "the ticket's stop (triggered on Delta's mark) and moved up at Delta when the ticket's stop trails up. "
      + "This is new and has not yet been seen working on a real Delta account: watch the first trade under "
      + "Orders > Stop Orders on Delta. If Delta refuses it the screen says so, and then only this tool watches "
      + "the stop - which works only while this server is running. The tool also sells at the target, when you "
      + "clear the ticket, and 30 minutes before the contract settles (17:30 IST).\n\n"
      + "Delta refuses orders until this server's IP is whitelisted on your API key.\n\n"
      + "Past results do not predict future ones. This is your decision.")) return;
  if(on && !btc && !confirm(`Place REAL orders on ${index}?\n\n`
      + "From now on every ticket on this index is also bought at Zerodha with your money: the "
      + "ticket's own contract and lots, as a limit order a little above the price. The moment it "
      + "fills, a stop-loss order goes to Zerodha at the ticket's stop. The tool sells at T2, when you "
      + "clear the ticket, and at 15:20 at the latest - intraday only. No new live entry after 15:10.\n\n"
      + "Zerodha rejects these orders until this connection's static IP is registered on "
      + "developers.kite.trade.\n\nPast results do not predict future ones. This is your decision.")) return;
  if(!on && !confirm(`Stop placing live orders on ${index}?\n\nA position already open is still managed to its exit.`)) return;
  if(ctl) ctl.disabled = true;
  try{
    const r = await fetch("/api/live", {method: "POST", cache: "no-store",
      headers: {"Content-Type": "application/x-www-form-urlencoded"},
      body: new URLSearchParams({index, on: on ? "1" : "0"})});
    const j = await r.json();
    if(!j.ok) alert(j.message || "That could not be changed.");
    else if(LAST && j.live){ liveRevision++; LAST.live = j.live; render(LAST); }
  }catch(e){
    alert("Could not reach this tool's own server.");
  }finally{
    if(ctl) ctl.disabled = false;
  }
}

$("tlive").onclick = () => {
  const L = LAST && LAST.live;
  if(!L || !CUR) return;
  return setLive(CUR, !(L.enabled || {})[CUR], $("tlive"));
};

// -------------------------------------------------- dashboard bulk actions
// The user, 29 Sep 2026: "add two button where i can turn on live trades for
// all the market with one button and other with clear all positions" - then,
// on being asked: "indian and crytp is separate". Both buttons act only on
// the CURRENT market (whichever the switch-market control has selected) -
// there is no single click that reaches across nse_index and crypto, because
// switching markets is already how this tool keeps the two apart everywhere
// else. Every index AND every kind of ticket (rule, AI desk) on that one
// market, at once.
$("dashlive").onclick = async () => {
  const L = LAST && LAST.live, lv = $("dashlive");
  if(!L) return;
  const idxs = Object.keys(L.enabled || {});
  if(!idxs.length) return;
  if(LAST.venue === "exness") return exnessLive("ALL", "rule", lv, lv.dataset.on === "1");
  const on = lv.dataset.on !== "1";
  const btc = idxs.includes("BTC");
  const names = idxs.join(", ");
  if(on && btc && !confirm(`Place REAL orders on Bitcoin at Delta Exchange India, for EVERY kind of ticket?\n\n`
      + "From now on every ticket on Bitcoin - the rules' own and the AI desk's - is also bought on Delta with "
      + "your money, with a stop-loss order sent to Delta and moved up as each ticket's stop trails. The tool "
      + "also sells at the target, when you clear a ticket, and 30 minutes before the contract settles.\n\n"
      + "Delta refuses orders until this server's IP is whitelisted on your API key.\n\n"
      + "Past results do not predict future ones. This is your decision.")) return;
  if(on && !btc && !confirm(`Place REAL orders at Zerodha on ${names}, for EVERY kind of ticket?\n\n`
      + "From now on every ticket on these indices - the rules' own and the AI desk's - is also bought at "
      + "Zerodha with your money, with a stop-loss order at your ticket's stop. The tool sells at target, when "
      + "you clear a ticket, and at 15:20 at the latest - intraday only.\n\n"
      + "Zerodha rejects these orders until this connection's static IP is registered on "
      + "developers.kite.trade.\n\nPast results do not predict future ones. This is your decision.")) return;
  if(!on && !confirm(`Stop placing live orders on ${names}, for every kind of ticket?\n\n`
      + "A position already open on any of them is still managed to its exit.")) return;
  lv.disabled = true;
  try{
    const r = await fetch("/api/live", {method: "POST", cache: "no-store",
      headers: {"Content-Type": "application/x-www-form-urlencoded"},
      body: new URLSearchParams({index: "ALL", on: on ? "1" : "0"})});
    const j = await r.json();
    if(!j.ok) alert(j.message || "That could not be changed.");
    else if(LAST && j.live){ liveRevision++; LAST.live = j.live; render(LAST); }
    if(typeof aiFetch === "function") aiFetch();
  }catch(e){
    alert("Could not reach this tool's own server.");
  }finally{
    lv.disabled = false;
  }
};

$("dashclearall").onclick = () => {
  if(!confirm("Clear EVERY open position on this market?\n\n"
      + "Every ticket that is OPEN right now - the rules' own and the AI desk's, on every index - is closed. "
      + "For any that is a REAL position at your broker, its stop-loss order is cancelled and it is sold now "
      + "with a limit order a little below the market, repriced until it fills, exactly like clearing one "
      + "ticket by hand. For a paper one, it is simply marked closed and written to your trade log.\n\n"
      + "This cannot be undone.")) return;
  const b = $("dashclearall"); b.disabled = true;
  fetch("/api/ticket", {method:"POST",
    headers:{"Content-Type":"application/x-www-form-urlencoded"},
    body:new URLSearchParams({action:"clear_all"})})
    .then(() => { tick(); if(typeof aiFetch === "function") aiFetch(); })
    .catch(()=>{})
    .finally(() => { b.disabled = false; });
};

$("tskip").onclick = () => {
  if($("tskip").dataset.instrument !== CUR || !LAST?.indices?.[CUR]) return;
  if(!confirm(`Skip the cooldown on ${CUR}?\n\n`
            + "Only the waiting time is lifted, once. The ticket is still issued by "
            + "the rules on the next reading - confirmed direction, room to the "
            + "targets, reward to risk, spread, one position at a time - so it "
            + "may still not come if one of those is not met.\n\n"
            + "The cooldown is there so a stop-out is not bought straight back. "
            + "A ticket issued this way is marked in your trade log.")) return;
  const b = $("tskip"); b.disabled = true;
  fetch("/api/ticket", {method:"POST",
    headers:{"Content-Type":"application/x-www-form-urlencoded"},
    body:new URLSearchParams({action:"skip_cooldown", index:CUR})})
    .then(x => x.json())
    .then(j => {
      if(j && !j.ok && j.message){ const w = $("twhy"); w.style.display = ""; w.textContent = j.message; }
      return tick();
    })
    .catch(()=>{})
    .finally(() => { b.disabled = false; });
};

// --------------------------------------------------------------- ticket
// A live signal and an issued ticket are different things, and the badge names
// the rule that is holding one rather than asserting a generic reason. The
// desktop learned this the hard way: it used to print "a ticket is issued when
// the direction changes" whichever of the five gates was actually holding,
// which is true for exactly one of them — the least common one.
// "25 Sep 2026 · Fri · 14 days left" from an ISO date. Calendar days to the
// expiry date; "expires today" on the day itself, because that is the day the
// premium behaves differently.
function expiryText(iso, short){
  if(!iso) return "";
  const d = new Date(String(iso).slice(0,10) + "T00:00:00");
  if(isNaN(d)) return "";
  // Counted in India time, where the contract expires. In the browser's own
  // zone a laptop or phone set elsewhere read "1 day left" beside an
  // "Expires today" note on the morning of expiry.
  const ist = new Date(Date.now() + 330 * 60000);
  const today = new Date(ist.getUTCFullYear(), ist.getUTCMonth(), ist.getUTCDate());
  const days = Math.round((d - today) / 86400000);
  const M = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"];
  const when = `${d.getDate()} ${M[d.getMonth()]} ${d.getFullYear()}`;
  const wd = ["Sun","Mon","Tue","Wed","Thu","Fri","Sat"][d.getDay()];
  if(short){
    // For the index cards: "15 Sep · Tue · 4d", or "15 Sep · today".
    const dm = `${d.getDate()} ${M[d.getMonth()]}`;
    return days <= 0 ? `${dm} · today` : `${dm} · ${wd} · ${days}d`;
  }
  const left = days <= 0 ? "expires today" : days === 1 ? "1 day left" : days + " days left";
  return `${when} · ${wd} · ${left}`;
}

// A ticket whose live order has filled carries the price the broker filled at as its Entry (real_entry.py), with the tool's
// own price beside it: one entry for one trade, not the tool's number here and the broker's in a status line.
const entryLabel = t => t && t.entry_real ? "Entry \u00b7 filled" : "Entry";
function entryNote(t, dp){
  return t && t.entry_real ? ` \u00b7 filled at ${t.entry_venue} for ${num(t.entry, dp)} (the tool's price was ${num(t.entry_signal, dp)})` : "";
}

function ticketBox(r, state){
  const tk = state && state.ticket, wait = state && state.wait;
  const open = !!(tk && tk.open);

  $("teyebrow").textContent = open ? "Signal ticket" : "Signal";
  const badge = $("tbadge");
  if(open){
    badge.style.display = ""; badge.className = "badge open";
    badge.textContent = "OPEN";
  } else if(wait && wait.badge && wait.code !== "neutral"){
    badge.style.display = ""; badge.className = "badge hold";
    badge.textContent = wait.badge;
  } else if(r.action && r.bias && r.bias !== "NEUTRAL"){
    badge.style.display = ""; badge.className = "badge prev";
    badge.textContent = "PREVIEW";
  } else badge.style.display = "none";

  $("tclear").style.display = open ? "" : "none";
  // An open ticket has its own row of figures (reward : risk, entry, cost, now, spot, result) right under the verdict, and
  // that row already holds Spot and Reward : risk - so the two tiles that say the same for a signal are not drawn twice.
  $("tiles").style.display = open ? "none" : "";
  // Offered only while a cooldown is what is holding the ticket - not for a
  // missing room, a spread or the daily brake, which it could not lift anyway.
  const cooling = !open && !!wait && (wait.code === "reentry_cooldown" || wait.code === "ticket_gap");
  $("tskip").style.display = cooling ? "" : "none";
  if(cooling) $("tskip").dataset.instrument = CUR;
  else delete $("tskip").dataset.instrument;

  const c = $("tcontract");
  if(open){
    // One line (16 Oct 2026: "they are lot of text"): the contract, what it is tracked on and when it was issued. The expiry
    // is in the chip beside the verdict, so it is not said twice; "levels frozen at entry" is the line's tooltip.
    c.style.display = "";
    c.title = "The ticket's levels were frozen when it was issued.";
    c.innerHTML = `<b>${esc(contractName(tk.index, String(tk.strike), tk.option_type, tk.cfd))}</b>`
      + (tk.far_expiry ? ` <small class="sub">· far expiry, paper only</small>` : "")
                + (tk.cfd ? ` · live price · spread paid ${tk.entry_spread != null ? esc(num(tk.entry_spread, 2)) : "—"}`
                   : ` · ${tk.tracked_on === "premium" ? "live premium" : "on the index"}`)
                + ` · issued ${esc(String(tk.entry_time || "").slice(0, 5))}`
                + esc(entryNote(tk, tk.tracked_on === "premium" ? 2 : 0))
                + (tk.cooldown_skipped ? " · cooldown skipped by you" : "");
    $("tissued").style.display = "none";
  } else {
    c.style.display = "none"; $("tissued").style.display = "none";
  }

  // The position panel. Entry and Now are the two numbers a held position is
  // actually about; the result is what the difference is worth at the lots this
  // ticket was issued for — frozen with it, not with the selector.
  const st = $("tstats");
  if(open){
    st.style.display = "";
    const cfd = !!tk.cfd;
    const dp = (cfd || tk.tracked_on === "premium") ? 2 : 0;
    const pnl = tk.pnl;
    // An Exness ticket is the instrument itself: what it is worth, the margin it ties up at the
    // account's leverage, and the spread it paid - the figures a real CFD trade shows.
    const units = (tk.lot_size || 1) * (tk.lots || 1);
    const unitTxt = tk.index === "GOLD" ? `${num(units, 2)} oz` : `${num(units, 2)} ${tk.index || ""}`;
    const lev = cfd ? (((LAST && LAST.broker && LAST.broker.accounts) || []).find(a => a.ok && a.leverage) || {}).leverage : null;
    const pc = pnl == null ? "var(--ink-3)" : pnl > 0 ? "var(--up)"
             : pnl < 0 ? "var(--down)" : "var(--ink-2)";
    const lotTxt = cfd ? `${tk.lots} lot` : `${tk.lots} lot${tk.lots !== 1 ? "s" : ""}`;
    // A rule's ticket froze its own (target over stop); any other reads the live signal's.
    const tkRR = tk.reward_risk != null ? tk.reward_risk : r.reach_to_risk;
    const rows = [["Reward : risk", tkRR == null ? "—" : tkRR + " : 1"]];
    if(cfd){
      rows.push(["Size", `${lotTxt} = ${unitTxt}${tk.entry_real ? " · Exness" : ""}`],
                ["Value", tk.entry != null ? "$" + num(tk.entry * units, 2) : "—"],
                [lev ? `Margin (1:${lev})` : "Margin", (lev && tk.entry != null) ? "$" + num(tk.entry * units / lev, 2) : "—"],
                ["Spread paid", tk.entry_spread != null ? "$" + num(tk.entry_spread * units, 2) : "—"]);
      // the instrument's price only when it says something Now does not
      if(num(r.spot, 2) !== num(tk.now, 2)) rows.push(["Price", num(r.spot, 2)]);
    } else {
      // What the premium cost to buy - entry x lot size x lots - the money at
      // risk in full; asked for on 20 Sep 2026, for both markets.
      // a Delta contract is 0.001 BTC: its size in BTC, never "0 qty"
      const q = (tk.lot_size || 0) * (tk.lots || 1);
      rows.push(["Size", !tk.lot_size ? lotTxt : tk.lot_size < 1
                 ? `${lotTxt} · ${Number(q.toFixed(4)).toLocaleString("en-IN", {maximumFractionDigits: 3})} ${tk.index || ""}`
                 : `${lotTxt} · ${num(q, 0)} qty`],
                ["Cost", (tk.tracked_on === "premium" && tk.entry != null && tk.lot_size)
                         ? money(tk.entry * tk.lot_size * (tk.lots || 1), false) : "—"]);
      // The strike's own high and low so far today, live (the user, 29 Sep 2026: "the tool
      // does not show me the given strike high and low ltp of the day when the signal
      // fires") - only for a premium-tracked ticket, where a strike's own range means
      // something; an index-tracked one has no premium to range.
      if(tk.tracked_on === "premium")
        rows.push(["Today's range", tk.strike_day_high == null || tk.strike_day_low == null ? "—"
                   : `${num(tk.strike_day_low,2)} – ${num(tk.strike_day_high,2)}`]);
      rows.push(["Index price", num(r.spot, 0)]);
    }
    // the Trend Rider's stop ladder (config.NEAR_TARGET_STEPS): near T2 the stop goes to T1, near T3 to T2
    for(const sp of (tk.stop_steps || []))
      rows.push([`Near ${sp.near}`, sp.done ? `stop moved to ${sp.to} · ${num(sp.stop, dp)}`
                                            : `at ${num(sp.at, dp)} the stop goes to ${sp.to} · ${num(sp.stop, dp)}`,
                 sp.done ? "var(--up)" : ""]);
    st.innerHTML = posPanel([[entryLabel(tk), num(tk.entry, dp)], ["Now", num(tk.now, dp)],
                             [`P&L · ${lotTxt}`, pnl == null ? "—" : money(pnl), pc]], rows);
  } else st.style.display = "none";

  // Why nothing was issued. Shown only when there is a real rule holding it,
  // not for the ordinary case of the indicators simply disagreeing.
  const wh = $("twhy");
  if(!open && wait && wait.why && wait.code !== "neutral"){
    wh.style.display = "";
    if(wait.left_s != null){
      // a hold that is a clock (the direction must hold N seconds; a second ticket waits N minutes): the reason
      // without its "about N to go", and the time left counting down every second, re-synced by each poll
      HOLD_UNTIL = Date.now() + Math.round(wait.left_s * 1000);
      wh.classList.add("clock");
      wh.innerHTML = `<span>${esc(wait.base || wait.why)}</span><span class="holdclock" id="holdclock"></span>`;
      holdTick();
    } else {
      HOLD_UNTIL = null; wh.classList.remove("clock"); wh.textContent = wait.why;
    }
  } else { HOLD_UNTIL = null; wh.classList.remove("clock"); wh.style.display = "none"; }
}
// The clock beside a hold. One timer for the page, doing nothing while no hold is a clock.
let HOLD_UNTIL = null;
function holdFmt(ms){
  const t = Math.max(0, Math.ceil(ms / 1000)), h = Math.floor(t / 3600), m = Math.floor((t % 3600) / 60), sec = t % 60;
  return h ? `${h}:${String(m).padStart(2, "0")}:${String(sec).padStart(2, "0")}` : `${m}:${String(sec).padStart(2, "0")}`;
}
function holdTick(){
  const el = $("holdclock");
  if(!el || HOLD_UNTIL == null) return;
  const left = HOLD_UNTIL - Date.now();
  el.innerHTML = left > 0 ? `${holdFmt(left)}<small> to go</small>` : `now<small> - on the next reading</small>`;
}
setInterval(holdTick, 1000);

// ----------------------------------------------------------- confidence
// The engine reports confidence as a word, because that is how the decision
// is actually made — from the split between inputs that agreed and inputs
// that dissented. The ring shows that split as the fraction it is, and the
// word underneath, so the number cannot be read as a probability of profit.
// It is not one, and nothing here should be mistaken for one.
function ringBox(r){
  const agree = r.agree, dissent = r.dissent;
  const label = r.confidence || "—";
  // On a neutral bias the engine reports confidence as N/A, because there is
  // no call for anything to be confident about. Showing a percentage beside
  // that would be a number contradicting the word next to it, so the ring is
  // emptied instead — the vote split still gets said underneath.
  const rated = label !== "N/A" && label !== "—";
  const known = rated && agree != null && dissent != null && (agree + dissent) > 0;
  const pct = known ? Math.round(agree / (agree + dissent) * 100) : null;
  const colour = label === "High" ? "var(--up)"
               : label === "Medium" ? "var(--warn)"
               : label === "Low" ? "var(--down)" : "var(--ink-3)";
  const R = 34, C = 2 * Math.PI * R;
  const off = pct == null ? C : C * (1 - pct/100);
  $("ring").innerHTML = `
    <svg width="92" height="92" viewBox="0 0 92 92" role="img"
         aria-label="Confidence ${pct==null?"unavailable":pct+" percent"}, ${esc(label)}">
      <circle cx="46" cy="46" r="${R}" fill="none" stroke="var(--bd-soft)" stroke-width="9"/>
      <circle class="ringarc" cx="46" cy="46" r="${R}" fill="none" stroke="${colour}"
              stroke-width="9" stroke-linecap="round"
              stroke-dasharray="${C.toFixed(1)}" stroke-dashoffset="${off.toFixed(1)}"
              transform="rotate(-90 46 46)"/>
      <text class="ringtxt" x="46" y="46" text-anchor="middle" dominant-baseline="central"
        >${pct==null?"—":pct+"%"}</text>
    </svg>
    <div class="lab" style="color:${colour};font-weight:650">${esc(label)}</div>
    <div class="sub2">${(agree != null && dissent != null && (agree+dissent) > 0)
        ? agree+" of "+(agree+dissent)+" inputs agree"
        : "no vote yet"}</div>`;
}

// -------------------------------------------------------------- sparkline
// Today's closes only. A sparkline that quietly ran across yesterday too
// would make an opening gap look like a move that happened during the day.
function sparkline(){
  const el = $("spark"), g = el.getContext("2d");
  const dpr = window.devicePixelRatio || 1;
  const w = el.clientWidth, h = el.clientHeight;
  if(el.width !== Math.round(w*dpr) || el.height !== Math.round(h*dpr)){
    el.width = Math.round(w*dpr); el.height = Math.round(h*dpr);
  }
  g.setTransform(dpr,0,0,dpr,0,0);
  g.clearRect(0,0,w,h);

  const bars = ((CH.data||{}).candles) || [];
  const blank = () => { $("dmv").textContent="—"; $("dmp").textContent="";
                        $("dmlo").textContent=""; $("dmhi").textContent=""; };
  // The line needs the chart's candles, which load when the Chart tab is
  // opened - so on the Signal tab the card read "—" all day. The number does
  // not need them: the server already sends the day's change with every
  // reading. Shown without the line until the candles arrive, and called the
  // last session once the market has shut, because that is what it is.
  const fromTrend = () => {
    const tr = ((LAST && LAST.indices && LAST.indices[CUR]) || {}).trend || {};
    if(tr.day_change == null){ blank(); return; }
    const up = tr.day_change >= 0, col = up ? css("--up") : css("--down");
    const f = v => Math.abs(v).toLocaleString("en-IN", {maximumFractionDigits: 2});
    $("dmv").textContent = (up ? "+" : "−") + f(tr.day_change); $("dmv").style.color = col;
    $("dmp").textContent = tr.day_change_pct == null ? ""
      : "(" + (up ? "+" : "−") + Math.abs(tr.day_change_pct).toFixed(2) + "%)";
    $("dmp").style.color = col;
    $("dmlo").textContent = (LAST && LAST.market_open) ? "" : "last session";
    $("dmhi").textContent = "";
  };
  if(!bars.length){ fromTrend(); return; }
  const sessionDay = b => INDIA_CHARTS ? Math.floor((b[0]+IST_S)/86400) : new Date(b[0]*1000).toDateString();
  const lastDay = sessionDay(bars.at(-1));
  let today = bars.filter(b => sessionDay(b) === lastDay);
  if(today.length < 2){ fromTrend(); return; }

  // The newest candle is up to fifteen minutes old and its close only moves
  // when the analysis refreshes. The streamed spot is where the market is
  // now, so the line is drawn out to it.
  const liveSpot = INDIA_CHARTS ? (CH.key === CUR ? selectedSpot() : null)
                   : (LIVE && LIVE.spots && LIVE.spots[CUR] != null) ? LIVE.spots[CUR] : null;
  if(liveSpot != null && (!INDIA_CHARTS ||
      (OC_STEP[CH.data.interval] && CH.received >= today.at(-1)[0] &&
       CH.received < today.at(-1)[0]+OC_STEP[CH.data.interval]))){
    today = today.slice();
    const last = today[today.length-1].slice();
    last[4] = liveSpot;
    last[2] = Math.max(last[2], liveSpot);
    last[3] = Math.min(last[3], liveSpot);
    today[today.length-1] = last;
  }
  const open = today[0][1], close = today[today.length-1][4];
  const chg = close - open, pct = open ? chg/open*100 : 0;
  const upC = css("--up"), downC = css("--down"), col = chg >= 0 ? upC : downC;
  let lo = Infinity, hi = -Infinity;
  for(const b of today){ if(b[3]<lo) lo=b[3]; if(b[2]>hi) hi=b[2]; }
  const span = (hi-lo) || 1;
  const X = i => (i/(today.length-1)) * (w-2) + 1;
  const Y = v => h - 4 - (v-lo)/span * (h-8);

  // A filled area under the line, faded out, so the direction of the day is
  // legible at a glance rather than only from the sign of the number.
  const grad = g.createLinearGradient(0,0,0,h);
  grad.addColorStop(0, col + "33"); grad.addColorStop(1, col + "00");
  g.beginPath(); g.moveTo(X(0), Y(today[0][4]));
  today.forEach((b,i) => g.lineTo(X(i), Y(b[4])));
  g.lineTo(X(today.length-1), h); g.lineTo(X(0), h); g.closePath();
  g.fillStyle = grad; g.fill();

  g.beginPath(); g.moveTo(X(0), Y(today[0][4]));
  today.forEach((b,i) => g.lineTo(X(i), Y(b[4])));
  g.strokeStyle = col; g.lineWidth = 1.6; g.lineJoin = "round"; g.stroke();

  // the open, as the line everything today is measured against
  g.save(); g.setLineDash([3,3]); g.strokeStyle = css("--ink-3"); g.lineWidth = 1;
  g.beginPath(); g.moveTo(0, Math.round(Y(open))+0.5);
  g.lineTo(w, Math.round(Y(open))+0.5); g.stroke(); g.restore();

  const f = v => v.toLocaleString("en-IN",{maximumFractionDigits:2});
  $("dmv").textContent = (chg>=0?"+":"−") + f(Math.abs(chg));
  $("dmv").style.color = col;
  $("dmp").textContent = "(" + (chg>=0?"+":"−") + Math.abs(pct).toFixed(2) + "%)";
  $("dmp").style.color = col;
  $("dmlo").textContent = "low " + f(lo);
  $("dmhi").textContent = "high " + f(hi);
}

// --------------------------------------------------------------- gauges
// Each reading as a bar either side of a centre line: right and green for
// agreement with the call, left and red against it, nothing at all for an
// input that abstained. A dash is not a neutral vote — the engine ignores it
// entirely, and the note under the panel says so rather than leaving a reader
// to assume a blank bar was counted as zero.
// ---------------------------------------------------------- room to run
// Which way there is room, how far, to what price, and what is stopping it.
// The engine has measured both sides all along; the page showed one bare
// number, so "606 pts of room" never said up or down, or up to where.
const ARROW = {up: "\u25B2", down: "\u25BC"};
function roomReading(r){
  const rm = r.room || {}, side = rm.side;
  if(side && rm[side] != null)
    return ARROW[side] + " " + num(rm[side],0) + " \u2192 " + num(rm[side + "_to"],0);
  return num(r.reach_points,0) + " pts";
}
function roomSub(r){
  const rm = r.room || {}, side = rm.side;
  if(side && rm[side] != null)
    return ARROW[side] + " " + num(rm[side],0) + " pts, to " + num(rm[side + "_to"],0);
  return r.reach_points == null ? "" : num(r.reach_points,0) + " pts of room";
}
// SELLERS ABOVE, SUPPORT BELOW (the user, 21 Oct 2026: "how can we know the market will go up till there ... if lot of
// sellers are sitting ... from option chain"): the two strikes with the most call OI just above the price (call writers
// defend them) and the most put OI just below, nearest first, how each changed over ~15 minutes, and "adding" when the OI near the price grew 15%
// or more in that time. From the server's feeds._sellers_ahead; display only - oi_walls_study.py did not prove it as a
// trade rule on the few weeks of history there are.
const lakh = v => v == null ? "\u2014" : (v / 1e5).toFixed(1) + " L";    // open interest, always in lakh
function sellerCell(x, kind){
  if(!x || !(x.levels || []).length) return `<span class="se-none">\u2014</span>`;
  const one = l => {
    const c = l.chg == null ? "" : ` <span class="se-chg" style="color:${l.chg > 0 ? (kind === "call" ? "var(--down)" : "var(--up)") : "var(--ink-3)"}">`
      + `${l.chg > 0 ? "+" : l.chg < 0 ? "\u2212" : ""}${(Math.abs(l.chg) / 1e5).toFixed(1)}</span>`;
    return `<span class="se-lv"><b>${num(l.strike, 0)}</b> <span class="se-oi">${lakh(l.oi)}</span>${c}</span>`;
  };
  const tag = x.adding ? `<span class="se-tag se-${kind}">${kind === "call" ? "sellers adding" : "support adding"}</span>` : "";
  return x.levels.map(one).join("") + tag;
}
// The same numbers in plain words (the user, 21 Oct 2026: "can the tool explain in a simple way about that option data
// showing in simple explanation text"). Built from the nearest level each way, whether it is growing or shrinking, and
// which side is heavier. Only what the numbers say - never a call to buy or sell.
function sellersSay(se){
  if(!se || (!se.call && !se.put)) return "";
  const pts = d => `${num(d, 0)} point${Math.round(d) === 1 ? "" : "s"}`;
  const L = v => (v / 1e5).toFixed(1);
  const out = [];
  const near = x => x && (x.levels || [])[0];
  const leaving = l => l && l.chg != null && l.chg < 0 && Math.abs(l.chg) >= 0.05 * l.oi;
  const c = near(se.call), p = near(se.put);
  if(c){
    const head = `Sellers are waiting at ${num(c.strike, 0)} (${L(c.oi)} lakh calls, ${pts(c.dist)} above)`;
    out.push(se.call.adding ? `${head}, and more are being added right now, so the market may struggle to get past it.`
      : leaving(c) ? `${head}, but some are leaving, so that ceiling is getting weaker.`
      : `${head}. The market often slows down near a level like this.`);
  }
  if(p){
    const head = `Support at ${num(p.strike, 0)} (${L(p.oi)} lakh puts, ${pts(p.dist)} below)`;
    out.push(se.put.adding ? `${head} is getting stronger: more put sellers are defending it.`
      : leaving(p) ? `${head} is getting weaker: put sellers are leaving.`
      : `${head}: the market often bounces near a level like this.`);
  }
  const sum = x => ((x && x.levels) || []).reduce((a, l) => a + (l.oi || 0), 0);
  const up = sum(se.call), dn = sum(se.put);
  if(up && dn && up >= 1.5 * dn) out.push("There are more sellers above than support below, so going up looks harder than going down.");
  else if(up && dn && dn >= 1.5 * up) out.push("There is more support below than sellers above, so falling looks harder than rising.");
  return out.join(" ");
}

// THE CPR IN PLAIN WORDS (the user, 21 Oct 2026: "what is CPR how is it usefull when we are doing option trading", then
// "show it and give simple explanation"). From the server's cpr (feeds._cpr / cpr.py): how wide it is against the last
// ten sessions, and where the price is against it - with what cpr_study.py found on 3 years, which is not what traders
// usually say: narrow-CPR days were not bigger than usual (0.98x the 10-day range), wide ones a little bigger (1.11x).
// A trader's guide - not part of the tool's signal.
function cprSay(c){
  if(!c || c.bc == null) return "";
  const out = [];
  const band = `${num(c.bc, 0)} – ${num(c.tc, 0)}`;
  const day = c.for === "next" ? "For the next session" : "Today";
  if(c.kind === "narrow")
    out.push(`${day} the CPR is narrow (${num(c.width, 0)} points, against a usual ${num(c.avg_width, 0)}). Many traders `
      + `expect a big trending day after a narrow CPR - but in our 3-year test, narrow-CPR days moved about the same as `
      + `normal days.`);
  else if(c.kind === "wide")
    out.push(`${day} the CPR is wide (${num(c.width, 0)} points, against a usual ${num(c.avg_width, 0)}). Many traders `
      + `expect a sideways day after a wide CPR - but in our 3-year test, wide-CPR days actually moved a little more than `
      + `usual.`);
  else if(c.kind === "normal")
    out.push(`${day} the CPR is a normal width (${num(c.width, 0)} points, close to the usual ${num(c.avg_width, 0)}): no `
      + `special hint about how big the day will be.`);
  if(c.where === "above") out.push(`The price is above the CPR (${band}): buyers are in control.`);
  else if(c.where === "below") out.push(`The price is below the CPR (${band}): sellers are in control.`);
  else if(c.where === "inside") out.push(`The price is inside the CPR (${band}): the market is undecided - often choppy until it breaks out.`);
  return out.join(" ");
}
const CPRWORD = {narrow: "Narrow", normal: "Normal", wide: "Wide"};
const CPRCOL = {narrow: "var(--up)", normal: "var(--ink-2)", wide: "var(--warn)"};
const WHERECOL = {above: "var(--up)", below: "var(--down)", inside: "var(--ink-2)"};
const WHEREWORD = {above: "above", below: "below", inside: "inside"};

function sellersRows(se){
  if(!se || (!se.call && !se.put)) return "";
  return `<div class="se-rows"><div class="se-r"><span class="se-l">Sellers above &middot; calls</span>${sellerCell(se.call, "call")}</div>`
    + `<div class="se-r"><span class="se-l">Support below &middot; puts</span>${sellerCell(se.put, "put")}</div>`
    + `<div class="se-u">open interest in lakh${se.minutes ? `, change over ${se.minutes} min` : ""}</div>`
    + (sellersSay(se) ? `<p class="se-say">${esc(sellersSay(se))}</p>` : "") + `</div>`;
}

// The Signal page's own box for them - not inside room to run, which the Trend Rider and the TradingView rating do not
// have: sellers and support are the index's, whatever system trades it.
function sigCpr(r){
  const el = $("sigcpr");
  if(!el) return;
  const c = r && r.cpr;
  if(!(c && c.bc != null) && el.innerHTML && el._for === CUR && Date.now() - (el._at || 0) < LIVE_HOLD_MS) return;
  if(c && c.bc != null){ el._for = CUR; el._at = Date.now(); }
  const h = c && c.bc != null ? `<div class="rr-h">CPR &middot; central pivot range</div><div class="se-rows">`
    + `<div class="se-r"><span class="se-l">Range ${c.for === "next" ? "(next session)" : "(today)"}</span>`
    + `<span class="se-lv"><b>${num(c.bc, 0)} – ${num(c.tc, 0)}</b> <span class="se-oi">pivot ${num(c.pivot, 0)}</span></span></div>`
    + `<div class="se-r"><span class="se-l">Width</span><span class="se-lv"><b style="color:${CPRCOL[c.kind] || ""}">`
    + `${esc(CPRWORD[c.kind] || "—")}</b> <span class="se-oi">${num(c.width, 0)} pts, usual ${num(c.avg_width, 0)}</span></span></div>`
    + `<div class="se-r"><span class="se-l">Price</span><span class="se-lv"><b style="color:${WHERECOL[c.where] || ""}">`
    + `${esc(WHEREWORD[c.where] || "—")} the CPR</b></span></div>`
    + `<p class="se-say">${esc(cprSay(c))}</p></div>` : "";
  if(el.innerHTML !== h) el.innerHTML = h;
}

// The option chain's drawing sat beside the trade on the Signal page from 22 Oct 2026 until the user, 2 Dec 2026: "remove
// option chain design from signal tab". It stays on the Option chain tab (ocSellersDraw). A reading without its CPR for a
// moment keeps the last one for LIVE_HOLD_MS (sigCpr; 30 Oct 2026: the page shrank under a phone reader and threw them
// up it).
const LIVE_HOLD_MS = 20000;

function roomRun(r){
  const el = $("room");
  if(!el) return;
  const rm = (r && r.room) || {};
  if(rm.up == null && rm.down == null){ el.innerHTML = ""; return; }
  // An open ticket decides which side is "this trade", not the current
  // signal: with a PE running and the signal gone quiet, the room that matters
  // is still the room below.
  const tk = ((LAST && LAST.tickets) || {})[CUR];
  const open = tk && tk.ticket && tk.ticket.open !== false && tk.ticket.option_type;
  const side = open ? (tk.ticket.option_type === "CE" ? "up" : "down") : rm.side;
  const shared = !!rm.up_cap && rm.up_cap === rm.down_cap;       // one limit for both sides: said once, under the heading
  const line = dir => {
    const pts = rm[dir], to = rm[dir + "_to"], cap = rm[dir + "_cap"];
    const mine = side === dir;
    const col = dir === "up" ? "var(--up)" : "var(--down)";
    return `<div class="rr${mine ? " mine" : ""}">`
      + `<span class="rr-d" style="color:${col}">${ARROW[dir]} ${dir === "up" ? "Up" : "Down"}</span>`
      + `<span class="rr-p">${pts == null ? "\u2014" : num(pts,0) + " pts"}</span>`
      + `<span class="rr-to">${to == null ? "" : "to <b>" + num(to,0) + "</b>"}</span>`
      + `<span class="rr-c">${cap && !shared ? "limited by " + esc(cap) : ""}</span>`
      + (mine ? `<span class="rr-tag">${open ? "open trade" : "this trade"}</span>` : "")
      + `</div>`;
  };
  el.innerHTML = `<div class="rr-h">Room to run</div>`
    + (shared ? `<div class="rr-cap">limited by ${esc(rm.up_cap)}</div>` : "") + line("up") + line("down");
}

// The forward test's own record so far (exness_orders.forward_record) and its guard - the user, 4 Oct 2026:
// "make this tool make profits and less losses": live orders switch OFF by themselves if the record turns
// clearly worse than the test; they are never switched back ON for you.
function ftBox(r){
  const el = $("ftbox");
  if(!el) return;
  const ft = r && r.rule && r.rule.forward_test;
  const g = ft && ((LAST && LAST.live && LAST.live.guard) || {})[r.index];
  if(!ft || !g){ el.style.display = "none"; el.innerHTML = ""; return; }
  el.style.display = "";
  const since = (g.since || "").replace("T", " ").slice(0, 16);
  const cell = (l, v, col) => `<div><div class="l">${esc(l)}</div><div class="v"${col ? ` style="color:${col}"` : ""}>${v}</div></div>`;
  const pc = g.pnl > 0 ? "var(--up)" : g.pnl < 0 ? "var(--down)" : "";
  el.innerHTML = `<div class="ft-h">Forward test · demo<span>since ${esc(since)} IST · not proven</span></div>`
    + `<div class="ft-r">`
    + cell("Trades", g.n)
    + cell(`Won (test ${Math.round(g.expect_win * 100)}%)`, g.n ? `${g.win_pct}%` : "—")
    + cell("Result", `${g.pnl >= 0 ? "+" : "−"}$${Math.abs(g.pnl).toFixed(2)}`, pc)
    + cell("Guard", g.tripped ? "OFF" : "Armed", g.tripped ? "var(--down)" : "var(--up)")
    + `</div><div class="ft-s">` + (g.tripped ? `The guard switched live orders OFF: ${esc(g.why)}. Switch them on again only if you choose to.`
        : `Live orders switch OFF by themselves if, after ${g.min_trades}+ trades, the win rate is far below `
          + `${Math.round(g.expect_win * 100)}%, or the drop passes $${Math.round(g.max_dd_per_btc).toLocaleString("en-US")} per BTC. `
          + `They are never switched back on for you.`) + `</div>`;
}
// The votes at a glance (the redesign, 16 Oct 2026): one ring, a segment per row below in that row's own colour, and how
// many lean the way most of them do. A picture of the rows, never a vote of its own - the rows stay the reading.
function voteRing(rows){
  const n = rows.length;
  if(n < 2) return "";
  const up = rows.filter(r => r[1] > 0).length, dn = rows.filter(r => r[1] < 0).length;
  const lean = up === dn ? 0 : up > dn ? 1 : -1, most = Math.max(up, dn);
  const R = 34, C = 44, seg = 2 * Math.PI / n, gap = n > 6 ? .07 : .1;
  const arc = i => { const a0 = -Math.PI / 2 + i * seg + gap / 2, a1 = a0 + seg - gap, f = v => v.toFixed(2);
    return `M ${f(C + R * Math.cos(a0))} ${f(C + R * Math.sin(a0))} A ${R} ${R} 0 0 1 ${f(C + R * Math.cos(a1))} ${f(C + R * Math.sin(a1))}`; };
  const paths = rows.map((r, i) => `<path d="${arc(i)}" fill="none" stroke="${r[3]}" stroke-width="8" stroke-linecap="round"`
    + `${r[1] == null || r[1] === 0 ? ' opacity=".35"' : ""}/>`).join("");
  const word = lean > 0 ? "lean up" : lean < 0 ? "lean down" : "are split";
  return `<div class="vring" role="img" aria-label="${most} of ${n} ${word}"><svg viewBox="0 0 88 88" aria-hidden="true">${paths}`
    + `<text x="44" y="50" text-anchor="middle" class="vring-n">${lean ? most : up}/${n}</text></svg>`
    + `<div><b style="color:${lean > 0 ? "var(--up)" : lean < 0 ? "var(--down)" : "var(--ink-2)"}">${lean ? most + " of " + n + " " + word : "The votes " + word}</b>`
    + `<span>${up} up &middot; ${dn} down &middot; ${n - up - dn} no vote</span></div></div>`;
}
function gauges(r, why){
  ftBox(r);
  const rows = [];
  (why && why.votes || []).forEach(v => {
    rows.push([v.name, v.vote, v.reading || "", v.vote===null?"var(--ink-3)"
               : v.vote>0?"var(--up)":v.vote<0?"var(--down)":"var(--ink-3)"]);
  });
  if(why && why.gate){
    const ok = why.gate.ok;
    rows.push(["ADX Gate", ok===true?1:ok===false?-1:null,
               (r.adx==null?"—":r.adx + (ok===true?" PASS":ok===false?" WEAK":"")),
               ok===true?"var(--up)":ok===false?"var(--down)":"var(--ink-3)"]);
  }
  if(r.reach_points != null){
    rows.push(["Room to Run", r.reach_to_risk!=null && r.reach_to_risk>=1 ? 1
               : r.reach_to_risk!=null ? -1 : null,
               roomReading(r),
               r.reach_to_risk==null?"var(--ink-3)"
               : r.reach_to_risk>=1?"var(--up)":"var(--warn)"]);
  }
  if(!rows.length){ $("gauges").innerHTML=""; $("gnote").textContent=""; return; }

  $("gauges").innerHTML = `<div class="rr-h gh" title="A dash is an input that abstained - it is ignored, not counted as neutral.">The votes</div>` + voteRing(rows) + rows.map(([name,vote,reading,colour]) => {
    // Magnitude is capped: these votes are small integers, and a bar that
    // grew without limit would say more about the scale than the reading.
    const mag = vote==null ? 0 : Math.min(1, Math.abs(vote)/2);
    const w = mag*50;
    const left = vote>0 ? 50 : 50-w;
    return `<div class="gauge${r.rule ? " wide" : ""}">
      <div class="gn">${esc(name)}</div>
      <div class="gt"><u></u><i style="left:${left}%;width:${w}%;background:${colour}"></i></div>
      <div class="gv" style="color:${colour}">${esc(reading)||"—"}</div>
    </div>`;
  }).join("");
  const ft = r.rule && r.rule.forward_test;
  $("gnote").textContent = r.rule && r.rule.note ? r.rule.note : r.rule
    ? `${r.rule.label}: a trade only when every vote agrees and every filter says yes - decided once, on each `
      + `15-minute close. Stop ${r.rule.stop_atr} x ATR, one target at ${r.rule.target_r} x the stop distance.`
      // On trial (the user, 4 Oct 2026: "run the forward test on demo with RSI-2"): said plainly, with
      // what the 3-year test expects, so the real results can be held against it.
      + (ft ? ` FORWARD TEST on the demo account since ${ft.since} - not proven. In the 3-year test: about `
              + `${ft.trades_a_month} trades a month, ${ft.win} won, about +$${ft.per_trade} a trade per BTC, and coin `
              + `flips did as well ${ft.luck_pct}% of the time. A few months of results cannot prove it either way.` : "")
    : "";
}

// =====================================================================
// THE CHART
// =====================================================================
// TradingView's Lightweight Charts (open source, Apache-2.0, served from this server - vendor/ - the library the strike
// chart below already used) drawing the index's candles from the tool's own feed, ticks and all. The user, 8 Oct 2026:
// "instead of this chart in signal section and chart section can we use directly zerodhas chart it is way more faster
// and easy to use". Zerodha's chart cannot be shown inside another site - kite.zerodha.com answers every page with
// X-Frame-Options: SAMEORIGIN - so this is the same kind of engine Kite's is (smooth drag, wheel and pinch zoom, a
// crosshair), keeping what Kite's cannot show: the open ticket's levels, room to run, and the signal's own EMA, VWAP and
// Supertrend; and "Open in Kite" opens Zerodha's chart itself. It replaced a canvas drawn by hand here.
//
// The server keeps a deep window of bars (see feeds.py), so dragging left
// really does walk back through earlier sessions rather than running out after
// the indicator warm-up.
const CH = {key:null, data:null, at:0, pinned:true};
const CH_VIEW = 130;                 // candles in view on first load and on Reset - fewer on a narrow screen (chView)
try{ CH.tf = localStorage.getItem("nbs.tf.v1") || "15m"; }catch(e){ CH.tf = "15m"; }
const cv = $("cv");
// What the library was given: the chart and its series, the levels drawn and their signature, the data object last
// set in full (a tick changes only its last candle), the view (index + timeframe) it was fitted for.
const LWC = {chart:null, look:null, s:{}, lines:[], gate:null, lvSig:null, levelVals:[], drawn:null, view:null,
             keep:null, n:0, hover:null};

// The signal is always computed on the 15-minute series; these are views of
// the same market, and the levels drawn on them are the signal's own.
const TF_LABEL = {"5m": "5-minute candles", "15m": "15-minute candles", "1d": "daily candles"};
function chartTF(tf){
  if(!TF_LABEL[tf] || tf === CH.tf) return;
  CH.tf = tf;
  try{ localStorage.setItem("nbs.tf.v1", tf); }catch(e){}
  document.querySelectorAll(".lbtn.tf").forEach(b => b.classList.toggle("on", b.dataset.tf === tf));
  $("tflabel").textContent = TF_LABEL[tf];
  CH.key = null;                       // force a refetch at the new timeframe
  CH.pinned = true;
  chartWant(CUR);
}
// ---------------------------------------------------------------------------
// ONE CONTRACT'S CHART
// The chart on the page is the index. This is the option you would actually
// buy: TradingView's Lightweight Charts (open source, served from this server
// - vendor/) drawing the contract's own candles, the open ticket's levels as
// price lines, and a forming candle moved by the contract's streamed price
// every second. It used to be a hand-drawn canvas that re-fetched every 20
// seconds and never saw a tick (the user's report, 21 Sep 2026); TradingView's
// own site does not list these contracts, so the chart is theirs but the data
// is the tool's. Read-only, like everything else here.
// ---------------------------------------------------------------------------
const IST_S = 19800;                                   // the axis reads IST wall-clock
const OC_STEP = {"1m": 60, "5m": 300, "15m": 900};     // seconds; each divides the IST offset evenly
const OC_WORD = {"1m": "one", "5m": "five", "15m": "fifteen"};
const OC = {open:false, k:null, strike:null, side:null, expiry:"", tf:"5m",
            data:null, timer:null, ticker:null, chart:null, series:null, lines:[], levelVals:[],
            last:null, lib:null, fitted:false};

// Display only. Times on both Lightweight Charts axes are epoch seconds shifted to IST.
function rangeContext(rows, tf, india){
  const last = rows.at(-1);
  if(!last) return null;
  const day = t => Math.floor(t / 86400);
  const step = OC_STEP[tf], today = day(last.time);
  let ref = rows.slice(-21, -1), label = "Prior 20 bars";
  if(ref.length !== 20) ref = [];
  if(india){
    // Require adjacent calendar dates. No holiday/weekend guesses or partial sessions.
    const prior = rows.slice(-751).filter(b => day(b.time) === today - 1);
    const complete = step ? prior.length === 22500 / step &&
      prior.every((b,i) => b.time === (today - 1)*86400 + 33300 + i*step)
      : tf === "1d" && prior.length === 1;
    if(complete){ ref = prior; label = "Previous session"; }
  }
  if(!ref.length) return null;
  const high = Math.max(...ref.map(b => b.high)), low = Math.min(...ref.map(b => b.low));
  if(!(high > low)) return null;
  const position = last.close > high ? "above high" : last.close < low ? "below low" : "inside range";
  return {high, low, label, position, start:ref[0].time};
}
function barStamp(time){
  return new Date(time*1000).toISOString().slice(0,16).replace("T"," ");
}
function rangeEvent(rows){
  // A subsequent candle must exist. Timestamp denotes the breakout bar's OPEN.
  for(let i = rows.length-2; i >= Math.max(20, rows.length-51); --i){
    const prev = rows.slice(i-20,i), b = rows[i];
    const side = b.close > Math.max(...prev.map(x => x.high)) ? "above high"
               : b.close < Math.min(...prev.map(x => x.low)) ? "below low" : "";
    if(side) return barStamp(b.time) + " IST bar closed " + side + " of prior 20 bars";
  }
  return "";
}
function chartStatus(state, time, tf, failed, now){
  if(failed) return "Refresh failed";
  if(!time) return "Awaiting bars";
  if(state?.market_open === false) return "Market closed";
  if(state?.stale) return "Stale feed";
  const age = now + IST_S - time;
  if(age < -60) return "Check timestamp";
  if(age > (OC_STEP[tf] || 86400) + (tf === "1d" ? 600 : 90)) return "Stale bars";
  return state?.closing_auction ? "Closing auction" : "Latest bar";
}
function chartContext(chart, series, id, C){
  let range, volume, stamp, tf, summary = "", invalidate, event;
  const renderer = {draw(target){
    if(!range) return;
    target.useMediaCoordinateSpace(({context:g,mediaSize:size}) => {
      const x = chart.timeScale().timeToCoordinate(range.start);
      if(x == null) return;
      const width = (range.high-range.low)*0.1;
      g.save();
      for(const [price,offset,color] of [[range.high,-width,C.down],[range.low,width,C.up]]){
        const y = series.priceToCoordinate(price), edge = series.priceToCoordinate(price+offset);
        if(y == null || edge == null) continue;
        g.fillStyle = color;
        g.globalAlpha = .11;
        g.fillRect(x,y,size.width-x,edge-y);
        g.globalAlpha = .68;
        g.fillRect(x,y,size.width-x,1);
      }
      g.restore();
    });
  }};
  const view = {zOrder:() => "bottom", renderer:() => renderer};
  series.attachPrimitive({attached(p){ invalidate = p.requestUpdate; }, paneViews:() => [view]});
  function status(failed){
    const data = id === "cv" ? CH.data : OC.data;
    const el = $(id+"status"), state = data?.market && LAST?.market !== data.market
      ? "Different market" : chartStatus(LAST,stamp,tf,failed,Date.now()/1000);
    const spot = id === "cv" ? selectedSpot() : null;
    const waiting = spot != null && tf === "15m" &&
      (!stamp || stamp < Math.floor(CH.received/900)*900 + IST_S);
    const quote = spot != null ? "Spot "+spot.toFixed(2)+(waiting ? " · awaiting candle history" : "")
      : id === "cv" && state === "Latest bar" ? "Snapshot" : "";
    const text = [state, stamp && barStamp(stamp)+" IST", quote].filter(Boolean).join(" · ");
    const detail = $(id+"context");
    if(detail.textContent !== summary) detail.textContent = summary;
    if(el.textContent !== text) el.textContent = text;
  }
  function fill(rows, interval, india, source, volumeRows){
    tf = interval; this.india = india;
    const data = source ? volumeRows.filter(b => Number.isFinite(b.volume) && b.volume > 0)
      .map(b => ({time:b.time,value:b.volume,color:b.close >= b.open ? C.up : C.down})) : [];
    if(data.length && !volume){
      volume = chart.addSeries(window.LightweightCharts.HistogramSeries,
        {priceScaleId:"volume",priceFormat:{type:"volume"},priceLineVisible:false,lastValueVisible:false});
      volume.priceScale().applyOptions({scaleMargins:{top:.88,bottom:0}});
    }
    if(volume) volume.setData(data);
    const latest = data.at(-1);
    this.volumeTime = latest?.time;
    this.vol = latest ? source+" vol "+latest.value.toLocaleString()+" at "+barStamp(latest.time)+" IST"
      : "Volume unavailable";
    stamp = null;
    this.update(rows);
  }
  function update(rows){
    if(stamp !== rows.at(-1)?.time) event = rangeEvent(rows);
    stamp = rows.at(-1)?.time;
    range = rangeContext(rows,tf,this.india);
    const levels = range && range.label+" H "+range.high.toFixed(2)+" / L "+range.low.toFixed(2)
      +" · "+range.position+" · shaded outer 10%";
    const vol = this.volumeTime && this.volumeTime < rows.at(-2)?.time
      ? "Latest volume unavailable · last "+this.vol : this.vol;
    summary = rows.length ? [levels,event,vol].filter(Boolean).join(" · ") : "";
    invalidate?.();
    status(id === "cv" ? CH.failed : OC.failed);
  }
  return {fill,update,status};
}

// Indian quotes update only a fetched bucket. The first observed trade
// after opening a popup or reconnecting need not be the opening trade.
// Pure, so it is tested on its own.
function ocMerge(last, price, t, step){
  const time = Math.floor(t / step) * step + IST_S;
  if(last && last.time === time){
    return {time, open: last.open, high: Math.max(last.high, price), low: Math.min(last.low, price), close: price};
  }
  if(INDIA_CHARTS || (last && last.time > time)) return null;
  return {time, open: price, high: price, low: price, close: price};
}

// The server's candles [iso time, o, h, l, c, volume] as the library wants
// them: ascending, one per time, on the IST-shifted axis.
function ocBars(candles){
  const out = [];
  for(const b of candles || []){
    if(!INDIA_CHARTS){
      const t = Math.floor(Date.parse(b[0]) / 1000);
      const [open,high,low,close] = b.slice(1,5).map(Number);
      if([t,open,high,low,close].every(Number.isFinite)) out.push({time:t+IST_S,open,high,low,close});
      continue;
    }
    if(typeof b[0] !== "string" || !/(Z|[+-]\d\d:\d\d)$/.test(b[0])) continue;
    const t = Math.floor(Date.parse(b[0]) / 1000);
    const o = Number(b[1]), h = Number(b[2]), l = Number(b[3]), c = Number(b[4]);
    if(!Number.isFinite(t) || ![b[1],b[2],b[3],b[4]].every(Number.isFinite) || l > Math.min(o,c) || h < Math.max(o,c)) continue;
    out.push({time: t + IST_S, open: o, high: h, low: l, close: c, volume:b[5]});
  }
  out.sort((x, y) => x.time - y.time);
  return out.filter((x, i) => i === 0 || x.time !== out[i - 1].time);
}

// The library is 190 KB and only this popup uses it: loaded on first open.
function ocLib(){
  if(window.LightweightCharts) return Promise.resolve();
  if(OC.lib) return OC.lib;
  OC.lib = new Promise((ok, no) => {
    const el = document.createElement("script");
    el.src = "/vendor/lightweight-charts.js";
    el.onload = ok;
    el.onerror = () => { OC.lib = null; no(new Error("chart library")); };
    document.head.appendChild(el);
  });
  return OC.lib;
}

// The library scales the price axis to the candles only, so a stop or target
// outside their range would sit off-screen - the very levels a trade is judged
// against. This widens the range to include the open ticket's levels.
function ocScale(original){
  const r = original();
  if(!r || !r.priceRange || !OC.levelVals.length) return r;
  let lo = r.priceRange.minValue, hi = r.priceRange.maxValue;
  for(const v of OC.levelVals){ lo = Math.min(lo, v); hi = Math.max(hi, v); }
  return {priceRange: {minValue: lo, maxValue: hi}, margins: r.margins};
}

function ocChart(){
  const LW = window.LightweightCharts, el = $("occv");
  if(!LW || !el) return null;
  const C = {bg: css("--bg") || "#0b0e14", ink3: css("--ink-3") || "#8a93a6", bd: css("--bd") || "#232a38",
             up: css("--up") || "#2fbf71", down: css("--down") || "#e5534b"};
  const opts = {
    autoSize: true,
    layout: {background: {type: LW.ColorType.Solid, color: C.bg}, textColor: C.ink3, fontSize: 11},
    grid: {vertLines: {color: C.bd}, horzLines: {color: C.bd}},
    rightPriceScale: {borderColor: C.bd},
    timeScale: {borderColor: C.bd, timeVisible: true, secondsVisible: false},
    crosshair: {mode: LW.CrosshairMode.Normal},
  };
  const sopts = {upColor: INDIA_CHARTS ? C.bg : C.up, downColor: C.down, borderVisible: INDIA_CHARTS, borderUpColor:C.up, borderDownColor:C.down, wickUpColor: C.up, wickDownColor: C.down,
                 priceFormat: {type: "price", precision: 2, minMove: 0.01}, autoscaleInfoProvider: ocScale};
  if(!OC.chart){
    OC.chart = LW.createChart(el, opts);
    OC.series = OC.chart.addSeries(LW.CandlestickSeries, sopts);
    if(INDIA_CHARTS) OC.context = chartContext(OC.chart, OC.series, "oc", C);
  } else {
    OC.chart.applyOptions(opts);          // the theme may have changed since it was last open
    OC.series.applyOptions(sopts);
  }
  return OC.chart;
}

function ocOpenFrom(el){
  if(!el || (el === $("ocopen") && (el.style.display === "none" || el.dataset.k !== CUR))) return;
  ocOpen(el.dataset.k, el.dataset.strike, el.dataset.side, el.dataset.expiry || "");
}

function ocClear(){
  OC.generation = (OC.generation || 0)+1;
  OC.rows = []; OC.tickBar = null; OC.quoteAt = 0; OC.failed = false; OC.quoteTime = 0;
  $("oclive").textContent = $("ocnote").textContent = "";
  if(OC.series){
    ocLevels({});
    OC.series.setData([]);
    OC.context.fill([],OC.tf,false,null,[]);
  }
}
function ocOpen(k, strike, side, expiry){
  if(!k || strike == null || !side) return;
  OC.open = true; OC.k = k; OC.strike = String(strike); OC.side = side;
  OC.expiry = expiry || ""; OC.data = null; OC.last = null; OC.fitted = false; OC.levelVals = [];
  $("oc").hidden = false;
  $("octitle").textContent = `${k} ${strike} ${side === "CE" ? "Call" : "Put"}`;
  $("ocsub").textContent = "Loading this contract's own candles…";
  if(INDIA_CHARTS) ocClear();
  else $("oclive").textContent = $("ocnote").textContent = "";
  document.querySelectorAll(".lbtn.otf").forEach(b => b.classList.toggle("on", b.dataset.otf === OC.tf));
  ocPnl();
  ocLib().then(() => {
    if(!OC.open) return;
    ocChart();
    if(!INDIA_CHARTS && OC.series) OC.series.setData([]);
    ocFetch();
    ocTickStart();
  }).catch(() => { $("ocnote").textContent = "The chart library could not be loaded."; });
  if(OC.timer) clearInterval(OC.timer);
  OC.timer = setInterval(ocFetch, 60000);   // completed candles from the venue; the price moves every second
}

function ocClose(){
  OC.open = false;
  $("oc").hidden = true;
  if(OC.timer){ clearInterval(OC.timer); OC.timer = null; }
  if(OC.ticker){ clearInterval(OC.ticker); OC.ticker = null; }
}

function ocTF(tf){
  if(tf === OC.tf || !OC_STEP[tf]) return;
  OC.tf = tf; OC.data = null; OC.last = null; OC.fitted = false;
  document.querySelectorAll(".lbtn.otf").forEach(b => b.classList.toggle("on", b.dataset.otf === tf));
  if(INDIA_CHARTS) ocClear();
  else if(OC.series) OC.series.setData([]);
  ocFetch();
}

function chartResponse(response){
  if(!response.ok) throw new Error("Chart HTTP " + response.status);
  return response.json();
}
function ocFetch(){
  if(!INDIA_CHARTS){
    if(!OC.open || !OC.series) return;
    const k = OC.k, s = OC.strike, side = OC.side, tf = OC.tf;
    fetch(`/api/option_candles/${encodeURIComponent(k)}/${encodeURIComponent(s)}/${encodeURIComponent(side)}`
          + `?tf=${encodeURIComponent(tf)}&expiry=${encodeURIComponent(OC.expiry || "")}`,
          {cache:"no-store"})
      .then(r => r.json())
      .then(d => {
        if(!OC.open || OC.k !== k || OC.strike !== s || OC.side !== side || OC.tf !== tf) return;
        ocApply(d);
      })
      .catch(() => { $("ocnote").textContent = "Could not load this contract's chart."; });
    return;
  }
  if(!OC.open || !OC.series) return;
  const k = OC.k, s = OC.strike, side = OC.side, generation = OC.generation;
  const request = OC.historyRequest = (OC.historyRequest || 0)+1;
  fetch(`/api/option_candles/${encodeURIComponent(k)}/${encodeURIComponent(s)}/${encodeURIComponent(side)}`
        + `?tf=${encodeURIComponent(OC.tf)}&expiry=${encodeURIComponent(OC.expiry || "")}`,
        {cache:"no-store"})
    .then(chartResponse)
    .then(d => {
      if(!OC.open || OC.generation !== generation || request !== OC.historyRequest) return;
      OC.failed = !!d.error;
      ocApply(d);
    })
    .catch(() => { if(OC.open && OC.generation === generation && request === OC.historyRequest){ OC.failed = true; OC.context.status(true); } });
}

function ocApply(d){
  OC.data = d;
  const bars = ocBars(d.candles), completed = INDIA_CHARTS ? bars.slice(0,-1) : null;
  // The candle the ticks have been building is newer than the venue's copy of
  // it: keep its extremes and its close rather than snapping back.
  const f = OC.last;
  if(f && bars.length && (!INDIA_CHARTS || (OC.tickBar === f.time && f.time === bars.at(-1).time))){
    const last = bars[bars.length - 1];
    if(f.time === last.time){
      last.high = Math.max(last.high, f.high); last.low = Math.min(last.low, f.low);
      if(!INDIA_CHARTS || (Date.now()-OC.quoteAt < 15000 && LAST?.market_open && !LAST.stale)) last.close = f.close;
    } else if(f.time > last.time){
      bars.push(f);
    }
  }
  ocLevels(d.levels || {});
  OC.series.setData(bars);
  if(INDIA_CHARTS){
    OC.rows = bars;
    OC.context.fill(bars,OC.tf,true,"Contract",completed);
  }
  OC.last = bars.length ? bars[bars.length - 1] : null;
  if(!OC.fitted && bars.length){ OC.chart.timeScale().fitContent(); OC.fitted = true; }
  $("ocsub").textContent = d.expiry ? `Expiry ${d.expiry}` : "";
  if(INDIA_CHARTS) $("ocnote").textContent = d.error || (bars.length ? "" : "No candles for this contract yet.");
  else {
    const n = (d.candles || []).length;
    $("ocnote").textContent = d.error ? d.error
      : n ? `${n} ${OC_WORD[OC.tf] || ""}-minute candles of this contract's premium. The last candle moves with the `
            + "contract's live price every second while it is streaming."
          : "No candles for this contract yet.";
  }
  if(d.live) ocQuote(d.live);
}

// The open ticket's frozen levels, as price lines on the axis.
function ocLevels(lv){
  const LW = window.LightweightCharts;
  if(!OC.series || !LW) return;
  for(const ln of OC.lines) OC.series.removePriceLine(ln);
  OC.lines = [];
  OC.levelVals = [lv.t1, lv.t2, lv.t3, lv.stop, lv.entry].filter(v => v != null).map(Number).filter(isFinite);
  const rung = [[lv.t1, "T1", css("--up")], [lv.t2, "T2", css("--up")], [lv.t3, "T3", css("--up")],
                [lv.stop, "SL", css("--down")], [lv.entry, "Entry", css("--warn")]];
  for(const [v, title, color] of rung){
    if(v == null) continue;
    OC.lines.push(OC.series.createPriceLine({price: Number(v), color: color || "#888", lineWidth: 1,
                                             lineStyle: LW.LineStyle.Dashed, axisLabelVisible: true, title}));
  }
}

function ocTickStart(){
  if(OC.ticker) clearInterval(OC.ticker);
  OC.ticker = setInterval(ocTick, 1000);
  ocTick();
}

function ocTick(){
  if(!INDIA_CHARTS){
    if(!OC.open || document.hidden) return;
    const k = OC.k, s = OC.strike, side = OC.side;
    fetch(`/api/option_tick/${encodeURIComponent(k)}/${encodeURIComponent(s)}/${encodeURIComponent(side)}`
          + `?expiry=${encodeURIComponent(OC.expiry || "")}`, {cache:"no-store"})
      .then(r => r.json())
      .then(q => { if(OC.open && OC.k === k && OC.strike === s && OC.side === side) ocQuote(q); })
      .catch(() => {});
    return;
  }
  if(!OC.open || document.hidden) return;
  const k = OC.k, s = OC.strike, side = OC.side, generation = OC.generation;
  // Accept slow polls until a newer response has actually arrived.
  const request = OC.poll = (OC.poll || 0)+1;
  function deliver(q){
    if(!OC.open || OC.generation !== generation || request <= OC.delivered) return;
    OC.delivered = request;
    ocQuote(q);
  }
  fetch(`/api/option_tick/${encodeURIComponent(k)}/${encodeURIComponent(s)}/${encodeURIComponent(side)}`
        + `?expiry=${encodeURIComponent(OC.expiry || "")}`, {cache:"no-store"})
    .then(chartResponse)
    .then(deliver, () => deliver(null));
}

// One quote: the forming candle moves when it is live, and the line under the
// title says what the price is and whether it is streaming.
function ocQuote(q){
  const el = $("oclive");
  if(!INDIA_CHARTS){
    if(!q || q.ltp == null){ if(el) el.textContent = ""; return; }
    if(q.live && OC.series){
      const nb = ocMerge(OC.last, Number(q.ltp), q.t, OC_STEP[OC.tf] || 300);
      if(nb){ OC.series.update(nb); OC.last = nb; }
    }
  } else {
    const now = Date.now()/1000;
    if(!q || !Number.isInteger(q.t) || q.t <= 0 || q.t > now ||
       !Number.isFinite(q.ltp) || q.ltp <= 0){
      if(el) el.textContent = "Quote unavailable";
      return;
    }
    if(q.t < OC.quoteTime) return;
    // t is truncated to seconds. Use the exact receipt time for candle boundaries.
    const valid = Number.isFinite(q.age) && q.age >= 0 && q.age < 15 &&
      Number.isFinite(q.received) && q.received <= now && q.received < q.t+1 &&
      now-q.received < 15 && q.age + (now-q.t) < 15 && q.received+q.age >= q.t-.051 && q.received+q.age < q.t+1.051;
    if(valid && q.received*1000 < OC.quoteAt) return;
    if(!valid || q.live !== true || !LAST?.market_open || LAST.stale ||
       LAST.market !== "nse_index" || (OC.data?.market && OC.data.market !== LAST.market)){
      q = {...q,live:false};
    } else {
      OC.quoteTime = q.t;
      OC.quoteAt = q.received*1000;
    }
    if(q.live && OC.series){
      const nb = ocMerge(OC.last, Number(q.ltp), q.received, OC_STEP[OC.tf] || 300);
      if(nb){
        OC.tickBar = nb.time;
        OC.series.update(nb);
        if(OC.last?.time === nb.time) OC.rows.pop();
        OC.rows.push(nb); OC.last = nb;
        OC.context.update(OC.rows);
      }
    }
  }
  if(!el) return;
  const f2 = v => Number(v).toFixed(2);
  el.textContent = `${q.live ? "Live" : "Last"} ${f2(q.ltp)}`
    + (q.bid != null && q.ask != null ? ` · bid ${f2(q.bid)} / ask ${f2(q.ask)}` : "")
    + (q.oi != null ? ` · OI ${Number(q.oi).toLocaleString()}` : "")
    + (q.live ? "" : " · not streaming right now")
    + (INDIA_CHARTS && q.live && OC.last?.time !== Math.floor(q.received/OC_STEP[OC.tf])*OC_STEP[OC.tf]+IST_S
        ? " · awaiting candle history" : "");
}

// The open ticket's P&L, when this popup IS that contract - kept in step with
// the signal card.
function ocPnl(){
  const el = $("ocpnl");
  if(!el) return;
  const tk = openTicketFor(OC.k);
  if(OC.open && tk && String(tk.strike) === String(OC.strike) && tk.option_type === OC.side){
    const p = ticketPnl(tk);
    if(p){
      const bg = p.sign > 0 ? css("--up") : p.sign < 0 ? css("--down") : "#1b1e26";
      el.textContent = `${tk.index} ${tk.strike} ${tk.option_type} · P&L ${p.text}`;
      el.style.background = bg; el.style.color = onColour(bg);
      el.hidden = false;
      return;
    }
  }
  el.hidden = true;
}

document.addEventListener("click", e => {
  const ob = e.target && e.target.closest ? e.target.closest("#ocopen") : null;
  if(ob){ ocOpenFrom(ob); return; }
  const tf = e.target && e.target.closest ? e.target.closest(".lbtn.otf") : null;
  if(tf){ ocTF(tf.dataset.otf); return; }
  if(e.target && (e.target.id === "occlose" || e.target.id === "oc")) ocClose();
});
document.addEventListener("keydown", e => { if(e.key === "Escape" && OC.open) ocClose(); });
setInterval(() => { if(OC.open && !document.hidden) ocPnl(); }, 1500);

function selectedSpot(){
  const age = Date.now()/1000 - CH.received;
  return LAST?.market === "nse_index" && LAST.market_open && !LAST.stale && !CH.failed &&
    age >= 0 && age < 15 && Number.isFinite(CH.spot) ? CH.spot : null;
}
function chartTick(t){
  const sample = t.chart, now = Date.now()/1000;
  CH.spot = null;
  if(!CH.data || LAST.market !== "nse_index" || CH.data.market !== LAST.market ||
     !t.live || !LAST.market_open || LAST.stale || CH.failed || !sample || sample.index !== CH.key ||
     ![sample.at,sample.asof,sample.price].every(Number.isFinite) || sample.price <= 0 ||
     sample.at > sample.asof || sample.asof > now || now-sample.at >= 15 ||
     sample.at < CH.received) return;
  CH.spot = sample.price;
  CH.received = sample.at;
  // Only the 15m view matches the socket's OHLC buckets.
  const bar = sample.bar;
  if(bar && CH.data.interval === "15m" && CH.data.candles?.length &&
     bar.start === Math.floor(sample.at/900)*900 && bar.start === Math.floor(now/900)*900 &&
     [bar.o,bar.h,bar.l,bar.c].every(Number.isFinite) && bar.l > 0 &&
     bar.c === sample.price && bar.l <= Math.min(bar.o,bar.c) && bar.h >= Math.max(bar.o,bar.c)){
    const bars = CH.data.candles, last = bars[bars.length-1];
    // Socket OHLC covers only ticks observed since startup/reconnection.
    // Keep the historical open and never shrink a known range.
    if(!last || last[0] !== bar.start) return;
    last[2] = Math.max(last[2],bar.h);
    last[3] = Math.min(last[3],bar.l);
    last[4] = bar.c;
    chartDraw();
  }
}
function chartWant(key){
  if(!INDIA_CHARTS){
    const stale = Date.now() - CH.at > 30000;
    if(key === CH.key && !stale){ chartDraw(); return; }
    const first = key !== CH.key;
    CH.key = key;
    CH.at = Date.now();
    fetch("/api/candles/" + encodeURIComponent(key) + "?tf=" + encodeURIComponent(CH.tf || "15m"),
          {cache:"no-store"})
      .then(r => r.json())
      .then(d => {
        if(CH.key !== key) return;          // the user switched index mid-flight
        CH.data = d;
        if(first) CH.pinned = true;
        chartDraw();
        sparkline();
      })
      .catch(() => {});
    return;
  }
  const stale = Date.now() - CH.at > 30000;
  if(key === CH.key && !stale){ chartDraw(); return; }
  const first = key !== CH.key;
  const request = CH.request = (CH.request || 0)+1;
  if(first){ CH.received = null; CH.spot = null; CH.data = null; CH.failed = false; LWC.hover = null; chartDraw(); }
  CH.key = key;
  CH.at = Date.now();
  fetch("/api/candles/" + encodeURIComponent(key) + "?tf=" + encodeURIComponent(CH.tf || "15m") + "&history=fetched",
        {cache:"no-store"})
    .then(chartResponse)
    .then(d => {
      if(CH.key !== key || CH.request !== request) return;          // the user switched index mid-flight
      CH.failed = !!d.error;
      // A REST refresh may predate ticks observed during this same bucket.
      const prev = CH.data?.candles?.at(-1), tail = d.candles?.at(-1);
      if(prev && tail && d.interval === "15m" && CH.data.interval === d.interval &&
         prev[0] === tail[0] && prev[0] === Math.floor(CH.received/900)*900){
        tail[2] = Math.max(tail[2],prev[2]);
        tail[3] = Math.min(tail[3],prev[3]);
        if(selectedSpot() != null) tail[4] = CH.spot;
      }
      CH.data = d;
      $("tflabel").textContent = (TF_LABEL[d.interval] || "Candles") +
        (d.interval && d.interval !== CH.tf ? " (fallback)" : "");
      if(first) CH.pinned = true;
      chartDraw();
      sparkline();
    })
    .catch(() => { if(CH.key === key && CH.request === request){ CH.failed = true; LWC.context?.status(true); } });
}

function css(v){ return getComputedStyle(document.documentElement).getPropertyValue(v).trim(); }

// Text that can be read on whatever the tag behind it is painted with: black or
// white, whichever contrasts more (WCAG relative luminance). The crosshair tag
// is painted with --ink, which is nearly white, so the white price on it was
// invisible until 16 Sep 2026; the bright mint --up of the dark theme was close
// behind. Anything unparseable falls back to white, as before.
function onColour(bg){
  let r, g, b;
  const s = (bg || "").trim();
  if(s[0] === "#"){
    const hx = s.length === 4 ? s.slice(1).split("").map(c => c + c).join("") : s.slice(1, 7);
    if(hx.length < 6) return "#fff";
    r = parseInt(hx.slice(0,2),16); g = parseInt(hx.slice(2,4),16); b = parseInt(hx.slice(4,6),16);
  } else {
    const m = s.match(/[\d.]+/g);
    if(!m || m.length < 3) return "#fff";
    r = +m[0]; g = +m[1]; b = +m[2];
  }
  if([r,g,b].some(v => !(v >= 0 && v <= 255))) return "#fff";
  const lin = v => { v /= 255; return v <= 0.03928 ? v/12.92 : Math.pow((v+0.055)/1.055, 2.4); };
  const L = 0.2126*lin(r) + 0.7152*lin(g) + 0.0722*lin(b);
  const onWhite = 1.05 / (L + 0.05), onBlack = (L + 0.05) / 0.05;
  return onBlack >= onWhite ? "#0a0d14" : "#fff";
}

// ------------------------------------------------------------ the open ticket, on the charts
// Read from the live state polled every few seconds, so the chart's P&L is the
// signal card's P&L, not a second calculation that could disagree with it.
function openTicketFor(key){
  const t = (((LAST && LAST.tickets) || {})[key] || {}).ticket;
  return t && t.open ? t : null;
}
// Premium-tracked: money and % of the premium paid. Tracked on the index (no
// live option price at entry): points and % of the index, signed for the side.
function ticketPnl(t){
  if(!t) return null;
  if(t.pnl != null && t.entry){
    const pc = t.now != null ? (t.now - t.entry) / t.entry * 100 : null;
    return {sign: Math.sign(t.pnl), text: money(t.pnl)
      + (pc == null ? "" : ` (${pc >= 0 ? "+" : "−"}${Math.abs(pc).toFixed(1)}%)`)};
  }
  const r = (((LAST && LAST.indices) || {})[t.index]) || {};
  const e = t.entry_spot != null ? t.entry_spot : t.entry, spot = r.spot;
  if(spot == null || e == null) return null;
  const pts = t.option_type === "PE" ? e - spot : spot - e;
  return {sign: Math.sign(pts), text: `${pts >= 0 ? "+" : "−"}${num(Math.abs(pts), 0)} pts`
    + ` (${pts >= 0 ? "+" : "−"}${Math.abs(pts / e * 100).toFixed(2)}%)`};
}
// A badge in the chart's top-left corner: which contract, and what it is worth
// since entry. Green up, red down, neutral at zero - with the sign in the text
// too, so colour is never the only thing saying which way it went.
function chBadge(t){
  const el = $("cvbadge");
  if(!el) return;
  const p = t ? ticketPnl(t) : null;
  if(!p){ el.hidden = true; return; }
  const bg = p.sign > 0 ? css("--up") : p.sign < 0 ? css("--down") : "#1b1e26";
  el.style.background = bg;
  el.style.color = onColour(bg);
  el.textContent = `${contractName(t.index, t.strike, t.option_type, t.cfd)} · P&L ${p.text}`;
  el.hidden = false;
}

// One server candle [epoch seconds, open, high, low, close, volume] as the library's bar, on the IST-shifted axis
// (as the strike chart: the axis reads IST wall-clock).
function chBar(b){ return {time: b[0] + IST_S, open: b[1], high: b[2], low: b[3], close: b[4]}; }
// An indicator array, aligned bar for bar; a warm-up null is a gap, never a zero.
function chLine(arr, bars){
  return bars.map((b, i) => (arr && arr[i] != null) ? {time: b[0] + IST_S, value: arr[i]} : {time: b[0] + IST_S});
}
// The levels drawn on the price: while a ticket is open the chart shows THAT ticket - its levels froze at entry, and
// the live signal's can drift away from the position actually held - else the live signal's. Room to run is live
// either way (a reading of TODAY, not a term of the trade), on a finer dotted line: a different KIND of line.
// The chart index's CPR from the live reading (feeds._cpr), or null.
function chCprOf(){
  return ((((typeof LAST === "undefined" ? null : LAST) || {}).indices || {})[CH.key] || {}).cpr || null;
}
// Paper desk levels use the feed's REST clock. Chart bars are start-stamped in UTC seconds.
function chPaperRange(d, state, now){
  if(CH.key !== "NIFTY" || CH.tf === "1d" || d?.interval === "1d") return {note:""};
  const unavailable = {note:"Paper ORB 15m unavailable"};
  const step = OC_STEP[d?.interval], r = state?.orb?.by_index?.NIFTY;
  if(![300,900].includes(step) || d.index !== CH.key || d.market !== "nse_index" ||
     state?.market !== d.market || state.orb?.version !== "orb_15m_1p5r" ||
     !r?.ready || r.source !== "paper_rest_15m" ||
     ![r.asof,r.range_high,r.range_low].every(Number.isFinite) ||
     r.range_low <= 0 || r.range_high < r.range_low) return unavailable;
  const midnight = Math.floor((now+IST_S)/86400)*86400;
  const start = midnight+33300-IST_S, end = start+900;
  const session = new Date(midnight*1000).toISOString().slice(0,10);
  const close = Math.floor(now/900)*900;
  if(now < end || now >= start+22500 || r.session !== session ||
     r.asof < close || r.asof > now || now-r.asof > 90 || CH.failed ||
     !Number.isFinite(CH.at) || CH.at/1000 > now || now-CH.at/1000 > 90 ||
     state.stale || !state.market_open || Date.parse(r.bar_close)/1000 !== close)
    return {note:"Paper ORB 15m stale or outside session"};
  // The chart can use deeper or 5m history. Require agreement, never derive the paper levels from it.
  if(!Array.isArray(d.candles) || !d.candles.every(Array.isArray)) return unavailable;
  const rows = d.candles.filter(b => b[0] >= start);
  if(!rows.length || rows.at(-1)[0] !== Math.floor(now/step)*step ||
     !rows.every((b,i) => b[0] === start+i*step)) return unavailable;
  const opening = rows.slice(0,900/step);
  if(!opening.every(([,o,h,l,c]) => [o,h,l,c].every(Number.isFinite) &&
     l > 0 && l <= Math.min(o,c) && h >= Math.max(o,c))) return unavailable;
  if(Math.abs(Math.max(...opening.map(b=>b[2]))-r.range_high) > .005 ||
     Math.abs(Math.min(...opening.map(b=>b[3]))-r.range_low) > .005) return unavailable;
  return {times:rows.slice(900/step).map(b=>b[0]+IST_S), high:r.range_high, low:r.range_low,
          note:`Paper ORB · ${session} 09:15–09:30 IST · High ${num(r.range_high)} · Low ${num(r.range_low)}`};
}
// Only decorate an agreed, fresh range. The paper desk owns both the contract and its frozen premiums.
function chPaperEntry(d,state,now){
  const o = state.orb, r = o.by_index.NIFTY, j = o.journal_15m, t = r.ticket;
  const unavailable = {note:"Paper entry and target unavailable"};
  if(d.interval !== CH.tf || d.error || state.feed !== "ok" || state.stale !== false ||
     state.market_open !== true || r.on !== true || r.ready !== true) return unavailable;
  if(j?.state === "unresolved") return {note:"Unresolved paper record · entry and target unavailable"};
  if(![j,o.legacy_15m,o.legacy_60m].every(x => ["absent","valid"].includes(x?.state)) ||
     o.legacy_15m.blocked !== false || o.legacy_60m.blocked !== false) return unavailable;
  const closed = j.state === "valid" && j.blocked === true && o.today?.closed === 1;
  // A retained closed ticket can be checked against the close. Never reconstruct it from last.
  const last = Array.isArray(o.last) && o.last[0];
  if(closed && !(t?.open === false && typeof t.status === "string" && t.status.startsWith("CLOSED") && last?.date === r.session &&
     last.index === "NIFTY" && last.status === t.status && last.option_type === t.option_type &&
     Number(last.strike) === t.strike && Number(last.entry) === t.entry))
    return {note:"Paper trade closed · entry location and target unavailable"};
  if(!closed && o.today?.closed !== 0) return unavailable;

  const f = r.first;
  const clock = hm => Date.parse(r.session+"T"+hm+"+05:30")/1000;
  const trigger = typeof f?.at === "string" && /^\d\d:\d\d$/.test(f.at) ? clock(f.at) : NaN;
  if(f !== null && (r.wide !== true || ![1,-1].includes(f?.side) || !(trigger >= clock("09:45") &&
     trigger <= clock("15:00") && trigger <= now && trigger % 900 === 0))) return unavailable;
  if(t === null && j.blocked === false){
    if(r.wide === false) return {note:"Narrow day · no paper trade"};
    if(r.wide !== true) return {note:"Wide-day check unavailable · no confirmed entry"};
    if(f) return {note:`${f.at} IST breakout close · no confirmed paper entry or target`};
    if(now >= clock("15:00")) return {note:"No qualifying close by 15:00 IST · no paper trade"};
    return {note:`Wide day · first qualifying 15m close (09:45–15:00 IST) above ${num(r.range_high)} (CE) or below ${num(r.range_low)} (PE) · no confirmed entry or target`};
  }

  const target = t?.targets?.[0];
  if(!t || j.state !== "valid" || j.blocked !== true || !f ||
     (!closed && (now >= clock("15:15") || t.status !== "OPEN" || t.open !== true)) ||
     t.index !== "NIFTY" || t.system !== "orb" || t.cfd !== false || t.index_targets !== null || t.exit_at !== "T1" ||
     t.tracked_on !== "premium" || t.option_type !== (f.side === 1 ? "CE" : "PE") ||
     !Number.isSafeInteger(t.strike) || t.strike <= 0 ||
     typeof t.expiry !== "string" || !/^\d{4}-\d\d-\d\d$/.test(t.expiry) || t.expiry < r.session ||
     !Number.isFinite(Date.parse(t.expiry)) || new Date(t.expiry).toISOString().slice(0,10) !== t.expiry ||
     t.reward_risk !== 1.5 || !Array.isArray(t.targets) || t.targets.length !== 1 ||
     ![t.entry,t.stop,target].every(Number.isFinite) || !(0 < t.stop && t.stop < t.entry && t.entry < target) ||
     Number(target.toFixed(2)) !== target || Math.abs(target - (t.entry + 1.5*(t.entry-t.stop))) > .00500001 ||
     typeof t.trade_id !== "string" || !t.trade_id.startsWith("NIFTY-"+r.session.replaceAll("-","")+"-") ||
     !/^NIFTY-\d{8}-\d{6}$/.test(t.trade_id)) return unavailable;

  const premium = `${closed ? "Closed" : "Open"} paper · ${t.strike} ${t.option_type} · expiry ${t.expiry} · Option premium entry ₹${num(t.entry)} · Frozen premium target (1.5R) ₹${num(target)}`;
  // entry_time is the paper book stamp, not the signal close or the option's last trade time.
  const stamp = typeof t.entry_time === "string" && /^\d\d:\d\d:\d\d$/.test(t.entry_time) ? clock(t.entry_time) : NaN;
  const step = OC_STEP[d.interval], bucket = Math.floor(stamp/step)*step;
  const bar = d.candles.find(b => b[0] === bucket);
  if(!(stamp >= trigger && stamp <= trigger+120 && stamp <= now) ||
     !t.trade_id.endsWith("-"+t.entry_time.replaceAll(":","")) ||
     !bar || bar.length < 5 || !bar.slice(1,5).every(Number.isFinite) || !Number.isFinite(t.entry_spot) ||
     !(bar[3] > 0 && bar[3] <= Math.min(bar[1],bar[4],t.entry_spot) && Math.max(bar[1],bar[4],t.entry_spot) <= bar[2]))
    return {note:premium+" · Index entry location unavailable"};
  return {note:premium+` · Paper book stamp ${t.entry_time} IST · Recorded NIFTY spot ${num(t.entry_spot)} points · Marker identifies the candle only`,
          marker: {time:bucket+IST_S, position:"aboveBar", shape:"circle", color:"#3985db",
                   text:(closed ? "Closed · " : "")+"Paper book-stamp candle "+t.entry_time}};
}
function chOrb(){
  if(!LWC.s?.orbHigh) return;
  const now = Date.now()/1000, r = chPaperRange(CH.data, LAST, now);
  const entry = r.times ? chPaperEntry(CH.data,LAST,now) : null;
  const marker = JSON.stringify(entry?.marker);
  if(marker !== LWC.orbMarker){
    LWC.orbMarkers?.setMarkers(entry?.marker ? [entry.marker] : []);
    LWC.orbMarker = marker;
  }
  const sig = JSON.stringify([r.times,r.high,r.low]);
  if(LWC.orbSig !== sig){
    for(const [series,value] of [[LWC.s.orbHigh,r.high],[LWC.s.orbLow,r.low]])
      series.setData((r.times || []).map(time => ({time,value})));
    LWC.orbSig = sig;
  }
  $("cvcpr").textContent = r.note + (entry ? " · "+entry.note : "");
}
function chCpr(bars, C){
  if(INDIA_CHARTS) return chOrb();
  const s = LWC.s, box = $("cvcpr"), c = chCprOf();
  if(!s.cpr) return;
  let data = [];
  if(c && c.bc != null && c.for === "today" && CH.tf !== "1d" && bars.length){
    const day = t => new Date((t + IST_S) * 1000).toISOString().slice(0, 10);
    const last = day(bars[bars.length - 1][0]);
    data = bars.filter(b => day(b[0]) === last).map(b => ({time: b[0] + IST_S, value: c.tc}));
  }
  const sig = JSON.stringify([c && c.bc, c && c.tc, data.length, data.length ? data[data.length - 1].time : 0]);
  if(sig !== LWC.cprSig){
    LWC.cprSig = sig;
    if(c && c.bc != null) s.cpr.applyOptions({baseValue: {type: "price", price: c.bc}});
    s.cpr.setData(data);
  }
  if(box){
    const h = c && c.bc != null ? `<b>CPR${c.for === "next" ? " for the next session" : " today"}:</b> `
      + `${num(c.bc, 0)} &ndash; ${num(c.tc, 0)} <span class="cvcpr-k">${esc((CPRWORD[c.kind] || "").toLowerCase())}</span> `
      + `<span>${esc(cprSay(c))} The shaded band on the chart is the CPR; the dotted lines its top, bottom and pivot.</span>` : "";
    if(box.innerHTML !== h) box.innerHTML = h;
  }
}
function chLevels(d, TK, C){
  const L = (TK && TK.index_targets)
    ? {t1: TK.index_targets[0], t2: TK.index_targets[1], t3: TK.index_targets[2],
       stop: TK.index_stop, entry: TK.entry_spot}
    : ((d && d.levels) || {});
  const R = (d && d.room) || {};
  // the CPR (cpr.py; the user, 21 Oct 2026: "draw it on the chart") - today's, or the next session's after the close
  const cp = !(typeof INDIA_CHARTS !== "undefined" && INDIA_CHARTS) && typeof chCprOf === "function" ? chCprOf() : null, nx = cp && cp.for === "next" ? "next " : "";
  return [[L.t1, "T1", C.up, "dash"], [L.t2, "T2", C.up, "dash"], [L.t3, "T3", C.up, "dash"],
          [L.stop, "SL", C.down, "dash"], [L.entry, "Entry", C.warn, "dash"],
          [R.up_to, "Room ↑", C.up, "dot"], [R.down_to, "Room ↓", C.down, "dot"],
          [cp && cp.tc, nx + "CPR top", C.accent, "dot"], [cp && cp.bc, nx + "CPR bottom", C.accent, "dot"],
          [cp && cp.pivot, nx + "pivot", C.ink3, "dot"]]
    .filter(a => a[0] != null && isFinite(a[0]))
    .map(([v, label, colour, style]) => ({v: Number(v), label, colour, style}));
}
// The price axis fitted to the candles, widened to take in the levels - only those near enough not to squash the
// candles into a band (within 0.9 of the candles' own span): an ATR-derived target always is; a stale one may not be.
function chWiden(r, vals){
  if(!r || !r.priceRange) return r;
  let lo = r.priceRange.minValue, hi = r.priceRange.maxValue;
  const span = (hi - lo) || 1;
  for(const v of vals){
    if(v > hi && v - hi > span * 0.9) continue;
    if(v < lo && lo - v > span * 0.9) continue;
    lo = Math.min(lo, v); hi = Math.max(hi, v);
  }
  return {priceRange: {minValue: lo, maxValue: hi}, margins: r.margins};
}
function chColours(){
  return {ink: css("--ink"), ink2: css("--ink-2"), ink3: css("--ink-3"), bd: css("--bd"), bdSoft: css("--bd-soft"),
          bg: css("--bg"), up: css("--up"), down: css("--down"), warn: css("--warn"), accent: css("--accent"),
          fast: css("--ema-fast"), slow: css("--ema-slow"), vwap: css("--vwap"), rsi: css("--rsi"),
          macdLine: css("--macd-line"), macdSignal: css("--macd-signal"), adx: css("--adx"),
          supertrend: css("--supertrend")};
}

// The chart and its series. Beside the Signal card (a wide screen) it is the PRICE alone - candles, EMAs, VWAP,
// Supertrend and the ticket's own entry, stop and targets - so it reads at a glance next to the trade; RSI, MACD and ADX
// have the Chart tab, each in a pane of its own under the price (the user, 8 Oct 2026: "if the chart doest look in the
// signal section you can remove or disign it in more good looking way"). Rebuilt when that or the theme changes,
// keeping the view.
function chBuild(mode, C){
  const LW = window.LightweightCharts;
  if(LWC.chart){
    try{ LWC.keep = LWC.chart.timeScale().getVisibleLogicalRange(); }catch(e){ LWC.keep = null; }
    LWC.chart.remove();
  }
  const chart = LW.createChart(cv, {
    autoSize: true,
    layout: {background: {type: LW.ColorType.Solid, color: C.bg}, textColor: C.ink3, fontSize: 12,
             panes: {separatorColor: C.bd, separatorHoverColor: C.bdSoft, enableResize: true}},
    grid: {vertLines: {color: C.bdSoft}, horzLines: {color: C.bdSoft}},
    rightPriceScale: {borderColor: C.bd},
    timeScale: {borderColor: C.bd, timeVisible: CH.tf !== "1d", secondsVisible: false, rightOffset: 4},
    crosshair: {mode: LW.CrosshairMode.Normal},
    localization: {locale: "en-IN", priceFormatter: v => Number(v).toLocaleString("en-IN", {maximumFractionDigits: 2})},
    // a vertical swipe over the chart on a phone still scrolls the page; a sideways one moves the chart
    handleScroll: {vertTouchDrag: false},
  });
  const over = {lineWidth: 1, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false};
  const s = {};
  s.candles = chart.addSeries(LW.CandlestickSeries, {
    upColor: C.bg, borderUpColor: C.up, wickUpColor: C.up,            // hollow up candles, the way Kite draws them
    downColor: C.down, borderDownColor: C.down, wickDownColor: C.down, borderVisible: true,
    priceFormat: {type: "price", precision: 2, minMove: 0.01},
    autoscaleInfoProvider: original => chWiden(original(), LWC.levelVals)});
  s.vwap = chart.addSeries(LW.LineSeries, Object.assign({}, over, {color: C.vwap, lineStyle: LW.LineStyle.Dashed}));
  s.slow = chart.addSeries(LW.LineSeries, Object.assign({}, over, {color: C.slow}));
  s.fast = chart.addSeries(LW.LineSeries, Object.assign({}, over, {color: C.fast}));
  // Not an entry input - config.TRAIL_AFTER_T1_SUPERTREND only ever reads its CURRENT value; the whole line is the
  // chart's usual way of showing where that came from.
  s.st = chart.addSeries(LW.LineSeries, Object.assign({}, over, {color: C.supertrend}));
  // the CPR band: a baseline series whose line is the CPR's top and whose base its bottom - the fill between is the band
  const tint = a => { const h = String(C.accent || "").trim(); const m = /^#?([0-9a-f]{6})$/i.exec(h);
    return m ? `rgba(${parseInt(m[1].slice(0, 2), 16)},${parseInt(m[1].slice(2, 4), 16)},${parseInt(m[1].slice(4, 6), 16)},${a})`
             : `rgba(77,148,232,${a})`; };
  if(INDIA_CHARTS){
    const orbLine = (color,title) => chart.addSeries(LW.LineSeries, {...over, color,title,
      lineStyle:LW.LineStyle.Dashed, pointMarkersVisible:true, pointMarkersRadius:1.5});
    LWC.orbMarkers = LW.createSeriesMarkers(s.candles, [], {autoScale:false});
    LWC.orbMarker = undefined;
    s.orbHigh = orbLine(C.up,"ORB high");
    s.orbLow = orbLine(C.down,"ORB low");
    LWC.orbSig = null;
  } else s.cpr = chart.addSeries(LW.BaselineSeries, {baseValue: {type: "price", price: 0}, lineWidth: 1,
    topLineColor: tint(0.35), topFillColor1: tint(0.16), topFillColor2: tint(0.16),
    bottomLineColor: "rgba(0,0,0,0)", bottomFillColor1: "rgba(0,0,0,0)", bottomFillColor2: "rgba(0,0,0,0)",
    priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false});
  if(mode === "full"){
    const sub = {lineWidth: 1, priceLineVisible: false, crosshairMarkerVisible: false};
    s.rsi = chart.addSeries(LW.LineSeries, Object.assign({}, sub, {color: C.rsi, title: "RSI",
              autoscaleInfoProvider: () => ({priceRange: {minValue: 0, maxValue: 100}})}), 1);
    for(const lvl of [30, 50, 70])
      s.rsi.createPriceLine({price: lvl, color: C.ink3, lineWidth: 1, lineStyle: LW.LineStyle.Dotted,
                             axisLabelVisible: false, title: ""});
    s.hist = chart.addSeries(LW.HistogramSeries, {priceLineVisible: false, lastValueVisible: false}, 2);
    s.macd = chart.addSeries(LW.LineSeries, Object.assign({}, sub, {color: C.macdLine, title: "MACD"}), 2);
    s.sig = chart.addSeries(LW.LineSeries, Object.assign({}, sub, {color: C.macdSignal, lastValueVisible: false,
              lineStyle: LW.LineStyle.Dashed}), 2);
    // ADX rarely runs much past 40-50, but the gate must always be on screen, even on a dead-quiet day when every
    // reading sits under it: the scale runs from 0 to at least half again the gate
    s.adx = chart.addSeries(LW.LineSeries, Object.assign({}, sub, {color: C.adx, title: "ADX",
              autoscaleInfoProvider: original => {
                const r = original(), g = ((CH.data || {}).adx_gate) || 20;
                const hi = Math.max(g * 1.5, r && r.priceRange ? r.priceRange.maxValue * 1.1 : 0);
                return {priceRange: {minValue: 0, maxValue: hi}};
              }}), 3);
    // the price pane gets most of the height; each indicator a modest pane, the way Kite and TradingView keep them
    chart.panes().forEach((pn, i) => pn.setStretchFactor(i === 0 ? 5 : 1));
  }
  chart.subscribeCrosshairMove(pt => {
    const b = pt && pt.time != null ? pt.seriesData.get(LWC.s.candles) : null;
    LWC.hover = b && b.open != null ? [b.time - IST_S, b.open, b.high, b.low, b.close] : null;
    chLegend(LWC.hover);
  });
  chart.timeScale().subscribeVisibleLogicalRangeChange(r => {
    const was = CH.pinned;
    CH.pinned = !r || r.to >= LWC.n - 1.5;       // the newest candle in view
    if(was !== CH.pinned) chLegend(LWC.hover);
  });
  if(INDIA_CHARTS) LWC.context = chartContext(chart,s.candles,"cv",C);
  Object.assign(LWC, {chart, s, lines: [], gate: null, lvSig: null, drawn: null, cprSig: null});
}

// Everything, in full: a fresh fetch, a new index or timeframe, or a rebuilt chart. The view survives a refresh: on the
// newest candle it stays there; scrolled back, it stays on the same TIMES (the server's window can gain or drop bars at
// its start, so the same candle index is not the same candle).
function chFill(d, bars, C){
  const s = LWC.s, ts = LWC.chart.timeScale();
  const view = (d.index || "") + "|" + (d.interval || "");
  const fresh = LWC.view !== view, wasPinned = CH.pinned;
  let keepTime = null;
  if(!fresh && !wasPinned && LWC.drawn){ try{ keepTime = ts.getVisibleRange(); }catch(e){} }
  LWC.chart.applyOptions({timeScale: {timeVisible: d.interval !== "1d"}});
  const rows = bars.map(chBar);
  s.candles.setData(rows);
  if(INDIA_CHARTS){
    LWC.rows = rows;
    const source = d.kite?.index && d.interval !== "1d" ? "Futures proxy" : null;
    LWC.context.fill(rows,d.interval,true,source,
      source ? rows.slice(0,-1).map((b,i) => ({...b,volume:bars[i][5]})) : []);
  }
  s.vwap.setData(chLine(d.vwap, bars));
  s.slow.setData(chLine(d.ema_slow, bars));
  s.fast.setData(chLine(d.ema_fast, bars));
  s.st.setData(chLine(d.supertrend, bars));
  if(s.rsi){
    s.rsi.setData(chLine(d.rsi, bars));
    s.macd.setData(chLine(d.macd_line, bars));
    s.sig.setData(chLine(d.macd_signal, bars));
    s.hist.setData(bars.map((b, i) => {
      const v = d.macd_hist && d.macd_hist[i];
      return v == null ? {time: b[0] + IST_S} : {time: b[0] + IST_S, value: v, color: v >= 0 ? C.up : C.down};
    }));
    s.adx.setData(chLine(d.adx, bars));
    // the threshold the live gate actually holds ADX to: WHERE weak turns into tradeable
    if(LWC.gate) s.adx.removePriceLine(LWC.gate);
    LWC.gate = d.adx_gate == null ? null
      : s.adx.createPriceLine({price: d.adx_gate, color: C.warn, lineWidth: 1, axisLabelVisible: true,
                               lineStyle: window.LightweightCharts.LineStyle.Dashed, title: "gate"});
  }
  LWC.drawn = d; LWC.n = bars.length; LWC.view = view;
  if(fresh) chView();
  else if(LWC.keep) ts.setVisibleLogicalRange(LWC.keep);       // a rebuilt chart, the same data: the same candles
  else if(wasPinned){ ts.scrollToRealTime(); CH.pinned = true; }
  else if(keepTime) ts.setVisibleRange(keepTime);
  LWC.keep = null;
}

// The levels as price lines on the candles - redrawn only when one of them changes, not on every tick.
function chLevelsApply(d, C){
  const lv = d ? chLevels(d, openTicketFor(CH.key), C) : [];
  const sig = JSON.stringify(lv.map(a => [a.v, a.label, a.colour]));
  if(sig === LWC.lvSig) return;
  LWC.lvSig = sig;
  for(const ln of LWC.lines) LWC.s.candles.removePriceLine(ln);
  LWC.levelVals = lv.map(a => a.v);
  const LS = window.LightweightCharts.LineStyle;
  LWC.lines = lv.map(a => LWC.s.candles.createPriceLine({price: a.v, color: a.colour, lineWidth: 1,
    lineStyle: a.style === "dot" ? LS.SparseDotted : LS.Dashed, axisLabelVisible: true, title: a.label}));
}

// The newest candles, the latest at the right edge - on first load, on Reset and on a double-click: CH_VIEW of them on a
// wide chart, about one per 6 pixels on a narrow one (a phone's 350px would otherwise get 130 hairlines).
function chView(){
  if(!LWC.chart || !LWC.n) return;
  const want = Math.max(40, Math.min(CH_VIEW, Math.floor((cv.clientWidth || 800) / 6)));
  LWC.chart.timeScale().setVisibleLogicalRange({from: Math.max(0, LWC.n - want) - 0.5, to: LWC.n - 1 + 4});
  CH.pinned = true;
}
// The buttons zoom about the right edge, where the price is now; the wheel and a pinch zoom where they point.
function chartZoom(factor){
  const ts = LWC.chart && LWC.chart.timeScale(), r = ts && ts.getVisibleLogicalRange();
  if(!r) return;
  const w = Math.max(20, Math.min(600, (r.to - r.from) * factor));
  ts.setVisibleLogicalRange({from: r.to - w, to: r.to});
}
function chartReset(){ chView(); chLegend(LWC.hover); }

// Zerodha's own chart, as links: the index on the chart's toolbar; the open ticket's strike there and on the Signal
// card (the server sends them with the candles - none off Zerodha).
function chKite(d){
  const k = (d && d.kite) || {};
  const tkOpen = !!openTicketFor(CH.key);
  for(const [id, url] of [["cvkite", k.index], ["cvkite2", tkOpen && k.contract], ["tkite", tkOpen && k.contract]]){
    const a = $(id);
    if(!a) continue;
    if(url){ a.href = url; a.hidden = false; } else { a.removeAttribute("href"); a.hidden = true; }
  }
  for(const id of ["cvkite2", "tkite"])
    if($(id) && k.contract_name) $(id).title = `Zerodha's own chart of ${k.contract_name}, in a new tab`;
}

// The OHLC readout, in the bar above the chart: the candle under the pointer, else the newest.
function chLegend(readout){
  const d = CH.data, bars = (d && d.candles) || [];
  if(!bars.length){ $("cvlegend").textContent = ""; return; }
  readout = readout || bars[bars.length - 1];
  const C = {up: css("--up"), down: css("--down")};
  const f = v => v==null ? "—" : v.toLocaleString("en-IN",{maximumFractionDigits:2});
  const chg = readout[4] - readout[1];
  const pc  = readout[1] ? (chg/readout[1]*100) : 0;
  const cc  = chg >= 0 ? C.up : C.down;
  $("cvlegend").innerHTML =
    `<span class="o">${esc(d.index||"")} · ${esc(d.interval || "15m")}</span>`
  + `<span>O <b>${f(readout[1])}</b></span>`
  + `<span>H <b>${f(readout[2])}</b></span>`
  + `<span>L <b>${f(readout[3])}</b></span>`
  + `<span>C <b>${f(readout[4])}</b></span>`
  + `<span style="color:${cc}">${chg>=0?"+":""}${f(chg)} (${chg>=0?"+":""}${pc.toFixed(2)}%)</span>`
  + (CH.pinned ? "" : `<span class="o">scrolled back — press Reset</span>`);
}

// The indicator keys on a slim row of their own under the toolbar (7 Oct 2026: the readout, the keys and the buttons
// used to wrap onto three lines); RSI, MACD and ADX only where they are drawn.
function chKeys(d, C){
  const keys = $("cvkeys");
  if(!keys) return;
  if(!d){ keys.textContent = ""; return; }
  keys.innerHTML =
    `<span class="o">EMA ${d.ema_fast_len||20}<i class="key" style="display:inline-block;`
  + `margin-left:5px;background:${C.fast}"></i></span>`
  + `<span class="o">EMA ${d.ema_slow_len||50}<i class="key" style="display:inline-block;`
  + `margin-left:5px;background:${C.slow}"></i></span>`
  + `<span class="o">VWAP${INDIA_CHARTS ? " (may use profile weights)" : ""}<i class="key dash" style="display:inline-block;margin-left:5px"></i></span>`
  + (d.rsi && TAB !== "signal" ? `<span class="o">RSI ${d.rsi_len||14}<i class="key" style="display:inline-block;`
             + `margin-left:5px;background:${C.rsi}"></i></span>` : "")
  + ((d.macd_line || d.macd_hist) && TAB !== "signal"
     ? `<span class="o">MACD ${d.macd_fast||12},${d.macd_slow||26},${d.macd_sig_len||9}`
       + `<i class="key" style="display:inline-block;margin-left:5px;background:${C.macdLine}"></i></span>`
     : "")
  + (d.adx && TAB !== "signal" ? `<span class="o">ADX ${d.adx_len||14}<i class="key" style="display:inline-block;`
             + `margin-left:5px;background:${C.adx}"></i></span>` : "")
  + (d.supertrend ? `<span class="o">Supertrend ${d.supertrend_len||10},${d.supertrend_mult||2.5}`
             + `<i class="key" style="display:inline-block;margin-left:5px;background:${C.supertrend}"></i></span>` : "");
}

// Called whenever the data, the tab, the theme or the open ticket may have changed - and on every streamed tick, when
// only the newest candle moves: that is one update() to the library, not a redraw of everything.
function chartDraw(){
  const d = CH.data, bars = (d && d.candles) || [];
  chKite(d);
  if(!window.LightweightCharts){
    ocLib().then(() => chartDraw())
      .catch(() => { $("cvwait").hidden = false; $("cvwait").textContent = "The chart library could not be loaded."; });
    return;
  }
  const C = chColours();
  const mode = TAB === "signal" ? "price" : "full";
  const look = mode + "|" + [C.bg, C.ink3, C.bd, C.bdSoft, C.up, C.down, C.warn, C.fast, C.slow, C.vwap,
                             C.supertrend, C.rsi, C.macdLine, C.macdSignal, C.adx].join(",");
  if(!LWC.chart || LWC.look !== look){ chBuild(mode, C); LWC.look = look; }
  $("cvwait").hidden = bars.length > 0;
  if(!bars.length){
    if(INDIA_CHARTS){
      $("cvwait").textContent = d ? "No candles available" : "waiting for candles…";
      LWC.context.fill([],CH.tf,false,null,[]);
      LWC.orbSig = null;
      LWC.orbMarkers?.setMarkers([]);
      LWC.orbMarker = undefined;
      $("cvcpr").textContent = CH.key === "NIFTY" && CH.tf !== "1d" ? "Paper ORB 15m unavailable" : "";
      chLevelsApply(null,C);
    } else $("cvwait").textContent = "waiting for candles…";
    if(LWC.drawn){ Object.values(LWC.s).forEach(x => x.setData([])); LWC.drawn = null; LWC.n = 0; }
    $("cvlegend").textContent = "";
    chKeys(null, C);
    chBadge(null);
    return;
  }
  chLevelsApply(d, C);               // before the data: the price axis reads the levels when it fits itself
  if(LWC.drawn !== d) chFill(d, bars, C);
  else {
    // the poll moved the forming candle, or opened a new one; the library keeps the view on the newest when it was
    try{
      const row = chBar(bars.at(-1));
      LWC.s.candles.update(row);
      LWC.n = bars.length;
      if(INDIA_CHARTS){
        LWC.rows[bars.length-1] = row;
        LWC.context.update(LWC.rows);
      }
    }
    catch(e){ chFill(d, bars, C); }
  }
  chBadge(openTicketFor(CH.key));
  chLegend(LWC.hover);
  chKeys(d, C);
  try{ chCpr(bars, C); }catch(e){}
}

if(INDIA_CHARTS) setInterval(() => {
  if(LWC.drawn && CH.data) chOrb();
  LWC.context?.status(CH.failed || Date.now()-CH.at > 90000);
  if(!OC.open) return;
  OC.context?.status(OC.failed);
  if($("oclive").textContent.startsWith("Live") &&
     (Date.now()-OC.quoteAt >= 15000 || LAST?.stale || !LAST?.market_open || (OC.data?.market && OC.data.market !== LAST.market))){
    $("oclive").textContent = $("oclive").textContent.replace("Live","Last") + " · not streaming";
  }
},1000);

cv.addEventListener("dblclick", () => chartReset());
$("cvin").onclick    = () => chartZoom(1/1.3);
$("cvout").onclick   = () => chartZoom(1.3);
$("cvreset").onclick = () => chartReset();
addEventListener("resize", () => { sparkline(); heatMap(true); });

// Exness (Bitcoin and gold since 3 Oct 2026) has no options: no chain and no Greeks to show.
function venueTabs(s){
  const noOpt = !!(s && s.cfd);
  document.querySelectorAll('.tab[data-tab="chain"], .tab[data-tab="greeks"]').forEach(b => { b.hidden = noOpt; });
  if(noOpt && (TAB === "chain" || TAB === "greeks")) showTab("signal");
}
// An Exness ticket is the instrument itself, bought or sold short: "BTC BUY", not a strike and a side.
function contractName(index, strike, side, cfd){
  return cfd ? `${index} ${side === "PE" ? "SELL" : "BUY"}` : `${index} ${strike} ${side}`;
}
function render(s){
  if(!s) return;
  // Reset ONLY when CUR isn't a real index. Resetting because an index hasn't
  // loaded yet used to bounce the tab back and — far worse — show one index's
  // signal under another index's name.
  if(!CUR || !(s.order||[]).includes(CUR)) CUR=(s.order||[])[0];
  // Drop the old controls before any other renderer can return or throw.
  const panel = $("kside");
  if(panel && panel.dataset.instrument != null && (panel.dataset.instrument !== CUR || !s.indices?.[CUR])){
    panel.innerHTML = "";
    delete panel.dataset.instrument;
    KSIDE_HTML = "";
  }
  markets(s);
  if(typeof botWatchTick === "function") botWatchTick(s.bot_watch);
  greet(s);
  venueTabs(s);

  // The closing auction is its own state, not a shade of "open". Saying
  // "Market open" over an index that has held one value since 15:15 is the
  // one reading that sends you looking for a bug in the tool.
  CCY = s.currency || "INR";
  const cas = !!s.closing_auction && !s.stale;
  try{ gateTabs(); }catch(e){}
  try{ posGreeks(s); }catch(e){}
  try{ overnightWarn(s); }catch(e){}
  $("beat").className = "beat" + (!stateLost && s.market_open && !s.stale && !cas ? " live" : "");
  const sn = s.session_note;
  $("mkt").textContent = stateLost ? "connection lost" : s.stale ? "feed down"
    : (cas ? "Closing auction" : (s.market_open ? "Market open"
       : sn ? (sn.kind === "special" ? "Special session" : "Closed · " + sn.short) : "Market closed"));
  $("mkt").title = stateLost ? "" : cas
    ? "From 15:15 every constituent is in NSE's closing auction, so the index "
      + "holds one value until the closing prices publish around 15:35. "
      + "Options trade until 15:40, so an open ticket is still tracked."
    : (!s.market_open && sn ? sn.title + ". " + sn.text : "");
  $("upd").textContent = s.updated ? s.updated+" IST" : "—";
  // Which market this session is in. Shown always, not only when there is a
  // choice: on a screen where every number is a currency, "which market am I
  // looking at" should never be something you infer from the ticker names.
  const sw = $("mktsw");
  if(sw){
    if(s.market_label){
      sw.style.display = "inline-flex";
      const multi = s.markets && s.markets.length > 1;
      sw.title = multi ? "Switch market" : "This server runs one market";
      sw.disabled = !multi;
      // Rebuilt only when the option list itself would actually differ - not on every
      // poll, which would otherwise drop whatever the dropdown was mid-click on.
      const opts = Object.entries(s.market_options || {});
      const key = opts.map(([k]) => k).join(",") + "|" + s.market;
      if(sw.dataset.key !== key){
        sw.dataset.key = key;
        sw.innerHTML = opts.map(([k, label]) =>
          `<option value="${esc(k)}"${k === s.market ? " selected" : ""}>${esc(label)}</option>`).join("");
      }
    } else sw.style.display = "none";
  }
  // The redesign's switch in the menu bar (16 Oct 2026, the user: "dont mix crypto and indian market"): the two
  // markets as one control you can always see, the one you are in lit - it posts to /market like the selects do.
  const ms = $("mseg");
  if(ms){
    const opts = Object.entries(s.market_options || {});
    ms.hidden = opts.length < 2;
    const key = opts.map(([k]) => k).join(",") + "|" + s.market;
    if(!ms.hidden && ms.dataset.key !== key){
      ms.dataset.key = key;
      ms.innerHTML = opts.map(([k, label]) => `<button type="button" data-mseg="${esc(k)}" aria-pressed="${k === s.market}">`
        + `${esc(({nse_index: "Indian markets", crypto: "Crypto & Gold"})[k] || label)}<small>${k === "crypto" ? "$" : "&#8377;"}</small></button>`).join("");
    }
  }
  const sm = $("sidemkt");
  if(sm){
    sm.hidden = !s.market_label;
    const multi = s.markets && s.markets.length > 1;
    sm.title = multi ? "Switch market" : "This server runs one market";
    sm.disabled = !multi;
    const opts = Object.entries(s.market_options || {});
    const key = opts.map(([k]) => k).join(",") + "|" + s.market;
    if(sm.dataset.key !== key){
      sm.dataset.key = key;
      sm.innerHTML = opts.map(([k, label]) =>
        `<option value="${esc(k)}"${k === s.market ? " selected" : ""}>${esc(label)}</option>`).join("");
    }
  }
  // Needing to connect and having a broken feed are different problems with
  // different fixes, so they are different notices — and only ever one of
  // them, because "connect your account" also explains the missing data.
  const needs = !!s.needs_connect;
  const br = s.broker || {name: "Zerodha", connect_url: "/connect", connected: !needs};
  $("connect").style.display = needs ? "flex" : "none";
  $("connectmsg").textContent = (s.kite && s.kite.detail) || "";
  // The chip names this market's own venue - Zerodha on the Indian indices,
  // Delta Exchange on Bitcoin - never Zerodha over a crypto page.
  // With the venue connected, the chip carries the account's own money too:
  // what is available for a premium (the user asked to see it, 20 Sep 2026).
  const fundsText = br.funds && br.funds.kind && br.funds.balance != null
    ? ` · ${String(br.funds.kind).toUpperCase()} $${num(br.funds.balance, 2)}`
    : br.funds && br.funds.available != null ? ` · ${fundsLabel(br.funds)} available` : "";
  $("kite").textContent = br.connected ? br.name + fundsText : "Connect " + br.name;
  $("kite").href = br.connect_url === null ? "#" : (br.connect_url || "/connect");
  $("kite").style.color = needs ? "#b07d15" : "";
  // The chip was never shown at all (display:none with nothing to reveal it),
  // so on the Bitcoin market there was no way to reach the Delta page - the
  // user's report on 20 Sep 2026. Shown whenever the venue is not Zerodha,
  // and on the Indian indices when Zerodha needs connecting.
  // Whenever a venue is known: on the Indian indices it carries the Kite
  // cash, on Bitcoin the Delta wallet (the user's report, 20 Sep 2026: the
  // Zerodha balance was fetched but the chip that shows it stayed hidden).
  $("kite").style.display = br.name ? "" : "none";
  $("stale").style.display = (!needs && s.stale) ? "flex" : "none";
  $("stalemsg").textContent = s.feed==="expired"
    ? "Zerodha clears access tokens every morning and today's has not been renewed."
    : (br.name === "Zerodha" ? "The connection to Zerodha is not returning data."
                             : "The crypto price feed is not returning data.");

  const r=s.indices?.[CUR];
  if(!r){ blank("No data yet for "+CUR,
      s.error ? "Last error — "+s.error.split("\n")[0]
              : "Still loading this index. Each is fetched in turn, so this can take a few seconds after startup."); return; }

  const bull=r.bias==="BULLISH", bear=r.bias==="BEARISH";
  // The signal card glows in the signal's colour, and so does the 3D scene.
  { const sc = $("sigcard"); if(sc){ sc.dataset.bias = bull ? "up" : bear ? "down" : ""; sc.dataset.state = ""; } }
  // Exness is the instrument itself, bought or sold - never an option side.
  $("bias").textContent = r.cfd ? (bull?"Buy":bear?"Sell":"No trade") : (bull?"Buy CE":bear?"Buy PE":"No trade");
  $("bias").style.color = bull?"var(--up)":bear?"var(--down)":"var(--ink-3)";
  if(r.confidence && r.confidence!=="N/A"){
    $("conftag").style.display="inline-flex";
    $("conftag").className="tag "+(bull?"up":bear?"down":"flat");
    $("conftag").textContent = r.rule
      ? (r.rule.tag || `${r.rule.label} · every vote agrees${r.rule.forward_test ? " · forward test" : ""}`)
      : (bull||bear? (s.cfd ? (r.option_type==="CE"?"Buy":"Sell")
                            : r.strike+" "+(r.option_type==="CE"?"Call":"Put"))+" · ":"")+r.confidence+" confidence";
  } else $("conftag").style.display="none";

  // The contract this signal names, on the button that opens its own chart - or, with a ticket running, the TICKET's
  // contract (the one actually held; the signal may name another strike by now). One button: the contract line under
  // the figures no longer carries a second one (16 Oct 2026).
  {
    const ob = $("ocopen");
    if(ob){
      const tko = ((s.tickets||{})[CUR]||{}).ticket;
      const held = !!(tko && tko.open && !tko.cfd && tko.strike != null && tko.option_type);
      const has = held || ((bull || bear) && r.strike != null && !!r.option_type);
      if(!has) clearSignalChart();
      else {
        ob.style.display = "";
        ob.dataset.k = CUR;
        ob.dataset.strike = String(held ? tko.strike : r.strike);
        ob.dataset.side = held ? tko.option_type : r.option_type;
        ob.dataset.expiry = (held ? tko.expiry : r.expiry) || "";
      }
    }
  }

  // The expiry of the contract in play - the open ticket's own when one is
  // running, since that is the contract actually being tracked.
  {
    const tkOpen = ((s.tickets||{})[CUR]||{}).ticket;
    const running = !!(tkOpen && tkOpen.open);
    const ex = expiryText(running && tkOpen.expiry ? tkOpen.expiry : r.expiry);
    const et = $("exptag");
    // Always shown when known - with no signal it is the nearest expiry the
    // tool would use, which is still worth knowing before one arrives.
    if(ex){
      et.style.display = "inline-flex";
      et.className = "tag " + (ex.includes("today") ? "warn" : "flat");
      et.textContent = (bull || bear || running ? "Expiry " : "Nearest expiry ")
                     + ex + (running ? " · your ticket" : "");
    } else et.style.display = "none";
  }

  // With a call in force the risk box says the risk (its "You risk" figure, and for an open ticket the TICKET's stop -
  // this line read the live signal's, which can differ once the ticket's stop has stepped up); the line is kept for
  // what holds a signal back.
  $("reason").innerHTML = (bull||bear) ? ""
    : ((r.blockers&&r.blockers.length) ? esc(r.blockers.join("  ")) : esc(r.action||""));

  const tr=r.trend||{}, dc=tr.day_change, dp=tr.day_change_pct;
  // Exness quotes two prices - Sell (bid, what its chart draws) and Buy (ask); the tool works on the
  // middle of them. All three are shown, so the number matches what is on the Exness screen.
  const exPrice = r.cfd
    ? tile("Mid price", num(r.spot, 2), (r.cfd_bid != null && r.cfd_ask != null)
           ? `Exness Sell ${num(r.cfd_bid, 2)} · Buy ${num(r.cfd_ask, 2)}` : CUR)
    : null;
  const ruleTiles = !!r.rule;
  $("tiles").innerHTML =
    (exPrice || tile("Index price", num(r.spot), CUR)) +
    tile("Day move", (dc==null?"—":(dc>0?"+":"")+num(dc,0)), dp==null?"":(dp>0?"+":"")+dp+"% since open",
         dc>0?"var(--up)":dc<0?"var(--down)":"") +
    tile("Trend strength", r.adx==null?"—":r.adx, r.adx==null?"":ruleTiles?"not a gate in this rule"
         :(r.adx_ok?"above the 20 gate":"below the 20 gate"),
         r.adx==null||ruleTiles?"":(r.adx_ok?"var(--up)":"var(--warn)")) +
    (ruleTiles
      ? tile("Reward : risk", r.rule.target_r + ":1", "target over stop, fixed by the rule")
      : tile("Reward : risk", r.reach_to_risk==null?"—":r.reach_to_risk+":1",
         roomSub(r),
         r.reach_to_risk==null?"":(r.reach_to_risk>=2?"var(--up)":r.reach_to_risk<0.6?"var(--down)":"var(--warn)"))) +
    // The rule uses neither of the next two: no reward:risk gate, no Supertrend stop.
    (ruleTiles ? "" : 
    // A DIFFERENT gate from the tile above (see rrBox's own note on the difference) -
    // tickets.py's _reward_hold(): room to run all the way to T3, over the stop. Used
    // to have nowhere to be seen except inside a LOW REWARD hold message - the user,
    // 30 Sep 2026, after raising crypto's own bar: "signal card [says 1x]" - that was
    // the OTHER tile; this one is the one that actually moved.
    tile("Ticket gate", r.ticket_gate_ratio==null?"—":r.ticket_gate_ratio.toFixed(2)+":1",
         r.ticket_gate_need==null?"":"needs "+r.ticket_gate_need+":1",
         r.ticket_gate_ratio==null?"":(r.ticket_gate_ratio>=r.ticket_gate_need?"var(--up)":"var(--down)")) +
    // Not an entry input - carries no vote, same as the chart's own line (see
    // supertrendLine()). Shown because it quietly drives a real ticket's stop
    // once T1 is touched (config.TRAIL_AFTER_T1_SUPERTREND, tickets.py's
    // _check_price()) - the user, 2 Oct 2026: "where can i see the supertrend".
    tile("Supertrend", r.supertrend==null?"—":num(r.supertrend),
         r.supertrend==null?"":"stop follows this once T1 is touched",
         r.supertrend==null?"":(r.spot>r.supertrend?"var(--up)":"var(--down)")));

  const tstate = (s.tickets||{})[CUR] || null;
  ticketBox(r, tstate);
  liveBox(s);
  dashBulkBox(s);
  ladder(r, tstate && tstate.ticket);
  riskBox(r, tstate && tstate.ticket, s.session);
  rrBox(r, tstate && tstate.ticket);
  kiteSide(s);
  if(TAB === "chain") chainFetch();
  if(TAB === "news") newsFetch();
  recapDraw(s);
  if(TAB === "home") homeDraw(s);
  if(TAB === "gates") gatesDraw(s);
  if(TAB === "positions") posPane(s);
  if(TAB === "tradeset") lotsDash(s);

  $("trend").textContent = tr.label||"—";
  $("trend").style.color = tr.direction==="UP"?"var(--up)":tr.direction==="DOWN"?"var(--down)":"var(--ink-2)";
  $("trendsub").textContent = [
      tr.adx!=null ? "ADX "+tr.adx : null,
      tr.momentum ? "momentum "+tr.momentum : null,
      tr.displacement_atr!=null ? "moved "+tr.displacement_atr+" ATR in the last 14 bars" : null
    ].filter(Boolean).join(" · ");
  if(tr.stalled) $("trend").style.color = "var(--warn)";
  const rp = tr.range_pos_pct;
  $("trendtiles").innerHTML =
    tile("Day range", tr.day_low==null?"—":num(tr.day_low,0)+" – "+num(tr.day_high,0),
         tr.range_pos_pct==null?"":"now "+tr.range_pos_pct+"% up the range") +
    tile("Where it is now", rp == null ? "—"
           : `<span class="rngbar"><i style="left:${Math.max(0, Math.min(100, rp))}%"></i></span>`,
         rp == null ? "" : `low ${num(tr.day_low,0)} · ${rp}% of the way up · high ${num(tr.day_high,0)}`) +
    tile("Versus VWAP", r.vwap_gap==null?"—":(r.vwap_gap>0?"+":"")+num(r.vwap_gap,0),
         "points from today's average price",
         r.vwap_gap>0?"var(--up)":r.vwap_gap<0?"var(--down)":"");

  const w=(s.why||{})[CUR];
  gauges(r, w);
  roomRun(r);
  try{ if(TAB === "chain" && OC_LAST && OC_LAST.index === CUR) ocSellersDraw(OC_LAST); }catch(e){}   // its price line, live
  sigCpr(r);
  try{ xrayAll(s); }catch(e){}
  ringBox(r);
  if(w){
    // Glyph + name + sentence: identity never rests on colour alone.
    let rows=(w.votes||[]).map(v=>{
      const m=v.vote===null?["–","var(--ink-3)"]:v.vote>0?["▲","var(--up)"]:v.vote<0?["▼","var(--down)"]:["–","var(--ink-3)"];
      return `<div class="wrow"><div class="g" style="color:${m[1]}">${m[0]}</div>
        <div class="n">${esc(v.name)}</div><div class="t">${esc(v.text)}</div></div>`;
    }).join("");
    if(w.gate&&w.gate.text){
      const ok=w.gate.ok===true;
      rows+=`<div class="wrow"><div class="g" style="color:${ok?"var(--up)":"var(--down)"}">${ok?"✓":"✕"}</div>
        <div class="n">Gate</div><div class="t">${esc(w.gate.text)}</div></div>`;
    }
    rows+=`<div class="wrow verdict"><div class="g" style="color:var(--accent)">=</div>
      <div class="n">Verdict</div><div class="t">${esc(w.verdict||"")}</div></div>`;
    (w.levels||[]).forEach((l,i)=>{
      rows+=`<div class="wrow"><div class="g" style="color:var(--warn)">${i?"·":"▸"}</div>
        <div class="n">${i?"":"Levels"}</div><div class="t">${esc(l)}</div></div>`;
    });
    $("why").innerHTML=rows;
  }

  chartWant(CUR);
  sparkline();
  heatMap();

  const rec=s.record||{};
  $("record").innerHTML = rec.n
    ? `<div class="rec">
        ${tile("Trades", rec.n, rec.first+" → "+rec.last)}
        ${tile("Reached T1", rec.t1+"%","")}
        ${tile("Reached T2", rec.t2+"%","")}
        ${tile("Stopped out", rec.sl+"%","at a loss")}
        ${rec.trailed ? tile("Trailed out", rec.trailed+"%","stop had moved up - closed in profit") : ""}
        ${rec.net!=null?tile("Net",money(rec.net,false),
            rec.wins+" wins / "+rec.losses+" losses",
            rec.net>=0?"var(--up)":"var(--down)"):""}
       </div>`
    : `<p style="color:var(--ink-3);font-size:13px;margin:0">No completed trades recorded yet.
       This fills in as signals close, and it shows losses as well as wins.</p>`;
}

// ------------------------------------------------------------ market map
// Each constituent sized by its index weight and coloured by its move today.
// The layout arrives already computed — squarify() lives in market_map.py and
// is the same code the desktop window uses, so there is one implementation of
// that arithmetic rather than two that drift apart.
//
// The colour ramp is built here rather than server-side because it belongs to
// this page's palette: market_map.heat_colour() answers in the desktop app's
// dark theme, and a dark tile on a white card would look like a bug.
function heat(pct){
  if(pct == null) return "#1b1b20";
  const p = Math.max(-2, Math.min(2, pct)) / 2;
  // Toward white at zero, so "barely moved" reads as barely coloured.
  const mix = (a, b, t) => Math.round(a + (b - a) * t);
  const [r0,g0,b0] = [30,30,36];
  // The SAME up/down the rest of the screen uses — var(--up) #4caf50 and
  // var(--down) #ff5722 — as literals, because a canvas-free gradient cannot
  // read a CSS variable. They were left as the old light-theme pair, so a
  // falling stock in the map was a different red from a falling number six
  // inches above it. If the theme's up/down ever change, change these too.
  const [r1,g1,b1] = p >= 0 ? [43,224,138] : [239,85,112];
  const t = Math.abs(p);
  return `rgb(${mix(r0,r1,t)},${mix(g0,g1,t)},${mix(b0,b1,t)})`;
}

let MAPKEY = null, MAPAT = 0;

async function heatMap(force){
  const box = $("mapwrap");
  if(!box) return;
  const w = Math.round(box.clientWidth), h = Math.round(box.clientHeight);
  if(!force && CUR === MAPKEY && Date.now() - MAPAT < 2000) return;
  MAPKEY = CUR; MAPAT = Date.now();
  $("mapidx").textContent = CUR || "—";
  let d;
  // The screener and the sector panel read the same constituents, so the
  // fetch happens even when the map itself is put away - with a nominal box,
  // since nothing is being laid out.
  const blind = box.hidden || w < 40;
  try{
    d = await (await fetch(`/api/map/${encodeURIComponent(CUR)}?w=${blind?600:w}`
                           + `&h=${blind?400:h}`, {cache:"no-store"})).json();
  }catch(e){ return; }
  if(d.index !== CUR) return;              // the user switched mid-flight
  MAPDATA = d;
  screenDraw(); sectorDraw(); moverDraw(); pulseDraw(); sigMovers();
  if(blind) return;

  if(!d.tiles || !d.tiles.length){
    box.innerHTML = `<div style="display:flex;height:100%;align-items:center;
      justify-content:center;color:var(--ink-3);font-size:13px;padding:20px;
      text-align:center">${d.ready
        ? "Waiting for the first tick on the constituents."
        : "Connect Zerodha to stream the constituents."}</div>`;
    $("mapbreadth").textContent = "";
    return;
  }

  box.innerHTML = d.tiles.map(t => {
    const bg = heat(t.pct);
    // Dark text on pale tiles, white on saturated ones, so the label stays
    // readable at both ends of the ramp instead of only in the middle.
    const strong = t.pct != null && Math.abs(t.pct) > 0.8;
    const size = t.w < 34 || t.h < 20 ? "mini" : (t.w < 62 || t.h < 32 ? "tiny" : "");
    const pct = t.pct == null ? "—"
              : (t.pct >= 0 ? "+" : "\u2212") + Math.abs(t.pct).toFixed(2) + "%";
    return `<div class="mtile ${size}" title="${esc(t.sym)} \u00b7 ${esc(t.sector)}`
         + ` \u00b7 ${t.weight}% of the index \u00b7 ${pct}"`
         + ` style="left:${t.x}px;top:${t.y}px;width:${t.w}px;height:${t.h}px;`
         + `background:${bg};color:${strong ? "#fff" : "var(--ink-2)"}">`
         + `<b>${esc(t.sym)}</b><i>${pct}</i></div>`;
  }).join("");

  const b = d.breadth;
  $("mapbreadth").innerHTML = b
    ? `<b>${b.up}</b> up \u00b7 <b>${b.down}</b> down`
      + (b.flat ? ` \u00b7 <b>${b.flat}</b> flat` : "")
      + ` &nbsp;|&nbsp; weighted <span class="w" style="color:${
          b.weighted>0?"var(--up)":b.weighted<0?"var(--down)":"var(--ink-2)"}">`
      + `${b.weighted>=0?"+":"\u2212"}${Math.abs(b.weighted).toFixed(2)}%</span>`
      + ` &nbsp;|&nbsp; ${b.known} of ${b.total} streaming`
    : "Waiting for ticks.";
}

// -------------------------------------------------------- world markets
// Rendered twice into the same track. The animation slides it exactly half
// its width, so the copy lands where the original started and the loop has
// no visible seam. Refreshed on the server's own minute, not the page's.
function renderTicker(rows){
  if(!rows || !rows.length) return;
  // Roughly six seconds of travel per item, so adding markets makes the strip
  // longer rather than faster.
  // A market in two blocks (Bitcoin is a coin and a world market) is shown once, in the first.
  const seen = new Set();
  rows = rows.filter(r => !seen.has(r.label) && seen.add(r.label));
  $("tkt").style.setProperty("--tkdur", (rows.length * 6) + "s");
  let group = null;
  const one = rows.map(r => {
    let sep = "";
    if(r.group && r.group !== group){
      // No divider before the first block — it would read as a stray label.
      if(group !== null) sep = `<span class="tk-sep">${r.group === "crypto" ? "CRYPTO" : "WORLD"}</span>`;
      group = r.group;
    }
    const up = r.pct == null ? 0 : r.pct;
    const col = up > 0 ? "var(--up)" : up < 0 ? "var(--down)" : "var(--ink-3)";
    const chg = r.change == null ? ""
      : `<span class="c" style="color:${col}">${r.change>=0?"+":"\u2212"}`
        + `${Math.abs(r.change).toLocaleString("en-IN", {maximumFractionDigits: Math.max(3, r.dp || 0)})}`
        + (r.pct==null?"":` (${r.pct>=0?"+":"\u2212"}${Math.abs(r.pct).toFixed(2)}%)`)
        + `</span>`;
    return sep + `<span class="tk"><i class="dot" style="background:${col}"></i>`
         + `<span class="n">${esc(r.label)}</span>`
         + `<span class="p">${r.price.toLocaleString("en-IN",
              {minimumFractionDigits:r.dp,maximumFractionDigits:r.dp})}</span>`
         + `${chg}</span>`;
  }).join("");
  $("tkt").innerHTML = one + one;      // the seamless half
}

async function markets_(){
  // India's strip is the Indian indices, sectors and India VIX, then the world. The crypto screen's is the
  // coins, then the world: an Indian index is not context for a coin, so it is never fetched there. Home
  // still wants the world block alone (MKT_ROWS), or it once printed NIFTY 50 at the top of a Bitcoin desk.
  const crypto = !!(LAST && LAST.market === "crypto");
  try{
    const d = await (await fetch("/api/markets" + (crypto ? "?group=crypto,world" : ""),
                                 {cache:"no-store"})).json();
    MKT_ROWS = crypto ? d.rows.filter(r => r.group === "world") : d.rows;
    renderTicker(d.rows);
    if(TAB === "home") homeDraw(LAST);
    if(TAB === "gates") gatesDraw(LAST);
  }catch(e){}
}

// The name in the greeting. Accounts here are email addresses and nobody has
// given us a display name, so the local part is the closest thing to one —
// and it is what the person typed, which beats inventing a formatting rule
// for somebody else's name.
function greet(s){
  const who = $("who");
  const email = s && s.user;
  if(!email){ who.textContent = "—"; return; }
  who.textContent = email.split("@")[0];
  who.title = email;
  const su = $("sideuser");
  if(su){ su.textContent = email.split("@")[0]; su.title = email; }
  try{ accountDraw(s); }catch(e){}
  const k = s.kite || {};
  // Crypto needs no broker and trades none of the three indices, so the
  // Zerodha line and the index names would both be describing the wrong screen.
  if(s.market === "crypto" && s.venue === "exness"){
    const gold = (s.order || []).includes("GOLD");
    $("said").textContent = (gold ? "Bitcoin and gold" : "Bitcoin")
                          + " from Exness, bought or sold in dollars around the clock - paper tickets unless you "
                          + "switch live orders on for your own Exness account.";
    const bs = $("brandsub"); if(bs) bs.textContent = (gold ? "BTC · Gold" : "BTC") + " · Exness · 24/7";
    return;
  }
  if(s.market === "crypto"){
    const gold = (s.order || []).includes("GOLD");        // gold is switched off; this reads what the market really lists
    $("said").textContent = (gold ? "Bitcoin and gold options" : "Bitcoin options")
                          + " on Delta Exchange India, priced live in dollars - one screen, around the clock.";
    const bs = $("brandsub"); if(bs) bs.textContent = (gold ? "BTC · Gold" : "BTC") + " · Delta Exchange · 24/7";
    return;
  }
  $("said").textContent = k.connected
    ? (k.user_id ? `Connected to Zerodha as ${"\u2022\u2022\u2022\u2022" + String(k.user_id).slice(-2)}. Nifty, Bank Nifty and `
                 + `Sensex — one screen for the session.`
                 : "Connected to Zerodha. Nifty, Bank Nifty and Sensex — one "
                 + "screen for the session.")
    : "Connect your Zerodha account to see live signals.";
}

// A fetch that gives up: an answer that never comes must not hold the next poll back for ever.
function fetchWithin(url, ms){
  const c = typeof AbortController === "function" ? new AbortController() : null;
  const t = c ? setTimeout(() => c.abort(), ms) : null;
  return fetch(url, {cache: "no-store", signal: c ? c.signal : undefined}).finally(() => { if(t) clearTimeout(t); });
}
// Each poll waits for its last answer before asking again. They did not: on a slow phone connection the 250 ms price
// poll and the 3 s state poll piled up requests, and their answers arrived in bursts, out of order, each redrawing the
// whole page - the page stalled and could not be scrolled (the user, 30 Oct 2026, on a phone's Signal tab).
let TICK_BUSY = false, PRICE_BUSY = false;
async function tick(){
  if(TICK_BUSY) return;
  TICK_BUSY = true;
  const revision = liveRevision;
  try{
    const response = await fetchWithin("/api/state", 15000);
    if(!response.ok) throw Error("State unavailable");
    const next = await response.json();
    if(!Array.isArray(next?.order) || !next.indices || typeof next.indices !== "object" || Array.isArray(next.indices))
      throw Error("Invalid state");
    // An overlapping poll may predate a confirmed setting change. Keep
    // the POST snapshot until a poll started after its acknowledgement.
    if(revision !== liveRevision) next.live = LAST.live;
    LAST = next;
    stateLost = false;
    render(LAST);
  }catch(e){
    stateLost = true;
    $("mkt").textContent="connection lost"; $("mkt").title=""; $("beat").className="beat";
  }
  finally{ TICK_BUSY = false; }
}

// ---------------------------------------------------------------- ticks
// The prices, on their own timer. The full state is three recommendations and
// their reasoning and only changes when the analysis runs; the prices change
// several times a second. Asking for them separately is what makes the spot
// and the premium move here the way they move in the desktop app, instead of
// stepping once every poll.
async function priceTick(){
  if(PRICE_BUSY) return;
  PRICE_BUSY = true;
  try{ await priceTickOnce(); }
  finally{ PRICE_BUSY = false; }
}
function sameTicket(cur, tk){
  // Both endpoints publish full tickets. An incomplete tick cannot
  // establish the lifecycle state or safely replace the held premium.
  return !!cur?.trade_id && cur.trade_id === tk?.trade_id &&
    typeof tk.open === "boolean" && !!tk.status &&
    cur.index === tk.index && cur.strike === tk.strike &&
    cur.option_type === tk.option_type && cur.expiry === tk.expiry;
}
async function priceTickOnce(){
  // Used to pause here while document.hidden - "a background tab is not
  // watching". Asked to be removed on 22 Sep 2026: a window that is visibly
  // on screen but not the OS's frontmost one (a second monitor, a window
  // beside another app) also reads hidden in most browsers, so the fast tick
  // was pausing on screens the user plainly was watching, and only the 3 s
  // full-state poll (tick(), which never checked this) kept moving - looking
  // like everything had slowed down rather than stopped. This is the user's
  // own server, not a rate-limited third party, so polling a tab nobody is
  // looking at costs nothing worth trading this away for.
  let t;
  // A failed poll is itself news. Returning quietly left the tag reading
  // "Live" over prices that had stopped arriving the moment the server or the
  // network went away - the exact claim the tag exists to avoid making.
  const k = CUR || "";
  const snapshot = LAST;
  try{
    const response = await fetchWithin("/api/tick?k=" + encodeURIComponent(k) + "&at="
                                       + encodeURIComponent(READAT[k] || ""), 8000);
    if(!response.ok) throw Error("Tick unavailable");
    t = await response.json();
    if(!t || typeof t !== "object" || Array.isArray(t)) throw Error("Invalid tick");
  }
  catch(e){ CH.spot = null; feedTag(false, null); return; }
  // A state replacement also invalidates unkeyed contract prices.
  if(snapshot !== LAST) return;
  LIVE = t;
  if(!LAST || !LAST.indices) return;

  // Merge the streamed prices into the state the page renders from, then
  // render normally. Patching individual cells was quicker but it only moved
  // the two numbers it knew about — the ladder, the tiles and the progress
  // bars all still stepped once every thirty seconds, which is exactly what
  // "the rest of it isn't live" meant.
  let changed = false;
  // The indicators, the gate and the trend, as soon as the server recomputes
  // them - before the prices below, which are fresher still and win.
  const rd = t.reading;
  if(rd && rd.index && LAST.indices[rd.index] && rd.public){
    Object.assign(LAST.indices[rd.index], rd.public);
    if(LAST.why) LAST.why[rd.index] = rd.why;
    READAT[rd.index] = rd.at;
    changed = true;
  }
  for(const [k, px] of Object.entries(t.spots||{})){
    const r = LAST.indices[k];
    if(r && px != null && r.spot !== px){ r.spot = px; changed = true; }
  }
  // Two sources of a premium, and the ticket's wins: an open ticket is tracked
  // on its own frozen strike, while `ltp` is whatever strike is being suggested
  // right now. Applying the suggestion over a live ticket would quote a
  // different contract under the ticket's own numbers.
  for(const [k, px] of Object.entries(t.ltp||{})){
    const r = LAST.indices[k];
    if(r && px != null && r.ltp !== px){ r.ltp = px; changed = true; }
  }
  for(const [k, px] of Object.entries(t.premium||{})){
    if(!sameTicket(LAST.tickets?.[k]?.ticket, t.tickets?.[k])) continue;
    const r = LAST.indices[k];
    if(r && px != null && r.ltp !== px){ r.ltp = px; changed = true; }
  }
  for(const [k, tk] of Object.entries(t.tickets||{})){
    if(!tk || !LAST.tickets || !LAST.tickets[k]) continue;
    const cur = LAST.tickets[k].ticket;
    if(sameTicket(cur, tk)){
      if(cur.now !== tk.now || cur.pnl !== tk.pnl || cur.open !== tk.open || cur.status !== tk.status
         || cur.sl_hit !== tk.sl_hit || JSON.stringify(cur.hit) !== JSON.stringify(tk.hit)) changed = true;
      cur.now = tk.now; cur.pnl = tk.pnl;
      cur.hit = tk.hit; cur.hit_time = tk.hit_time;
      cur.sl_hit = tk.sl_hit; cur.sl_hit_time = tk.sl_hit_time;
      cur.status = tk.status; cur.open = tk.open;
    }
  }
  // The candle currently being built. Without this the chart's right-hand
  // edge froze for fifteen minutes at a time while every number around it
  // moved — the bar was only ever redrawn when a finished one was fetched.
  if(INDIA_CHARTS) chartTick(t);
  else {
    const bar = (t.bar||{})[CH.key];
    if(bar && CH.data && CH.data.candles && CH.data.candles.length){
      const bars = CH.data.candles, last = bars[bars.length-1];
      if(last[0] === bar.t){                       // same bar, still forming
        last[1]=bar.o; last[2]=bar.h; last[3]=bar.l; last[4]=bar.c;
      } else if(bar.t > last[0]){                  // a new bar has opened
        bars.push([bar.t, bar.o, bar.h, bar.l, bar.c, null]);
      }
      chartDraw();
    }
  }
  // One writer per element. This used to set #upd and #beat, both of which
  // render() also sets from the market's state - so every 250ms poll and every
  // 3s render overwrote each other and the corner flickered between the clock
  // and the word "live". The feed gets its own tag and nothing else touches it.
  feedTag(t.live, t.age, t.price_note);

  if(changed) render(LAST);
  aiTick(t);
  // The chain's strikes stream as well. render() asks for the chain only when
  // the index itself moved, so while its tab is open it is asked here too.
  if(TAB === "chain") chainFetch();

  // A target reached on a tick changes more than a price — the ticket may
  // have closed and the day's totals moved with it, and only the full state
  // knows that.
  const tk = (t.tickets||{})[CUR];
  if(sameTicket(LAST.tickets?.[CUR]?.ticket, tk)){
    const sig = JSON.stringify([tk.hit, tk.sl_hit, tk.open]);
    if(LASTHIT !== null && sig !== LASTHIT) tick();
    LASTHIT = sig;
  }
}
let LIVE = null, LASTHIT = null, READAT = {};
// The screen counts one currency and must never guess which. Crypto premiums
// are dollars per contract; index premiums are rupees per lot. Printing one
// behind the other's sign is a wrong number that looks like a right one, and
// nothing on the page would give it away.
let CCY = "INR";
function ccySym(){ return CCY === "USD" ? "$" : "\u20b9"; }
function ccyLocale(){ return CCY === "USD" ? "en-US" : "en-IN"; }
function money(v, signed){
  // A figure that rounds to nothing is "$0", never "-$0" or "+$0"; dollars under 10 go to the cent, or an Exness
  // ticket's few dollars read "-$0" (the user, 7 Oct 2026: "check the whole tool for messy numbers").
  const a = Math.abs(v);
  const cents = CCY === "USD" && a < 10 && Math.round(a * 100) > 0;
  const n = cents ? a.toLocaleString("en-US", {minimumFractionDigits: 2, maximumFractionDigits: 2})
                  : Math.round(a).toLocaleString(ccyLocale());
  const zero = !cents && Math.round(a) === 0;
  const sign = signed === false || zero ? "" : (v >= 0 ? "+" : "\u2212");
  return sign + ccySym() + n;
}
// Dollars to the cent - an Exness ticket at 0.01 lot moves a few dollars, which whole-dollar
// rounding would flatten to "+$3".
function money2(v){
  return (v >= 0 ? "+" : "\u2212") + "$" + num(Math.abs(v), 2);
}
// Written on every poll, so it only touches the DOM when something actually
// changed - otherwise this is four needless mutations a second.
let FEEDSTATE = null;
function feedTag(live, age, note){
  const el = $("feed");
  if(!el) return;
  // Silence is only a fault while the market is trading. After the close the
  // ticks stop because there is nothing to send, and "Stalled" in amber next
  // to "Market closed" reads as a broken tool rather than an ended day. The
  // auction counts as trading here: options are still printing.
  const trading = !!(LAST && LAST.market_open);
  // Exness: MetaApi asked for a pause - say so, with when it ends, rather than
  // a bare "Stalled" that reads as a broken tool (4 Oct 2026).
  const paused = !!note && !live && trading;
  const label = live ? "Live" : paused ? "Paused" : (age != null && trading ? "Stalled" : "Idle");
  const cls = "feedtag" + (live ? " on" : (age != null && trading ? " off" : ""));
  // The age only enters the signature while stalled, where it is the whole
  // point of the tooltip; when live it would rewrite this four times a second.
  const sig = label + "|" + cls + "|" + (live || age == null ? "" : Math.round(age)) + "|" + (paused ? note : "");
  if(sig === FEEDSTATE) return;
  FEEDSTATE = sig;
  el.textContent = label;
  el.className = cls;
  el.title = paused ? note + ". The numbers on screen are the last ones received."
    : live ? "Prices are streaming from Zerodha's tick socket."
    : (age == null ? "No tick socket yet."
       : !trading ? "The session is over, so there is nothing left to stream. "
                    + "These are the closing numbers."
       : "No tick for " + Math.round(age) + "s \u2014 the socket is open but "
         + "nothing is arriving. The numbers on screen are the last ones sent.");
}
$("honest").innerHTML="A three-year backtest of the current rules, priced as options after "+
  "Zerodha's charges and slippage, came out slightly positive on Nifty and Sensex - on "+
  "modelled prices rather than real fills, with most of the profit on expiry days and a "+
  "worst drawdown of about \u20b91 lakh per lot in the latest year. It is published so it "+
  "can be checked, not because it is known to work. "+
  '<a class="honestlink" href="/results" style="color:inherit;text-decoration:underline">The figures.</a>';
tick(); setInterval(tick,3000);
// Prices, four times a second. The server reads them straight out of the
// tick socket and answers in ~20ms, so the poll interval was the only
// thing left standing between the exchange and the screen.
priceTick(); setInterval(priceTick,250);
markets_(); setInterval(markets_,60000);
addEventListener("resize",()=>{clearTimeout(window._rz);
  window._rz=setTimeout(()=>render(LAST),260)});
</script>
<script>
// ============================================================ workspace
// Borrowed from OpenTerminal: panels you can put away, and one keystroke that
// gets you anywhere. Not its drag-and-resize grid - this screen has an order
// that was chosen (signal first, reasoning last) and a layout engine would
// mostly be a way to break it - but the useful half of the idea is here:
// hide what you do not use, and it stays hidden on your next visit.
const PANELS = [["signal","Signal card"], ["trend","Trend, day move, confidence"],
                ["chart","Price chart"], ["record","Track record"],
                ["range","Today's range"], ["chain","Option chain"],
                ["map","Market map"], ["news","Headlines"], ["sectors","Sectors"],
                ["mover","Index mover"], ["pulse","Market pulse"],
                ["clock","Option clock"], ["calc","Position calculator"],
                ["screen","Constituents"], ["recap","Session recap"],
                ["why","Why - every input"]];
const PKEY = "nbs.panels.v1";
let HIDDEN = new Set();
try{ HIDDEN = new Set(JSON.parse(localStorage.getItem(PKEY) || "[]")); }catch(e){}
function applyPanels(){
  document.querySelectorAll("[data-panel]").forEach(el => {
    el.hidden = HIDDEN.has(el.dataset.panel);
  });
}
function togglePanel(k){
  if(HIDDEN.has(k)) HIDDEN.delete(k); else HIDDEN.add(k);
  try{ localStorage.setItem(PKEY, JSON.stringify([...HIDDEN])); }catch(e){}
  applyPanels();
  if(!HIDDEN.has("chart")) { try{ chartDraw(); }catch(e){} }
  if(!HIDDEN.has("chain")) chainFetch(true);
  if(!HIDDEN.has("news")) newsFetch(true);
  if(!HIDDEN.has("screen") || !HIDDEN.has("sectors") || !HIDDEN.has("map")) heatMap(true);
}
applyPanels();


// ============================================================ layout
// The useful half of OpenTerminal's widget grid: the two side stacks can be
// re-ordered, and a panel can be dragged from one stack to the other. Saved
// per browser, restored on the next visit. The full-width panels are left
// alone - the signal above the reasoning is the argument the page is making.
const LKEY = "nbs.layout.v1";
const STACKS = ["colL", "colR", "colM2"];
// A panel is movable inside its own stack, and a panel that sits straight in
// a section is movable within that section. Keyed by container, so a layout
// saved for one section can never reorder another.
const DRAG_SEL = STACKS.map(id => `#${id} > [data-panel]`).join(", ")
               + ", .pane > [data-panel]";
let LAYOUT = {};
try{ LAYOUT = JSON.parse(localStorage.getItem(LKEY) || "{}"); }catch(e){}
const stackOf = el => {
  const p = el && el.parentElement;
  if(!p) return null;
  if(STACKS.includes(p.id)) return p.id;
  return p.classList && p.classList.contains("pane") ? "pane:" + p.dataset.pane : null;
};
function saveLayout(){
  const out = {};
  const boxes = [...STACKS.map(id => document.getElementById(id)),
                 ...document.querySelectorAll(".pane")].filter(Boolean);
  boxes.forEach(box => {
    const key = box.id || ("pane:" + box.dataset.pane);
    const kids = [...box.querySelectorAll(":scope > [data-panel]")].map(e => e.dataset.panel);
    if(kids.length) out[key] = kids;
  });
  LAYOUT = out;
  try{ localStorage.setItem(LKEY, JSON.stringify(out)); }catch(e){}
}
function applyLayout(){
  Object.keys(LAYOUT).forEach(id => {
    const box = id.startsWith("pane:")
      ? document.querySelector(`.pane[data-pane="${id.slice(5)}"]`)
      : document.getElementById(id);
    const names = LAYOUT[id];
    if(!box || !Array.isArray(names)) return;
    names.forEach(n => {
      const el = document.querySelector(`[data-panel="${n}"]`);
      // Only panels that already live in one of the two stacks, so a layout
      // saved by an older version cannot pull the signal card into a column.
      if(el && stackOf(el) === id) box.appendChild(el);
    });
  });
}
function resetLayout(){
  LAYOUT = {};
  try{ localStorage.removeItem(LKEY); }catch(e){}
  location.reload();
}
function wireDrag(){
  document.querySelectorAll(DRAG_SEL).forEach(el => {
    if(el.querySelector(":scope > .grip")) return;
    const g = document.createElement("button");
    g.className = "grip"; g.type = "button"; g.title = "Drag to move this panel";
    g.setAttribute("aria-label", "Move panel"); g.textContent = "∷";
    g.addEventListener("mousedown", () => { el.draggable = true; });
    g.addEventListener("mouseup", () => { el.draggable = false; });
    el.appendChild(g);
    el.addEventListener("dragstart", e => {
      e.dataTransfer.setData("text/plain", el.dataset.panel);
      e.dataTransfer.effectAllowed = "move";
      el.classList.add("dragging");
    });
    el.addEventListener("dragend", () => {
      el.draggable = false; el.classList.remove("dragging");
      document.querySelectorAll(".over").forEach(x => x.classList.remove("over"));
    });
    el.addEventListener("dragover", e => {
      if(!document.querySelector(".dragging")) return;
      e.preventDefault(); el.classList.add("over");
    });
    el.addEventListener("dragleave", () => el.classList.remove("over"));
    el.addEventListener("drop", e => {
      e.preventDefault(); el.classList.remove("over");
      const name = e.dataTransfer.getData("text/plain");
      const src = document.querySelector(`[data-panel="${name}"]`);
      if(!src || src === el || src.parentElement !== el.parentElement) return;
      const r = el.getBoundingClientRect();
      el.parentElement.insertBefore(src, e.clientY < r.top + r.height / 2 ? el : el.nextSibling);
      pinSignalFirst();
      saveLayout();
      try{ chartDraw(); }catch(err){}
    });
  });
}
// The verdict comes first on the Signal page. (The session tally and the feed line that used to sit above it are gone.)
// A saved layout re-appends panels in its own order, so this runs after it rather than trusting the markup order.
function pinSignalFirst(){
  const pane = document.querySelector('.pane[data-pane="signal"]'), sig = $("sigcard");
  if(!pane || !sig || sig.parentElement !== pane) return;
  pane.insertBefore(sig, pane.firstElementChild);
  let after = sig;
  const pos = $("posgkcard");
  if(pos && pos.parentElement === pane){ after.after(pos); after = pos; }
}
applyLayout(); pinSignalFirst(); wireDrag();

// ============================================================ option chain
// The chain the signal was computed from: calls left, puts right, strikes
// down the middle, the money highlighted and the suggested contract ringed.
// Nothing new is fetched from anywhere - the server already had this.
let CHAIN_AT = 0, CHAIN_FOR = null, CHAIN_SCROLLED = null, CHAIN_LIVE = false, CHAIN_BUSY = false;
const oiFmt = v => v == null ? "—" :
  new Intl.NumberFormat("en-IN", {notation:"compact", maximumFractionDigits:1}).format(v);
async function chainFetch(force){
  const card = $("chaincard");
  if(!card || card.hidden || !CUR) return;
  // Once a second while its strikes stream - a memory read on the server - and
  // the old twenty seconds when they do not, since a snapshot moves no faster.
  if(!force && CHAIN_FOR === CUR && Date.now() - CHAIN_AT < (CHAIN_LIVE ? 1000 : 20000)) return;
  if(CHAIN_BUSY && !force) return;
  const want = CUR;
  CHAIN_AT = Date.now(); CHAIN_FOR = want; CHAIN_BUSY = true;
  try{
    const d = await (await fetch("/api/chain?index=" + encodeURIComponent(want),
                                 {cache:"no-store"})).json();
    if(want !== CUR) return;                  // the index changed while it loaded
    CHAIN_LIVE = !!(d && d.live);
    chainDraw(d);
  }catch(e){}
  finally{ CHAIN_BUSY = false; }
}
// SELLERS ABOVE, SUPPORT BELOW, DRAWN (the user, 21 Oct 2026: "remove the thing that show in the dash board about sellers
// above and support below you can show it in the option chain tab with the explaination on the option chain itself with
// some drawing"). A ladder of the strikes around the price: calls written to the left in red (their sellers lose if the
// market rises past the strike, so they defend it), puts written to the right in green (support), the price as a line,
// and the levels feeds._sellers_ahead picks - the two heaviest each way - named with what was added in ~15 minutes.
// With a ticket open on that index, its strike is ringed, its target and stop are lines, and the words say how far the
// target still is and which sellers stand in the way (22 Oct 2026; on the Signal page too until 2 Dec 2026). Built at the box's own width, so its 12px text stays 12px on a phone. Display
// only: nothing here changes a trade.
const LADDER_EXIT = {T1: 0, T2: 1, T3: 2};
function ladderTrade(tk, index){
  // the open ticket on this index in index points, or null (a CFD has no strike and no chain)
  const t = tk && tk.ticket;
  if(!t || t.open === false || t.cfd || !t.option_type || t.strike == null || (index && t.index && t.index !== index)) return null;
  const tg = (t.index_targets || []).filter(v => v != null);
  const i = LADDER_EXIT[t.exit_at];
  const target = tg.length ? tg[i != null && i < tg.length ? i : tg.length - 1] : null;
  return {up: t.option_type === "CE", type: t.option_type, strike: Number(t.strike),
          target: target == null ? null : Number(target), stop: t.index_stop == null ? null : Number(t.index_stop),
          entry: t.entry_spot == null ? null : Number(t.entry_spot), exit_at: t.exit_at || "T3"};
}
function ladderRows(d, spot, tr){
  const all = d.rows.slice().sort((a, b) => a.strike - b.strike);
  let rows = all.filter(r => Math.abs(r.strike - spot) <= spot * 0.015);
  if(rows.length < 8){
    const near = all.slice().sort((a, b) => Math.abs(a.strike - spot) - Math.abs(b.strike - spot)).slice(0, 12);
    rows = near.sort((a, b) => a.strike - b.strike);
  }
  if(tr){
    // the trade's strike, target and stop inside the drawing: from the strike at or under the lowest of them to the one
    // at or over the highest
    let lo = rows[0].strike, hi = rows[rows.length - 1].strike;
    for(const v of [tr.strike, tr.target, tr.stop]) if(v != null){ lo = Math.min(lo, v); hi = Math.max(hi, v); }
    let i0 = 0, i1 = all.findIndex(r => r.strike >= hi);
    for(let i = all.length - 1; i >= 0; i--) if(all[i].strike <= lo){ i0 = i; break; }
    rows = all.slice(i0, (i1 < 0 ? all.length - 1 : i1) + 1);
    if(rows.length > 30){                     // a far target: keep 30 strikes around the price, the line is pinned to the edge
      const c = rows.findIndex(r => r.strike >= spot);
      const s0 = Math.max(0, Math.min(rows.length - 30, (c < 0 ? rows.length : c) - 15));
      rows = rows.slice(s0, s0 + 30);
    }
  }
  return rows.reverse();                      // highest strike at the top
}
// The trade in plain words: the strike against the price, how far the target still is and the sellers on the way to
// it, how far the stop is and any support before it. Only what the numbers say - never a call to buy or sell.
function tradeSay(tr, spot, rows, se, name){
  if(!tr || spot == null) return "";
  const nm = {NIFTY: "Nifty", BANKNIFTY: "Bank Nifty", SENSEX: "Sensex", MIDCPNIFTY: "Midcap Select"}[name] || name || "The index";
  const pts = v => `${num(Math.abs(v), 0)} point${Math.round(Math.abs(v)) === 1 ? "" : "s"}`;
  const L = v => (v / 1e5).toFixed(1);
  const up = tr.up, kind = up ? "call" : "put";
  const out = [];
  const gap = up ? spot - tr.strike : tr.strike - spot;
  out.push(`This trade holds the ${num(tr.strike, 0)} ${kind} (${tr.type})`
    + (tr.entry != null ? `, bought when ${nm} was at ${num(tr.entry, 0)}.` : ".")
    + (Math.abs(gap) < 1 ? ` ${nm} is right at that strike now.`
       : gap > 0 ? ` ${nm} is ${pts(gap)} ${up ? "above" : "below"} the strike now, so the ${kind} is in the money.`
       : ` ${nm} is ${pts(gap)} ${up ? "below" : "above"} the strike now: it has to ${up ? "rise" : "fall"} past ${num(tr.strike, 0)} for the ${kind} to be in the money.`));
  if(tr.target != null){
    const need = up ? tr.target - spot : spot - tr.target;
    if(need <= 0) out.push(`${nm} is already past the target at ${num(tr.target, 0)}.`);
    else {
      // the sellers on the way: the levels named in the drawing that lie between the price and the target, else the
      // heaviest strike there when it is a big one (at least 60% of the heaviest on that side in view)
      const side = up ? se && se.call : se && se.put;
      const inWay = k => up ? (k > spot && k <= tr.target) : (k < spot && k >= tr.target);
      let walls = ((side && side.levels) || []).filter(l => inWay(l.strike)).map(l => ({strike: l.strike, oi: l.oi, chg: l.chg}));
      if(!walls.length){
        const oi = r => ((up ? r.ce : r.pe) || {}).oi || 0;
        const mx = Math.max(0, ...rows.map(oi));
        const best = rows.filter(r => inWay(r.strike)).sort((a, b) => oi(b) - oi(a))[0];
        if(best && mx && oi(best) >= 0.6 * mx) walls = [{strike: best.strike, oi: oi(best), chg: null}];
      }
      walls.sort((a, b) => up ? a.strike - b.strike : b.strike - a.strike);
      let t = `To reach the target at ${num(tr.target, 0)} (${tr.exit_at}), ${nm} has to ${up ? "rise" : "fall"} another ${pts(need)}.`;
      if(walls.length){
        const w = walls[0];
        const who = up ? `sellers are waiting at ${num(w.strike, 0)} (${L(w.oi)} lakh calls written)`
                       : `support is waiting at ${num(w.strike, 0)} (${L(w.oi)} lakh puts written)`;
        t += ` On the way, ${who}, ${pts(w.strike - spot)} ${up ? "above" : "below"} the price: it has to get past `
          + `${walls.length > 1 ? `that, and ${num(walls[1].strike, 0)} after it,` : "that level"} first.`;
        if(w.chg != null && w.chg > 0 && side && side.adding) t += ` More are being added right now, so that level is getting stronger.`;
        else if(w.chg != null && w.chg < 0 && Math.abs(w.chg) >= 0.05 * w.oi) t += ` Some are leaving, so that level is getting weaker.`;
      } else t += ` No big group of ${up ? "call sellers" : "put sellers"} stands between the price and the target.`;
      out.push(t);
    }
  }
  if(tr.stop != null){
    const room = up ? spot - tr.stop : tr.stop - spot;
    if(room > 0){
      const other = up ? se && se.put : se && se.call;
      const before = ((other && other.levels) || []).filter(l => up ? (l.strike < spot && l.strike > tr.stop) : (l.strike > spot && l.strike < tr.stop));
      before.sort((a, b) => up ? b.strike - a.strike : a.strike - b.strike);
      let t = `The stop is at ${num(tr.stop, 0)}, ${pts(room)} ${up ? "below" : "above"} the price.`;
      if(before.length) t += ` Before it, ${up ? "support" : "sellers"} at ${num(before[0].strike, 0)} (${L(before[0].oi)} lakh `
        + `${up ? "puts" : "calls"} written) ${up ? "can slow a fall" : "can slow a rise"} on the way to the stop.`;
      out.push(t);
    }
  }
  return out.join(" ");
}
// The drawing itself, `w` pixels wide: {svg, say}. The strikes are picked around the chain's own price, so they hold
// still between chain fetches; `live`, the index price right now, places the price line and the words - the line moves
// up and down a ladder that stays put.
function ladderDraw(d, se, tr, w, live, bu){
  const spot = live != null ? live : d.spot;
  const rows = ladderRows(d, d.spot != null ? d.spot : spot, tr);
  const mark = {};
  for(const l of ((se && se.call && se.call.levels) || [])) mark["c" + l.strike] = l;
  for(const l of ((se && se.put && se.put.levels) || [])) mark["p" + l.strike] = l;
  const who = {};                              // strike -> {call, put}: who changed their positions there lately
  for(const b of ((bu && bu.rows) || [])) who[b.strike] = b;
  const W = Math.max(300, Math.min(760, Math.round(w || 680))), narrow = W < 520;
  const mid = W / 2, half = narrow ? 30 : 40, rh = 24, top = 30;
  const labW = narrow ? 78 : 136, maxLen = Math.max(24, mid - half - labW - 8);
  const H = top + rows.length * rh + 8;
  const oiMax = Math.max(1, ...rows.map(r => Math.max((r.ce && r.ce.oi) || 0, (r.pe && r.pe.oi) || 0)));
  const L = v => (v / 1e5).toFixed(1);
  const boxes = [];                          // where the level and line labels sit, so a line's label can dodge them
  const box = (x, y, anchor, text) => {
    const tw = Math.round(String(text).length * 6.9 + 8);
    const x0 = anchor === "end" ? x - tw + 3 : anchor === "middle" ? x - tw / 2 : x - 3;
    return {x0, x1: x0 + tw, y0: y - 12, y1: y + 4, tw};
  };
  // a label on a small background of its own, so a line running under it is hidden rather than striking it through
  const tag = (x, y, anchor, text, cls, keep) => {
    const b = box(x, y, anchor, text), x0 = b.x0, tw = b.tw;
    if(keep) boxes.push(b);
    return `<rect x="${x0}" y="${y - 12}" width="${tw}" height="16" rx="3" class="ocl-bg"/>`
      + `<text x="${x}" y="${y}" text-anchor="${anchor}" class="${cls}">${text}</text>`;
  };
  // who moved at a strike, as a pill against the strike column: buyers in the accent colour, sellers in their side's
  // (calls red, puts green); filled when they came in, outlined when they left
  const pill = (x, y, anchor, what, kind) => {
    const t = (WHO_PILL[what] || ["", ""])[narrow ? 1 : 0], tw = Math.round(t.length * 6.9 + 12);
    const x0 = anchor === "end" ? x - tw : x;
    const who_ = `${what.startsWith("buyers") ? "b" : "s " + kind}${what.endsWith("_out") ? " out" : ""}`;
    boxes.push({x0, x1: x0 + tw, y0: y - 12, y1: y + 4, tw});
    // on a solid background first, so a pill over a dark bar still reads
    return {w: tw, svg: `<rect x="${x0}" y="${y - 12}" width="${tw}" height="16" rx="8" class="ocl-bg"/>`
      + `<rect x="${x0}" y="${y - 12}" width="${tw}" height="16" rx="8" class="ocl-who ${who_}"/>`
      + `<text x="${x0 + tw / 2}" y="${y}" text-anchor="middle" class="ocl-whot ${who_}">${t}</text>`};
  };
  const chg = l => l && l.chg != null ? ` ${l.chg >= 0 ? "+" : "−"}${L(Math.abs(l.chg))}` : "";
  // drawn in three layers - the bars, then the lines, then every label - so a line never strikes through a label
  let g = "", lines = "";
  let txt = `<text x="${mid - half - 6}" y="16" text-anchor="end" class="ocl-h">${narrow ? "← sellers (calls)" : "← calls written (sellers)"}</text>`
    + `<text x="${mid}" y="16" text-anchor="middle" class="ocl-h">strike</text>`
    + `<text x="${mid + half + 6}" y="16" text-anchor="start" class="ocl-h">${narrow ? "support (puts) →" : "puts written (support) →"}</text>`;
  rows.forEach((r, i) => {
    const y = top + i * rh, cy = y + rh / 2;
    const co = (r.ce && r.ce.oi) || 0, po = (r.pe && r.pe.oi) || 0;
    const cw = Math.max(co ? 2 : 0, maxLen * co / oiMax), pw = Math.max(po ? 2 : 0, maxLen * po / oiMax);
    const cm = mark["c" + r.strike], pm = mark["p" + r.strike];
    const mine = tr && r.strike === tr.strike;
    g += `<rect x="${mid - half - cw}" y="${y + 4}" width="${cw}" height="${rh - 8}" rx="3" class="ocl-call${cm ? " on" : ""}"/>`
      + `<rect x="${mid + half}" y="${y + 4}" width="${pw}" height="${rh - 8}" rx="3" class="ocl-put${pm ? " on" : ""}"/>`;
    txt += tag(mid, cy + 4, "middle", num(r.strike, 0), `ocl-k${cm || pm ? " on" : ""}${mine ? " mine" : ""}`);
    if(mine) txt += `<rect x="${mid - half + 3}" y="${y + 2}" width="${2 * half - 6}" height="${rh - 4}" rx="6" class="ocl-mine"/>`;
    const wb = who[r.strike] || {};
    const cp = wb.call ? pill(mid - half - 4, cy + 4, "end", wb.call.what, "call") : null;
    const pp = wb.put ? pill(mid + half + 4, cy + 4, "start", wb.put.what, "put") : null;
    if(cp) txt += cp.svg;
    if(pp) txt += pp.svg;
    // a level's label past the end of its bar, and past its pill
    if(cm) txt += tag(Math.min(mid - half - cw - 6, cp ? mid - half - 8 - cp.w : 1e9), cy + 4, "end",
                      `${narrow ? "" : "sellers "}${L(co)} L${chg(cm)}`, "ocl-lab call", true);
    if(pm) txt += tag(Math.max(mid + half + pw + 6, pp ? mid + half + 8 + pp.w : -1e9), cy + 4, "start",
                      `${narrow ? "" : "support "}${L(po)} L${chg(pm)}`, "ocl-lab put", true);
  });
  // a level's height: between the strikes it sits between; beyond the drawing, pinned to its edge (off)
  const yOf = v => {
    if(v == null || !rows.length) return null;
    if(v >= rows[0].strike) return {y: v === rows[0].strike ? top + rh / 2 : top + 3, off: v > rows[0].strike};
    const n = rows.length - 1;
    if(v <= rows[n].strike) return {y: v === rows[n].strike ? top + n * rh + rh / 2 : top + rows.length * rh - 3, off: v < rows[n].strike};
    for(let i = 0; i < n; i++){
      const a = rows[i].strike, b = rows[i + 1].strike;
      if(v <= a && v >= b) return {y: top + i * rh + rh / 2 + (a - v) / (a - b) * rh, off: false};
    }
    return null;
  };
  // the trade's labels go on the side away from the sellers that matter to it (a call's on the puts' side), the price's
  // on the other
  const tSide = tr ? (tr.up ? "r" : "l") : null;
  // a line's label: just above the line, or just under it when that would cover another label
  const at = (sd, yl, text, cls) => {
    const x = sd === "r" ? W - 6 : 6, anchor = sd === "r" ? "end" : "start";
    const hits = y => boxes.some(b => { const c = box(x, y, anchor, text); return c.x0 < b.x1 && b.x0 < c.x1 && c.y0 < b.y1 && b.y0 < c.y1; });
    const y = yl < top + 14 ? yl + 14 : hits(yl - 4) && !hits(yl + 14) ? yl + 14 : yl - 4;
    return tag(x, y, anchor, text, cls, true);
  };
  const p = yOf(spot);
  if(p && !p.off){
    lines += `<line x1="4" x2="${W - 4}" y1="${p.y}" y2="${p.y}" class="ocl-spot"/>`;
    txt += at(tSide === "r" ? "l" : "r", p.y, `price ${num(spot, 0)}`, "ocl-spotl");
  }
  if(tr){
    const line = (v, cls, lab) => {
      const q = yOf(v);
      if(!q) return;
      const arrow = q.off ? (q.y < top + rh ? " ↑" : " ↓") : "";
      lines += `<line x1="4" x2="${W - 4}" y1="${q.y}" y2="${q.y}" class="ocl-tl ${cls}${q.off ? " off" : ""}"/>`;
      txt += at(tSide, q.y, lab + arrow, `ocl-tlab ${cls}`);
    };
    line(tr.target, "tgt", `target ${num(tr.target, 0)}`);
    line(tr.stop, "stp", `stop ${num(tr.stop, 0)}`);
  }
  const say = sellersSay(se);
  const tsay = tradeSay(tr, spot, rows, se, d.index);
  const bsay = buildupSay(bu);
  return {svg: `<svg class="ocl" width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" role="img" `
    + `aria-label="${esc(tsay || bsay || say || "Open interest around the price")}">${g}${lines}${txt}</svg>`,
    say, tsay, bsay, lean: leanBar(bu), key: bu ? whoKey(narrow) : ""};
}
// A small key to the pills, beside the drawing (the user, 22 Oct 2026: "add a small explanation in the corner what is
// sellers in and what is buyers in and out"): each pill as the drawing shows it - the short B+ / S+ on a phone - with
// one line on what it means.
function whoKey(narrow){
  const one = (what, cls, words) => `<span class="bu-ki"><i class="bu-kp ${cls}">${WHO_PILL[what][narrow ? 1 : 0]}</i><span>${words}</span></span>`;
  return `<div class="bu-key" role="note" aria-label="What the labels mean">`
    + one("buyers_in", "b", "more contracts, option price up: <b>new buyers</b>")
    + one("sellers_in", "s", "more contracts, option price down: <b>new sellers</b>")
    + one("sellers_out", "s out", "fewer contracts, option price up: <b>sellers buying back</b>")
    + one("buyers_out", "b out", "fewer contracts, option price down: <b>buyers leaving</b>")
    + `<span class="bu-kc">Blue: buyers. Sellers: red on the calls side, green on the puts side. Dotted: they left.</span></div>`;
}
// WHO IS MOVING (the user, 22 Oct 2026: "shows about sellers and support but not about buyers ... explain nicely on the
// diagram with live data it will easy to understand the market if it goes up or down"). From the server's buildup
// (feeds._buildup): at each strike near the price, whether buyers or sellers came in or left over ~15 minutes - open
// interest and the premium read together - and which way all of it leans. Display only: who_moved_study.py found the
// lean repeats the last 15 minutes' own move and calls the next 15 no better than a coin, and the words say so.
const WHO_PILL = {buyers_in: ["buyers in", "B+"], sellers_in: ["sellers in", "S+"],
                  sellers_out: ["sellers out", "S\u2212"], buyers_out: ["buyers out", "B\u2212"]};
const WHO_SAY = {call: {buyers_in: "call buyers came in", sellers_in: "call sellers added", sellers_out: "call sellers bought back",
                        buyers_out: "call buyers left"},
                 put: {buyers_in: "put buyers came in", sellers_in: "put sellers added", sellers_out: "put sellers bought back",
                       buyers_out: "put buyers left"}};
const WHO_LEAN = {call: {buyers_in: 1, sellers_out: 1, sellers_in: -1, buyers_out: -1},
                  put: {sellers_in: 1, buyers_out: 1, buyers_in: -1, sellers_out: -1}};
function buildupSay(bu){
  if(!bu || !(bu.rows || []).length) return "";
  const ev = [];
  for(const r of bu.rows) for(const kind of ["call", "put"])
    if(r[kind] && WHO_LEAN[kind][r[kind].what]) ev.push(Object.assign({k: r.strike, kind, lean: WHO_LEAN[kind][r[kind].what]}, r[kind]));
  const L = v => (Math.abs(v) / 1e5).toFixed(1);
  // the three biggest changes on one side of the bet, grouped by what they did:
  // "call buyers came in at 23,200 (+8.1 lakh) and 23,250 (+3.0 lakh); put sellers added at 23,000 (+12.4 lakh)"
  const say = list => {
    const groups = [];
    for(const e of list.slice().sort((a, b) => Math.abs(b.oi_chg) - Math.abs(a.oi_chg)).slice(0, 3)){
      let g = groups.find(x => x.key === e.kind + e.what);
      if(!g) groups.push(g = {key: e.kind + e.what, e, at: []});
      g.at.push(`${num(e.k, 0)} (${e.oi_chg > 0 ? "+" : "\u2212"}${L(e.oi_chg)} lakh)`);
    }
    return groups.map(g => `${WHO_SAY[g.e.kind][g.e.what]} at ${g.at.join(" and ")}`).join("; ");
  };
  const out = [];
  const when = bu.minutes ? `In the last ${bu.minutes} minutes` : "Lately";
  const u = bu.lean_up;
  if(u != null) out.push(u >= 0.6 ? `${when}, most of the positions that changed (${Math.round(u * 100)}%) bet on a rise.`
    : u <= 0.4 ? `${when}, most of the positions that changed (${Math.round((1 - u) * 100)}%) bet on a fall.`
    : `${when}, the positions that changed are split about evenly between a rise and a fall.`);
  const ups = ev.filter(e => e.lean > 0), dns = ev.filter(e => e.lean < 0);
  if(ups.length) out.push(`On a rise: ${say(ups)}.`);
  if(dns.length) out.push(`On a fall: ${say(dns)}.`);
  // what who_moved_study.py found on 26 days of the server's recorded chains (22 Oct 2026)
  out.push("In our test on 26 trading days, this lean matched the last 15 minutes' own move 95% of the time and called "
    + "the next 15 minutes right only about half the time (49.7%): it describes what just happened, not what comes next.");
  return out.join(" ");
}
// which way the positions that changed lean, as a two-colour bar above the drawing - and, when there is nothing to
// show, a line saying why rather than nothing at all (22 Oct 2026: "i dont see" - four minutes after a restart, when
// the history it compares with is a few minutes old and no strike had moved enough to count)
function leanBar(bu){
  if(!bu) return `<div class="bu-lean bu-wait"><span class="bu-l">Who moved</span>`
    + `<span class="bu-n">needs a few minutes of option data first - it compares each strike with up to 15 minutes ago</span></div>`;
  if(bu.lean_up == null) return `<div class="bu-lean bu-wait"><span class="bu-l">Who moved${bu.minutes ? ` &middot; last ${bu.minutes} min` : ""}</span>`
    + `<span class="bu-n">nothing big yet - no strike near the price has had its open contracts change by 1% or more</span></div>`;
  const u = Math.round(bu.lean_up * 100);
  return `<div class="bu-lean" role="img" aria-label="Positions that changed${bu.minutes ? ` in the last ${bu.minutes} minutes` : ""}: `
    + `${u}% bet on a rise, ${100 - u}% on a fall">`
    + `<span class="bu-l">Who moved${bu.minutes ? ` &middot; last ${bu.minutes} min` : ""}</span>`
    + `<span class="bu-bar"><i class="up" style="width:${u}%"></i><i class="dn" style="width:${100 - u}%"></i></span>`
    + `<span class="bu-v"><b class="up">\u25B2 rise ${u}%</b><b class="dn">\u25BC fall ${100 - u}%</b></span></div>`;
}
const ladderNote = se => `Bars: open interest at each strike, in lakh. A call seller loses if the market rises past the strike, `
  + `so heavy calls just above the price act like a ceiling; a put seller loses if it falls below, so heavy puts just below `
  + `act like a floor. Labelled: the two heaviest each way within 1.5%, with what was added${se && se.minutes ? ` in the last `
  + `${se.minutes} minutes` : " lately"}. Pills: who changed their positions at that strike in the last 15 minutes, read from `
  + `the open contracts and the premium together - buyers in (both up), sellers in (contracts up, premium down), sellers `
  + `out (contracts down, premium up: sellers buying back), buyers out (both down). Call buyers in, call sellers out, put `
  + `sellers in and put buyers out bet on a rise; the other four on a fall.`;
// the box's width for the drawing (the ResizeObserver redraws it when that changes - a phone turned, a pane resized)
function ladderWidth(el){
  const cs = getComputedStyle(el);
  return el.clientWidth - (parseFloat(cs.paddingLeft) || 0) - (parseFloat(cs.paddingRight) || 0);
}
const LADDER_RO = typeof ResizeObserver === "function" ? new ResizeObserver(es => {
  for(const e of es){
    const el = e.target, w = Math.round(ladderWidth(el));
    if(el._redraw && w > 0 && Math.abs(w - (el._w || 0)) >= 8) el._redraw();
  }
}) : null;
function ladderInto(el, html, redraw){
  el._redraw = redraw;
  if(LADDER_RO && !el._ro){ el._ro = true; LADDER_RO.observe(el); }
  if(el._h !== html){ el._h = html; el.innerHTML = html; }
}
// The price line follows the LIVE index price (the user, 22 Oct 2026: "does it also move as the index price change ...
// like a ladder"): the one the page's Index price shows, merged in by priceTick several times a second, rather than the
// chain's own, which is only as fresh as its last snapshot and the fetch every 20 seconds. The bars stay the chain's.
function ladderSpot(d){
  const r = ((((typeof LAST === "undefined" ? null : LAST) || {}).indices) || {})[d && d.index];
  return r && r.spot != null ? r.spot : d && d.spot;
}
let OC_LAST = null;                           // the chain last drawn on the Option chain tab, redrawn as the price moves
function ocSellersDraw(d){
  const el = $("ocsellers");
  if(!el) return;
  OC_LAST = d;
  const se = (((LAST && LAST.indices) || {})[d && d.index] || {}).sellers;
  if(!d || !d.rows || !d.rows.length || ladderSpot(d) == null){ ladderInto(el, "", null); return; }
  const tr = ladderTrade(((LAST && LAST.tickets) || {})[d.index], d.index);
  const w = Math.round(ladderWidth(el));
  el._w = w;
  const x = ladderDraw(d, se, tr, w > 0 ? w : 680, ladderSpot(d), (((LAST && LAST.indices) || {})[d.index] || {}).buildup);
  ladderInto(el, `<div class="ocse-h">Buyers and sellers around the price${tr ? ` &middot; <span class="ocse-tr">your ${num(tr.strike, 0)} ${tr.type} ringed</span>` : ""}</div>`
    + x.lean + x.key + x.svg
    + (x.tsay ? `<p class="se-say se-trade">${esc(x.tsay)}</p>` : "")
    + (x.bsay ? `<p class="se-say se-who">${esc(x.bsay)}</p>` : "")
    + (x.say ? `<p class="se-say">${esc(x.say)}</p>` : "")
    + `<p class="ocse-n">${ladderNote(se)} Shown to read - not part of the tool's signal.</p>`, () => ocSellersDraw(d));
}

function chainDraw(d){
  const t = $("chain"), bar = $("chainbar");
  if(!t) return;
  if(!d || !d.rows || !d.rows.length){
    t.innerHTML = "";
    $("chainhead").textContent = "—";
    if($("chainkpi")) $("chainkpi").innerHTML = "";
    bar.innerHTML = "No chain from the broker right now.";
    return;
  }
  $("chainhead").textContent = (d.index || "") + " · expiry " + (d.expiry || "—");
  try{ ocSellersDraw(d); }catch(e){}
  // the same levels tagged on the table's strike column
  const seM = ((((typeof LAST === "undefined" ? null : LAST) || {}).indices || {})[d.index] || {}).sellers || {};
  const tagOf = k => ((seM.call && seM.call.levels) || []).some(l => l.strike === k) ? `<small class="kmark sell">sellers</small>`
    : ((seM.put && seM.put.levels) || []).some(l => l.strike === k) ? `<small class="kmark supp">support</small>` : "";
  // the biggest open interest on either side sets the scale of every OI bar (the user, 7 Oct 2026: "check the option
  // chain tab layout as well")
  const oiMax = Math.max(1, ...d.rows.map(r => Math.max((r.ce && r.ce.oi) || 0, (r.pe && r.pe.oi) || 0)));
  const cell = (o, kind, strike) => {
    const mine = d.suggested && d.suggested.strike === strike
              && (d.suggested.type === (kind === "ce" ? "CE" : "PE"));
    const wall = (kind === "ce" ? d.call_wall : d.put_wall) === strike;
    const wide = o.spread != null && o.spread > 3;
    const side = kind === "ce" ? "CE" : "PE", wid = wlId(d.index, d.expiry, strike, side);
    const watched = WL.ids.has(wid);
    const star = `<button class="wstar${watched ? " on" : ""}" type="button" data-id="${esc(wid)}"`
      + ` data-k="${esc(String(d.index))}" data-exp="${esc(String(d.expiry || ""))}" data-strike="${strike}"`
      + ` data-side="${side}" data-px="${o.ltp == null ? "" : o.ltp}" aria-pressed="${watched}"`
      + ` aria-label="Watch ${esc(String(d.index))} ${strike} ${side}">${WSTAR}</button>`;
    // in the money: a call below the spot, a put above it - tinted, as a broker's chain does
    const itm = d.spot != null && (kind === "ce" ? strike < d.spot : strike > d.spot) ? " itm" : "";
    const oiw = o.oi ? Math.round(100 * o.oi / oiMax) : 0;
    return `<td class="px${mine?" mine":""}${itm}">${star}${o.ltp == null ? "—" : num(o.ltp,2)}</td>`
         + `<td class="${itm.trim()}">${o.bid == null ? "—" : num(o.bid,2)}</td>`
         + `<td class="${itm.trim()}">${o.ask == null ? "—" : num(o.ask,2)}</td>`
         + `<td class="${wide?"wide":""}${itm}">${o.spread == null ? "—" : o.spread.toFixed(1)+"%"}</td>`
         + `<td class="oi${wall?" wall":""}${itm}"><span class="oib ${kind}" style="width:${oiw}%"></span><span class="oiv">${oiFmt(o.oi)}</span></td>`;
  };
  t.innerHTML =
    `<thead><tr><th colspan="5" class="ce" style="text-align:center"><span class="grp">Calls &middot; CE</span></th>`
    + `<th class="k">Strike</th>`
    + `<th colspan="5" class="pe" style="text-align:center"><span class="grp">Puts &middot; PE</span></th></tr>`
    + `<tr><th>LTP</th><th>Bid</th><th>Ask</th><th>Spr</th><th>OI</th><th class="k"></th>`
    + `<th>LTP</th><th>Bid</th><th>Ask</th><th>Spr</th><th>OI</th></tr></thead><tbody>`
    + d.rows.map(r => {
        const atm = r.strike === d.atm;
        return `<tr class="${atm?"atm":""}" data-k="${r.strike}">`
             + cell(r.ce, "ce", r.strike)
             + `<td class="k">${num(r.strike,0)}${tagOf(r.strike)}</td>`
             + cell(r.pe, "pe", r.strike) + `</tr>`;
      }).join("") + `</tbody>`;
  { const h1 = t.querySelector("thead tr");
    if(h1) t.style.setProperty("--chead", h1.getBoundingClientRect().height + "px"); }
  const sym = d.currency === "USD" ? "$" : "₹";
  const fig = (l, v, sub, c) => `<div><span>${l}</span><b${c ? ` style="color:${c}"` : ""}>${v}</b>${sub ? `<small>${sub}</small>` : ""}</div>`;
  if($("chainkpi")) $("chainkpi").innerHTML =
      fig(d.currency === "USD" ? "Price" : "Index price", d.spot == null ? "—" : num(d.spot, 2), "")
    + fig("PCR", d.pcr == null ? "—" : Number(d.pcr).toFixed(2), d.pcr_live ? "live, around the money" : "last snapshot")
    + fig("Max pain", d.max_pain == null ? "—" : num(d.max_pain, 0), "")
    + fig("Call wall", d.call_wall == null ? "—" : num(d.call_wall, 0), "the most call open interest", "var(--down)")
    + fig("Put wall", d.put_wall == null ? "—" : num(d.put_wall, 0), "the most put open interest", "var(--up)");
  bar.innerHTML =
    `<span>Prices in ${sym}, per unit of the contract. Spr = the bid-ask gap; `
    + `over 3% and the tool holds the ticket.</span>`
    + (d.live ? `<span><b style="color:var(--up)">Live</b> - LTP, bid, ask and OI stream on `
        + `${d.live} contracts` + (d.live_at ? `, last tick ${esc(d.live_at)} IST` : "")
        + `. PCR, max pain and the walls move with each chain snapshot, about every 40 s.</span>`
      : "");
  // Centre the money once per index, not on every refresh - otherwise the
  // table yanks itself back while you are reading a far strike.
  //
  // By moving the BOX's own scrollTop, never scrollIntoView: that scrolls
  // every ancestor as well, so loading the page threw you down to the option
  // chain instead of leaving you at the top of the screen.
  if(CHAIN_SCROLLED !== d.index){
    CHAIN_SCROLLED = d.index;
    const row = t.querySelector("tr.atm"), box = t.closest(".chainwrap");
    if(row && box){
      const rb = row.getBoundingClientRect(), bb = box.getBoundingClientRect();
      box.scrollTop += (rb.top - bb.top) - (bb.height / 2 - rb.height / 2);
      // On a phone the columns scroll sideways too: start with the strike in
      // the middle, so calls and puts are both in view.
      const kc = row.querySelector("td.k");
      if(kc && box.scrollWidth > box.clientWidth + 1){
        box.scrollLeft = kc.offsetLeft - (box.clientWidth - kc.offsetWidth) / 2;
      }
    }
  }
}



// ============================================================ sections
// One screen, five sections. The pane is switched by class, so nothing is
// rebuilt and nothing is re-fetched for a section you already opened; what a
// pane needs on first sight (a chart to size itself, a map to lay out) is
// drawn when it becomes visible, because an element with no box cannot.
const TABS = ["home", "positions", "tradeset", "signal", "chart", "chain", "watchlist", "marketbot", "market", "pulse", "sector",
@@INDIA@@
              "breakouts","trendflip","pricezones",
@@OTHER@@
@@END@@
              "spikes", "vol", "greeks", "levels", "internals", "strength",
              "season", "news", "record", "admin", "journal", "screener", "gann", "tradingview", "aidesk", "gates", "xray"];
const TAB_LABEL = {home:"Home", positions:"Positions", tradeset:"Trade settings", signal:"Signal", chart:"Chart", chain:"Option chain", watchlist:"Watchlist", marketbot:"Ask TradePicker",
                   gates:"Gate tracks", xray:"Market X-Ray", market:"Market", pulse:"Market pulse", sector:"Sector scope",
                   spikes:"Momentum spikes", vol:"Volatility", greeks:"Greeks & IV",
                   levels:"Levels", gann:"Gann levels", tradingview:"TradingView",
                   internals:"Internals", strength:"Relative strength",
                   season:"Seasonality", news:"News", record:"Record", admin:"Admin", journal:"Journal", screener:"Screener", aidesk:"AI trades"};
@@INDIA@@
Object.assign(TAB_LABEL,{breakouts:"Breakout Circle",trendflip:"Trend Flip",pricezones:"Order block-style zones"});
// Stock views: no dependency on the selected trading instrument or order chart.
const stockRules = {
  breakouts:"Strict wick beyond the prior high or low. First bar volume and maximum points beyond the level over the whole session so far. Return = first later close inside the range. Same-bar sequence and order of simultaneous breaks unknown.",
  trendflip:"Approximation · A close above the prior three highs sets Bull, below their lows sets Bear. The first direction seeds the session. Only reversals are events.",
  pricezones:"Approximation · Bull when a down candle is followed by a close above its high, Bear for the reverse. Full origin range starts at confirmation one bar later. A close beyond the opposite edge ends it."
};
let stockBusy = false, stockTimer;
const stockPick = {};
function stockChart(r, mode){
  if(!r.bars) return "";
  const a=r.bars, levels=mode==="breakouts" && r.high!=null && r.low!=null;
  const top=Math.max(...a.map(b=>b[2]),levels?r.high:-Infinity);
  const bottom=Math.min(...a.map(b=>b[3]),levels?r.low:Infinity);
  const volumes=a.filter(b=>b[5]!=null), peak=Math.max(1,...volumes.map(b=>b[5]));
  const x=i=>16+i*610/Math.max(1,a.length-1), y=p=>18+190*(top-p)/(top-bottom||1);
  const pos=t=>x(a.findIndex(b=>b[0]===t));
  const color=s=>s==="Bull"?"var(--up)":"var(--down)";
  let shapes="";
  if(mode==="pricezones") for(const z of r.zones){
    const left=pos(z.at), right=z.until?pos(z.until):638;
    shapes+=`<rect x="${left}" y="${y(z.high)}" width="${right-left}" height="${Math.max(1,y(z.low)-y(z.high))}" fill="${color(z.side)}" fill-opacity=".13" stroke="${color(z.side)}" stroke-opacity=".6"/>`;
  }
  a.forEach(([at,o,h,l,c],i)=>{
    const ink=color(c>=o?"Bull":"Bear");
    shapes+=`<g stroke="${ink}"><title>${at} IST · O ${o} H ${h} L ${l} C ${c}</title><path d="M${x(i)} ${y(h)}V${y(l)}"/><path stroke-width="${Math.min(18,440/a.length)}" d="M${x(i)} ${y(o)}V${y(c)+.5}"/></g>`;
  });
  if(levels) for(const [name,value,ink,dy] of [["Prior H",r.high,"var(--up)",-5],["Prior L",r.low,"var(--down)",15]]){
    shapes+=`<path stroke="${ink}" stroke-dasharray="6 3" d="M0 ${y(value)}H640"/><text x="24" y="${y(value)+dy}" fill="${ink}" font-size="14" stroke="var(--surface)" stroke-width="3" paint-order="stroke">${name} ${value}</text>`;
  }
  if(volumes.length){
    a.forEach(([at,o,h,l,c,v],i)=>{
      if(v==null) return;
      const height=54*v/peak;
      shapes+=`<rect class="stock-volume" x="${x(i)-Math.min(9,210/a.length)}" y="${302-height}" width="${Math.min(18,420/a.length)}" height="${height}" fill="${color(c>=o?"Bull":"Bear")}"><title>${at} · ${v}</title></rect>`;
    });
    shapes+='<text x="648" y="284" fill="currentColor" font-size="15">Volume</text>';
  }
  if(mode==="trendflip") for(const e of r.flips)
    shapes+=`<circle cx="${pos(e.at)}" cy="${y(e.close)}" r="5" stroke="currentColor" fill="${color(e.side)}"><title>${e.side} · ${e.at}</title></circle>`;
  return `<svg viewBox="0 0 730 ${volumes.length?308:246}" style="width:100%;min-width:480px;max-height:350px" role="img" aria-label="${esc(r.sym)} five-minute chart">${shapes}
    <g fill="currentColor" font-size="15"><text x="648" y="23">${top}</text><text x="648" y="210">${bottom}</text>
    <text x="5" y="238">${a[0][0]}</text><text x="600" y="238">${a.length>1?a[a.length-1][0]:""}</text></g></svg>`;
}
function stockCircles(ready,selected,total){
  const rows=ready.filter(r=>!r.stale), older=ready.filter(r=>r.stale);
  const groups=[["Above","var(--up)"],["Inside","var(--ink-2)"],["Below","var(--down)"]];
  let html="<p>Current · Last completed close vs prior range · "+(total-ready.length)+" incomplete excluded. Wicks appear separately below.</p>";
  for(const [i,[name,ink]] of groups.entries()){
    const members=rows.filter(r=>{
      const close=r.bars[r.bars.length-1][4];
      return (close>r.high?0:close<r.low?2:1)===i;
    });
    html+=`<details ${i===1&&members.length>10?"":"open"}><summary style="cursor:pointer;color:${ink}">${name} · ${members.length}</summary><div style="display:flex;flex-wrap:wrap;gap:6px;padding:8px 0">`;
    for(const r of members){
      html+=`<button type="button" data-stock="${esc(r.sym).replace(/"/g,"&quot;")}" aria-pressed="${selected===r}" style="border-radius:50%;width:78px;height:78px;white-space:normal;overflow-wrap:anywhere;font-size:11px;padding:5px;background:var(--surface);color:${ink};border:${selected===r?3:1}px solid">${esc(r.sym)}<br>${r.bars[r.bars.length-1][4]}</button>`;
    }
    html+="</div></details>";
  }
  if(older.length){
    html+='<div class="stock-older"><p>Last known · Stale closes, excluded from current counts · IST</p>';
    for(const r of older){
      const bar=r.bars[r.bars.length-1], state=bar[4]>r.high?"Above":bar[4]<r.low?"Below":"Inside";
      html+=`<button class="lbtn" type="button" data-stock="${esc(r.sym).replace(/"/g,"&quot;")}">${esc(r.sym)} · ${bar[0]} · ${state} ${bar[4]}</button> `;
    }
    html+='</div>';
  }
  return html;
}
function stockPaint(mode,d){
  const root=$("stocks-"+mode), rows=d.rows, chart=mode!=="breakouts";
  if(!rows.length){ root.textContent=d.note||"History unavailable"; return; }
  const folds=[...root.querySelectorAll("details")].map(x=>x.open);
  const scroll=[...root.querySelectorAll(".scrwrap")].map(x=>[x.scrollLeft,x.scrollTop]);
  const age=t=>t==null?"—":Math.floor(d.now-t)+"s";
  const clock=t=>new Date((t+19800)*1000).toISOString().slice(11,19);
  const status=r=>[r.end?clock(r.end)+" · "+age(r.end):"",r.end&&r.stale?"STALE":"",r.note||(!chart&&r.missing)||""].filter(Boolean).join(" ");
  const quote=r=>r.quote?`${r.quote.price} · ${r.quote.live?"Live":"Stale"} · ${age(r.quote.at)}`:"Unavailable";

  const events=r=>mode==="trendflip"?r.flips:r.zones;
  const ready=rows.filter(r=>r.bars&&(chart||!r.missing));
  const selected=rows.find(r=>r.sym===stockPick[mode])||ready.find(r=>!r.stale)||ready[0]||rows[0];
  const counts=r=>(chart?events(r):r.breaks)?.length||0;
  let body="", head=chart?(mode==="trendflip"?["Flip","Close bar","Price"]:["Zone","Origin","Confirmed","Range","Ended"]):
    ["Prior H / L","Break","First bar","Volume","Max pts","Later return"];
  for(const r of [...rows].sort((a,b)=>counts(b)-counts(a))){
    const list=chart?events(r):r.breaks;
    const lines=list?.length?[...list].reverse():[null];
    for(const e of lines){
      let cells;
      if(!chart) cells=[r.high==null?"—":r.high+" / "+r.low,
        e?e.side+(e.gap?(e.at==="09:20"?" · gap open":" · gap"):" · crossed")+(e.ambiguous?" · sequence unknown":""):list?"No break":"—",
        e?.at,e?.volume,e?.excursion,e?.returned];
      else if(!e) cells=[list?(mode==="trendflip"?"No flip · "+(r.trend||"unset"):"No zones"):"—",...head.slice(1).map(()=>null)];
      else cells=mode==="trendflip"?[e.side,e.at,e.close]:[e.side,e.origin,e.at,e.low+" – "+e.high,e.until||"Open at last bar"];
      const label=`<button type="button" class="lbtn" data-stock="${esc(r.sym).replace(/"/g,"&quot;")}">${esc(r.sym)}</button>`;
      body+=`<tr><td>${label}${r.stale&&r.end?'<span class="stale-stock">STALE</span>':""}</td>${cells.concat([status(r),quote(r)]).map(c=>"<td>"+esc(String(c??"—"))+"</td>").join("")}</tr>`;
    }
  }
  const menu=`<label>Stock <select aria-label="Stock">${rows.map(r=>`<option ${selected===r?"selected":""}>${esc(r.sym)}</option>`).join("")}</select></label>
    <p><strong>${esc(selected.sym)}</strong> · ${status(selected)} · Quote ${quote(selected)}</p>
    <div style="overflow:auto">${stockChart(selected,mode)}</div>${selected.bars&&!selected.bars.some(b=>b[5]!=null)?"Volume unavailable":""}`;
  root.innerHTML=`<p>${d.session} · ${d.opened?"Regular session":"Historical"} · Prior ${d.previous} · Snapshot ${clock(d.now)} IST</p>
    <strong>${ready.length}/${d.total} usable · ${ready.filter(r=>!r.stale).length} up to date</strong>
    · Oldest request ${age(d.oldest)} · Batch age ${age(d.cached)} ${!d.cached?"(empty)":d.now-d.cached>=180?"(stale)":""} ${d.paused|| (d.busy?"· refreshing":d.retry?"· paused "+d.retry+"s":"")}
    <p>Transparent approximation · No Phoenix methodology or institutional inference. ${stockRules[mode]}</p><p>Read only · Delayed 5-minute bar ends in IST, not tick times. Quote age since receipt at snapshot (live ≤30s during session). — unavailable or not observed.</p>
    ${menu}${chart?"":stockCircles(ready,selected,d.total)}<div class="scrwrap"><table class="scr"><thead><tr>${["Stock",...head,"Last bar · age","Stream quote · age"].map(h=>"<th>"+h+"</th>").join("")}</tr></thead><tbody>${body}</tbody></table></div>`;
  root.querySelectorAll("details").forEach((x,i)=>{ if(i<folds.length) x.open=folds[i]; });
  root.querySelectorAll(".scrwrap").forEach((x,i)=>{ if(scroll[i]) x.scrollTo(...scroll[i]); });
  function pick(sym){ stockPick[mode]=sym; stockPaint(mode,d); }
  root.querySelector("select").onchange=e=>pick(e.target.value);
  root.onclick=e=>{
    const button=e.target.closest("[data-stock]");
    if(button){ pick(button.dataset.stock); root.querySelector("select").scrollIntoView({block:"center"}); }
  };
}
async function stockLoad(){
  clearTimeout(stockTimer);
  if(!Object.hasOwn(stockRules,TAB)) return;
  if(document.hidden){ $("stocks-"+TAB).textContent="Waiting for snapshot…"; return; }
  if(stockBusy) return;
  stockBusy=true;
  const control=new AbortController(), timeout=setTimeout(()=>control.abort(),12000);
  try{
    const res=await fetch("/api/stock-views",{cache:"no-store",signal:control.signal});
    if(!res.ok) throw Error();
    const stockData=await res.json();
    if(!document.hidden&&Object.hasOwn(stockRules,TAB)) stockPaint(TAB,stockData);
  }catch(e){
    if(Object.hasOwn(stockRules,TAB)) $("stocks-"+TAB).textContent="Snapshot unavailable · retrying";
  }finally{
    stockBusy=false; clearTimeout(timeout);
    if(Object.hasOwn(stockRules,TAB)) stockTimer=setTimeout(stockLoad,15000);
  }
}
document.addEventListener("visibilitychange",stockLoad);

@@OTHER@@
@@END@@
// The phone menu. A drawer rather than a strip of pills, closed by picking a
// section, tapping outside it, or Escape.
const drawerWidth = matchMedia("(max-width:900px)");
let drawerTrigger;
function navOpen(){
  if(!drawerWidth.matches || document.body.classList.contains("navopen")) return;
  drawerTrigger = document.activeElement;
  $("main").inert = $("botnav").inert = true;
  document.body.classList.add("navopen");
  $("navclose").focus({preventScroll:true});
  $("side").scrollTop = 0;
  ["navbtn", "bnmore"].forEach(id => { const b = $(id); if(b) b.setAttribute("aria-expanded", "true"); });
}
function navClose(){
  if(!document.body.classList.contains("navopen")) return;
  document.body.classList.remove("navopen");
  $("main").inert = $("botnav").inert = false;
  if(drawerWidth.matches) (drawerTrigger?.closest("#navbtn,#bnmore") || $("navbtn")).focus();
  else $("tabs").querySelector(".tab.on")?.focus();
  ["navbtn", "bnmore"].forEach(id => { const b = $(id); if(b) b.setAttribute("aria-expanded", "false"); });
}

// Sidebar groups fold away, kept per browser. Market starts open, Analysis and
// Research folded; whichever group holds the page you are on always opens, so
// the highlighted item is never hidden inside a closed group.
const GKEY = "nbs.navgroups.v1", GDEF = {market: true, analysis: false, research: false};
let NAVG = {};
try{ NAVG = JSON.parse(localStorage.getItem(GKEY) || "{}"); }catch(e){}
function navGroup(el, open){
  el.dataset.open = open ? "true" : "false";
  const b = el.querySelector(".mtoggle");
  if(b) b.setAttribute("aria-expanded", open ? "true" : "false");
}
document.querySelectorAll(".mgrp").forEach(g => {
  const k = g.dataset.grp;
  navGroup(g, k in NAVG ? !!NAVG[k] : GDEF[k] !== false);
  g.querySelector(".mtoggle").addEventListener("click", () => {
    const open = g.dataset.open !== "true";
    navGroup(g, open);
    NAVG[k] = open;
    try{ localStorage.setItem(GKEY, JSON.stringify(NAVG)); }catch(e){}
  });
});

function showTab(name, push){
  if(!TABS.includes(name)) name = "home";
  TAB = name;
  document.querySelectorAll(".pane").forEach(p => p.classList.toggle("on", p.dataset.pane === name));
  document.querySelectorAll(".tab").forEach(b => {
    b.classList.toggle("on", b.dataset.tab === name);
    if(b.closest("#botnav")){
      if(b.dataset.tab === name) b.setAttribute("aria-current","page");
      else b.removeAttribute("aria-current");
    }
    // 11. a screen reader hears which section is selected, not just sees it
    if(b.getAttribute("role") === "tab") b.setAttribute("aria-selected", b.dataset.tab === name ? "true" : "false");
  });
  { const act = document.querySelector(`.menu .tab[data-tab="${name}"]`);
    const g = act && act.closest(".mgrp");
    if(g) navGroup(g, true); }
  { const nt = $("navtitle"); if(nt) nt.textContent = TAB_LABEL[name] || "Menu"; }
  { const bm = $("bnmore"); if(bm) bm.classList.toggle("on", !["home", "positions", "signal", "chart", "chain"].includes(name)); }
  navClose();
  try{ localStorage.setItem("nbs.tab.v1", name); }catch(e){}
  if(push !== false && location.hash.slice(1) !== name) history.replaceState(null, "", "#" + name);
  // Anything that measures itself has to be measured now that it has a size.
  // The handles are added per panel, and a pane that was hidden at load had
  // none: they are wired again on the way in, which is a no-op for any panel
  // that already has one.
  try{ wireDrag(); }catch(e){}
  if(name === "chart"){ try{ chartDraw(); sparkline(); }catch(e){} }       // its own tab only - no longer beside the signal
  if(name === "market") heatMap(true);
  if(name === "sector") heatMap(true);
  if(name === "pulse"){ pulseDraw(); screenFetch(); }
@@INDIA@@
  stockLoad();
@@OTHER@@
@@END@@
  if(name === "spikes") spikeFetch();
  if(["vol","levels","internals","strength","season"].includes(name)) anaFetch();
  if(name === "gann") gannFetch();
  if(name === "tradingview") tvPaint();
  if(name === "greeks") gkFetch();
  if(name === "admin") adminFetch();
  if(name === "journal") journalFetch();
  if(name === "positions" && LAST) posPane(LAST);
  if(name === "tradeset" && LAST) lotsDash(LAST);
  if(name === "screener") scFetch();
  if(name === "record"){
    const ses = (LAST && LAST.session) || {}, cap = $("c_cap");
    if(cap && !cap.value){
      cap.value = ses.capital ? Math.round(ses.capital) : "";
      $("c_risk").value = ses.risk_pct || "";
      const tk = ((LAST && LAST.tickets && LAST.tickets[CUR]) || {}).ticket;
      const r = (LAST && LAST.indices && LAST.indices[CUR]) || {};
      if($("c_lot") && !$("c_lot").value) $("c_lot").value = r.lot_size || "";
      if($("c_entry") && !$("c_entry").value && r.ltp) $("c_entry").value = r.ltp.toFixed(2);
      if($("c_stop") && !$("c_stop").value && r.premium_stop) $("c_stop").value = r.premium_stop.toFixed(2);
      calcDraw();
    }
  }
  if(name === "chain"){ chainFetch(true); oiFetch(); watchFetch(true); }
  if(name === "watchlist") watchFetch(true);
  if(name === "marketbot") botOnShow();
  if(name === "aidesk"){ aiFetch(); sellerFetch(); }
  if(name === "news") newsFetch();
  if(name === "home"){ homeDraw(LAST); markets_(); }
  if(name === "gates") gatesDraw(LAST, true);
  if(name === "xray") xrayAll(LAST);
  gateTabs();
}
document.querySelectorAll(".tab[data-tab]").forEach(b =>
  b.addEventListener("click", () => showTab(b.dataset.tab)));
// Keep the desktop dashboard label while sharing one menu across breakpoints.
const dashboardLabel = [...$("tabs").querySelector('[data-tab="home"]').childNodes]
  .find(n => n.nodeType === 3 && n.textContent.trim());
function syncNavigation(){
  if(!drawerWidth.matches) navClose();
  TAB_LABEL.home = drawerWidth.matches ? "Home" : "Dashboard";
  if(dashboardLabel) dashboardLabel.textContent = TAB_LABEL.home;
  if(TAB === "home") $("navtitle").textContent = TAB_LABEL.home;
}
drawerWidth.addEventListener("change", syncNavigation);
syncNavigation();
$("navclose").addEventListener("click", navClose);
// Arrow keys move focus only. Enter or Space activates the focused section.
$("tabs").addEventListener("keydown", e => {
  if(!["ArrowDown","ArrowUp","Home","End"].includes(e.key) || e.altKey || e.metaKey || e.ctrlKey) return;
  const items = [...$("tabs").querySelectorAll(".tab,.mtoggle")].filter(b => b.getClientRects().length);
  const i = items.indexOf(e.target);
  if(i < 0) return;
  e.preventDefault();
  const next = e.key === "Home" ? 0 : e.key === "End" ? items.length-1
    : (i + (e.key === "ArrowDown" ? 1 : -1) + items.length) % items.length;
  items[next].focus();
});
$("side").addEventListener("keydown", e => {
  if(e.key !== "Tab" || !document.body.classList.contains("navopen")) return;
  const stops = [...$("side").querySelectorAll("a[href],button:enabled,select:enabled")]
    .filter(el => el.getClientRects().length);
  const first = stops[0], last = stops[stops.length - 1];
  if(e.shiftKey ? e.target === first : e.target === last){
    e.preventDefault();
    (e.shiftKey ? last : first).focus();
  }
});
$("navbtn").addEventListener("click", navOpen);
$("bnmore").addEventListener("click", () =>
  document.body.classList.contains("navopen") ? navClose() : navOpen());
$("navscrim").addEventListener("click", navClose);
addEventListener("keydown", e => { if(e.key === "Escape") navClose(); });
addEventListener("hashchange", () => showTab(location.hash.slice(1), false));
(() => {
  let start = location.hash.slice(1);
  if(!TABS.includes(start)){
    try{ start = localStorage.getItem("nbs.tab.v1") || "home"; }catch(e){ start = "home"; }
  }
  // The loaders a page runs on the way in live further down this page - the
  // option clock's OI, greeks' GK, the analysis pages' ANA. Called from here, a
  // reload landing straight on one of those pages reached them before that
  // state existed: "Cannot access 'OI' before initialization", thrown inside an
  // async function where nobody saw it, and the page stayed empty. So the page
  // is shown at once and entered only when every script has been read.
  if(!TABS.includes(start)) start = "home";
  if(document.readyState === "loading"){
    TAB = start;
    document.querySelectorAll(".pane").forEach(p => p.classList.toggle("on", p.dataset.pane === start));
    document.addEventListener("DOMContentLoaded",
      () => { try{ showTab(TAB, false); }catch(e){} }, {once: true});
  } else {
    showTab(start, false);
  }
})();


// ============================================================ home
// The landing screen: where the wider market is, what today has done, and a
// way into every section. Every number here is one the page already has -
// the strip's own levels and the session the record is kept in.
// ============================================================ the Zerodha look's own panels
// Under the watchlist: the live-orders switch, the open trade with its live result,
// today, and the funds. The strip that sat under the top bar lives here now. Only drawn in the Zerodha look;
// rewritten only when it changes, so it never steals a click or a hover.
let KSIDE_HTML = "", KDASH_HTML = "";
// What the LIVE orders have made today - the real money, apart from the tool's tickets as a whole (the user, 25 Sep 2026: "add
// live order P&L also wherever it needs with the other P&L"). The server gives what closed today (from the fills) and the AI
// desk's open part; the rule tickets' open part is summed here from the tickets themselves, which the fast tick keeps moving.
function livePnl(s){
  const L = s && s.live_pnl;
  if(!L) return null;
  let open = L.ai_open || 0, n = L.ai_open_n || 0;
  for(const pub of Object.values((s && s.tickets) || {})){
    const t = pub && pub.ticket;
    if(t && t.open && t.entry_real){ open += t.pnl || 0; n += 1; }
  }
  return {booked: L.booked || 0, closed: L.closed || 0, open, open_n: n, net: (L.booked || 0) + open, venue: L.venue};
}
// The PAPER trades as their own figure - never added to the real money (the user, 7 Oct 2026: "can you make in the dashboard
// live trades and paper trades separate it shows in same"). Same shape as livePnl: the server gives what closed today and the
// AI desk's open part; the rule tickets' open part is summed here from the tickets with no real position.
function paperPnl(s){
  const P = s && s.paper_pnl;
  if(!P) return null;
  let open = P.ai_open || 0, n = P.ai_open_n || 0;
  for(const pub of Object.values((s && s.tickets) || {})){
    const t = pub && pub.ticket;
    if(t && (t.open || t.status === "OPEN") && !t.entry_real){ open += t.pnl || 0; n += 1; }
  }
  return {booked: P.booked || 0, closed: P.closed || 0, open, open_n: n, net: (P.booked || 0) + open};
}
// The Trend Rider's trades (trend_rider.py), the TradingView rating's (tv_rating.py) and the Camarilla breakout's
// (camarilla.py), badged apart from the tool's own.
const trTag = t => t && t.system === "trend_rider" ? ' <span class="jbadge tr" title="Taken by the Trend Rider">TR</span>'
  : t && (t.system === "tv_rating" || t.system === "tv_ma")       // tv_ma: gold's TradingView MA rule (cfd_rules)
    ? ' <span class="jbadge tv" title="Taken by the TradingView rating">TV</span>'
  : t && t.system === "camarilla" ? ' <span class="jbadge cm" title="Taken by the Camarilla breakout">CM</span>'
  : t && t.system === "big_candle" ? ' <span class="jbadge bc" title="Taken by the big candle">BC</span>' : "";
// Which kind a trade is, on every line that shows one: the Journal's own badges.
const tradeTag = t => t && (t.entry_real || t.live)
  ? ' <span class="jbadge live" title="A real order: placed at the broker">Live</span>'
  : ' <span class="jbadge" title="Paper: no order was placed">Paper</span>';
function kiteSide(s){
  const el = $("kside");
  if(!el || !s) return;
  const col = v => v > 0 ? "var(--up)" : v < 0 ? "var(--down)" : "var(--ink-2)";
  const box = (title, body, cls) => `<div class="kbox${cls ? " " + cls : ""}"><div class="kh">${title}</div><div class="kb">${body}</div></div>`;
  const row = (l, v) => `<div class="kr"><span>${esc(l)}</span><b>${v}</b></div>`;
  const tk = (((s.tickets || {})[CUR]) || {}).ticket;
  const open = !!(tk && (tk.status === "OPEN" || tk.open));
  const ses = s.session || {}, br = s.broker || {};
  // The header owns status, including updates between state renders.
  let h = "";
  const tl = $("tlive");
  if(tl && tl.style.display !== "none"){
    const on = tl.getAttribute("aria-pressed") === "true";
    h += `<div class="kbox kliveb"><div class="kb"><span>Live orders</span>`
      + `<button type="button" class="klive${on ? " on" : ""}" data-kact="live" role="switch" aria-checked="${on}">${on ? "ON" : "OFF"}</button></div></div>`;
  }
  if(open){
    // an Exness trade (BTC, gold) has no strike - its side; an option its strike and type
    const name = tk.cfd ? `${CUR} · ${tk.option_type === "CE" ? "Buy" : "Sell"}`
                        : `${CUR} ${tk.strike != null ? tk.strike + " " : ""}${tk.option_type || ""}`.trim();
    let b = `<div class="knum" style="color:${col(tk.pnl)}">${tk.pnl == null ? "—" : money(tk.pnl)}</div>`
      + row(tk.entry_real ? "Entry (filled)" : "Entry", num(tk.entry)) + row("Now", num(tk.now)) + row("Stop", num(tk.stop));
    const T = tk.targets || [], hit = tk.hit || {};
    b += `<div class="ktg">${T.map((v, i) => { const hh = hit["T" + (i + 1)];
      return `<span class="${hh ? "hit" : ""}">T${i + 1} ${num(v)}${hh ? " ✓" : ""}</span>`; }).join("")}</div>`;
    const tc = $("tclear");
    if(tc && tc.style.display !== "none") b += `<button type="button" class="lbtn kclear" data-kact="clear">Clear ticket</button>`;
    h += box(`Open trade &middot; ${esc(name)}${trTag(tk)}${tradeTag(tk)}`, b);
  } else {
    h += box("Open trade", `<div class="kmuted">No open trade on ${esc(CUR)}. ${esc(($("bias") && $("bias").textContent) || "")}.</div>`);
  }
  const lv = livePnl(s), pp = paperPnl(s);
  const trow = (name, x) => `<tr><td>${name}</td>`
    + (x ? `<td class="r" style="color:${col(x.net)}"><b>${money(x.net)}</b></td><td class="r">${money(x.booked)}</td><td class="r">${money(x.open)}</td>`
         : `<td class="r" style="color:var(--ink-3)">${money(0)}</td><td class="r">—</td><td class="r">—</td>`) + `</tr>`;
  h += box("Today", `<table class="ntab kt"><thead><tr><th></th><th class="r">Result</th><th class="r">Booked</th><th class="r">Open</th></tr></thead>`
    + `<tbody>${trow("Live", lv)}${trow("Paper", pp)}</tbody></table>`
    + (lv ? "" : `<div class="kmuted">no live order today</div>`)
    + `<div class="kgrid3"><div><span>Tickets</span><b>${ses.issued == null ? 0 : ses.issued}</b></div>`
    + `<div><span>To target</span><b>${ses.wins || 0}</b></div><div><span>Stopped out</span><b>${ses.stops || 0}</b></div></div>`, "kb-today");
  let f = "";
  if(br.accounts && br.accounts.length)
    f = br.accounts.map(a => `<table class="ntab kv"><thead><tr><th>${esc((a.kind || "?").toUpperCase())}${a.shared ? " (shared feed)" : ""}`
        + `${a.investor ? " · read-only" : ""}</th><th class="r">${esc(a.server || "")}</th></tr></thead><tbody>`
        + (a.ok ? `<tr><td>Balance</td><td class="r"><b>$${num(a.balance || 0, 2)}</b></td></tr>`
                + `<tr><td>Equity</td><td class="r">$${num(a.equity || 0, 2)}</td></tr>`
                + `<tr><td>Free margin</td><td class="r">$${num(a.freeMargin || 0, 2)}</td></tr>`
                + (a.leverage ? `<tr><td>Leverage</td><td class="r">1:${a.leverage}</td></tr>` : "")
                : `<tr><td colspan="2">${esc(a.detail || "not reachable")}</td></tr>`) + `</tbody></table>`).join("")
        + `<a class="klink" href="/connect-exness">Exness accounts</a>`;
  else if(br.connected && br.funds && br.funds.available != null)
    f = `<div class="knum">${esc(fundsLabel(br.funds))}</div><div class="kmuted">available on ${esc(br.name)}</div>`;
  else if(br.name && br.connect_url === null)
    f = `<div class="kmuted">${esc(br.name)} &middot; ${esc(br.needed_for || "prices only")}</div>`;
  else if(br.name)
    f = `<div class="kmuted">${esc(br.name)} is not connected.</div><a class="klink" href="${esc(br.connect_url || "/connect")}">Connect ${esc(br.name)}</a>`;
  if(s.market_label) f += `<div><button class="klink" type="button" data-kact="switchmarket">Switch market</button></div>`;
  if(f) h += box("Funds", f, "kb-funds");
  el.dataset.instrument = CUR;
  if(h !== KSIDE_HTML){ KSIDE_HTML = h; el.innerHTML = h; }
  if(!el.dataset.wired){
    el.dataset.wired = "1";
    el.addEventListener("click", e => {
      const b = e.target.closest("[data-kact]"); if(!b) return;
      if(!el.contains(b) || el.dataset.instrument !== CUR || !LAST?.indices?.[CUR]) return;
      if(b.dataset.kact === "switchmarket"){ switchMarketShortcut(); return; }
      const t = b.dataset.kact === "live" ? $("tlive") : $("tclear");
      if(t) t.click();
    });
  }
}
// Today's positions, the way Kite's own Positions page lists them (the user, 7 Oct 2026, with a screenshot of it: "make the
// dash board with qty enter ltp and now. ltp as well add it"): every trade of the day with its quantity, its entry (on a
// live order, the broker's average fill), the price now (a closed one: its exit) and its result, each badged Live or
// Paper - in two tables, the open positions and the closed ones (the user, 21 Oct 2026: "in positions separate open
// positions and closed positions"), each with its own live and paper totals. The rule tickets' open rows come from the
// tickets, which the fast tick keeps moving; the closed ones and the AI desk's open ones from the server (positions_today).
let POS_TAB = (() => { try{ return localStorage.getItem("nbs.postab.v1") === "closed" ? "closed" : "open"; }catch(e){ return "open"; } })();
let POS_KIND = (() => { try{ return localStorage.getItem("nbs.poskind.v1") === "paper" ? "paper" : "live"; }catch(e){ return "live"; } })();
// Today's positions, the way Kite's own Positions page lists them (the user, 7 Oct 2026, with a screenshot of it: "make the
// dash board with qty enter ltp and now. ltp as well add it"): each trade's quantity, its entry (on a live order, the
// broker's average fill), the price now (a closed one: its exit) and its result. One table at a time, picked by two rows
// of tabs - open or closed (the user, 21 Oct 2026: "i need a two tabs inside positions not in a single page up and down")
// and live or paper ("live positions separate and paper positions separate as well") - each tab with its count, the
// table with its own total. The rule tickets' open rows come from the tickets, which the fast tick keeps moving; the
// closed ones and the AI desk's open ones from the server (positions_today).
function posTable(s){
  const P = (s && s.positions_today) || {}, rows = [];
  const cfdOf = k => !!(((s.indices || {})[k] || {}).cfd);
  for(const k of (s.order || Object.keys(s.indices || {}))){
    const t = (((s.tickets || {})[k]) || {}).ticket;
    if(t && (t.open || t.status === "OPEN")) rows.push({k, t, open: true});
  }
  for(const t of (P.ai_open || [])) rows.push({k: t.index, t, open: true, ai: true});
  for(const t of (P.closed || [])) rows.push({k: t.index, t, open: false, ai: t.source === "ai"});
  if(!rows.length) return `<p class="kd-s kd-posnone">No trade yet today.</p>`;
  for(const r of rows) r.real = r.open ? !!r.t.entry_real : !!r.t.live;
  const col = v => v > 0 ? "var(--up)" : v < 0 ? "var(--down)" : "var(--ink-2)";
  const qty = (k, t) => {
    const lots = t.lots == null ? 1 : t.lots;
    if(cfdOf(k) || t.cfd) return `${num(lots, 2)} lot`;
    const q = t.qty != null ? t.qty : lots * (t.lot_size || 1);
    // a Delta contract is 0.001 BTC: the BTC it comes to, not a quantity rounded to 0
    return q > 0 && q < 1 ? `${Number(q.toFixed(4)).toLocaleString("en-IN", {maximumFractionDigits: 3})} ${esc(k)}` : num(q, 0);
  };
  const open = POS_TAB === "open", live = POS_KIND === "live";
  const pick = rows.filter(r => r.open === open && r.real === live);
  let total = 0;
  const body = pick.map(({k, t, ai, real}) => {
    const p = t.pnl == null ? null : Number(t.pnl);
    if(p != null) total += p;
    // The strike in its own column, as the user asked ("with the strike value as well"): a CFD (gold, BTC) has none -
    // its side (Buy / Sell) stands there instead.
    const strike = t.strike != null && !(cfdOf(k) || t.cfd)
      ? `${esc(String(Math.round(t.strike)))} ${esc(t.option_type || "")}`
      : esc(t.option_type === "CE" ? "Buy" : t.option_type === "PE" ? "Sell" : (t.option_type || "—"));
    const tag = (ai ? ' <span class="jbadge ai" title="The AI desk\'s trade">AI</span>' : "") + trTag(t) + tradeTag({entry_real: real});
    const when = open ? "open" : `closed ${esc(String(t.closed || "").slice(0, 5))}`;
    return `<tr class="${open ? "" : "kd-closed"}"><td><b>${esc(k)}</b>${tag}<div class="kd-strk"><b>${strike}</b></div><div class="kd-when">${when}</div></td>`
      + `<td><b>${strike}</b></td><td class="r">${qty(k, t)}</td><td class="r">${num(t.entry)}</td>`
      + `<td class="r">${open ? num(t.now) : `${num(t.exit)}<div class="kd-when">exit</div>`}</td>`
      + `<td class="r" style="color:${col(p || 0)}">${p == null ? "no price" : money(p)}</td></tr>`;
  }).join("");
  const n = (o, l) => rows.filter(r => r.open === o && r.real === l).length;
  const tab = (attr, id, on, title, cnt) => `<button type="button" class="lbtn kpos-tab${on ? " on" : ""}" role="tab"`
    + ` aria-selected="${on}" ${attr}="${id}">${title} <span class="kd-posn2">${cnt}</span></button>`;
  const bars = `<div class="kpos-bars"><div class="jsrc kpos-tabs" role="tablist" aria-label="Open or closed">`
    + tab("data-ptab-btn", "open", open, "Open positions", n(true, live)) + tab("data-ptab-btn", "closed", !open, "Closed positions", n(false, live))
    + `</div><div class="jsrc kpos-tabs" role="tablist" aria-label="Live or paper">`
    + tab("data-pkind-btn", "live", live, "Live &middot; real money", n(open, true)) + tab("data-pkind-btn", "paper", !live, "Paper", n(open, false))
    + `</div></div>`;
  const what = `${live ? "live" : "paper"} ${open ? "open" : "closed"}`;
  const table = !pick.length ? `<p class="kd-s kd-posnone">No ${what} position${open ? " right now" : " today"}.</p>`
    : `<table class="kd-tab kd-pos" data-part="${open ? "open" : "closed"}" data-kind="${live ? "live" : "paper"}"><thead><tr>`
      + `<th>Position</th><th>Strike</th><th class="r">Qty</th><th class="r">Entry</th><th class="r">${open ? "LTP" : "Exit"}</th>`
      + `<th class="r">P&amp;L</th></tr></thead><tbody>${body}</tbody>`
      // the total's first cell stands under the strike column, and goes with it on a phone
      + `<tfoot><tr><td class="kd-tfs"></td><td colspan="4" class="r">${live ? "Live &middot; real money" : "Paper"} &middot; `
      + `${open ? "open now" : "booked today"}</td><td class="r" style="color:${col(total)}">${money(total)}</td></tr></tfoot></table>`;
  return bars + `<div class="kpos-panel" role="tabpanel">${table}</div>`;
}
// How many positions today: the open ones (the rule tickets and the AI desk's) and the closed ones.
function posCount(s){
  const P = (s && s.positions_today) || {};
  let open = (P.ai_open || []).length;
  for(const k of (s.order || Object.keys(s.indices || {}))){
    const t = (((s.tickets || {})[k]) || {}).ticket;
    if(t && (t.open || t.status === "OPEN")) open++;
  }
  const closed = (P.closed || []).length;
  return {open, closed, n: open + closed};
}
// The Positions page: what is open now and what is booked, live and paper apart, as headline figures over the table.
let KPOS_HTML = "";
function posPane(s){
  const box = $("kpos");
  if(!box || !s) return;
  const P = s.positions_today || {}, c = posCount(s), lv = livePnl(s), pp = paperPnl(s);
  let openPnl = 0;
  for(const k of (s.order || Object.keys(s.indices || {}))){
    const t = (((s.tickets || {})[k]) || {}).ticket;
    if(t && (t.open || t.status === "OPEN") && t.pnl != null) openPnl += Number(t.pnl);
  }
  for(const t of (P.ai_open || [])) if(t.pnl != null) openPnl += Number(t.pnl);
  const booked = (P.closed || []).reduce((a, t) => a + (t.pnl == null ? 0 : Number(t.pnl)), 0);
  const col = v => v > 0 ? "var(--up)" : v < 0 ? "var(--down)" : "var(--ink-2)";
  const cell = (l, v, c2, sub) => `<div><span>${esc(l)}</span><b style="color:${c2}">${esc(v)}</b>`
    + (sub ? `<small>${esc(sub)}</small>` : "") + `</div>`;
  const sum = cell("Open now", money(openPnl), col(openPnl), `${c.open} position${c.open === 1 ? "" : "s"}`)
    + cell("Booked today", money(booked), col(booked), `${c.closed} closed`)
    + cell("Live · real money", lv ? money(lv.net) : money(0), lv ? col(lv.net) : "var(--ink-3)", lv ? "the broker's own fills" : "no live order today")
    + cell("Paper", pp ? money(pp.net) : money(0), pp ? col(pp.net) : "var(--ink-3)", "no order placed");
  const html = sum + "\u0000" + posTable(s);
  if(html === KPOS_HTML) return;
  KPOS_HTML = html;
  if(!box.dataset.wired && box.addEventListener){
    box.dataset.wired = "1";
    box.addEventListener("click", e => {
      const b = e.target.closest && e.target.closest("[data-ptab-btn],[data-pkind-btn]");
      if(!b) return;
      if(b.dataset.ptabBtn) POS_TAB = b.dataset.ptabBtn === "closed" ? "closed" : "open";
      if(b.dataset.pkindBtn) POS_KIND = b.dataset.pkindBtn === "paper" ? "paper" : "live";
      try{ localStorage.setItem("nbs.postab.v1", POS_TAB); localStorage.setItem("nbs.poskind.v1", POS_KIND); }catch(err){}
      KPOS_HTML = "";
      posPane(LAST);
    });
  }
  $("kpossum").innerHTML = sum;
  $("kposn").textContent = c.n ? `${c.open} open · ${c.closed} closed` : "";
  box.innerHTML = posTable(s);
}
// The broker accounts behind this market, as cards (the redesign, 16 Oct 2026 - the user: "i want dashboard which have to
// show balance and tell the broker name"). Only this market's broker: Zerodha for the Indian indices; Exness (each
// connected account, demo or real) or Delta Exchange for crypto and gold - the two markets never share a card.
// Every figure is one the server already reads for the Funds box; nothing new is fetched for it.
function brokerCards(s, lv){
  const br = s.broker || {};
  if(!br.name) return "";
  const mask = id => { id = String(id || ""); return id.length > 4 ? id.slice(0, 2) + "\u2022\u2022" + id.slice(-2) : id; };
  const usd = v => v == null ? "\u2014" : "$" + num(v, 2);
  const inr = v => v == null ? "\u2014" : "\u20b9" + num(v, 0);
  const cell = (l, v, c) => `<div><span>${l}</span><b${c ? ` style="color:${c}"` : ""}>${v}</b></div>`;
  const pnl = lv ? cell("Today's P&amp;L", esc(money(lv.net)), lv.net > 0 ? "var(--up)" : lv.net < 0 ? "var(--down)" : "")
                 : cell("Today's P&amp;L", esc(money(0)), "var(--ink-3)");
  const card = (o) => `<div class="bk"><div class="bk-h"><span class="bk-logo" style="background:${o.logoBg}">${o.logo}</span>`
    + `<div><b>${o.name}</b><span>${o.sub}</span></div><span class="tag ${o.tagCls}">${o.tag}</span></div>`
    + (o.big != null ? `<div class="bk-bal"><span>${o.bigL}</span><b>${o.big}</b></div>` : "")
    + (o.bar != null ? `<div class="bk-bar" title="${o.barT || ""}"><i style="width:${Math.max(0, Math.min(100, o.bar)).toFixed(1)}%"></i></div>` : "")
    + (o.cells ? `<div class="bk-grid">${o.cells}</div>` : "")
    + (o.foot ? `<div class="bk-f">${o.foot}</div>` : "") + `</div>`;
  const off = (name, logo, bg) => card({name: esc(name), logo, logoBg: bg, sub: esc(br.detail || "Not connected to this account"),
    tag: "Not connected", tagCls: "warn",
    foot: `<a class="lbtn on" href="${esc(br.connect_url || "#")}">Connect ${esc(name)}</a><span>needed for ${esc(br.needed_for || "")}</span>`});
  let out = "";
  if(br.name === "Zerodha"){
    const f = br.funds;
    if(!br.connected) out = off("Zerodha", "Z", "#387ed1");
    else out = card({name: "Zerodha &middot; Kite", logo: "Z", logoBg: "#387ed1",
      sub: br.user_id ? "Client " + esc(mask(br.user_id)) + " &middot; Indian index options" : "Indian index options",
      tag: "Connected", tagCls: "open",
      big: f ? esc(inr(f.available)) : "\u2014", bigL: "Available margin",
      bar: f && f.opening ? (f.used || 0) / f.opening * 100 : null,
      barT: f && f.opening ? `Used ${inr(f.used || 0)} of ${inr(f.opening)}` : "",
      cells: cell("Opening balance", esc(f && f.opening != null ? inr(f.opening) : "\u2014"))
        + cell("Used margin", esc(f && f.used != null ? inr(f.used) : "\u2014")) + pnl,
      foot: (br.since ? `<span>Connected <b>${esc(String(br.since).replace("T", " ").slice(0, 16))}</b></span>` : "")
        + (br.order_ip ? `<span>Order IP <b>${esc(br.order_ip)}</b> registered</span>` : "")
        + (f ? "" : `<span>Balance shows once the tool reads it from Zerodha</span>`)});
  } else if(br.name === "Exness"){
    const accs = (br.accounts || []);
    if(!accs.length) out = off("Exness", "ex", "#1c1c1c");
    else out = accs.map(a => card({name: "Exness", logo: "ex", logoBg: "#1c1c1c",
      sub: `${a.kind === "real" ? "Real" : "Demo"} ${esc(mask(a.id))}${a.server ? " &middot; " + esc(a.server) : ""}${a.shared ? " &middot; the server's own" : ""}`,
      tag: a.ok ? (a.kind === "real" ? "Real money" : "Demo") : "Not reachable", tagCls: a.ok ? (a.kind === "real" ? "open" : "hold") : "warn",
      big: a.ok ? esc(usd(a.equity != null ? a.equity : a.balance)) : "\u2014", bigL: "Equity",
      bar: a.ok && a.equity ? (a.margin || 0) / a.equity * 100 : null, barT: a.ok ? `Margin in use ${usd(a.margin || 0)}` : "",
      cells: a.ok ? cell("Balance", esc(usd(a.balance))) + cell("Free margin", esc(usd(a.freeMargin)))
                    + cell("Leverage", a.leverage ? "1:" + esc(String(a.leverage)) : "\u2014") : "",
      foot: a.ok ? (a.kind === "real" ? "<span>Live orders can use this account</span>" : "<span>Demo money only</span>")
                 : `<span>${esc(a.detail || "The account did not answer")}</span>`})).join("");
  } else {
    const f = br.funds;
    if(!br.connected) out = off(br.name, "&Delta;", "#f7931a");
    else out = card({name: esc(br.name), logo: "&Delta;", logoBg: "#f7931a", sub: "Bitcoin options", tag: "Connected", tagCls: "open",
      big: f ? esc(usd(f.available)) : "\u2014", bigL: "Available",
      cells: cell("Wallet balance", esc(f ? usd(f.balance) : "\u2014")) + cell("In rupees", esc(f && f.inr != null ? inr(f.inr) : "\u2014")) + pnl,
      foot: "<span>Prices need no key; the account is for live orders</span>"});
  }
  return `<div class="kd-l kd-tabh">Broker account${(br.accounts || []).length > 1 ? "s" : ""}</div><div class="bkrow">${out}</div>`;
}
// The Dashboard's summary: today's result and the funds as the two big figures, then every index in a row.
function kiteDash(s){
  const el = $("kdash");
  if(!el || !s) return;
  const col = v => v > 0 ? "var(--up)" : v < 0 ? "var(--down)" : "var(--ink-2)";
  const br = s.broker || {}, lv = livePnl(s), pp = paperPnl(s);
  const order = s.order || Object.keys(s.indices || {});
  const rows = order.map(k => {
    const r = (s.indices || {})[k]; if(!r) return "";
    const bull = r.bias === "BULLISH", bear = r.bias === "BEARISH";
    const tk = (((s.tickets || {})[k]) || {}).ticket, open = !!(tk && (tk.status === "OPEN" || tk.open));
    const conf = r.confidence && r.confidence !== "N/A" ? ` <small>${esc(r.confidence)}</small>` : "";
    return `<tr data-k="${esc(k)}"><td><b>${esc(k)}</b></td><td class="r">${num(r.spot)}</td>`
      + `<td style="color:${bull ? "var(--up)" : bear ? "var(--down)" : "var(--ink-3)"}">${r.cfd ? (bull ? "Buy" : bear ? "Sell" : "No trade") : (bull ? "Buy CE" : bear ? "Buy PE" : "No trade")}${conf}</td>`
      + `<td>${open ? esc(r.cfd || tk.cfd ? (tk.option_type === "CE" ? "Buy" : "Sell")
                                         : `${tk.strike != null ? tk.strike + " " : ""}${tk.option_type || ""}`) + tradeTag(tk) : "—"}</td>`
      + `<td class="r" style="color:${open ? col(tk.pnl) : "var(--ink-3)"}">${open ? money(tk.pnl || 0) : "—"}</td></tr>`;
  }).join("");
  // Exness: the connected accounts' own free margin (the side column's Funds box reads them too) - it
  // used to read only a Zerodha-style broker.funds, so a connected Exness demo showed "not connected".
  const mk = s.markets || [], mo = s.market_options || {};
  const other = mk.length === 2 ? mk.find(m => m !== s.market) : null;
  const cfd = order.some(k => ((s.indices || {})[k] || {}).cfd);
  const pos = posCount(s);
  // The Dashboard at a glance (the user, 7 Oct 2026: "work on dashboard layout"): today's live and paper results, the
  // positions, the funds and the market as one row of figures, then every index in a table. A figure cell is
  // [label, value, colour, the line under it] - values and lines are this page's own text, escaped here.
  const fig = (l, v, c, sub, cls) => `<div${cls ? ` class="${cls}"` : ""}><span>${l}</span><b${c ? ` style="color:${c}"` : ""}>${v}</b>`
    + (sub ? `<small>${sub}</small>` : "") + `</div>`;
  const split = x => `booked ${esc(money(x.booked))} &middot; open ${esc(money(x.open))}`;
  const accF = (br.accounts || []).filter(a => a.ok)[0];
  const fundsV = accF ? "$" + num(accF.freeMargin != null ? accF.freeMargin : (accF.balance || 0), 2)
    : br.connected && br.funds && br.funds.available != null ? fundsLabel(br.funds) : "—";
  const fundsS = accF ? `${esc((accF.kind || "").toUpperCase())} Exness account &middot; balance $${num(accF.balance || 0, 2)}`
    : br.connected && br.funds && br.funds.available != null ? `available on ${esc(br.name)}`
    : `${esc(br.name || "The broker")} is not connected`;
  const sw = mk.length > 1
    ? `<button class="lbtn kd-sw" type="button" data-kact="switchmarket">&#8644; ${other ? "Switch to " + esc(mo[other] || other) : "Switch market"}</button>`
    : `This server runs one market`;
  const h = `<div class="psum kd-kpi">`
    + fig("Live trades &middot; real money", lv ? esc(money(lv.net)) : esc(money(0)), lv ? col(lv.net) : "var(--ink-3)",
          lv ? split(lv) : "No live order today")
    + fig("Paper trades", pp ? esc(money(pp.net)) : esc(money(0)), pp ? col(pp.net) : "var(--ink-3)", pp ? split(pp) : "no order placed")
    + fig("Positions", `${pos.open} open`, pos.open ? "" : "var(--ink-3)",
          `${pos.closed} closed today` + (pos.n ? ` <button class="lbtn kd-poslink" type="button" data-kact="positions">View &rarr;</button>` : ""))
    + fig("Funds available", esc(fundsV), "", fundsS)
    + (s.market_label ? fig("Market", esc(s.market_label), "", sw, "kd-mkt") : "")
    + `</div>`
    + brokerCards(s, lv)
    + `<div class="kd-l kd-tabh">Markets</div>`
    + `<table class="kd-tab"><thead><tr><th>${cfd ? "Market" : "Index"}</th>${cfd ? '<th class="r">Price</th>' : '<th class="r">Index price</th>'}<th>Signal</th><th>Open trade</th><th class="r">Result</th></tr></thead>`
    + `<tbody>${rows}</tbody></table>`;
  if(h !== KDASH_HTML){ KDASH_HTML = h; el.innerHTML = h; }
  if(!el.dataset.wired){
    el.dataset.wired = "1";
    el.addEventListener("click", e => {
      const b = e.target.closest("[data-kact]");
      if(b && b.dataset && b.dataset.kact === "switchmarket"){ switchMarketShortcut(); return; }
      if(b && b.dataset && b.dataset.kact === "positions"){ showTab("positions"); return; }
      const tr = e.target.closest("tr[data-k]"); if(!tr) return;
      selectIndex(tr.dataset.k); showTab("signal");
    });
  }
}

// THE BIG CANDLE (big_candle.py; the user, 26 Oct 2026: "add the big candle in our rules with live orders"): each
// switched-on index's reading today and its open big-candle ticket, and those tickets' record so far (real fills where
// there were real orders). Its own slot on the home pane (#bcdash), outside #kdash, so a phone - where #kdash is
// hidden - shows it too. Shown only once an index is switched on in Trade settings, or there is a trade to show.
function bigCandleDash(s, order){
  const bc = s && s.big_candle;
  if(!bc || !bc.by_index) return "";
  const by = bc.by_index, rec = bc.record || {}, td = bc.today || {};
  const isOpen = tk => !!(tk && (tk.status === "OPEN" || tk.open));
  const shown = order.filter(k => by[k] && (by[k].on || isOpen(by[k].ticket)));
  if(!shown.length && !rec.closed) return "";
  const col = v => v > 0 ? "var(--up)" : v < 0 ? "var(--down)" : "var(--ink-2)";
  const say = r => {
    if(!r.on) return "switched off - its open trade runs to its exit";
    const f = r.first;
    if(f) return `today's big candle: the ${esc(f.at)} close, ${f.side > 0 ? "a call" : "a put"}`;
    return esc(r.why || "waiting for the day's first big candle");
  };
  const rows = shown.map(k => {
    const r = by[k], tk = r.ticket, open = isOpen(tk);
    return `<div class="bc-row"><b class="bc-k">${esc(k)}</b>`
      + `<span class="bc-res" style="color:${open ? col(tk.pnl) : "var(--ink-3)"}">${open ? esc(money(tk.pnl || 0)) : "no trade open"}</span>`
      + `<span class="bc-say">${say(r)}</span>`
      + (open ? `<span class="bc-trade">${tk.strike != null ? esc(String(tk.strike)) + " " : ""}${esc(tk.option_type || "")} &middot; `
                + `${num(tk.entry, 2)}${tk.now != null ? ` &rarr; ${num(tk.now, 2)}` : ""}</span>` : "")
      + `</div>`;
  }).join("");
  const won = rec.closed ? ` &middot; ${rec.wins} won` : "";
  return `<div class="bc-h">Big candle</div>`
    + `<p class="bc-sub">The day's first big 15-minute candle, as one of the index's own tickets when nothing else is open - `
    + `real orders where that index's live orders are on. `
    + `So far: <b>${rec.closed || 0}</b> closed${won}, <b style="color:${col(rec.net || 0)}">${esc(money(rec.net || 0))}</b>`
    + (td.closed ? ` &middot; today ${esc(money(td.net))}` : "") + `.</p>` + rows;
}

// THE NIFTY ORB, ON PAPER (orb_paper.py; the user, 5 Dec 2026: "build nifty orb on paper and restart"): today's
// opening range and whether it is a wide day, the breakout once it closes, the open paper ticket, and the record so far.
// Paper only - its book has no listener, so it never places a real order. Its own slot on the home pane (#orbdash),
// outside #kdash, so a phone shows it too.
function orbLegacy(l, label="60m"){
  if(!l || (!l.status && !l.record)) return "";
  const r = l.record;
  return `<div class="bc-h">Nifty ORB ${label} &middot; legacy paper &middot; read only</div>`
    + (l.status ? `<p class="bc-sub"><b>${esc(l.status)}</b></p>` : "")
    + (r ? `<p class="bc-sub">${label} record · ${r.closed} closed · ${r.priced} with P&amp;L · ${r.wins} won `
      + `· ${r.priced ? esc(money(r.net)) : "P&amp;L unavailable"}</p>` : "");
}
function orbDash(s){
  const o = s && s.orb;
  if(!o || o.version !== "orb_15m_1p5r" || !o.by_index) return "";
  const rec = o.record || {}, td = o.today || {};
  const isOpen = tk => !!(tk && (tk.status === "OPEN" || tk.open));
  const col = v => v > 0 ? "var(--up)" : v < 0 ? "var(--down)" : "var(--ink-2)";
  const say = r => {
    const f = r.first;
    if(f) return `today's breakout: the ${esc(f.at)} close, ${f.side > 0 ? "above the range - a call" : "below the range - a put"}`;
    return esc(r.why || "waiting for today's opening range");
  };
  const rangeLine = r => r.range_high == null ? "" :
    `<span class="bc-say">Range ${num(r.range_low, 2)}&ndash;${num(r.range_high, 2)}`
    + (r.wide == null ? "" : ` &middot; ${r.wide ? "wide day" : "narrow day"}`
       + (r.ratio != null && r.median != null ? ` (${num(r.ratio, 2)} of the usual day, median ${num(r.median, 2)})` : ""))
    + `</span>`;
  const rows = (o.order || Object.keys(o.by_index)).filter(k => o.by_index[k]).map(k => {
    const r = o.by_index[k], tk = r.ticket, open = isOpen(tk);
    return `<div class="bc-row"><b class="bc-k">${esc(k)}</b>`
      + `<span class="bc-res" style="color:${open ? col(tk.pnl) : "var(--ink-3)"}">${open ? esc(money(tk.pnl || 0)) : "no trade open"}</span>`
      + `<span class="bc-say">${say(r)}</span>` + rangeLine(r)
      + (open ? `<span class="bc-trade">${tk.strike != null ? esc(String(tk.strike)) + " " : ""}${esc(tk.option_type || "")} &middot; `
                + (tk.tracked_on === "premium" && tk.targets?.length === 1 &&
                   [tk.entry, tk.stop, tk.targets[0]].every(Number.isFinite) && 0 < tk.stop &&
                   tk.stop < tk.entry && tk.entry < tk.targets[0]
                  ? `Frozen option entry ${num(tk.entry, 2)} · Premium stop ≤ ${num(tk.stop, 2)}`
                    + ` · Premium target ≥ ${num(tk.targets[0], 2)} (1.5R)`
                    + (Number.isFinite(tk.now) ? ` · Last premium ${num(tk.now, 2)}` : "")
                    + (Number.isFinite(tk.index_stop) ? ` · Index reference only ${num(tk.index_stop, 2)}` : "")
                  : "Premium levels unavailable") + `</span>` : "")
      + `</div>`;
  }).join("");
  const won = rec.closed ? ` &middot; ${rec.wins} won` : "";
  return `<div class="bc-h">Nifty ORB 15m &middot; paper</div>`
    + `<p class="bc-sub">The first 15 minutes (09:15&ndash;09:30 IST), then the first 15-minute close beyond it up to 15:00, `
    + `only on a wide day. One trade a day. The opposite end of the breakout candle estimates the option stop. `
    + `Option trades trigger the stop or experimental 1.5R target (unvalidated). Planned fallback at 15:15 IST. `
    + `Paper only - never a real order. Exit prices are estimates based on observed trades. Feed gaps can leave tickets unresolved. `
    + (o.record == null ? "15m record unavailable." : `15m record (1.5R only): <b>${rec.closed || 0}</b> closed${won}, <b style="color:${col(rec.net || 0)}">${esc(money(rec.net || 0))}</b>`
    + (td.closed ? ` &middot; today ${esc(money(td.net))}` : "")) + `</p>`
    + (o.journal_15m?.status ? `<p class="bc-sub"><b>${esc(o.journal_15m.status)}</b></p>` : "")
    + (o.history_error ? `<p class="bc-sub">History for the wide-day check: ${esc(o.history_error)}</p>` : "") + rows
    + orbLegacy(o.legacy_15m, "15m without target") + orbLegacy(o.legacy_60m);
}

// GATE TRACKS (the user, 16 Oct 2026, after AITOS's "gate tracks" screen: "yes" to drawing the tool's own checks that
// way). One track per index: the checks the tool applies before a ticket, in its order - the reading's own (the rules'
// votes, ADX, room and reward:risk, or a Trend Rider / TradingView rule's conditions), then the ticket's own hold and the
// session. The first one not met is the HOLD and the ones after it are not reached yet. Display only: built from the
// same reading and ticket hold the Signal card shows - nothing here decides a trade.
const GT_SESSION = {closed: 1, early: 1, auction: 1, maxed: 1, won: 1, loss_limit: 1};
const GT_LONG = {Votes: "the votes to agree", ADX: "trend strength (ADX)", Room: "room to run",
                 "R:R": "reward to risk", Data: "a live price"};
function gateSteps(r, ts){
  const wait = (ts && ts.wait) || null, code = wait && wait.code;
  const steps = [{n: "Data", ok: r.spot != null, d: r.spot != null ? "price live" : "no price yet"}];
  const rows = r.rule && Array.isArray(r.rule.filters) ? r.rule.filters : null;
  if(rows && rows.length){
    for(const f of rows) steps.push({n: String(f.name || "").replace(/^TradingView /, "TV "), ok: f.ok == null ? null : !!f.ok,
                                     d: f.reading || ""});
  } else {
    const lined = r.bias === "BULLISH" || r.bias === "BEARISH" || !!r.adx_blocked || !!r.not_worth_it || !!r.macd_blocked;
    // "All must agree" (Trade settings, 21 Oct 2026) holds at the ticket: the votes step is where it shows
    const allv = code === "all_votes";
    steps.push({n: "Votes", ok: lined && !allv, d: `${r.agree || 0} for \u00b7 ${r.dissent || 0} against` + (allv ? " \u00b7 needs all" : "")});
    const need = r.adx_needed;
    steps.push({n: "ADX", ok: r.adx == null ? null : !r.adx_blocked && (need == null || r.adx >= need),
                d: r.adx == null ? "" : `ADX ${num(r.adx, 1)}` + (need != null ? ` \u00b7 needs ${num(need, 0)}` : "")});
    steps.push({n: "Room", ok: !r.not_worth_it, d: r.reach_points != null ? `${num(r.reach_points, 0)} pts` : ""});
    const rr = r.ticket_gate_ratio, rn = r.ticket_gate_need;
    steps.push({n: "R:R", ok: rr == null || rn == null ? null : rr >= rn,
                d: rr == null ? "" : `${num(rr, 2)}x` + (rn != null ? ` \u00b7 needs ${num(rn, 1)}x` : "")});
  }
  const sess = !!(code && GT_SESSION[code]);
  const held = !!(code && !sess && code !== "neutral" && code !== "position_open" && code !== "all_votes");
  steps.push({n: "Ticket", ok: !held, d: held ? (wait.badge || "") : ""});
  steps.push({n: "Market", ok: !sess, d: sess ? (wait.badge || "") : "open"});
  return {steps, sess, held, wait};
}
// One index's stage: [label, tone, the line under it, the index of the HOLD step or -1, in trade]
function gateStage(r, ts, g){
  const tk = ts && ts.ticket, open = !!(tk && (tk.open || tk.status === "OPEN")), st = g.steps;
  if(open) return ["In trade", "up", `${tk.strike != null ? tk.strike + " " : ""}${tk.option_type || ""} \u00b7 ${money(tk.pnl || 0)}`, -1, true];
  if(g.sess) return [g.wait.badge || "Closed", "mute", g.wait.base || g.wait.why || "", st.length - 1, false];
  const hold = st.findIndex(x => x.ok === false);
  if(hold < 0) return ["Entry ready", "up", "every check passes", -1, false];
  if(st[hold].n === "Ticket") return [g.wait.badge || "Waiting", "warn", g.wait.base || g.wait.why || "", hold, false];
  return [hold <= 1 ? "Watching" : "Building", hold <= 1 ? "mute" : "warn",
          `Waiting for ${GT_LONG[st[hold].n] || st[hold].n}${st[hold].d ? " \u2014 " + st[hold].d : ""}`, hold, false];
}
function gateRow(k, r, ts){
  const g = gateSteps(r, ts), [stage, tone, why, hold, open] = gateStage(r, ts, g);
  const sys = r.rule ? (r.rule.system === "tv_rating" ? "TradingView" : r.rule.label || "Rule") : "Rules";
  const dots = g.steps.map((x, i) => {
    const cls = open ? "done" : g.sess ? (i === hold ? "hold" : "ahead")
      : hold < 0 || i < hold ? (x.ok === null ? "ahead" : "done") : i === hold ? "hold" : (x.ok ? "met" : "ahead");
    const t = esc(x.n + (x.d ? " \u00b7 " + x.d : "")).replace(/"/g, "&quot;");
    return `<li class="gt-${cls}" title="${t}"><i></i><span>${esc(x.n)}</span>`
      + `</li>`;
  }).join("");
  return `<div class="gt-row" data-k="${esc(k)}"><div class="gt-name"><b>${esc(k)}</b><small>${esc(sys)}</small></div>`
    + `<ol class="gt-track">${dots}</ol>`
    + `<div class="gt-stage"><b class="gt-${tone}">${esc(stage)}</b>${why ? `<small>${esc(why)}</small>` : ""}</div></div>`;
}
let GT_HTML = "";
function gateTracks(s){
  const el = $("kdgates");
  if(!el || !s) return;
  const order = s.order || Object.keys(s.indices || {});
  const rows = order.map(k => { const r = (s.indices || {})[k]; return r ? gateRow(k, r, (s.tickets || {})[k]) : ""; }).join("");
  const h = rows || `<div class="gnote">Waiting for the first reading.</div>`;
  if(h === GT_HTML) return;
  GT_HTML = h;
  el.innerHTML = h;
  if(!el.dataset.wired){
    el.dataset.wired = "1";
    el.addEventListener("click", e => {
      const row = e.target.closest(".gt-row[data-k]"); if(!row) return;
      selectIndex(row.dataset.k); showTab("signal");
    });
  }
}
// TODAY'S MOVERS (the user, 16 Oct 2026: "yes" to AITOS's "flow up / flow down top 20"): one index's own stocks ranked
// by today's move, from the market map's streamed prices (/api/map) - the 10 rising most and the 10 falling most.
// Context only: breadth was tested as a vote (breadth_study.py) and did not improve the trades.
function moversRank(tiles, n){
  const t = (tiles || []).filter(x => x && x.pct != null && isFinite(x.pct));
  const up = t.filter(x => x.pct > 0).sort((a, b) => b.pct - a.pct).slice(0, n);
  const down = t.filter(x => x.pct < 0).sort((a, b) => a.pct - b.pct).slice(0, n);
  const max = Math.max(0.01, ...t.map(x => Math.abs(x.pct)));
  return {up, down, max, total: t.length};
}
function moverRow(x, max){
  const c = x.pct > 0 ? "var(--up)" : "var(--down)";
  return `<div class="mv-r"><div><b>${esc(x.sym)}</b><small>${esc(x.sector || "")}</small></div>`
    + `<div><div class="mv-b" style="width:${Math.max(4, Math.round(100 * Math.abs(x.pct) / max))}%;background:${c}"></div></div>`
    + `<div class="r" style="color:${c}">${x.pct > 0 ? "+" : "\u2212"}${num(Math.abs(x.pct), 2)}%</div></div>`;
}
// ...and on the Signal page, where the AI desk's checks were (the user, 16 Oct 2026: "instead of ai desk you can add those
// top movers over there per index"): the index on screen's 5 rising and 5 falling most, from the constituent prices the
// heat map has just fetched for it (MAPDATA) - no fetch of its own. Nothing for an index with no stock list, or Exness.
// MARKET X-RAY (the user, 27 Oct 2026, after order-block.com's Market X-Ray: "threads coming out of sensex and going
// through all the market and showing what is going up and what is going down and the thread should go from our votes
// and then the signal fires", "same like in the website"; a page of its own the same day: "give me separate tab so it can
// have lot of space"). The index on screen at the start; a thread to each of its own stocks - green up, red down,
// brighter the bigger the move (the market map's streamed prices, MAPDATA), every one named, the box as tall as they need;
// the stocks' threads gathered, then the tool's own votes and checks, each lit when it agrees and dark when it does not;
// the signal at the end, fired when every check is met, or the check it waits on. Light runs along the lit threads (still,
// under prefers-reduced-motion). Display only: the stocks are context - breadth was tested as a vote and did not help -
// and the votes and checks are the ones the ticket reads (gateSteps / gateStage, the Gate tracks' own). Left to right on
// a wide screen; on a phone top to bottom, the rising stocks in a column on the left and the falling on the right.
const XR = {inst: {}, raf: 0, last: 0, still: (() => { try{ return matchMedia("(prefers-reduced-motion: reduce)").matches; }catch(e){ return false; } })()};
function xrModel(s){
  const k = CUR, r = s && (s.indices || {})[k];
  if(!r) return null;
  const ts = (s.tickets || {})[k], w = (s.why || {})[k] || {};
  // the map's list for this index (null until it has come): every stock listed, priced or not - none for an index with
  // no list of its own (Midcap)
  const map = MAPDATA && MAPDATA.index === k ? MAPDATA.tiles || [] : null;
  const stocks = (map || []).filter(t => t && t.pct != null && isFinite(t.pct)).map(t => ({n: t.sym, p: t.pct}))
    .sort((a, b) => b.p - a.p);
  const g = gateSteps(r, ts), st = gateStage(r, ts, g);
  const lean = r.bias === "BULLISH" ? 1 : r.bias === "BEARISH" ? -1 : 0;
  const short = (t, n) => { t = String(t || ""); return t.length > n ? t.slice(0, n - 1).trimEnd() + "…" : t; };
  let checks = [];
  if(r.rule && Array.isArray(r.rule.filters) && r.rule.filters.length){
    checks = r.rule.filters.map(f => ({n: short(String(f.name || "").replace(/^TradingView /, "TV "), 18), v: f.ok == null ? 0 : f.ok ? 2 : -2}));
  } else {
    checks = (w.votes || []).map(v => ({n: short(v.name, 12), v: v.vote == null ? 0 : v.vote > 0 ? 1 : v.vote < 0 ? -1 : 0}));
    for(const x of g.steps) if(["ADX", "Room", "R:R"].includes(x.n)) checks.push({n: x.n, v: x.ok == null ? 0 : x.ok ? 2 : -2});
  }
  const tk = ts && ts.ticket, open = !!(tk && (tk.open || tk.status === "OPEN"));
  const side = open ? (tk.option_type === "PE" ? -1 : 1) : lean;
  // the call is the Signal card's own headline (Buy CE / Buy PE whenever the votes lean - the user, 27 Oct 2026: "banknifty
  // shows a trade in signal but it does[n't] show in market x ray"); it FIRES - the ring that breathes - only when a
  // ticket is open or every check passes, and is HELD, with what holds it, when a check or the session does
  const fired = open || st[0] === "Entry ready", held = !open && !!lean && !fired;
  const call = v => r.cfd ? (v > 0 ? "BUY" : "SELL") : (v > 0 ? "BUY CE" : "BUY PE");
  const word = open ? `IN TRADE · ${tk.strike != null ? tk.strike + " " : ""}${tk.option_type || ""}` : lean ? call(lean) : "NO TRADE";
  const hs = st[3] >= 0 ? g.steps[st[3]] : null, sess = !!(hs && (hs.n === "Market" || hs.n === "Ticket"));
  const sub = held ? `held \u00b7 ${sess ? String(st[0] || "").toLowerCase() : "waiting for " + hs.n}` : "";
  // today's ticket after it has closed (a stop, a target, the bell): still on the page until the next one
  const closed = !!(tk && !open && /^CLOSED/.test(String(tk.status || "")));
  const doneK = closed ? `${tk.strike != null ? tk.strike + " " : ""}${tk.option_type || ""}`.trim() : "";
  const doneWhy = closed ? String(tk.status).replace(/^CLOSED\s*[\u2014-]?\s*/, "") || "closed" : "";
  const done = closed ? `${doneK} \u00b7 ${doneWhy}` : "";
  const tr = r.trend || {};
  return {k, spot: r.spot, pct: tr.day_change_pct, stocks, listed: map ? map.length : null, checks, side, fired, held, word,
          sub, done, doneK, doneWhy, sess, hold: st[0] || "", why: st[2] || "",
          up: stocks.filter(x => x.p > 0).length, down: stocks.filter(x => x.p < 0).length};
}
// a check's state on the drawing (the user, 28 Oct 2026: "if the vote pass it dont show green or tick or something"):
// 1 passed - a check met, or a vote with the market's lean; -1 not - a check not met, or a vote against the lean; 0 no
// reading, or an abstaining vote; null a vote while the market has no lean (drawn as its own way, an arrow)
function xrPass(c, side){
  return c.v === 2 ? 1 : c.v === -2 ? -1 : !c.v ? 0 : side ? (c.v === side ? 1 : -1) : null;
}
function xrSig(m){
  return m ? [m.k, m.spot != null ? Math.round(m.spot) : "", m.pct != null ? m.pct.toFixed(2) : "", m.word, m.sub, m.done, m.why, m.side,
              m.stocks.map(x => x.n + x.p.toFixed(2)).join(","), m.checks.map(x => x.n + x.v).join(",")].join("|") : "";
}
// one place the X-Ray is drawn: {box, canvas, say, title}; laid out again when the data, the size or the theme change
// the one place it is drawn: {box, canvas, say, title}; laid out again when the data, the size or the theme change
function xrInst(id, box, say, title){
  let x = XR.inst[id];
  if(!x){
    const canvas = document.createElement("canvas");
    canvas.className = "xr";
    canvas.setAttribute("aria-hidden", "true");
    box.appendChild(canvas);
    x = XR.inst[id] = {box, canvas, say, title, sig: "", seen: false, paths: [], static: null};
    if(typeof IntersectionObserver === "function"){
      new IntersectionObserver(es => { for(const e of es) x.seen = e.isIntersecting; xrLoop(); }).observe(box);
    } else x.seen = true;
    // laid out again at its new size - a phone turned, the page shown (a hidden box has no size, so nothing is drawn there)
    if(typeof ResizeObserver === "function") new ResizeObserver(() => { if(x.m){ x.sig = ""; xrUpdate(x, x.m); } }).observe(box);
  }
  return x;
}
// a phone's two columns: rising on the left, falling on the right, the biggest move at the top of each; a stock that has
// not moved goes under the shorter one
function xrCols(stocks){
  const L = stocks.filter(s => s.p > 0), R = stocks.filter(s => s.p < 0).sort((a, b) => a.p - b.p);
  for(const s of stocks.filter(s => s.p === 0)) (L.length <= R.length ? L : R).push(s);
  return [L, R];
}
// how tall the box is drawn: a row for every stock so each one has its name - down a wide box, or down the taller of a
// phone's two columns - with the votes and the signal after
const XR_ROW = 18, XR_WIDE = 560;
const XR_T = {top: 96, row: XR_ROW + 2, gat: 52, chk: 110, sig: 230, end: 64};     // end: room for two lines under the ring
function xrHeight(W, m){
  const n = m ? m.stocks.length : 0;
  if(W >= XR_WIDE) return Math.max(460, XR_ROW * n + 110);
  const rows = Math.max(1, ...(m ? xrCols(m.stocks) : [[], []]).map(c => c.length));
  return XR_T.top + (rows - 1) * XR_T.row + XR_T.gat + XR_T.sig + XR_T.end;
}
function xrFit(x, m){
  const W = Math.round(x.box.clientWidth);
  if(W < 10 || !m) return;
  const h = xrHeight(W, m) + "px";
  if(x.box.style.height !== h) x.box.style.height = h;
}
function xrBez(a, b, c, d, t){
  const u = 1 - t;
  return [u*u*u*a[0] + 3*u*u*t*b[0] + 3*u*t*t*c[0] + t*t*t*d[0], u*u*u*a[1] + 3*u*u*t*b[1] + 3*u*t*t*c[1] + t*t*t*d[1]];
}
function xrLayout(x, m){
  const dpr = Math.min(2, window.devicePixelRatio || 1);
  const W = Math.max(280, Math.round(x.box.clientWidth)), H = Math.max(260, Math.round(x.box.clientHeight));
  x.canvas.width = W * dpr; x.canvas.height = H * dpr;
  x.canvas.style.width = W + "px"; x.canvas.style.height = H + "px";
  const tall = W < XR_WIDE;
  const col = {up: css("--up") || "#19e58c", down: css("--down") || "#ff4d67", ink: css("--ink") || "#eee",
               ink2: css("--ink-2") || "#aaa", ink3: css("--ink-3") || "#888", bd: css("--bd") || "#333",
               acc: css("--accent") || "#7b7bff", surf: css("--surface") || "#111"};
  const mono = css("--f-mono") || "monospace", ui = css("--f-ui") || "sans-serif";
  const n = m.stocks.length, maxp = Math.max(.25, ...m.stocks.map(s => Math.abs(s.p)));
  // a curve that leaves and arrives level: across on a wide box, down on a phone
  const across = (p0, p1) => [p0, [(p0[0] + p1[0]) / 2, p0[1]], [(p0[0] + p1[0]) / 2, p1[1]], p1];
  const down = (p0, p1) => [p0, [p0[0], (p0[1] + p1[1]) / 2], [p1[0], (p0[1] + p1[1]) / 2], p1];
  const curve = tall ? down : across;
  const paths = [], stockPts = [];
  const thread = (segs, s) => {
    const k = Math.min(1, Math.abs(s.p) / maxp);
    paths.push({segs, c: s.p > 0 ? col.up : s.p < 0 ? col.down : col.ink3, a: .18 + .55 * k, w: .8 + 1.2 * k,
                live: s.p !== 0, sp: .25 + .5 * k, k});
  };
  let I, G, S, checkAt, cols = null, c = 0;
  if(!tall){
    // across: the index, a row for each stock (the biggest rise at the top, the biggest fall at the foot), gathered,
    // the checks, the signal
    const U = {idx: .06, stk: .34, gat: .56, chk: .75, sig: .93};
    I = [U.idx * W, H / 2]; G = [U.gat * W, H / 2]; S = [U.sig * W, H / 2];
    m.stocks.forEach((s, i) => {
      const pt = [U.stk * W, n > 1 ? H * (.05 + .9 * i / (n - 1)) : H / 2];
      thread([across(I, pt), across(pt, G)], s);
      stockPts.push({pt, s, side: 1});
    });
    // the checks bunched about the middle - a long list of stocks does not spread seven checks over a metre of screen
    checkAt = v => [U.chk * W, H / 2 + (v - .5) / .76 * Math.min(.76 * H, (m.checks.length - 1) * 58)];
  } else {
    // down a phone: the index at the top, its rising stocks in a column on the left and the falling on the right, each
    // reached by a branch off its own strand down the middle, gathered under them, the checks in a row, the signal
    const cx = W / 2;
    c = Math.min(46, W * .13);
    const [L, R] = cols = xrCols(m.stocks), rows = Math.max(1, L.length, R.length);
    const y0 = XR_T.top, yE = y0 + (rows - 1) * XR_T.row;
    I = [cx, 44]; G = [cx, yE + XR_T.gat]; S = [cx, G[1] + XR_T.sig];
    [[L, -1], [R, 1]].forEach(([list, d]) => list.forEach((s, i) => {
      const pt = [cx + d * c, y0 + i * XR_T.row], sx = cx + d * 5, bx = sx + (pt[0] - sx) * .3;
      thread([[I, [sx, I[1] + (pt[1] - I[1]) * .6], [bx, pt[1]], pt],
              [pt, [bx, pt[1]], [sx, pt[1] + (G[1] - pt[1]) * .6], G]], s);
      stockPts.push({pt, s, side: d});
    }));
    checkAt = v => [W * v, G[1] + XR_T.chk];
  }
  if(!n) paths.push({segs: [curve(I, G)], c: col.ink3, a: .35, w: 1.2, live: true, sp: .4, k: 0});
  const nc = m.checks.length;
  const checkPts = m.checks.map((c, i) => {
    const pt = checkAt(nc > 1 ? (tall ? .08 + .84 * i / (nc - 1) : .12 + .76 * i / (nc - 1)) : .5);
    // passed green, not passed red, no reading grey; a vote with no lean yet in its own way's colour
    const st = xrPass(c, m.side);
    const cc = st === 1 ? col.up : st === -1 ? col.down : st === 0 ? col.ink3 : c.v > 0 ? col.up : col.down;
    const agrees = st === 1;
    paths.push({segs: [curve(G, pt)], c: cc, a: st === 0 ? .18 : .55, w: 1.4, live: st !== 0, sp: .45});
    paths.push({segs: [curve(pt, S)], c: agrees ? (m.side < 0 ? col.down : col.up) : col.ink3, a: agrees ? .7 : .14,
                w: agrees ? 1.8 : 1, live: agrees, sp: .55});
    return {pt, c, cc, agrees, st};
  });
  // the still layer: every thread, every node, every word
  const off = document.createElement("canvas");
  off.width = W * dpr; off.height = H * dpr;
  const g = off.getContext("2d");
  g.scale(dpr, dpr);
  g.lineCap = "round";
  for(const p of paths){
    g.globalAlpha = p.a; g.strokeStyle = p.c; g.lineWidth = p.w;
    for(const sg of p.segs){ g.beginPath(); g.moveTo(...sg[0]); g.bezierCurveTo(...sg[1], ...sg[2], ...sg[3]); g.stroke(); }
  }
  g.globalAlpha = 1;
  const dot = (pt, r, c, ring) => { g.beginPath(); g.arc(pt[0], pt[1], r, 0, 7); g.fillStyle = c; g.fill();
                                    if(ring){ g.lineWidth = 1.5; g.strokeStyle = ring; g.stroke(); } };
  // words sit on a halo of the card's own colour, so the threads under them do not run through the letters
  const label = (t, pt, dx, dy, c, f, align) => { g.font = f; g.textAlign = align || "left"; g.textBaseline = "middle";
                                                  g.lineJoin = "round"; g.lineWidth = 3.5; g.strokeStyle = col.surf;
                                                  g.strokeText(t, pt[0] + dx, pt[1] + dy);
                                                  g.fillStyle = c; g.fillText(t, pt[0] + dx, pt[1] + dy); };
  const pct = v => `${v > 0 ? "+" : v < 0 ? "\u2212" : ""}${Math.abs(v).toFixed(2)}%`;
  // the index
  dot(I, 7, col.acc, col.ink);
  const ip = m.pct == null ? "" : pct(m.pct);
  if(tall){
    label(m.k, I, 14, -7, col.ink, `600 13px ${ui}`);
    label(`${m.spot != null ? num(m.spot, 0) : ""} ${ip}`, I, 14, 9, m.pct >= 0 ? col.up : col.down, `500 12px ${mono}`);
  } else {
    label(m.k, I, 0, -24, col.ink, `600 13px ${ui}`, "center");
    label(m.spot != null ? num(m.spot, 0) : "", I, 0, 20, col.ink2, `500 12px ${mono}`, "center");
    label(ip, I, 0, 35, m.pct >= 0 ? col.up : col.down, `600 12px ${mono}`, "center");
  }
  // the stocks: every one a dot and its words - beside it across a wide box, on the outside of its column on a phone,
  // where the longest name sets a size that fits them all inside the box
  const words = q => `${q.s.n} ${pct(q.s.p)}`;
  let fs = tall ? 10.5 : 11;
  if(tall && stockPts.length){
    g.font = `500 ${fs}px ${mono}`;
    const room = W / 2 - c - 8 - 3, widest = Math.max(...stockPts.map(q => g.measureText(words(q)).width));
    if(widest > room) fs = Math.max(8.5, Math.floor(fs * room / widest * 10) / 10);
  }
  stockPts.forEach(q => {
    const k = Math.min(1, Math.abs(q.s.p) / maxp), sc = q.s.p > 0 ? col.up : q.s.p < 0 ? col.down : col.ink3;
    dot(q.pt, 2 + 1.5 * k, sc);
    label(words(q), q.pt, q.side < 0 ? -8 : 8, 0, sc, `500 ${fs}px ${mono}`, q.side < 0 ? "right" : "left");
  });
  if(cols){
    label(`Rising \u00b7 ${cols[0].filter(s => s.p > 0).length}`, I, -14, XR_T.top - 44 - 22, col.up, `600 11px ${ui}`, "right");
    label(`Falling \u00b7 ${cols[1].filter(s => s.p < 0).length}`, I, 14, XR_T.top - 44 - 22, col.down, `600 11px ${ui}`);
  }
  if(!n) label(m.listed ? `Waiting for the first prices of its ${m.listed} stocks`
               : m.listed === 0 ? `No stock list for ${m.k} - its votes and checks only` : `Loading ${m.k}'s stocks\u2026`,
               [(I[0] + G[0]) / 2, (I[1] + G[1]) / 2], 0, tall ? 0 : -14, col.ink3, `500 12px ${ui}`, "center");
  // the gathering point: how many up, how many down
  dot(G, 4, col.ink2);
  if(n) label(`${m.up}\u25b2 ${m.down}\u25bc`, G, tall ? 10 : 0, tall ? 0 : -16, col.ink2, `600 11px ${mono}`, tall ? "left" : "center");
  // the checks: in each node a tick (passed), a cross (not), a dash (no reading) or, with no lean yet, the vote's own
  // arrow - drawn as lines, not characters, so no font can drop them
  const mark = q => {
    const [x, y] = q.pt;
    g.strokeStyle = g.fillStyle = col.surf; g.lineWidth = 1.9; g.lineJoin = g.lineCap = "round"; g.beginPath();
    if(q.st === 1){ g.moveTo(x - 3.4, y + .2); g.lineTo(x - 1, y + 2.6); g.lineTo(x + 3.4, y - 2.7); g.stroke(); }
    else if(q.st === -1){ g.moveTo(x - 2.7, y - 2.7); g.lineTo(x + 2.7, y + 2.7); g.moveTo(x + 2.7, y - 2.7); g.lineTo(x - 2.7, y + 2.7); g.stroke(); }
    else if(q.st === 0){ g.moveTo(x - 3, y); g.lineTo(x + 3, y); g.stroke(); }
    else { const d = q.c.v > 0 ? -1 : 1; g.moveTo(x, y + 3.4 * d); g.lineTo(x - 3.6, y - 2.6 * d); g.lineTo(x + 3.6, y - 2.6 * d); g.closePath(); g.fill(); }
  };
  checkPts.forEach((q, i) => {
    dot(q.pt, 8, q.cc, q.agrees ? col.ink : null);
    mark(q);
    const t = m.checks[i].n;
    if(tall) label(t, q.pt, 0, i % 2 ? 18 : -18, q.agrees ? col.ink : col.ink3, `500 10px ${ui}`, "center");
    else label(t, q.pt, 14, 0, q.agrees ? col.ink : col.ink3, `500 12px ${ui}`);
  });
  // the signal: its call in the call's colour, fired or held; under it what holds it, and today's closed ticket
  const sc = m.fired || m.held ? (m.side < 0 ? col.down : col.up) : col.ink3;
  dot(S, 13, col.surf, sc);
  if(m.held){ g.globalAlpha = .45; dot(S, 6, sc); g.globalAlpha = 1; } else dot(S, 6, sc);
  label(m.word, S, 0, tall ? -26 : -30, sc, `700 ${tall ? 13 : 14}px ${ui}`, tall ? "center" : "right");
  // under the ring: centred on a phone; on a wide box short lines against the right edge, clear of the checks' words
  const lines = [m.sub ? [m.sub, col.ink2] : null].concat(m.done ? (tall ? [[`today: ${m.done}`, col.ink3]]
                : [[`today: ${m.doneK}`, col.ink3], [m.doneWhy, col.ink3]]) : []).filter(Boolean);
  const lx = tall ? S : [Math.min(S[0] + 14, W - 6), S[1]];
  lines.forEach(([t, c], i) => label(t, lx, 0, 28 + 15 * i, c, `500 11px ${ui}`, tall ? "center" : "right"));
  x.static = off; x.paths = paths; x.S = S; x.sc = sc; x.W = W; x.H = H; x.dpr = dpr; x.fired = m.fired;
  x.glow = document.documentElement.dataset.scheme === "dark";     // light adds up to white on a light card
}
function xrPaint(x, t){
  if(!x.static) return;
  const c = x.canvas.getContext("2d");
  c.setTransform(1, 0, 0, 1, 0, 0);
  c.clearRect(0, 0, x.canvas.width, x.canvas.height);
  c.drawImage(x.static, 0, 0);
  if(XR.still || t == null) return;
  c.scale(x.dpr, x.dpr);
  c.globalCompositeOperation = x.glow ? "lighter" : "source-over";
  for(const p of x.paths){
    if(!p.live) continue;
    const k = p.segs.length;
    for(let j = 0; j < 2; j++){
      const f = ((t / 1000) * p.sp + j / 2 + (p.a * 7) % 1) % 1;
      const pos = f * k, sg = p.segs[Math.min(k - 1, Math.floor(pos))], pt = xrBez(sg[0], sg[1], sg[2], sg[3], pos % 1);
      c.globalAlpha = .9; c.fillStyle = p.c;
      c.beginPath(); c.arc(pt[0], pt[1], 1.6 + p.w * .5, 0, 7); c.fill();
      c.globalAlpha = .25; c.beginPath(); c.arc(pt[0], pt[1], 4 + p.w, 0, 7); c.fill();
    }
  }
  if(x.fired){                                    // the signal, firing: a ring that breathes
    const r = 15 + 5 * (0.5 + 0.5 * Math.sin(t / 380));
    c.globalAlpha = .45; c.strokeStyle = x.sc; c.lineWidth = 2;
    c.beginPath(); c.arc(x.S[0], x.S[1], r, 0, 7); c.stroke();
  }
  c.globalCompositeOperation = "source-over"; c.globalAlpha = 1;
}
function xrLoop(){
  if(XR.still || XR.raf) return;
  const step = t => {
    XR.raf = 0;
    const on = Object.values(XR.inst).filter(x => x.seen && x.static);
    if(!on.length || document.hidden) return;
    if(t - XR.last >= 33){ XR.last = t; for(const x of on) xrPaint(x, t); }
    XR.raf = requestAnimationFrame(step);
  };
  XR.raf = requestAnimationFrame(step);
}
function xrUpdate(x, m){
  xrFit(x, m);
  const sig = xrSig(m) + "|" + Math.round(x.box.clientWidth) + "x" + Math.round(x.box.clientHeight)
    + "|" + (document.documentElement.dataset.scheme || "") + (document.documentElement.dataset.skin || "");
  if(x.title) x.title.textContent = m ? m.k : "\u2014";
  if(x.say){
    const why = ((m && m.why) || "").split(". ")[0].replace(/\.+$/, "");
    const held = m && m.held ? (m.sess ? m.hold.toLowerCase() + (why ? " - " + why : "") : why || m.sub) : "";
    const t = !m ? "" : (m.stocks.length ? `${m.up} of ${m.stocks.length} of ${m.k}'s own stocks up, ${m.down} down - shown, not a vote. ` : "")
      + (m.fired ? `Signal: ${m.word}.` : m.held ? `Signal: ${m.word}, held - ${held}.` : `No trade${why ? " - " + why : ""}.`)
      + (m.done ? ` Today's ticket: ${m.done}.` : "");
    if(x.say.textContent !== t) x.say.textContent = t;
  }
  x.m = m;
  if(!m || sig === x.sig || x.box.clientWidth < 10) return;
  x.sig = sig;
  xrLayout(x, m);
  xrPaint(x, XR.still ? null : performance.now());
  xrLoop();
}
// the indices to look at, one press each - the watchlist's own list, in its order (the same switch as its cards)
const XR_NAME = {NIFTY: "Nifty", BANKNIFTY: "Bank Nifty", SENSEX: "Sensex", MIDCPNIFTY: "Midcap Select"};
function xrChips(s){
  const el = $("xridx");
  if(!el || !s || !s.indices) return;
  const ks = s.order || Object.keys(s.indices), sig = ks.join(",") + "|" + CUR;
  if(el.dataset.sig === sig) return;
  el.dataset.sig = sig;
  if(!el.dataset.on){
    el.dataset.on = "1";
    el.addEventListener("click", e => {
      const b = e.target && e.target.closest && e.target.closest(".xr-chip");
      if(b && b.dataset.k && b.dataset.k !== CUR) selectIndex(b.dataset.k);
    });
  }
  el.innerHTML = ks.map(k => `<button type="button" class="xr-chip" data-k="${esc(k)}" aria-pressed="${k === CUR}">`
                            + `${esc(XR_NAME[k] || k)}</button>`).join("");
}
// drawn only while its page is on screen
function xrayAll(s){
  if(TAB !== "xray") return;
  const box = $("xrsigbox");
  if(!box) return;
  xrChips(s);
  xrUpdate(xrInst("tab", box, $("xrsigsay"), $("xrsigidx")), xrModel(s));
}
function sigMovers(){
  const el = $("sigmovers");
  if(!el) return;
  const d = MAPDATA, m = d && d.index === CUR ? moversRank(d.tiles, 5) : null;
  if(!m || !m.total){ if(el.innerHTML) el.innerHTML = ""; return; }
  const b = d.breadth;
  el.innerHTML = `<div class="rr-h">Today's movers &middot; ${esc(CUR)}'s stocks</div>`
    + (m.up.length ? m.up.map(x => moverRow(x, m.max)).join("") : '<div class="mv-note">none up</div>')
    + (m.down.length ? m.down.map(x => moverRow(x, m.max)).join("") : '<div class="mv-note">none down</div>')
    + `<div class="mv-note">${b ? `${b.up} up &middot; ${b.down} down of ${b.total} &middot; ` : ""}context only - not part of the signal</div>`;
}
const MV_INDICES = ["NIFTY", "SENSEX"];      // the indices market_map.py has a stock list for
let MV_IDX = null, MV_AT = 0, MV_HTML = "";
async function moversDraw(force){
  const el = $("kdmov");
  if(!el || !LAST || TAB !== "gates" || document.hidden) return;
  const cfd = Object.values(LAST.indices || {}).some(r => r && r.cfd);
  if(cfd){ if(MV_HTML){ MV_HTML = ""; el.innerHTML = ""; } return; }
  if(!MV_IDX) MV_IDX = MV_INDICES.includes(CUR) ? CUR : "NIFTY";
  if(!force && Date.now() - MV_AT < 15000) return;
  MV_AT = Date.now();
  const k = MV_IDX;
  let d;
  try{ d = await (await fetch(`/api/map/${encodeURIComponent(k)}?w=600&h=400`, {cache: "no-store"})).json(); }
  catch(e){ return; }
  if(k !== MV_IDX) return;                         // switched while it was on its way
  const m = moversRank(d.tiles, 10), b = d.breadth, row = x => moverRow(x, m.max);
  const tabs = MV_INDICES.map(i => `<button class="lbtn${i === k ? " on" : ""}" type="button" data-mv="${esc(i)}">${esc(i)}</button>`).join("");
  const body = m.total
    ? `<div class="mv-cols"><div><h3>Rising most</h3>${m.up.map(row).join("") || '<div class="mv-note">none up</div>'}</div>`
      + `<div><h3>Falling most</h3>${m.down.map(row).join("") || '<div class="mv-note">none down</div>'}</div></div>`
      + (b ? `<div class="mv-note">${b.up} up &middot; ${b.down} down &middot; ${b.flat} flat of ${b.total} &middot; weighted ${b.weighted >= 0 ? "+" : "\u2212"}${num(Math.abs(b.weighted), 2)}%`
             + ` &middot; context only - breadth did not improve the tool's trades when tested</div>` : "")
    : `<div class="mv-note">${d.ready ? "No prices for these stocks yet - they arrive once the market is open." : "The stock prices are not streaming yet."}</div>`;
  const h = `<div class="mv-h">Today's movers<small>${esc(k)}'s own stocks, ranked by today's move</small></div>`
    + `<div class="mv-bar">${tabs}</div>${body}`;
  if(h === MV_HTML) return;
  MV_HTML = h;
  el.innerHTML = h;
  if(!el.dataset.wired){
    el.dataset.wired = "1";
    el.addEventListener("click", e => {
      const btn = e.target.closest("[data-mv]"); if(!btn) return;
      MV_IDX = btn.dataset.mv; moversDraw(true);
    });
  }
}
// The Gate tracks page (its own tab since 16 Oct 2026): both, from the same state poll.
function gatesDraw(s, force){
  gateTracks(s);
  moversDraw(!!force);
}
function homeDraw(s){
  kiteDash(s);
  // Why the market is shut today - a holiday, a special session (Muhurat), a weekend - in the exchange's own words,
  // first thing on the Dashboard (the user, 20 Oct 2026: "The holiday message is not on the dashboard thats the main
  // part"). Its own slot, not inside #kdash, which phones do not show. From the server's session_note; empty on an
  // ordinary day.
  const ns = $("sessnote");
  if(ns){
    const sn = s && s.session_note;
    const h = sn ? `<div class="kd-note kd-note-${esc(sn.kind)}" role="status"><b>${esc(sn.title)}</b>`
      + `<span>${esc(sn.text)}</span>`
      + (sn.nse ? `<small>NSE right now: ${esc(sn.nse)}</small>` : "") + `</div>` : "";
    if(ns.innerHTML !== h) ns.innerHTML = h;
  }
  // the Market X-Ray (27 Oct 2026) - its own slot as well
  // the big candle (26 Oct 2026) - its own slot too, so a phone shows it
  const bce = $("bcdash");
  if(bce && s){
    const b = bigCandleDash(s, s.order || Object.keys(s.indices || {}));
    if(bce._h !== b){ bce._h = b; bce.innerHTML = b; }
  }
  // the Nifty ORB on paper (5 Dec 2026) - its own slot as well, phone too
  const orbe = $("orbdash");
  if(orbe && s){
    const b = orbDash(s);
    if(orbe._h !== b){ orbe._h = b; orbe.innerHTML = b; }
  }
  const g = $("gmk");
  if(g && MKT_ROWS){
    g.innerHTML = MKT_ROWS.slice(0, 12).map(r => {
      const up = r.pct == null ? 0 : r.pct;
      const col = up > 0 ? "var(--up)" : up < 0 ? "var(--down)" : "var(--ink-3)";
      const chg = r.change == null ? "—"
        : `${r.change >= 0 ? "+" : "−"}${Math.abs(r.change).toLocaleString("en-IN")}`
          + (r.pct == null ? "" : ` (${r.pct >= 0 ? "+" : "−"}${Math.abs(r.pct).toFixed(2)}%)`);
      return `<div class="q"><div class="n">${esc(r.label)}</div>`
           + `<div class="p">${r.price == null ? "—" : num(r.price, r.dp == null ? 2 : r.dp)}</div>`
           + `<div class="c" style="color:${col}">${chg}</div></div>`;
    }).join("");
  }
  const t = $("htoday"), ses = (s && s.session) || {};
  if(t){
    const cell = (l, v, col) => `<div class="r"><div class="l">${esc(l)}</div>`
      + `<div class="v"${col ? ` style="color:${col}"` : ""}>${v}</div></div>`;
    const lv = livePnl(s), pp = paperPnl(s), lvn = lv ? lv.net : 0;
    const sn = s && s.session_note;
    t.innerHTML = cell("Market", s && s.market_open ? "Open"
                       : sn ? esc(sn.kind === "special" ? "Special session" : "Closed · " + sn.short) : "Closed",
                       s && s.market_open ? "var(--up)" : "var(--ink-3)")
      + cell("Tickets today", ses.issued == null ? "—" : ses.issued)
      + cell("Live trades", money(lvn), lvn > 0 ? "var(--up)" : lvn < 0 ? "var(--down)" : "")
      + cell("Paper trades", pp ? money(pp.net) : "—",
             pp && pp.net > 0 ? "var(--up)" : pp && pp.net < 0 ? "var(--down)" : "")
      + cell("Watching", (s && (s.order || []).length) || "—");
  }
  const d = $("dgrid");
  if(d && DESK.length && !d.dataset.built){
    d.dataset.built = "1";
    d.innerHTML = DESK.map(([tab, icon, title, desc]) =>
      `<button class="dcard" type="button" data-go="${tab}"><span class="i">${icon}</span>`
      + `<b>${esc(title)}</b><span>${esc(desc)}</span></button>`).join("");
    d.addEventListener("click", e => {
      const c = e.target.closest("[data-go]");
      if(c) showTab(c.dataset.go);
    });
  }
}

// ============================================================ index mover
// Which members are carrying the index and which are holding it back, in
// index points: the level times the member's weight times its move. The
// screener says what each stock did; this says what it did TO the index.
function moverDraw(){
  const box = $("mover");
  if(!box || !MAPDATA) return;
  const spot = ((LAST && LAST.indices && LAST.indices[CUR]) || {}).spot;
  $("movidx").textContent = CUR || "—";
  const rows = (MAPDATA.tiles || [])
    .filter(r => r.pct != null && r.weight)
    .map(r => ({sym: r.sym, pts: (spot || 0) * (r.weight / 100) * (r.pct / 100), pct: r.pct}))
    .sort((a, b) => b.pts - a.pts);
  if(!rows.length || !spot){
    box.innerHTML = `<p style="color:var(--ink-3);font-size:13px;margin:0">Waiting for the constituents.</p>`;
    $("movernote").textContent = "";
    return;
  }
  const top = rows.slice(0, 5), bottom = rows.slice(-5).reverse();
  const max = Math.max(...rows.map(r => Math.abs(r.pts)), 1);
  const line = r => {
    const up = r.pts >= 0, half = Math.min(50, Math.abs(r.pts) / max * 50);
    return `<div class="mvrow"><span class="s">${esc(r.sym)}</span>`
      + `<span class="mvbar"><u></u><i style="${up ? "left:50%" : "right:50%"};width:${half}%;`
      + `background:${up ? "var(--up)" : "var(--down)"}"></i></span>`
      + `<span class="mvval" style="color:${up ? "var(--up)" : "var(--down)"}">`
      + `${up ? "+" : "−"}${Math.abs(r.pts).toFixed(1)}</span></div>`;
  };
  box.innerHTML = top.map(line).join("") + bottom.map(line).join("");
  const net = rows.reduce((a, r) => a + r.pts, 0);
  $("movernote").textContent =
    `Index points contributed. The five pushing hardest and the five dragging most; `
    + `everything listed adds to ${net >= 0 ? "+" : "−"}${Math.abs(net).toFixed(0)} points.`;
}

// ============================================================ market pulse
function pulseDraw(){
  const box = $("pulse");
  if(!box || !MAPDATA) return;
  // Breadth across index members. A one-instrument market has none, and this
  // ran after the crypto paint and replaced it with "Waiting for the
  // constituents" - a message about something that does not exist there.
  if(LAST && LAST.market === "crypto") return;
  const known = (MAPDATA.tiles || []).filter(r => r.pct != null);
  if(!known.length){
    box.innerHTML = `<p style="color:var(--ink-3);font-size:13px;margin:0">Waiting for the constituents.</p>`;
    return;
  }
  const by = [...known].sort((a, b) => b.pct - a.pct);
  const row = r => `<div class="pr"><span>${esc(r.sym)}</span>`
    + `<span style="color:${r.pct >= 0 ? "var(--up)" : "var(--down)"}">`
    + `${r.pct >= 0 ? "+" : "−"}${Math.abs(r.pct).toFixed(2)}%</span></div>`;
  const up = known.filter(r => r.pct > 0).length, down = known.filter(r => r.pct < 0).length;
  const b = MAPDATA.breadth || {};
  box.innerHTML =
      `<div class="pr"><span><b>${up}</b> up &middot; <b>${down}</b> down</span>`
    + `<span style="color:${(b.weighted||0) >= 0 ? "var(--up)" : "var(--down)"}">`
    + `weighted ${(b.weighted||0) >= 0 ? "+" : "−"}${Math.abs(b.weighted||0).toFixed(2)}%</span></div>`
    + `<div class="ph">Leading</div>` + by.slice(0, 4).map(row).join("")
    + `<div class="ph">Lagging</div>` + by.slice(-4).reverse().map(row).join("");
}

// ============================================================ watchlist
// Contracts you picked from the option chain, with live prices. Kept on the
// server per account and market, so it is the same list on every device.
const WL = {items: [], ids: new Set(), busy: false, cur: "₹"};
const WSTAR = '<svg class="ico" viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3l2.6 5.6 6.1.7-4.5 4.2 1.2 6L12 16.6l-5.4 2.9 1.2-6-4.5-4.2 6.1-.7z"/></svg>';
// The same id the server builds: 23100 and 23100.0 must be one contract.
const wlId = (k, exp, strike, side) => `${k}|${exp}|${String(Number(strike))}|${side}`;
async function watchFetch(force){
  if(WL.busy) return;
  if(!force && TAB !== "watchlist") return;
  WL.busy = true;
  try{
    const d = await (await fetch("/api/watchlist", {cache: "no-store"})).json();
    WL.items = d.items || [];
    WL.ids = new Set(WL.items.map(x => x.id));
    WL.cur = d.currency === "USD" ? "$" : "₹";
    watchDraw(d);
    document.querySelectorAll("#chain .wstar").forEach(b => {
      const on = WL.ids.has(b.dataset.id);
      b.classList.toggle("on", on); b.setAttribute("aria-pressed", String(on));
    });
  }catch(e){
    const n = $("watchnote"); if(n) n.textContent = "The watchlist could not be read just now.";
  }finally{ WL.busy = false; }
}
async function watchPost(fields){
  try{
    const r = await fetch("/api/watchlist", {method: "POST", cache: "no-store",
      headers: {"Content-Type": "application/x-www-form-urlencoded"}, body: new URLSearchParams(fields)});
    return await r.json();
  }catch(e){ return {ok: false, message: "That could not be sent."}; }
}
function watchDraw(d){
  const t = $("watchtbl"), note = $("watchnote");
  if(!t) return;
  const items = WL.items, crypto = WL.cur === "$";
  $("watchcount").textContent = items.length ? `${items.length} of ${d.max || 50}` : "empty";
  if(d.error){ t.innerHTML = ""; note.textContent = d.error; return; }
  if(!items.length){
    t.innerHTML = "";
    // an empty state that leads somewhere: the one place a contract can be starred from
    note.innerHTML = `Nothing here yet. Tap the star beside any price in the option chain to watch that contract. `
      + `<button class="lbtn" type="button" onclick="showTab('chain')">Open the option chain</button>`;
    return;
  }
  const f = v => v == null ? "—" : num(v, 2);
  t.innerHTML = `<thead><tr><th>Contract</th><th>${crypto ? "Mark" : "Last"}</th><th>Bid</th><th>Ask</th>`
    + `<th>Spread</th><th>Since added</th><th></th></tr></thead><tbody>`
    + items.map(x => {
        const q = x.quote || {}, label = `${x.index} ${Number(x.strike)} ${x.side}`;
        const name = `<td class="c"><b>${esc(label)}</b><small>expiry ${esc(expiryText(x.expiry) || x.expiry)}`
                   + ` · added ${esc(x.added || "")}</small></td>`;
        const acts = `<td><div class="acts"><button class="lbtn ocbtn" type="button" data-k="${esc(x.index)}"`
          + ` data-strike="${esc(String(x.strike))}" data-side="${esc(x.side)}" data-expiry="${esc(x.expiry)}"`
          + ` onclick="ocOpenFrom(this)">View chart</button><button class="lbtn ocbtn wrm" type="button"`
          + ` data-id="${esc(x.id)}" aria-label="Remove ${esc(label)} from the watchlist">Remove</button></div></td>`;
        if(q.error) return `<tr>${name}<td class="werr" colspan="5">${esc(q.error)}</td>${acts}</tr>`;
        let since = "—", col = "";
        if(q.last != null && x.added_price){
          const ch = q.last - x.added_price, pc = ch / x.added_price * 100;
          since = `${ch >= 0 ? "+" : "−"}${num(Math.abs(ch), 2)} (${pc >= 0 ? "+" : "−"}${Math.abs(pc).toFixed(1)}%)`;
          col = ch > 0 ? "var(--up)" : ch < 0 ? "var(--down)" : "";
        }
        const spr = q.spread_pct == null ? "—" : q.spread_pct.toFixed(1) + "%";
        return `<tr>${name}<td><b>${f(q.last)}</b></td><td>${f(q.bid)}</td><td>${f(q.ask)}</td>`
          + `<td${q.spread_pct > 3 ? ' style="color:var(--down)"' : ""}>${spr}</td>`
          + `<td${col ? ` style="color:${col}"` : ""}>${since}</td>${acts}</tr>`;
      }).join("") + `</tbody>`;
  note.textContent = (crypto
      ? "Delta Exchange marks in dollars, refreshed every few seconds while this page is open. "
      : "Zerodha prices, refreshed every few seconds while this page is open. Bid and ask are empty outside market hours. ")
    + "A spread over 3% shows in red - the tool holds a ticket at that width. Since added is measured from the price when you starred it.";
}
document.addEventListener("click", async e => {
  const star = e.target.closest ? e.target.closest("#chain .wstar") : null;
  if(star){
    const on = star.classList.contains("on");
    star.classList.toggle("on", !on); star.disabled = true;
    const r = on
      ? await watchPost({action: "remove", id: star.dataset.id})
      : await watchPost({action: "add", index: star.dataset.k, expiry: star.dataset.exp,
                         strike: star.dataset.strike, side: star.dataset.side, price: star.dataset.px});
    star.disabled = false;
    if(!r.ok){
      star.classList.toggle("on", on);
      star.title = r.message || "The watchlist could not be changed.";
    }else{
      if(on) WL.ids.delete(star.dataset.id); else WL.ids.add(star.dataset.id);
      star.setAttribute("aria-pressed", String(!on));
      star.title = r.message || "";
    }
    return;
  }
  const rm = e.target.closest ? e.target.closest("#watchtbl .wrm") : null;
  if(rm){ rm.disabled = true; await watchPost({action: "remove", id: rm.dataset.id}); watchFetch(true); }
});
setInterval(() => { if(TAB === "watchlist" && !document.hidden) watchFetch(); }, 5000);

// ============================================================ AI trades
// The AI desk's paper tickets. Every string from the model goes through esc()
// into element text only - never into an attribute.
const AI = {data: null, busy: false};
window.AIDESK = AI;

function aiMoney(v){ return v == null ? "—" : money(v); }

// A broker's available money as the header chip and the AI tab say it. Zerodha's is
// in rupees. Delta Exchange India's API speaks dollars but its own wallet screen is in
// rupees at a fixed rate, so the dollars come with the rupees beside them - the figure
// the user will find on Delta itself.
function fundsLabel(f){
  if(f.asset === "INR") return "₹" + num(f.available, 0);
  const usd = f.asset + " " + num(f.available, 2);
  return f.inr != null ? usd + " (₹" + num(f.inr, 0) + ")" : usd;
}

// How much of what the AI desk sent the model today came out of the prompt cache
// instead of being paid for in full - [label, value] for the stats row, or null
// before any request has been made. A cache read costs about a tenth of a normal
// input token, so this is the number that says whether the caching is paying.
// The counters arrive from the server: input is only the part that was NOT read
// from the cache, so the whole prompt is input + cache_read + cache_write.
function aiCacheStat(L){
  const t = (L && L.tokens_today) || {};
  const total = (t.input || 0) + (t.cache_read || 0) + (t.cache_write || 0);
  if(!total) return null;
  const pct = L.cache_hit_pct != null ? L.cache_hit_pct : 100 * (t.cache_read || 0) / total;
  return [`Prompt cache today · ${num(t.cache_read || 0, 0)} of ${num(total, 0)} input tokens read from it`, `${Math.round(pct)}%`];
}

// An open AI ticket drawn the way the Signal page draws a rule ticket: the
// same card, badge, contract line, stats row and ladder - with one target (its
// exit) and the stop, and the bot's own reason underneath.
function aiTicketCard(k, t){
  const ce = t.option_type === "CE";
  const dp = t.tracked_on === "index" ? 0 : 2;
  // Which rung actually ends the trade - T1 only while T1==T2==T3 was true for
  // every AI ticket; now that a target is a real ladder (see ai_desk._open,
  // 22 Sep 2026) the real exit is whichever rung exit_at names, T3 by default.
  const exitIdx = {T1: 0, T2: 1, T3: 2}[t.exit_at] ?? ((t.targets || []).length - 1);
  const exitKey = t.exit_at || "T3";
  const target = (t.targets || [])[exitIdx];
  const pnl = t.pnl;
  const pc = pnl == null ? "var(--ink-3)" : pnl > 0 ? "var(--up)" : pnl < 0 ? "var(--down)" : "var(--ink-2)";
  const rr = (target != null && t.stop != null && t.entry != null && t.entry > t.stop)
    ? ((target - t.entry) / (t.entry - t.stop)).toFixed(2) + " : 1" : "—";
  const idx = (LAST && LAST.indices && LAST.indices[k]) || {};
  const per = t.lot_size ? t.lot_size * (t.lots || 1) : 0;
  // The stop shown is already wherever it has trailed to (tickets.py updates
  // it in place), so the ladder needs no extra work to reflect that - only a
  // note on which rung it last climbed through, if any. Only rungs strictly
  // before the exit rung can ever trail; reaching the exit rung closes the
  // trade outright, so it is never itself a "trailed to" rung.
  const beforeExit = ["T1", "T2", "T3"].slice(0, exitIdx);
  const trailedRung = beforeExit.slice().reverse().find(rung => t.stepped ? t.stepped.includes(rung) : (t.hit || {})[rung]);
  const waitStep = (t.stop_pending || []).slice(-1)[0];
  const rungs = [["Target · exit", target, "var(--up)", (t.hit || {})[exitKey], (t.hit_time || {})[exitKey]],
                 ["Stop" + (t.fixed_stop ? " · fixed" : "")
                  + (trailedRung ? (t.be_at_t1 ? (trailedRung === "T2" ? " · at T1 (T2 reached)" : " · at entry (T1 reached)")
                                                : ` · trailed to ${trailedRung}`) : "")
                  + (waitStep ? ` · to ${waitStep.rung} at ${waitStep.at}` : ""),
                  t.stop, "var(--down)", t.sl_hit, t.sl_hit_time]];
  const ladder = rungs.map(([name, v, c, done, when]) => {
    let pct = 0;
    if(v != null && t.entry != null && t.now != null && v !== t.entry){
      pct = Math.max(0, Math.min(100, (t.now - t.entry) / (v - t.entry) * 100));
    }
    const rs = (per && v != null && t.entry != null) ? money((v - t.entry) * per) : "";
    return `<div class="rung${done ? " done" : ""}"><div class="k">${esc(name)}${
        done ? ` <span class="tick">✓ ${esc(when || "")}</span>` : ""}</div>`
      + `<div class="bar"><i style="width:${done ? 100 : Math.round(pct)}%;background:${v == null ? "transparent" : c};--c:${c}"></i></div>`
      + `<div class="n" style="color:${v == null ? "var(--ink-3)" : c}">${esc(v == null ? "—" : num(v, dp))}</div>`
      + `<div class="od"></div>`
      + `<div class="rs" style="color:${rs.startsWith("+") ? "var(--up)" : rs ? "var(--down)" : "var(--ink-3)"}">${esc(rs)}</div></div>`;
  }).join("");
  const ex = expiryText(t.expiry);
  return `<div class="card herocard" data-bias="${ce ? "up" : "down"}" style="margin-top:12px">`
    + `<div class="thead"><p class="eyebrow">AI ticket &middot; ${esc(k)}</p><span class="badge open">OPEN</span>`
    + `<span class="tag flat" style="margin-left:auto">Paper</span></div>`
    + `<div class="hero"><div class="v" style="color:${ce ? "var(--up)" : "var(--down)"}">${t.cfd ? (ce ? "Buy" : "Sell") : (ce ? "Buy CE" : "Buy PE")}</div>`
    + `<span class="tag flat">${t.cfd ? "Exness" : esc(t.strike) + " " + (ce ? "Call" : "Put")} &middot; AI desk</span></div>`
    + `<div class="contract"><b>${esc(contractName(k, t.strike, t.option_type, t.cfd))}</b>`
    + (ex ? ` &middot; expiry <b>${esc(ex)}</b>` : "")
    + ` &middot; tracked on ${t.cfd ? "the live price" : t.tracked_on === "index" ? "the index" : "live premium"}</div>`
    + `<div class="issued">Issued ${esc(t.entry_time)} IST &middot; levels frozen at entry${esc(entryNote(t, dp))}</div>`
    + `<div class="tstats">`
    + posPanel([[entryLabel(t), num(t.entry, dp)], ["Now", num(t.now, dp)],
                [`P&L · ${t.lots} lot${t.lots !== 1 && !t.cfd ? "s" : ""}`, pnl == null ? "—" : money(pnl), pc]],
               [["Reward : risk", rr],
                ["Cost", (per && t.entry != null) ? (t.cfd ? "$" + num(t.entry * per, 2) : money(t.entry * per, false)) : "—"],
                [t.cfd ? "Price" : "Index price", num(idx.spot, t.cfd ? 2 : 0)]])
    + `</div>`
    + `<div class="ladder">${ladder}</div>`
    + `<div class="lnote">Closes at its target or its stop, checked on every tick - or earlier, whenever the `
    + `AI desk decides to exit at a 15-minute close.</div>`
    + (t.confidence_pct != null
        ? `<div class="conf"><b>${esc(t.confidence_pct)}%</b> its own chance of reaching the target`
          + `<span>the bot's call at entry, not the tool's - unproven</span></div>` : "")
    + (t.reason ? `<div class="whyhold">${esc(t.reason)}</div>` : "")
    + casesRows(t.bull_case, t.bear_case)
    + `</div>`;
}

// The bull case and the bear case it wrote for itself before this entry - see
// market_bot.DESK_SYSTEM ("write the bear_case first ... if it changes your
// mind, the answer is wait"). Either may be missing on an older ticket.
function casesRows(bull, bear){
  if(!bull && !bear) return "";
  return `<div class="cases">`
    + (bull ? `<div class="c bull"><b>Bull</b>${esc(bull)}</div>` : "")
    + (bear ? `<div class="c bear"><b>Bear</b>${esc(bear)}</div>` : "")
    + `</div>`;
}

function aiIndex(d){
  const names = (d && d.indices) || [];
  return names.includes(CUR) ? CUR : names[0];
}

// The lots each AI ticket is for - the desk's own choice for this market,
// or the rule tickets' lots until one is made. Cost on the ticket card and in
// the record follows from it: premium x lot size x lots.
function aiLotsRender(d){
  const sel = $("ailots");
  if(!sel) return;
  const choices = d.lot_choices || [];
  const cur = d.lots;
  sel.innerHTML = choices.map(c => `<option value="${esc(String(c))}"${c === cur ? " selected" : ""}>${esc(String(c))}</option>`).join("")
    + `<option value=""${d.lots_follow_rules ? " selected" : ""}>same as rules (${esc(String(cur))})</option>`;
  if(!sel.dataset.wired){
    sel.dataset.wired = "1";
    sel.addEventListener("change", async () => {
      sel.disabled = true;
      try{
        const r = await fetch("/api/ai", {method: "POST", cache: "no-store",
          headers: {"Content-Type": "application/x-www-form-urlencoded"},
          body: new URLSearchParams({lots: sel.value})});
        const j = await r.json();
        if(!j.ok) alert(j.message || "That could not be changed.");
        if(j.ai) aiRender(j.ai);
      }catch(e){ alert("Could not reach this tool's own server."); }
      finally{ sel.disabled = false; }
    });
  }
}

// The live spot for the index on screen, off the same 250ms price feed as the
// rest of the page.
function aiSpot(){
  const k = aiIndex(AI.data);
  const r = (LAST && LAST.indices && LAST.indices[k]) || {};
  const el = $("aispot"), chg = $("aichg");
  if(!el) return;
  el.textContent = r.spot == null ? "—" : num(r.spot, 2);
  const tr = r.trend || {};
  if(tr.day_change != null){
    const up = tr.day_change >= 0;
    el.style.color = up ? "var(--up)" : "var(--down)";
    chg.style.display = "";
    chg.textContent = `${up ? "+" : ""}${num(tr.day_change, 2)}  (${up ? "+" : ""}${num(tr.day_change_pct, 2)}%) today`;
  } else {
    el.style.color = "";
    chg.style.display = "none";
  }
  const lbl = $("aispotlbl");
  if(lbl) lbl.textContent = (LIVE && LIVE.live) ? "live spot" : "last spot";
}

// The decision log, grouped by day and numbered within each day. DEC.filter is
// the user's own choice of what to show and survives the poll's re-render.
const DEC = {filter: "all"};
const DEC_WORD = {enter: "Entered", wait: "Waited", hold: "Held", exit: "Exited",
                  rejected: "Rejected", error: "No decision", none: "Cap reached"};
const DEC_KIND = {entry: "on entering", review: "on the open trade", rule: "by the tool's own rule",
                  cap: "the day's cap"};

function decDay(iso){
  const t = new Date().toISOString().slice(0, 10) === iso;
  const d = new Date(iso + "T00:00:00");
  const s = isNaN(d) ? iso : d.toLocaleDateString(undefined, {weekday: "long", day: "numeric", month: "short"});
  return t ? `Today · ${s}` : s;
}

function aiDecisions(d, k){
  const box = $("aidecisions");
  if(!box) return;
  const all = (d.recent || []).filter(r => r.index === k);          // newest first
  if(!all.length){
    box.innerHTML = `<div class="gnote">No decisions on ${esc(k)} yet.</div>`;
    const b = $("decbar"); if(b) b.innerHTML = "";
    return;
  }
  const isTrade = r => ["enter", "exit", "rejected"].includes(r.action);
  const rows = DEC.filter === "trades" ? all.filter(isTrade)
             : DEC.filter === "waits" ? all.filter(r => !isTrade(r)) : all;

  const bar = $("decbar");
  if(bar) bar.innerHTML = [["all", "All", all.length],
                           ["trades", "Trades & rejects", all.filter(isTrade).length],
                           ["waits", "Waits & holds", all.filter(r => !isTrade(r)).length]]
    .map(([f, label, n]) => `<button class="lbtn${DEC.filter === f ? " on" : ""}" type="button" data-decf="${f}">`
      + `${esc(label)} · ${n}</button>`).join("")
    + `<span class="cnt">newest first · the tool keeps the last ${all.length === 40 ? "40" : all.length}</span>`;

  // Each day's own block, and each day's own numbering: #1 is that day's first
  // decision on this index. The desk stamps the number when it decides; older
  // entries from before that are numbered by counting up the day.
  const days = [];
  rows.forEach(r => {
    const iso = String(r.at || "").slice(0, 10);
    if(!days.length || days[days.length - 1].iso !== iso) days.push({iso, rows: []});
    days[days.length - 1].rows.push(r);
  });

  box.innerHTML = days.map(g => {
    const ent = g.rows.filter(r => r.action === "enter").length;
    const ex = g.rows.filter(r => r.action === "exit").length;
    const parts = [`${g.rows.length} decision${g.rows.length === 1 ? "" : "s"}`];
    if(ent) parts.push(`${ent} entry${ent === 1 ? "" : " entries"}`);
    if(ex) parts.push(`${ex} exit${ex === 1 ? "" : "s"}`);
    const fallback = g.rows.length;                       // oldest in the block is #1 of those shown
    return `<div class="day"><b>${esc(decDay(g.iso))}</b><span>${esc(parts.join(" · "))}</span></div>`
      + g.rows.map((r, i) => {
      const n = r.n != null ? r.n : fallback - i;
      const cls = ["enter", "exit", "rejected", "error", "hold"].includes(r.action) ? r.action : "";
      const c = String(r.contract || "").split("|");
      const con = c.length > 1 ? `${c[1]} ${c[2] || ""}`.trim() : "";
      const p = r.proposal || {};
      const plan = r.action === "enter"
        ? [["Entry", r.entry], ["Target", r.target], ["Stop", r.stop],
           ["Its chance of the target", r.confidence == null ? null : r.confidence + "%"]]
        : r.action === "rejected" ? [["Wanted", p.strike ? `${p.strike} ${p.option_type || ""}`.trim() : null],
                                     ["Target", p.target], ["Stop", p.stop],
                                     ["Its chance of the target", r.confidence == null ? null : r.confidence + "%"]] : [];
      const chips = plan.filter(([, v]) => v != null && v !== "")
        .map(([a, v]) => `<i>${esc(a)} <b>${esc(v)}</b></i>`).join("");
      return `<div class="d ${cls}"><div class="dn">#${n}</div><div>`
        + `<div class="dhd"><span class="tm">${esc(String(r.at || "").slice(11, 16))}</span>`
        + `<span class="pill">${esc(DEC_WORD[r.action] || r.action)}</span>`
        + (con ? `<span class="ct">${esc(con)}</span>` : "")
        + (DEC_KIND[r.kind] ? `<span class="tm">${esc(DEC_KIND[r.kind])}</span>` : "") + `</div>`
        + (chips ? `<div class="plan">${chips}</div>` : "")
        + (r.reason ? `<div class="why">${esc(r.reason)}</div>` : "")
        + casesRows(r.bull_case, r.bear_case)
        + (r.rejected_because ? `<div class="rej">Not taken: ${esc(r.rejected_because)}</div>` : "")
        + (r.looked_at && r.looked_at.length
            ? `<div class="saw">Looked at ${esc(r.looked_at.join(", "))}</div>` : "")
        + `</div></div>`;
    }).join("");
  }).join("");
}

function aiRender(d){
  AI.data = d;
  const tog = $("aitog");
  if(!d || d.error){
    if($("ainote")) $("ainote").textContent = (d && d.error) || "The AI desk is not available.";
    return;
  }
  const k = aiIndex(d);
  const names = d.indices || [];
  const en = d.enabled || {};
  const opens = d.open || {};

  $("aipicker").innerHTML = names.map(n => {
    const t = opens[n];
    const pl = t && t.pnl != null ? `<span class="pl ${t.pnl >= 0 ? "up" : "down"}">${esc(money(t.pnl))}</span>` : "";
    return `<button class="lbtn${n === k ? " on" : ""}" type="button" role="tab" aria-selected="${n === k}" data-aik="${esc(n)}">`
      + `<span class="dot${en[n] ? " on" : ""}"></span>${esc(n)} · ${en[n] ? "on" : "off"}${t ? " · open" : ""} ${pl}</button>`;
  }).join("");

  ["aiidx", "aiidx2", "aiidx3"].forEach(id => { const e = $(id); if(e) e.textContent = k || "—"; });
  const on = !!en[k];
  tog.classList.toggle("on", on);
  tog.setAttribute("aria-pressed", String(on));
  tog.textContent = `AI desk for ${k || "—"}: ${on ? "on" : "off"}`;
  aiSpot();
  aiLotsRender(d);

  const L = d.limits || {}, R = (d.records || {})[k] || {};
  const entries = (L.entries_today || {})[k] || 0;
  const marketEntries = Object.values(L.entries_today || {}).reduce((a, b) => a + b, 0);
  $("aistats").innerHTML = [
    ["Today, closed", `${R.today ? R.today.closed : 0} · ${aiMoney(R.today ? R.today.net : 0)}`],
    [`All ${k} AI trades · ${R.wins || 0} won, ${R.losses || 0} lost`, `${R.closed || 0}`],
    ["All-time net", aiMoney(R.net || 0)],
    [`Entries today · market ${marketEntries} of ${L.max_entries_per_day || 0}`, `${entries} of ${L.max_entries_per_index || 0}`],
    [`Decisions today · market ${L.decisions_today || 0} of ${L.max_decisions_per_day || 0}`, `${(L.decisions_by_index || {})[k] || 0}`],
  ].concat(aiCacheStat(L) ? [aiCacheStat(L)] : [])
   .map(([a, v]) => `<div class="st"><b>${esc(v)}</b><span>${esc(a)}</span></div>`).join("")
    + (d.busy === k ? `<div class="st"><b>Deciding…</b><span>${esc(k)}</span></div>` : "");

  const lv = $("ailive");
  const liveMap = d.live_ai || null;
  if(lv){
    lv.hidden = !liveMap || !(k in liveMap);
    if(!lv.hidden){
      const lon = !!liveMap[k];
      lv.classList.toggle("on", lon);
      lv.setAttribute("aria-pressed", String(lon));
      lv.textContent = `Live orders for AI ${k}: ${lon ? "ON" : "off"}`;
    }
  }

  const t = opens[k];
  $("aiopen").innerHTML = t ? aiTicketCard(k, t)
    : `<div class="gnote" style="margin-top:14px">No AI ticket open on ${esc(k)}.${on ? " It is considered at each 15-minute close." : " Switch the AI desk on for " + esc(k) + " to let it trade here."}</div>`;

  const lpos = (d.live_positions || []).filter(p => p.index === k);
  const lnote = (d.live_notes || []).find(n => n.index === k);
  const lstat = $("ailivestat") || (() => {
    const el = document.createElement("div");
    el.className = "ailivestat"; el.id = "ailivestat";
    $("aiopen").after(el);
    return el;
  })();
  const lp = lpos[0];
  const lines = [];
  const ltxt = lp ? (d.live_venue === "Exness" ? exnessStateText(lp) : liveStateText(lp, (d.live_venue || "").indexOf("Delta") === 0)) : "";
  const head = liveStatusHTML(lp, d.live_venue, ltxt);
  if(lnote) lines.push(`${lnote.at} · ${lnote.text}`);
  const brk = (LAST && LAST.broker) || {};
  if(brk.connected && brk.funds && brk.funds.available != null)
    lines.push(`${brk.name} wallet: ${fundsLabel(brk.funds)} available for a premium.`);
  if(k === "BTC" && brk.name === "Delta Exchange" && !brk.connected)
    lines.push("Delta Exchange keys not added yet - open \"Connect Delta Exchange\" at the top of the page "
               + "(or /connect-delta) before switching live orders on.");
  const html = head + lines.filter(Boolean).map(x => `<div class="lnote">${esc(x)}</div>`).join("");
  lstat.innerHTML = html;
  lstat.style.display = html ? "" : "none";
  lstat.classList.toggle("err", !!((lnote && lnote.level === "error") || (lp && lp.state === "attention")));

  aiDecisions(d, k);

  const last = R.last || [];
  $("aiclosed").innerHTML = last.length
    ? `<thead><tr><th>Closed</th><th>Contract</th><th>Lots</th><th>Entry</th><th>Cost</th><th>Exit</th><th>P&amp;L</th><th>Why it closed</th></tr></thead><tbody>`
      + last.map(x => `<tr><td>${esc(x.date)} ${esc((x.time_ist || "").slice(0, 5))}</td>`
        + `<td>${esc(contractName(x.index, x.strike, x.option_type, x.tracked_on === "cfd"))}</td><td>${esc(x.lots || "")}</td><td>${esc(x.entry)}</td>`
        + `<td>${x.cost == null ? "—" : esc(num(x.cost, 0))}</td><td>${esc(x.exit)}</td>`
        + `<td>${esc(x.pnl === "" || x.pnl == null ? "—" : money(parseFloat(x.pnl)))}</td>`
        + `<td style="text-align:left;white-space:normal">${esc(x.status)}</td></tr>`).join("") + `</tbody>`
    : "";
  $("ainote").textContent = last.length ? "" : `No AI trades on ${k} have closed yet.`;
}

// The fast price poll: the spot, and each open AI ticket's live premium and P&L.
function aiTick(t){
  if(TAB !== "aidesk" || !AI.data) return;
  let moved = false;
  for(const [k, v] of Object.entries(t.ai || {})){
    const cur = (AI.data.open || {})[k];
    if(cur && (cur.now !== v.now || cur.pnl !== v.pnl)){
      Object.assign(cur, v);
      moved = true;
    }
  }
  if(moved) aiRender(AI.data);
  else aiSpot();
}

async function aiFetch(){
  if(AI.busy) return;
  AI.busy = true;
  try{ aiRender(await (await fetch("/api/ai", {cache: "no-store"})).json()); }
  catch(e){ if($("ainote")) $("ainote").textContent = "Could not reach this tool's own server."; }
  finally{ AI.busy = false; }
}

{ const bar = $("decbar");
  if(bar) bar.addEventListener("click", e => {
    const b = e.target.closest ? e.target.closest("[data-decf]") : null;
    if(!b) return;
    DEC.filter = b.dataset.decf;
    if(AI.data) aiDecisions(AI.data, aiIndex(AI.data));
  });
  const picker = $("aipicker");
  if(picker) picker.addEventListener("click", e => {
    const b = e.target.closest ? e.target.closest("[data-aik]") : null;
    if(!b) return;
    selectIndex(b.dataset.aik);
    if(AI.data) aiRender(AI.data);
  });
  const lv = $("ailive");
  if(lv) lv.addEventListener("click", async () => {
    const k = aiIndex(AI.data);
    if(!k) return;
    if(LAST && LAST.venue === "exness") return exnessLive(k, "ai", lv, !!((AI.data && AI.data.live_ai) || {})[k]);
    const on = !((AI.data && AI.data.live_ai) || {})[k];
    const btc = k === "BTC";
    if(on && btc && !confirm(`Place REAL Delta Exchange orders for the AI desk's Bitcoin trades?\n\n`
        + "From now on, every ticket the AI desk opens on Bitcoin is also bought on Delta with your money: its "
        + "own contract and your number of contracts, as a limit order a little above the mark.\n\n"
        + "THE STOP ORDER GOES TO DELTA. The moment the buy fills, a reduce-only stop order is sent to Delta at "
        + "the stop the bot set when the ticket opened (triggered on Delta's mark). This is new and has not yet "
        + "been seen working on a real Delta account: watch the first trade under Orders > Stop Orders on Delta. "
        + "If Delta refuses it the screen says so, and then only this tool watches the stop - which works only "
        + "while this server is running. It also sells when the bot exits, at the target, and 30 minutes before "
        + "the contract settles.\n\nThe bot decides these trades itself "
        + "and cannot be backtested. Past results do not predict future ones. This is your decision.")) return;
    if(on && !btc && !confirm(`Place REAL Zerodha orders for the AI desk's ${k} trades?\n\n`
        + "From now on, every ticket the AI desk opens on " + k + " is also bought with your money: its own "
        + "contract and your lots, as a limit order a little above the price, with a stop-loss order at Zerodha "
        + "on the stop the bot set. It is sold when the bot exits, at its target or stop, and at 15:20 at the "
        + "latest.\n\nThe bot decides these trades itself and cannot be "
        + "backtested. Past results do not predict future ones. This is your decision.")) return;
    if(!on && !confirm(`Stop placing real orders for the AI desk's ${k} trades?\n\nA position already open is `
        + "still managed to its exit.")) return;
    lv.disabled = true;
    try{
      const r = await fetch("/api/live", {method: "POST", cache: "no-store",
        headers: {"Content-Type": "application/x-www-form-urlencoded"},
        body: new URLSearchParams({index: k, on: on ? "1" : "0", source: "ai"})});
      const j = await r.json();
      if(!j.ok) alert(j.message || "That could not be changed.");
      aiFetch();
    }catch(e){ alert("Could not reach this tool's own server."); }
    finally{ lv.disabled = false; }
  });
  const tog = $("aitog");
  if(tog) tog.addEventListener("click", async () => {
    const k = aiIndex(AI.data);
    if(!k) return;
    const on = !((AI.data && AI.data.enabled) || {})[k];
    if(on && !confirm(`Turn the AI desk on for ${k}?\n\nAsk TradePicker will decide on its own entries, `
        + "targets and stops for " + k + " at each 15-minute close - on paper only, never sent to Zerodha. "
        + "Each decision is billed to your Anthropic key; at most "
        + ((AI.data && AI.data.limits && AI.data.limits.max_decisions_per_day) || 90)
        + " decisions a day across this market.")) return;
    tog.disabled = true;
    try{
      const r = await fetch("/api/ai", {method: "POST", cache: "no-store",
        headers: {"Content-Type": "application/x-www-form-urlencoded"},
        body: new URLSearchParams({index: k, on: on ? "1" : "0"})});
      const j = await r.json();
      if(!j.ok) alert(j.message || "That could not be changed.");
      if(j.ai) aiRender(j.ai);
    }catch(e){ alert("Could not reach this tool's own server."); }
    finally{ tog.disabled = false; }
  });
}
setInterval(() => { if(TAB === "aidesk" && !document.hidden) aiFetch(); }, 5000);

// ---- the BTC option seller (paper only, btc_seller.py) -----------------------
// One server-wide paper book; shown only on the Bitcoin market. Read-only here.
function sellerFetch(){
  const card = $("sellercard");
  if(!card) return;
  const crypto = !!(LAST && LAST.market === "crypto");
  if(!crypto){ card.hidden = true; return; }
  fetch("/api/btcseller", {credentials: "same-origin"}).then(r => r.ok ? r.json() : null)
    .then(d => sellerRender(d)).catch(() => {});
}
function sellerRender(d){
  const card = $("sellercard"), body = $("sellerbody");
  if(!card || !body) return;
  if(!d || !d.enabled){ card.hidden = true; return; }
  card.hidden = false;
  const usd = v => v == null ? "—" : (v < 0 ? "−$" : "$") + num(Math.abs(v), 2);
  const pct = v => v == null ? "—" : (v * 100).toFixed(1) + "%";
  const dec = d.last_decision, op = d.open, rec = d.record || {};
  // Figures over rows over the history (the design system's three forms - 8 Oct 2026), the numbers no longer inside
  // sentences: today's call, the open position's result now and the record.
  const n = rec.trades || 0, col = v => v == null ? "" : v >= 0 ? "var(--up)" : "var(--down)";
  const st = (label, value, c) => `<div class="st"><b${c ? ` style="color:${c}"` : ""}>${value}</b><span>${esc(label)}</span></div>`;
  let h = `<div class="aistats">`
    + st(dec ? `Last call · ${dec.date_ist || ""} ${(dec.time_ist || "").slice(0, 5)}` : "Last call",
         dec ? (dec.sell ? "Sold" : "Skipped") : "—", dec ? (dec.sell ? "var(--up)" : "var(--ink-3)") : "")
    + st("Implied vs realised (7 days)", dec ? `${pct(dec.iv)} / ${pct(dec.rv7)}` : "—")
    + st(op ? "Open now · unrealised" : "Open now", op && op.unrealised_usd != null ? esc(usd(op.unrealised_usd)) : op ? "open" : "none",
         op && op.unrealised_usd != null ? col(op.unrealised_usd) : "var(--ink-3)")
    + st(`Paper record · ${n} settled, ${rec.wins || 0} won`, esc(usd(rec.total_usd || 0)), col(rec.total_usd || 0))
    + `</div>`;
  h += dec ? `<div class="gnote" style="margin:0 0 8px">${esc(dec.reason || "")}`
             + (dec.expiry ? ` &middot; ${esc(dec.expiry)} expiry, strike ${num(dec.strike, 0)}` : "") + `</div>`
           : `<div class="gnote" style="margin:0 0 8px">No decision yet - the first comes at 17:30 IST.</div>`;
  if(op){
    h += `<div class="pulse" style="margin:6px 0 10px">`
       + statRow("Position (paper)", `short ${num(op.strike, 0)} call + put`)
       + statRow("Expiry", esc(op.expiry))
       + statRow("Size", `${op.lots} contracts &middot; ${(op.lots * 0.001).toFixed(3)} BTC`)
       + statRow("Credit per BTC", usd(op.credit))
       + statRow("At the bids (call + put)", `${usd(op.bid_call)} + ${usd(op.bid_put)}`)
       + statRow("Fees", usd(op.fees_in))
       + (op.buyback_now != null ? statRow("Buying back now, per BTC", usd(op.buyback_now)) : "")
       + statRow("Settles", `17:30 IST on ${esc(op.expiry)}`)
       + `</div>`;
  }
  if((rec.last || []).length){
    h += `<div class="watchwrap"><table class="watch"><tr><th>Sold</th><th>Strike</th><th>Credit/BTC</th>`
       + `<th>Settled at</th><th>Result</th></tr>`
       + rec.last.map(t => `<tr><td>${esc((t.opened_ist || "").slice(0, 16))}</td><td>${num(+t.strike, 0)}</td>`
         + `<td>${usd(+t.credit)}</td><td>${num(+t.settle_spot, 0)}${(+t.late_min > 10) ? " (late)" : ""}</td>`
         + `<td style="color:${+t.pnl_usd >= 0 ? "var(--up)" : "var(--down)"}">${usd(+t.pnl_usd)}</td></tr>`).join("")
       + `</table></div>`;
  }
  if(d.error) h += `<div class="gnote" style="color:var(--warn)">Last check failed: ${esc(d.error)} - it retries every minute.</div>`;
  body.innerHTML = h;
}
setInterval(() => { if(TAB === "aidesk" && !document.hidden) sellerFetch(); }, 30000);

// ============================================================ Market Bot
// A chat backed by Claude, given a fresh snapshot of the selected market on
// every question. Conversation lives in memory only (not localStorage, not the
// server) and clears when you switch index - a reply about NIFTY should never
// be read as if it were about SENSEX.
const BOT = {history: [], busy: false, available: null, idx: null, statusChecked: false,
             watch: {on: false, seq: 0, updates: [], shown: new Set(), synced: false, fetching: false}};

function botWatchRender(w){
  if(!w) return;
  BOT.watch.on = !!w.on;
  const b = $("botwatch");
  if(b){
    b.classList.toggle("on", BOT.watch.on);
    b.setAttribute("aria-pressed", String(BOT.watch.on));
    b.textContent = "Auto updates: " + (BOT.watch.on ? "on" : "off");
    b.disabled = BOT.available === false && !BOT.watch.on;
  }
  if(Array.isArray(w.updates)){
    BOT.watch.updates = w.updates;
    if(typeof w.seq === "number") BOT.watch.seq = w.seq;
  }
}

function botAppendAuto(u){
  const log = $("botlog");
  if(!log) return;
  const div = document.createElement("div");
  div.className = "bmsg " + (u.error ? "err" : "auto");
  const head = document.createElement("span");
  head.className = "bhead";
  head.textContent = `Auto update · ${u.at} · ${(u.events || []).join(", ")}`;
  div.appendChild(head);
  div.appendChild(document.createTextNode(u.error ? "This update could not be written: " + u.error : u.text));
  log.appendChild(div);
  log.scrollTop = log.scrollHeight;
}

function botShowUpdates(){
  if(BOT.idx !== CUR) botOnIndexChange();
  const fresh = BOT.watch.updates.filter(u => u.index === CUR && !BOT.watch.shown.has(u.id)).reverse();
  for(const u of fresh){
    BOT.watch.shown.add(u.id);
    botAppendAuto(u);
    if(u.text){
      // A follow-up question ("why?") should know what the update said.
      BOT.history.push({role: "user", text: "(automatic update on the open ticket)"});
      BOT.history.push({role: "assistant", text: u.text});
      if(BOT.history.length > 12) BOT.history = BOT.history.slice(-12);
    }
  }
}

function botDot(on){ const d = $("botdot"); if(d) d.hidden = !on; }

function botWatchTick(bw){
  if(!bw) return;
  if(!!bw.on !== BOT.watch.on) botWatchRender({on: bw.on});
  if(BOT.watch.fetching) return;
  if(!BOT.watch.synced && !bw.seq){ BOT.watch.synced = true; return; }
  if(BOT.watch.synced && bw.seq <= BOT.watch.seq) return;
  const before = BOT.watch.synced ? BOT.watch.seq : Infinity;
  BOT.watch.fetching = true;
  fetch("/api/marketbot", {cache: "no-store"}).then(r => r.json()).then(d => {
    if(!d.watch) return;
    botWatchRender(d.watch);
    BOT.watch.synced = true;
    if(TAB !== "marketbot" && BOT.watch.updates.some(u => u.id > before)) botDot(true);
    botShowUpdates();
  }).catch(() => {}).finally(() => { BOT.watch.fetching = false; });
}

async function botWatchToggle(){
  const b = $("botwatch");
  if(!b || b.disabled) return;
  b.disabled = true;
  try{
    const r = await fetch("/api/marketbot", {method: "POST", cache: "no-store",
      headers: {"Content-Type": "application/x-www-form-urlencoded"},
      body: new URLSearchParams({action: "watch", on: BOT.watch.on ? "0" : "1"})});
    const d = await r.json();
    if(d.watch) botWatchRender(d.watch);
    botSystemNote(d.message || "That could not be changed.");
  }catch(e){
    botSystemNote("Could not reach this tool's own server.");
  }finally{
    b.disabled = BOT.available === false && !BOT.watch.on;
  }
}

function botAppend(role, text){
  const log = $("botlog");
  if(!log) return;
  if(role !== "sys"){ const bs = $("botstart"); if(bs) bs.hidden = true; }
  const div = document.createElement("div");
  div.className = "bmsg " + role;
  div.textContent = text;
  log.appendChild(div);
  log.scrollTop = log.scrollHeight;
}

function botSystemNote(text){ botAppend("sys", text); }

function botOnIndexChange(){
  if(BOT.idx !== null && BOT.idx !== CUR){
    BOT.history = [];
    BOT.watch.shown = new Set();
    const log = $("botlog");
    if(log) log.innerHTML = "";
    const bs = $("botstart"); if(bs) bs.hidden = false;
    if(TAB === "marketbot") botSystemNote(`Switched to ${CUR} - new conversation.`);
  }
  BOT.idx = CUR;
  const bi = $("botidx"); if(bi) bi.textContent = CUR || "—";
  if(BOT.watch.updates.length) botShowUpdates();
}

async function botStatus(){
  try{
    const d = await (await fetch("/api/marketbot", {cache: "no-store"})).json();
    BOT.available = !!d.available;
    if(d.watch){ botWatchRender(d.watch); BOT.watch.synced = true; botShowUpdates(); }
    const note = $("botnote"), send = $("botsend"), q = $("botq");
    if(!BOT.available){
      note.textContent = d.reason || "Ask TradePicker is not available right now.";
      note.classList.add("warn");
      if(send) send.disabled = true;
      if(q) q.disabled = true;
      document.querySelectorAll("#botstart button").forEach(b => b.disabled = true);
    } else {
      note.textContent = "";
      note.classList.remove("warn");
      if(send) send.disabled = false;
      if(q) q.disabled = false;
      document.querySelectorAll("#botstart button").forEach(b => b.disabled = false);
    }
  }catch(e){
    const note = $("botnote");
    if(note){ note.textContent = "Could not reach this tool's own server to check."; note.classList.add("warn"); }
  }
  BOT.statusChecked = true;
}

function botOnShow(){
  botDot(false);
  botOnIndexChange();
  if(!BOT.statusChecked) botStatus();
  const q = $("botq");
  if(q && !BOT.busy) q.focus();
}

async function botSend(){
  const q = $("botq");
  const text = (q.value || "").trim();
  if(!text || BOT.busy || BOT.available === false) return;
  botAppend("user", text);
  q.value = "";
  q.style.height = "auto";
  BOT.busy = true;
  $("botsend").disabled = true;
  const thinking = document.createElement("div");
  thinking.className = "bmsg bot"; thinking.textContent = "Thinking…";
  $("botlog").appendChild(thinking);
  $("botlog").scrollTop = $("botlog").scrollHeight;
  try{
    const r = await fetch("/api/marketbot", {method: "POST", cache: "no-store",
      headers: {"Content-Type": "application/x-www-form-urlencoded"},
      body: new URLSearchParams({action: "ask", index: CUR || "", question: text,
                                 history: JSON.stringify(BOT.history)})});
    const d = await r.json();
    thinking.remove();
    if(d.ok){
      botAppend("bot", d.answer);
      const seen = (d.meta && d.meta.looked_at) || [];
      if(seen.length) botSystemNote("Looked at: " + seen.join(", "));
      BOT.history.push({role: "user", text: text});
      BOT.history.push({role: "assistant", text: d.answer});
      if(BOT.history.length > 12) BOT.history = BOT.history.slice(-12);
    } else {
      botAppend("err", d.message || "That could not be answered.");
    }
  }catch(e){
    thinking.remove();
    botAppend("err", "Could not reach this tool's own server.");
  }finally{
    BOT.busy = false;
    if(BOT.available !== false) $("botsend").disabled = false;
    if(q) q.focus();
  }
}

{ const q = $("botq"), send = $("botsend"), clear = $("botclear"), watch = $("botwatch");
  if(send) send.addEventListener("click", botSend);
  if(watch) watch.addEventListener("click", botWatchToggle);
  if(q) q.addEventListener("keydown", e => {
    if(e.key === "Enter" && !e.shiftKey){ e.preventDefault(); botSend(); }
  });
  if(q) q.addEventListener("input", () => {
    q.style.height = "auto"; q.style.height = Math.min(120, q.scrollHeight) + "px";
  });
  if(clear) clear.addEventListener("click", () => {
    BOT.history = [];
    const log = $("botlog"); if(log) log.innerHTML = "";
    const bs = $("botstart"); if(bs) bs.hidden = false;
    botSystemNote("New conversation.");
  });
  // a starter question: asked as if typed
  const bs = $("botstart");
  if(bs) bs.addEventListener("click", e => {
    const b = e.target.closest("button");
    if(!b || b.disabled || !q) return;
    q.value = b.textContent;
    botSend();
  });
}

// ============================================================ option clock
// Open interest is a running total, so the number that matters intraday is
// what has been ADDED since the session started. Writers building at a strike
// is where the market is defending; unwinding is where it has given up.
const OI = {day:"", exp:"", from:"09:15", to:"15:39", busy:false};
function oiSlots(){
  const hm = m => String(Math.floor(m/60)).padStart(2,"0") + ":" + String(m%60).padStart(2,"0");
  const out = [];
  for(let m = 9*60+15; m <= 15*60+35; m += 5) out.push(hm(m));
  out.push("15:39");          // the session's real last minute, and the value
  return out;                 // the endpoint defaults to - without it here,
}                             // setting the select silently left it empty.
function oiFill(sel, vals, cur){
  const el = $(sel);
  if(!el) return;
  const want = vals.join("|");
  if(el.dataset.vals !== want){
    el.dataset.vals = want;
    el.innerHTML = vals.map(v => `<option value="${esc(v)}">${esc(v)}</option>`).join("");
  }
  if(cur && el.value !== cur){
    el.value = cur;
    // A <select> given a value it has no option for goes to "" and says
    // nothing. That empty string is then sent as the query and the panel
    // shows a different window than the one on screen.
    if(el.value !== cur && vals.length) el.value = vals[vals.length - 1];
  }
}
async function oiFetch(){
  const card = $("clockcard");
  if(!card || card.hidden || OI.busy) return;
  OI.busy = true;
  try{
    const q = new URLSearchParams({index: CUR || "NIFTY", from: OI.from, to: OI.to});
    if(OI.day) q.set("day", OI.day);
    if(OI.exp) q.set("expiry", OI.exp);
    const d = await (await fetch("/api/oiclock?" + q, {cache:"no-store"})).json();
    clockDraw(d);
  }catch(e){
    // An endpoint that cannot answer and a session with no build-up are
    // different things and must not look the same on screen.
    $("clock2").innerHTML = `<p style="color:var(--warn);font-size:13px;margin:0">`
      + `The option clock could not be read just now.</p>`;
  }finally{ OI.busy = false; }
}
["oiday","oiexp","oifrom","oito"].forEach(id => {
  const el = $(id);
  if(el) el.addEventListener("change", () => {
    OI.day = $("oiday").value; OI.exp = $("oiexp").value;
    OI.from = $("oifrom").value; OI.to = $("oito").value;
    if(OI.from > OI.to){ const t = OI.from; OI.from = OI.to; OI.to = t;
                         $("oifrom").value = OI.from; $("oito").value = OI.to; }
    oiFetch();
  });
});
// Sector scope and the constituents screener are index-member screens. A
// market with one instrument has no members, so those tabs are not shown
// there at all - a hidden tab beats a blank panel that looks broken.
function gateTabs(){
  const crypto = !!(LAST && LAST.market === "crypto");
  // Greeks is NOT in this list: Bitcoin's own greeks and implied volatility come from Delta
  // (_api_greeks_venue), so its tab has a Bitcoin screen. It was hidden here from before that
  // existed, which left a finished screen with no way to open it.
  // the X-Ray's threads are an index's own stocks, and a coin or gold has none
  [["sector", crypto], ["market", crypto], ["xray", crypto], ["vol", crypto], ["levels", crypto],
   ["internals", crypto], ["strength", crypto], ["season", crypto],
   ["screener", crypto]].forEach(([name, hide]) => {
    const btn = document.querySelector(`.menu .tab[data-tab="${name}"]`);
    if(btn) btn.hidden = hide;
    if(hide && TAB === name) showTab("home");
  });
  // The admin tab exists only on an admin's screen. The server refuses every
  // admin request from anyone else regardless; hiding it is courtesy, not security.
  const admBtn = document.querySelector('.menu .tab[data-tab="admin"]');
  const isAdmin = !!(LAST && LAST.account && LAST.account.admin);
  if(admBtn) admBtn.hidden = !isAdmin;
  if(!isAdmin && TAB === "admin") showTab("home");
  const sc = document.querySelector(`.pane[data-pane="sector"]`);
  if(sc) sc.dataset.na = crypto ? "1" : "";
  // The first render happens before /api/state has answered, so the market is
  // unknown then and nothing can be gated on it. When it does arrive - or
  // changes - the strip has to be asked for again, because the rows fetched
  // under the previous assumption are the wrong market's.
  const key = crypto ? "crypto" : "other";
  if(GATED_FOR !== key){
    GATED_FOR = key;
    try{ markets_(); }catch(e){}
  }
}

// What an open position is exposed to, in money rather than textbook units.
// Hidden entirely when nothing is open: an empty table of dashes reads as
// broken, and there is nothing to say when there is no position.
// The one moment the BTST study matters: a ticket still open in the last hour
// of the session. The tool closes its own ticket at the bell; this is about
// carrying the real position past it.
function overnightWarn(s){
  const el = $("tovernight");
  if(!el) return;
  const tk = (((s && s.tickets) || {})[CUR] || {}).ticket;
  const o = ((((s && s.posgreeks) || {})[CUR]) || {}).overnight;
  if(!tk || !tk.open || !o || !o.show){ el.style.display = "none"; return; }
  const n = o.calendar_nights;
  const span = n > 1 ? `${n} nights - the market is shut until ${esc(o.next_open)}`
                     : `the night, until ${esc(o.next_open)}`;
  const idxName = {NIFTY: "Nifty", BANKNIFTY: "Bank Nifty", SENSEX: "Sensex", MIDCPNIFTY: "Midcap Select"}[tk.index] || tk.index;
  const parts = [];
  if(o.expires_today){
    parts.push(`<b>This contract expires today at 15:30.</b> It cannot be held overnight - it settles at the close.`);
  } else {
    parts.push(`<b>Thinking of holding this overnight?</b> `
      + (o.decay != null
          ? `Time decay would take about <b>${money(o.decay, false)}</b> off this position over ${span}, even if the index does not move - more if volatility eases by morning.`
          : `It loses value to time decay over ${span}, even if the index does not move.`));
    parts.push(`A stop cannot protect it while the market is shut: it opens where it opens, and the gap decides the loss.`);
    if(o.baseline){
      parts.push(`In the three-year test, buying a ${esc(tk.option_type)} into the close on ${esc(idxName)} lost `
        + `${money(Math.abs(o.baseline.avg), false)} a trade per lot on average in the last year, over ${o.baseline.n} trades.`);
    }
  }
  parts.push(`The tool closes this ticket at the bell either way.`);
  el.innerHTML = parts.join(" ");
  el.style.display = "";
}

function posGreeks(s){
  const card = $("posgkcard"), box = $("posgk"), note = $("posgknote");
  if(!card || !box) return;
  const all = (s && s.posgreeks) || {};
  const mine = all[CUR];
  if(!mine){ card.hidden = true; return; }
  card.hidden = false;
  if(mine.note){
    box.innerHTML = `<p style="color:var(--ink-3);font-size:13px;margin:0">`
      + `${esc(mine.note)}</p>`;
    if(note) note.textContent = "";
    return;
  }
  const theta = mine.theta_day, per100 = mine.per_100;
  box.innerHTML =
    statRow("Implied volatility", mine.iv.toFixed(2) + "%")
  + statRow("Delta", mine.delta.toFixed(3))
  + statRow("A 100-point move is worth",
            per100 == null ? "—" : money(Math.abs(per100), false),
            per100 >= 0 ? "var(--up)" : "var(--down)")
  + statRow("Time decay, a day",
            theta == null ? "—" : "−" + money(Math.abs(theta), false), "var(--down)")
  + statRow("Per point of volatility",
            mine.vega_pt == null ? "—" : money(Math.abs(mine.vega_pt), false));
  const wif = mine.whatif || [];
  if(wif.length){
    const signed = (v, fmt) => v == null ? "—" : (v >= 0 ? "+" : "−") + fmt(Math.abs(v));
    const hue = v => v == null ? "" : ` style="color:${v >= 0 ? "var(--up)" : "var(--down)"}"`;
    box.innerHTML += `<p class="eyebrow" role="heading" aria-level="2" style="margin:14px 0 4px">What if</p>`
      + `<div class="scrwrap"><table class="scr rrtbl wiftbl"><thead><tr><th>If</th><th>Premium</th>`
      + `<th>Change</th><th>${mine.qty} units</th></tr></thead><tbody>`
      + wif.map(w => `<tr${w.key === "worst" ? ` class="exit"` : ""}><td>${esc(w.label)}</td>`
          + `<td>${w.premium.toFixed(2)}</td><td${hue(w.change)}>${signed(w.change, x => x.toFixed(2))}</td>`
          + `<td${hue(w.rupees)}>${signed(w.rupees, x => money(x, false))}</td></tr>`).join("")
      + `</tbody></table></div>`;
  }
  if(note) note.textContent =
    `On ${mine.qty} units, ${mine.days} days to expiry. Time decay is what `
    + `holding costs if nothing moves - it is charged every day, weekends `
    + `included, and it accelerates as expiry approaches. Delta is the move `
    + `per point of index, so the hundred-point figure is what the position `
    + `gains or loses on a move that size, before volatility changes.`
    + (wif.length ? ` What if: the premium repriced in full with the same model - a move `
      + `landing at once, the volatility drop that often follows an event, and a day of `
      + `time decay alone; the last row puts all three against the position together. `
      + `A model estimate, not a quote.` : "");
}

// ======================================================= account + admin
// Your own renewal date, everywhere it can be seen: the sidebar on a desktop,
// the Home screen on a phone (the sidebar footer is hidden there), and a notice
// across every section once a week or less is left.
function accountDraw(s){
  const a = (s && s.account) || null;
  const side = $("siderenew"), line = $("renewline"), note = $("renewnote");
  const soon = !!(a && !a.admin && a.days_left != null && a.days_left <= 7);
  const left = a && a.days_left != null
    ? (a.days_left <= 0 ? "ends today" : `${a.days_left} day${a.days_left === 1 ? "" : "s"} left`) : "";
  if(side){
    side.textContent = !a ? "" : a.admin ? "Admin" : a.expires ? `Access until ${a.expires_label}` : "No expiry set";
    side.style.color = soon ? "var(--warn)" : "";
  }
  if(line){
    line.textContent = (a && !a.admin && a.expires) ? `Your access runs until ${a.expires_label} - ${left}.` : "";
    line.style.color = soon ? "var(--warn)" : "";
  }
  if(note){
    note.style.display = soon ? "flex" : "none";
    if(soon) $("renewmsg").textContent = a.days_left <= 0
      ? `Your access ends today, ${a.expires_label}.`
      : `Your access renews on ${a.expires_label} - ${left}.`;
  }
}

let ADM = null;
function admStatus(msg, ok){
  const el = $("admmsg");
  if(el){ el.textContent = msg || ""; el.style.color = ok ? "var(--up)" : "var(--down)"; }
}
function admAddDays(base, n){
  const [y, m, d] = String(base).split("-").map(Number);
  const t = new Date(Date.UTC(y, m - 1, d));
  t.setUTCDate(t.getUTCDate() + n);
  return t.toISOString().slice(0, 10);
}
function admDays(r){
  if(r.admin) return "never";
  if(!r.expires) return "no expiry";
  if(r.days_left == null) return "—";
  if(r.days_left < 0) return `ended ${-r.days_left}d ago`;
  if(r.days_left === 0) return "ends today";
  return `${r.days_left} day${r.days_left === 1 ? "" : "s"}`;
}
async function adminFetch(){
  const t = $("admusers");
  if(!t) return;
  try{
    const r = await fetch("/api/admin/users", {cache:"no-store"});
    if(r.status === 403){ t.innerHTML = `<tbody><tr><td style="color:var(--ink-3);padding:8px">Admin only.</td></tr></tbody>`; return; }
    ADM = await r.json();
  }catch(e){ admStatus("The account list could not be read.", false); return; }
  const ex = $("ac_exp");
  if(ex && !ex.value && ADM.today) ex.value = admAddDays(ADM.today, 30);
  adminPaint();
}
async function adminAction(fields){
  try{
    const r = await fetch("/api/admin", {method:"POST", cache:"no-store",
      headers:{"Content-Type":"application/x-www-form-urlencoded"},
      body:new URLSearchParams(fields)});
    const d = await r.json();
    admStatus(d.message || (d.ok ? "Done." : "That did not work."), !!d.ok);
    if(d.ok) adminFetch();
    return d;
  }catch(e){
    admStatus("That could not be sent.", false);
    return {ok:false};
  }
}
function adminPaint(){
  const d = ADM || {}, t = $("admusers");
  if(!t) return;
  const rows = d.users || [];
  $("admcount").textContent = `${rows.length} account${rows.length === 1 ? "" : "s"}`;
  const badge = r => {
    const c = r.admin ? "var(--accent)" : r.status === "active" ? "var(--up)"
            : r.status === "expired" ? "var(--down)" : "var(--ink-3)";
    return `<span class="admbadge" style="color:${c};border-color:${c}">${r.admin ? "admin" : r.status}</span>`;
  };
  const btn = (act, i, label, extra) =>
    `<button class="lbtn${extra ? " " + extra : ""}" type="button" data-act="${act}" data-i="${i}">${label}</button>`;
  t.innerHTML = `<thead><tr><th>Account</th><th>Status</th><th>Access until</th><th>Left</th>`
    + `<th>Last login</th><th>Zerodha</th><th></th></tr></thead><tbody>`
    + rows.map((r, i) => {
        const soon = !r.admin && r.days_left != null && r.days_left <= 7;
        const main = `<tr><td class="sym">${esc(r.email)}${r.email === d.me ? '<span class="admyou">you</span>' : ""}</td>`
          + `<td>${badge(r)}</td>`
          + `<td>${r.admin ? "—" : esc(r.expires_label || "no expiry")}</td>`
          + `<td style="color:${soon ? "var(--warn)" : "var(--ink-2)"}">${admDays(r)}</td>`
          + `<td>${esc(r.last_login || "never")}</td>`
          + `<td>${r.zerodha ? "connected" : "—"}</td>`
          + `<td>${r.admin ? "" : btn("edit", i, "Manage")}</td></tr>`;
        if(r.admin) return main;
        return main + `<tr class="admdetail" data-for="${i}" hidden><td colspan="7"><div class="admbox">`
          + `<div class="admline"><span>Access until</span>`
          + `<input type="date" class="admdate" value="${esc(r.expires || "")}">`
          + btn("exp-save", i, "Save date") + btn("exp-add", i, "+30 days", "d30")
          + btn("exp-add", i, "+90 days", "d90") + btn("exp-add", i, "+1 year", "d365")
          + btn("exp-never", i, "No expiry") + `</div>`
          + `<div class="admline"><span>New password</span>`
          + `<input type="text" class="admpass" autocomplete="off" spellcheck="false">`
          + btn("password", i, "Reset password") + `</div>`
          + `<div class="admline"><span>Access</span>`
          + btn(r.status === "disabled" ? "enable" : "disable", i, r.status === "disabled" ? "Enable" : "Disable")
          + btn("signout", i, `Sign out everywhere (${r.sessions})`)
          + (r.zerodha ? btn("unlink", i, "Disconnect Zerodha") : "")
          + btn("delete", i, "Delete account", "admdanger") + `</div>`
          + `</div></td></tr>`;
      }).join("") + `</tbody>`;
  const sv = d.server || {}, sb = $("admserver");
  if(sb) sb.innerHTML =
      statRow("Accounts", sv.accounts == null ? "—" : sv.accounts)
    + statRow("Signed-in sessions", sv.sessions == null ? "—" : sv.sessions)
    + statRow("Live data feeds", sv.feeds == null ? "—" : sv.feeds)
    + statRow("Signup", sv.signup ? "open to anyone" : "closed - accounts are made here")
    + statRow("Zerodha tick engine", sv.tick_engine
        ? esc(`${sv.tick_engine} - restart the server to get live prices back (a restart closes open tickets)`)
        : "no fault seen", sv.tick_engine ? "var(--warn)" : "")
    + (sv.streams || []).map(s => statRow(`Tick socket · ${esc(s.market)}`,
        esc(`${s.email}: ${s.error}`), "var(--warn)")).join("")
    + (() => {
        // Warn once the calendar runs out: the year itself missing, or from
        // mid-November the next year missing (NSE publishes it in December).
        const years = sv.holiday_years || [], now = new Date(), y = now.getFullYear();
        const due = !years.includes(y) ? y
                  : (now.getMonth() === 11 || (now.getMonth() === 10 && now.getDate() >= 15)) && !years.includes(y + 1) ? y + 1 : null;
        const have = years.length ? years.join(", ") : "none";
        const live = (sv.holiday_live_years || []).length ? ` (read from NSE: ${sv.holiday_live_years.join(", ")})`
                   : " (NSE's own list not read yet - the built-in one is in use)";
        return statRow("NSE holiday list", due
          ? `${have}${live} - ${due} is read from NSE once it publishes it; until then it is missing`
          : `covers ${have}${live}`, due ? "var(--warn)" : "");
      })()
    + statRow("NSE right now", esc(sv.nse_status || "not read yet"))
    + statRow("Running since", esc(sv.started || "—"))
    + statRow("Build", esc(sv.commit || "—"));
}
document.addEventListener("click", e => {
  const b = e.target.closest("#admusers [data-act]");
  if(b){
    const i = Number(b.dataset.i), r = ((ADM && ADM.users) || [])[i];
    if(!r) return;
    const act = b.dataset.act;
    const row = document.querySelector(`#admusers tr.admdetail[data-for="${i}"]`);
    if(act === "edit"){ if(row) row.hidden = !row.hidden; return; }
    const scope = row || document;
    const today = (ADM && ADM.today) || new Date().toISOString().slice(0, 10);
    if(act === "exp-save"){
      const v = (scope.querySelector(".admdate") || {}).value || "";
      if(!v){ admStatus("Pick a date first, or choose No expiry.", false); return; }
      adminAction({action:"expiry", email:r.email, expires:v}); return;
    }
    if(act === "exp-add"){
      // Renewal counts on from the current expiry, not from today, so renewing
      // early does not cost the user the days they already had.
      const base = (r.expires && r.expires > today) ? r.expires : today;
      const n = b.classList.contains("d365") ? 365 : b.classList.contains("d90") ? 90 : 30;
      adminAction({action:"expiry", email:r.email, expires:admAddDays(base, n)}); return;
    }
    if(act === "exp-never"){ adminAction({action:"expiry", email:r.email, expires:""}); return; }
    if(act === "password"){
      adminAction({action:"password", email:r.email,
                   password:(scope.querySelector(".admpass") || {}).value || ""}); return;
    }
    if(act === "delete"){
      if(!confirm(`Delete ${r.email}? This removes the account and its Zerodha connection, and cannot be undone.`)) return;
    }
    adminAction({action:act, email:r.email});
    return;
  }
  const q = e.target.closest("#admcreatecard [data-cq]");
  if(q){
    const today = (ADM && ADM.today) || new Date().toISOString().slice(0, 10);
    $("ac_exp").value = q.dataset.cq === "never" ? "" : admAddDays(today, Number(q.dataset.cq));
    return;
  }
  if(e.target.closest("#ac_go")){
    adminAction({action:"create", email:$("ac_email").value.trim(),
                 password:$("ac_pass").value, expires:$("ac_exp").value})
      .then(d => { if(d && d.ok){ $("ac_email").value = ""; $("ac_pass").value = ""; } });
  }
});

// ======================================================= greeks & IV
// The chain restated: what each price implies about movement, and how it will
// change. Validated against the live chain before it was wired - ATM implied
// volatility solved to within a tenth of a point of the offline run, with the
// put skew an equity index always carries.
let GK = null, GK_AT = 0, GK_FOR = null;
async function gkFetch(force){
  const want = CUR || "";
  if(!force && GK && GK_FOR === want && Date.now() - GK_AT < 45000){ gkPaint(); return; }
  try{
    GK = await (await fetch("/api/greeks?index=" + encodeURIComponent(want),
                            {cache:"no-store"})).json();
    GK_AT = Date.now(); GK_FOR = want;
  }catch(e){ GK = {error:"could not be read"}; }
  gkPaint();
}
function gkPaint(){
  const d = GK || {};
  const head = $("gkhead"), stats = $("gkstats");
  if(d.note && !(d.rows || []).length){
    if(head) head.textContent = "—";
    if(stats) stats.innerHTML = `<p style="color:var(--ink-3);font-size:13px;margin:0">`
      + `${esc(d.note)}</p>`;
    ["gkchain","gkconc"].forEach(id => { const t = $(id); if(t) t.innerHTML = ""; });
    if($("gknote")) $("gknote").textContent = "";
    return;
  }
  if(head) head.textContent = `${esc(d.index || "")} · expiry ${esc(d.expiry || "—")}`
    + ` · ${d.days} days left`;
  if(stats){
    const skewUp = (d.skew || 0) > 0;
    stats.innerHTML =
      statRow("At the money", d.atm_iv == null ? "—" : d.atm_iv.toFixed(2) + "%")
    + statRow("Downside puts", d.put_wing == null ? "—" : d.put_wing.toFixed(2) + "%")
    + statRow("Upside calls", d.call_wing == null ? "—" : d.call_wing.toFixed(2) + "%")
    + statRow("Skew (puts − calls)", d.skew == null ? "—"
              : (d.skew >= 0 ? "+" : "−") + Math.abs(d.skew).toFixed(2) + " pts",
              skewUp ? "var(--down)" : "var(--up)")
    + statRow("Strikes that solved", `${d.solved} of ${d.quotes}`);
  }
  if($("gknote")) $("gknote").textContent =
    (d.skew > 0
      ? "Downside puts carry more implied volatility than upside calls - the "
        + "usual shape for an index, where protection costs more than upside. "
      : "Upside calls carry as much implied volatility as the puts, which is "
        + "unusual for an index and worth a second look. ")
    + (d.source
        ? `${d.source}'s own figures, ${d.minutes} minutes to settlement. ${d.note || ""}`
        : `Priced at a ${d.rate}% rate, ${d.minutes} minutes to the close on expiry day. ${d.note || ""}`);

  const cell = (o, k, dp) => `<td>${!o || o[k] == null ? "—" : num(o[k], dp)}</td>`;
  scrTable("gkchain", d.rows || [],
    [["Strike", r => `<td class="sym"${r.atm ? ' style="color:var(--ink)"' : ""}>`
        + `${num(r.strike,0)}${r.atm ? " ·" : ""}</td>`],
     ["Call IV", r => `<td>${(r.ce||{}).iv == null ? "—" : r.ce.iv.toFixed(2)+"%"}</td>`],
     ["Δ", r => cell(r.ce, "delta", 3)],
     ["Θ/day", r => cell(r.ce, "theta", 1)],
     ["Put IV", r => `<td>${(r.pe||{}).iv == null ? "—" : r.pe.iv.toFixed(2)+"%"}</td>`],
     ["Δ ", r => cell(r.pe, "delta", 3)],
     ["Θ/day ", r => cell(r.pe, "theta", 1)],
     ["Γ", r => cell(r.ce, "gamma", 6)],
     ["Vega", r => cell(r.ce, "vega", 1)]],
    "No chain right now.");
  if($("gkchainnote")) $("gkchainnote").textContent =
    "Delta is the move per point of index; gamma how fast delta itself moves; "
    + "theta what a day of waiting costs; vega the change per point of implied "
    + "volatility. Gamma and vega are the same for a call and a put at the same "
    + "strike, so they are shown once. A dash means no volatility fits that "
    + "price - usually a stale quote on a far strike, and refusing is the "
    + "honest answer.";

  scrTable("gkconc", d.concentration || [],
    [["Strike", r => `<td class="sym">${num(r.strike,0)}</td>`],
     ["Gamma × OI", r => {
        const up = r.v >= 0;
        return `<td style="color:${up ? "var(--up)" : "var(--down)"}">`
             + `${up ? "+" : "−"}${num(Math.abs(r.v),0)}</td>`; }],
     ["Distance from spot", r => `<td>${d.spot == null ? "—"
        : (r.strike >= d.spot ? "+" : "−") + num(Math.abs(r.strike - d.spot), 0)}</td>`]],
    "No open interest to weight.");
  if($("gkconcnote")) $("gkconcnote").textContent =
    "Gamma weighted by open interest, calls counted positive and puts negative. "
    + "This is where the chain's gamma sits, not a claim about who is hedging "
    + "it: which side a dealer is short is not visible from outside the "
    + "exchange, so it is not asserted here.";
}

// ======================================================= analysis
// One fetch behind five panes. Every panel prints the sample it was computed
// from: a statistic without its n is a claim, not a measurement.
let ANA = null, ANA_AT = 0;
// ============================================================ Gann levels
// A calculator, not a signal: the levels are reference prices around the
// live spot. Refetched when the tab opens and every 15 s while it is open.
let GANN = null;
async function gannFetch(){
  try{
    GANN = await (await fetch("/api/gann?index=" + encodeURIComponent(CUR || ""), {cache: "no-store"})).json();
  }catch(e){ GANN = {error: "could not be read"}; }
  gannPaint();
}
function gannPaint(){
  const d = GANN || {};
  if($("gannidx")) $("gannidx").textContent = d.index || CUR || "—";
  if(d.error || d.spot == null){
    if($("gannstats")) $("gannstats").innerHTML = `<div class="st"><b>—</b><span>${esc(d.error || d.note || "No live price yet.")}</span></div>`;
    scrTable("gannladder", [], [], "No levels without a price."); scrTable("gannrungs", [], [], "");
    gannFlowPaint(null);
    if($("gannstudy")) $("gannstudy").textContent = d.study || "";
    return;
  }
  const dp = d.index === "BTC" ? 0 : 2;
  $("gannstats").innerHTML = [
    ["Index price", num(d.spot, dp)],
    ["Nearest support · 45°", num(d.nearest_support, dp) + (d.support_in_atr != null ? ` · ${num(d.support_in_atr, 2)} ATR` : "")],
    ["Nearest resistance · 45°", num(d.nearest_resistance, dp) + (d.resistance_in_atr != null ? ` · ${num(d.resistance_in_atr, 2)} ATR` : "")],
    ["ATR(14)", d.atr14 != null ? num(d.atr14, 0) : "—"],
  ].map(([a, v]) => `<div class="st"><b>${esc(v)}</b><span>${esc(a)}</span></div>`).join("");
  const rows = (d.ladder || []).slice().sort((a, b) => b.price - a.price);
  scrTable("gannladder", rows,
    [["Level", r => `<td class="sym" style="color:${r.side === "above" ? "var(--down)" : "var(--up)"}">${esc(num(r.price, dp))}</td>`],
     ["Angle", r => `<td>${esc(String(r.angle))}°${r.cardinal ? " · cardinal" : ""}</td>`],
     ["From spot", r => `<td style="color:${r.pct_from_spot >= 0 ? "var(--down)" : "var(--up)"}">${esc((r.pct_from_spot >= 0 ? "+" : "") + num(r.pct_from_spot, 2))}%</td>`],
     ["Side", r => `<td>${r.side === "above" ? "resistance" : "support"}</td>`]],
    "No levels.");
  if($("gannnote")) $("gannnote").textContent = "The 45° grid of the square around the spot: each rung's square root is a "
    + "quarter apart. Levels above the spot are read as resistance, below as support; cardinals (multiples of 90°) are "
    + "the ones traders weight more.";
  scrTable("gannrungs", d.rungs || [],
    [["Angle", r => `<td class="sym">${esc(String(r.angle))}°</td>`],
     ["Down", r => `<td style="color:var(--up)">${esc(num(r.down, dp))}</td>`],
     ["Up", r => `<td style="color:var(--down)">${esc(num(r.up, dp))}</td>`]],
    "");
  const vo = d.volume_oscillator || {};
  if($("gannvo")){
    $("gannvo").innerHTML = vo.value_pct == null
      ? `<div class="st"><b>—</b><span>${esc(vo.note || "No volume.")}</span></div>`
      : [[`${vo.value_pct >= 0 ? "+" : ""}${num(vo.value_pct, 1)}%`, vo.rising ? "rising participation" : "fading participation"],
         [vo.previous_bar_pct == null ? "—" : `${vo.previous_bar_pct >= 0 ? "+" : ""}${num(vo.previous_bar_pct, 1)}%`, "previous bar"],
         [`EMA${vo.fast} / EMA${vo.slow}`, `volume of ${vo.volume_of || "the index"}`]]
        .map(([v, a]) => `<div class="st"><b style="color:${String(v).startsWith("+") ? "var(--up)" : String(v).startsWith("-") ? "var(--down)" : ""}">${esc(v)}</b><span>${esc(a)}</span></div>`).join("");
  }
  if($("gannvonote")) $("gannvonote").textContent = vo.value_pct == null ? "" : "Above zero, the last five bars carried more "
    + "volume than the last twenty; below, less. On the indices the volume is the near-month future's.";
  gannFlowPaint(d.taker_flow);
  if($("gannstudy")) $("gannstudy").textContent = d.study || "";
}
// Taker flow: contracts where the buyer crossed the spread against ones where
// the seller did. Bitcoin only. Every window says whether the tape covers it.
function gannFlowPaint(f){
  const card = $("gannflowcard");
  if(!card) return;
  card.hidden = !f;
  if(!f) return;
  const sgn = v => v == null ? "—" : (v >= 0 ? "+" : "−") + num(Math.abs(v), 1);
  const col = v => v == null || v === 0 ? "" : v > 0 ? "var(--up)" : "var(--down)";
  const w15 = (f.windows || {})["15m"] || {};
  $("gannflowstats").innerHTML = [
    [w15.cvd_pct_of_volume == null ? "—" : sgn(w15.cvd_pct_of_volume) + "%", "takers, last 15 min", col(w15.cvd_pct_of_volume)],
    [f.live ? "live" : "no recent prints", `${f.seconds_since_last_print}s since the last`, f.live ? "" : "var(--warn)"],
    [num(f.tape_covers_minutes, 0) + " min", "of tape held", ""],
  ].map(([v, a, c]) => `<div class="st"><b style="color:${c}">${esc(v)}</b><span>${esc(a)}</span></div>`).join("");
  const u = f.unit || "BTC";
  const wins = Object.entries(f.windows || {}).map(([k, w]) => Object.assign({k}, w));
  scrTable("gannflowwin", wins,
    [["Window", r => `<td class="sym">${esc(r.k)}${r.complete ? "" : " · partial"}</td>`],
     [`Taker buy ${u}`, r => `<td style="color:var(--up)">${esc(num(r.taker_buy, 2))}</td>`],
     [`Taker sell ${u}`, r => `<td style="color:var(--down)">${esc(num(r.taker_sell, 2))}</td>`],
     ["Net (CVD)", r => `<td style="color:${col(r.cvd)}">${esc(sgn(r.cvd))}</td>`],
     ["Share of volume", r => `<td style="color:${col(r.cvd_pct_of_volume)}">${r.cvd_pct_of_volume == null ? "—" : esc(sgn(r.cvd_pct_of_volume) + "%")}</td>`],
     ["Price moved", r => `<td>${r.price_change_pct == null ? "—" : esc(sgn(r.price_change_pct) + "%")}</td>`]],
    "No prints yet.");
  scrTable("gannflowsteps", (f.five_minute_steps || []).slice().reverse(),
    [["Until (IST)", r => `<td class="sym">${esc(r.until)}${r.forming ? " · forming" : ""}</td>`],
     ["Net (CVD)", r => `<td style="color:${col(r.cvd)}">${esc(sgn(r.cvd))}</td>`],
     ["Volume", r => `<td>${esc(num(r.volume, 2))}</td>`],
     ["Close", r => `<td>${r.close == null ? "—" : esc(num(r.close, 1))}</td>`]],
    "");
  const big = (f.large_prints_15m || []).map(b => `${b.at} ${b.side} ${num(b.size, 2)} @ ${num(b.price, 1)}`).join(" · ");
  $("gannflownote").textContent = [f.in_words, big ? "Largest prints, 15 min: " + big + "." : "", f.note]
    .filter(Boolean).join(" ");
}
setInterval(() => { if(TAB === "gann" && !document.hidden) gannFetch(); }, 15000);

// ============================================================ TradingView
// TradingView's own chart page in a frame - the official embed that needs no
// script of theirs. Rebuilt only when the symbol or theme changes.
const TV_SYMBOL = {NIFTY: "NSE:NIFTY", BANKNIFTY: "NSE:BANKNIFTY", SENSEX: "BSE:SENSEX", MIDCPNIFTY: "NSE:NIFTY_MID_SELECT", BTC: "BITSTAMP:BTCUSD",
                   GOLD: "TVC:GOLD"};   // spot gold; the tool trades XAUT, the gold token, which tracks it
let TV_LAST = "";
function tvPaint(){
  const wrap = $("tvwrap");
  if(!wrap) return;
  const sym = TV_SYMBOL[CUR] || "NSE:NIFTY";
  const dark = !(document.documentElement.dataset.theme === "light"
                 || document.body.classList.contains("light"));
  const key = sym + "|" + (dark ? "dark" : "light");
  if($("tvsym")) $("tvsym").textContent = sym;
  if(key === TV_LAST) return;
  TV_LAST = key;
  const q = new URLSearchParams({symbol: sym, interval: "15", theme: dark ? "dark" : "light", style: "1",
                                 timezone: "Asia/Kolkata", withdateranges: "1", hide_side_toolbar: "0",
                                 allow_symbol_change: "1", save_image: "0", locale: "en"});
  wrap.innerHTML = `<iframe class="tvframe" title="TradingView chart for ${esc(sym)}" loading="lazy" `
    + `referrerpolicy="no-referrer" allow="fullscreen" src="https://s.tradingview.com/widgetembed/?${q.toString()}"></iframe>`;
}
setInterval(() => { if(TAB === "tradingview") tvPaint(); }, 2000);

async function anaFetch(force){
  if(!force && ANA && Date.now() - ANA_AT < 600000){ anaPaint(); return; }
  // The first read after a restart fetches candles for every index member,
  // about twenty seconds - said while it happens, rather than empty cards.
  if(!ANA){
    const msg = `<p style="color:var(--ink-3);font-size:13px;margin:0">Reading candles for every `
      + `index member - the first read after a restart can take about twenty seconds.</p>`;
    ["volstats", "intstats", "sgap"].forEach(id => { const el = $(id); if(el && !el.innerHTML.trim()) el.innerHTML = msg; });
  }
  try{
    ANA = await (await fetch("/api/analytics", {cache:"no-store"})).json();
    ANA_AT = Date.now();
  }catch(e){ ANA = {error: "could not be read"}; }
  anaPaint();
}
const statRow = (label, value, colour) =>
  `<div class="pr"><span>${esc(label)}</span>`
  + `<b${colour ? ` style="color:${colour}"` : ""}>${value}</b></div>`;

function anaPaint(){
  const d = ANA || {};
  if(d.note){                       // a market these do not apply to
    ["volstats","intstats","sgap"].forEach(id => {
      const el = $(id);
      if(el) el.innerHTML = `<p style="color:var(--ink-3);font-size:13px;margin:0">`
        + `${esc(d.note)}</p>`; });
    ["volem","volrv","lvl","lvlor","rslead","rslag","sdow"].forEach(id => {
      const t = $(id); if(t) t.innerHTML = ""; });
    return;
  }
  const v = d.vol || {};
  if($("volstats")){
    if(v.error || v.vix == null){
      $("volstats").innerHTML = `<p style="color:var(--ink-3);font-size:13px;margin:0">`
        + `Volatility data is not available right now.</p>`;
    }else{
      const rich = v.premium > 0;
      $("volstats").innerHTML =
        statRow("India VIX (implied)", v.vix.toFixed(2) + "%")
      + statRow("Realised, 20 sessions", v.rv20 == null ? "—" : v.rv20.toFixed(2) + "%")
      + statRow("Premium over realised", (v.premium >= 0 ? "+" : "−")
                + Math.abs(v.premium).toFixed(2) + " pts",
                rich ? "var(--warn)" : "var(--up)")
      + statRow("VIX percentile, past year", v.pctile + "%")
      + statRow("VIX range this year", v.vix_lo.toFixed(1) + " – " + v.vix_hi.toFixed(1));
      $("volnote").textContent = rich
        ? `Implied volatility sits ${v.premium.toFixed(2)} points above what the `
          + `index has actually done over 20 sessions, so option premium is `
          + `expensive relative to recent movement. That favours the seller and `
          + `penalises the buyer - it does not predict direction.`
        : `Implied volatility is below realised movement: premium is cheap `
          + `relative to how much the index has been moving.`;
    }
  }
  if(v.moves){
    scrTable("volem", [["a day", v.moves.day], ["this week", v.moves.week],
                       ["this month", v.moves.month]].map(([k, m]) =>
              ({window: k, pts: m.pts, lo: m.lo, hi: m.hi})),
      [["Over", r => `<td class="sym">${esc(r.window)}</td>`],
       ["Expected move", r => `<td>±${num(r.pts,0)} pts</td>`],
       ["Low", r => `<td>${num(r.lo,2)}</td>`],
       ["High", r => `<td>${num(r.hi,2)}</td>`]],
      "No implied volatility reading.");
    if($("volemnote")) $("volemnote").textContent =
      `One standard deviation from ${num(v.spot,2)} at today's implied `
      + `volatility. Over the last ${v.inside_n} sessions the index stayed `
      + `inside its one-day expected move ${v.inside}% of the time (${v.inside_60}% `
      + `over the last 60). A fair one-sigma band would hold about 68%, so the `
      + `market has been pricing more movement than it delivered.`;
  }
  const cone = (d.cone || {});
  const crows = cone.rows || [];
  const cLo = Math.min(...crows.map(r => r.min)), cHi = Math.max(...crows.map(r => r.max));
  const cX = v => Math.max(0, Math.min(100, (v - cLo) / ((cHi - cLo) || 1) * 100)).toFixed(1) + "%";
  const rankCol = r => r.rank < 20 ? "var(--up)" : r.rank > 80 ? "var(--down)" : "var(--ink)";
  scrTable("volcone", crows,
    [["Window", r => `<td class="sym">${r.window} days</td>`],
     ["Range", r => `<td class="rbar" title="${r.min.toFixed(1)}% to ${r.max.toFixed(1)}%, middle half ${(r.p25 ?? r.min).toFixed(1)}–${(r.p75 ?? r.max).toFixed(1)}%, now ${r.now.toFixed(1)}%">`
        + `<span class="rb"><i class="rb-rng" style="left:${cX(r.min)};right:calc(100% - ${cX(r.max)})"></i>`
        + `<i class="rb-iqr" style="left:${cX(r.p25 ?? r.min)};right:calc(100% - ${cX(r.p75 ?? r.max)})"></i>`
        + `<i class="rb-med" style="left:${cX(r.median)}"></i>`
        + `<i class="rb-now" style="left:${cX(r.now)};background:${rankCol(r)}"></i></span></td>`, "rbar"],
     ["Now", r => `<td style="color:var(--ink)">${r.now.toFixed(2)}%</td>`],
     ["Quietest", r => `<td>${r.min.toFixed(2)}%</td>`],
     ["Median", r => `<td>${r.median.toFixed(2)}%</td>`],
     ["Wildest", r => `<td>${r.max.toFixed(2)}%</td>`],
     ["Percentile", r => {
        const col = r.rank < 20 ? "var(--up)" : r.rank > 80 ? "var(--down)" : "var(--ink-2)";
        return `<td style="color:${col}">${r.rank}%</td>`; }],
     ["Windows", r => `<td>${r.n}</td>`]],
    "Not enough daily history for a cone.");
  if($("volconenote")){
    const quiet = (cone.rows || []).filter(r => r.rank < 20).map(r => r.window + "d");
    $("volconenote").textContent =
      `Realised volatility over each window, ranked against every other window `
      + `of the same length in ${cone.sessions || "—"} sessions. Short windows `
      + `swing and long ones anchor, which is why all six are here rather than `
      + `one number. `
      + (quiet.length
          ? `At ${quiet.join(", ")} the index is in the quietest fifth of its `
            + `year while options are priced at ${cone.iv}% - the same premium `
            + `the panel above measures, seen by horizon.`
          : `Nothing is at an extreme of its own range today.`);
  }
  scrTable("volrv", [["10 sessions", v.rv10], ["20 sessions", v.rv20],
                     ["60 sessions", v.rv60], ["250 sessions", v.rv250]]
             .filter(r => r[1] != null).map(([k, x]) => ({w: k, v: x})),
    [["Window", r => `<td class="sym">${esc(r.w)}</td>`],
     ["Annualised", r => `<td>${r.v.toFixed(2)}%</td>`]],
    "No candles yet.");

  const L = d.levels || [];
  if(L.length && $("lvlsess")) $("lvlsess").textContent = "from " + L[0].session;
  // which band of the floor pivots the price sits in, said the way a trader reads it
  const zone = r => {
    if(r.now == null) return ["—", "var(--ink-3)"];
    const p = r.now, steps = [["S2", r.s2], ["S1", r.s1], ["P", r.pivot], ["R1", r.r1], ["R2", r.r2]];
    const col = p > r.pivot ? "var(--up)" : p < r.pivot ? "var(--down)" : "var(--ink-2)";
    if(p < r.s2) return ["below S2", col];
    if(p >= r.r2) return ["above R2", col];
    for(let i = 0; i < steps.length - 1; i++)
      if(p >= steps[i][1] && p < steps[i + 1][1]) return [`${steps[i][0]} – ${steps[i + 1][0]}`, col];
    return ["—", "var(--ink-3)"];
  };
  scrTable("lvl", L,
    [["Index", r => `<td class="sym">${esc(r.index)}</td>`],
     ["Now", r => { const [z, c] = zone(r);
        return `<td style="color:${c}">${r.now == null ? "—" : num(r.now,2)}</td>`; }],
     ["Zone", r => { const [z, c] = zone(r); return `<td class="zone" style="color:${c}">${esc(z)}</td>`; }],
     ["Close", r => `<td>${num(r.close,2)}</td>`],
     ["S2", r => `<td>${num(r.s2,2)}</td>`], ["S1", r => `<td>${num(r.s1,2)}</td>`],
     ["Pivot", r => `<td style="color:var(--ink)">${num(r.pivot,2)}</td>`],
     ["R1", r => `<td>${num(r.r1,2)}</td>`], ["R2", r => `<td>${num(r.r2,2)}</td>`],
     ["CPR", r => `<td>${r.cpr_bc == null ? "—" : num(r.cpr_bc,0) + " – " + num(r.cpr_tc,0)}</td>`],
     ["CPR width", r => `<td>${r.cpr_width == null ? "—" : num(r.cpr_width,0) + " pts" + (r.cpr_kind ? " · " + esc(r.cpr_kind) : "")}</td>`],
     ["ATR(14)", r => `<td>${num(r.atr,0)}</td>`]],
    "No levels yet.");
  if($("lvlnote")) $("lvlnote").textContent =
    "Floor pivots from the previous session's high, low and close; Now is the latest price and Zone the pair of "
    + "levels it sits between, green above the pivot and red below. ATR(14) is "
    + "the average true range over fourteen sessions - the distance this index "
    + "typically covers in a day, which is what a stop has to survive. CPR is the central pivot range (from the same "
    + "high, low and close), narrow or wide against its last ten sessions - see the Dashboard for what it means.";
  scrTable("lvlor", L.filter(r => r.or_hi != null),
    [["Index", r => `<td class="sym">${esc(r.index)}</td>`],
     ["Range low", r => `<td>${num(r.or_lo,2)}</td>`],
     ["Range high", r => `<td>${num(r.or_hi,2)}</td>`],
     ["Width", r => `<td>${num(r.or_hi - r.or_lo,0)} pts</td>`],
     ["Closed", r => `<td style="color:${r.or_close === "above" ? "var(--up)"
        : r.or_close === "below" ? "var(--down)" : "var(--ink-2)"}">${esc(r.or_close)}</td>`]],
    "No intraday candles for the opening range.");
  scrTable("lvlfib", L.filter(r => r.fib50 != null),
    [["Index", r => `<td class="sym">${esc(r.index)}</td>`],
     ["Low", r => `<td>${num(r.prev_low,2)}</td>`],
     ["38.2%", r => `<td>${num(r.fib382,2)}</td>`],
     ["50%", r => `<td style="color:var(--ink)">${num(r.fib50,2)}</td>`],
     ["61.8%", r => `<td>${num(r.fib618,2)}</td>`],
     ["High", r => `<td>${num(r.prev_high,2)}</td>`]],
    "No levels yet.");
  if($("lvlfibnote")) $("lvlfibnote").textContent =
    "The previous session's range cut at 38.2%, 50% and 61.8%, measured up from its low - "
    + "the same three prices as measured down from its high. Levels many traders watch for "
    + "a pullback to stall; they are not part of the signal and this tool has not tested them.";

  const intern = d.internals || {};
  if($("intstats")){
    if(intern.error || intern.n == null){
      $("intstats").innerHTML = `<p style="color:var(--ink-3);font-size:13px;margin:0">`
        + `Constituent history is not loaded.</p>`;
    }else{
      const weak = intern.above20 < 30;
      $("intstats").innerHTML =
        statRow("Above their 20-day average", intern.above20 + "%",
                weak ? "var(--down)" : "var(--up)")
      + statRow("Above their 50-day average", intern.above50 + "%")
      + statRow("Advancing / declining", intern.adv + " / " + intern.dec,
                intern.adv > intern.dec ? "var(--up)" : "var(--down)")
      + statRow(`At a ${intern.lookback}-session high`, intern.at_high)
      + statRow(`At a ${intern.lookback}-session low`, intern.at_low);
      $("intnote").textContent =
        `${intern.n} index members over ${intern.lookback} sessions. Breadth says whether `
        + `a move is the whole market or a few heavyweights: an index can rise `
        + `while most of its members fall.`;
    }
  }
  adDraw(intern.adline || []);

  const strong = d.strength || {};
  if($("rswin")) $("rswin").textContent = strong.window || 20;
  const rsCols = [["Symbol", r => `<td class="sym">${esc(r.sym)}</td>`],
                  ["Return", r => pctCell(r.pct)]];
  scrTable("rslead", strong.leaders || [], rsCols, "No history yet.");
  scrTable("rslag", (strong.laggards || []).slice().reverse(), rsCols, "No history yet.");
  if($("rsnote")) $("rsnote").textContent =
    `Return over the last ${strong.window || 20} sessions, across the index members `
    + `this tool covers. Relative strength is about ranking, not direction: in a `
    + `falling market the leader may still be down.`;

  const se = d.season || {};
  if($("seasn")) $("seasn").textContent = se.n || "—";
  const today = new Date().toLocaleDateString("en-US", {weekday: "long", timeZone: "Asia/Kolkata"});
  // the bars on the scale of a day's ordinary move (the widest spread), not the biggest average: drawn honestly,
  // a weekday's tilt is a sliver of the noise around it - which is what the note below says
  const aMax = Math.max(0.01, ...(se.dow || []).map(r => Math.max(Math.abs(r.avg), r.sd || 0)));
  scrTable("sdow", se.dow || [],
    [["Day", r => `<td class="sym">${esc(r.day)}${r.day === today ? ' <span class="todaytag">today</span>' : ""}</td>`],
     ["Average", r => pctCell(r.avg)],
     ["", r => `<td class="dbar" aria-hidden="true"><span class="db"><i class="${r.avg >= 0 ? "up" : "dn"}" `
        + `style="width:${(Math.abs(r.avg) / aMax * 50).toFixed(1)}%"></i></span></td>`],
     ["Up days", r => `<td>${r.up}%</td>`],
     ["Spread", r => `<td>${r.sd.toFixed(2)}</td>`],
     ["Sessions", r => `<td>${r.n}</td>`]],
    "No daily history.", r => r.day === today ? "today" : "");
  if($("sdownote")) $("sdownote").textContent =
    "Average close-to-close move by weekday. With about fifty samples a day "
    + "these are tendencies, not rules - the spread column is wider than every "
    + "average in the table, which is the point. The bars are drawn on the scale of that spread, so a "
    + "short bar is a small tilt next to an ordinary day's move.";
  if($("sgap") && se.n){
    $("sgap").innerHTML =
      statRow("Gapped up at the open", se.gap_up + " sessions", "var(--up)")
    + statRow("Opened flat", se.gap_flat + " sessions")
    + statRow("Gapped down", se.gap_down + " sessions", "var(--down)")
    + statRow("Average gap, either way", se.gap_avg + "%");
  }
}

// The A/D line: a running total of advances minus declines. Drawn rather than
// tabulated because its shape is the information.
function adDraw(vals){
  const c = $("adline");
  if(!c) return;
  const box = c.parentElement.getBoundingClientRect();
  const dpr = window.devicePixelRatio || 1;
  const w = Math.max(240, Math.floor(box.width)), h = 150;
  c.width = w * dpr; c.height = h * dpr;
  c.style.width = w + "px"; c.style.height = h + "px";
  const g = c.getContext("2d");
  g.setTransform(dpr, 0, 0, dpr, 0, 0);
  g.clearRect(0, 0, w, h);
  if(!vals.length){
    g.fillStyle = "#6b7282"; g.font = "13px system-ui";
    g.fillText("Waiting for the constituents.", 10, 24);
    return;
  }
  const lo = Math.min(0, ...vals), hi = Math.max(0, ...vals);
  const span = (hi - lo) || 1, pad = 10;
  const x = i => pad + i * (w - 2 * pad) / Math.max(1, vals.length - 1);
  const y = v => h - pad - (v - lo) * (h - 2 * pad) / span;
  g.strokeStyle = "rgba(255,255,255,.10)"; g.beginPath();
  g.moveTo(pad, y(0)); g.lineTo(w - pad, y(0)); g.stroke();
  const last = vals[vals.length - 1];
  g.strokeStyle = last >= 0 ? "#2be08a" : "#ef5570";
  g.lineWidth = 2; g.beginPath();
  vals.forEach((v, i) => i ? g.lineTo(x(i), y(v)) : g.moveTo(x(i), y(v)));
  g.stroke();
  g.fillStyle = last >= 0 ? "#2be08a" : "#ef5570";
  g.beginPath(); g.arc(x(vals.length - 1), y(last), 3, 0, 7); g.fill();
  const note = $("adnote");
  if(note) note.textContent = `Cumulative advances minus declines over the last `
    + `${vals.length} sessions, currently ${last >= 0 ? "+" : "−"}${Math.abs(last)}. `
    + `A falling line while the index holds up means fewer and fewer names are `
    + `carrying it.`;
}

// ======================================================= pulse screeners
// One fetch of /api/screen feeds four tables. Each says what it covers: these
// are the index constituents this tool knows, not the whole exchange, and a
// screener that implies a wider net than it casts is worse than none.
let SCREEN = null, SCREEN_AT = 0;
function scrTable(el, rows, cols, empty, rowCls){
  const t = $(el);
  if(!t) return;
  if(!rows.length){
    t.innerHTML = `<tbody><tr><td style="color:var(--ink-3);padding:8px">`
                + `${esc(empty)}</td></tr></tbody>`;
    return;
  }
  t.innerHTML = `<thead><tr>${cols.map(c => `<th${c[2] ? ` class="${c[2]}"` : ""}>${esc(c[0])}</th>`).join("")}</tr></thead>`
    + `<tbody>${rows.map(r => { const k = rowCls ? rowCls(r) : "";
        return `<tr${k ? ` class="${k}"` : ""}>${cols.map(c => c[1](r)).join("")}</tr>`; }).join("")}</tbody>`;
}
const pctCell = v => {
  const col = v == null ? "var(--ink-3)" : v > 0 ? "var(--up)" : v < 0 ? "var(--down)" : "var(--ink-2)";
  return `<td style="color:${col}">${v == null ? "—"
    : (v >= 0 ? "+" : "−") + Math.abs(v).toFixed(2) + "%"}</td>`;
};
async function screenFetch(force){
  if(!force && SCREEN && Date.now() - SCREEN_AT < 300000){ screenPaint(); return; }
  const note = $("pulsenote");
  if(note) note.textContent = "Loading the constituents…";
  try{
    SCREEN = await (await fetch("/api/screen", {cache:"no-store"})).json();
    SCREEN_AT = Date.now();
    screenPaint();
  }catch(e){
    if(note) note.textContent = "The screener could not be read just now.";
  }
}
function screenPaint(){
  const d = SCREEN || {}, rows = d.rows || [], note = $("pulsenote");
  if(d.error){
    if(note) note.textContent = "Screener error: " + d.error;
    return;
  }
  if(d.kind === "crypto"){ cryptoPulsePaint(d); return; }
  const sym = r => `<td class="sym">${esc(r.sym)}</td>`;
  const px = r => `<td>${num(r.close, 2)}</td>`;
  scrTable("bo10", rows.filter(r => r.bo10),
    [["Symbol", sym], ["Price", px], ["Change", r => pctCell(r.pct)],
     ["Broke", r => `<td style="color:${r.bo10 === "high" ? "var(--up)" : "var(--down)"}">`
                  + `10-day ${r.bo10}</td>`]],
    "Nothing broke its 10-day range in this session.");
  scrTable("bo50", rows.filter(r => r.bo50),
    [["Symbol", sym], ["Price", px], ["Change", r => pctCell(r.pct)],
     ["Broke", r => `<td style="color:${r.bo50 === "high" ? "var(--up)" : "var(--down)"}">`
                  + `50-day ${r.bo50}</td>`]],
    "Nothing broke its 50-day range in this session.");
  scrTable("boost", rows.filter(r => r.vx != null).sort((a,b) => b.vx - a.vx).slice(0, 12),
    [["Symbol", sym], ["Price", px], ["Change", r => pctCell(r.pct)],
     ["Volume", r => `<td>${r.vx.toFixed(2)}×</td>`]],
    "No volume reading yet.");
  const near = rows.filter(r => r.hi50 && r.lo50).map(r => {
    const span = r.hi50 - r.lo50;
    return Object.assign({}, r, {pos: span ? (r.close - r.lo50) / span * 100 : null});
  }).filter(r => r.pos != null).sort((a,b) => Math.abs(b.pos - 50) - Math.abs(a.pos - 50));
  scrTable("levels", near.slice(0, 12),
    [["Symbol", sym], ["Price", px],
     ["50-day low", r => `<td>${num(r.lo50, 2)}</td>`],
     ["50-day high", r => `<td>${num(r.hi50, 2)}</td>`],
     ["In range", r => `<td style="color:${r.pos > 80 ? "var(--up)" : r.pos < 20 ? "var(--down)" : "var(--ink-2)"}">`
                     + `${r.pos.toFixed(0)}%</td>`]],
    "No range reading yet.");
  if(note) note.textContent = `${d.covered || 0} of ${d.universe || 0} `
    + `${d.scope || "constituents"} — daily candles, cached for fifteen minutes. `
    + `This is not the whole exchange.`;
}

// The crypto shapes of those two screens. Same panels, different question:
// with one instrument there is no breadth, so the chain's own open interest
// is the distribution worth showing.
function cryptoPulsePaint(d){
  const note = $("pulsenote");
  const pulseEyebrow = document.querySelector("#pulsecard .eyebrow");
  if(pulseEyebrow) pulseEyebrow.innerHTML = "Market pulse &middot; the option chain";
  ["bo50","boost","levels"].forEach(id => { const t = $(id); if(t) t.innerHTML = ""; });
  ["bo50card","boostcard","levelscard"].forEach(id => {
    const c = $(id); if(c) c.hidden = true; });
  const p = $("pulse");
  if(p){
    if(d.pcr == null){
      p.innerHTML = `<p style="color:var(--ink-3);font-size:13px;margin:0">`
        + `Waiting for the option chain.</p>`;
    }else{
      const bull = d.pcr > 1;
      p.innerHTML = `<div class="pr"><span>Put/call open interest</span>`
        + `<b style="color:${bull ? "var(--up)" : "var(--down)"}">${d.pcr.toFixed(2)}</b></div>`
        + `<div class="pr"><span>Calls open</span><b>${oiFmt(d.call_oi)}</b></div>`
        + `<div class="pr"><span>Puts open</span><b>${oiFmt(d.put_oi)}</b></div>`
        + `<div class="pr"><span>Call wall</span><b>${num(d.call_wall,0)}</b></div>`
        + `<div class="pr"><span>Put wall</span><b>${num(d.put_wall,0)}</b></div>`
        + `<div class="pr"><span>Index price</span><b>${num(d.spot,2)}</b></div>`;
    }
  }
  const head = $("bo10card");
  if(head){
    head.hidden = false;
    const t = head.querySelector(".eyebrow");
    if(t) t.innerHTML = "Open interest around the money &middot; expiry "
                      + esc(d.expiry || "—");
  }
  scrTable("bo10", d.strikes || [],
    [["Strike", r => `<td class="sym">${num(r.strike,0)}</td>`],
     ["Calls open", r => `<td>${oiFmt(r.ce)}</td>`],
     ["Puts open", r => `<td>${oiFmt(r.pe)}</td>`],
     ["Leaning", r => { const b = r.pe > r.ce;
       return `<td style="color:${b ? "var(--up)" : "var(--down)"}">`
            + `${b ? "puts" : "calls"}</td>`; }]],
    "No chain right now.");
  if(note) note.textContent = "Open interest across the live option chain, in "
    + "contracts. One instrument has no breadth to measure, so this is where "
    + "the positions actually sit.";
}
function cryptoMovesPaint(d){
  const note = $("spknote"), bar = $("spkbar"), head = $("spkhead");
  const c10 = $("spk10card");
  if(c10) c10.hidden = true;
  if(bar) bar.innerHTML = `<span class="lv on">live</span> `
    + `${esc(d.index || "BTC")} &middot; ${num(d.close,2)}`
    + (d.vx != null ? ` &middot; volume ${d.vx.toFixed(2)}× its average` : "");
  if(head) head.textContent = "how far it has moved";
  scrTable("spk5", d.rows || [],
    [["Window", r => `<td class="sym">${esc(r.window)}</td>`],
     ["Move", r => pctCell(r.move)]],
    d.note || "Not enough candles yet.");
  if(note) note.textContent = "This market trades one instrument, so there is "
    + "no board of movers: this is what that instrument has done, on its own "
    + "volume. Day range " + num(d.low,2) + " – " + num(d.high,2) + ".";
}

// ======================================================= momentum spikes
let SPK = null, SPK_AT = 0, spikeTimer;
async function spikeFetch(force){
  if(!force && SPK && Date.now() - SPK_AT < 120000){ spikePaint(); return; }
  const note = $("spknote");
  if(note) note.textContent = "Loading five-minute candles…";
  try{
    SPK = await (await fetch("/api/spikes", {cache:"no-store"})).json();
    SPK_AT = SPK.pending ? 0 : Date.now();
    clearTimeout(spikeTimer);
    if(SPK.pending) spikeTimer=setTimeout(()=>{ if(TAB==="spikes" && SPK.pending && !document.hidden) spikeFetch(true); }, 20000);
    spikePaint();
  }catch(e){
    if(note) note.textContent = "The spike screen could not be read just now.";
  }
}
function spikePaint(){
  const d = SPK || {}, rows = d.rows || [], note = $("spknote");
  if(d.error){ if(note) note.textContent = "No spikes to show: " + d.error; return; }
  if(d.kind === "crypto"){ cryptoMovesPaint(d); return; }
  const bar = $("spkbar");
  if(bar) bar.textContent = d.status || "Cached history";
  const head = $("spkhead");
  if(head) head.textContent = "bar starts in IST · may include forming bars";
  const sym = r => `<td class="sym">${esc(r.sym)} · ${esc(r.bar_start)}</td>`;
  const px = r => `<td>${num(r.close, 2)}</td>`;
  // Above its own average, ranked by the size of the move either way: a spike
  // is a move ON volume, so both halves have to be there.
  const five = rows.filter(r => r.v5 > 1.2).sort((a,b) => Math.abs(b.m5) - Math.abs(a.m5)).slice(0, 12);
  const ten  = rows.filter(r => r.v10 > 1.2).sort((a,b) => Math.abs(b.m10) - Math.abs(a.m10)).slice(0, 12);
  scrTable("spk5", five,
    [["Symbol", sym], ["Price", px], ["5-min move", r => pctCell(r.m5)],
     ["Volume", r => `<td>${r.v5.toFixed(2)}×</td>`]],
    "Nothing moved on volume in the final five minutes.");
  scrTable("spk10", ten,
    [["Symbol", sym], ["Price", px], ["10-min move", r => pctCell(r.m10)],
     ["Volume", r => `<td>${r.v10.toFixed(2)}×</td>`]],
    "Nothing moved on volume in the final ten minutes.");
  if(note) note.textContent = `${d.covered || 0} ${d.scope || "constituents"}. `
    + `${d.note || ""}`;
}

function clockDraw(d){
  const box = $("clock2");
  if(!box) return;
  // a market the option recorder does not keep (crypto): no clock at all, rather than a card saying so twice
  { const card = $("clockcard"); if(card) card.hidden = !!(d && d.unsupported); }
  const oiBar = document.querySelector("#clockcard .clockbar");
  if(oiBar) oiBar.hidden = !(d && d.days && d.days.length);
  if(d && d.days) oiFill("oiday", d.days, d.day);
  if(d && d.expiries && d.expiries.length) oiFill("oiexp", d.expiries, d.expiry);
  const slots = oiSlots();
  oiFill("oifrom", slots, d && d.from);
  oiFill("oito", slots, d && d.to);
  const head = $("oihead");
  if(head){
    if(d && d.note){ head.textContent = d.note; }
    else if(d && (d.net_ce != null)){
      const bull = (d.net_pe || 0) > (d.net_ce || 0);
      head.innerHTML = `<b style="color:${bull ? "var(--up)" : "var(--down)"}">`
        + `${esc(d.reading || "")}</b> &middot; calls ${d.net_ce >= 0 ? "+" : "−"}`
        + `${oiFmt(Math.abs(d.net_ce))} &middot; puts ${d.net_pe >= 0 ? "+" : "−"}`
        + `${oiFmt(Math.abs(d.net_pe))}`
        + (d.support ? ` &middot; support ${num(d.support,0)}` : "")
        + (d.resistance ? ` &middot; resistance ${num(d.resistance,0)}` : "");
    } else head.textContent = "";
  }
  const rows = (d && d.rows) || [];
  const adds = [];
  rows.forEach(r => {
    if(r.ce != null) adds.push({k: r.strike, side: "CE", v: r.ce});
    if(r.pe != null) adds.push({k: r.strike, side: "PE", v: r.pe});
  });
  const moved = adds.filter(a => Math.abs(a.v) > 0);
  if(!moved.length){
    // the note is already the heading above: said once
    box.innerHTML = d && d.note ? "" : `<p style="color:var(--ink-3);font-size:13px;margin:0">No open-interest change in this window.</p>`;
    $("clocknote").textContent = "";
    return;
  }
  moved.sort((a, b) => Math.abs(b.v) - Math.abs(a.v));
  const max = Math.max(...moved.map(a => Math.abs(a.v)), 1);
  box.innerHTML = moved.slice(0, 8).map(a => {
    const up = a.v >= 0, half = Math.min(50, Math.abs(a.v) / max * 50);
    return `<div class="mvrow"><span class="s">${num(a.k,0)} ${a.side}</span>`
      + `<span class="mvbar"><u></u><i style="${up ? "left:50%" : "right:50%"};width:${half}%;`
      + `background:${a.side === "CE" ? "var(--up)" : "var(--down)"};opacity:${up ? 1 : .55}"></i></span>`
      + `<span class="mvval" style="color:${up ? "var(--ink-2)" : "var(--ink-3)"}">`
      + `${up ? "+" : "−"}${oiFmt(Math.abs(a.v))}</span></div>`;
  }).join("");
  $("clocknote").textContent = (d && d.window_note ? d.window_note + " " : "")
    + "Open interest is a level: it falls as positions close as readily as it "
    + "rises, so a morning build and an afternoon unwind are both real and do "
    + "not cancel into one number. Read from the recorder's own files.";
}

// ============================================================ calculator
// The same arithmetic the risk box does on a live signal, for a trade you are
// sizing by hand. It places nothing and stores nothing.
function calcDraw(){
  const g = id => parseFloat(($(id).value || "").replace(/[^0-9.]/g, ""));
  const cap = g("c_cap"), risk = g("c_risk"), entry = g("c_entry"),
        stop = g("c_stop"), lot = g("c_lot");
  const out = $("calcout");
  if(!out) return;
  if(!(entry > 0) || !(stop >= 0) || !(lot > 0) || !(entry > stop)){
    out.innerHTML = "Enter an entry above the stop, and the lot size, to size a trade.";
    return;
  }
  const perLot = (entry - stop) * lot;
  // the answer as figures (the design system, 8 Oct 2026); a lot of 0.001 BTC shows as such, never "x 0"
  const lotTxt = lot < 1 ? String(Number(lot.toFixed(4))) : num(lot, 0);
  const st = (label, value, c) => `<div class="st"><b${c ? ` style="color:${c}"` : ""}>${value}</b><span>${esc(label)}</span></div>`;
  let figs = st("Risk per lot", money(perLot, false), "var(--down)"), work = `${num(entry - stop, 2)} of premium × ${lotTxt} per lot.`;
  if(cap > 0 && risk > 0){
    const budget = cap * risk / 100, fit = Math.floor(budget / perLot);
    figs += st(`Budget at ${num(risk, 2)}% of ${money(cap, false)}`, money(budget, false))
         + st("Lots that fit", fit >= 1 ? String(fit) : "under 1", fit >= 1 ? "var(--up)" : "var(--warn)")
         + st("Risk if taken", fit >= 1 ? `${money(perLot * fit, false)} · ${num(perLot * fit / cap * 100, 2)}%`
                                        : `${money(perLot, false)} · ${num(perLot / cap * 100, 2)}%`);
    if(fit < 1) work += ` One lot alone is ${num(perLot / cap * 100, 2)}% of capital - more than the ${num(risk, 2)}% budget.`;
  } else {
    work += " Add your capital and risk % to see how many lots fit.";
  }
  out.innerHTML = `<div class="aistats">${figs}</div><div class="cw">${work}</div>`;
}
["c_cap","c_risk","c_entry","c_stop","c_lot"].forEach(id => {
  const el = $(id);
  if(el) el.addEventListener("input", calcDraw);
});

// ============================================================ screener
// OpenTerminal screens the whole US market; an index has a fixed, published
// membership, so the useful version here is the index's own constituents:
// sort them, filter them, and see which sectors are carrying the move. Drawn
// from the payload the market map already fetched - no second call, and the
// two panels can never disagree with the map.
const SCR = {by: "pct", dir: -1, q: "", sec: ""};
function scrRows(){
  const t = (MAPDATA && MAPDATA.tiles) || [];
  const q = SCR.q.toLowerCase();
  const rows = t.filter(r => (!SCR.sec || r.sector === SCR.sec)
                          && (!q || (r.sym + " " + r.sector).toLowerCase().includes(q)));
  const key = SCR.by;
  return rows.sort((a, b) => {
    const av = key === "sym" ? a.sym : key === "sector" ? a.sector : a[key],
          bv = key === "sym" ? b.sym : key === "sector" ? b.sector : b[key];
    if(av == null) return 1;
    if(bv == null) return -1;
    if(typeof av === "string") return SCR.dir * av.localeCompare(bv);
    return SCR.dir * (av - bv);
  });
}
function screenDraw(){
  const t = $("scr");
  if(!t || !MAPDATA) return;
  const all = MAPDATA.tiles || [];
  const sel = $("scrsec");
  const sectors = [...new Set(all.map(r => r.sector).filter(Boolean))].sort();
  if(sel.options.length !== sectors.length + 1){
    sel.innerHTML = `<option value="">all sectors</option>`
      + sectors.map(x => `<option value="${esc(x)}">${esc(x)}</option>`).join("");
    sel.value = SCR.sec;
  }
  const rows = scrRows();
  $("scrcount").textContent = rows.length === all.length
    ? `${all.length} in ${CUR}` : `${rows.length} of ${all.length}`;
  const head = (k, label) =>
    `<th class="${SCR.by === k ? "on" : ""}" data-k="${k}">${label}`
    + (SCR.by === k ? (SCR.dir < 0 ? " ▾" : " ▴") : "") + `</th>`;
  t.innerHTML = `<thead><tr>${head("sym","Symbol")}${head("sector","Sector")}`
    + `${head("weight","Weight")}${head("pct","Change")}</tr></thead><tbody>`
    + rows.map(r => {
        const col = r.pct == null ? "var(--ink-3)" : r.pct > 0 ? "var(--up)"
                  : r.pct < 0 ? "var(--down)" : "var(--ink-2)";
        const pct = r.pct == null ? "—"
                  : (r.pct >= 0 ? "+" : "−") + Math.abs(r.pct).toFixed(2) + "%";
        return `<tr><td class="sym">${esc(r.sym)}</td><td class="sec">${esc(r.sector||"")}</td>`
             + `<td>${r.weight == null ? "—" : r.weight.toFixed(2) + "%"}</td>`
             + `<td style="color:${col}">${pct}</td></tr>`;
      }).join("") + `</tbody>`;
  const known = all.filter(r => r.pct != null).length;
  $("scrnote").textContent = known < all.length ? `${known}/${all.length} streaming` : "";
}
document.querySelectorAll(".lbtn.tf").forEach(b =>
  b.addEventListener("click", () => chartTF(b.dataset.tf)));
(() => {                                   // restore the saved timeframe
  const tf = CH.tf || "15m";
  document.querySelectorAll(".lbtn.tf").forEach(b => b.classList.toggle("on", b.dataset.tf === tf));
  const lab = $("tflabel"); if(lab) lab.textContent = TF_LABEL[tf] || TF_LABEL["15m"];
})();

$("scr").addEventListener("click", e => {
  const th = e.target.closest("th[data-k]");
  if(!th) return;
  const k = th.dataset.k;
  if(SCR.by === k) SCR.dir = -SCR.dir; else { SCR.by = k; SCR.dir = (k === "sym" || k === "sector") ? 1 : -1; }
  screenDraw();
});
$("scrq").addEventListener("input", e => { SCR.q = e.target.value; screenDraw(); });
$("scrsec").addEventListener("change", e => { SCR.sec = e.target.value; screenDraw(); });

// ============================================================ sectors
// Each sector's move, weighted by what it is worth in the index rather than
// averaged flat - a 12% bank moving 1% is not the same event as a 0.4% one.
function sectorDraw(){
  const box = $("sectors");
  if(!box || !MAPDATA) return;
  const by = {};
  (MAPDATA.tiles || []).forEach(r => {
    if(r.pct == null || !r.weight) return;
    const s = by[r.sector] = by[r.sector] || {w: 0, wp: 0};
    s.w += r.weight; s.wp += r.weight * r.pct;
  });
  const rows = Object.entries(by).map(([name, v]) => ({name, w: v.w, pct: v.wp / v.w}))
                     .sort((a, b) => b.pct - a.pct);
  if(!rows.length){ box.innerHTML =
    `<p style="color:var(--ink-3);font-size:13px;margin:0">Waiting for the constituents.</p>`;
    return; }
  const max = Math.max(0.35, ...rows.map(r => Math.abs(r.pct)));
  box.innerHTML = rows.map(r => {
    const half = Math.min(50, Math.abs(r.pct) / max * 50);
    const up = r.pct >= 0;
    return `<div class="sectrow"><span>${esc(r.name)}</span>`
      + `<span class="sectbar"><u></u><i style="${up ? "left:50%" : `right:50%`};`
      + `width:${half}%;background:${up ? "var(--up)" : "var(--down)"}"></i></span>`
      + `<span class="sectval" style="color:${up ? "var(--up)" : "var(--down)"}">`
      + `${up ? "+" : "−"}${Math.abs(r.pct).toFixed(2)}%</span></div>`;
  }).join("");
}

// ============================================================ recap
// What this session has actually done, in one box: what the rules issued,
// what came of it, and where the index finished. Read from the state the
// page already has - the log on disk is the source for all of it.
function recapDraw(s){
  const box = $("recap");
  if(!box) return;
  const ses = s.session || {}, r = (s.indices || {})[CUR] || {}, tr = r.trend || {};
  const cell = (l, v, col) => `<div class="r"><div class="l">${esc(l)}</div>`
    + `<div class="v"${col ? ` style="color:${col}"` : ""}>${v}</div></div>`;
  const lv = livePnl(s), pp = paperPnl(s), lvn = lv ? lv.net : 0;
  const tone = v => (v || 0) > 0 ? "var(--up)" : (v || 0) < 0 ? "var(--down)" : "";
  box.innerHTML =
      cell("Tickets today", ses.issued == null ? "—" : ses.issued)
    + cell("Ran to target", ses.wins == null ? "—" : ses.wins, "var(--up)")
    + (ses.locked ? cell("Trailed out in profit", ses.locked, "var(--up)") : "")
    + cell("Stopped out", ses.stops == null ? "—" : ses.stops, "var(--down)")
    + cell("Live trades", money(lvn), tone(lvn))
    + cell("Paper trades", pp ? money(pp.net) : "—", tone(pp && pp.net))
    + cell(CUR + " today", tr.day_change == null ? "—"
           : (tr.day_change > 0 ? "+" : "") + num(tr.day_change, 0),
           tr.day_change > 0 ? "var(--up)" : tr.day_change < 0 ? "var(--down)" : "");
  const recent = (ses.recent || []).slice(0, 4);
  $("recaplist").innerHTML = recent.length
    ? `<table class="ntab"><thead><tr><th>Trade</th><th class="r">Closed</th><th class="r">P&amp;L</th></tr></thead><tbody>`
      + recent.map(t => `<tr><td>${esc(t.index)} ${esc(String(t.strike || ""))} ${esc(t.option_type || "")}${trTag(t)}${tradeTag(t)}</td>`
        + `<td class="r">${esc(String(t.exit_time || "").slice(0, 5))}</td>`
        + `<td class="r" style="color:${(t.pnl||0) >= 0 ? "var(--up)" : "var(--down)"}">${t.pnl == null ? "no price" : money(t.pnl)}</td></tr>`).join("")
      + `</tbody></table>`
    : `<div>Nothing has closed yet today.</div>`;
}

// ============================================================ headlines
// Fetched by the server from public RSS, several sources de-duplicated into
// one list. Opened in a new tab, and never trusted: the title is escaped and
// only http(s) links are kept (news.py does that check too).
let NEWS_AT = 0;
const ago = ts => {
  if(!ts) return "";
  const m = Math.max(0, Math.round((Date.now() / 1000 - ts) / 60));
  return m < 1 ? "just now" : m < 60 ? m + "m ago"
       : m < 1440 ? Math.round(m / 60) + "h ago" : Math.round(m / 1440) + "d ago";
};
async function newsFetch(force){
  const card = $("newscard");
  if(!card || card.hidden) return;
  if(!force && Date.now() - NEWS_AT < 300000) return;
  NEWS_AT = Date.now();
  try{
    const d = await (await fetch("/api/news", {cache:"no-store"})).json();
    const box = $("news");
    box.innerHTML = (d.items || []).slice(0, 12).map(it =>
      `<a href="${esc(it.link)}" target="_blank" rel="noopener noreferrer">`
      + `${esc(it.title)}<span class="m"><span class="src">${esc(it.source)}</span>`
      + `<span>${esc(ago(it.ts))}</span></span></a>`).join("")
      || `<p style="color:var(--ink-3);font-size:13px;margin:0">No headlines right now.</p>`;
    $("newsnote").textContent = d.note || "";
  }catch(e){}
}

// ============================================================ palette
// One look, two schemes: white and dark. Kept per browser; switching reloads, because the charts are drawn in the
// scheme's colours as they are built.
const SCHEMES = {light: "White", dark: "Dark", terminal: "Terminal"};
const SCHEME = document.documentElement.dataset.skin === "terminal" ? "terminal"
  : document.documentElement.dataset.scheme === "dark" ? "dark" : "light";
// the Home button steps through them: White, Dark, Terminal, White again
const NEXT_SCHEME = {light: "dark", dark: "terminal", terminal: "light"};
function setScheme(v){ try{ localStorage.setItem("nbs.scheme.v1", v); }catch(e){} location.reload(); }
{ const lb = document.getElementById("lookbtn");
  if(lb){ lb.textContent = "Theme: " + SCHEMES[SCHEME];
    lb.addEventListener("click", () => setScheme(NEXT_SCHEME[SCHEME])); }
  document.querySelectorAll("#looksw button[data-scheme]").forEach(b => {
    const on = b.dataset.scheme === SCHEME;
    b.classList.toggle("on", on); b.setAttribute("aria-pressed", String(on));
    b.addEventListener("click", () => { if(b.dataset.scheme !== SCHEME) setScheme(b.dataset.scheme); });
  }); }
// Mirror the header broker chip in the drawer. Its market select is rendered from state.
[["kite", "sidekite"]].forEach(([a, b]) => {
  const src = document.getElementById(a), dst = document.getElementById(b);
  if(!src || !dst) return;
  const sync = () => { dst.textContent = src.textContent; dst.setAttribute("href", src.getAttribute("href") || "#");
                       dst.title = src.title || ""; dst.hidden = src.style.display === "none"; };
  new MutationObserver(sync).observe(src, {attributes: true, childList: true, characterData: true, subtree: true});
  sync();
});
// The market dropdowns themselves - the header's (desktop) and the phone menu's own copy - built
// fresh whenever the option list changes (see paint()), and switching either one posts straight
// to the same /market the old chooser page already posted to, so nothing on the server had to
// change, only how the choice reaches it: no more click-through to a page just to pick.
function switchMarketOn(sel){
  const body = new URLSearchParams({market: sel.value});
  fetch("/market", {method: "POST", body}).then(r => {
    if(r.redirected || r.ok) location.href = "/app";
  }).catch(() => { location.href = "/market"; });   // the old chooser page, as a fallback
}
["mktsw", "sidemkt"].forEach(id => {
  const sel = document.getElementById(id);
  if(sel) sel.addEventListener("change", () => switchMarketOn(sel));
});
{ const ms = document.getElementById("mseg");
  if(ms) ms.addEventListener("click", e => {
    const b = e.target.closest("[data-mseg]");
    if(b && b.getAttribute("aria-pressed") !== "true") switchMarketOn({value: b.dataset.mseg});
  }); }
// Keep the same instrument buttons on resize. The rail stacks naturally on mobile.
{
  const mk = document.getElementById("markets"), kc = document.getElementById("kcol");
  if(mk && kc && kc.parentNode){
    const rail = document.createElement("div");
    rail.className = "mrail"; rail.id = "mrail";
    kc.before(rail);
    rail.appendChild(mk);
  }
}
// The Funds box's own "Switch market" button and the command palette's entry are a SECOND way
// to switch, not the select itself - and trying to reach the select indirectly (focus it, or
// showPicker() it) turned out not to work: showPicker() is missing on older browsers and on
// Safari, .focus() alone never opens a native select's list by itself, and the phone menu's own
// select sits inside a drawer that is closed until navOpen() runs - so a click did nothing a
// person could see, exactly the bug the user reported, 28 Sep 2026: "i see the switch market...
// but when i click it it doesnt do anything." With exactly two markets - true of every server
// this has ever run on - there is nothing to indirectly "open": switch straight to the other one.
function switchMarketShortcut(){
  const markets = (LAST && LAST.markets) || [];
  if(markets.length === 2){
    const other = markets.find(m => m !== (LAST && LAST.market));
    if(other){ switchMarketOn({value: other}); return; }
  }
  // Three or more markets: nothing to pick FOR you, so open whichever select is actually
  // reachable and let the person choose - opening the phone drawer first if that is the one.
  const sw = document.getElementById("mktsw");
  const sel = (sw && sw.offsetParent !== null) ? sw : document.getElementById("sidemkt");
  if(!sel) return;
  if(sel.id === "sidemkt" && typeof navOpen === "function") navOpen();
  if(sel.showPicker) sel.showPicker(); else sel.focus();
}
const PAL = {items: [], sel: 0};
function palItems(){
  const out = [];
  ((LAST && LAST.order) || []).forEach(k => out.push(
    {t:"Index", label:k, sub:"show this index", run:() => { selectIndex(k); chainFetch(true); }}));
  if(((LAST && LAST.markets) || []).length > 1)
    out.push({t:"Market", label:"Switch market", sub:"Indian indices / crypto",
              run: switchMarketShortcut});
  PANELS.forEach(([k, label], i) => out.push(
    {t:"Panel", label:(HIDDEN.has(k) ? "Show " : "Hide ") + label,
     sub:(i < 9 ? "⌥" + (i + 1) + " · " : "") + (HIDDEN.has(k) ? "hidden" : "showing"),
     run:() => togglePanel(k)}));
  TABS.forEach(t => out.push(
    {t:"Section", label:"Go to " + TAB_LABEL[t], sub:TAB === t ? "showing" : "",
     run:() => showTab(t)}));
  Object.entries(TF_LABEL).forEach(([tf, label]) => out.push(
    {t:"Chart", label:"Show " + label, sub:CH.tf === tf ? "showing" : "",
     run:() => chartTF(tf)}));
  out.push({t:"Go", label:"Journal - your trades and results", run:() => showTab("journal")});
  out.push({t:"Go", label:"How it works", run:() => location.href="/how-it-works"});
  out.push({t:"Go", label:"Zerodha connection", run:() => location.href="/connect"});
  out.push({t:"Go", label:"Results", run:() => location.href="/results"});
  out.push({t:"Do", label:"Reset the panel layout", sub:"order and visibility",
            run:() => { HIDDEN = new Set(); try{ localStorage.removeItem(PKEY); }catch(e){} resetLayout(); }});
  out.push({t:"Do", label:"Clear the open ticket",
            run:() => { const b = $("tclear"); if(b && b.style.display !== "none") b.click(); }});
  out.push({t:"Do", label: "Switch to the " + SCHEMES[NEXT_SCHEME[SCHEME]].toLowerCase() + " theme",
            sub:"now " + SCHEMES[SCHEME], run:() => setScheme(NEXT_SCHEME[SCHEME])});
  out.push({t:"Do", label:"Log out", run:() => location.href="/logout"});
  return out;
}
function palRender(){
  const q = $("palq").value.trim().toLowerCase().split(/\s+/).filter(Boolean);
  PAL.items = palItems().filter(it => {
    const hay = (it.t + " " + it.label + " " + (it.sub || "")).toLowerCase();
    return q.every(w => hay.includes(w));
  });
  if(PAL.sel >= PAL.items.length) PAL.sel = Math.max(0, PAL.items.length - 1);
  $("pallist").innerHTML = PAL.items.map((it, i) =>
    `<div class="palrow${i === PAL.sel ? " on" : ""}" data-i="${i}">`
    + `<span class="t">${esc(it.t)}</span><span>${esc(it.label)}</span>`
    + (it.sub ? `<span class="s">${esc(it.sub)}</span>` : "") + `</div>`).join("")
    || `<div class="palrow"><span class="s">nothing matches</span></div>`;
}
function palOpen(){
  $("pal").hidden = false; $("palq").value = ""; PAL.sel = 0; palRender(); $("palq").focus();
}
function palClose(){ $("pal").hidden = true; $("palq").blur(); }
function palRun(){
  const it = PAL.items[PAL.sel];
  palClose();
  if(it && it.run) it.run();
}
$("palq").addEventListener("input", () => { PAL.sel = 0; palRender(); });
$("pallist").addEventListener("click", e => {
  const row = e.target.closest(".palrow");
  if(!row || row.dataset.i === undefined) return;
  PAL.sel = +row.dataset.i; palRun();
});
$("pal").addEventListener("mousedown", e => { if(e.target === $("pal")) palClose(); });
document.addEventListener("keydown", e => {
  const open = !$("pal").hidden;
  // Option/Alt + 1-9 shows or hides a panel, 0 brings them all back. Read from
  // e.code, because Alt+1 on a Mac types a character, not a digit.
  if(e.altKey && !e.metaKey && !e.ctrlKey && /^Digit[0-9]$/.test(e.code || "")){
    const n = +e.code.slice(5);
    e.preventDefault();
    if(n === 0){
      HIDDEN = new Set();
      try{ localStorage.setItem(PKEY, "[]"); }catch(err){}
      applyPanels(); try{ chartDraw(); }catch(err){} chainFetch(true);
    } else if(PANELS[n - 1]) togglePanel(PANELS[n - 1][0]);
    return;
  }
  if((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k"){
    e.preventDefault(); open ? palClose() : palOpen(); return;
  }
  if(!open) return;
  if(e.key === "Escape"){ e.preventDefault(); palClose(); }
  else if(e.key === "ArrowDown"){ e.preventDefault(); PAL.sel = Math.min(PAL.sel + 1, PAL.items.length - 1); palRender(); }
  else if(e.key === "ArrowUp"){ e.preventDefault(); PAL.sel = Math.max(PAL.sel - 1, 0); palRender(); }
  else if(e.key === "Enter"){ e.preventDefault(); palRun(); }
});
</script>
</body></html>
"""



# ---------------------------------------------------------------------------
# Market switches reload /app. Select static fragments once, without any user data.
def _market_page(india):
    head, *parts = _PAGE_TEMPLATE.split("@@INDIA@@\n")
    page = [head]
    for part in parts:
        choices, tail = part.split("@@END@@\n", 1)
        page.extend((choices.split("@@OTHER@@\n")[0 if india else 1], tail))
    return "".join(page).replace("const INDIA_CHARTS = true;", f"const INDIA_CHARTS = {str(india).lower()};")


PAGE = _market_page(True)
OTHER_MARKET_PAGE = _market_page(False)

# LOGIN / SIGNUP PAGES
# ---------------------------------------------------------------------------
_BTST_CACHE = {"mtime": None, "data": None}


def _btst_study():
    """btst_study.py's saved results, re-read only when the file changes."""
    path = os.path.join(trade_log.log_dir(), "btst_study.json")
    try:
        mtime = os.path.getmtime(path)
        if _BTST_CACHE["mtime"] != mtime:
            with open(path) as fh:
                _BTST_CACHE.update(mtime=mtime, data=json.load(fh))
    except (OSError, ValueError):
        return None
    return _BTST_CACHE["data"]


def main():
    # Under launchd stdout is a file, not a terminal, so Python holds output
    # back in a block buffer - the log sat unchanged for a day across several
    # restarts. Line buffering writes each message as it happens.
    import sys
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(line_buffering=True)
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="Serve the signal tool as a website.")
    ap.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"),
                    help="127.0.0.1 = this machine only (default). 0.0.0.0 = reachable from outside.")
    ap.add_argument("--port", type=int, default=None,
                    help="defaults to the port in WEB_PUBLIC_URL, else 8080")
    ap.add_argument("--mode", choices=["free", "kite"], default="kite")
    ap.add_argument("--interval", type=int, default=None,
                    help="seconds between full refreshes")
    ap.add_argument("--require-login", action="store_true",
                    help="accepted and ignored — the tool is always behind a login")
    ap.add_argument("--allow-signup", action="store_true",
                    help="let visitors create their own accounts instead of only the owner")
    args = ap.parse_args()

    # Flags win over .env, so you can try accounts for one run without
    # committing to them — editing a hidden file to see whether you like a
    # feature is a bad trade.
    if args.allow_signup:
        config.WEB_ALLOW_SIGNUP = True
    # WEB_REQUIRE_LOGIN is gone as a switch. The tool is always behind a login
    # now and the marketing pages are always public, because with a per-user
    # broker connection there is no longer a coherent "everyone sees the same
    # unauthenticated screen" mode to turn back on.
    config.WEB_REQUIRE_LOGIN = True

    # If WEB_PUBLIC_URL says a port, serve on that port. Otherwise the address
    # you told setup_web about and the address the server actually listens on
    # can silently disagree, and the login times out with nothing to explain it.
    port = args.port
    if port is None:
        # A platform that assigns the port tells you so through $PORT, and it
        # wins over WEB_PUBLIC_URL: the public address is https on 443 while
        # the process is handed something like 10000 to bind to, so reading the
        # port off the public URL would bind to the wrong one.
        env_port = (os.environ.get("PORT") or os.environ.get("WEB_PORT") or "").strip()
        if env_port.isdigit():
            port = int(env_port)
        else:
            try:
                parsed = urllib.parse.urlparse(config.WEB_PUBLIC_URL or "")
                # Only when the public URL names a port explicitly. Behind a
                # tunnel or a proxy the public address is https on 443 while
                # the process binds something else entirely, and inferring 443
                # from the scheme would bind the wrong port — or, as happened
                # here, fall through to 8080 while the tunnel forwarded 5055.
                # Set WEB_PORT for that case.
                port = parsed.port or 8080
            except Exception:
                port = 8080
    args.port = port

    interval = args.interval or (config.ANALYSIS_INTERVAL_SEC if args.mode == "kite"
                                 else config.ANALYSIS_INTERVAL_FREE_SEC)
    with _lock:
        _state["mode"] = args.mode
        _state["started"] = now_ist().isoformat()

    # No worker thread is started here any more. In kite mode each user's feed
    # runs under their own Zerodha token, so it cannot exist before they do —
    # feeds.py starts one when somebody actually opens the tool and reaps it a
    # few minutes after they close it. In free mode they all share one, started
    # the same way and on the same terms.
    feeds.configure(args.mode, interval)

    # Kept warm in the background so no page load ever waits on Yahoo.
    market_ticker.start_background(_stop_ticker)
    # NSE's own holiday list and live market status (market_calendar.py) - read in the
    # background, so the tool shows what the exchange shows and no page waits on NSE.
    market_calendar.start_background(_stop_ticker)
    # The BTC option seller - PAPER ONLY (btc_seller.py): one server-wide book that
    # records what the backtested short-straddle rule would do. Places nothing.
    btc_seller.start_background(_stop_ticker)

    srv = Server((args.host, args.port), Handler)
    where = f"http://{'127.0.0.1' if args.host in ('0.0.0.0', '') else args.host}:{args.port}"

    # Pull any .env stranded beside an older copy of the code into the home
    # folder, so upgrading stops costing you your credentials.
    try:
        kite_auth.migrate_env_to_home()
    except Exception:
        pass

    # If there's no admin password yet, invent one and save it rather than
    # making the operator think one up, get it wrong, or skip the step and
    # wonder later why /admin is a 404. Generated once and reused after that.
    if not config.WEB_ADMIN_KEY:
        try:
            key = secrets.token_urlsafe(24)
            kite_auth.save_env({"WEB_ADMIN_KEY": key})
            config.WEB_ADMIN_KEY = key
            os.environ["WEB_ADMIN_KEY"] = key
            print("\n  (No admin password was set, so one was generated and saved to .env.)")
        except Exception:
            pass

    base = config.WEB_PUBLIC_URL or where
    print("=" * 70)
    print(f"  Website:  {where}")
    if config.WEB_ADMIN_KEY:
        # The key itself is NOT printed. This banner goes to a log file that
        # is read, copied and pasted around, and the link it used to print in
        # full opens account creation on whatever host this is published at.
        # The fingerprint is enough to tell which key is loaded.
        _k = config.WEB_ADMIN_KEY
        print(f"\n  OPERATOR PAGE — create accounts here, keep this link private:")
        print(f"    {base}/admin?key=<your WEB_ADMIN_KEY>")
        print(f"    (key loaded: {_k[:4]}…{len(_k)} chars — the value is in .env, not this log)")
        if not config.WEB_PUBLIC_URL:
            print("    (WEB_PUBLIC_URL isn't set, so that link assumes this machine.")
            print("     Run  python3 setup_web.py  if you're hosting it somewhere else.)")
    else:
        print("\n  No admin key is set, so /admin is closed. Set WEB_ADMIN_KEY "
              "in .env to create accounts.")
    if args.host == "0.0.0.0":
        lan = lan_address()
        if lan:
            print(f"\n  ON YOUR PHONE (same wifi):  http://{lan}:{args.port}")
        else:
            print("\n  Couldn't work out this machine's network address — on a Mac,")
            print("  run:  ipconfig getifaddr en0")
        print("\n  Bound to 0.0.0.0 — anyone who can reach this machine can see the site.")
        print("  Visitors need nothing; the credentials stay on this machine. But put")
        print("  it behind nginx or Caddy before pointing a real domain at it.")
    count = accounts.user_count()
    print(f"\n  ACCOUNTS: {count} · signup "
          + ("OPEN to anyone" if config.WEB_ALLOW_SIGNUP else "closed — you make them"))
    if config.WEB_ALLOW_SIGNUP:
        print(f"    Anyone can register at {base}/signup")
    elif count == 0 and config.WEB_ADMIN_KEY:
        print("    Nobody can log in yet. Create the first account on the")
        print("    operator page above.")
    if not (config.WEB_PUBLIC_URL or "").startswith("https://"):
        print("    NOT on HTTPS — fine on your own machine, negligent on the")
        print("    open internet. Passwords would cross the network in the clear.")

    print(f"\n  Mode: {args.mode}   ·   refresh every {interval}s   ·   Ctrl+C to stop")
    print("=" * 70)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping…")
    finally:
        _stop_ticker.set()
        feeds.stop_all()
        srv.server_close()


if __name__ == "__main__":
    main()
