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
            html = """<!doctype html><html lang="cs"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>RADIM | Law Enforcement příručka</title><style>*{box-sizing:border-box}body{margin:0;font:16px Arial,sans-serif;background:linear-gradient(90deg,rgba(7,12,22,.90),rgba(7,12,22,.68)),url('data:image/webp;base64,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') center center/cover fixed;color:#f8fafc}a{color:inherit;text-decoration:none}.nav{height:82px;padding:12px clamp(20px,6vw,90px);display:flex;align-items:center;justify-content:space-between;background:#111c2c;border-bottom:1px solid #29384b}.brand{display:flex;align-items:center;gap:14px;font-weight:800;font-size:23px}.brand img{width:58px;height:58px;object-fit:contain;border-radius:50%}.links{display:flex;align-items:center;gap:30px}.links a{color:#dbe5f2;font-weight:600}.links a:hover{color:#e6a51a}.login{background:#d99a13;color:#111827!important;padding:12px 22px;border-radius:8px;font-weight:800}.hero{min-height:calc(100vh - 82px);padding:90px clamp(24px,9vw,140px);display:flex;align-items:center;background:linear-gradient(90deg,rgba(7,12,22,.88),rgba(7,12,22,.60)),url('data:image/webp;base64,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') center center/cover fixed}.hero-inner{max-width:900px}.eyebrow{color:#e6a51a;font-weight:800;letter-spacing:3px;text-transform:uppercase}.hero h1{font-size:clamp(42px,7vw,76px);line-height:1.04;margin:20px 0}.hero p{font-size:clamp(17px,2vw,21px);line-height:1.7;color:#c5d0df;max-width:720px}.actions{display:flex;gap:14px;flex-wrap:wrap;margin-top:32px}.primary,.secondary{padding:15px 24px;border-radius:9px;font-weight:800}.primary{background:#d99a13;color:#101827}.secondary{border:1px solid #65758b;color:#f8fafc}.footer{padding:24px;text-align:center;color:#8392a7;background:#080e18}@media(max-width:650px){.nav{height:auto;align-items:flex-start;gap:16px;flex-direction:column}.links{width:100%;gap:16px;flex-wrap:wrap}.hero{min-height:calc(100vh - 130px);padding-top:65px}}</style></head><body><nav class="nav"><a class="brand" href="/"><img src='""" + logo_src + """' alt="RADIM logo"><span>RADIM <small style="display:block;font-size:10px;letter-spacing:2px;color:#d99a13">LAW ENFORCEMENT</small></span></a><div class="links"><a href="/">Hlavní stránka</a><a href="/projekt">O projektu</a><a class="login" href="/login">Přihlásit se</a></div></nav><section class="hero"><div class="hero-inner"><div class="eyebrow">RADIM • LAW ENFORCEMENT</div><h1>Informace, které<br>pomáhají v terénu.</h1><p>RADIM je přehledná příručka určená pro komunitu Law Enforcement. Na jednom místě shromažďuje právní informace, postupy a praktické materiály pro každodenní službu.</p><div class="actions"><a class="primary" href="/projekt">Poznat projekt</a><a class="secondary" href="/login">Přihlášení editorů</a></div></div></section><footer class="footer">RADIM | Law Enforcement příručka</footer></body></html>"""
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
