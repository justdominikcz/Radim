import os
import asyncio
import logging
import secrets
import hmac
import hashlib
import time
from urllib.parse import urlencode
import discord
from discord.ext import commands, tasks
from aiohttp import web

TOKEN = (os.getenv("DISCORD_TOKEN") or os.getenv("DISCORD_BOT_TOKEN") or "").strip()
GUILD_ID = int(os.getenv("GUILD_ID", "0"))
INTERVAL = max(60, int(os.getenv("SCAN_INTERVAL_SECONDS", "180")))
PORT = int(os.getenv("PORT", "10000"))
PUBLISH_API_TOKEN = os.getenv("PUBLISH_API_TOKEN", "").strip()
DISCORD_CLIENT_ID = os.getenv("DISCORD_CLIENT_ID", "").strip()
DISCORD_CLIENT_SECRET = os.getenv("DISCORD_CLIENT_SECRET", "").strip()
BASE_URL = os.getenv("BASE_URL", "https://radim-33kf.onrender.com").rstrip("/")
OAUTH_REDIRECT_URI = f"{BASE_URL}/auth/discord/callback"
DELAY = max(0.5, float(os.getenv("REQUEST_DELAY_SECONDS", "1.0")))
CHANNEL_DELAY = max(1.0, float(os.getenv("CHANNEL_DELAY_SECONDS", "1.2")))
PUBLISH_PANEL_CHANNEL_ID = 1586384635536081078
EDITOR_ROLE_IDS = {
    1414009969694478499,
    1413838785816432692,
    1413854573256511590,
}
ALLOWED_CATEGORY_IDS = {
    1413837443114995712,
    1413834608663072808,
    1413850351056064572,
    1420139960878501978,
    1413975891184451771,
}
PUBLISH_PANEL_TEXT = (
    "📝 **RADIM | Publikování příspěvků**\n"
    "Potřebuješ zveřejnit nový příspěvek v příručce RADIM?\n"
    "Klikni na tlačítko níže, vyber cílový kanál a připrav klasickou Discord zprávu.\n"
    "Zpráva se odešle až po potvrzení náhledu."
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("RADIM")

intents = discord.Intents.default()
intents.guilds = True


def is_editor(member):
    return isinstance(member, discord.Member) and any(
        role.id in EDITOR_ROLE_IDS for role in member.roles
    )


class PublishConfirmView(discord.ui.View):
    def __init__(self, bot, channel_id, title, body, author_id):
        super().__init__(timeout=180)
        self.bot = bot
        self.channel_id = channel_id
        self.title_text = title
        self.body_text = body
        self.author_id = author_id

    @discord.ui.button(label="Publikovat zprávu", style=discord.ButtonStyle.success, emoji="📨")
    async def publish(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Tento náhled vytvořil někdo jiný. Vytvoř si vlastní příspěvek.",
                ephemeral=True
            )
            return
        if not is_editor(interaction.user):
            await interaction.response.send_message(
                "Tuto funkci mohou používat pouze členové role Editor.",
                ephemeral=True
            )
            return

        channel = interaction.guild.get_channel(self.channel_id) if interaction.guild else None
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(self.channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                channel = None

        if not isinstance(channel, discord.TextChannel) or channel.category_id not in ALLOWED_CATEGORY_IDS:
            await interaction.response.send_message(
                "Cílový kanál už není dostupný nebo nepatří do povolené kategorie.",
                ephemeral=True
            )
            return

        prefix = f"**{self.title_text}**\n\n"
        first_limit = 2000 - len(prefix)
        chunks = []
        remaining = self.body_text
        first_body = remaining[:first_limit]
        chunks.append(prefix + first_body)
        remaining = remaining[first_limit:]
        while remaining:
            chunks.append(remaining[:2000])
            remaining = remaining[2000:]

        await interaction.response.defer(ephemeral=True)
        try:
            sent_messages = []
            for chunk in chunks:
                sent_messages.append(await channel.send(
                    chunk,
                    allowed_mentions=discord.AllowedMentions.none()
                ))
            for child in self.children:
                child.disabled = True
            await interaction.edit_original_response(view=self)
            await interaction.followup.send(
                f"✅ Příspěvek byl publikován v {channel.mention} jako {len(sent_messages)} běžná zpráva/zprávy. "
                f"[Otevřít první zprávu]({sent_messages[0].jump_url})",
                ephemeral=True
            )
            log.info(
                "PUBLISHED | author=%s | channel=%s | messages=%s",
                interaction.user.id, channel.id, len(sent_messages)
            )
        except discord.Forbidden:
            await interaction.followup.send(
                "Bot nemá v cílovém kanálu oprávnění Odesílat zprávy.",
                ephemeral=True
            )
        except discord.HTTPException as error:
            log.warning("PUBLISH ERROR | %s", error)
            await interaction.followup.send(
                "Zprávu se nepodařilo odeslat. Zkus to prosím znovu.",
                ephemeral=True
            )


class PublishMessageModal(discord.ui.Modal):
    def __init__(self, bot, channel_id):
        super().__init__(title="Vytvořit příspěvek RADIM")
        self.bot = bot
        self.channel_id = channel_id
        self.message_title = discord.ui.TextInput(
            label="Název zprávy",
            placeholder="Např. Miranda Warning",
            max_length=100,
            required=True
        )
        self.message_body = discord.ui.TextInput(
            label="Obsah zprávy (až 4 000 znaků)",
            placeholder="Tady můžeš rozepsat celý příspěvek. Podporuje Discord Markdown (**tučně**, *kurzíva*, odrážky…).",
            style=discord.TextStyle.paragraph,
            max_length=4000,
            required=True
        )
        self.add_item(self.message_title)
        self.add_item(self.message_body)

    async def on_submit(self, interaction: discord.Interaction):
        if not is_editor(interaction.user):
            await interaction.response.send_message(
                "Tuto funkci mohou používat pouze členové role Editor.",
                ephemeral=True
            )
            return

        title = self.message_title.value.strip()
        body = self.message_body.value.strip()
        if not title or not body:
            await interaction.response.send_message(
                "Vyplň název i obsah příspěvku.",
                ephemeral=True
            )
            return

        channel = interaction.guild.get_channel(self.channel_id) if interaction.guild else None
        channel_name = channel.mention if channel else f"<#{self.channel_id}>"
        preview_embed = discord.Embed(
            title=title[:256],
            description=body,
            color=discord.Color.from_rgb(45, 130, 210)
        )
        await interaction.response.send_message(
            f"**Náhled příspěvku** → {channel_name}\n"
            "Delší obsah bude při publikování rozdělen do navazujících běžných zpráv. "
            "Pokud vše souhlasí, potvrď publikování.",
            embed=preview_embed,
            view=PublishConfirmView(
                self.bot, self.channel_id, title, body, interaction.user.id
            ),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none()
        )


class PublishChannelSelect(discord.ui.Select):
    def __init__(self, bot, category):
        channels = sorted(
            (
                channel for channel in category.channels
                if isinstance(channel, discord.TextChannel)
            ),
            key=lambda channel: channel.position
        )
        options = [
            discord.SelectOption(
                label=channel.name[:100],
                value=str(channel.id),
                description=f"#{channel.name}"[:100]
            )
            for channel in channels[:25]
        ]
        super().__init__(
            placeholder="Vyber cílový textový kanál…",
            min_values=1,
            max_values=1,
            options=options
        )
        self.bot = bot

    async def callback(self, interaction: discord.Interaction):
        if not is_editor(interaction.user):
            await interaction.response.send_message(
                "Tuto funkci mohou používat pouze členové oprávněných rolí.",
                ephemeral=True
            )
            return
        channel_id = int(self.values[0])
        channel = interaction.guild.get_channel(channel_id) if interaction.guild else None
        if not isinstance(channel, discord.TextChannel) or channel.category_id not in ALLOWED_CATEGORY_IDS:
            await interaction.response.send_message(
                "Vybraný kanál není dostupný nebo nepatří do povolené kategorie.",
                ephemeral=True
            )
            return
        await interaction.response.send_modal(
            PublishMessageModal(self.bot, channel.id)
        )


class PublishChannelSelectView(discord.ui.View):
    def __init__(self, bot, category):
        super().__init__(timeout=180)
        self.add_item(PublishChannelSelect(bot, category))


class PublishCategorySelect(discord.ui.Select):
    def __init__(self, bot, guild):
        categories = sorted(
            (
                category for category in guild.categories
                if category.id in ALLOWED_CATEGORY_IDS
            ),
            key=lambda category: category.position
        )
        options = [
            discord.SelectOption(
                label=category.name[:100],
                value=str(category.id)
            )
            for category in categories[:25]
        ]
        super().__init__(
            placeholder="Nejprve vyber kategorii…",
            min_values=1,
            max_values=1,
            options=options
        )
        self.bot = bot

    async def callback(self, interaction: discord.Interaction):
        if not is_editor(interaction.user):
            await interaction.response.send_message(
                "Tuto funkci mohou používat pouze členové oprávněných rolí.",
                ephemeral=True
            )
            return
        category_id = int(self.values[0])
        category = interaction.guild.get_channel(category_id) if interaction.guild else None
        if not isinstance(category, discord.CategoryChannel) or category.id not in ALLOWED_CATEGORY_IDS:
            await interaction.response.send_message(
                "Vybraná kategorie není dostupná.",
                ephemeral=True
            )
            return
        channels = [
            channel for channel in category.channels
            if isinstance(channel, discord.TextChannel)
        ]
        if not channels:
            await interaction.response.send_message(
                "V této kategorii nejsou žádné textové kanály.",
                ephemeral=True
            )
            return
        await interaction.response.send_message(
            f"Vybraná kategorie: **{category.name}**\nTeď vyber cílový kanál:",
            view=PublishChannelSelectView(self.bot, category),
            ephemeral=True
        )


class PublishCategorySelectView(discord.ui.View):
    def __init__(self, bot, guild):
        super().__init__(timeout=180)
        self.add_item(PublishCategorySelect(bot, guild))


class PublishPanelView(discord.ui.View):
    def __init__(self, bot):
        super().__init__(timeout=None)
        self.bot = bot
        self.add_item(discord.ui.Button(label="Vytvořit příspěvek", style=discord.ButtonStyle.link, emoji="📝", url=f"{BASE_URL}/create"))


class RADIMBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix="!", intents=intents)
        self.last_scan = "Not yet scanned"
        self.reopened = 0
        self.lock = asyncio.Lock()
        self.runner = None
        self.publish_panel_checked = False

    async def setup_hook(self):
        self.scanner.start()

    def target(self, guild):
        return GUILD_ID == 0 or guild.id == GUILD_ID

    async def ensure_publish_panel(self):
        channel = self.get_channel(PUBLISH_PANEL_CHANNEL_ID)
        if channel is None:
            try:
                channel = await self.fetch_channel(PUBLISH_PANEL_CHANNEL_ID)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException) as error:
                log.error("PUBLISH PANEL CHANNEL UNAVAILABLE | %s", error)
                return

        if not isinstance(channel, discord.TextChannel):
            log.error("PUBLISH PANEL TARGET IS NOT A TEXT CHANNEL")
            return

        embed = discord.Embed(
            title="✏️ Vytvořit obsah",
            description=(
                "Pomocí tlačítka **Vytvořit příspěvek** můžeš jednoduše zveřejnit "
                "nový obsah v příručce RADIM.\n\n"
                "**Jak to funguje?**\n"
                "1. Klikni na tlačítko **Vytvořit příspěvek**.\n"
                "2. Vyber jednu z povolených kategorií.\n"
                "3. Vyber textový kanál v této kategorii.\n"
                "4. Vyplň název a obsah zprávy.\n"
                "5. Zkontroluj náhled a potvrď publikování.\n\n"
                "**Důležité informace**\n"
                "• Příspěvek bude odeslán jako běžná Discord zpráva, nikoliv embed.\n"
                "• Před odesláním si můžeš zkontrolovat jeho náhled.\n"
                "• Publikování je dostupné pouze pro členy oprávněných rolí.\n"
                "• Výběr kanálů je omezen na určené kategorie RADIM."
            ),
            color=discord.Color.from_rgb(45, 130, 210)
        )
        embed.set_footer(text="RADIM | LAW Enforcement • Publikační systém")

        try:
            async for message in channel.history(limit=100):
                if message.author.id == self.user.id and (
                    message.content == PUBLISH_PANEL_TEXT
                    or any(item.title == "✏️ Vytvořit obsah" for item in message.embeds)
                ):
                    await message.edit(content=None, embed=embed, view=PublishPanelView(self))
                    log.info("PUBLISH EMBED PANEL UPDATED | channel=%s | message=%s", channel.id, message.id)
                    return

            message = await channel.send(embed=embed, view=PublishPanelView(self))
            log.info("PUBLISH EMBED PANEL CREATED | channel=%s | message=%s", channel.id, message.id)
        except discord.Forbidden:
            log.error(
                "CANNOT CREATE PUBLISH PANEL | grant View Channel, Read Message History and Send Messages in %s",
                channel.id
            )
        except discord.HTTPException as error:
            log.error("PUBLISH PANEL ERROR | %s", error)

    async def reopen(self, thread, source):
        if not thread.archived and not thread.locked:
            return False
        try:
            await thread.edit(
                archived=False,
                locked=False,
                reason=f"RADIM automatic reopen: {source}"
            )
            self.reopened += 1
            log.info("REOPENED | %s | %s", thread.name, thread.id)
            return True
        except discord.Forbidden:
            log.warning(
                "FORBIDDEN | %s (%s): grant Manage Threads and access to this thread",
                thread.name, thread.id
            )
        except discord.NotFound:
            log.info("THREAD GONE | %s", thread.id)
        except discord.HTTPException as e:
            log.warning("DISCORD API ERROR | %s | %s", thread.id, e)
        return False

    async def scan_channel(self, channel):
        archived_threads = getattr(channel, "archived_threads", None)
        if not callable(archived_threads):
            return 0, 0

        found = 0
        opened = 0

        for is_private in (False, True):
            if CHANNEL_DELAY:
                await asyncio.sleep(CHANNEL_DELAY)
            try:
                async for thread in archived_threads(
                    limit=None,
                    private=is_private,
                    joined=False
                ):
                    found += 1
                    if await self.reopen(thread, "automatic historical scan"):
                        opened += 1
                    if DELAY:
                        await asyncio.sleep(DELAY)
            except discord.Forbidden:
                log.warning(
                    "NO ACCESS | channel=%s | private=%s | check Manage Threads/access",
                    channel.id, is_private
                )
            except discord.HTTPException as e:
                log.warning(
                    "SCAN ERROR | channel=%s | private=%s | %s",
                    channel.id, is_private, e
                )
            except (AttributeError, TypeError) as e:
                log.warning(
                    "UNSUPPORTED ARCHIVE QUERY | channel=%s | private=%s | %s",
                    channel.id, is_private, e
                )

        return found, opened

    async def scan_guild(self, guild):
        found = 0
        opened = 0
        channels_scanned = 0

        for channel in guild.channels:
            if channel.id == 1458463222117175306:
                log.info("SKIPPED EXCLUDED CHANNEL | %s", channel.id)
                continue
            if not callable(getattr(channel, "archived_threads", None)):
                continue
            channels_scanned += 1
            f, o = await self.scan_channel(channel)
            found += f
            opened += o
            if CHANNEL_DELAY:
                await asyncio.sleep(CHANNEL_DELAY)

        log.info(
            "HISTORICAL SCAN COMPLETE | guild=%s | channels=%s | archived_found=%s | reopened=%s",
            guild.name, channels_scanned, found, opened
        )

    @tasks.loop(seconds=INTERVAL)
    async def scanner(self):
        if self.lock.locked():
            return
        async with self.lock:
            for guild in self.guilds:
                if self.target(guild):
                    await self.scan_guild(guild)
            self.last_scan = discord.utils.utcnow().isoformat()

    @scanner.before_loop
    async def before_scanner(self):
        await self.wait_until_ready()

    async def on_ready(self):
        log.info("ONLINE as %s | guilds=%s | scan_interval=%ss", self.user, len(self.guilds), INTERVAL)
        if not self.publish_panel_checked:
            await self.ensure_publish_panel()
            self.publish_panel_checked = True

    async def on_thread_create(self, thread):
        if thread.parent_id == 1458463222117175306:
            return
        if self.target(thread.guild):
            log.info("NEW THREAD | %s | %s", thread.name, thread.id)
            if thread.archived or thread.locked:
                await self.reopen(thread, "new thread event")

    async def on_thread_update(self, before, after):
        if after.parent_id == 1458463222117175306:
            return
        if self.target(after.guild) and (after.archived or after.locked):
            await self.reopen(after, "archive/lock event")

    async def start_health_server(self):
        async def health(_):
            return web.json_response({
                "status": "ok",
                "bot_connected": self.is_ready(),
                "guild_count": len(self.guilds),
                "last_scan": self.last_scan,
                "reopened_since_start": self.reopened
            })

        app = web.Application()
        async def authorize_api(request):
            supplied = request.headers.get("Authorization", "")
            expected = f"Bearer {PUBLISH_API_TOKEN}"
            if not PUBLISH_API_TOKEN or not __import__("hmac").compare_digest(supplied, expected):
                raise web.HTTPUnauthorized(text="Unauthorized")

        def api_guild():
            if GUILD_ID:
                return self.get_guild(GUILD_ID)
            return self.guilds[0] if self.guilds else None

        async def api_categories(request):
            await authorize_api(request)
            guild = api_guild()
            if guild is None:
                raise web.HTTPServiceUnavailable(text="Bot is not connected to a guild")
            return web.json_response([
                {"id": str(category.id), "name": category.name}
                for category in sorted(guild.categories, key=lambda item: item.position)
                if category.id in ALLOWED_CATEGORY_IDS
            ])

        async def api_channels(request):
            await authorize_api(request)
            guild = api_guild()
            if guild is None:
                raise web.HTTPServiceUnavailable(text="Bot is not connected to a guild")
            try:
                category_id = int(request.query.get("category_id", "0"))
            except ValueError:
                raise web.HTTPBadRequest(text="Invalid category_id")
            if category_id not in ALLOWED_CATEGORY_IDS:
                raise web.HTTPForbidden(text="Category is not allowed")
            category = guild.get_channel(category_id)
            if not isinstance(category, discord.CategoryChannel):
                raise web.HTTPNotFound(text="Category not found")
            return web.json_response([
                {"id": str(channel.id), "name": channel.name}
                for channel in sorted(category.text_channels, key=lambda item: item.position)
            ])

        async def api_publish(request):
            await authorize_api(request)
            guild = api_guild()
            if guild is None:
                raise web.HTTPServiceUnavailable(text="Bot is not connected to a guild")
            try:
                data = await request.json()
                user_id = int(data.get("discord_user_id", 0))
                category_id = int(data.get("category_id", 0))
                channel_id = int(data.get("channel_id", 0))
                title = str(data.get("title", "")).strip()
                body = str(data.get("body", "")).strip()
            except (ValueError, TypeError):
                raise web.HTTPBadRequest(text="Invalid request data")
            if not user_id or not title or not body:
                raise web.HTTPBadRequest(text="Missing required fields")
            try:
                member = await guild.fetch_member(user_id)
            except discord.NotFound:
                raise web.HTTPForbidden(text="User is not a member of this server")
            if not is_editor(member):
                raise web.HTTPForbidden(text="User does not have a publishing role")
            if category_id not in ALLOWED_CATEGORY_IDS:
                raise web.HTTPForbidden(text="Category is not allowed")
            channel = guild.get_channel(channel_id)
            if not isinstance(channel, discord.TextChannel) or channel.category_id != category_id:
                raise web.HTTPForbidden(text="Channel does not belong to the selected category")
            prefix = f"**{title[:100]}**\n\n"
            limit = 2000 - len(prefix)
            chunks = [prefix + body[:limit]]
            remaining = body[limit:]
            while remaining:
                chunks.append(remaining[:2000])
                remaining = remaining[2000:]
            sent = []
            for chunk in chunks:
                message = await channel.send(chunk, allowed_mentions=discord.AllowedMentions.none())
                sent.append({"id": str(message.id), "url": message.jump_url})
            log.info("WEB PUBLISHED | author=%s | channel=%s | messages=%s", user_id, channel.id, len(sent))
            return web.json_response({"ok": True, "channel_id": str(channel.id), "messages": sent})



        def session_signature(user_id, issued):
            payload = str(user_id) + ":" + str(issued)
            return hmac.new(DISCORD_CLIENT_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()

        def session_user(request):
            try:
                uid, issued, sig = request.cookies["radim_session"].split(":", 2)
                if not hmac.compare_digest(sig, session_signature(uid, issued)) or time.time() - int(issued) > 86400:
                    return None
                return int(uid)
            except (KeyError, ValueError, TypeError):
                return None


        async def home_page(request):
            logo_src = "data:image/webp;base64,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"
            html = """<!doctype html><html lang="cs"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>RADIM | Law Enforcement příručka</title><style>*{box-sizing:border-box}body{margin:0;font:16px Arial,sans-serif;background:radial-gradient(ellipse at left center,rgba(220,18,42,.25),transparent 36%),radial-gradient(ellipse at right center,rgba(24,93,255,.29),transparent 38%),linear-gradient(135deg,#05070d,#111827 55%,#05070d);color:#f8fafc}a{color:inherit;text-decoration:none}.nav{height:82px;padding:12px clamp(20px,6vw,90px);display:flex;align-items:center;justify-content:space-between;background:#111c2c;border-bottom:1px solid #29384b}.brand{display:flex;align-items:center;gap:14px;font-weight:800;font-size:23px}.brand img{width:58px;height:58px;object-fit:contain;border-radius:50%}.links{display:flex;align-items:center;gap:30px}.links a{color:#dbe5f2;font-weight:600}.links a:hover{color:#e6a51a}.login{background:#d99a13;color:#111827!important;padding:12px 22px;border-radius:8px;font-weight:800}.hero{min-height:calc(100vh - 82px);padding:90px clamp(24px,9vw,140px);display:flex;align-items:center;background:radial-gradient(ellipse at left center,rgba(220,18,42,.28),transparent 36%),radial-gradient(ellipse at right center,rgba(24,93,255,.32),transparent 38%),linear-gradient(135deg,#05070d,#111827 55%,#05070d)}.hero-inner{max-width:900px}.eyebrow{color:#e6a51a;font-weight:800;letter-spacing:3px;text-transform:uppercase}.hero h1{font-size:clamp(42px,7vw,76px);line-height:1.04;margin:20px 0}.hero p{font-size:clamp(17px,2vw,21px);line-height:1.7;color:#c5d0df;max-width:720px}.actions{display:flex;gap:14px;flex-wrap:wrap;margin-top:32px}.primary,.secondary{padding:15px 24px;border-radius:9px;font-weight:800}.primary{background:#d99a13;color:#101827}.secondary{border:1px solid #65758b;color:#f8fafc}.footer{padding:24px;text-align:center;color:#8392a7;background:#080e18}@media(max-width:650px){.nav{height:auto;align-items:flex-start;gap:16px;flex-direction:column}.links{width:100%;gap:16px;flex-wrap:wrap}.hero{min-height:calc(100vh - 130px);padding-top:65px}}</style></head><body><nav class="nav"><a class="brand" href="/"><img src='""" + logo_src + """' alt="RADIM logo"><span>RADIM <small style="display:block;font-size:10px;letter-spacing:2px;color:#d99a13">LAW ENFORCEMENT</small></span></a><div class="links"><a href="/">Hlavní stránka</a><a href="/projekt">O projektu</a><a class="login" href="/login">Přihlásit se</a></div></nav><section class="hero"><div class="hero-inner"><div class="eyebrow">RADIM • LAW ENFORCEMENT PŘÍRUČKA</div><h1>LAW Enforcement příručka, kde se spojují dva světy.</h1><p>Jsme první LAW Enforcement příručka, která propojuje svět amerických státních složek a Policie České republiky. Přinášíme informace a postupy pro státní složky v USA se zaměřením na CZ/SK RolePlay, včetně California Law (kalifornského zákoníku), a také poznatky z prostředí Policie České republiky využívané v každodenní praxi a při výkonu služby. Najdeš u nás také informace o první pomoci.</p></div></section><footer class="footer">RADIM | Law Enforcement příručka · © JustDominikCZ. Všechna práva vyhrazena.</footer></body></html>"""
            return web.Response(text=html, content_type="text/html")

        async def project_page(request):
            logo_src = "data:image/webp;base64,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"
            html = """<!doctype html><html lang="cs"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>O projektu | RADIM</title><style>*{box-sizing:border-box}body{margin:0;font:16px Arial,sans-serif;background:#0b1220;color:#f8fafc}a{color:inherit;text-decoration:none}.nav{padding:12px clamp(20px,6vw,90px);display:flex;align-items:center;justify-content:space-between;background:#111c2c;border-bottom:1px solid #29384b}.brand{display:flex;align-items:center;gap:14px;font-size:23px;font-weight:800}.brand img{width:58px;height:58px;object-fit:contain;border-radius:50%}.links{display:flex;align-items:center;gap:30px}.links a{font-weight:600;color:#dbe5f2}.login{background:#d99a13;color:#111827!important;padding:12px 22px;border-radius:8px}.content{max-width:1000px;margin:0 auto;padding:85px 24px}.eyebrow{color:#e6a51a;font-weight:800;letter-spacing:3px}.content h1{font-size:clamp(38px,6vw,62px);margin:18px 0}.content p{font-size:19px;line-height:1.8;color:#c5d0df}.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:18px;margin-top:40px}.card{background:#142238;border:1px solid #2b3c53;padding:24px;border-radius:12px}.card h2{color:#e6a51a;font-size:21px}.footer{padding:24px;text-align:center;color:#8392a7;background:#080e18}</style></head><body><nav class="nav"><a class="brand" href="/"><img src='""" + logo_src + """' alt="RADIM logo"><span>RADIM <small style="display:block;font-size:10px;letter-spacing:2px;color:#d99a13">LAW ENFORCEMENT</small></span></a><div class="links"><a href="/">Hlavní stránka</a><a href="/projekt">O projektu</a><a class="login" href="/login">Přihlásit se</a></div></nav><main class="content"><div class="eyebrow">O PROJEKTU</div><h1>Co je RADIM?</h1><p>RADIM je komunitní Law Enforcement příručka, jejímž cílem je nabídnout přehledně zpracované informace, právní ustanovení a praktické postupy na jednom místě.</p><p>Obsah je rozdělen do tematických oblastí a připravován tak, aby byl snadno dohledatelný, srozumitelný a doplněný o zdroje, ze kterých vychází.</p><div class="cards"><section class="card"><h2>Právní informace</h2><p>California Law a české právní předpisy zpracované podle jednotných šablon.</p></section><section class="card"><h2>Praktické postupy</h2><p>Materiály a návody využitelné při výkonu služby a v rámci komunity.</p></section><section class="card"><h2>Komunitní projekt</h2><p>Projekt rozvíjený společně s komunitou a jejími členy.</p></section></div></main><footer class="footer">RADIM | Law Enforcement příručka</footer></body></html>"""
            return web.Response(text=html, content_type="text/html")

        async def create_page(request):
            if not DISCORD_CLIENT_ID or not DISCORD_CLIENT_SECRET:
                raise web.HTTPServiceUnavailable(text="Discord OAuth2 není nakonfigurováno.")
            state = secrets.token_urlsafe(32)
            target = "https://discord.com/oauth2/authorize?" + urlencode({"client_id": DISCORD_CLIENT_ID, "redirect_uri": OAUTH_REDIRECT_URI, "response_type": "code", "scope": "identify", "state": state})
            response = web.HTTPFound(target)
            response.set_cookie("radim_oauth_state", state, max_age=600, httponly=True, secure=True, samesite="Lax")
            raise response

        async def oauth_callback(request):
            state = request.query.get("state", "")
            saved = request.cookies.get("radim_oauth_state", "")
            if not state or not saved or not hmac.compare_digest(state, saved):
                raise web.HTTPBadRequest(text="Neplatný OAuth state.")
            import aiohttp
            async with aiohttp.ClientSession() as session:
                async with session.post("https://discord.com/api/oauth2/token", data={"client_id": DISCORD_CLIENT_ID, "client_secret": DISCORD_CLIENT_SECRET, "grant_type": "authorization_code", "code": request.query.get("code", ""), "redirect_uri": OAUTH_REDIRECT_URI}) as resp:
                    token = await resp.json()
                    if resp.status != 200:
                        raise web.HTTPUnauthorized(text="Discord přihlášení se nepodařilo.")
                async with session.get("https://discord.com/api/users/@me", headers={"Authorization": "Bearer " + token.get("access_token", "")}) as resp:
                    user = await resp.json()
                    if resp.status != 200:
                        raise web.HTTPUnauthorized(text="Nelze ověřit Discord účet.")
            guild = api_guild()
            try:
                member = await guild.fetch_member(int(user["id"])) if guild else None
            except discord.NotFound:
                member = None
            if not member or not is_editor(member):
                raise web.HTTPForbidden(text="Přístup mají pouze členové role Editor.")
            issued = str(int(time.time()))
            cookie = str(user["id"]) + ":" + issued + ":" + session_signature(user["id"], issued)
            response = web.HTTPFound("/editor")
            response.set_cookie("radim_session", cookie, max_age=86400, httponly=True, secure=True, samesite="Lax")
            response.del_cookie("radim_oauth_state")
            return response

        async def require_editor(request):
            uid = session_user(request)
            if not uid:
                raise web.HTTPUnauthorized(text="Přihlas se přes Discord.")
            guild = api_guild()
            try:
                member = await guild.fetch_member(uid) if guild else None
            except discord.NotFound:
                member = None
            if not member or not is_editor(member):
                raise web.HTTPForbidden(text="Přístup mají pouze členové role Editor.")
            return guild

        async def editor_page(request):
            await require_editor(request)
            html = """<!doctype html><html lang="cs"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>RADIM Editor</title><style>*{box-sizing:border-box}html,body{margin:0;min-height:100%;width:100%;font:16px Arial;background:radial-gradient(circle at 50% 0%,#26364d 0%,#111827 58%,#090f1b 100%);color:#f8fafc}body{min-height:100vh;max-width:none;padding:clamp(16px,3vw,44px);display:flex;align-items:stretch;justify-content:center}main{background:rgba(31,41,55,.94);border:1px solid rgba(148,163,184,.18);box-shadow:0 24px 80px rgba(0,0,0,.35);padding:clamp(22px,4vw,48px);border-radius:18px;width:100%;max-width:none;min-height:calc(100vh - clamp(32px,6vw,88px));display:flex;flex-direction:column}label{display:block;font-weight:600;margin:18px 0 7px}small,.hint{display:block;color:#cbd5e1;line-height:1.5;margin:-2px 0 12px}input,textarea,select{box-sizing:border-box;display:block;width:100%;padding:12px;margin:0 0 12px;background:#111827;color:white;border:1px solid #475569;border-radius:8px}textarea{min-height:42vh;flex:1;resize:vertical}button{background:#3978d6;color:white;border:0;padding:13px 22px;border-radius:8px;cursor:pointer;margin-top:8px}</style><main><header style="display:flex;align-items:center;gap:22px;border-bottom:1px solid #475569;padding-bottom:22px;margin-bottom:26px"><img src="data:image/webp;base64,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" alt="RADIM Law Enforcement příručka" style="width:112px;height:112px;flex:0 0 112px;object-fit:contain;border-radius:50%;display:block"><div><h1 style="margin:0 0 8px;font-size:clamp(25px,3vw,38px)">RADIM | Vytvořit příspěvek</h1><p style="margin:0;color:#cbd5e1">Law Enforcement příručka</p></div></header><p>Discord účet ověřen. Role Editor potvrzena.</p><label>Kategorie</label><select id="category"></select><label>Kanál</label><select id="channel"></select><label for="content_type">Typ příspěvku</label><select id="content_type"><option value="california">California Law – zákon</option><option value="czech">Český zákon</option><option value="first_aid">První pomoc</option></select><p class="hint">Podle zvoleného typu se budu řídit příslušnou šablonou RADIM.</p><label for="title">Název paragrafu / tématu</label><input id="title" maxlength="100" placeholder="Např. § 2800.1 Vehicle Code"><label for="source_name">Název zdroje</label><input id="source_name" maxlength="150" placeholder="Např. California Legislative Information"><label for="source_url">Odkaz na zdroj</label><input id="source_url" type="url" maxlength="500" placeholder="https://…"><p class="hint">Název zdroje se pod nadpisem zobrazí jako klikací odkaz. Vyplň název i URL, nebo nech obě pole prázdná.</p><label for="body">Podkladové znění / text zdroje</label><textarea id="body"></textarea><button onclick="publishPost()">Publikovat</button><p id="status"></p></main><script>async function loadChannels(){let r=await fetch("/editor/channels?category_id="+category.value);let a=await r.json();channel.innerHTML=a.map(x=>"<option value='"+x.id+"'>"+x.name+"</option>").join("")}async function load(){let r=await fetch("/editor/categories");let a=await r.json();category.innerHTML=a.map(x=>"<option value='"+x.id+"'>"+x.name+"</option>").join("");await loadChannels()}async function publishPost(){status.textContent="Publikuji…";let r=await fetch("/editor/publish",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({category_id:category.value,channel_id:channel.value,title:title.value,body:body.value,source_name:source_name.value.trim(),source_url:source_url.value.trim()})});let d=await r.json();status.textContent=r.ok?"Publikováno: "+d.messages.map(x=>x.url).join(" | "):(d.error||"Chyba publikování")}category.onchange=loadChannels;load()</script></html>"""
            return web.Response(text=html, content_type="text/html")

        async def editor_categories(request):
            guild = await require_editor(request)
            return web.json_response([{"id":str(c.id),"name":c.name} for c in sorted(guild.categories,key=lambda x:x.position) if c.id in ALLOWED_CATEGORY_IDS])

        async def editor_channels(request):
            guild = await require_editor(request)
            try:
                cid = int(request.query.get("category_id","0"))
            except ValueError:
                raise web.HTTPBadRequest(text="Neplatná kategorie.")
            category = guild.get_channel(cid)
            if cid not in ALLOWED_CATEGORY_IDS or not isinstance(category, discord.CategoryChannel):
                raise web.HTTPForbidden(text="Kategorie není povolena.")
            return web.json_response([{"id":str(c.id),"name":c.name} for c in sorted(category.text_channels,key=lambda x:x.position)])

        async def editor_publish(request):
            guild = await require_editor(request)
            data = await request.json()
            try:
                cid, chid = int(data.get("category_id",0)), int(data.get("channel_id",0))
            except (ValueError,TypeError):
                raise web.HTTPBadRequest(text="Neplatná data.")
            title, body = str(data.get("title","")).strip(), str(data.get("body","")).strip()
            source_name = str(data.get("source_name", "")).strip()[:150]
            source_url = str(data.get("source_url", "")).strip()[:500]
            if bool(source_name) != bool(source_url):
                raise web.HTTPBadRequest(text="Vyplň název zdroje i jeho odkaz, nebo nech obě pole prázdná.")
            if source_url and not source_url.startswith(("https://", "http://")):
                raise web.HTTPBadRequest(text="Odkaz na zdroj musí začínat http:// nebo https://.")
            if source_url and any(ch.isspace() for ch in source_url):
                raise web.HTTPBadRequest(text="Odkaz na zdroj nesmí obsahovat mezery.")
            channel = guild.get_channel(chid)
            if not title or not body or cid not in ALLOWED_CATEGORY_IDS or not isinstance(channel,discord.TextChannel) or channel.category_id != cid:
                raise web.HTTPBadRequest(text="Zkontroluj název, obsah a kanál.")
            prefix = "**" + title[:100] + "**\\n\\n"
            if source_url:
                safe_label = source_name.replace("[", "(").replace("]", ")").replace("@", "@\\u200b")
                safe_url = source_url.replace("(", "%28").replace(")", "%29").replace("<", "%3C").replace(">", "%3E")
                prefix += "*[" + safe_label + "](" + safe_url + ")*\\n\\n"
            limit = 2000-len(prefix)
            chunks = [prefix+body[:limit]]
            remaining = body[limit:]
            while remaining:
                chunks.append(remaining[:2000])
                remaining = remaining[2000:]
            sent = []
            for chunk in chunks:
                msg = await channel.send(chunk, allowed_mentions=discord.AllowedMentions.none())
                sent.append({"url":msg.jump_url})
            return web.json_response({"ok":True,"messages":sent})

        async def logout(request):
            response = web.HTTPFound("/")
            response.del_cookie("radim_session")
            return response

        app.router.add_get("/", home_page)
        app.router.add_get("/projekt", project_page)
        app.router.add_get("/login", create_page)
        app.router.add_get("/create", create_page)
        app.router.add_get("/auth/discord/callback", oauth_callback)
        app.router.add_get("/editor", editor_page)
        app.router.add_get("/editor/categories", editor_categories)
        app.router.add_get("/editor/channels", editor_channels)
        app.router.add_post("/editor/publish", editor_publish)
        app.router.add_get("/logout", logout)
        app.router.add_get("/health", health)
        app.router.add_get("/api/categories", api_categories)
        app.router.add_get("/api/channels", api_channels)
        app.router.add_post("/api/publish", api_publish)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        await web.TCPSite(self.runner, "0.0.0.0", PORT).start()
        log.info("Health server listening on %s", PORT)

    async def close(self):
        if self.runner:
            await self.runner.cleanup()
        await super().close()


async def main():
    if not TOKEN:
        raise RuntimeError("Set DISCORD_TOKEN or DISCORD_BOT_TOKEN in Render Environment Variables.")

    bot = RADIMBot()
    await bot.start_health_server()
    try:
        await bot.start(TOKEN)
    finally:
        await bot.close()


if __name__ == "__main__":
    asyncio.run(main())
