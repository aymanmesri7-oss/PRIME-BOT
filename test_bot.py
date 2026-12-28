"""Tests avec de faux sites : aucun achat réel. Lancer : python -m unittest"""

import asyncio
import datetime as dt
import os
import tempfile
import time
import unittest
from types import SimpleNamespace as NS

from aiohttp import ClientSession, ClientTimeout, web

import bot as b

VA = 42


class FakeSite(b.Site):
    def __init__(self, name, price=0.05, code=None, code_after=1):
        super().__init__("cle")
        self.name, self.price, self.code, self.code_after = name, price, code, code_after
        self.stock = True
        self.down = self.timeout = False
        self.refuse_cancel = 0
        self.bought, self.limits, self.cancelled, self.finished, self.reads = [], [], [], [], {}
        self.hidden = []

    async def balance(self):
        return 10.0

    async def cheapest(self):
        if self.down:
            raise b.SiteDown("ne répond pas")
        return self.price if self.stock else None

    async def buy(self, limit):
        await asyncio.sleep(0.01)
        self.limits.append(limit)
        if not self.stock or self.price > limit:
            raise b.NoNumber
        got = b.Bought(f"{self.name}-{len(self.bought) + 1}", "+12025550100", self.price, time.time())
        self.bought.append(got.activation)
        if self.timeout:
            self.hidden.append(got)
            raise b.Uncertain
        return got

    async def active(self):
        return self.hidden

    async def ready(self, act):
        pass

    async def status(self, act):
        if act in self.cancelled:
            return "cancelled", None
        self.reads[act] = self.reads.get(act, 0) + 1
        return ("code", self.code) if self.code and self.reads[act] >= self.code_after else ("wait", None)

    async def cancel(self, act):
        if self.refuse_cancel:
            self.refuse_cancel -= 1
            return "wait", None
        self.cancelled.append(act)
        return "cancelled", None

    async def finish(self, act):
        self.finished.append(act)


def text_of(view):
    out = []
    for item in view.walk_children():
        out.append(getattr(item, "content", None) or getattr(getattr(item, "item", item), "label", None) or "")
    return "\n".join(out)


class FakeScreen(b.Screen):
    edits, sent = [], []

    async def _call(self, method, *args, view, **kw):
        if time.time() < self.expires:
            (self.edits if method == "edit_message" else self.sent).append(text_of(view))
            return NS(id=1)


def fake_click(uid=VA, ephemeral=False):
    async def defer(**kw):
        await asyncio.sleep(0)
    return NS(user=NS(id=uid, display_name=f"VA{uid}"), token="t", response=NS(defer=defer),
              message=NS(id=7, flags=NS(ephemeral=ephemeral)))


class Tests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.dir = tempfile.TemporaryDirectory()
        b.open_db(os.path.join(self.dir.name, "test.db"))
        b.CODE_WAIT, b.POLL, b.RETRY, b.FALLBACK_AFTER, b.SEARCH_MAX = 0.1, 0.01, 0.02, 0.1, 0.4
        b.CANCEL_RETRY, b.RECHECK, b.SLOW = 0.01, 0.02, 0.05
        b.sessions.clear()
        b.SITES.clear()
        FakeScreen.edits, FakeScreen.sent = [], []
        self.real_screen, b.Screen = b.Screen, FakeScreen
        self.posts = []

        async def post(view, mentions=None):
            self.posts.append(text_of(view))
        self.real_post, b.post = b.post, post

    async def asyncTearDown(self):
        await self.settle()
        b.Screen, b.post = self.real_screen, self.real_post
        b.db.close()
        self.dir.cleanup()

    def sites(self, *sites):
        b.SITES.update({s.name: s for s in sites})
        return sites if len(sites) > 1 else sites[0]

    async def settle(self):
        while b._tasks:
            await asyncio.gather(*b._tasks)

    def history(self, site, codes, total, uid=1, price=0.05):
        for i in range(total):
            b.db.execute("INSERT INTO nums(site,activation,user_id,user_name,status,created,price,given,phone) "
                         "VALUES (?,?,?,'x',?,?,?,1,'+1')",
                         (site, f"h{site}{uid}{i}", uid, "code" if i < codes else "refunded", time.time(), price))

    def last(self):
        return b.q("SELECT * FROM nums ORDER BY id DESC LIMIT 1")[0]

    async def test_code_recu(self):
        s = self.sites(FakeSite("A", code="123456", code_after=3))
        await b.click(fake_click())
        await self.settle()
        self.assertEqual((self.last()["status"], self.last()["code"]), ("code", "123456"))
        self.assertTrue(any("+12025550100" in x for x in FakeScreen.edits))
        self.assertIn("# `123456`", FakeScreen.edits[-1])
        self.assertIn(b.AGAIN, FakeScreen.edits[-1])
        self.assertIn("VOICI TON NUMÉRO", FakeScreen.edits[0])  # le numéro s'affiche directement
        self.assertIn("**Aujourd'hui : 1 pris, 1 code, 0.05 $**", self.posts[-1])
        self.assertEqual((s.finished, s.cancelled), (["A-1"], []))
        self.assertFalse(any("0.05" in x or "**Site**" in x for x in FakeScreen.edits))

    async def test_pas_de_code_puis_nouveau_clic(self):
        a, c = self.sites(FakeSite("A"), FakeSite("B", code="999"))
        await b.click(fake_click())
        await self.settle()
        self.assertIn("Ça arrive très souvent", FakeScreen.edits[-1])
        self.assertIn(b.AGAIN, FakeScreen.edits[-1])
        self.assertEqual((len(a.bought) + len(c.bought), a.cancelled), (1, ["A-1"]))
        self.assertEqual(self.last()["status"], "refunded")
        await b.click(fake_click(ephemeral=True))
        self.assertEqual((len(a.bought), len(c.bought)), (1, 1))
        self.assertIn("999", FakeScreen.edits[-1])

    async def test_double_clic(self):
        s = self.sites(FakeSite("A"))
        await asyncio.gather(*(b.click(fake_click()) for _ in range(5)))
        self.assertEqual(len(s.bought), 1)

    async def test_compteur_du_va_dans_les_logs(self):
        self.history("A", 2, 3, uid=VA)
        self.history("A", 5, 5, uid=7)  # un autre VA ne compte pas
        b.db.execute("UPDATE nums SET created=created-3*86400 WHERE activation=?", (f"hA{VA}0",))
        row = b.q("SELECT * FROM nums WHERE activation=?", f"hA{VA}2")[0]
        self.assertIn("Aujourd'hui : 2 pris, 1 code, 0.05 $", b.va_stats(row))
        self.assertIn("En tout : 3 pris, 2 codes, 0.10 $", b.va_stats(row))

    async def test_plusieurs_va_en_parallele(self):
        s = self.sites(FakeSite("A", code="1"))
        start = time.monotonic()
        await asyncio.gather(*(b.click(fake_click(uid)) for uid in range(10)))
        self.assertEqual(len(s.bought), 10)
        self.assertLess(time.monotonic() - start, 1)

    async def test_clic_non_pris_par_discord(self):
        s = self.sites(FakeSite("A"))
        inter = fake_click()

        async def defer(**kw):
            raise b.discord.HTTPException(NS(status=404, reason=""), "x")
        inter.response.defer = defer
        await b.click(inter)
        self.assertEqual((s.bought, b.sessions), ([], {}))

    async def test_choix_du_site(self):
        self.history("A", 40, 50)
        self.history("B", 38, 50)
        self.history("C", 20, 50)
        self.assertEqual(b.rank({"A": 0.09, "B": 0.05, "C": 0.01}), ["B", "A", "C"])  # 4 points : le moins cher
        self.assertEqual(b.rank({"A": 0.09, "B": 0.05, "C": 0.01}, "B"), ["A", "C", "B"])  # échec récent sur B
        self.history("D", 5, 9)
        self.assertEqual(b.rank({"A": 0.09, "D": 0.09})[0], "A")  # D vient de servir : à tour de rôle
        self.history("A", 0, 1, uid=2)
        self.assertEqual(b.rank({"A": 0.09, "D": 0.09})[0], "D")

    async def test_ecart_de_5_points(self):
        self.history("A", 40, 50)
        self.history("B", 37, 50)
        self.assertEqual(b.rank({"A": 0.09, "B": 0.01}), ["A", "B"])

    async def test_prix_maximum(self):
        b.kv_set("prix_normal", 0.1016)
        cher, ok = self.sites(FakeSite("A", price=0.2), FakeSite("B", price=0.1, code="1"))
        await b.click(fake_click())
        self.assertEqual((cher.bought, ok.bought, ok.limits), ([], ["B-1"], [ok.price]))

    async def test_jamais_au_dessus_de_5_centimes(self):
        """Sans changement par /prix, un numéro à 0,053 $ n'est jamais acheté, même après 1 min."""
        s = self.sites(FakeSite("A", price=0.053))
        self.assertIsNone(await b.find_number(b.Session(VA, "x")))
        self.assertEqual((s.bought, s.limits), ([], []))
        s.price = 0.05
        self.assertIsNotNone(await b.find_number(b.Session(VA, "x")))
        self.assertEqual(s.limits, [0.05])

    async def test_prix_le_plus_bas_d_abord(self):
        """0,05 $ demandé en premier ; le plafond ne sert que si ce prix n'est plus en stock."""
        b.kv_set("prix_normal", 0.1016)
        s = self.sites(FakeSite("A", price=0.05))
        self.assertEqual((await b.find_number(b.Session(VA, "x")) is not None, s.limits), (True, [0.05]))
        s.price, s.limits = 0.07, []

        async def stale():
            return 0.05
        s.cheapest = stale
        self.assertEqual((await b.find_number(b.Session(VA, "x")) is not None, s.limits), (True, [0.05, 0.1016]))

    async def test_site_qui_facture_trop_cher(self):
        s = self.sites(FakeSite("A", code=None))

        async def buy(limit):
            s.bought.append("A-1")
            return b.Bought("A-1", "+1", 0.5)
        s.buy = buy
        await b.click(fake_click())
        await self.settle()
        self.assertEqual((s.bought, s.cancelled, self.last()["status"]), (["A-1"], ["A-1"], "refunded"))

    async def test_aucun_numero_puis_prix_de_secours(self):
        s = self.sites(FakeSite("A", price=0.15, code="1"))
        b.kv_set("prix_secours", 0.16)
        start = time.monotonic()
        await b.click(fake_click())
        self.assertGreaterEqual(time.monotonic() - start, b.FALLBACK_AFTER)
        self.assertEqual(s.limits, [s.price])
        self.assertIn("RESTE LÀ", FakeScreen.edits[0])  # seulement quand le stock est vide

    async def test_recherche_arretee(self):
        s = self.sites(FakeSite("A", price=0.15))
        await b.click(fake_click())
        self.assertEqual((s.bought, b.price_fallback()), ([], 0.05))
        self.assertIn("RÉESSAYER", FakeScreen.edits[-1])
        self.assertEqual(b.sessions, {})

    async def test_achat_echoue_site_suivant(self):
        a, c = self.sites(FakeSite("A"), FakeSite("B", code="1"))

        async def buy(limit):
            raise b.NoNumber
        a.buy = buy
        await b.click(fake_click())
        self.assertEqual(c.bought, ["B-1"])
        self.assertEqual(len(b.q("SELECT * FROM nums")), 1)

    async def test_annulation_refusee_puis_acceptee(self):
        s = self.sites(FakeSite("A"))
        s.refuse_cancel = 3
        await b.click(fake_click())
        self.assertEqual((self.last()["status"], b.sessions), ("cancelling", {}))  # le VA est déjà libre
        await self.settle()
        self.assertEqual((s.cancelled, self.last()["status"]), (["A-1"], "refunded"))

    async def test_code_en_retard(self):
        s = self.sites(FakeSite("A"))
        s.refuse_cancel = 10 ** 6
        await b.click(fake_click())
        s.code = "777"
        await self.settle()
        self.assertEqual((self.last()["status"], self.last()["code"], s.cancelled), ("code", "777", []))
        self.assertIn("777", FakeScreen.sent[-1])
        self.assertIn("+12025550100", FakeScreen.sent[-1])

    async def test_site_en_panne(self):
        a, c = self.sites(FakeSite("A"), FakeSite("B", code="1"))
        a.down = True
        await b.click(fake_click())
        await b.click(fake_click())
        await self.settle()
        self.assertTrue(a.paused)
        self.assertEqual(len(c.bought), 2)
        self.assertEqual(sum("en panne" in p for p in self.posts), 1)
        a.paused_until, a.down = 0, False
        await b.check_site(a)
        a.down = True
        await b.check_site(a)
        self.assertEqual(sum("en panne" in p for p in self.posts), 2)  # réglé puis de nouveau en panne

    async def test_achat_sans_reponse_retrouve(self):
        a, c = self.sites(FakeSite("A", code="55"), FakeSite("B"))
        a.timeout = True
        await b.click(fake_click())
        self.assertEqual((a.bought, c.bought, self.last()["code"]), (["A-1"], [], "55"))

    async def test_achat_sans_reponse_introuvable_puis_rembourse(self):
        a, c = self.sites(FakeSite("A"), FakeSite("B", code="1"))
        a.timeout = True

        async def active():
            raise b.SiteDown("ne répond pas")
        a.active, real = active, a.active
        await b.click(fake_click())
        self.assertEqual(c.bought, ["B-1"])
        a.active = real
        await self.settle()
        self.assertEqual(a.cancelled, ["A-1"])

    async def test_redemarrage(self):
        s = self.sites(FakeSite("A", code="321"))
        for act, status, token, left in (("1", "waiting", "t", 5), ("2", "cancelling", None, -50)):
            b.db.execute("INSERT INTO nums(site,activation,phone,price,user_id,user_name,status,created,deadline,given,"
                         "token,token_exp) VALUES ('A',?,'+1',0.05,?,'x',?,?,?,1,?,?)",
                         (act, int(act), status, time.time(), time.time() + left, token, time.time() + 60))
        await b.resume()
        self.assertIn(1, b.sessions)  # pas de second achat pendant la reprise
        await b.click(fake_click(uid=1))
        await self.settle()
        self.assertEqual([r["status"] for r in b.q("SELECT status FROM nums")], ["code", "code"])
        self.assertEqual((s.bought, b.sessions), ([], {}))
        self.assertIn("321", FakeScreen.edits[-1])

    async def test_redemarrage_sans_code(self):
        s = self.sites(FakeSite("A"))
        b.db.execute("INSERT INTO nums(site,activation,phone,price,user_id,user_name,status,created,deadline,given) "
                     "VALUES ('A','1','+1',0.05,1,'x','waiting',?,?,1)", (time.time() - 100, time.time() - 10))
        await b.resume()
        await self.settle()
        self.assertEqual((s.cancelled, self.last()["status"]), (["1"], "refunded"))

    async def test_va_suspect(self):
        self.sites(FakeSite("A"))
        for _ in range(6):
            await b.click(fake_click())
        await self.settle()
        self.assertEqual(sum("suspect" in p for p in self.posts), 1)

    async def test_resume_du_jour(self):
        self.history("A", 3, 4, uid=1, price=0.1)
        self.history("B", 0, 2, uid=2, price=0.08)
        text = text_of(b.build_summary({"A": 5.0, "B": None}, dt.datetime.now(b.PARIS) + dt.timedelta(seconds=1)))
        for part in ("**Numéros pris** : 6", "**Codes reçus** : 3", "50 %", "<@1> : 4 pris, 3 codes, 0.30 $",
                     "**MEILLEUR** **A** : 75 %", "B : indisponible"):
            self.assertIn(part, text)

    async def test_panneau_publie_une_seule_fois(self):
        sent, fail = [], True

        async def send(**kw):
            if fail:
                raise b.discord.DiscordException("refus")
            sent.append(kw)
        old = b.PANEL_CHANNEL_ID, b.bot.get_channel
        b.PANEL_CHANNEL_ID, b.bot.get_channel = 5, lambda _id: NS(send=send)
        try:
            await b.auto_panel()  # échec : sera retenté au prochain démarrage
            fail = False
            await b.auto_panel()
            await b.auto_panel()
        finally:
            b.PANEL_CHANNEL_ID, b.bot.get_channel = old
        self.assertEqual(len(sent), 1)
        self.assertEqual(len(sent[0]["files"]), 1)

    async def test_prix_saisi(self):
        self.assertEqual(b.parse_price("0,15 $"), 0.15)
        for bad in ("0", "-1", "abc", "inf", "nan"):
            self.assertRaises(ValueError, b.parse_price, bad)

    async def test_bouton_apres_redemarrage(self):
        """Un ancien message, relu depuis Discord, déclenche toujours le bouton."""
        from discord.ui.view import ViewStore
        clicks = []

        async def click(inter):
            clicks.append(inter)
        real, b.click = b.click, click
        try:
            store = ViewStore(b.bot._connection)
            store.add_dynamic_items(b.NumberButton)
            data = b.view_panel(None).to_components()
            comps = [b.discord.components._component_factory(c, b.bot._connection) for c in data]
            msg = NS(id=1, flags=NS(components_v2=True, ephemeral=False), components=comps)
            store.dispatch_view(2, "prime:numero", NS(message=msg, data={"custom_id": "prime:numero"}))
            await asyncio.sleep(0.05)
        finally:
            b.click = real
        self.assertEqual(len(clicks), 1)

    async def test_messages_envoyes_a_discord(self):
        """Passe par le vrai discord.py ; seul le réseau est remplacé."""
        from discord.webhook import async_ as hooks
        sent = []

        class Adapter(hooks.AsyncWebhookAdapter):
            async def request(self, route, session, *, payload=None, **kw):
                sent.append((route.method, payload))
                return {"id": "9", "type": 0, "content": "", "channel_id": "1", "embeds": [], "attachments": [],
                        "author": {"id": "1", "username": "x", "discriminator": "0", "avatar": None},
                        "timestamp": "2026-01-01T00:00:00+00:00", "edited_timestamp": None, "flags": 32832,
                        "components": [], "mentions": [], "mention_roles": [], "pinned": False,
                        "mention_everyone": False, "tts": False}
        token = hooks.async_context.set(Adapter())
        state = b.bot._connection
        state.application_id, state.http._HTTPClient__session = 5, object()
        try:
            screen = self.real_screen("jeton", time.time() + 60)
            for view in (b.view_wait(), b.view_none(), b.view_number("+1", 1), b.view_code("+1", "2"), b.view_no_code()):
                await screen.edit(view)
            await screen.send(b.view_late_code("+1", "2"))
            await self.real_screen("jeton", time.time() - 1).edit(b.view_none())  # trop vieux : rien n'est envoyé
        finally:
            hooks.async_context.reset(token)
            state.http._HTTPClient__session = b.discord.utils.MISSING
        self.assertEqual([m for m, _ in sent], ["PATCH"] * 5 + ["POST"])
        self.assertEqual(sent[-1][1]["flags"], 32768 + 64)  # nouveau style + éphémère
        self.assertTrue(all(p["components"][0]["accent_color"] == b.RED for _, p in sent))


class ApiTests(unittest.IsolatedAsyncioTestCase):
    """Formats réels des 3 API, copiés de leurs docs, servis par un faux serveur local."""

    async def asyncSetUp(self):
        self.replies, self.calls = {}, []

        async def handle(req):
            name = req.query.get("action") or req.path.removeprefix("/v1/")
            self.calls.append((name, dict(req.query), req.headers.get("Authorization")))
            reply = self.replies[name]
            if reply == "timeout":
                await asyncio.sleep(1)
            status, body = reply if isinstance(reply, tuple) else (200, reply)
            return web.Response(status=status, text=body if isinstance(body, str) else b.json.dumps(body))
        app = web.Application()
        app.router.add_get("/{tail:.*}", handle)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.base = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
        b.http = ClientSession(timeout=ClientTimeout(total=0.3))
        self.tiger = b.HandlerSite("Tiger-SMS", self.base + "/api", "SECRET", "getFreePrices")
        self.hero = b.HandlerSite("HeroSMS", self.base + "/api", "SECRET", "getPrices")
        self.five = b.FiveSim("SECRET")
        self.five.url = self.base + "/v1"

    async def asyncTearDown(self):
        await b.http.close()
        await self.runner.cleanup()

    async def test_format_handler(self):
        r = self.replies
        r["getBalance"] = "ACCESS_BALANCE:12.3400"
        r["getFreePrices"] = {"187": {"ig": {"prices": {"0.05": 0, "0.0900": 3, "0.1650": 40}, "saleAveragePrice": 0.1}}}
        r["getPrices"] = {"187": {"ig": {"cost": "0.0800", "count": 25}}}
        r["getNumberV2"] = {"activationId": "55", "phoneNumber": "18734721259", "activationCost": 0.05, "currency": 840,
                            "activationTime": "2026-07-02T18:09:54+00:00"}
        self.assertEqual(await self.tiger.balance(), 12.34)
        self.assertEqual((await self.tiger.cheapest(), await self.hero.cheapest()), (0.09, 0.08))
        got = await self.hero.buy(0.1016)
        self.assertEqual((got.activation, got.phone, got.price), ("55", "+18734721259", 0.05))
        sent = self.calls[-1][1]
        self.assertEqual((sent["maxPrice"], sent["service"], sent["country"]), ("0.1016", "ig", "187"))
        r["getPrices"] = {"187": {"ig": {"0.07": 0, "0.09": 5}}}
        self.assertEqual(await self.hero.cheapest(), 0.09)
        for empty in ([], {}, {"187": {}}, {"187": []}, {"187": {"ig": {"cost": 0.1, "count": 0}}}):
            r["getPrices"] = empty
            self.assertIsNone(await self.hero.cheapest())
        for reply, want in (("STATUS_WAIT_CODE", ("wait", None)), ("STATUS_OK:852508", ("code", "852508")),
                            ("STATUS_CANCEL", ("cancelled", None)), ("ACCESS_CANCEL", ("cancelled", None))):
            r["getStatus"] = reply
            self.assertEqual(await self.hero.status("55"), want)
        for reply, want in (("EARLY_CANCEL_DENIED", ("wait", None)), ("ACCESS_CANCEL", ("cancelled", None)),
                            ("STATUS_OK:85", ("code", "85")), ("BAD_STATUS", ("wait", None)),
                            ((409, {"title": "EARLY_CANCEL_DENIED"}), ("wait", None))):
            r["setStatus"] = reply
            self.assertEqual(await self.hero.cancel("55"), want)
        for key in ("data", "activeActivations"):
            r["getActiveActivations"] = {"status": "success", key: [
                {"activationId": "7", "serviceCode": "ig", "phoneNumber": "1", "activationCost": 0.1, "countryCode": 187,
                 "activationTime": "2026-07-02T18:09:54+00:00"},
                {"activationId": "8", "serviceCode": "tw", "phoneNumber": "1", "activationCost": 0.1, "countryCode": 187}]}
            self.assertEqual([a.activation for a in await self.tiger.active()], ["7"])

    async def test_erreurs_d_achat(self):
        for reply, error, kind in (
                ({"title": "NO_NUMBERS"}, b.NoNumber, None), ("NO_NUMBERS", b.NoNumber, None),
                ((400, {"title": "WRONG_MAX_PRICE", "info": {"min": 0.14}}), b.NoNumber, None),
                ((429, "Too Many Requests"), b.NoNumber, None),
                ((402, {"title": "NO_BALANCE"}), b.SiteDown, "solde"), ((401, "BAD_KEY"), b.SiteDown, "cle"),
                ("BAD_KEY", b.SiteDown, "cle"), ("BAD_ACTION", b.Uncertain, None),
                ((502, "x"), b.Uncertain, None), ("timeout", b.Uncertain, None)):
            self.replies["getNumberV2"] = reply
            self.calls.clear()
            with self.assertRaises(error) as caught:
                await self.hero.buy(0.1)
            self.assertEqual(getattr(caught.exception, "kind", None), kind)
            self.assertNotIn("SECRET", str(caught.exception))
            self.assertEqual(len(self.calls), 1)  # jamais de second achat automatique

    async def test_format_5sim(self):
        r = self.replies
        order = {"id": 11, "phone": "+17350690992", "product": "instagram", "price": 0.2, "status": "PENDING", "sms": None,
                 "created_at": "2026-10-13T08:13:38.809469028Z", "country": "usa"}
        r["user/profile"] = {"balance": 100, "rating": 96}
        r["guest/prices"] = {"usa": {"instagram": {"virtual58": {"cost": 0.1, "count": 0}, "virtual63": {"cost": 0.2, "count": 68},
                                                   "virtual51": {"cost": 0.3, "count": 56233}}}}
        r["user/buy/activation/usa/any/instagram"] = order
        r["user/check/11"], r["user/cancel/11"] = order, {**order, "status": "CANCELED"}
        r["user/orders"] = {"Data": [order, {**order, "id": 12, "status": "FINISHED"}], "Total": 2}
        self.assertEqual((await self.five.balance(), await self.five.cheapest()), (100, 0.2))
        got = await self.five.buy(0.25)
        self.assertEqual((got.activation, got.price, self.calls[-1][1], self.calls[-1][2]),
                         ("11", 0.2, {"maxPrice": "0.2500"}, "Bearer SECRET"))
        self.assertIsNotNone(got.created)
        self.assertEqual([a.activation for a in await self.five.active()], ["11"])
        self.assertEqual(await self.five.status("11"), ("wait", None))
        self.assertEqual(await self.five.cancel("11"), ("cancelled", None))
        r["user/cancel/11"] = (400, "order has sms")
        self.assertEqual(await self.five.cancel("11"), ("wait", None))
        r["user/check/11"] = {**order, "status": "RECEIVED", "sms": [{"text": "415 127 is your code", "code": "415127"}]}
        self.assertEqual(await self.five.status("11"), ("code", "415127"))
        for reply, error in (("no free phones", b.NoNumber), ((400, "not enough user balance"), b.SiteDown),
                             ((400, "not enough rating"), b.SiteDown), ((401, ""), b.SiteDown), ((500, ""), b.Uncertain)):
            r["user/buy/activation/usa/any/instagram"] = reply
            with self.assertRaises(error):
                await self.five.buy(0.25)


if __name__ == "__main__":
    unittest.main()
