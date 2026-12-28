"""PRIME NUMEROS : numéros américains + code SMS Instagram, pour Discord."""

import asyncio
import datetime as dt
import json
import logging
import os
import re
import sqlite3
import time
from collections import namedtuple
from pathlib import Path
from zoneinfo import ZoneInfo

import aiohttp
import discord
from discord import app_commands, ui
from discord.ext import commands, tasks

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("prime")


def env(key, default=""):
    return os.getenv(key, default).strip().strip("\"'")


GUILD_ID = int(env("GUILD_ID") or 0)
LOG_CHANNEL_ID = int(env("LOG_CHANNEL_ID") or 0)
PANEL_CHANNEL_ID = int(env("PANEL_CHANNEL_ID") or 0)  # facultatif : panneau publié tout seul, une fois
ALERT_USER_IDS = [int(x) for x in re.findall(r"\d+", env("ALERT_USER_IDS"))]
DB_PATH = env("DB_PATH") or "prime.db"
BANNER = Path(__file__).parent / "assets" / "numero-usa.png"
PARIS = ZoneInfo("Europe/Paris")
RED = 0xE0142F

CODE_WAIT = 90            # attente du code
POLL = 3                  # lecture du code
RETRY = 10                # nouvelle recherche quand il n'y a pas de numéro
FALLBACK_AFTER = 60       # passage au prix de secours
SEARCH_MAX = 12 * 60      # arrêt de la recherche (Discord coupe à 15 min)
TOKEN_LIFE = 14.8 * 60    # durée pendant laquelle un message éphémère reste modifiable
PAUSE = 5 * 60            # mise de côté d'un site en panne
CANCEL_RETRY = 10
SLOW = 8                  # rien ne s'affiche avant le numéro, sauf si la recherche dépasse ce délai
CANCEL_GIVE_UP = 24 * 3600
RECHECK = 60              # seconde vérification après un achat sans réponse
LOW_BALANCE = 2.0
DEFAULT_PRICE = 0.05


# ───────────────────────── Base de données ─────────────────────────

db: sqlite3.Connection = None


def open_db(path):
    global db
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, isolation_level=None)
    db.row_factory = sqlite3.Row
    # statuts : buying, waiting, code, cancelling, refunded, verify
    db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS nums (
            id INTEGER PRIMARY KEY, site TEXT NOT NULL, activation TEXT, phone TEXT, price REAL,
            user_id INTEGER NOT NULL, user_name TEXT, status TEXT NOT NULL, code TEXT,
            created REAL NOT NULL, ended REAL, deadline REAL, given INTEGER NOT NULL DEFAULT 0,
            token TEXT, token_exp REAL, log_msg INTEGER, UNIQUE(site, activation));
        CREATE INDEX IF NOT EXISTS nums_site ON nums(site, id);
        CREATE INDEX IF NOT EXISTS nums_user ON nums(user_id, id);
        CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
    """)


def q(sql, *args):
    return db.execute(sql, args).fetchall()


def get_num(nid):
    return q("SELECT * FROM nums WHERE id=?", nid)[0]


def set_num(nid, **cols):
    db.execute(f"UPDATE nums SET {','.join(c + '=?' for c in cols)} WHERE id=?", (*cols.values(), nid))


def kv_get(key):
    rows = q("SELECT value FROM kv WHERE key=?", key)
    return rows[0][0] if rows else None


def kv_set(key, value):
    db.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (key, str(value)))


def price_normal():
    return float(kv_get("prix_normal") or DEFAULT_PRICE)


def price_fallback():
    return max(price_normal(), float(kv_get("prix_secours") or 0))


# ───────────────────────── Sites ─────────────────────────

Bought = namedtuple("Bought", "activation phone price created", defaults=(None,))


class NoNumber(Exception):
    """Pas de numéro à ce prix."""


class SiteDown(Exception):
    """Site inutilisable. kind : panne, cle ou solde."""

    def __init__(self, text, kind="panne"):
        super().__init__(text)
        self.kind = kind


class Uncertain(Exception):
    """L'achat est parti mais la réponse n'est pas revenue."""


class Site:
    name = "?"

    def __init__(self, key):
        self.key = key
        self.lock = asyncio.Lock()
        self.paused_until = 0.0

    @property
    def paused(self):
        return time.monotonic() < self.paused_until

    # À fournir par chaque site, toujours en dollars :
    async def balance(self): ...            # -> float
    async def cheapest(self): ...           # -> prix du numéro le moins cher en stock, ou None
    async def buy(self, limit): ...         # -> Bought, ou NoNumber / SiteDown / Uncertain
    async def active(self): ...             # -> [Bought] activations Instagram USA en cours
    async def ready(self, act): ...
    async def status(self, act): ...        # -> ("wait" | "code" | "cancelled", code)
    async def cancel(self, act): ...        # -> comme status ; "wait" = annulation refusée pour l'instant
    async def finish(self, act): ...

    async def call(self, url, params=None, headers=None, buying=False):
        """Renvoie (statut HTTP, texte). Un achat n'est jamais relancé automatiquement."""
        for last in ((True,) if buying else (False, True)):
            try:
                async with http.get(url, params=params, headers=headers) as r:
                    status, text = r.status, (await r.text()).strip()
                if status < 500:
                    break
                problem = f"erreur {status}"
            except aiohttp.ClientConnectorError:  # rien n'a été envoyé
                if last:
                    raise SiteDown("connexion impossible") from None
                continue
            except (aiohttp.ClientError, asyncio.TimeoutError, UnicodeDecodeError):
                problem = "ne répond pas"
            if buying:
                raise Uncertain(problem)
            if last:
                raise SiteDown(problem)
        if status == 401:
            raise SiteDown("clé refusée", "cle")
        if status == 429 and not buying:
            raise SiteDown("trop de demandes")
        return status, text


def iso_time(text):
    """Heure sûre uniquement si le fuseau est indiqué."""
    try:
        moment = dt.datetime.fromisoformat(text)
        return moment.timestamp() if moment.tzinfo else None
    except (TypeError, ValueError):
        return None


class HandlerSite(Site):
    """HeroSMS et Tiger-SMS : même format. Tout est en dollars."""

    def __init__(self, name, url, key, prices_action):
        super().__init__(key)
        self.name, self.url, self.prices_action = name, url, prices_action

    async def ask(self, action, buying=False, **params):
        """Renvoie (mot-clé, suite du texte, json)."""
        _, text = await self.call(self.url, {"api_key": self.key, "action": action, **params}, buying=buying)
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        word, _, rest = (data.get("title", "") if isinstance(data, dict) else text).partition(":")
        if word in ("BAD_KEY", "NO_KEY"):
            raise SiteDown("clé refusée", "cle")
        return word, rest, data

    async def balance(self):
        word, rest, _ = await self.ask("getBalance")
        if word != "ACCESS_BALANCE":
            raise SiteDown("solde illisible")
        return float(rest)

    async def cheapest(self):
        word, _, data = await self.ask(self.prices_action, service="ig", country=187)
        if data == [] or data == {}:
            return None
        if not isinstance(data, dict) or word:
            raise SiteDown("prix illisibles")
        offer = data.get("187") or {}
        offer = (offer.get("ig") if isinstance(offer, dict) else None) or {}
        if "cost" in offer:
            stock = {offer["cost"]: offer.get("count", 0)}
        else:
            stock = offer.get("prices", offer) or {}
        return min((float(p) for p, n in stock.items() if int(n) > 0), default=None)

    async def buy(self, limit):
        word, rest, data = await self.ask("getNumberV2", buying=True, service="ig", country=187, maxPrice=f"{limit:.4f}")
        if isinstance(data, dict) and data.get("activationId"):
            return self.bought(data, limit)
        if word == "NO_BALANCE":
            raise SiteDown("solde insuffisant", "solde")
        if word in ("NO_NUMBERS", "WRONG_MAX_PRICE", "NO_PROVIDERS", "Too Many Requests"):
            raise NoNumber
        if word.startswith(("BAD_SERVICE", "BAD_COUNTRY", "BANNED", "UNPROCESSABLE")):
            raise SiteDown(word)
        raise Uncertain("réponse inconnue")

    @staticmethod
    def bought(data, price=0):
        cost = data.get("activationCost")
        return Bought(str(data["activationId"]), "+" + str(data["phoneNumber"]).lstrip("+"),
                      float(price if cost is None else cost), iso_time(data.get("activationTime")))

    async def active(self):
        _, _, data = await self.ask("getActiveActivations")
        if not isinstance(data, dict) or data.get("status") != "success":
            raise SiteDown("activations illisibles")
        rows = data.get("data", data.get("activeActivations")) or []
        return [self.bought(r) for r in rows if r.get("serviceCode") == "ig" and str(r.get("countryCode")) == "187"]

    async def ready(self, act):
        await self.ask("setStatus", id=act, status=1)

    @staticmethod
    def state(word, rest):
        if word in ("STATUS_OK", "STATUS_WAIT_RETRY") and rest:
            return "code", rest
        return ("cancelled" if word in ("ACCESS_CANCEL", "STATUS_CANCEL") else "wait"), None

    async def status(self, act):
        return self.state(*(await self.ask("getStatus", id=act))[:2])

    async def cancel(self, act):
        return self.state(*(await self.ask("setStatus", id=act, status=8))[:2])

    async def finish(self, act):
        await self.ask("setStatus", id=act, status=6)


class FiveSim(Site):
    name = "5SIM"
    url = "https://5sim.net/v1"

    async def ask(self, path, buying=False, **params):
        """Renvoie (json ou None, texte)."""
        _, text = await self.call(f"{self.url}/{path}", params, {"Authorization": f"Bearer {self.key}",
                                                                 "Accept": "application/json"}, buying)
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        return (data if isinstance(data, dict) else None), text

    async def balance(self):
        data, _ = await self.ask("user/profile")
        if not data or "balance" not in data:
            raise SiteDown("solde illisible")
        return float(data["balance"])

    async def cheapest(self):
        data, _ = await self.ask("guest/prices", country="usa", product="instagram")
        if data is None:
            raise SiteDown("prix illisibles")
        offers = data.get("usa", {}).get("instagram", {}).values()
        return min((float(o["cost"]) for o in offers if o.get("count", 0) > 0), default=None)

    async def buy(self, limit):
        # maxPrice n'est respecté par 5SIM qu'avec l'opérateur "any".
        data, text = await self.ask("user/buy/activation/usa/any/instagram", buying=True, maxPrice=f"{limit:.4f}")
        if data and data.get("id"):
            return self.bought(data)
        if "not enough user balance" in text:
            raise SiteDown("solde insuffisant", "solde")
        if "not enough rating" in text:
            raise SiteDown("compte bloqué 1 h, trop d'annulations")
        if "server offline" in text:
            raise SiteDown("serveur hors ligne")
        if not text or text.startswith(("{", "<")):
            raise Uncertain("réponse inconnue")
        raise NoNumber

    @staticmethod
    def bought(data):
        return Bought(str(data["id"]), str(data["phone"]), float(data["price"]), iso_time(data.get("created_at")))

    async def active(self):
        data, _ = await self.ask("user/orders", category="activation", limit=30, order="id", reverse="true")
        if data is None or "Data" not in data:
            raise SiteDown("commandes illisibles")
        return [self.bought(o) for o in data["Data"] or [] if o.get("product") == "instagram"
                and o.get("country") == "usa" and o.get("status") in ("PENDING", "RECEIVED")]

    async def ready(self, act):
        pass

    @staticmethod
    def state(data):
        if not data:
            return "wait", None
        for sms in reversed(data.get("sms") or []):
            found = sms.get("code") or "".join(re.findall(r"\d{3} ?\d{3}", sms.get("text") or "")[:1])
            if found:
                return "code", found
        return ("cancelled" if data.get("status") in ("CANCELED", "TIMEOUT", "BANNED") else "wait"), None

    async def status(self, act):
        return self.state((await self.ask(f"user/check/{act}"))[0])

    async def cancel(self, act):
        return self.state((await self.ask(f"user/cancel/{act}"))[0])

    async def finish(self, act):
        await self.ask(f"user/finish/{act}")


SITES: dict[str, Site] = {}
http: aiohttp.ClientSession = None


async def start_sites():
    """Prépare les sites dont la clé est présente."""
    global http
    http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10))
    makers = {
        "HeroSMS": ("HERO_API_KEY", lambda k: HandlerSite(
            "HeroSMS", "https://hero-sms.com/stubs/handler_api.php", k, "getPrices")),
        # Chez Tiger, getPrices donne un prix conseillé ; getFreePrices donne les vrais prix en stock.
        "Tiger-SMS": ("TIGER_API_KEY", lambda k: HandlerSite(
            "Tiger-SMS", "https://api.tiger-sms.com/stubs/handler_api.php", k, "getFreePrices")),
        "5SIM": ("FIVESIM_API_KEY", FiveSim),
    }
    for name, (var, make) in makers.items():
        if key := env(var):
            SITES[name] = make(key)
            clear_alert(f"cle:{name}")
        else:
            log.warning("%s absent : le bot démarre sans %s", var, name)
            await alert(f"cle:{name}", f"**{name}** : clé absente, le bot tourne sans ce site.", ping=False)


def site_rate(name):
    rows = q("SELECT status FROM nums WHERE site=? AND given=1 AND status NOT IN ('buying','waiting') "
             "ORDER BY id DESC LIMIT 50", name)
    return (100 * sum(r[0] == "code" for r in rows) / len(rows) if rows else 0), len(rows)


def rank(prices, last_failed=None):
    """Ordonne {site: prix} selon les règles de choix."""
    stats = {s: site_rate(s) for s in prices}
    if any(n < 10 for _, n in stats.values()):
        last_use = {s: q("SELECT COALESCE(MAX(id),0) FROM nums WHERE site=?", s)[0][0] for s in prices}
        order = sorted(prices, key=last_use.get)
    else:
        order, left = [], set(prices)
        while left:
            best = max(stats[s][0] for s in left)
            pick = min((s for s in left if best - stats[s][0] < 5), key=lambda s: (prices[s], -stats[s][0]))
            order.append(pick)
            left.remove(pick)
    return sorted(order, key=lambda s: s == last_failed)


def last_failed_site(uid):
    rows = q("SELECT site, status FROM nums WHERE user_id=? AND given=1 ORDER BY id DESC LIMIT 1", uid)
    return rows[0]["site"] if rows and rows[0]["status"] != "code" else None


async def candidates(uid, limit):
    live = [s for s in SITES.values() if not s.paused]
    found = await asyncio.gather(*(s.cheapest() for s in live), return_exceptions=True)
    prices = {}
    for site, price in zip(live, found):
        if isinstance(price, BaseException):
            await site_problem(site, price)
        elif price is not None and price <= limit:
            prices[site.name] = price
    return [(SITES[n], prices[n]) for n in rank(prices, last_failed_site(uid))]


async def site_problem(site, err):
    site.paused_until = time.monotonic() + PAUSE
    kind = getattr(err, "kind", "panne")
    # Le texte d'une erreur réseau peut contenir l'adresse avec la clé : on n'affiche que son type.
    detail = str(err) if isinstance(err, SiteDown) else type(err).__name__
    log.warning("%s mis de côté 5 min : %s (%s)", site.name, kind, detail)
    if kind == "solde":
        await alert(f"solde:{site.name}", f"**{site.name}** : solde insuffisant, plus d'achat possible.")
    elif kind == "cle":
        await alert(f"site:{site.name}", f"**{site.name}** : clé API refusée.")
    else:
        await alert(f"site:{site.name}", f"**{site.name}** : site en panne ({detail}).")


# ───────────────────────── Achat ─────────────────────────

_tasks = set()


def spawn(coro):
    async def run():
        try:
            await coro
        except Exception:
            log.exception("Erreur dans une tâche de fond")
    task = asyncio.create_task(run())
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


async def find_orphan(site, since):
    """Achat fait sur le site mais absent de la base. À appeler avec site.lock."""
    known = {r[0] for r in q("SELECT activation FROM nums WHERE site=?", site.name)}
    unknown = [a for a in await site.active() if a.activation not in known]
    found = [a for a in unknown if a.created and since - 5 <= a.created <= since + 60]
    # Sans heure fiable, le numéro peut venir d'ailleurs (ancien bot, achat manuel) : on n'y touche pas.
    if len(found) > 1 or any(a.created is None for a in unknown):
        await alert(f"doublon:{site.name}", f"**{site.name}** : plusieurs numéros inconnus en cours, "
                                            "vérifie les activations sur le site.")
        return None
    return found[0] if found else None


async def buy(site, sess, limit):
    """Achète sur un site. Renvoie l'id en base, ou None."""
    async with site.lock:
        if site.paused:
            return None
        since = time.time()
        # La ligne existe avant l'appel : un arrêt en plein achat reste rattrapable.
        nid = db.execute("INSERT INTO nums(site,user_id,user_name,status,created) VALUES (?,?,?,'buying',?)",
                         (site.name, sess.uid, sess.name, since)).lastrowid
        try:
            got = await site.buy(limit)
        except NoNumber:
            db.execute("DELETE FROM nums WHERE id=?", (nid,))
            return None
        except SiteDown as err:
            db.execute("DELETE FROM nums WHERE id=?", (nid,))
            await site_problem(site, err)
            return None
        except Uncertain as err:
            await site_problem(site, err)
            try:
                got = await find_orphan(site, since)
            except Exception:
                got = None
            if not got:
                spawn(reconcile(nid, RECHECK))
                return None
        set_num(nid, activation=got.activation, phone=got.phone, price=got.price, status="waiting",
                deadline=time.time() + CODE_WAIT)
    if got.price > limit + 1e-6:
        log.error("%s a facturé %.4f $ au lieu de %.4f $ max : annulation", site.name, got.price, limit)
        set_num(nid, status="cancelling")
        site.paused_until = time.monotonic() + PAUSE
        await alert(f"prix:{site.name}", f"**{site.name}** : numéro vendu {got.price:.4f} $, au-dessus du maximum. "
                                         "Il est annulé.")
        spawn(refund(nid))
        return None
    set_num(nid, given=1)
    clear_alert(f"prix:{site.name}")
    clear_alert(f"doublon:{site.name}")
    return nid


async def reconcile(nid, delay=0):
    """Achat sans réponse : cherche s'il existe vraiment, et l'annule si oui."""
    row = get_num(nid)
    site = SITES.get(row["site"])
    while site and time.time() - row["created"] < CANCEL_GIVE_UP:
        await asyncio.sleep(delay)
        delay = RECHECK
        try:
            async with site.lock:
                got = await find_orphan(site, row["created"])
                if not got:
                    db.execute("DELETE FROM nums WHERE id=?", (nid,))
                    return
                set_num(nid, activation=got.activation, phone=got.phone, price=got.price, status="cancelling")
        except Exception:
            continue
        return await refund(nid)


async def find_number(sess):
    start = time.monotonic()
    while True:
        elapsed = time.monotonic() - start
        limit = price_fallback() if elapsed >= FALLBACK_AFTER else price_normal()
        for site, cheapest in await candidates(sess.uid, limit):
            # Le site peut facturer jusqu'au plafond envoyé : on demande d'abord son prix le plus bas.
            for cap in dict.fromkeys((cheapest, limit)):
                if time.monotonic() - start >= SEARCH_MAX:
                    return None
                if nid := await buy(site, sess, cap):
                    return nid
        if time.monotonic() - start + RETRY >= SEARCH_MAX:
            return None
        await asyncio.sleep(RETRY)


async def got_code(nid, code):
    set_num(nid, status="code", code=code, ended=time.time())
    row = get_num(nid)
    spawn(log_num(nid))
    spawn(finish(row))
    clear_alert(f"va:{row['user_id']}")
    return row


async def finish(row):
    for _ in range(3):
        try:
            return await SITES[row["site"]].finish(row["activation"])
        except Exception:
            await asyncio.sleep(CANCEL_RETRY)


async def wait_code(sess, nid):
    row = get_num(nid)
    site = SITES[row["site"]]
    spawn(log_num(nid))
    await asyncio.gather(sess.show(lambda: view_number(row["phone"], row["deadline"])), site.ready(row["activation"]),
                         return_exceptions=True)
    state = "wait"
    while True:
        try:
            state, code = await site.status(row["activation"])
        except Exception as err:
            log.warning("%s : lecture du code impossible (%s)", site.name, type(err).__name__)
        if state == "code":
            await got_code(nid, code)
            return await sess.show(lambda: view_code(row["phone"], code))
        if state == "cancelled" or time.time() >= row["deadline"]:
            break
        await asyncio.sleep(min(POLL, max(0, row["deadline"] - time.time())))
    set_num(nid, status="refunded" if state == "cancelled" else "cancelling", ended=time.time())
    spawn(log_num(nid))
    spawn(check_suspect(row["user_id"]))
    if state != "cancelled":
        spawn(refund(nid, sess))
    await sess.show(view_no_code)


async def refund(nid, sess=None):
    """Annule jusqu'au remboursement, sans perdre un code arrivé entre-temps."""
    row = get_num(nid)
    site = SITES.get(row["site"])
    began = time.time()
    while site and time.time() - row["created"] < CANCEL_GIVE_UP:
        try:
            state, code = await site.status(row["activation"])
            if state == "wait":
                state, code = await site.cancel(row["activation"])
            if state == "code":
                await got_code(nid, code)
                if sess:
                    await sess.send(view_late_code(row["phone"], code))
                return
            if state == "cancelled":
                set_num(nid, status="refunded")
                return await log_num(nid)
        except Exception as err:
            log.warning("%s : annulation à refaire (%s)", site.name, type(err).__name__)
        await asyncio.sleep(CANCEL_RETRY if time.time() - began < 300 else CANCEL_RETRY * 6)
    if site:
        set_num(nid, status="verify")
        await log_num(nid)
        await alert(f"rembours:{nid}", f"**{row['site']}** : remboursement du {row['phone']} non confirmé, à vérifier.")


# ───────────────────────── Parcours du VA ─────────────────────────

class Screen:
    """Un message éphémère, modifiable tant que son jeton Discord est valide."""

    def __init__(self, token, expires, mid=None):
        self.token, self.expires, self.mid = token, expires, mid

    async def _call(self, method, *args, **kw):
        if time.time() >= self.expires:
            return
        # Même objet que interaction.followup, mais utilisable aussi après un redémarrage.
        hook = discord.Webhook.from_state({"id": bot.application_id, "type": 3, "token": self.token}, bot._connection)
        try:
            return await getattr(hook, method)(*args, **kw)
        except (discord.HTTPException, aiohttp.ClientError, asyncio.TimeoutError) as err:
            log.warning("Message du VA non mis à jour (%s)", type(err).__name__)

    async def edit(self, view):
        msg = await self._call("edit_message", "@original", view=view)
        self.mid = msg.id if msg else self.mid

    async def send(self, view):
        return await self._call("send", view=view, ephemeral=True, wait=True)


class Session:
    """Un VA avec une recherche ou un numéro en attente."""

    def __init__(self, uid, name):
        self.uid, self.name = uid, name
        self.screens = []
        self.state = None  # rien à afficher tant que le numéro n'est pas là
        self.nid = None

    def add(self, screen):
        self.screens = [s for s in self.screens if s.mid is None or s.mid != screen.mid] + [screen]
        if self.nid:
            self.save_token()

    def save_token(self):
        if self.screens:
            set_num(self.nid, token=self.screens[-1].token, token_exp=self.screens[-1].expires)

    async def show(self, state):
        self.state = state
        await asyncio.gather(*(s.edit(state()) for s in self.screens))

    async def send(self, view):
        for screen in reversed(self.screens):
            if await screen.send(view):
                return


sessions: dict[int, Session] = {}


async def click(inter):
    uid = inter.user.id
    sess = sessions.get(uid)
    new = sess is None
    if new:  # réservé avant le premier await : un double clic retombe sur cette session
        sess = sessions[uid] = Session(uid, inter.user.display_name)
    mine = inter.message.flags.ephemeral
    try:
        try:
            await (inter.response.defer() if mine else inter.response.defer(ephemeral=True, thinking=True))
        except discord.HTTPException:
            return  # Discord n'a pas pris le clic : surtout ne rien acheter
        screen = Screen(inter.token, time.time() + TOKEN_LIFE, inter.message.id if mine else None)
        sess.add(screen)
        if not new:
            return await screen.edit(sess.state()) if sess.state else None
        await run_session(sess)
    except Exception:
        log.exception("Erreur pendant la demande d'un VA")
        await sess.show(view_none)
    finally:
        if new:
            sessions.pop(uid, None)


async def run_session(sess):
    search = asyncio.ensure_future(find_number(sess))
    if not (await asyncio.wait({search}, timeout=SLOW))[0]:
        await sess.show(view_wait)
    sess.nid = await search
    if not sess.nid:
        return await sess.show(view_none)
    sess.save_token()
    await wait_code(sess, sess.nid)


async def resume():
    """Après un redémarrage : reprend les numéros en cours."""
    for row in q("SELECT * FROM nums WHERE status IN ('buying','waiting','cancelling')"):
        if row["site"] not in SITES:
            log.error("Numéro en cours sur %s, mais sa clé manque", row["site"])
            continue
        sess = Session(row["user_id"], row["user_name"])
        sess.nid = row["id"]
        if row["token"]:
            sess.screens = [Screen(row["token"], row["token_exp"])]
        if row["status"] == "buying":
            spawn(reconcile(row["id"]))
        elif row["status"] == "cancelling":
            spawn(refund(row["id"], sess))
        else:
            sessions[sess.uid] = sess
            spawn(resume_wait(sess))


async def resume_wait(sess):
    try:
        await wait_code(sess, sess.nid)
    finally:
        sessions.pop(sess.uid, None)


# ───────────────────────── Affichage ─────────────────────────

emojis: dict[str, discord.Emoji] = {}


def e(name):
    return f"{emojis[name]} " if name in emojis else ""


class NumberButton(ui.DynamicItem[ui.Button], template=r"prime:numero"):
    """Un seul identifiant pour tous les boutons : ils marchent encore après un redémarrage."""

    def __init__(self, label):
        super().__init__(ui.Button(label=label, style=discord.ButtonStyle.danger, custom_id="prime:numero",
                                   emoji=emojis.get("prime_telephone")))

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(item.label)

    async def callback(self, inter):
        await click(inter)


def card(*parts, button=None, image=None):
    """Cadre rouge PRIME. None = ligne de séparation."""
    box = ui.Container(accent_colour=RED)
    if image:
        box.add_item(ui.MediaGallery(discord.MediaGalleryItem(image)))
    for part in parts:
        box.add_item(ui.Separator() if part is None else ui.TextDisplay(part))
    if button:
        box.add_item(ui.ActionRow(NumberButton(button)))
    return ui.LayoutView(timeout=None).add_item(box)


def view_panel(image):
    steps = ["Appuie sur **le bouton**", "Entre le numéro sur **Instagram**", "Reçois **ton code** ici"]
    return card(
        f"## {e('prime_telephone')}PRENDS TON NUMÉRO",
        "\n".join(f"{e(name) or f'**{i}.** '}{s}" for i, (name, s) in
                  enumerate(zip(("prime_un", "prime_deux", "prime_trois"), steps), 1)),
        None,
        f"{e('prime_cadenas')}**Toi seul vois ton numéro et ton code.**",
        button="OBTENIR MON NUMÉRO", image=image)


AGAIN = "PRENDRE UN AUTRE NUMÉRO"


def view_wait():
    """Seulement si aucun numéro n'est libre tout de suite."""
    return card(f"## {e('prime_chrono')}RESTE LÀ, ÇA ARRIVE",
                "**Aucun numéro libre à cette seconde.**\n**Dès qu'il y en a un, il s'affiche ici tout seul.**")


def view_none():
    return card(f"## {e('prime_attention')}PLUS DE NUMÉRO POUR L'INSTANT",
                "**Réessaie dans quelques minutes.**", button="RÉESSAYER")


def view_number(phone, deadline):
    return card(f"## {e('prime_telephone')}VOICI TON NUMÉRO", f"# `{phone}`",
                f"{e('prime_un') or '**1.** '}**Appuie dessus pour le copier**\n"
                f"{e('prime_deux') or '**2.** '}**Colle-le sur Instagram**\n"
                f"{e('prime_trois') or '**3.** '}**Ton code arrive ici**", None,
                f"{e('prime_chrono')}**Temps restant : <t:{int(deadline)}:R>**")


def view_code(phone, code):
    return card(f"## {e('prime_valide')}TON CODE EST LÀ !", f"# `{code}`",
                f"{e('prime_eclair')}**Appuie dessus pour le copier**", None,
                f"{e('prime_telephone')}**Numéro :** `{phone}`", button=AGAIN)


def view_late_code(phone, code):
    return card(f"## {e('prime_valide')}TON CODE EST ENFIN LÀ !", f"# `{code}`",
                f"{e('prime_eclair')}**Appuie dessus pour le copier**", None,
                f"{e('prime_telephone')}**Pour le numéro :** `{phone}`")


def view_no_code():
    return card(f"## {e('prime_eclair')}PAS DE CODE ? C'EST NORMAL !",
                f"{e('prime_coeur')}**Ça arrive très souvent, t'inquiète pas.**\n"
                f"{e('prime_fusee')}**Prends un autre numéro et c'est bon !**", button=AGAIN)


# ───────────────────────── Salon Log, alertes, résumé ─────────────────────────

NO_PING = discord.AllowedMentions.none()
RESULTS = {"waiting": "En attente", "code": "Code reçu", "cancelling": "Pas de code, remboursement en cours",
           "refunded": "Pas de code, remboursé", "verify": "Pas de code, remboursement à vérifier"}
_log_locks: dict[int, asyncio.Lock] = {}


async def log_channel():
    return bot.get_channel(LOG_CHANNEL_ID) or await bot.fetch_channel(LOG_CHANNEL_ID)


async def post(view, mentions=NO_PING):
    if not LOG_CHANNEL_ID:
        return
    try:
        return await (await log_channel()).send(view=view, allowed_mentions=mentions)
    except (discord.DiscordException, aiohttp.ClientError) as err:
        log.error("Salon Log inaccessible (%s) : vérifie LOG_CHANNEL_ID et les permissions du bot", type(err).__name__)


def va_stats(n):
    """Ce que ce VA a pris, jusqu'à ce numéro compris."""
    midnight = dt.datetime.fromtimestamp(n["created"], PARIS).replace(hour=0, minute=0, second=0, microsecond=0)
    lines = []
    for icon, label, since in (("prime_calendrier", "Aujourd'hui", midnight.timestamp()), ("prime_courbe", "En tout", 0)):
        taken, codes, spent = q(
            "SELECT COUNT(*), COALESCE(SUM(status='code'),0), COALESCE(SUM(CASE WHEN status='code' THEN price END),0) "
            "FROM nums WHERE user_id=? AND given=1 AND id<=? AND created>=?", n["user_id"], n["id"], since)[0]
        lines.append(f"{e(icon)}**{label} : {taken} pris, {codes} code{'s' if codes > 1 else ''}, {spent:.2f} $**")
    return "\n".join(lines)


async def log_num(nid):
    async with _log_locks.setdefault(nid, asyncio.Lock()):
        n = get_num(nid)
        icon = {"code": "prime_coeur", "waiting": "prime_telephone"}.get(n["status"], "prime_attention")
        waited = f"{int(n['ended'] - n['created'])} s" if n["ended"] else "en cours"
        view = card(f"### {e(icon)}{RESULTS[n['status']]}",
                    f"**VA** : <@{n['user_id']}> ({discord.utils.escape_markdown(n['user_name'])})\n"
                    f"**Numéro** : `{n['phone']}`\n**Code** : {'`' + n['code'] + '`' if n['code'] else 'aucun'}\n"
                    f"**Site** : {n['site']}\n**Prix** : {n['price']:.4g} $\n"
                    f"**Heure** : <t:{int(n['created'])}:f>\n**Attente** : {waited}",
                    None, va_stats(n))
        if n["log_msg"]:
            try:
                msg = (await log_channel()).get_partial_message(n["log_msg"])
                await msg.edit(view=view, allowed_mentions=NO_PING)
            except discord.HTTPException as err:
                log.error("Message de log non mis à jour (%s)", err.status)
        elif msg := await post(view):
            set_num(nid, log_msg=msg.id)
    if n["status"] in ("code", "refunded", "verify"):
        _log_locks.pop(nid, None)


async def alert(key, text, ping=True):
    """Une seule alerte par problème, jusqu'à clear_alert."""
    if kv_get("alerte:" + key):
        return
    kv_set("alerte:" + key, int(time.time()))
    who = " ".join(f"<@{u}>" for u in ALERT_USER_IDS) if ping else ""
    await post(card(f"### {e('prime_attention')}Alerte", text, *([who] if who else [])),
               discord.AllowedMentions(users=[discord.Object(u) for u in ALERT_USER_IDS]))


def clear_alert(key):
    db.execute("DELETE FROM kv WHERE key=?", ("alerte:" + key,))


async def check_suspect(uid):
    rows = q("SELECT status FROM nums WHERE user_id=? AND given=1 ORDER BY id DESC LIMIT 5", uid)
    if len(rows) == 5 and all(r[0] in ("cancelling", "refunded", "verify") for r in rows):
        await alert(f"va:{uid}", f"VA suspect : <@{uid}> a pris 5 numéros de suite sans code.")


async def check_site(site):
    """Renvoie le solde, ou None si le site ne répond pas."""
    try:
        price = await site.cheapest()
        balance = await site.balance()
    except Exception as err:
        await site_problem(site, err)
        return None
    log.info("%s : solde %.2f $, numéro le moins cher %s", site.name, balance, f"{price:.4f} $" if price else "aucun")
    clear_alert(f"site:{site.name}")
    if balance < LOW_BALANCE:
        await alert(f"solde:{site.name}", f"**{site.name}** : solde bas, il reste {balance:.2f} $.")
    else:
        clear_alert(f"solde:{site.name}")
    return balance


@tasks.loop(minutes=10)
async def watch_sites():
    await asyncio.gather(*(check_site(s) for s in SITES.values()))


def pct(part, total):
    return f"{100 * part / total:.0f} %" if total else "0 %"


def spent_since(moment):
    return q("SELECT COALESCE(SUM(price),0) FROM nums WHERE status='code' AND created>=?", moment.timestamp())[0][0]


def build_summary(balances, now):
    since = (now - dt.timedelta(hours=24)).timestamp()
    agg = ("COUNT(*) n, SUM(status='code') ok, SUM(CASE WHEN status='code' THEN price ELSE 0 END) spent, "
           "AVG(price) avg FROM nums WHERE given=1 AND created>=?")
    total = q(f"SELECT {agg}", since)[0]
    vas = q(f"SELECT user_id, {agg} GROUP BY user_id ORDER BY ok DESC, n DESC", since)
    sites = q(f"SELECT site, {agg} GROUP BY site ORDER BY 1.0*SUM(status='code')/COUNT(*) DESC, avg", since)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    ranking = [f"**{i}.** <@{v['user_id']}> : {v['n']} pris, {v['ok']} codes, {v['spent']:.2f} $"
               for i, v in enumerate(vas[:25], 1)]
    if len(vas) > 25:
        ranking.append(f"et {len(vas) - 25} autres VA")
    rates = [f"{'**MEILLEUR** ' if i == 0 and s['ok'] else ''}**{s['site']}** : {pct(s['ok'], s['n'])}, "
             f"prix moyen {s['avg']:.4f} $" for i, s in enumerate(sites)]
    money = [f"{n} : " + (f"{b:.2f} $" if b is not None else "indisponible") for n, b in balances.items()]
    return card(
        f"## {e('prime_calendrier')}Résumé des dernières 24 h",
        f"**Numéros pris** : {total['n']}\n**Codes reçus** : {total['ok'] or 0}\n"
        f"**Taux de réussite** : {pct(total['ok'] or 0, total['n'])}",
        None, f"### {e('prime_cible')}Classement des VA\n" + ("\n".join(ranking) or "Aucun numéro pris."),
        None, f"### {e('prime_courbe')}Sites\n" + ("\n".join(rates) or "Aucun numéro pris."),
        None, f"### {e('prime_courbe')}Dépenses\nAujourd'hui : {spent_since(midnight):.2f} $\n"
              f"Cette semaine : {spent_since(midnight - dt.timedelta(days=now.weekday())):.2f} $\n"
              f"Ce mois : {spent_since(midnight.replace(day=1)):.2f} $",
        None, "### Soldes\n" + ("\n".join(money) or "Aucun site actif."))


@tasks.loop(time=dt.time(20, 0, tzinfo=PARIS))
async def daily_summary():
    balances = dict(zip(SITES, await asyncio.gather(*(check_site(s) for s in SITES.values()))))
    await post(build_summary(balances, dt.datetime.now(PARIS)))


# ───────────────────────── Bot et commandes ─────────────────────────

class Bot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix=commands.when_mentioned, intents=discord.Intents.default(),
                         allowed_mentions=NO_PING)

    async def setup_hook(self):
        self.add_dynamic_items(NumberButton)
        await self.prepare_guild()
        await start_sites()
        await resume()
        watch_sites.start()
        daily_summary.start()

    async def prepare_guild(self):
        guild = discord.Object(GUILD_ID)
        try:
            for emo in (await self.fetch_guild(GUILD_ID)).emojis:
                emojis[emo.name] = emo
            log.info("Emojis du serveur : %s", ", ".join(sorted(emojis)))
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        except discord.HTTPException as err:
            log.error("Serveur %s inaccessible (%s) : le bot est-il invité ?", GUILD_ID, err.status)

    async def on_ready(self):
        log.info("Connecté : %s", self.user)
        log.info("Prix maximum : %.4f $, secours : %.4f $", price_normal(), price_fallback())
        if guild := self.get_guild(GUILD_ID):
            self.show_log_channels(guild)
            await auto_panel()
        else:
            perms = discord.Permissions(view_channel=True, send_messages=True, attach_files=True, read_message_history=True)
            log.warning("Pas encore sur le serveur. Invitation : %s", discord.utils.oauth_url(
                self.application_id, permissions=perms, guild=discord.Object(GUILD_ID)))

    @staticmethod
    def show_log_channels(guild):
        if not LOG_CHANNEL_ID:
            found = [f"{c.name} = {c.id} ({'PUBLIC' if c.permissions_for(guild.default_role).view_channel else 'privé'})"
                     for c in guild.text_channels if "log" in c.name.lower()]
            log.warning("LOG_CHANNEL_ID absent. Salons possibles : %s", ", ".join(found) or "aucun")

    async def on_guild_join(self, guild):
        if guild.id == GUILD_ID:
            await self.prepare_guild()
            self.show_log_channels(guild)

    async def on_guild_emojis_update(self, guild, before, after):
        if guild.id == GUILD_ID:
            emojis.clear()
            emojis.update({emo.name: emo for emo in after})


bot = Bot()


async def publish_panel(channel):
    files = [discord.File(BANNER)] if BANNER.exists() else []
    await channel.send(view=view_panel(f"attachment://{BANNER.name}" if files else None), files=files)
    return bool(files)


async def auto_panel():
    key = f"panneau:{PANEL_CHANNEL_ID}"
    if not PANEL_CHANNEL_ID or kv_get(key):
        return
    try:
        await publish_panel(bot.get_channel(PANEL_CHANNEL_ID) or await bot.fetch_channel(PANEL_CHANNEL_ID))
    except (discord.DiscordException, aiohttp.ClientError) as err:
        return log.error("Panneau non publié : %s", err)
    kv_set(key, int(time.time()))
    log.info("Panneau publié dans le salon %s", PANEL_CHANNEL_ID)


@bot.tree.command(name="installer", description="Publie le visuel et le bouton dans ce salon")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.checks.has_permissions(administrator=True)
async def installer(inter: discord.Interaction):
    await inter.response.defer(ephemeral=True)
    banner = await publish_panel(inter.channel)
    await inter.followup.send(view=card("Panneau publié." if banner else "Panneau publié, mais le visuel est absent."))


def parse_price(text):
    value = float(text.replace("$", "").replace(",", ".").strip())
    if not 0 < value < float("inf"):
        raise ValueError
    return value


@bot.tree.command(name="prix", description="Affiche ou change le prix normal et le prix de secours")
@app_commands.describe(normal="Nouveau prix normal en dollars, ex : 0,05",
                       secours="Nouveau prix de secours en dollars, ex : 0,15")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.checks.has_permissions(administrator=True)
async def prix(inter: discord.Interaction, normal: str = None, secours: str = None):
    try:
        new = {k: parse_price(v) for k, v in (("prix_normal", normal), ("prix_secours", secours)) if v}
    except ValueError:
        return await inter.response.send_message(view=card("Prix non compris. Exemple : 0,05"), ephemeral=True)
    for key, value in new.items():
        kv_set(key, value)
    await inter.response.send_message(ephemeral=True, view=card(
        f"## {e('prime_courbe')}Prix maximum", f"**Prix normal** : {price_normal():.4f} $\n"
                                               f"**Prix de secours** : {price_fallback():.4f} $"))


@bot.tree.error
async def on_command_error(inter, err):
    if isinstance(err, app_commands.MissingPermissions):
        text = "Commande réservée aux administrateurs."
    else:
        log.error("Erreur de commande", exc_info=err)
        text = "La commande a échoué. Vérifie que le bot peut écrire et joindre des fichiers dans ce salon."
    send = inter.followup.send if inter.response.is_done() else inter.response.send_message
    await send(view=card(text), ephemeral=True)


async def main():
    if not env("DISCORD_TOKEN") or not GUILD_ID:
        raise SystemExit("Il manque DISCORD_TOKEN ou GUILD_ID")
    if not env("DB_PATH"):
        log.warning("DB_PATH absent : les données seront effacées au prochain déploiement")
    open_db(DB_PATH)
    async with bot:
        await bot.start(env("DISCORD_TOKEN"))


if __name__ == "__main__":
    asyncio.run(main())
